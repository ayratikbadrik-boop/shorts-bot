# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)
#
# Оживление: батч-режим Kaggle — все кадры одним запуском ядра.
# Сначала готовятся кадры всех сцен (_prepare_image, с кешем и санитизацией),
# затем один вызов animate_scenes_batch (~28-30 мин на 6 сцен) возвращает
# scene{i}_anim.mp4 (60 fps при KAGGLE_RIFE=1). Клипы строятся как раньше
# (make_clip с reuse_image — кадры не генерируются второй раз), а визуал
# оживлённых сцен подменяется через build_anim_clip. Неудача какой-то сцены
# в батче не роняет ролик — она остаётся статичной.
# Время работы Kaggle вычитается из бюджета пайплайна (t_pipeline += ...),
# чтобы ожидание ядра не съедало бюджет генерации сцен.
#
# Правки этого прохода:
# 1. _make_run_id: datetime.utcnow() → datetime.now(timezone.utc)
#    (utcnow deprecated в Python 3.12+, уходит в 3.14).
# 2. EN-версия: добавлен per-scene контроль бюджета — если бюджет
#    исчерпан в середине EN-сборки, EN отменяется целиком (клипы
#    закрываются, video_yt остаётся RU), а не рендерится огрызок.
# 3. YouTube: русская версия больше НЕ публикуется в YouTube.
#    Если EN-версия не собралась (EN_YOUTUBE=off, ошибка перевода,
#    прерывание по бюджету, ошибка рендера) — YouTube пропускается
#    целиком. Раньше был fallback на short_ru.mp4, из-за которого
#    русская озвучка/заголовок уезжали в англоязычный канал.
#    VK / Telegram по-прежнему работают с русской версией.
# 4. Добавлена система этапов (gs_progress): в логе появляются крупные
#    заголовки "▶️ ЭТАП N/9: ..." с таймингом каждого этапа и финальный
#    баннер "🎉 ВСЁ ОПУБЛИКОВАНО" / "❌ ПУБЛИКАЦИЙ НЕТ".
# 5. _animate_batch: USE_KAGGLE теперь берётся из gs_config (там
#    _flag("USE_KAGGLE", "on") читает GitHub Variables через env).
#    При USE_KAGGLE=off Kaggle не вызывается вообще (0 секунд на этапе 5).
#    Секреты KAGGLE_USERNAME/KAGGLE_KEY остаются, но не используются.
#    Вернуть: удалить переменную или поставить USE_KAGGLE=on.

