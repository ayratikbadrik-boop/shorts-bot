# -*- coding: utf-8 -*-
"""Проверка конфигурации shorts-bot (gs_config_check).

Leaf-модуль: только stdlib + gs_settings. Ничего не печатает, не меняет
окружение и не создаёт файлов — возвращает списки человеческих сообщений
на русском языке (errors, warnings).

Правило разделения:
* ошибка (error) — бот гарантированно упадёт или поведёт себя непредсказуемо
  (мусор в перечислении, которое код не проверяет, нечисловое/недопустимое
  значение числового параметра, список площадок без единой площадки);
* предупреждение (warning) — поведение остаётся предсказуемым (код подставит
  значение по умолчанию или приведёт значение к диапазону), но пользователь
  должен знать, что его настройка не применена так, как он ожидал.

Секреты (токены, ключи) никогда не попадают в отчёт: для них выводится
только «задан» / «не задан».
"""
from __future__ import annotations

import math
import os
from typing import Mapping

from shorts_bot.infra import gs_settings

# Допустимые булевы литералы (как в gs_settings.get_bool).
TRUE_VALUES = ("1", "on", "yes", "true")
FALSE_VALUES = ("0", "off", "no", "false")

# Площадки, которые реально публикуются (shorts_bot.pipeline._plan_platforms).
SUPPORTED_PLATFORMS = ("vk", "telegram", "youtube")
# Служебная площадка VK Клипов: включается отдельно (VK_USER_TOKEN), в PLATFORMS
# не документирована, но код её понимает — поэтому только предупреждение.
SERVICE_PLATFORMS = ("vk_clip",)
DEFAULT_PLATFORMS = "vk,telegram,youtube"

GEN_BACKENDS = ("hf", "yandex")
TTS_BACKENDS = ("yandex", "silero")
VK_MODES = ("wall", "clip", "manual")

# Булевы флаги конфигурации (значение вне 0/1/on/off/yes/no/true/false —
# предупреждение: код молча подставит значение по умолчанию).
BOOL_FLAGS = (
    "EN_YOUTUBE",
    "YT_UPLOAD",
    "YT_MADE_FOR_KIDS",
    "TTS_FALLBACK",
    "ANSWER_TEASE",
    "THUMBNAIL",
    "THUMB_TEXT",
    "USE_KAGGLE",
    "KEEP_TMP",
    "KEEP_VIDEO",
    "USE_HF_ANIM",
    "USE_HF_IMAGE",
    "ANIM_UPSCALE",
    "HF_DO_REWRITE",
    "HF_FORCE_REANIMATE",
    "QA_ENABLED",
    "TTS_CACHE",
    "HF_IMAGE_RANDOMIZE_SEED",
    "TG_NOTIFY_STATUSES",
)

# Секреты: в отчёте только факт наличия (список согласован с gs_redact).
SECRET_KEYS = (
    "YANDEX_API_KEY",
    "YT_CLIENT_SECRET",
    "YT_REFRESH_TOKEN",
    "VK_COMMUNITY_TOKEN",
    "VK_USER_TOKEN",
    "VK_USER_REFRESH",
    "TG_BOT_TOKEN",
    "HF_TOKEN",
    "KAGGLE_KEY",
    "GH_PAT",
    "GITHUB_TOKEN",
    "GH_TOKEN",
)

# Несекретные идентификаторы доступов: тоже только «задан» / «не задан».
ACCESS_KEYS = (
    "YANDEX_FOLDER_ID",
    "YT_CLIENT_ID",
    "VK_GROUP_ID",
    "TG_CHAT_ID",
    "KAGGLE_USERNAME",
)

