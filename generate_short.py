# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)
#
# Оживление: HF Space (основной) → Kaggle (fallback).
# HF: Space через httpx REST API (пространство задаётся HF_I2V_SPACE).
# Kaggle: Wan2GP v21.21 + LTX 2.3 22B distilled INT8 (батч-режим, как раньше).
#
# Переключатели (Settings → Variables):
#   USE_HF_ANIM=on/off   — HF-оживление (по умолчанию on)
#   USE_KAGGLE=on/off    — Kaggle-fallback (сейчас off)
#   ANIM_UPSCALE=on/off  — апскейл HF-клипов до 1080p (по умолчанию on)
#
# FIX (2026-12-14, v8):
#   * Антишаблон тем: «А что, если…» и подобные зачины отсекаются
#     до ретрая (_is_template_topic) — модель копировала стиль примеров
#     из промта и штамповала одинаковые заголовки в каждом прогоне.
#
# FIX (2026-12-14, v7):
#   * _upscale_anim: Space отдаёт клипы в 480p (480x848), финал рендерится
#     в 1080x1920 — растяжение в 2,25 раза давало «мыло». После успешного
#     оживления клипы перегоняются через ffmpeg: lanczos до 1080 по
#     короткой стороне + unsharp (восстановление резкости на контурах).
#     Замена на месте, ошибки не роняют прогон. Управление:
#     ANIM_UPSCALE=on/off, ANIM_UPSCALE_STRENGTH (0.2..1.5, дефолт 0.7).
#
# FIX (2026-12-14, v6):
#   * Этап 2: Википедия убрана (wiki_seed больше не вызывается).
#     Разнообразие тем держится на журнале used_topics.txt + случайном
#     направлении/сиде вызова YandexGPT.
#   * Этап 2: антиповтор тем — ретрай до 3 попыток с проверками:
#     дословный повтор, похожесть (_topics_similar), кулдаун.
#     Вместо скипа прогона модель переспрашивается — слоты расписания
#     не теряются из-за повтора.
#   * Этап 3: wiki=None в make_video_prompt и make_scenes.
#
# FIX (2026-12-14, v5):
#   * HF-оживление добавлено как основной путь. Kaggle оставлен
#     fallback-веткой и включается через USE_KAGGLE=on.
#   * _animate_batch: сначала HF, при неудаче/пустом результате —
#     Kaggle. Перед fallback бюджет сбрасывается (time.time()),
#     чтобы время ожидания HF не съело окно Kaggle.
#   * Импорт Kaggle-функции переименован в kaggle_animate_scenes_batch,
#     чтобы не конфликтовать с hf_animate_scenes_batch.
#
# FIX (2026-12-14, v4):
#   * PIPELINE_BUDGET_SEC: дефолт приведён к 1800 (как в workflow).
#   * current_stage ставится ДО этапов 4/5/6 («images», «animate»,
#     «clips»), а не только перед «render_ru»/«render_en»/«publish».
#
# FIX (2026-12-13, v3): _setup_logging() глушит шумные библиотеки
# (moviepy, still_motion, imageio_ffmpeg, py.warnings) и технический
# print из сторонних пакетов. В логе остаются только этапы gs_progress
# + важные события пайплайна.
#
# FIX (2026-12-13, v2): _animate_batch возвращает time.time() при
# ошибке/пропуске — бюджет сбрасывается, пайплайн собирает статику.

import argparse
import hashlib
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

import gs_progress

from gs_cache import mark_stage, run_dir, stage_done
from gs_clips import _prepare_image, build_anim_clip, make_clip
from gs_config import (
    CHANNELS,
    CHANNELS_EN,
    COMMUNITY_TOKEN,
    DONATE,
    EN_YOUTUBE,
    FOLDER,
    KEEP_TMP,
    KEEP_VIDEO,
    PARTNERS,
    TG,
    TG_CHAT,
    THUMB_ON,
    USER_TOKEN,
    USE_KAGGLE,
    YA_API_KEY,
)
from gs_hf_animate import HFAnimSkipped, hf_animate_scenes_batch
from gs_kaggle import KaggleSkipped, animate_scenes_batch as kaggle_animate_scenes_batch
from gs_notify import notify_failure, notify_manual, notify_success
from gs_publish import (
    PublishSkipped,
    VkAmbiguous,
    VK_MODE,
    publish_vk,
    publish_vk_clip,
    send_tg,
    upload_youtube,
)
from gs_render import assemble_and_render
from gs_script import (
    _is_cta,
    make_hashtags,
    make_scenes,
    make_scenes_en,
    make_title,
    make_title_en,
    make_topic,
    make_video_prompt,
)
from gs_state import is_published, mark_failed, mark_published, topic_on_cooldown
from gs_thumbnail import _add_thumb_caption, make_thumbnail
from gs_topics import (
    _pick_fallback_topic,
    holiday_seed,
    read_used_topics,
    save_used_topic,
)

log = logging.getLogger(__name__)


