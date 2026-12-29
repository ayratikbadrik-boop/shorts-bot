# -*- coding: utf-8 -*-
# Оркестратор shorts-bot: стадии генерации, рендер, публикация, итоги прогона.
# Перенесён из корневого generate_short.py; тонкая точка входа в корне
# делегирует CLI в shorts_bot.gs_cli → shorts_bot.pipeline.main.
# Запуск модуля: python -m shorts_bot.pipeline [аргументы].
#
# Оживление: HF Space (основной) → Kaggle (fallback).
# HF: Space через httpx REST API (пространство задаётся HF_I2V_SPACE).
# Kaggle: Wan2GP v21.21 + LTX 2.3 22B distilled INT8 (батч-режим, как раньше).
#
# Переключатели (Settings → Variables):
#   USE_HF_ANIM=on/off   — HF-оживление (по умолчанию on)
#   USE_KAGGLE=on/off    — Kaggle-fallback (сейчас off)
#   ANIM_UPSCALE=on/off  — апскейл HF-клипов до 1080p (по умолчанию on)
#   ANIM_INTERP_FPS=0..120 — интерполяция кадров оживлённых клипов до N fps
#                            (по умолчанию 0 — выключено; 60 — включить)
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
import inspect  # noqa: F401
import json  # noqa: F401
import logging
import os
import re  # noqa: F401
import shutil
import subprocess  # noqa: F401
import sys
import tempfile
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, cast

from shorts_bot.infra import gs_dotenv
gs_dotenv.load_env_file()  # .env: override=False, тихий no-op если файла/пакета нет

if __name__ == "__main__" and any(
    arg in ("-h", "--help", "--check-config") for arg in sys.argv[1:]
):
    # --help и --check-config не должны требовать moviepy и прочих
    # зависимостей рендера: отвечаем на них до тяжёлых импортов ниже.
    from shorts_bot import gs_cli

    def _cli_only_runner(**_kwargs):  # pragma: no cover - сюда не попадаем
        return 0

    sys.exit(gs_cli.main(sys.argv[1:], runner=_cli_only_runner))

from shorts_bot.media import gs_api
from shorts_bot.infra import gs_cache
from shorts_bot import gs_cli
from shorts_bot.infra import gs_manifest
from shorts_bot.infra import gs_progress
from shorts_bot.infra import gs_settings
from shorts_bot.publish import gs_publish
from shorts_bot.infra import gs_stage_policy as stage_policy
from shorts_bot.content import gs_styles

from shorts_bot.infra.gs_cache import mark_stage, run_dir, stage_done
from shorts_bot.media.gs_clips import _prepare_image, build_anim_clip, make_clip
from shorts_bot.infra.gs_config_check import check_config
from shorts_bot.infra.gs_env import env_bool
from shorts_bot.infra.gs_redact import redact
from shorts_bot.infra.gs_config import (
    CHANNELS,
    CHANNELS_EN,
    COMMUNITY_TOKEN,
    DONATE,
    EN_YOUTUBE,
    FOLDER,
    KEEP_TMP,
    KEEP_VIDEO,
    MAX_TOTAL_SEC,  # noqa: F401
    PARTNERS,
    TG,
    TG_CHAT,
    THUMB_ON,
    USER_TOKEN,
    YA_API_KEY,
    YT_MADE_FOR_KIDS,  # noqa: F401
)
from shorts_bot.hf.gs_hf_animate import HFAnimSkipped, hf_animate_scenes_batch  # noqa: F401
from shorts_bot.media.gs_kaggle import KaggleSkipped, animate_scenes_batch as kaggle_animate_scenes_batch  # noqa: F401
from shorts_bot.publish.gs_notify import notify_failure, notify_manual, notify_success  # noqa: F401
from shorts_bot.publish.gs_publish import (
    PublishSkipped,
    VkAmbiguous,
    VK_MODE,
    publish_vk,
    publish_vk_clip,
    send_tg,
    upload_youtube,
)
from shorts_bot.media.gs_render import assemble_and_render, base_timeline_seconds  # noqa: F401
from shorts_bot.content.gs_script import (
    _fit_scene_text,  # noqa: F401
    _is_cta,
    make_hashtags,
    make_scenes,
    make_scenes_en,
    make_title,
    make_title_en,
    make_topic,  # noqa: F401
    make_video_prompt,
)
from shorts_bot.infra.gs_state import (is_platform_published, is_published, mark_failed, mark_published,
                      record_publication, set_last_prompt_style, topic_on_cooldown)
from shorts_bot.media.gs_thumbnail import _add_thumb_caption, make_thumbnail
from shorts_bot.infra.gs_topics import (
    _pick_fallback_topic,  # noqa: F401
    holiday_seed,
    read_used_topics,
    save_used_topic,
)
from shorts_bot.media.gs_utils import plain_text  # noqa: F401

from shorts_bot.infra.gs_logging import (  # noqa: F401
    _setup_logging,
    _RedactingFormatter,
)
from shorts_bot.media.gs_animate_batch import (  # noqa: F401
    _upscale_anim,
    _MIN_PIPELINE_LEFT,
    _kaggle_policy,
    _kaggle_mode_label,
    _accepts_deadline,
    _animate_batch,
)
from shorts_bot.content.gs_topic_choice import (  # noqa: F401
    _topics_similar,
    _BANNED_STARTS,
    _is_template_topic,
    _choose_topic,
)
from shorts_bot.infra.gs_run_summary import (  # noqa: F401
    _utc_iso,
    _PLATFORM_BY_NAME,
    _report_result,
    _video_duration_sec,
    _platform_summary,
    _summary_status,
    _early_exit_summary,
    _build_run_summary,
    _write_run_summary,
)
from shorts_bot.publish.gs_publish_stage import (  # noqa: F401
    MANIFEST_VIDEO_RU,
    MANIFEST_VIDEO_EN,
    _persist_thumb,
    _build_manifest,
    _write_run_manifest,
    _planned_publish_keys,
    _print_publish_plan,
    _rel_in_run_dir,
    _plan_from_manifest,
    _state_from_manifest,
)
from shorts_bot.media.gs_duration_fit import (  # noqa: F401
    _FIT_MIN_WORDS,
    _FIT_MARGIN_SEC,
    _FIT_MAX_ROUNDS,
    _fit_clips_duration,
)