# Поля отчёта «Настройки» (несекретные значения) и известные значения
# по умолчанию для подсказки «не задано; по умолчанию: ...».
REPORT_FIELDS = (
    "PLATFORMS",
    "GEN_BACKEND",
    "TTS_BACKEND",
    "VK_MODE",
    "EN_YOUTUBE",
    "YT_UPLOAD",
    "YT_MADE_FOR_KIDS",
    "TTS_FALLBACK",
    "ANSWER_TEASE",
    "THUMBNAIL",
    "THUMB_TEXT",
    "USE_KAGGLE",
    "USE_HF_ANIM",
    "USE_HF_IMAGE",
    "KEEP_TMP",
    "KEEP_VIDEO",
    "QA_ENABLED",
    "MAX_TOTAL_SEC",
    "RENDER_FPS",
    "STAGE_RETRIES",
    "STAGE_RETRY_BACKOFF_SEC",
    "STAGE_TIMEOUT_SEC",
    "HF_ANIM_PARALLEL",
    "IMAGES_PARALLEL",
    "TTS_PARALLEL",
    "HF_ANIM_DEADLINE_SEC",
    "ANIM_INTERP_FPS",
)
REPORT_DEFAULTS = {
    "PLATFORMS": DEFAULT_PLATFORMS,
    "GEN_BACKEND": "hf",
    "TTS_BACKEND": "yandex",
    "VK_MODE": "wall",
    "EN_YOUTUBE": "off",
    "YT_UPLOAD": "on",
    "YT_MADE_FOR_KIDS": "off",
    "TTS_FALLBACK": "on",
    "ANSWER_TEASE": "on",
    "THUMBNAIL": "on",
    "THUMB_TEXT": "on",
    "USE_KAGGLE": "авто (по ключам Kaggle)",
    "MAX_TOTAL_SEC": "58",
    "RENDER_FPS": "30",
    "STAGE_RETRIES": "1",
    "STAGE_RETRY_BACKOFF_SEC": "5",
    "STAGE_TIMEOUT_SEC": "0 (без ограничения)",
    "HF_ANIM_PARALLEL": "2",
    "IMAGES_PARALLEL": "1",
    "TTS_PARALLEL": "1",
    "ANIM_INTERP_FPS": "0",
}

_YT_REQUIRED = ("YT_REFRESH_TOKEN", "YT_CLIENT_ID", "YT_CLIENT_SECRET")


# ---------------------------------------------------------------------------
# Чтение значений
# ---------------------------------------------------------------------------

def _clean(value) -> str:
    """Снять пробелы и обрамляющие кавычки (как gs_settings._clean)."""
    if value is None:
        return ""
    return str(value).strip().strip('"').strip("'").strip()


def _raw(env: Mapping[str, str] | None, name: str) -> str | None:
    """Сырое значение переменной: из env (если передан) или из os.environ."""
    if env is None:
        return gs_settings.get_raw(name)
    value = env.get(name)
    return None if value is None else str(value)


def _show(value, limit: int = 60) -> str:
    """Безопасное представление значения в сообщении (одна строка, с обрезкой)."""
    text = " ".join(str(value).split())
    if not text:
        return "(пусто)"
    if len(text) > limit:
        text = text[: limit - 3] + "..."
    return text


def _int_value(raw) -> tuple[int | None, str | None]:
    """Разобрать целое. Возвращает (значение, текст ошибки); пусто — (None, None)."""
    text = _clean(raw)
    if text == "":
        return None, None
    try:
        return int(text), None
    except ValueError:
        return None, f"«{_show(raw)}» — не целое число"


def _float_value(raw) -> tuple[float | None, str | None]:
    """Разобрать конечное число. Пусто — (None, None)."""
    text = _clean(raw)
    if text == "":
        return None, None
    try:
        value = float(text)
    except ValueError:
        return None, f"«{_show(raw)}» — не число"
    if not math.isfinite(value):
        return None, f"«{_show(raw)}» — не конечное число"
    return value, None


def _flag_on(raw) -> bool:
    """Включён ли флаг по правилам gs_settings.get_flag (default=False)."""
    return _clean(raw).lower() not in ("",) + FALSE_VALUES


def _is_set(raw) -> bool:
    return raw is not None and str(raw).strip() != ""


# ---------------------------------------------------------------------------
# Проверки
# ---------------------------------------------------------------------------

