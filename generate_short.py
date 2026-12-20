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
#     Kaggle. Исторически перед fallback бюджет сбрасывался
#     (time.time()); с v17 сброс действует только без абсолютного
#     дедлайна — в пайплайне передан deadline_ts, и бюджет за него
#     не выходит.
#
# FIX (2026-12-20, v17):
#   * USE_KAGGLE — трёхзначный (off/0/false/no → запрещён; on/1/true/yes →
#     при секретах; не задано → авто: fallback только при use_hf+секретах).
#     Читается из сырого env в _kaggle_policy на момент вызова.
#   * Абсолютный дедлайн пайплайна: _pipeline_deadline(st) =
#     t_pipeline + budget_sec; передаётся в gs_api/gs_hf_image/gs_llm и
#     _animate_batch; стадии проверяют остаток до сетевых вызовов,
#     обложки и финального рендера. Английская версия и так проверяет
#     бюджет между сценами, а t_pipeline больше не откатывается вперёд.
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
import inspect
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import gs_dotenv
gs_dotenv.load_env_file()  # .env: override=False, тихий no-op если файла/пакета нет

import gs_api
import gs_progress

from gs_cache import mark_stage, run_dir, stage_done
from gs_clips import _prepare_image, build_anim_clip, make_clip
from gs_env import env_bool
from gs_redact import redact
from gs_config import (
    CHANNELS,
    CHANNELS_EN,
    COMMUNITY_TOKEN,
    DONATE,
    EN_YOUTUBE,
    FOLDER,
    KEEP_TMP,
    KEEP_VIDEO,
    MAX_TOTAL_SEC,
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
from gs_render import assemble_and_render, base_timeline_seconds
from gs_script import (
    _fit_scene_text,
    _is_cta,
    make_hashtags,
    make_scenes,
    make_scenes_en,
    make_title,
    make_title_en,
    make_topic,
    make_video_prompt,
)
from gs_state import (is_platform_published, is_published, mark_failed, mark_published,
                      record_publication, topic_on_cooldown)
from gs_thumbnail import _add_thumb_caption, make_thumbnail
from gs_topics import (
    _pick_fallback_topic,
    holiday_seed,
    read_used_topics,
    save_used_topic,
)
from gs_utils import plain_text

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
        safe_args = tuple(redact(a) for a in args)
        _orig_print(*safe_args, **kwargs)

    builtins.print = _clean_print

    logging.basicConfig(
        level=logging.INFO,
        handlers=[
            logging.FileHandler("run.log", encoding="utf-8"),
            logging.StreamHandler(),
        ],
        force=True,
    )
    fmt = _RedactingFormatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    for handler in logging.getLogger().handlers:
        handler.setFormatter(fmt)


class _RedactingFormatter(logging.Formatter):
    """Маскирует секреты, включая traceback в exc_text."""

    def format(self, record):
        return redact(super().format(record))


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
    if not env_bool("ANIM_UPSCALE", True):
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


# Минимальный остаток до абсолютного дедлайна пайплайна (с), с которым
# ещё имеет смысл начинать сетевой этап/оживление. Трата времени на
# попытку с остатком меньше порога только выходит за лимит.
_MIN_PIPELINE_LEFT = 5.0


def _kaggle_policy(use_hf):
    """Трёхзначная логика USE_KAGGLE по сырому env на момент вызова.

    Возвращает (kaggle_enabled, kaggle_fallback):
      * off/0/false/no  — Kaggle запрещён полностью (даже с секретами);
      * on/1/true/yes   — разрешён, только если есть KAGGLE_USERNAME+KEY;
      * не задано/пусто — авто: fallback допустим лишь если use_hf и секреты.
    """
    raw = (os.getenv("USE_KAGGLE") or "").strip().lower()
    creds = bool(
        (os.getenv("KAGGLE_USERNAME") or "").strip()
        and (os.getenv("KAGGLE_KEY") or "").strip()
    )
    if raw in ("off", "0", "false", "no"):
        return False, False
    if raw in ("on", "1", "true", "yes"):
        return bool(creds), bool(creds)
    return False, bool(use_hf and creds)


def _kaggle_mode_label():
    """Подпись для баннера: on / off / auto (сырой USE_KAGGLE)."""
    raw = (os.getenv("USE_KAGGLE") or "").strip().lower()
    if raw in ("off", "0", "false", "no"):
        return "off"
    if raw in ("on", "1", "true", "yes"):
        return "on"
    return "auto"


def _accepts_deadline(fn) -> bool:
    """Принимает ли функция keyword deadline_ts (или **kwargs)."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "deadline_ts" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def _animate_batch(items, tmp, t_pipeline, *, deadline_ts=None):
    """Оживление: HF Space → (fallback) Kaggle.

    deadline_ts (абсолютный epoch-дедлайн пайплайна) опционален: без него
    поведение прежнее (elapsed HF/Kaggle прибавляется к t_pipeline, перед
    Kaggle бюджет сбрасывается). С ним HF/Kaggle не запускаются, если до
    дедлайна меньше _MIN_PIPELINE_LEFT секунд, а t_pipeline НЕ изменяется
    вовсе: дедлайн остаётся привязан к старту пайплайна, и потраченное на
    анимацию время не сдвигает лимит для следующих стадий.
    """
    if not items:
        return None, t_pipeline

    use_hf = env_bool("USE_HF_ANIM", True)
    use_kaggle_var, kaggle_fallback = _kaggle_policy(use_hf)

    if not use_hf and not use_kaggle_var:
        print(
            "Оживление отключено (USE_HF_ANIM=off, USE_KAGGLE=off) — "
            "все сцены останутся статичными"
        )
        return None, t_pipeline

    def _anim_left():
        if deadline_ts is None:
            return None
        return deadline_ts - time.time()

    def _anim_expired(margin=_MIN_PIPELINE_LEFT):
        left = _anim_left()
        return left is not None and left < margin

    def _call_anim(fn, sub):
        # deadline_ts передаём только тем реализациям, что его принимают:
        # обёртки/моки с сигнатурой (items, out_dir) не ломаем.
        if deadline_ts is not None and _accepts_deadline(fn):
            return fn(sub, tmp, deadline_ts=deadline_ts)
        return fn(sub, tmp)

    if _anim_expired():
        print(
            "Оживление: дедлайн пайплайна истёк — HF/Kaggle не запускаю"
        )
        return None, t_pipeline

    result = [None] * len(items)

    def _run_kaggle(indices):
        nonlocal t_pipeline
        sub = [items[i] for i in indices]
        t_k = time.time()
        paths = _call_anim(kaggle_animate_scenes_batch, sub) or []
        paths = _upscale_anim(paths)
        for idx, p in zip(indices, paths):
            if p:
                result[idx] = p
        elapsed = time.time() - t_k
        # С абсолютным дедлайном t_pipeline не трогаем: elapsed не должен
        # сдвигать старт/дедлайн для последующих стадий.
        if deadline_ts is None:
            t_pipeline += elapsed
        print(
            f"Kaggle-батч занял {elapsed / 60:.1f} мин — "
            f"бюджет пайплайна компенсирован"
        )

    def _kaggle_attempt(indices):
        if not kaggle_fallback or not indices:
            return
        if _anim_expired():
            print("Kaggle: дедлайн пайплайна истёк — fallback не запускаю")
            return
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
        if _anim_expired():
            print("HF: дедлайн пайплайна истёк — HF-оживление не запускаю")
        else:
            print(f"Оживление: HF Space на {len(items)} кадров")
            t_k = time.time()
            try:
                anim_paths = _call_anim(hf_animate_scenes_batch, items) or []
                if any(anim_paths):
                    anim_paths = _upscale_anim(anim_paths)
                    for i, p in enumerate(anim_paths[:len(items)]):
                        if p:
                            result[i] = p
                    elapsed = time.time() - t_k
                    # С абсолютным дедлайном t_pipeline не увеличиваем:
                    # HF-время не продлевает лимит пайплайна.
                    if deadline_ts is None:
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
                    # Без абсолютного дедлайна — прежний сброс окна Kaggle.
                    # С дедлайном t_pipeline не трогаем: дедлайн остаётся
                    # привязан к старту пайплайна.
                    if deadline_ts is None:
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
            if deadline_ts is None:
                # HF не помог — прежний сброс бюджета, чтобы время
                # ожидания HF не съело окно Kaggle.
                t_pipeline = time.time()
            # С абсолютным дедлайном t_pipeline не меняем: потраченное
            # HF-время не сдвигает абсолютный лимит.

    # ── Fallback: Kaggle ─────────────────────────────────────
    if kaggle_fallback:
        if _anim_expired():
            print("Kaggle: дедлайн пайплайна истёк — fallback не запускаю")
        else:
            print(
                f"Оживление: Kaggle-батч (fallback) на {len(items)} кадров — "
                f"один запуск ядра"
            )
            _kaggle_attempt(list(range(len(items))))
            if deadline_ts is None:
                return (result if any(result) else None), time.time()
            return (result if any(result) else None), t_pipeline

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


@dataclass
class _RunState:
    """Состояние одного прогона, разделяемое между этапами main()."""

    topic: str = ""
    run_id: str = ""
    scenes: list = field(default_factory=list)
    story: str = ""
    master: str = ""
    style: str = ""
    char: str = ""
    failures: list = field(default_factory=list)
    manual_publications: list = field(default_factory=list)
    ambiguous_publications: list = field(default_factory=list)
    published_any: bool = False
    vk_video_uploaded: bool = False
    publication_results: dict = field(default_factory=dict)
    current_stage: str = "init"
    tmp_ru: str = ""
    tmp_en: str | None = None
    clips: list = field(default_factory=list)
    clips_en: list = field(default_factory=list)
    anim_paths: list | None = None
    items_ru: list = field(default_factory=list)
    t_pipeline: float = 0.0
    budget_sec: int = 1800
    thumb_base: object = None
    thumb_ru: object = None
    thumb_en: object = None
    title_ru: str = ""
    tags_ru: str = ""
    desc: str = ""
    youtube_ready: bool = False
    yt_video: str | None = None
    yt_title: str | None = None
    yt_desc: str | None = None
    yt_tags: str | None = None
    yt_lang: str = "ru"
    stage: str = "all"
    dry_run: bool = False
    crashed: bool = False


@dataclass
class _PlatformPlan:
    yt_env: bool = False
    yt_ready: bool = False
    platforms: set = field(default_factory=set)
    en_wanted: bool = False


def _check_secrets():
    missing = [
        n
        for n, v in (("YANDEX_API_KEY", YA_API_KEY), ("YANDEX_FOLDER_ID", FOLDER))
        if not v
    ]
    if missing:
        log.error("не заданы секреты: %s", ", ".join(missing))
        raise RuntimeError(f"не заданы секреты: {', '.join(missing)}")


def _choose_topic(used, holiday):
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
    return topic


def _write_script(topic, holiday):
    story, master, style, char = make_video_prompt(topic, None, holiday)
    scenes = make_scenes(topic, story, style, char, None, holiday)
    print(f"Сценарий готов: {len(scenes)} сцен")
    return scenes, story, master, style, char


def _effective_platforms(plan) -> set:
    """Платформы, на которых в этом прогоне реально возможна публикация.

    Нужна, чтобы неподключённая платформа (например youtube без токенов)
    не считалась «недопубликованной» и не блокировала ранний выход.
    """
    if plan is None:
        return set()
    platforms = {
        str(p).strip().lower()
        for p in (getattr(plan, "platforms", None) or ())
        if str(p).strip()
    }
    out = set()
    if ("youtube" in platforms and getattr(plan, "yt_env", False)
            and getattr(plan, "yt_ready", False)):
        out.add("youtube")
    if "vk" in platforms and COMMUNITY_TOKEN:
        out.add("vk")
    if "vk_clip" in platforms and USER_TOKEN:
        # VK_MODE=clip и загруженный vk-видео дают клип через платформу vk
        if not (VK_MODE == "clip" and "vk" in out):
            out.add("vk_clip")
    if "telegram" in platforms and TG and TG_CHAT:
        out.add("telegram")
    return out


def _early_exit_code(run_id, topic, scenes, stage, plan=None):
    if not scenes:
        log.error("сценарий пуст — нечего рендерить")
        return 1

    platforms = sorted(_effective_platforms(plan))
    partial_resume = False
    if platforms:
        pending = [p for p in platforms if not is_platform_published(run_id, p)]
        if not pending:
            print(f"[skip] run {run_id} уже опубликован на всех платформах "
                  f"({', '.join(platforms)})")
            return 0
        if len(pending) < len(platforms) or is_published(run_id):
            # Частичный успех: часть платформ уже ok — повторно туда не
            # публикуем, но и не блокируем остальные cooldown-ом темы.
            partial_resume = True
            done = [p for p in platforms if p not in pending]
            print(f"[resume] run {run_id}: уже опубликовано "
                  f"({', '.join(done) or 'частично'}); допубликовываю: "
                  f"{', '.join(pending)}")

    if not partial_resume:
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
    return None


def _pipeline_budget_sec():
    try:
        return max(
            120, int(os.getenv("PIPELINE_BUDGET_SEC") or "1800")
        )
    except (TypeError, ValueError):
        return 1800


def _pipeline_deadline(st: _RunState) -> float:
    """Абсолютный дедлайн прогона (epoch-секунды): старт + бюджет."""
    return float(st.t_pipeline) + float(st.budget_sec)


def _pipeline_left(st: _RunState) -> float:
    """Сколько секунд осталось до абсолютного дедлайна (может быть < 0)."""
    return _pipeline_deadline(st) - time.time()


def _stage_images(st: _RunState):
    st.items_ru = []
    deadline = _pipeline_deadline(st)
    # gs_clips не принимает deadline_ts: объявляем абсолютный дедлайн в
    # gs_api, чтобы _flux_safe/перевод/gpt не ретраили за его пределами.
    gs_api.set_pipeline_deadline(deadline)
    try:
        for i, s in enumerate(st.scenes):
            if _pipeline_left(st) < _MIN_PIPELINE_LEFT:
                log.warning(
                    "пайплайн: бюджет %d с исчерпан, пропускаем сцены %d..%d",
                    st.budget_sec,
                    i,
                    len(st.scenes) - 1,
                )
                print(
                    f"Пайплайн: бюджет {st.budget_sec} с исчерпан — "
                    f"сцены {i + 1}/{len(st.scenes)} не генерим"
                )
                break
            reuse = None
            if i == len(st.scenes) - 1 and i > 0 and _is_cta(s):
                reuse = os.path.join(st.tmp_ru, f"img{i - 1}.png")
            if _accepts_deadline(_prepare_image):
                img = _prepare_image(s, i, st.tmp_ru, st.style, st.master, reuse,
                                     deadline_ts=deadline)
            else:
                img = _prepare_image(s, i, st.tmp_ru, st.style, st.master, reuse)
            prompt = f"{s.get('prompt') or st.master}, {st.master}, {st.style}"
            st.items_ru.append((img, prompt))
    finally:
        gs_api.set_pipeline_deadline(None)


def _stage_animate(st: _RunState):
    st.anim_paths, st.t_pipeline = _animate_batch(
        st.items_ru, st.tmp_ru, st.t_pipeline,
        deadline_ts=_pipeline_deadline(st),
    )
    if st.anim_paths:
        print(f"Анимация: {sum(1 for p in st.anim_paths if p)} клипов")
    else:
        gs_progress.warn(
            "Ни HF, ни Kaggle не дали анимаций — "
            "все сцены останутся статичными"
        )


_FIT_MIN_WORDS = 5
_FIT_MARGIN_SEC = 0.15
_FIT_MAX_ROUNDS = 24


def _fit_clips_duration(st: _RunState, clips, scenes, tmp, lang="ru"):
    """Подгоняет длительность клипов под MAX_TOTAL_SEC до рендера.

    Проверяет фактический хронометраж по длительностям TTS-сцен. Если ролик
    не влезает в лимит, сокращает текст самой длинной сцены (сначала не-CTA),
    пересобирает только её клип (картинка уже в tmp — не генерируется заново)
    и повторяет проверку. Голос не обрезается. Если подогнать не удалось —
    понятная ошибка, а не обрезанный ролик.
    """
    if not clips or not scenes or len(clips) != len(scenes) or MAX_TOTAL_SEC <= 0:
        return clips
    limit = float(MAX_TOTAL_SEC)
    target = max(0.0, limit - _FIT_MARGIN_SEC)

    for _round in range(_FIT_MAX_ROUNDS):
        durs = [float(getattr(c, "duration", 0.0) or 0.0) for c in clips]
        if any(d <= 0 for d in durs):
            # Заглушки/клипы без длительности (например, в юнит-тестах) не
            # подгоняем: проверка всё равно повторится в assemble_and_render.
            return clips
        total = base_timeline_seconds(durs)
        if total <= limit:
            return clips

        excess = max(0.1, total - target)
        order = sorted(range(len(scenes)), key=lambda j: durs[j], reverse=True)
        non_cta = [j for j in order if not _is_cta(scenes[j])]
        cta = [j for j in order if _is_cta(scenes[j])]
        rebuilt = False
        for i in non_cta + cta:
            s = scenes[i]
            text = s.get("text") or ""
            cur_words = len(plain_text(text).split())
            if cur_words <= _FIT_MIN_WORDS:
                continue
            cur_dur = durs[i]
            ratio = max(0.4, min(0.95, (cur_dur - excess) / cur_dur))
            max_words = max(
                _FIT_MIN_WORDS,
                min(cur_words - 1, int(cur_words * ratio)),
            )
            new_text = _fit_scene_text(text, max_words, min_words=_FIT_MIN_WORDS)
            if not new_text:
                continue
            s["text"] = new_text
            old = clips[i]
            try:
                old.close()
            except Exception:
                pass
            new_clip = make_clip(
                s,
                i,
                tmp,
                st.style,
                st.master,
                reuse_image=None,
                lang=lang,
                is_last=(i == len(scenes) - 1),
            )
            clips[i] = new_clip
            new_durs = [float(getattr(c, "duration", 0.0) or 0.0) for c in clips]
            new_total = base_timeline_seconds(new_durs)
            print(
                f"Хронометраж: сцена {i + 1} сокращена с {cur_words} до "
                f"{len(plain_text(new_text).split())} слов "
                f"({cur_dur:.1f} -> {new_durs[i]:.1f} с; "
                f"всего {total:.1f} -> {new_total:.1f} с)"
            )
            rebuilt = True
            break
        if not rebuilt:
            raise RuntimeError(
                f"Хронометраж {total:.1f} с > лимита {limit:.0f} с: "
                f"не удалось сократить сцены до лимита без обрезки голоса"
            )

    durs = [float(getattr(c, "duration", 0.0) or 0.0) for c in clips]
    total = base_timeline_seconds(durs)
    if total > limit:
        raise RuntimeError(
            f"Хронометраж {total:.1f} с > лимита {limit:.0f} с после "
            f"{_FIT_MAX_ROUNDS} раундов сокращения сценария"
        )
    return clips


def _stage_clips(st: _RunState):
    clips_by_idx = {}
    deadline = _pipeline_deadline(st)
    gs_api.set_pipeline_deadline(deadline)
    try:
        for i, s in enumerate(st.scenes):
            if _pipeline_left(st) < _MIN_PIPELINE_LEFT:
                log.warning(
                    "пайплайн: бюджет %d с исчерпан, пропускаем сцены %d..%d",
                    st.budget_sec,
                    i,
                    len(st.scenes) - 1,
                )
                print(
                    f"Пайплайн: бюджет {st.budget_sec} с исчерпан — "
                    f"сцены {i + 1}/{len(st.scenes)} не генерим"
                )
                break
            if i == len(st.scenes) - 1 and i > 0 and _is_cta(s):
                reuse = os.path.join(st.tmp_ru, f"img{i - 1}.png")
            else:
                reuse = None
            clip_kwargs = {}
            if _accepts_deadline(make_clip):
                clip_kwargs["deadline_ts"] = deadline
            clip = make_clip(
                s,
                i,
                st.tmp_ru,
                st.style,
                st.master,
                reuse_image=reuse,
                is_last=(i == len(st.scenes) - 1),
                **clip_kwargs,
            )
            clips_by_idx[i] = clip
    finally:
        gs_api.set_pipeline_deadline(None)
    clips = [clips_by_idx[i] for i in sorted(clips_by_idx)]
    st.clips = clips
    if not clips:
        log.error("пайплайн: бюджет исчерпан до первой сцены — рендерить нечего")
        raise RuntimeError("бюджет пайплайна исчерпан до первой сцены")

    _fit_clips_duration(st, clips, st.scenes, st.tmp_ru, "ru")

    for i, ap in enumerate(st.anim_paths or []):
        if not ap or i >= len(clips):
            continue
        old = clips[i]
        try:
            clips[i] = build_anim_clip(
                ap,
                st.scenes[i]["text"],
                st.tmp_ru,
                old,
                hook_text=st.scenes[i].get("hook") if i == 0 else None,
                cap_index=i,
                is_last=(i == len(st.scenes) - 1),
            )
            try:
                old.close()
            except Exception:
                pass
            print(f"Сцена {i + 1}: анимация подменена")
        except Exception as e:
            print(f"Анимация сцены {i + 1} не собралась ({e}) — статика")


def _stage_render_ru(st: _RunState):
    ru_out = str(run_dir(st.run_id) / "short_ru.mp4")
    if stage_done(st.run_id, "render_ru") and os.path.exists(ru_out):
        print(f"[cache] render_ru уже готов — использую {ru_out}")
        shutil.copyfile(ru_out, "short_ru.mp4")
    else:
        if _pipeline_left(st) <= 0:
            # Абсолютный дедлайн пайплайна: новый рендер (ffmpeg/moviepy)
            # уже не запускаем — иначе прогон выходит за PIPELINE_BUDGET_SEC.
            log.error(
                "пайплайн: бюджет %d с исчерпан — финальный рендер не запускаю",
                st.budget_sec,
            )
            raise RuntimeError(
                f"бюджет пайплайна ({st.budget_sec} с) исчерпан — "
                f"финальный рендер не запускаю"
            )
        assemble_and_render(st.clips, st.tmp_ru, "short_ru.mp4")
        shutil.copyfile("short_ru.mp4", ru_out)
        mark_stage(st.run_id, "render_ru")
    print("Русская версия готова: short_ru.mp4")

    st.thumb_base = None
    if THUMB_ON:
        if _pipeline_left(st) <= 0:
            # Обложка ходит в сеть (HF/Yandex) — за исчерпанным бюджетом
            # её не генерим; ролик уже готов, прогон не роняем.
            log.warning(
                "обложка: бюджет %d с исчерпан — генерацию пропускаю",
                st.budget_sec,
            )
            print("Обложка: бюджет пайплайна исчерпан — пропускаю генерацию")
        else:
            # Обложка идёт через gs_api._flux_safe: ограничиваем её
            # абсолютным дедлайном прогона.
            gs_api.set_pipeline_deadline(_pipeline_deadline(st))
            try:
                st.thumb_base = make_thumbnail(
                    st.topic,
                    st.char,
                    st.master,
                    st.style,
                    st.tmp_ru,
                    fallback_image=os.path.join(st.tmp_ru, "img0.png"),
                )
            except Exception as e:
                log.warning("обложка не собралась: %s", e)
                print(f"Обложка не собралась ({str(e)[:80]})")
            finally:
                gs_api.set_pipeline_deadline(None)

    st.title_ru = make_title(st.topic)
    st.tags_ru = make_hashtags(st.topic, "ru")
    desc = (
        f"{st.topic}\n\nПодпишись, чтобы не пропустить новые факты!\n\n{CHANNELS}"
    )
    if DONATE:
        desc += f"\n\nПоддержать: {DONATE}"
    if PARTNERS:
        desc += f"\n\n{PARTNERS}"
    desc += "\n\n" + st.tags_ru
    st.desc = desc


def _plan_platforms() -> _PlatformPlan:
    yt_env = env_bool("YT_UPLOAD", True)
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
    return _PlatformPlan(
        yt_env=yt_env,
        yt_ready=yt_ready,
        platforms=platforms,
        en_wanted=en_wanted,
    )


def _set_ru_youtube_target(st: _RunState, plan: _PlatformPlan):
    """Русская версия — штатный контент для YouTube.

    EN-версия (если EN_YOUTUBE=on и все токены на месте) потом
    переопределит эти поля в _stage_english.
    """
    if plan.yt_env and plan.yt_ready and "youtube" in plan.platforms:
        st.yt_video = "short_ru.mp4"
        st.yt_title = st.title_ru
        st.yt_desc = st.desc
        st.yt_tags = st.tags_ru
        st.yt_lang = "ru"
        st.youtube_ready = True


def _stage_english(st: _RunState, plan: _PlatformPlan):
    if plan.en_wanted:
        try:
            scenes_en = make_scenes_en(st.scenes)
            if not scenes_en:
                log.warning(
                    "make_scenes_en вернул пусто — EN-версия не собрана, "
                    "YouTube получит русскую версию"
                )
                print(
                    "YouTube: EN-перевод сцен не получен — "
                    "публикую русскую версию"
                )
            elif time.time() - st.t_pipeline > st.budget_sec:
                log.warning(
                    "пайплайн: бюджет исчерпан — EN-версию пропускаем, "
                    "YouTube получит русскую версию"
                )
                print(
                    "EN-версия: пропущена по бюджету — "
                    "YouTube получит русскую версию"
                )
            else:
                st.tmp_en = tempfile.mkdtemp()
                st.clips_en = []
                en_aborted = False
                for i, s in enumerate(scenes_en):
                    if time.time() - st.t_pipeline > st.budget_sec:
                        en_aborted = True
                        log.warning(
                            "пайплайн: бюджет исчерпан — EN прерываю на сцене %d", i
                        )
                        print(
                            f"EN-версия: прервана по бюджету на сцене {i + 1} — "
                            "YouTube получит русскую версию"
                        )
                        break
                    if i == len(scenes_en) - 1 and i > 0 and _is_cta(s):
                        reuse_en = os.path.join(st.tmp_ru, f"img{i - 1}.png")
                    else:
                        reuse_en = os.path.join(st.tmp_ru, f"img{i}.png")
                    st.clips_en.append(
                        make_clip(
                            s,
                            i,
                            st.tmp_en,
                            st.style,
                            st.master,
                            reuse_image=reuse_en,
                            lang="en",
                            is_last=(i == len(scenes_en) - 1),
                        )
                    )
                if en_aborted:
                    for c in st.clips_en:
                        try:
                            c.close()
                        except Exception:
                            pass
                    st.clips_en = []
                    print(
                        "EN-версия прервана по бюджету — "
                        "YouTube получит русскую версию"
                    )
                else:
                    _fit_clips_duration(st, st.clips_en, scenes_en, st.tmp_en, "en")
                    for i, ap in enumerate(st.anim_paths or []):
                        if not ap or i >= len(st.clips_en):
                            continue
                        old_en = st.clips_en[i]
                        try:
                            st.clips_en[i] = build_anim_clip(
                                ap,
                                scenes_en[i]["text"],
                                st.tmp_en,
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
                    st.current_stage = "render_en"
                    en_out = str(run_dir(st.run_id) / "short_en.mp4")
                    if stage_done(st.run_id, "render_en") and os.path.exists(en_out):
                        print(f"[cache] render_en уже готов — использую {en_out}")
                        shutil.copyfile(en_out, "short_en.mp4")
                    else:
                        assemble_and_render(st.clips_en, st.tmp_en, "short_en.mp4")
                        shutil.copyfile("short_en.mp4", en_out)
                        mark_stage(st.run_id, "render_en")
                    st.yt_video, st.yt_lang = "short_en.mp4", "en"
                    st.yt_title = make_title_en(st.topic)
                    st.yt_tags = make_hashtags(st.topic, "en")
                    st.yt_desc = (
                        f"{st.yt_title}\n\nSubscribe for more amazing facts!\n\n{CHANNELS_EN}"
                    )
                    if DONATE:
                        st.yt_desc += f"\n\nSupport: {DONATE}"
                    if PARTNERS:
                        st.yt_desc += f"\n\n{PARTNERS}"
                    st.yt_desc += "\n\n" + st.yt_tags
                    st.youtube_ready = True
                    print("Английская версия готова: short_en.mp4")
        except Exception as e:
            log.exception(
                "EN-версия не собралась — YouTube получит русскую версию"
            )
            print(
                f"YouTube: EN-версия не собралась "
                f"({type(e).__name__}: {str(e)[:120]}) — "
                f"публикую русскую версию"
            )


def _stage_thumbnails(st: _RunState):
    st.thumb_ru = (
        _add_thumb_caption(st.thumb_base, st.tmp_ru, st.title_ru, "ru")
        if st.thumb_base
        else None
    )
    st.thumb_en = None
    if (st.youtube_ready and st.yt_lang == "en"
            and st.thumb_base and st.tmp_en):
        st.thumb_en = _add_thumb_caption(
            st.thumb_base, st.tmp_en, st.yt_title, "en"
        )


_PLATFORM_BY_NAME = {
    "YouTube": "youtube",
    "VK": "vk",
    "VK Clip": "vk_clip",
    "Telegram": "telegram",
}


def _try_publish(st: _RunState, name, fn, *args, platform=None, **kwargs):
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
            st.manual_publications.append(name)
            print(
                f"{name}: ВРУЧНУЮ — видео загружено, но публикацию "
                f"нужно завершить вручную"
            )
            status = "manual"
        else:
            print(f"{name}: OK")
            status = "ok"
    except PublishSkipped as e:
        log.info("%s: пропущено — %s", name, e)
        print(f"{name}: пропущено — {e}")
        status = "skipped"
    except VkAmbiguous as e:
        st.ambiguous_publications.append(name)
        print(f"{name}: НЕЯСНО — {e} (публикация не подтверждена)")
        status = "ambiguous"
    except Exception as e:
        log.exception("%s: ОШИБКА", name)
        st.failures.append(f"{name}: {redact(str(e))}")
        status = "failed"
    key = platform or _PLATFORM_BY_NAME.get(name, str(name).strip().lower())
    st.publication_results[key] = status
    return status


def _stage_publish(st: _RunState, plan: _PlatformPlan):
    if st.stage in ("all", "publish") and not st.dry_run:
        if st.youtube_ready and is_platform_published(st.run_id, "youtube"):
            print(f"[skip] YouTube: run {st.run_id} уже опубликован — пропускаю")
        elif st.youtube_ready:
            if st.yt_lang == "ru":
                yt_thumb = st.thumb_ru
            else:
                yt_thumb = st.thumb_en or st.thumb_ru
            if _try_publish(
                st,
                "YouTube",
                upload_youtube,
                st.yt_video,
                st.yt_title,
                st.yt_desc,
                st.yt_tags,
                st.yt_lang,
                yt_thumb,
            ) == "ok":
                st.published_any = True
        elif "youtube" in plan.platforms:
            print(
                "YouTube: пропущен — русская версия не готова"
            )

        if is_platform_published(st.run_id, "vk"):
            print(f"[skip] VK: run {st.run_id} уже опубликован — пропускаю")
            st.vk_video_uploaded = True
        elif "vk" in plan.platforms and COMMUNITY_TOKEN:
            vk_status = _try_publish(
                st, "VK", publish_vk, "short_ru.mp4", st.title_ru, st.desc)
            if vk_status == "ok":
                st.published_any = True
            if vk_status in ("ok", "manual", "ambiguous"):
                st.vk_video_uploaded = True
        elif "vk" in plan.platforms:
            print("VK: пропущен (нет VK_COMMUNITY_TOKEN)")

        # VK_MODE=clip: publish_vk уже публикует Клип. Отдельный пункт
        # vk_clip дал бы второй клип — пропускаем дубль.
        vk_clip_duplicate = (
            VK_MODE == "clip" and "vk" in plan.platforms and bool(COMMUNITY_TOKEN)
        )
        if "vk_clip" in plan.platforms and is_platform_published(st.run_id, "vk_clip"):
            print(f"[skip] VK Clip: run {st.run_id} уже опубликован — пропускаю")
        elif "vk_clip" in plan.platforms:
            if vk_clip_duplicate:
                print("VK Clip: пропущен — VK_MODE=clip, клип уже "
                      "публикуется через 'vk'")
            elif USER_TOKEN:
                if _try_publish(
                    st,
                    "VK Clip",
                    publish_vk_clip,
                    "short_ru.mp4",
                    st.title_ru,
                    st.desc,
                    manual_fallback=not st.vk_video_uploaded,
                ) == "ok":
                    st.published_any = True
            else:
                print("VK Clip: пропущен (нет VK_USER_TOKEN)")

        if is_platform_published(st.run_id, "telegram"):
            print(f"[skip] Telegram: run {st.run_id} уже опубликован — пропускаю")
        elif "telegram" in plan.platforms and TG and TG_CHAT:
            if _try_publish(st, "Telegram", send_tg, "short_ru.mp4", st.desc) == "ok":
                st.published_any = True
        elif "telegram" in plan.platforms:
            print("Telegram: пропущен (нет TG_BOT_TOKEN / TG_CHAT_ID)")
    else:
        print("[dry-run / stage] публикация пропущена")

    # Учёт результата по платформам: частичный успех не приведёт к
    # повторной публикации туда, где уже ok. Ошибка записи state — критична.
    for platform, status in (st.publication_results or {}).items():
        record_publication(st.run_id, platform, status, topic=st.topic)

    if st.published_any:
        mark_published(st.run_id, st.topic)
        notify_success(
            st.run_id, st.topic,
            manual=st.manual_publications or None,
            ambiguous=st.ambiguous_publications or None,
        )


def _report_result(st: _RunState) -> int:
    if st.crashed or not st.published_any:
        log.error("успешных публикаций нет: failures=%s", st.failures)
        title = "ПУБЛИКАЦИЙ НЕТ"
        if st.manual_publications and st.ambiguous_publications:
            title = "ПУБЛИКАЦИЙ НЕТ — НУЖНО ЗАВЕРШИТЬ И ПРОВЕРИТЬ ВРУЧНУЮ"
        elif st.manual_publications:
            title = "ПУБЛИКАЦИЙ НЕТ — НУЖНО ЗАВЕРШИТЬ ВРУЧНУЮ"
        elif st.ambiguous_publications:
            title = "ПУБЛИКАЦИЙ НЕТ — СТАТУС НЕ ПОДТВЕРЖДЁН"
        details = [
            title,
            f"Тема: {st.topic}",
            f"run_id: {st.run_id}",
            f"Ошибки: {st.failures or 'см. лог выше'}",
        ]
        if st.manual_publications:
            details.append(
                f"Завершить вручную: {', '.join(st.manual_publications)}"
            )
        if st.ambiguous_publications:
            details.append(
                f"Статус не подтверждён: {', '.join(st.ambiguous_publications)}"
            )
        gs_progress.banner(details, emoji="❌")
        if not st.crashed:
            try:
                notify_failure(
                    st.run_id,
                    st.current_stage,
                    f"нет успешных публикаций (failures={st.failures})",
                )
            except Exception as e:
                log.exception("notify_failure упал: %s", e)
        if st.manual_publications or st.ambiguous_publications:
            try:
                notify_manual(
                    st.run_id, st.topic,
                    manual=st.manual_publications or None,
                    ambiguous=st.ambiguous_publications or None,
                )
            except Exception as e:
                log.exception("notify_manual упал: %s", e)
        return 1
    if st.failures:
        log.warning("частичный успех: %s", st.failures)
        details = [
            "ГОТОВО, НО С ОШИБКАМИ",
            f"Тема: {st.topic}",
            f"run_id: {st.run_id}",
            f"Ошибки: {st.failures}",
        ]
        if st.manual_publications:
            details.append(
                f"Завершить вручную: {', '.join(st.manual_publications)}"
            )
        if st.ambiguous_publications:
            details.append(
                f"Статус не подтверждён: {', '.join(st.ambiguous_publications)}"
            )
        gs_progress.banner(details, emoji="⚠️")
    elif st.manual_publications or st.ambiguous_publications:
        if st.ambiguous_publications:
            title = "ОПУБЛИКОВАНО, НО ЕСТЬ НЕЯСНЫЕ ПУБЛИКАЦИИ"
            emoji = "⚠️"
        else:
            title = "ОПУБЛИКОВАНО, НО НУЖНО ВРУЧНУЮ"
            emoji = "📝"
        log.info(
            "опубликовано; требуется ручное завершение: manual=%s, ambiguous=%s",
            st.manual_publications, st.ambiguous_publications,
        )
        details = [
            title,
            f"Тема: {st.topic}",
            f"run_id: {st.run_id}",
        ]
        if st.manual_publications:
            details.append(
                f"Завершить вручную: {', '.join(st.manual_publications)}"
            )
        if st.ambiguous_publications:
            details.append(
                f"Статус не подтверждён: {', '.join(st.ambiguous_publications)}"
            )
        gs_progress.banner(details, emoji=emoji)
    else:
        log.info("всё опубликовано")
        gs_progress.banner(
            ["ВСЁ ОПУБЛИКОВАНО",
             f"Тема: {st.topic}",
             f"run_id: {st.run_id}",
             "Ролик вышел во все платформы"],
            emoji="🎉",
        )
    return 0


def main(dry_run: bool = False, stage: str = "all"):
    _setup_logging()

    gs_progress.banner(
        [f"Запуск: {'DRY-RUN' if dry_run else stage}",
         f"Всего этапов: {gs_progress.TOTAL_STEPS}",
         f"HF: {env_bool('USE_HF_ANIM', True)}, "
         f"Kaggle: {_kaggle_mode_label()}"],
        emoji="🚀",
    )

    with gs_progress.stage(1, "Проверяю секреты", hint="Yandex API + окружение"):
        _check_secrets()

    with gs_progress.stage(2, "Придумываю тему", hint="YandexGPT"):
        used = read_used_topics()
        holiday = holiday_seed()
        topic = _choose_topic(used, holiday)

    run_id = _make_run_id(topic)
    try:
        with gs_progress.stage(3, "Пишу сценарий", hint="YandexGPT: промт + сцены"):
            scenes, story, master, style, char = _write_script(topic, holiday)
    except Exception as e:
        log.exception("этап сценария упал")
        print(f"КРИТИЧНО: этап сценария упал — {type(e).__name__}: {e}")
        mark_failed(run_id, "script", str(e))
        try:
            notify_failure(run_id, "script", str(e))
        except Exception as ne:
            log.exception("notify_failure упал: %s", ne)
        return 1

    plan = _plan_platforms()
    exit_code = _early_exit_code(run_id, topic, scenes, stage, plan)
    if exit_code is not None:
        return exit_code

    st = _RunState(
        topic=topic,
        run_id=run_id,
        scenes=scenes,
        story=story,
        master=master,
        style=style,
        char=char,
        stage=stage,
        dry_run=dry_run,
    )
    st.tmp_ru = tempfile.mkdtemp()
    st.budget_sec = _pipeline_budget_sec()
    st.t_pipeline = time.time()

    try:
        # ── ЭТАП 4: картинки ─────────────────────────────────────
        st.current_stage = "images"
        with gs_progress.stage(4, "Рисую картинки",
                               hint=f"Alice AI: {len(st.scenes)} кадров, ~4 сек на кадр"):
            _stage_images(st)

        # ── ЭТАП 5: оживление (HF → Kaggle fallback) ─────────────
        st.current_stage = "animate"
        with gs_progress.stage(5, "Оживляю (HF → Kaggle fallback)",
                               hint="HF Space: ~30–40 сек/сцену; Kaggle: ~30 мин если HF не сработал"):
            _stage_animate(st)

        # ── ЭТАП 6: сборка клипов ────────────────────────────────
        st.current_stage = "clips"
        with gs_progress.stage(6, "Собираю клипы",
                               hint="Ken Burns + субтитры + тизеры + анимации"):
            _stage_clips(st)

        # ── ЭТАП 7: русское видео ────────────────────────────────
        with gs_progress.stage(7, "Собираю русское видео",
                               hint="ffmpeg: склейка + музыка + голос + обложка"):
            st.current_stage = "render_ru"
            _stage_render_ru(st)

        # YouTube по умолчанию получает русскую версию (EN_YOUTUBE=off).
        # Если EN_YOUTUBE=on, _stage_english ниже переопределит её на EN.
        _set_ru_youtube_target(st, plan)

        # ── ЭТАП 8: английское видео ─────────────────────────────
        gs_progress.step(8, "Собираю английское видео (для YouTube)",
                         hint="EN-перевод + рендер: нужно для YouTube")

        if not plan.en_wanted:
            reasons = []
            if not EN_YOUTUBE:
                reasons.append("EN_YOUTUBE=off")
            if not plan.yt_env:
                reasons.append("YT_UPLOAD=off")
            if not plan.yt_ready:
                reasons.append("нет YT_* токенов")
            if "youtube" not in plan.platforms:
                reasons.append("'youtube' не в PLATFORMS")
            tail = (
                "YouTube получит русскую версию"
                if st.youtube_ready and st.yt_lang == "ru"
                else "YouTube будет пропущен"
            )
            print(
                "EN-версия: не собирается ("
                + ", ".join(reasons)
                + ") — " + tail
            )

        _stage_english(st, plan)

        if plan.en_wanted and st.youtube_ready and st.yt_lang == "en":
            gs_progress.ok(8, "Собираю английское видео (для YouTube)")
        elif plan.en_wanted and not st.youtube_ready:
            gs_progress.skip(8, "Собираю английское видео (для YouTube)",
                             reason="EN не собралось — YouTube получит русскую версию")
        elif plan.en_wanted:
            gs_progress.skip(8, "Собираю английское видео (для YouTube)",
                             reason="EN не собралось — YouTube получит русскую версию")
        elif st.youtube_ready and st.yt_lang == "ru":
            gs_progress.skip(8, "Собираю английское видео (для YouTube)",
                             reason="EN отключён — YouTube получит русскую версию")
        else:
            gs_progress.skip(8, "Собираю английское видео (для YouTube)",
                             reason="EN не требуется (EN_YOUTUBE=off / нет токенов / YouTube не в PLATFORMS)")

        _stage_thumbnails(st)

        gs_progress.step(9, "Публикую",
                         hint=f"платформы: {', '.join(sorted(plan.platforms)) or 'нет'}")

        st.current_stage = "publish"
        _stage_publish(st, plan)

        if stage in ("all", "publish") and not dry_run:
            if st.published_any:
                gs_progress.ok(9, "Публикую")
            elif st.failures:
                gs_progress.fail(9, "Публикую",
                                 err="; ".join(str(f)[:100] for f in st.failures))
            elif st.manual_publications or st.ambiguous_publications:
                parts = []
                if st.manual_publications:
                    parts.append("вручную: " + ", ".join(st.manual_publications))
                if st.ambiguous_publications:
                    parts.append("не подтверждено: " + ", ".join(st.ambiguous_publications))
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
        st.crashed = True
        mark_failed(st.run_id, st.current_stage, str(e))
        try:
            notify_failure(st.run_id, st.current_stage, str(e))
        except Exception as ne:
            log.exception("notify_failure упал: %s", ne)
    finally:
        for c in st.clips + st.clips_en:
            try:
                c.close()
            except Exception:
                pass
        _cleanup_output_videos(
            keep=(not st.published_any) or bool(st.failures)
            or bool(st.manual_publications) or bool(st.ambiguous_publications)
        )
        if not KEEP_TMP:
            shutil.rmtree(st.tmp_ru, ignore_errors=True)
            if st.tmp_en:
                shutil.rmtree(st.tmp_en, ignore_errors=True)
        if st.published_any:
            try:
                save_used_topic(st.topic)
            except Exception as e:
                log.exception("save_used_topic упал: %s", e)
                print(f"Журнал тем: не удалось сохранить ({type(e).__name__}: {e})")

    return _report_result(st)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="без публикации")
    parser.add_argument(
        "--stage",
        default="all",
        choices=["all", "script", "publish"],
        help=(
            "all — полный прогон (по умолчанию); script — останов после сценария; "
            "publish — полный прогон + публикация (публикация не отдельная стадия)"
        ),
    )
    return parser


if __name__ == "__main__":
    args = _build_parser().parse_args()
    sys.exit(main(dry_run=args.dry_run, stage=args.stage))