log = logging.getLogger(__name__)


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


# Минимальный остаток до абсолютного дедлайна пайплайна (с), с которым
# ещё имеет смысл начинать сетевой этап/оживление. Трата времени на
# попытку с остатком меньше порога только выходит за лимит.


# Шаблонные зачины заголовков, которые убивают охваты.
# «А что, если» встречалось в прогонах дважды подряд — модель копирует
# стиль примеров из промта. Фильтр отсекает зачин до ретрая.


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
    style_info: dict = field(default_factory=dict)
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
    started_at: str = ""
    started_mono: float = 0.0
    stage_timings: dict = field(default_factory=dict)
    stage_started: float = 0.0
    timings: dict = field(default_factory=dict)
    stage_perf_started: float = 0.0
    error: str = ""
    video_duration_sec: float | None = None
    budget_sec: int = 1800
    thumb_base: object = None
    thumb_ru: object = None
    thumb_en: object = None
    title_ru: str = ""
    tags_ru: str = ""
    desc: str = ""
    video_ru: str = "short_ru.mp4"
    youtube_ready: bool = False
    yt_video: str | None = None
    yt_title: str | None = None
    yt_desc: str | None = None
    yt_tags: str | None = None
    yt_lang: str = "ru"
    stage: str = "all"
    dry_run: bool = False
    crashed: bool = False
    stage_retries: dict = field(default_factory=dict)
    stage_policy_name: str = ""
    stage_timeout_sec: float = 0.0
    stage_deadline_ts: float | None = None
    qa: dict = field(default_factory=dict)


def _enter_stage(st: _RunState, name: str) -> None:
    """Переключить текущую стадию и засечь её длительность.

    stage_timings — wall-clock (time.time, для stage_durations_sec);
    timings — монотонный time.perf_counter() (для run_summary["timings"]).
    """
    now = time.time()
    mono = time.perf_counter()
    if st.stage_started and st.current_stage and st.current_stage != name:
        st.stage_timings[st.current_stage] = round(now - st.stage_started, 3)
    if st.stage_perf_started and st.current_stage and st.current_stage != name:
        st.timings[st.current_stage] = round(mono - st.stage_perf_started, 3)
    st.current_stage = name
    st.stage_started = now
    st.stage_perf_started = mono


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


def _write_script(topic, holiday):
    gs_styles.reset_last_choice()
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
        # EN_YOUTUBE=on: фактическая публикация — EN-версия (youtube_en),
        # иначе RU (youtube). Ключ важен для идемпотентности: RU-ролик с
        # lang="ru" не должен блокировать дозапуск EN-версии.
        if getattr(plan, "en_wanted", False):
            out.add("youtube_en")
        else:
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
            120, gs_settings.get_int("PIPELINE_BUDGET_SEC", 1800)
        )
    except (TypeError, ValueError):
        return 1800


def _pipeline_deadline(st: _RunState) -> float:
    """Абсолютный дедлайн прогона (epoch-секунды): старт + бюджет."""
    return float(st.t_pipeline) + float(st.budget_sec)


def _pipeline_left(st: _RunState) -> float:
    """Сколько секунд осталось до абсолютного дедлайна (может быть < 0)."""
    return _pipeline_deadline(st) - time.time()


def _check_stage_deadline(st: _RunState) -> None:
    """Кооперативная проверка таймаута политики стадии (STAGE_TIMEOUT*).

    Вне _run_stage (stage_deadline_ts is None) — no-op.
    """
    deadline = getattr(st, "stage_deadline_ts", None)
    if deadline is None:
        return
    if time.time() >= deadline:
        name = getattr(st, "stage_policy_name", "") or st.current_stage
        raise stage_policy.StageTimeout(
            stage_policy.timeout_message(
                name, getattr(st, "stage_timeout_sec", 0.0)))


def _run_stage(st: _RunState, name: str, fn):
    """Единый хелпер стадии: ретраи + backoff + таймаут (gs_stage_policy).

    fn — callable без аргументов; возвращает результат fn().
    При исчерпании попыток пробрасывает исходное исключение (поведение
    main() прежнее: mark_failed + run_summary.status=failed).
    """
    retries = stage_policy.retries_for(name)
    timeout = stage_policy.timeout_for(name)
    prev = (st.stage_policy_name, st.stage_timeout_sec, st.stage_deadline_ts)
    attempt = 0
    try:
        while True:
            attempt += 1
            st.stage_policy_name = name
            st.stage_timeout_sec = timeout
            deadline = time.time() + timeout if timeout > 0 else None
            prev_deadline = prev[2]
            if deadline is not None and prev_deadline is not None:
                # вложенный вызов (render_en внутри _stage_english) не
                # продлевает внешний дедлайн
                deadline = min(deadline, prev_deadline)
            st.stage_deadline_ts = deadline
            try:
                _check_stage_deadline(st)
                result = fn()
                _check_stage_deadline(st)
                return result
            except Exception as e:
                if attempt > retries or not stage_policy.is_retryable(e, name):
                    raise
                delay = stage_policy.backoff_for(attempt)
                st.stage_retries[name] = st.stage_retries.get(name, 0) + 1
                print(
                    f"[stage] {name}: ошибка ({type(e).__name__}: "
                    f"{str(e)[:200]}), повтор {attempt}/{retries} "
                    f"через {delay:.1f} с",
                    file=sys.stderr,
                )
                log.warning(
                    "стадия %s: ошибка (%s: %s), повтор %d/%d через %.1f с",
                    name, type(e).__name__, str(e)[:200], attempt,
                    retries, delay,
                )
                if delay > 0:
                    time.sleep(delay)
    finally:
        st.stage_policy_name, st.stage_timeout_sec, st.stage_deadline_ts = prev


# ---------- Ограниченно-параллельная генерация медиа ----------
#
# IMAGES_PARALLEL и TTS_PARALLEL — число воркеров соответствующей стадии
# (целое 1..4). Дефолт 1 = выключено: работает буквально прежний
# последовательный путь без пула. Нечисловое, пустое или меньшее 1
# значение логируется и заменяется на 1; больше 4 — ограничивается 4.
_MEDIA_PARALLEL_MAX_WORKERS = 4
_DEFAULT_IMAGES_PARALLEL = 1
_DEFAULT_TTS_PARALLEL = 1