def _check_platforms(env, errors, warnings) -> list[str]:
    """PLATFORMS: вернуть разобранный список площадок (как код)."""
    raw = _raw(env, "PLATFORMS")
    if raw is None or raw == "":
        return DEFAULT_PLATFORMS.split(",")
    platforms: list[str] = []
    seen: set[str] = set()
    empty = 0
    for part in str(raw).split(","):
        item = part.strip().lower()
        if not item:
            empty += 1
            continue
        if item in seen:
            warnings.append(
                f"PLATFORMS: площадка «{item}» указана дважды — повтор будет проигнорирован")
            continue
        seen.add(item)
        platforms.append(item)
    if empty and platforms:
        warnings.append(
            f"PLATFORMS: пустые элементы в списке «{_show(raw)}» (лишние запятые) игнорируются")
    if not platforms:
        errors.append(
            f"PLATFORMS: значение «{_show(raw)}» не содержит ни одной площадки — "
            "публиковать некуда (допустимо: vk, telegram, youtube)")
        return platforms
    for item in platforms:
        if item in SUPPORTED_PLATFORMS:
            continue
        if item in SERVICE_PLATFORMS:
            warnings.append(
                f"PLATFORMS: «{item}» — служебная площадка VK Клипов "
                "(публикуется только при заданном VK_USER_TOKEN)")
            continue
        errors.append(
            f"PLATFORMS: неизвестная площадка «{_show(item)}» — допустимо: vk, telegram, youtube")
    return platforms


def _check_backends(env, errors, warnings) -> None:
    # GEN_BACKEND код читает без снятия кавычек и без _clean: (raw or "hf").strip().lower().
    raw = _raw(env, "GEN_BACKEND")
    val = (raw or "hf").strip().lower()
    if val not in GEN_BACKENDS:
        errors.append(
            f"GEN_BACKEND: недопустимое значение «{_show(raw)}» — ожидается hf или yandex "
            "(сейчас молча используется hf)")

    # TTS_BACKEND: неизвестный движок gs_tts заменяет на yandex с предупреждением.
    raw = _raw(env, "TTS_BACKEND")
    val = _clean(raw).strip().lower()
    if val and val not in TTS_BACKENDS:
        warnings.append(
            f"TTS_BACKEND: неизвестный движок «{_show(raw)}» — поддерживаются yandex и silero, "
            "будет использован yandex")


def _check_vk_mode(env, errors) -> None:
    # VK_MODE код читает без снятия кавычек: (raw or "wall").strip().lower().
    raw = _raw(env, "VK_MODE")
    val = (raw or "wall").strip().lower()
    if val not in VK_MODES:
        errors.append(
            f"VK_MODE: недопустимое значение «{_show(raw)}» — ожидается wall, clip или manual "
            "(иначе публикация во VK ведёт себя непредсказуемо)")