import argparse
import hashlib
import logging
import os
import shutil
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
from gs_kaggle import KaggleSkipped, animate_scenes_batch
from gs_notify import notify_failure, notify_success
from gs_publish import (
    PublishSkipped,
    VkAmbiguous,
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
from gs_topics import holiday_seed, read_used_topics, save_used_topic, wiki_seed

log = logging.getLogger(__name__)


def _setup_logging():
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


def _animate_batch(items, tmp, t_pipeline):
    if not items:
        return None, t_pipeline
    # USE_KAGGLE берётся из gs_config, где _flag("USE_KAGGLE", "on")
    # читает GitHub Variables (проброшенную через env в workflow).
    # При off Kaggle не вызывается вообще. Секреты KAGGLE_USERNAME/
    # KAGGLE_KEY остаются, но не используются.
    if not USE_KAGGLE:
        print("Kaggle отключён (USE_KAGGLE=off) — все сцены останутся статичными")
        return None, t_pipeline
    print(f"Оживление: Kaggle-батч на {len(items)} кадров — один запуск ядра")
    t_k = time.time()
    try:
        anim_paths = animate_scenes_batch(items, tmp)
    except KaggleSkipped as e:
        print(f"Kaggle: пропущен ({e}) — все сцены останутся статичными")
        return None, t_pipeline
    except Exception as e:
        print(
            f"Kaggle-батч не удался ({type(e).__name__}: {str(e)[:120]}) — "
            f"все сцены останутся статичными"
        )
        return None, t_pipeline
    elapsed = time.time() - t_k
    t_pipeline += elapsed
    print(f"Kaggle-батч занял {elapsed / 60:.1f} мин — бюджет пайплайна компенсирован")
    return anim_paths or None, t_pipeline


def _make_run_id(topic: str) -> str:
    raw = f"{topic}_{datetime.now(timezone.utc).strftime('%Y%m%d')}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:8]


def main(dry_run: bool = False, stage: str = "all"):
    _setup_logging()

    # ── Баннер в начале: сразу видно, что пайплайн запустился ─────
    gs_progress.banner(
        [f"Запуск: {'DRY-RUN' if dry_run else stage}",
         f"Всего этапов: {gs_progress.TOTAL_STEPS}",
         f"USE_KAGGLE: {'on' if USE_KAGGLE else 'off'}"],
        emoji="🚀",
    )

    # ── ЭТАП 1: проверка секретов ────────────────────────────────
    with gs_progress.stage(1, "Проверяю секреты", hint="Yandex API + окружение"):
        missing = [
            n
            for n, v in (("YANDEX_API_KEY", YA_API_KEY), ("YANDEX_FOLDER_ID", FOLDER))
            if not v
        ]
        if missing:
            log.error("не заданы секреты: %s", ", ".join(missing))
            raise RuntimeError(f"не заданы секреты: {', '.join(missing)}")

    # ── ЭТАП 2: придумывание темы ────────────────────────────────
    with gs_progress.stage(2, "Придумываю тему", hint="YandexGPT + Википедия"):
        used = read_used_topics()
        holiday = holiday_seed()
        wiki = None
        if holiday:
            print(
                f"Праздничное окно: {holiday['name']} ({holiday['date']}, через "
                f"{holiday['days_left']} дн.) — приоритет над Википедией"
            )
        else:
            wiki = wiki_seed()
            if wiki:
                print(f"Опорный факт (Википедия): {wiki['title']}")
        topic = make_topic(used, wiki, holiday)
        print("Тема:", topic)

    # ── ЭТАП 3: сценарий ─────────────────────────────────────────
    with gs_progress.stage(3, "Пишу сценарий", hint="YandexGPT: промт + сцены"):
        story, master, style, char = make_video_prompt(topic, wiki, holiday)
        scenes = make_scenes(topic, story, style, char, wiki, holiday)
        print(f"Сценарий готов: {len(scenes)} сцен")

    if not scenes:
        log.error("сценарий пуст — нечего рендерить")
        return 1

    run_id = _make_run_id(topic)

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
    anim_paths = None
    clips = []
    clips_en = []
    current_stage = "init"

    # FIX: русская версия больше не публикуется в YouTube.
    # youtube_ready=True — только когда EN-видео реально собралось и
    # готово к загрузке. Любая причина «нет EN» (EN_YOUTUBE=off, ошибка
    # перевода, прерывание по бюджету, ошибка рендера) оставляет
    # youtube_ready=False, и YouTube пропускается целиком.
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

        # ── ЭТАП 5: оживление на Kaggle ──────────────────────────
        with gs_progress.stage(5, "Оживляю на Kaggle",
                               hint="самый долгий этап: 20–35 минут, можно отдохнуть"):
            anim_paths, t_pipeline = _animate_batch(items_ru, tmp_ru, t_pipeline)
            if anim_paths:
                print(f"Анимация: {sum(1 for p in anim_paths if p)} клипов")
            else:
                gs_progress.warn("Kaggle не дал анимаций — все сцены останутся статичными")

        # ── ЭТАП 6: сборка клипов ────────────────────────────────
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

        # EN-версия: собираем ТОЛЬКО для YouTube. Если любое из условий
        # не выполнено — youtube_ready останется False, и YouTube будет
        # пропущен целиком (русская версия в YouTube не публикуется).
        en_wanted = (
            EN_YOUTUBE
            and yt_env
            and yt_ready
            and "youtube" in platforms
        )

        # ── ЭТАП 8: английское видео (вручную: может быть пропущен) ──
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

        # Закрываем этап 8 — успех / пропуск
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
        # thumb_en имеет смысл только если реально постим EN в YouTube.
        if youtube_ready and thumb_base and tmp_en:
            thumb_en = _add_thumb_caption(thumb_base, tmp_en, yt_title, "en")

        def _try_publish(name, fn, *args, **kwargs):
            try:
                fn(*args, **kwargs)
                print(f"{name}: OK")
                return True
            except PublishSkipped as e:
                log.info("%s: пропущено — %s", name, e)
                print(f"{name}: пропущено — {e}")
                return False
            except VkAmbiguous as e:
                print(f"{name}: НЕЯСНО — {e} (считаем как успех)")
                return True
            except Exception as e:
                log.exception("%s: ОШИБКА", name)
                failures.append(f"{name}: {e}")
                return False

        # ── ЭТАП 9: публикация (вручную: dry-run может пропустить) ──
        gs_progress.step(9, "Публикую",
                         hint=f"платформы: {', '.join(sorted(platforms)) or 'нет'}")

        current_stage = "publish"
        if stage in ("all", "publish") and not dry_run:
            if youtube_ready:
                yt_thumb = thumb_en  # всегда EN, раз youtube_ready=True
                if _try_publish(
                    "YouTube",
                    upload_youtube,
                    yt_video,
                    yt_title,
                    yt_desc,
                    yt_tags,
                    yt_lang,
                    yt_thumb,
                ):
                    published_any = True
            elif "youtube" in platforms:
                # Явно: русская версия в YouTube не публикуется.
                # Каждая причина уже залогирована выше (в EN-блоке или
                # в en_wanted-проверке), здесь только финальная строка.
                print(
                    "YouTube: пропущен — нет готовой EN-версии "
                    "(русская версия в YouTube не публикуется)"
                )

            if "vk" in platforms and COMMUNITY_TOKEN:
                if _try_publish("VK", publish_vk, "short_ru.mp4", title_ru, desc):
                    published_any = True
            elif "vk" in platforms:
                print("VK: пропущен (нет VK_COMMUNITY_TOKEN)")

            if "vk_clip" in platforms and USER_TOKEN:
                if _try_publish(
                    "VK Clip", publish_vk_clip, "short_ru.mp4", title_ru, desc
                ):
                    published_any = True
            elif "vk_clip" in platforms:
                print("VK Clip: пропущен (нет VK_USER_TOKEN)")

            if "telegram" in platforms and TG and TG_CHAT:
                if _try_publish("Telegram", send_tg, "short_ru.mp4", desc):
                    published_any = True
            elif "telegram" in platforms:
                print("Telegram: пропущен (нет TG_BOT_TOKEN / TG_CHAT_ID)")
        else:
            print("[dry-run / stage] публикация пропущена")

        if published_any:
            mark_published(run_id, topic)
            notify_success(run_id, topic)

        # Закрываем этап 9 — успех / ошибка / пропуск
        if stage in ("all", "publish") and not dry_run:
            if published_any:
                gs_progress.ok(9, "Публикую")
            elif failures:
                gs_progress.fail(9, "Публикую",
                                 err="; ".join(str(f)[:100] for f in failures))
            else:
                gs_progress.skip(9, "Публикую", reason="все платформы пропущены")
        else:
            gs_progress.skip(9, "Публикую", reason="dry-run / stage != publish")

    except Exception as e:
        log.exception("пайплайн упал")
        print(f"КРИТИЧНО: пайплайн упал — {type(e).__name__}: {e}")
        crashed = True
        mark_failed(run_id, current_stage, str(e))
        notify_failure(run_id, current_stage, str(e))
    finally:
        for c in clips + clips_en:
            try:
                c.close()
            except Exception:
                pass
        _cleanup_output_videos(keep=(not published_any) or bool(failures))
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

    # ── Финальный баннер ─────────────────────────────────────────
    if crashed or not published_any:
        log.error("успешных публикаций нет: failures=%s", failures)
        gs_progress.banner(
            ["ПУБЛИКАЦИЙ НЕТ",
             f"Тема: {topic}",
             f"run_id: {run_id}",
             f"Ошибки: {failures or 'см. лог выше'}"],
            emoji="❌",
        )
        if not crashed:
            try:
                notify_failure(
                    run_id,
                    current_stage,
                    f"нет успешных публикаций (failures={failures})",
                )
            except Exception as e:
                log.exception("notify_failure упал: %s", e)
        return 1
    if failures:
        log.warning("частичный успех: %s", failures)
        gs_progress.banner(
            ["ГОТОВО, НО С ОШИБКАМИ",
             f"Тема: {topic}",
             f"run_id: {run_id}",
             f"Ошибки: {failures}"],
            emoji="⚠️",
        )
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