def _media_parallel_workers(name: str, default: int) -> int:
    """Число воркеров стадии из env: 1.._MEDIA_PARALLEL_MAX_WORKERS.

    Не задано/пусто/нечисловое → default (1 — последовательно).
    Меньше 1 → default (1); больше максимума → максимум (4).
    """
    def _invalid(raw):
        log.warning(
            "%s=%r: ожидается целое 1..%d — использую %d (последовательно)",
            name, raw, _MEDIA_PARALLEL_MAX_WORKERS, default)

    value = gs_settings.get_int(name, default, on_invalid=_invalid)
    if value < 1:
        log.warning(
            "%s=%d меньше 1 — использую %d (последовательно)",
            name, value, default)
        return default
    if value > _MEDIA_PARALLEL_MAX_WORKERS:
        log.warning(
            "%s=%d больше максимума %d — использую %d",
            name, value, _MEDIA_PARALLEL_MAX_WORKERS,
            _MEDIA_PARALLEL_MAX_WORKERS)
        return _MEDIA_PARALLEL_MAX_WORKERS
    return value


def _images_parallel() -> int:
    """Воркеры генерации изображений сцен (env IMAGES_PARALLEL, дефолт 1)."""
    return _media_parallel_workers("IMAGES_PARALLEL", _DEFAULT_IMAGES_PARALLEL)


def _tts_parallel() -> int:
    """Воркеры озвучки сцен (env TTS_PARALLEL, дефолт 1)."""
    return _media_parallel_workers("TTS_PARALLEL", _DEFAULT_TTS_PARALLEL)


def _tts_scene(i: int, s: Any, tmp_ru: str) -> tuple[float, int]:
    """Синтез озвучки одной сцены i (1-based): (raw_dur, words).

    Выполняется в воркере пула TTS_PARALLEL или последовательно в главном
    потоке. Не трогает st и общие счётчики: пишет только свои файлы
    vo{i}.wav/cap_t{i}.json. Текст сцены синтезируется целиком одним
    вызовом _tts.tts (внутренний пул реплик Yandex не ломаем).
    record_tts_speed и проверка хронометража — после сбора результатов.
    """
    from shorts_bot.content import gs_tts as _tts

    text = str(s.get("text") or "").strip()
    audio_path = os.path.join(tmp_ru, f"vo{i}.wav")
    timing_path = os.path.join(tmp_ru, f"cap_t{i}.json")
    _tts.tts(text, audio_path, timing_path, lang="ru")
    wav_path = _tts.mp3_to_wav(audio_path)
    _tts.trim_wav_edges(wav_path)
    raw_dur = float(_tts._wav_duration(wav_path) or 0.0)
    if raw_dur <= 0:
        raise RuntimeError(
            f"TTS: сцена {i} — пустое аудио (0 с), озвучка не удалась")
    words = len(plain_text(text).split())
    return raw_dur, words


def _tts_run_parallel(items: list[tuple[int, Any]], tmp_ru: str,
                      workers: int) -> list[tuple[float, int]]:
    """Ограниченный пул озвучки: не более `workers` сцен одновременно.

    Новая сцена подаётся только пока нет ошибок; после первой ошибки
    уже запущенные сцены дорабатывают, а новые не запускаются. Затем
    пробрасывается исключение сцены с минимальным индексом. Результаты
    возвращаются в порядке сцен (по индексам), а не по завершению.
    """
    results: dict[int, tuple[float, int]] = {}
    failed: list[tuple[int, BaseException]] = []
    next_pos = 0
    running: dict[Any, int] = {}
    with ThreadPoolExecutor(max_workers=workers,
                            thread_name_prefix="tts") as ex:
        while True:
            while (not failed and next_pos < len(items)
                   and len(running) < workers):
                i, s = items[next_pos]
                running[ex.submit(_tts_scene, i, s, tmp_ru)] = i
                next_pos += 1
            if not running:
                break
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for fut in done:
                idx = running.pop(fut)
                try:
                    results[idx] = fut.result()
                except BaseException as exc:  # noqa: BLE001
                    failed.append((idx, exc))
    if failed:
        failed.sort(key=lambda pair: pair[0])
        raise failed[0][1]
    return [results[i] for i, _ in items]


def _stage_tts(st: _RunState):
    """Ранняя озвучка всех RU-сцен: фактический хронометраж и скорость TTS.

    Делается ДО картинок и анимации: если суммарная длительность озвучки
    (плюс паузы-хвосты сцен) выше MAX_TOTAL_SEC — прогон останавливается
    здесь понятным сообщением, не тратя деньги на изображения/анимацию.
    Перегенерации сценария нет by design. Аудио остаётся в st.tmp_ru
    (vo{i}.wav), стадия clips возьмёт его из TTS-кэша без повторного синтеза.

    TTS_PARALLEL>1 — ограниченный пул воркеров по сценам; порядок
    результатов и durs — порядок сцен. TTS_PARALLEL=1 (дефолт) — прежний
    последовательный путь.
    """
    from shorts_bot.media import gs_clips as _clips
    from shorts_bot.content import gs_tts as _tts

    items = list(enumerate(st.scenes, 1))
    workers = _tts_parallel()
    if workers > 1 and len(items) > 1:
        results = _tts_run_parallel(items, st.tmp_ru, workers)
    else:
        results = [_tts_scene(i, s, st.tmp_ru) for i, s in items]

    durs = []
    total_words = 0
    total_audio_sec = 0.0
    for raw_dur, words in results:
        total_words += words
        total_audio_sec += raw_dur
        durs.append(max(_clips.MIN_SCENE_DUR, raw_dur + _clips.SCENE_TAIL_SEC))

    if total_audio_sec > 0 and total_words > 0:
        speed = _tts.record_tts_speed(total_words, total_audio_sec, "ru")
        if speed is not None:
            print(f"TTS: скорость речи по факту {total_words / total_audio_sec:.2f} "
                  f"слов/с (сглаженная оценка {speed:.2f})")
    total = float(base_timeline_seconds(durs))
    limit = float(MAX_TOTAL_SEC)
    print(f"Хронометраж (TTS): озвучка {total_audio_sec:.1f} с, ролик ≈ {total:.1f} с "
          f"при лимите {limit:.0f} с")
    if limit > 0 and total > limit:
        # «бюджет» в тексте: stage_policy не должен ретраить этот fail.
        raise RuntimeError(
            f"Хронометраж: озвучка {total:.1f} с > лимита {limit:.0f} с "
            f"(MAX_TOTAL_SEC) — бюджет времени исчерпан; прогон остановлен "
            f"до генерации изображений и анимации, без перегенерации сценария")
    return durs