def _check_numbers(env, errors, warnings) -> None:
    # MAX_TOTAL_SEC: gs_config берёт max(10, min(60, _safe_int("MAX_TOTAL_SEC", "58"))),
    # _safe_int при ошибке печатает WARN и подставляет 58.
    value, bad = _int_value(_raw(env, "MAX_TOTAL_SEC"))
    if bad:
        errors.append(
            f"MAX_TOTAL_SEC: {bad} — ожидается целое число секунд (10..60); "
            "сейчас будет использовано 58")
    elif value is not None:
        if value <= 0:
            errors.append(f"MAX_TOTAL_SEC: {value} — должно быть больше 0 (допустимый диапазон 10..60)")
        elif value < 10 or value > 60:
            actual = min(60, max(10, value))
            warnings.append(
                f"MAX_TOTAL_SEC: {value} вне диапазона 10..60 — будет применено {actual}")

    # STAGE_RETRIES: stage_policy.retries_for — при ошибке берёт 1, отрицательное → 0.
    value, bad = _int_value(_raw(env, "STAGE_RETRIES"))
    if bad:
        errors.append(
            f"STAGE_RETRIES: {bad} — ожидается целое число >= 0 (число повторов стадии); "
            "сейчас будет использовано 1")
    elif value is not None and value < 0:
        errors.append(f"STAGE_RETRIES: {value} — должно быть >= 0 (число повторов стадии)")

    # STAGE_RETRY_BACKOFF_SEC: при ошибке 5.0, отрицательное → 0.0.
    value, bad = _float_value(_raw(env, "STAGE_RETRY_BACKOFF_SEC"))
    if bad:
        errors.append(
            f"STAGE_RETRY_BACKOFF_SEC: {bad} — ожидается число секунд >= 0; "
            "сейчас будет использовано 5")
    elif value is not None and value < 0:
        errors.append(f"STAGE_RETRY_BACKOFF_SEC: {value} — должно быть >= 0 (секунды)")

    # STAGE_TIMEOUT_SEC: общий тайм-аут стадии, 0 — без ограничения.
    value, bad = _float_value(_raw(env, "STAGE_TIMEOUT_SEC"))
    if bad:
        errors.append(
            f"STAGE_TIMEOUT_SEC: {bad} — ожидается число секунд >= 0 "
            "(0 — без ограничения); сейчас будет использовано 0")
    elif value is not None and value < 0:
        errors.append(f"STAGE_TIMEOUT_SEC: {value} — должно быть >= 0 (0 — без ограничения)")

    # STAGE_TIMEOUT_<STAGE>: индивидуальные тайм-ауты стадий.
    if env is None:
        keys = sorted(k for k in os.environ if k.startswith("STAGE_TIMEOUT_") and k != "STAGE_TIMEOUT_SEC")
    else:
        keys = sorted(k for k in env if k.startswith("STAGE_TIMEOUT_") and k != "STAGE_TIMEOUT_SEC")
    for key in keys:
        value, bad = _float_value(_raw(env, key))
        if bad:
            errors.append(
                f"{key}: {bad} — ожидается число секунд >= 0 (0 — без ограничения); "
                "сейчас будет использован общий STAGE_TIMEOUT_SEC")
        elif value is not None and value < 0:
            errors.append(f"{key}: {value} — должно быть >= 0 (0 — без ограничения)")

    # HF_ANIM_PARALLEL: 1..4, иначе код молча берёт 2 (мусор) или 1 (<=0).
    value, bad = _int_value(_raw(env, "HF_ANIM_PARALLEL"))
    if bad:
        errors.append(
            f"HF_ANIM_PARALLEL: {bad} — ожидается целое число 1..4; сейчас будет использовано 2")
    elif value is not None and not 1 <= value <= 4:
        errors.append(
            f"HF_ANIM_PARALLEL: {value} — допустимо от 1 до 4 (1 — последовательно, 4 — максимум)")

    # HF_ANIM_DEADLINE_SEC: бюджет времени анимации в HF, должен быть > 0.
    value, bad = _float_value(_raw(env, "HF_ANIM_DEADLINE_SEC"))
    if bad:
        errors.append(f"HF_ANIM_DEADLINE_SEC: {bad} — ожидается число секунд больше 0")
    elif value is not None and value <= 0:
        errors.append(f"HF_ANIM_DEADLINE_SEC: {value} — должно быть больше 0 (секунды)")

    # IMAGES_PARALLEL / TTS_PARALLEL: число воркеров 1..4; дефолт 1 —
    # последовательно. Нечисловое, пустое или меньшее 1 значение код
    # заменяет на 1, больше 4 — ограничивает 4
    # (pipeline._media_parallel_workers).
    for name in ("IMAGES_PARALLEL", "TTS_PARALLEL"):
        value, bad = _int_value(_raw(env, name))
        if bad:
            errors.append(
                f"{name}: {bad} — ожидается целое число 1..4; сейчас будет использовано 1 "
                "(последовательно)")
        elif value is not None and not 1 <= value <= 4:
            safe = max(1, min(4, value))
            errors.append(
                f"{name}: {value} — допустимо от 1 до 4 (1 — последовательно, 4 — максимум); "
                f"сейчас будет использовано {safe}")

    # ANIM_INTERP_FPS: 0 — выкл, иначе целое 24..120; вне этого код выключает
    # интерполяцию кадров (gs_animate_batch._interp_target_fps).
    raw_interp = _clean(_raw(env, "ANIM_INTERP_FPS")).lower()
    if raw_interp not in ("off", "no", "false"):
        value, bad = _int_value(_raw(env, "ANIM_INTERP_FPS"))
        if bad:
            errors.append(
                f"ANIM_INTERP_FPS: {bad} — ожидается целое число 0 (выкл) или 24..120; "
                "сейчас интерполяция будет выключена")
        elif value is not None and value != 0 and not 24 <= value <= 120:
            errors.append(
                f"ANIM_INTERP_FPS: {value} — допустимо 0 (выкл) или 24..120; "
                "сейчас интерполяция будет выключена")


def _check_bool_flags(env, warnings) -> None:
    for name in BOOL_FLAGS:
        raw = _raw(env, name)
        text = _clean(raw).lower()
        if text == "" or text in TRUE_VALUES or text in FALSE_VALUES:
            continue
        warnings.append(
            f"{name}: значение «{_show(raw)}» — не булев флаг "
            "(допустимо: 0/1, on/off, yes/no, true/false); будет использовано значение по умолчанию")