def _setup_logging():
    """Тихий лог: только этапы + важные события.

    Шумные библиотеки (moviepy, still_motion, imageio_ffmpeg, urllib3,
    requests, PIL) — WARNING и выше. Технический print из них
    (SpeechKit:, [Kernels], [WanGP], [MMGP], Hooked to, Async loading,
    Reserved RAM, py.warnings) — отфильтрован. В файл run.log всё
    пишется как есть (на случай разбора).
    """
    for noisy in (
        "moviepy", "PIL", "urllib3", "requests", "still_motion",
        "proglog", "imageio", "matplotlib", "httpx", "gradio_client",
        "imageio_ffmpeg", "py.warnings",
    ):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    import builtins
    _orig_print = builtins.print
    _NOISE_PREFIXES = (
        "SpeechKit:", "moviepy", "py.warnings",
        "[Kernels]", "[WanGP]", "[MMGP]", "[RAM]", "[VRAM]",
        "Hooked to", "Async loading", "Staging ring",
        "Reserved RAM", "Switching to FP16",
    )

    def _clean_print(*args, **kwargs):
        if not args:
            return _orig_print(*args, **kwargs)
        msg = str(args[0])
        if any(msg.startswith(p) for p in _NOISE_PREFIXES):
            return
        _orig_print(*args, **kwargs)

    builtins.print = _clean_print

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[
            logging.FileHandler("run.log", encoding="utf-8"),
            logging.StreamHandler(),
        ],
        force=True,
    )


def _cleanup_output_videos(keep):
    if keep:
        print("Видео сохранены для разбора")
        return
    if KEEP_VIDEO:
        print("Видео сохранены по KEEP_VIDEO=1")
        return
    for p in ("short_ru.mp4", "short_en.mp4"):
        try:
            if os.path.exists(p):
                os.remove(p)
        except Exception as e:
            print(f"Не удалось удалить {p}: {str(e)[:60]}")