def _probe_image_cache(scene, i, st: _RunState, reuse):
    """Ожидается ли попадание в кэш картинок для сцены i.

    None — кэш не спрашивали (reuse/готовый кадр/кэш выключен);
    True — кадр возьмётся из кэша; False — будет генерация.
    Повторяет выбор промта из gs_clips._prepare_image, ничего не создавая.
    """
    try:
        from shorts_bot.media import gs_clips as _cl
        cache_dir = getattr(_cl, "IMAGE_CACHE_DIR", "") or ""
        if not cache_dir:
            return None
        img_path = os.path.join(st.tmp_ru, f"img{i}.png")
        if os.path.exists(img_path):
            return None
        if reuse and os.path.exists(reuse):
            return None
        raw_prompt = scene.get("prompt")
        if isinstance(raw_prompt, str) and raw_prompt.strip():
            img_prompt = _cl._sanitize_prompt(raw_prompt)
            master = _cl._sanitize_prompt(st.master)
        else:
            img_prompt = _cl._sanitize_prompt(st.master)
            master = img_prompt
        key = gs_cache.image_cache_key(img_prompt, master, st.style)
        return os.path.exists(os.path.join(cache_dir, f"{key}.png"))
    except Exception:
        return None


def _log_images_budget_exhausted(st: _RunState, i: int, n: int) -> None:
    """Лог/печать пропуска сцен i..n-1 (0-based i) при исчерпании бюджета."""
    log.warning(
        "пайплайн: бюджет %d с исчерпан, пропускаем сцены %d..%d",
        st.budget_sec,
        i,
        n - 1,
    )
    print(
        f"Пайплайн: бюджет {st.budget_sec} с исчерпан — "
        f"сцены {i + 1}/{n} не генерим"
    )


def _images_prepare_one(i: int, s: Any, st: _RunState, deadline: float,
                        reuse: Any = None) -> tuple[int, Any, str, Any] | None:
    """Подготовить кадр сцены i (0-based): дедлайн/бюджет → probe → _prepare_image.

    Выполняется в воркере пула IMAGES_PARALLEL или в главном потоке.
    Не мутирует st и st.items_ru (их собирает главный поток в порядке
    сцен). Не трогает счётчики gs_cache: метрику по expected_hit пишет
    главный поток. Пишет только свои img{i}.png и потокобезопасный
    файловый кэш. None — бюджет прогона исчерпан, сцена пропускается.
    """
    _check_stage_deadline(st)
    if _pipeline_left(st) < _MIN_PIPELINE_LEFT:
        return None
    expected_hit = _probe_image_cache(s, i, st, reuse)
    if _accepts_deadline(_prepare_image):
        # gs_clips._prepare_image принимает deadline_ts (keyword-only) и
        # пробрасывает его в _flux_safe; ветка также покрывает моки с **kwargs.
        img = cast(Any, _prepare_image)(
            s, i, st.tmp_ru, st.style, st.master, reuse,
            deadline_ts=deadline,
        )
    else:
        img = _prepare_image(s, i, st.tmp_ru, st.style, st.master, reuse)
    prompt = f"{s.get('prompt') or st.master}, {st.master}, {st.style}"
    return i, img, prompt, expected_hit


def _record_images_cache(expected_hit: Any) -> None:
    """Учёт кэш-хита/промаха картинок (в главном потоке, в порядке сцен)."""
    if expected_hit is True:
        gs_cache.record_cache_hit("images")
    elif expected_hit is False:
        gs_cache.record_cache_miss("images")


def _images_run_parallel(st: _RunState, deadline: float,
                         workers: int) -> list[tuple[Any, str]]:
    """Ограниченно-параллельная подготовка кадров (IMAGES_PARALLEL>1).

    Окно из не более чем `workers` одновременно запущенных сцен: перед
    запуском каждой новой сцены (как и в последовательном пути)
    проверяются таймаут стадии и бюджет прогона. При исчерпании бюджета
    новые сцены не запускаются, уже запущенные дорабатывают (без жёсткой
    отмены). Последняя CTA-сцена использует reuse img{i-1}.png и
    запускается в главном потоке после готовности предыдущей сцены.
    items_ru собирается по индексам сцен, а не по порядку завершения.
    """
    n = len(st.scenes)
    cta_idx = n - 1 if n > 1 and _is_cta(st.scenes[n - 1]) else None
    pool_end = cta_idx if cta_idx is not None else n
    results: dict[int, tuple[Any, str, Any]] = {}
    skipped: list[int] = []
    failed: list[tuple[int, BaseException]] = []
    next_i = 0
    budget_exhausted = False
    with ThreadPoolExecutor(max_workers=workers,
                            thread_name_prefix="images") as ex:
        running: dict[Any, int] = {}
        while True:
            while (not budget_exhausted and not failed and next_i < pool_end
                   and len(running) < workers):
                _check_stage_deadline(st)
                if _pipeline_left(st) < _MIN_PIPELINE_LEFT:
                    skipped.append(next_i)
                    budget_exhausted = True
                    break
                fut = ex.submit(
                    _images_prepare_one, next_i, st.scenes[next_i], st,
                    deadline, None)
                running[fut] = next_i
                next_i += 1
            if not running:
                break
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for fut in done:
                idx = running.pop(fut)
                # Исключение воркера не теряется: копим и бросаем после
                # завершения уже запущенных (минимальный индекс сцены).
                try:
                    res = fut.result()
                except BaseException as exc:  # noqa: BLE001
                    failed.append((idx, exc))
                    continue
                if res is None:
                    skipped.append(idx)
                    budget_exhausted = True
                else:
                    results[res[0]] = (res[1], res[2], res[3])
    if failed:
        # Ошибка воркера: стадия падает и ретраится stage_policy, как и в
        # последовательном пути; при нескольких — сцена с минимальным индексом.
        failed.sort(key=lambda pair: pair[0])
        raise failed[0][1]
    if skipped:
        _log_images_budget_exhausted(st, min(skipped), n)
    elif cta_idx is not None:
        _check_stage_deadline(st)
        if _pipeline_left(st) < _MIN_PIPELINE_LEFT:
            _log_images_budget_exhausted(st, cta_idx, n)
        else:
            reuse = os.path.join(st.tmp_ru, f"img{cta_idx - 1}.png")
            res = _images_prepare_one(
                cta_idx, st.scenes[cta_idx], st, deadline, reuse)
            if res is None:
                _log_images_budget_exhausted(st, cta_idx, n)
            else:
                results[res[0]] = (res[1], res[2], res[3])
    # Пропуск из-за бюджета всегда отсекает хвост сцен: если воркер сцены
    # с индексом skip_from не успел начать до исчерпания бюджета, а
    # запущенная раньше сцена с большим индексом успела завершиться, её
    # результат отбрасывается — items_ru остаётся префиксом сцен.
    skip_from = min(skipped) if skipped else n
    ordered = [results[i] for i in sorted(results) if i < skip_from]
    # Учёт кэша — главным потоком и в порядке сцен (как в последовательном пути).
    for _, _, expected_hit in ordered:
        _record_images_cache(expected_hit)
    return [(img, prompt) for img, prompt, _ in ordered]