def _check_en_youtube(env, platforms, warnings) -> None:
    raw = _raw(env, "EN_YOUTUBE")
    if not _flag_on(raw):
        return
    if "youtube" not in platforms:
        warnings.append(
            "EN_YOUTUBE: английская версия включена, но площадки youtube нет в PLATFORMS — "
            "английский ролик не будет опубликован")
    if _clean(_raw(env, "YT_UPLOAD")).lower() in FALSE_VALUES:
        warnings.append(
            "EN_YOUTUBE: английская версия включена, но YT_UPLOAD выключен — "
            "загрузка на YouTube не выполняется")
    missing = [name for name in _YT_REQUIRED if not _is_set(_raw(env, name))]
    if missing:
        warnings.append(
            "EN_YOUTUBE: английская версия включена, но не заданы "
            + ", ".join(missing) + " — загрузка на YouTube будет пропущена")


def check_config(env: Mapping[str, str] | None = None) -> tuple[list[str], list[str]]:
    """Проверить конфигурацию.

    env — словарь/маппинг с переменными окружения (для тестов); если None,
    читается os.environ через gs_settings.get_raw.

    Возвращает (errors, warnings) — списки сообщений на русском; пустой
    список ошибок означает, что конфигурация пригодна для запуска.
    """
    errors: list[str] = []
    warnings: list[str] = []
    platforms = _check_platforms(env, errors, warnings)
    _check_backends(env, errors, warnings)
    _check_vk_mode(env, errors)
    _check_numbers(env, errors, warnings)
    _check_bool_flags(env, warnings)
    _check_en_youtube(env, platforms, warnings)
    return errors, warnings


# ---------------------------------------------------------------------------
# Отчёт для --check-config
# ---------------------------------------------------------------------------

def format_report(
    env: Mapping[str, str] | None = None,
    errors: list[str] | None = None,
    warnings: list[str] | None = None,
) -> str:
    """Текст отчёта для --check-config: что заполнено, что не так, без секретов."""
    if errors is None or warnings is None:
        checked_errors, checked_warnings = check_config(env)
        if errors is None:
            errors = checked_errors
        if warnings is None:
            warnings = checked_warnings

    lines: list[str] = []
    lines.append("=== Проверка конфигурации shorts-bot ===")
    lines.append("")

    lines.append(f"Ошибки ({len(errors)}):")
    if errors:
        for text in errors:
            lines.append(f"  - {text}")
    else:
        lines.append("  нет")
    lines.append("")

    lines.append(f"Предупреждения ({len(warnings)}):")
    if warnings:
        for text in warnings:
            lines.append(f"  - {text}")
    else:
        lines.append("  нет")
    lines.append("")

    lines.append("Настройки (несекретные значения из окружения / .env):")
    width = max(len(name) for name in REPORT_FIELDS)
    for name in REPORT_FIELDS:
        raw = _raw(env, name)
        shown = _show(_clean(raw), limit=80) if _clean(raw) != "" else ""
        if shown:
            lines.append(f"  {name.ljust(width)} = {shown}")
        else:
            default = REPORT_DEFAULTS.get(name, "значение по умолчанию")
            lines.append(f"  {name.ljust(width)} = (не задано; по умолчанию: {default})")
    lines.append("")

    lines.append("Секреты и доступы (только наличие; значения не выводятся):")
    acc_width = max(len(name) for name in SECRET_KEYS + ACCESS_KEYS)
    for name in SECRET_KEYS + ACCESS_KEYS:
        state = "задан" if _is_set(_raw(env, name)) else "не задан"
        lines.append(f"  {name.ljust(acc_width)} : {state}")
    lines.append("")

    if errors:
        lines.append(
            f"Итог: ошибок {len(errors)}, предупреждений {len(warnings)} — "
            "конфигурация с ошибками, запуск невозможен.")
    elif warnings:
        lines.append(
            f"Итог: ошибок нет, предупреждений {len(warnings)} — запуск возможен, "
            "проверьте предупреждения.")
    else:
        lines.append("Итог: ошибок и предупреждений нет — конфигурация в порядке.")
    return "\n".join(lines)