def _upscale_anim(paths):
    """Перегоняет HF-клипы (480p) до 1080p: lanczos + unsharp.

    Space отдаёт клипы в 480p (480x848), а финал рендерится в 1080x1920 —
    растяжение в 2,25 раза даёт «мыло». Управление через env:
    ANIM_UPSCALE=on/off, ANIM_UPSCALE_STRENGTH (0.2..1.5, дефолт 0.7).
    Замена на месте (os.replace), любые ошибки возвращают исходный путь —
    апскейл не может уронить прогон.
    """
    if (os.getenv("ANIM_UPSCALE", "on") or "on").strip().lower() in (
            "off", "0", "no", "false"):
        return paths
    try:
        strength = max(0.2, min(1.5, float(os.getenv("ANIM_UPSCALE_STRENGTH") or "0.7")))
    except (TypeError, ValueError):
        strength = 0.7
    try:
        import imageio_ffmpeg
        ff = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        ff = "ffmpeg"
    out = []
    for p in paths or []:
        if not p or not os.path.exists(p):
            out.append(p)
            continue
        try:
            r = subprocess.run(
                [ff, "-i", p], capture_output=True, text=True, timeout=30)
            m = re.search(r"(\d{2,5})x(\d{2,5})", r.stderr or "")
            if not m:
                out.append(p)
                continue
            w, h = int(m.group(1)), int(m.group(2))
            short = min(w, h)
            f = max(1080 / short, 1.0)
            tw = max(2, int(w * f) // 2 * 2)
            th = max(2, int(h * f) // 2 * 2)
            if (tw, th) == (w, h):
                out.append(p)
                continue
            tmp = p + ".up.mp4"
            r2 = subprocess.run(
                [ff, "-y", "-i", p,
                 "-vf", f"scale={tw}:{th}:flags=lanczos,unsharp=5:5:{strength}:5:5:0.0",
                 "-c:v", "libx264", "-crf", "17", "-preset", "veryfast",
                 "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart",
                 tmp],
                capture_output=True, text=True, timeout=300)
            if r2.returncode == 0 and os.path.exists(tmp) and os.path.getsize(tmp) > 1000:
                os.replace(tmp, p)
                print(f"  апскейл: {w}x{h} → {tw}x{th} ({os.path.basename(p)})")
                out.append(p)
            else:
                print(f"  апскейл: ffmpeg код {r2.returncode} — оставляю как есть")
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass
                out.append(p)
        except Exception as e:
            print(f"  апскейл: пропущен ({str(e)[:60]})")
            out.append(p)
    return out


def _animate_batch(items, tmp, t_pipeline):
    if not items:
        return None, t_pipeline

    use_hf = (os.getenv("USE_HF_ANIM", "on") or "on").lower() == "on"
    use_kaggle_var = bool(USE_KAGGLE)
    kaggle_creds = bool(
        (os.getenv("KAGGLE_USERNAME") or "").strip()
        and (os.getenv("KAGGLE_KEY") or "").strip()
    )
    # USE_KAGGLE=off в Variables не должен превращать сбой HF в тихую
    # статику: если Kaggle-секреты есть, пробуем Kaggle как последний
    # шанс. Без секретов animate_scenes_batch сразу бросит KaggleSkipped.
    kaggle_fallback = use_kaggle_var or (use_hf and kaggle_creds)

    if not use_hf and not use_kaggle_var:
        print(
            "Оживление отключено (USE_HF_ANIM=off, USE_KAGGLE=off) — "
            "все сцены останутся статичными"
        )
        return None, t_pipeline

    result = [None] * len(items)

    def _run_kaggle(indices):
        nonlocal t_pipeline
        sub = [items[i] for i in indices]
        t_k = time.time()
        paths = kaggle_animate_scenes_batch(sub, tmp) or []
        paths = _upscale_anim(paths)
        for idx, p in zip(indices, paths):
            if p:
                result[idx] = p
        elapsed = time.time() - t_k
        t_pipeline += elapsed
        print(
            f"Kaggle-батч занял {elapsed / 60:.1f} мин — "
            f"бюджет пайплайна компенсирован"
        )

    def _kaggle_attempt(indices):
        if not kaggle_fallback:
            return
        if not use_kaggle_var:
            print(
                "USE_KAGGLE=off, но Kaggle-секреты заданы — "
                "использую Kaggle как fallback"
            )
        try:
            _run_kaggle(indices)
        except KaggleSkipped as e:
            print(f"Kaggle: пропущен ({e})")
        except Exception as e:
            print(
                f"Kaggle-батч не удался ({type(e).__name__}: {str(e)[:120]})"
            )

    # ── Основной путь: Hugging Face ──────────────────────────
    if use_hf:
        print(f"Оживление: HF Space на {len(items)} кадров")
        t_k = time.time()
        try:
            anim_paths = hf_animate_scenes_batch(items, tmp) or []
            if any(anim_paths):
                anim_paths = _upscale_anim(anim_paths)
                for i, p in enumerate(anim_paths[:len(items)]):
                    if p:
                        result[i] = p
                elapsed = time.time() - t_k
                t_pipeline += elapsed
                print(
                    f"HF-оживление заняло {elapsed / 60:.1f} мин — "
                    f"бюджет пайплайна компенсирован"
                )
                missing = [i for i in range(len(items)) if not result[i]]
                if not missing:
                    return result, t_pipeline
                print(
                    f"HF: оживлено {len(items) - len(missing)}/{len(items)} "
                    f"сцен — остальные пробую Kaggle (fallback)"
                )
                # HF-время не должно съедать окно Kaggle — как и раньше.
                t_pipeline = time.time()
                _kaggle_attempt(missing)
                return (result if any(result) else None), t_pipeline
            print("HF не дал анимаций — пробую Kaggle (fallback)")
        except HFAnimSkipped as e:
            print(f"HF: пропущен ({e}) — пробую Kaggle (fallback)")
        except Exception as e:
            print(
                f"HF-оживление не удалось ({type(e).__name__}: {str(e)[:120]}) — "
                f"пробую Kaggle (fallback)"
            )
        # HF не помог — сбрасываем бюджет, чтобы время ожидания HF
        # не съело окно Kaggle.
        t_pipeline = time.time()

    # ── Fallback: Kaggle ─────────────────────────────────────
    if kaggle_fallback:
        print(
            f"Оживление: Kaggle-батч (fallback) на {len(items)} кадров — "
            f"один запуск ядра"
        )
        _kaggle_attempt(list(range(len(items))))
        return (result if any(result) else None), time.time()

    print(
        "Оживление: ни HF, ни Kaggle не дали анимаций — "
        "все сцены останутся статичными"
    )
    return None, t_pipeline


def _topics_similar(candidate: str, used) -> str | None:
    """Возвращает совпавшую тему из журнала или None.

    Похожесть — по осмысленным словам: если у двух тем совпадает
    хотя бы 2 значимых слова (или >50% слов кандидата), считаем
    темы дубликатами. Стоп-слова и короткие слова (<=4 букв)
    игнорируем, чтобы «мосты» и «мостики» не блокировали, а
    «самые/чтобы/потому» — тем более.
    """
    stop = {
        "что", "как", "почему", "зачем", "если", "когда", "это", "этот",
        "про", "для", "без", "самые", "самый", "какой", "такие", "чтобы",
        "есть", "быть", "были", "будет", "надо", "нужно", "можно",
    }

    def words(s: str) -> set:
        out = set()
        for w in str(s).lower().replace("ё", "е").split():
            w = w.strip(",.!?«»-—:;()\"'")
            if len(w) > 4 and w not in stop:
                out.add(w[:8])  # обрубок корня: «титаны»/«титанов» = одно
        return out

    cand = words(candidate)
    if not cand:
        return None
    for old in used:
        old_w = words(old)
        if not old_w:
            continue
        overlap = cand & old_w
        if len(overlap) >= 2 or len(overlap) / len(cand) > 0.5:
            return str(old)
    return None


# Шаблонные зачины заголовков, которые убивают охваты.
# «А что, если» встречалось в прогонах дважды подряд — модель копирует
# стиль примеров из промта. Фильтр отсекает зачин до ретрая.
_BANNED_STARTS = (
    "а что, если", "а что если", "что, если", "что если",
    "что бы было", "если бы",
)


def _is_template_topic(topic: str) -> bool:
    t = (topic or "").strip().lower().replace("ё", "е")
    t = re.sub(r'^[«"\'\s]+', "", t)
    return any(t.startswith(b) for b in _BANNED_STARTS)


def _make_run_id(topic: str) -> str:
    raw = f"{topic}_{datetime.now(timezone.utc).strftime('%Y%m%d')}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:8]


def main(dry_run: bool = False, stage: str = "all"):
    _setup_logging()

    gs_progress.banner(
        [f"Запуск: {'DRY-RUN' if dry_run else stage}",
         f"Всего этапов: {gs_progress.TOTAL_STEPS}",
         f"HF: {(os.getenv('USE_HF_ANIM', 'on') or 'on').lower()}, "
         f"Kaggle: {'on' if USE_KAGGLE else 'off'}"],
        emoji="🚀",
    )

    with gs_progress.stage(1, "Проверяю секреты", hint="Yandex API + окружение"):
        missing = [
            n
            for n, v in (("YANDEX_API_KEY", YA_API_KEY), ("YANDEX_FOLDER_ID", FOLDER))
            if not v
        ]
        if missing:
            log.error("не заданы секреты: %s", ", ".join(missing))
            raise RuntimeError(f"не заданы секреты: {', '.join(missing)}")

    with gs_progress.stage(2, "Придумываю тему", hint="YandexGPT"):
        used = read_used_topics()
        holiday = holiday_seed()
        if holiday:
            print(
                f"Праздничное окно: {holiday['name']} ({holiday['date']}, через "
                f"{holiday['days_left']} дн.) — тема строится вокруг праздника"
            )
        # Антиповтор: журнал used_topics.txt + ретрай до 3 попыток.
        # Вместо «скипа» прогона просим модель ещё раз — слоты расписания
        # не теряются из-за повтора. v8: добавлен отсев шаблонных зачинов.
        seen = {str(u).strip().lower() for u in used if u}
        topic = None
        candidate = None
        for attempt in range(1, 4):
            candidate = make_topic(used, None, holiday)
            if not candidate:
                print(f"Тема: модель вернула пусто — попытка {attempt}/3")
                continue
            if candidate.strip().lower() in seen:
                print(f"Тема: «{candidate}» уже выходила дословно — "
                      f"подбираю другую ({attempt}/3)")
                continue
            if _is_template_topic(candidate):
                print(f"Тема: «{candidate}» — шаблонный зачин "
                      f"(«а что, если» и подобные) — подбираю другую ({attempt}/3)")
                continue
            clash = _topics_similar(candidate, used)
            if clash:
                print(f"Тема: «{candidate}» похожа на «{clash}» — "
                      f"подбираю другую ({attempt}/3)")
                continue
            if topic_on_cooldown(candidate):
                print(f"Тема: «{candidate}» на кулдауне — подбираю другую "
                      f"({attempt}/3)")
                continue
            topic = candidate
            break
        if topic is None:
            # 3 попытки не дали свежей темы — берём резервный список, чтобы
            # слот расписания не пропал. Редкий случай.
            # НЕ candidate: это мог быть повтор/шаблон/тема на кулдауне.
            topic = _pick_fallback_topic(used) or candidate
            print("Тема: свежих вариантов нет за 3 попытки — беру резервную")
        print("Тема:", topic)

    run_id = _make_run_id(topic)
    try:
        with gs_progress.stage(3, "Пишу сценарий", hint="YandexGPT: промт + сцены"):
            story, master, style, char = make_video_prompt(topic, None, holiday)
            scenes = make_scenes(topic, story, style, char, None, holiday)
            print(f"Сценарий готов: {len(scenes)} сцен")
    except Exception as e:
        log.exception("этап сценария упал")
        print(f"КРИТИЧНО: этап сценария упал — {type(e).__name__}: {e}")
        mark_failed(run_id, "script", str(e))
        try:
            notify_failure(run_id, "script", str(e))
        except Exception as ne:
            log.exception("notify_failure упал: %s", ne)
        return 1

    if not scenes:
        log.error("сценарий пуст — нечего рендерить")
        return 1

    if is_published(run_id):
        print(f"[skip] run {run_id} уже опубликован (topic={topic})")
        return 0

    if topic_on_cooldown(topic):
        print(f"[skip] тема «{topic}» была недавно — выбираю другую")
        return 0

    if stage == "script":
        print("[stage=script] сценарий готов, выхожу")
        gs_progress.banner(
            ["СЦЕНАРИЙ ГОТОВ",
             f"Тема: {topic}",
             f"Сцен: {len(scenes)}",
             "stage=script — рендер и публикация пропущены"],
            emoji="📝",
        )
        return 0

    failures = []
    tmp_ru = tempfile.mkdtemp()
    tmp_en = None
    crashed = False
    published_any = False
    manual_publications = []
    ambiguous_publications = []
    # Видео в VK уже загружено (publish_vk отработал хотя бы частично):
    # нужно отдельно от подтверждённой публикации, чтобы clip-фолбэк
    # не загрузил вторую копию ролика в группу.
    vk_video_uploaded = False
    anim_paths = None
    clips = []
    clips_en = []
    current_stage = "init"

    youtube_ready = False
    yt_video = None
    yt_title = None
    yt_desc = None
    yt_tags = None
    yt_lang = "en"

    try:
        PIPELINE_BUDGET_SEC = max(
            120, int(os.getenv("PIPELINE_BUDGET_SEC") or "1800")
        )
    except (TypeError, ValueError):
        PIPELINE_BUDGET_SEC = 1800
    t_pipeline = time.time()

    try:
        # ── ЭТАП 4: картинки ─────────────────────────────────────
        current_stage = "images"
        items_ru = []
        with gs_progress.stage(4, "Рисую картинки",
                               hint=f"Alice AI: {len(scenes)} кадров, ~4 сек на кадр"):
            for i, s in enumerate(scenes):
                if time.time() - t_pipeline > PIPELINE_BUDGET_SEC:
                    log.warning(
                        "пайплайн: бюджет %d с исчерпан, пропускаем сцены %d..%d",
                        PIPELINE_BUDGET_SEC,
                        i,
                        len(scenes) - 1,
                    )
                    print(
                        f"Пайплайн: бюджет {PIPELINE_BUDGET_SEC} с исчерпан — "
                        f"сцены {i + 1}/{len(scenes)} не генерим"
                    )
                    break
                reuse = None
                if i == len(scenes) - 1 and i > 0 and _is_cta(s):
                    reuse = os.path.join(tmp_ru, f"img{i - 1}.png")
                img = _prepare_image(s, i, tmp_ru, style, master, reuse)
                prompt = f"{s.get('prompt') or master}, {master}, {style}"
                items_ru.append((img, prompt))

        # ── ЭТАП 5: оживление (HF → Kaggle fallback) ─────────────
        current_stage = "animate"
        with gs_progress.stage(5, "Оживляю (HF → Kaggle fallback)",
                               hint="HF Space: ~30–40 сек/сцену; Kaggle: ~30 мин если HF не сработал"):
            anim_paths, t_pipeline = _animate_batch(items_ru, tmp_ru, t_pipeline)
            if anim_paths:
                print(f"Анимация: {sum(1 for p in anim_paths if p)} клипов")
            else:
                gs_progress.warn(
                    "Ни HF, ни Kaggle не дали анимаций — "
                    "все сцены останутся статичными"
                )

        # ── ЭТАП 6: сборка клипов ────────────────────────────────
        current_stage = "clips"
        with gs_progress.stage(6, "Собираю клипы",
                               hint="Ken Burns + субтитры + тизеры + анимации"):
            clips_by_idx = {}
            for i, s in enumerate(scenes):
                if time.time() - t_pipeline > PIPELINE_BUDGET_SEC:
                    log.warning(
                        "пайплайн: бюджет %d с исчерпан, пропускаем сцены %d..%d",
                        PIPELINE_BUDGET_SEC,
                        i,
                        len(scenes) - 1,
                    )
                    print(
                        f"Пайплайн: бюджет {PIPELINE_BUDGET_SEC} с исчерпан — "
                        f"сцены {i + 1}/{len(scenes)} не генерим"
                    )
                    break
                if i == len(scenes) - 1 and i > 0 and _is_cta(s):
                    reuse = os.path.join(tmp_ru, f"img{i - 1}.png")
                else:
                    reuse = None
                clip = make_clip(
                    s,
                    i,
                    tmp_ru,
                    style,
                    master,
                    reuse_image=reuse,
                    is_last=(i == len(scenes) - 1),
                )
                clips_by_idx[i] = clip
            clips = [clips_by_idx[i] for i in sorted(clips_by_idx)]
            if not clips:
                log.error("пайплайн: бюджет исчерпан до первой сцены — рендерить нечего")
                raise RuntimeError("бюджет пайплайна исчерпан до первой сцены")

            for i, ap in enumerate(anim_paths or []):
                if not ap or i >= len(clips):
                    continue
                old = clips[i]
                try:
                    clips[i] = build_anim_clip(
                        ap,
                        scenes[i]["text"],
                        tmp_ru,
                        old,
                        hook_text=scenes[i].get("hook") if i == 0 else None,
                        cap_index=i,
                        is_last=(i == len(scenes) - 1),
                    )
                    try:
                        old.close()
                    except Exception:
                        pass
                    print(f"Сцена {i + 1}: анимация подменена")
                except Exception as e:
                    print(f"Анимация сцены {i + 1} не собралась ({e}) — статика")

        # ── ЭТАП 7: русское видео ────────────────────────────────
        with gs_progress.stage(7, "Собираю русское видео",
                               hint="ffmpeg: склейка + музыка + голос + обложка"):
            current_stage = "render_ru"
            ru_out = str(run_dir(run_id) / "short_ru.mp4")
            if stage_done(run_id, "render_ru") and os.path.exists(ru_out):
                print(f"[cache] render_ru уже готов — использую {ru_out}")
                shutil.copyfile(ru_out, "short_ru.mp4")
            else:
                assemble_and_render(clips, tmp_ru, "short_ru.mp4")
                shutil.copyfile("short_ru.mp4", ru_out)
                mark_stage(run_id, "render_ru")
            print("Русская версия готова: short_ru.mp4")

            thumb_base = None
            if THUMB_ON:
                try:
                    thumb_base = make_thumbnail(
                        topic,
                        char,
                        master,
                        style,
                        tmp_ru,
                        fallback_image=os.path.join(tmp_ru, "img0.png"),
                    )
                except Exception as e:
                    log.warning("обложка не собралась: %s", e)
                    print(f"Обложка не собралась ({str(e)[:80]})")

            title_ru = make_title(topic)
            tags_ru = make_hashtags(topic, "ru")
            desc = (
                f"{topic}\n\nПодпишись, чтобы не пропустить новые факты!\n\n{CHANNELS}"
            )
            if DONATE:
                desc += f"\n\nПоддержать: {DONATE}"
            if PARTNERS:
                desc += f"\n\n{PARTNERS}"
            desc += "\n\n" + tags_ru

        yt_env = (os.getenv("YT_UPLOAD", "on") or "on").lower() == "on"
        yt_ready = all(
            (os.environ.get(k) or "").strip()
            for k in ("YT_REFRESH_TOKEN", "YT_CLIENT_ID", "YT_CLIENT_SECRET")
        )
        platforms = {
            p.strip().lower()
            for p in (os.getenv("PLATFORMS") or "vk,telegram,youtube").split(",")
            if p.strip()
        }

        en_wanted = (
            EN_YOUTUBE
            and yt_env
            and yt_ready
            and "youtube" in platforms
        )

        # ── ЭТАП 8: английское видео ─────────────────────────────
        gs_progress.step(8, "Собираю английское видео (для YouTube)",
                         hint="EN-перевод + рендер: нужно для YouTube")

        if not en_wanted:
            reasons = []
            if not EN_YOUTUBE:
                reasons.append("EN_YOUTUBE=off")
            if not yt_env:
                reasons.append("YT_UPLOAD=off")
            if not yt_ready:
                reasons.append("нет YT_* токенов")
            if "youtube" not in platforms:
                reasons.append("'youtube' не в PLATFORMS")
            print(
                "EN-версия: не собирается ("
                + ", ".join(reasons)
                + ") — YouTube будет пропущен, русская версия в YouTube не идёт"
            )

        if en_wanted:
            try:
                scenes_en = make_scenes_en(scenes)
                if not scenes_en:
                    log.warning(
                        "make_scenes_en вернул пусто — YouTube пропущен "
                        "(русскую версию в YouTube не публикуем)"
                    )
                    print(
                        "YouTube: пропущен — EN-перевод сцен не получен, "
                        "русскую версию в YouTube не публикуем"
                    )
                elif time.time() - t_pipeline > PIPELINE_BUDGET_SEC:
                    log.warning("пайплайн: бюджет исчерпан — EN-версию пропускаем")
                    print(
                        "YouTube: пропущен — бюджет пайплайна исчерпан до EN, "
                        "русскую версию в YouTube не публикуем"
                    )
                else:
                    tmp_en = tempfile.mkdtemp()
                    clips_en = []
                    en_aborted = False
                    for i, s in enumerate(scenes_en):
                        if time.time() - t_pipeline > PIPELINE_BUDGET_SEC:
                            en_aborted = True
                            log.warning(
                                "пайплайн: бюджет исчерпан — EN прерываю на сцене %d", i
                            )
                            print(f"EN-версия: прервана по бюджету на сцене {i + 1}")
                            break
                        if i == len(scenes_en) - 1 and i > 0 and _is_cta(s):
                            reuse_en = os.path.join(tmp_ru, f"img{i - 1}.png")
                        else:
                            reuse_en = os.path.join(tmp_ru, f"img{i}.png")
                        clips_en.append(
                            make_clip(
                                s,
                                i,
                                tmp_en,
                                style,
                                master,
                                reuse_image=reuse_en,
                                lang="en",
                                is_last=(i == len(scenes_en) - 1),
                            )
                        )
                    if en_aborted:
                        for c in clips_en:
                            try:
                                c.close()
                            except Exception:
                                pass
                        clips_en = []
                        print(
                            "YouTube: пропущен — EN-версия прервана по бюджету, "
                            "русскую версию в YouTube не публикуем"
                        )
                    else:
                        for i, ap in enumerate(anim_paths or []):
                            if not ap or i >= len(clips_en):
                                continue
                            old_en = clips_en[i]
                            try:
                                clips_en[i] = build_anim_clip(
                                    ap,
                                    scenes_en[i]["text"],
                                    tmp_en,
                                    old_en,
                                    cap_index=i,
                                    is_last=(i == len(scenes_en) - 1),
                                    lang="en",
                                )
                                try:
                                    old_en.close()
                                except Exception:
                                    pass
                            except Exception as e:
                                print(
                                    f"EN: анимация сцены {i + 1} не собралась ({e}) — статика"
                                )
                        current_stage = "render_en"
                        en_out = str(run_dir(run_id) / "short_en.mp4")
                        if stage_done(run_id, "render_en") and os.path.exists(en_out):
                            print(f"[cache] render_en уже готов — использую {en_out}")
                            shutil.copyfile(en_out, "short_en.mp4")
                        else:
                            assemble_and_render(clips_en, tmp_en, "short_en.mp4")
                            shutil.copyfile("short_en.mp4", en_out)
                            mark_stage(run_id, "render_en")
                        yt_video, yt_lang = "short_en.mp4", "en"
                        yt_title = make_title_en(topic)
                        yt_tags = make_hashtags(topic, "en")
                        yt_desc = (
                            f"{yt_title}\n\nSubscribe for more amazing facts!\n\n{CHANNELS_EN}"
                        )
                        if DONATE:
                            yt_desc += f"\n\nSupport: {DONATE}"
                        if PARTNERS:
                            yt_desc += f"\n\n{PARTNERS}"
                        yt_desc += "\n\n" + yt_tags
                        youtube_ready = True
                        print("Английская версия готова: short_en.mp4")
            except Exception as e:
                log.exception("EN-версия не собралась — YouTube пропущен")
                print(
                    f"YouTube: пропущен — EN-версия не собралась "
                    f"({type(e).__name__}: {str(e)[:120]}), "
                    f"русскую версию в YouTube не публикуем"
                )

        if en_wanted and youtube_ready:
            gs_progress.ok(8, "Собираю английское видео (для YouTube)")
        elif en_wanted and not youtube_ready:
            gs_progress.skip(8, "Собираю английское видео (для YouTube)",
                             reason="EN не собралось — YouTube пропущен")
        else:
            gs_progress.skip(8, "Собираю английское видео (для YouTube)",
                             reason="EN не требуется (EN_YOUTUBE=off / нет токенов / YouTube не в PLATFORMS)")

        thumb_ru = (
            _add_thumb_caption(thumb_base, tmp_ru, title_ru, "ru")
            if thumb_base
            else None
        )
        thumb_en = None
        if youtube_ready and thumb_base and tmp_en:
            thumb_en = _add_thumb_caption(thumb_base, tmp_en, yt_title, "en")

        def _try_publish(name, fn, *args, **kwargs):
            """Статус публикации: ok / manual / ambiguous / skipped / failed.

            Успех (published_any/mark_published) даёт только подтверждённая
            публикация ok. manual и ambiguous не считаются успехом и не
            блокируют повтор.
            """
            try:
                res = fn(*args, **kwargs)
                if res == "manual":
                    # Видео загружено, но VK не принял shortVideo.* / wallpost:
                    # публикация не завершена автоматически. Не пишем «OK»,
                    # чтобы в логе и уведомлении не было ложного «всё вышло».
                    manual_publications.append(name)
                    print(
                        f"{name}: ВРУЧНУЮ — видео загружено, но публикацию "
                        f"нужно завершить вручную"
                    )
                    return "manual"
                print(f"{name}: OK")
                return "ok"
            except PublishSkipped as e:
                log.info("%s: пропущено — %s", name, e)
                print(f"{name}: пропущено — {e}")
                return "skipped"
            except VkAmbiguous as e:
                ambiguous_publications.append(name)
                print(f"{name}: НЕЯСНО — {e} (публикация не подтверждена)")
                return "ambiguous"
            except Exception as e:
                log.exception("%s: ОШИБКА", name)
                failures.append(f"{name}: {e}")
                return "failed"

        gs_progress.step(9, "Публикую",
                         hint=f"платформы: {', '.join(sorted(platforms)) or 'нет'}")

        current_stage = "publish"
        if stage in ("all", "publish") and not dry_run:
            if youtube_ready:
                yt_thumb = thumb_en
                if _try_publish(
                    "YouTube",
                    upload_youtube,
                    yt_video,
                    yt_title,
                    yt_desc,
                    yt_tags,
                    yt_lang,
                    yt_thumb,
                ) == "ok":
                    published_any = True
            elif "youtube" in platforms:
                print(
                    "YouTube: пропущен — нет готовой EN-версии "
                    "(русская версия в YouTube не публикуется)"
                )

            if "vk" in platforms and COMMUNITY_TOKEN:
                vk_status = _try_publish(
                    "VK", publish_vk, "short_ru.mp4", title_ru, desc)
                if vk_status == "ok":
                    published_any = True
                if vk_status in ("ok", "manual", "ambiguous"):
                    vk_video_uploaded = True
            elif "vk" in platforms:
                print("VK: пропущен (нет VK_COMMUNITY_TOKEN)")

            # VK_MODE=clip: publish_vk уже публикует Клип. Отдельный пункт
            # vk_clip дал бы второй клип — пропускаем дубль.
            vk_clip_duplicate = (
                VK_MODE == "clip" and "vk" in platforms and bool(COMMUNITY_TOKEN)
            )
            if "vk_clip" in platforms:
                if vk_clip_duplicate:
                    print("VK Clip: пропущен — VK_MODE=clip, клип уже "
                          "публикуется через 'vk'")
                elif USER_TOKEN:
                    if _try_publish(
                        "VK Clip", publish_vk_clip, "short_ru.mp4", title_ru, desc,
                        manual_fallback=not vk_video_uploaded,
                    ) == "ok":
                        published_any = True
                else:
                    print("VK Clip: пропущен (нет VK_USER_TOKEN)")

            if "telegram" in platforms and TG and TG_CHAT:
                if _try_publish("Telegram", send_tg, "short_ru.mp4", desc) == "ok":
                    published_any = True
            elif "telegram" in platforms:
                print("Telegram: пропущен (нет TG_BOT_TOKEN / TG_CHAT_ID)")
        else:
            print("[dry-run / stage] публикация пропущена")

        if published_any:
            mark_published(run_id, topic)
            notify_success(
                run_id, topic,
                manual=manual_publications or None,
                ambiguous=ambiguous_publications or None,
            )

        if stage in ("all", "publish") and not dry_run:
            if published_any:
                gs_progress.ok(9, "Публикую")
            elif failures:
                gs_progress.fail(9, "Публикую",
                                 err="; ".join(str(f)[:100] for f in failures))
            elif manual_publications or ambiguous_publications:
                parts = []
                if manual_publications:
                    parts.append("вручную: " + ", ".join(manual_publications))
                if ambiguous_publications:
                    parts.append("не подтверждено: " + ", ".join(ambiguous_publications))
                gs_progress.fail(
                    9, "Публикую",
                    err="нет подтверждённых публикаций; " + "; ".join(parts),
                )
            else:
                gs_progress.skip(9, "Публикую", reason="все платформы пропущены")
        else:
            gs_progress.skip(9, "Публикую", reason="dry-run / stage != publish")

    except Exception as e:
        log.exception("пайплайн упал")
        print(f"КРИТИЧНО: пайплайн упал — {type(e).__name__}: {e}")
        crashed = True
        mark_failed(run_id, current_stage, str(e))
        try:
            notify_failure(run_id, current_stage, str(e))
        except Exception as ne:
            log.exception("notify_failure упал: %s", ne)
    finally:
        for c in clips + clips_en:
            try:
                c.close()
            except Exception:
                pass
        _cleanup_output_videos(
            keep=(not published_any) or bool(failures)
            or bool(manual_publications) or bool(ambiguous_publications)
        )
        if not KEEP_TMP:
            shutil.rmtree(tmp_ru, ignore_errors=True)
            if tmp_en:
                shutil.rmtree(tmp_en, ignore_errors=True)
        if published_any:
            try:
                save_used_topic(topic)
            except Exception as e:
                log.exception("save_used_topic упал: %s", e)
                print(f"Журнал тем: не удалось сохранить ({type(e).__name__}: {e})")

    if crashed or not published_any:
        log.error("успешных публикаций нет: failures=%s", failures)
        title = "ПУБЛИКАЦИЙ НЕТ"
        if manual_publications and ambiguous_publications:
            title = "ПУБЛИКАЦИЙ НЕТ — НУЖНО ЗАВЕРШИТЬ И ПРОВЕРИТЬ ВРУЧНУЮ"
        elif manual_publications:
            title = "ПУБЛИКАЦИЙ НЕТ — НУЖНО ЗАВЕРШИТЬ ВРУЧНУЮ"
        elif ambiguous_publications:
            title = "ПУБЛИКАЦИЙ НЕТ — СТАТУС НЕ ПОДТВЕРЖДЁН"
        details = [
            title,
            f"Тема: {topic}",
            f"run_id: {run_id}",
            f"Ошибки: {failures or 'см. лог выше'}",
        ]
        if manual_publications:
            details.append(f"Завершить вручную: {', '.join(manual_publications)}")
        if ambiguous_publications:
            details.append(f"Статус не подтверждён: {', '.join(ambiguous_publications)}")
        gs_progress.banner(details, emoji="❌")
        if not crashed:
            try:
                notify_failure(
                    run_id,
                    current_stage,
                    f"нет успешных публикаций (failures={failures})",
                )
            except Exception as e:
                log.exception("notify_failure упал: %s", e)
        if manual_publications or ambiguous_publications:
            try:
                notify_manual(
                    run_id, topic,
                    manual=manual_publications or None,
                    ambiguous=ambiguous_publications or None,
                )
            except Exception as e:
                log.exception("notify_manual упал: %s", e)
        return 1
    if failures:
        log.warning("частичный успех: %s", failures)
        details = [
            "ГОТОВО, НО С ОШИБКАМИ",
            f"Тема: {topic}",
            f"run_id: {run_id}",
            f"Ошибки: {failures}",
        ]
        if manual_publications:
            details.append(f"Завершить вручную: {', '.join(manual_publications)}")
        if ambiguous_publications:
            details.append(f"Статус не подтверждён: {', '.join(ambiguous_publications)}")
        gs_progress.banner(details, emoji="⚠️")
    elif manual_publications or ambiguous_publications:
        if ambiguous_publications:
            title = "ОПУБЛИКОВАНО, НО ЕСТЬ НЕЯСНЫЕ ПУБЛИКАЦИИ"
            emoji = "⚠️"
        else:
            title = "ОПУБЛИКОВАНО, НО НУЖНО ВРУЧНУЮ"
            emoji = "📝"
        log.info(
            "опубликовано; требуется ручное завершение: manual=%s, ambiguous=%s",
            manual_publications, ambiguous_publications,
        )
        details = [
            title,
            f"Тема: {topic}",
            f"run_id: {run_id}",
        ]
        if manual_publications:
            details.append(f"Завершить вручную: {', '.join(manual_publications)}")
        if ambiguous_publications:
            details.append(f"Статус не подтверждён: {', '.join(ambiguous_publications)}")
        gs_progress.banner(details, emoji=emoji)
    else:
        log.info("всё опубликовано")
        gs_progress.banner(
            ["ВСЁ ОПУБЛИКОВАНО",
             f"Тема: {topic}",
             f"run_id: {run_id}",
             "Ролик вышел во все платформы"],
            emoji="🎉",
        )
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="без публикации")
    parser.add_argument(
        "--stage",
        default="all",
        choices=["all", "script", "publish"],
        help="какую стадию выполнять",
    )
    args = parser.parse_args()
    sys.exit(main(dry_run=args.dry_run, stage=args.stage))