def _stage_images(st: _RunState):
    st.items_ru = []
    deadline = _pipeline_deadline(st)
    # Объявляем абсолютный дедлайн в gs_api (для перевода/gpt) и передаём его
    # в каждый _prepare_image → _flux_safe, чтобы ART-каскад не ретраил за его
    # пределами.
    gs_api.set_pipeline_deadline(deadline)
    try:
        n = len(st.scenes)
        workers = _images_parallel()
        if workers > 1 and n > 1:
            # IMAGES_PARALLEL>1: ограниченный пул; st.items_ru — в порядке
            # сцен (по индексам, не по завершению).
            st.items_ru = _images_run_parallel(st, deadline, workers)
            return
        # IMAGES_PARALLEL=1 (дефолт): прежний последовательный путь.
        for i, s in enumerate(st.scenes):
            _check_stage_deadline(st)
            if _pipeline_left(st) < _MIN_PIPELINE_LEFT:
                _log_images_budget_exhausted(st, i, n)
                break
            reuse = None
            if i == n - 1 and i > 0 and _is_cta(s):
                reuse = os.path.join(st.tmp_ru, f"img{i - 1}.png")
            res = _images_prepare_one(i, s, st, deadline, reuse)
            if res is None:
                _log_images_budget_exhausted(st, i, n)
                break
            _, img, prompt, expected_hit = res
            _record_images_cache(expected_hit)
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


def _stage_clips(st: _RunState):
    clips_by_idx = {}
    deadline = _pipeline_deadline(st)
    gs_api.set_pipeline_deadline(deadline)
    try:
        for i, s in enumerate(st.scenes):
            _check_stage_deadline(st)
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
        _check_stage_deadline(st)
        assemble_and_render(st.clips, st.tmp_ru, "short_ru.mp4")
        shutil.copyfile("short_ru.mp4", ru_out)
        mark_stage(st.run_id, "render_ru")
    print("Русская версия готова: short_ru.mp4")

    _check_stage_deadline(st)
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
        (gs_settings.get_raw(k) or "").strip()
        for k in ("YT_REFRESH_TOKEN", "YT_CLIENT_ID", "YT_CLIENT_SECRET")
    )
    platforms = {
        p.strip().lower()
        for p in (gs_settings.get_raw("PLATFORMS") or "vk,telegram,youtube").split(",")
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
                    _check_stage_deadline(st)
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
                    _enter_stage(st, "render_en")
                    en_out = str(run_dir(st.run_id) / "short_en.mp4")
                    if stage_done(st.run_id, "render_en") and os.path.exists(en_out):
                        print(f"[cache] render_en уже готов — использую {en_out}")
                        shutil.copyfile(en_out, "short_en.mp4")
                    else:
                        _run_stage(
                            st, "render_en",
                            lambda: assemble_and_render(
                                st.clips_en, st.tmp_en, "short_en.mp4"),
                        )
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
        except stage_policy.StageTimeout:
            raise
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


def _qa_captions(tmp_dir, clips, n_scenes) -> list | None:
    """Сегменты субтитров всех сцен с абсолютными таймингами (как их режет рендер).

    Для каждой сцены i: cap_t{i}.json масштабируется под фактическую
    длительность клипа clips[i-1].duration (gs_captions.load_segments), затем
    сегменты сдвигаются на реальное начало сцены в тайм-линии рендера:
    starts[i] = starts[i-1] + dur - xf_eff (кроссфейд между сценами, как в
    gs_render._timeline_xf), а не на сумму длительностей клипов.
    None — если таймингов нет ни у одной сцены.
    """
    from shorts_bot.media import gs_captions
    from shorts_bot.media import gs_render

    durs = []
    for i in range(n_scenes):
        dur = (float(getattr(clips[i], "duration", 0.0) or 0.0)
               if i < len(clips) else 0.0)
        durs.append(max(0.0, dur))
    xf_eff = gs_render._timeline_xf(durs) if durs else 0.0
    starts = [0.0]
    for d in durs[:-1]:
        starts.append(starts[-1] + d - xf_eff)

    segs: list = []
    for i in range(1, n_scenes + 1):
        dur = durs[i - 1]
        timing_path = os.path.join(str(tmp_dir or ""), f"cap_t{i}.json")
        if dur <= 0 or not tmp_dir or not os.path.exists(timing_path):
            continue
        offset = starts[i - 1]
        for seg in gs_captions.load_segments(timing_path, dur) or []:
            segs.append({
                "text": seg.get("text", ""),
                "start": round(offset + float(seg.get("start", 0.0)), 4),
                "dur": round(float(seg.get("dur", 0.0)), 4),
            })
    return segs or None


def _stage_qa(st: _RunState) -> None:
    """Контент-QA готовых роликов (gs_qa) перед публикацией — только отчёт.

    RU-ролик (и EN, если он собран): тишина, чёрные кадры, LUFS (цель −14),
    тайминги субтитров по сценам и заголовок обложки. Отчёт кладётся в
    st.qa -> run_summary["qa"], файлы qa_ru.json / qa_en.json — в run-каталог.
    QA_ENABLED=off — пропуск. QA никогда не останавливает публикацию:
    найденные ошибки только печатаются в лог и попадают в отчёт.
    Стадия вызывается напрямую (не через _run_stage), поэтому без ретраев.
    """
    from shorts_bot.qa import gs_qa

    qa_enabled = gs_settings.get_bool("QA_ENABLED", True)
    st.qa = {"ok": True, "enabled": bool(qa_enabled), "reports": {}}
    if not qa_enabled:
        print("[qa] QA_ENABLED=off — контент-QA пропущен")
        return
    rd = run_dir(st.run_id)

    targets: list[tuple[str, str, str | None, list, str | None]] = []
    ru_video = str(rd / "short_ru.mp4")
    if not os.path.exists(ru_video):
        ru_video = str(st.video_ru)
    targets.append(("ru", ru_video, st.tmp_ru, st.clips, st.title_ru or None))
    en_video = str(rd / "short_en.mp4")
    if os.path.exists(en_video):
        en_cover = (st.yt_title or None) if st.yt_lang == "en" else None
        targets.append(("en", en_video, st.tmp_en, st.clips_en, en_cover))

    for lang, video, tmp_dir, clips, cover in targets:
        caps = _qa_captions(tmp_dir, clips, len(clips))
        report = gs_qa.run_video_qa(video, captions=caps, cover_text=cover)
        st.qa["reports"][lang] = report
        try:
            with open(str(rd / f"qa_{lang}.json"), "w", encoding="utf-8") as fh:
                json.dump(report, fh, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001 - отчёт не должен ронять стадию
            print(f"[qa] не удалось записать qa_{lang}.json: {e}")
        issues = report.get("issues", []) or []
        errors = [it for it in issues if it.get("severity") == "error"]
        print(f"[qa] {lang}: {'OK' if report.get('ok') else 'БРАК'} — "
              f"issues: {len(issues)} (errors: {len(errors)})")
        for it in issues:
            print(f"[qa]   [{it.get('severity')}] {it.get('code')}: "
                  f"{str(it.get('message', ''))[:240]}")

    st.qa["ok"] = all(bool(r.get("ok")) for r in st.qa["reports"].values())
    if not st.qa["ok"]:
        errs = []
        for lang, r in st.qa["reports"].items():
            for it in r.get("issues", []) or []:
                if it.get("severity") == "error":
                    errs.append(f"{lang}: {it.get('message')}")
        print("[qa] найдены ошибки (публикация НЕ остановлена): "
              + "; ".join(errs)[:600])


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


# ── Манифест прогона (publish-only) ──────────────────────────────────


def _stage_publish(st: _RunState, plan: _PlatformPlan,
                   manifest: dict | None = None) -> None:
    """Опубликовать ролик на целевых платформах.

    manifest: готовый манифест прогона (publish-only читает его с диска);
    None — обычный прогон, тогда манифест пишется здесь, до публикации,
    чтобы существовал даже при частичном сбое. В dry-run не пишется.
    """
    if (manifest is None and not st.dry_run
            and st.stage in ("all", "publish")):
        _write_run_manifest(st, plan)
    recorded = set()

    def _flush(key):
        # Пишем результат платформы в state СРАЗУ после попытки, а не в
        # конце: если процесс упадёт/упадёт запись на следующей площадке,
        # уже опубликованное не уйдёт в дубль при повторном запуске с тем
        # же run_id, а упавшее/пропущенное дозапустится.
        status = (st.publication_results or {}).get(key)
        if status is None or key in recorded:
            return
        recorded.add(key)
        lang = st.yt_lang if key in ("youtube", "youtube_en") else ""
        record_publication(st.run_id, key, status, topic=st.topic, lang=lang)

    if st.stage in ("all", "publish") and not st.dry_run:
        # RU- и EN-версии идут на один канал, но учитываются раздельно:
        # если упала/не собралась EN-версия, RU-ролик (youtube, lang=ru)
        # не должен мешать дозапуску EN при следующем прогоне.
        _check_stage_deadline(st)
        yt_platform = "youtube_en" if st.yt_lang == "en" else "youtube"
        if st.youtube_ready and is_platform_published(st.run_id, yt_platform):
            print(f"[skip] YouTube: run {st.run_id} уже опубликован — пропускаю")
        elif st.youtube_ready:
            if st.yt_lang == "ru":
                yt_thumb = st.thumb_ru
            else:
                yt_thumb = st.thumb_en or st.thumb_ru
            _try_publish(
                st,
                "YouTube",
                upload_youtube,
                st.yt_video,
                st.yt_title,
                st.yt_desc,
                st.yt_tags,
                st.yt_lang,
                yt_thumb,
                platform=yt_platform,
            )
            _flush(yt_platform)
            if st.publication_results.get(yt_platform) == "ok":
                st.published_any = True
        elif "youtube" in plan.platforms:
            print(
                "YouTube: пропущен — русская версия не готова"
            )

        _check_stage_deadline(st)
        if is_platform_published(st.run_id, "vk"):
            print(f"[skip] VK: run {st.run_id} уже опубликован — пропускаю")
            st.vk_video_uploaded = True
        elif "vk" in plan.platforms and COMMUNITY_TOKEN:
            vk_status = _try_publish(
                st, "VK", publish_vk, st.video_ru, st.title_ru, st.desc)
            _flush("vk")
            if vk_status == "ok":
                st.published_any = True
            if vk_status in ("ok", "manual", "ambiguous"):
                st.vk_video_uploaded = True
        elif "vk" in plan.platforms:
            print("VK: пропущен (нет VK_COMMUNITY_TOKEN)")

        # VK_MODE=clip: publish_vk уже публикует Клип. Отдельный пункт
        # vk_clip дал бы второй клип — пропускаем дубль.
        _check_stage_deadline(st)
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
                clip_status = _try_publish(
                    st,
                    "VK Clip",
                    publish_vk_clip,
                    st.video_ru,
                    st.title_ru,
                    st.desc,
                    manual_fallback=not st.vk_video_uploaded,
                )
                _flush("vk_clip")
                if clip_status == "ok":
                    st.published_any = True
            else:
                print("VK Clip: пропущен (нет VK_USER_TOKEN)")

        _check_stage_deadline(st)
        if is_platform_published(st.run_id, "telegram"):
            print(f"[skip] Telegram: run {st.run_id} уже опубликован — пропускаю")
        elif "telegram" in plan.platforms and TG and TG_CHAT:
            tg_status = _try_publish(st, "Telegram", send_tg, st.video_ru, st.desc)
            _flush("telegram")
            if tg_status == "ok":
                st.published_any = True
        elif "telegram" in plan.platforms:
            print("Telegram: пропущен (нет TG_BOT_TOKEN / TG_CHAT_ID)")
    else:
        if st.dry_run and st.stage == "publish":
            _print_publish_plan(st, plan)
        print("[dry-run / stage] публикация пропущена")

    # Учёт результата по платформам: частичный успех не приведёт к
    # повторной публикации туда, где уже ok. Ошибка записи state — критична.
    # Дозаписываем всё, что ещё не попало в state (страховка на случай
    # результатов, добавленных в обход _flush).
    for platform in list((st.publication_results or {}).keys()):
        _flush(platform)

    if st.published_any:
        mark_published(st.run_id, st.topic)
        notify_success(
            st.run_id, st.topic,
            manual=st.manual_publications or None,
            ambiguous=st.ambiguous_publications or None,
        )


def _print_stderr(text: str) -> None:
    """Напечатать в stderr, не падая, если поток недоступен (pythonw и т.п.)."""
    stream = sys.stderr
    if stream is None:
        return
    try:
        print(text, file=stream)
    except (OSError, UnicodeError):
        pass


def _validate_config_or_exit() -> int | None:
    """Проверить конфигурацию до создания прогона/стадий.

    Предупреждения уходят в лог. Если есть ошибки — печатает «Конфигурация: ...»
    в лог и stderr и возвращает 2 (вызывающий код сразу выходит: ничего не
    генерируется и не создаётся, включая runs/<id>). Если ошибок нет — None.
    """
    errors, warnings = check_config()
    for text in warnings:
        log.warning("Конфигурация: %s", text)
    if not errors:
        return None
    for text in errors:
        log.error("Конфигурация: %s", text)
        _print_stderr(f"Конфигурация: {text}")
    _print_stderr(
        f"Конфигурация: ошибок {len(errors)} — запуск остановлен, ничего не создано. "
        "Исправьте .env/окружение (подробный отчёт: python generate_short.py --check-config)."
    )
    return 2


def main(dry_run: bool = False, stage: str = "all", run_id: str | None = None,
         run_dir_path: str | None = None):
    if stage == "publish":
        # --stage publish = только публикация из runs/<run_id>/manifest.json:
        # сценарий/кадры/анимация/рендер/озвучка не выполняются.
        return _main_publish_only(
            dry_run=dry_run, run_id=run_id, run_dir_path=run_dir_path)
    _setup_logging()
    started_at = _utc_iso()
    started_mono = time.time()
    config_rc = _validate_config_or_exit()
    if config_rc is not None:
        return config_rc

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
    st = _RunState(
        topic=topic,
        run_id=run_id,
        stage=stage,
        dry_run=dry_run,
        started_at=started_at,
        started_mono=started_mono,
    )
    gs_cache.reset_cache_stats()
    _enter_stage(st, "script")
    try:
        with gs_progress.stage(3, "Пишу сценарий", hint="YandexGPT: промт + сцены"):
            scenes, story, master, style, char = _run_stage(
                st, "script", lambda: _write_script(topic, holiday))
    except Exception as e:
        log.exception("этап сценария упал")
        print(f"КРИТИЧНО: этап сценария упал — {type(e).__name__}: {e}")
        mark_failed(run_id, "script", str(e))
        try:
            notify_failure(run_id, "script", str(e))
        except Exception as ne:
            log.exception("notify_failure упал: %s", ne)
        _write_run_summary(_early_exit_summary(
            run_id, topic, status="failed", exit_code=1, stage="script",
            started_at=started_at, started_mono=started_mono,
            error=redact(str(e)),
            timings=dict(st.timings),
            retries=dict(st.stage_retries),
        ))
        return 1

    st.style_info = gs_styles.last_choice() or {}
    if st.style_info.get("id"):
        try:
            set_last_prompt_style(st.style_info["id"])
        except Exception:
            pass

    plan = _plan_platforms()
    exit_code = _early_exit_code(run_id, topic, scenes, stage, plan)
    if exit_code is not None:
        _write_run_summary(_early_exit_summary(
            run_id, topic,
            status="failed" if exit_code else "ok",
            exit_code=exit_code, stage=stage,
            started_at=started_at, started_mono=started_mono,
            timings=dict(st.timings),
            retries=dict(st.stage_retries),
            style=st.style_info,
        ))
        return exit_code

    st.scenes = scenes
    st.story = story
    st.master = master
    st.style = style
    st.char = char
    st.tmp_ru = tempfile.mkdtemp()
    st.budget_sec = _pipeline_budget_sec()
    st.t_pipeline = time.time()

    try:
        # ── Ранняя озвучка: хронометраж до картинок/анимации ──────
        # Если озвучка не влезает в MAX_TOTAL_SEC — падаем здесь, не тратя
        # деньги на генерацию изображений и анимации (без перегенерации).
        _enter_stage(st, "tts")
        _run_stage(st, "tts", lambda: _stage_tts(st))

        # ── ЭТАП 4: картинки ─────────────────────────────────────
        _enter_stage(st, "images")
        with gs_progress.stage(4, "Рисую картинки",
                               hint=f"Alice AI: {len(st.scenes)} кадров, ~4 сек на кадр"):
            _run_stage(st, "images", lambda: _stage_images(st))

        # ── ЭТАП 5: оживление (HF → Kaggle fallback) ─────────────
        _enter_stage(st, "animate")
        with gs_progress.stage(5, "Оживляю (HF → Kaggle fallback)",
                               hint="HF Space: ~30–40 сек/сцену; Kaggle: ~30 мин если HF не сработал"):
            _run_stage(st, "animate", lambda: _stage_animate(st))

        # ── ЭТАП 6: сборка клипов ────────────────────────────────
        _enter_stage(st, "clips")
        with gs_progress.stage(6, "Собираю клипы",
                               hint="Ken Burns + субтитры + тизеры + анимации"):
            _run_stage(st, "clips", lambda: _stage_clips(st))

        # ── ЭТАП 7: русское видео ────────────────────────────────
        with gs_progress.stage(7, "Собираю русское видео",
                               hint="ffmpeg: склейка + музыка + голос + обложка"):
            _enter_stage(st, "render_ru")
            _run_stage(st, "render_ru", lambda: _stage_render_ru(st))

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

        _enter_stage(st, "render_en")
        _run_stage(st, "render_en", lambda: _stage_english(st, plan))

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

        _enter_stage(st, "qa")
        try:
            _stage_qa(st)
        except Exception as e:  # noqa: BLE001 — QA не должен ронять прогон
            print(f"[qa] ошибка проверки (публикация продолжается): {e}")
            st.qa = {"ok": True, "enabled": True, "reports": {},
                     "error": str(e)[:300]}

        gs_progress.step(9, "Публикую",
                         hint=f"платформы: {', '.join(sorted(plan.platforms)) or 'нет'}")

        _enter_stage(st, "publish")
        _run_stage(st, "publish", lambda: _stage_publish(st, plan))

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
        st.error = redact(str(e))
        mark_failed(st.run_id, st.current_stage, str(e))
        try:
            notify_failure(st.run_id, st.current_stage, str(e))
        except Exception as ne:
            log.exception("notify_failure упал: %s", ne)
    finally:
        if st.video_duration_sec is None:
            st.video_duration_sec = _video_duration_sec(st.clips)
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

    rc = _report_result(st)
    _write_run_summary(
        _build_run_summary(st, status=_summary_status(st, rc), exit_code=rc)
    )
    return rc


def _main_publish_only(dry_run: bool = False, run_id: str | None = None,
                       run_dir_path: str | None = None) -> int:
    """--stage publish: публикация строго из манифеста, без генерации."""
    global VK_MODE
    _setup_logging()
    started_at = _utc_iso()
    started_mono = time.time()
    config_rc = _validate_config_or_exit()
    if config_rc is not None:
        return config_rc

    gs_progress.banner(
        [f"Запуск: {'DRY-RUN' if dry_run else 'publish-only'}",
         "Публикую из манифеста (генерация/рендер пропущены)"],
        emoji="📤",
    )

    try:
        rid, rd, manifest = gs_manifest.resolve_run(
            str(gs_cache.RUNS_DIR), run_id=run_id, run_dir_path=run_dir_path)
    except gs_manifest.ManifestError as e:
        print(f"Ошибка: {e}", file=sys.stderr)
        log.error("publish-only: %s", e)
        _write_run_summary(_early_exit_summary(
            str(run_id or run_dir_path or ""), "", status="failed",
            exit_code=1, stage="publish", started_at=started_at,
            started_mono=started_mono, error=str(e),
        ))
        return 1

    if run_id or run_dir_path:
        print(f"[publish] run_id={rid} ({rd})")
        log.info("publish-only: run_id=%s (%s)", rid, rd)
    else:
        print(f"[publish] выбран самый свежий прогон: run_id={rid} ({rd})")
        log.info("publish-only: выбран самый свежий прогон: run_id=%s (%s)",
                 rid, rd)

    plan = _plan_from_manifest(manifest)
    st = _state_from_manifest(
        manifest, rd, dry_run=dry_run, started_at=started_at,
        started_mono=started_mono)
    st.run_id = rid

    targets = manifest.get("targets") or {}
    old_vk_mode = VK_MODE
    old_mfk = getattr(gs_publish, "YT_MADE_FOR_KIDS", None)
    try:
        if targets.get("vk_mode"):
            # Только для выбора ветки дубля vk_clip (VK-часть не трогаем).
            VK_MODE = str(targets["vk_mode"])
        if "yt_made_for_kids" in manifest:
            gs_publish.YT_MADE_FOR_KIDS = bool(manifest["yt_made_for_kids"])

        gs_progress.step(
            9, "Публикую",
            hint=f"из манифеста: {', '.join(sorted(plan.platforms)) or 'нет'}")

        _enter_stage(st, "publish")
        _run_stage(
            st, "publish",
            lambda: _stage_publish(st, plan, manifest=manifest))

        if dry_run:
            gs_progress.skip(9, "Публикую", reason="dry-run")
            _write_run_summary(_build_run_summary(
                st, status="ok", exit_code=0))
            return 0

        # Площадки, пропущенные как уже опубликованные, в state уже ok;
        # отражаем это в сводке, иначе прогон выглядит как «ничего не
        # опубликовано». В state повторно не пишем.
        for key in _planned_publish_keys(st, plan):
            if key in (st.publication_results or {}):
                continue
            if is_platform_published(st.run_id, key):
                st.publication_results[key] = "ok"
                print(f"[skip] {key}: уже опубликовано (по state) — пропускаю")
            else:
                st.publication_results[key] = "skipped"
        if any(v == "ok" for v in st.publication_results.values()):
            st.published_any = True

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
                parts.append(
                    "не подтверждено: " + ", ".join(st.ambiguous_publications))
            gs_progress.fail(
                9, "Публикую",
                err="нет подтверждённых публикаций; " + "; ".join(parts))
        else:
            gs_progress.skip(9, "Публикую", reason="все платформы пропущены")
    except Exception as e:
        log.exception("publish-only упал")
        print(f"КРИТИЧНО: публикация упала — {type(e).__name__}: {e}")
        st.crashed = True
        st.error = redact(str(e))
        try:
            mark_failed(st.run_id, "publish", str(e))
        except Exception as me:
            log.exception("mark_failed упал: %s", me)
        try:
            notify_failure(st.run_id, "publish", str(e))
        except Exception as ne:
            log.exception("notify_failure упал: %s", ne)
    finally:
        VK_MODE = old_vk_mode
        if old_mfk is not None:
            gs_publish.YT_MADE_FOR_KIDS = old_mfk

    rc = _report_result(st)
    _write_run_summary(
        _build_run_summary(st, status=_summary_status(st, rc), exit_code=rc))
    return rc


def _build_parser() -> argparse.ArgumentParser:
    """Аргументы CLI (описание и примеры — см. gs_cli.build_parser)."""
    return gs_cli.build_parser()


if __name__ == "__main__":
    sys.exit(gs_cli.main(sys.argv[1:], runner=main))
