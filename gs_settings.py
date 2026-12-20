# -*- coding: utf-8 -*-
"""Единый слой чтения настроек из переменных окружения (leaf-модуль, только stdlib).

Все функции читают значение в момент вызова: патчи os.environ и reload
модулей-потребителей работают как раньше. Секреты никогда не логируются и
не попадают в текст ошибок.
"""

import os

_TRUE_VALUES = ("1", "on", "yes", "true")
_FALSE_VALUES = ("0", "off", "no", "false")
_KNOWN_BOOL = _TRUE_VALUES + _FALSE_VALUES


def get_raw(name):
    """Сырое значение переменной окружения (None, если переменная не задана)."""
    return os.environ.get(name)


def _clean(value):
    if value is None:
        return ""
    return str(value).strip().strip('"').strip("'").strip()


def get_str(name, default=""):
    """Строка из env: пробелы и кавычки снимаются; пусто/не задано → default."""
    cleaned = _clean(get_raw(name))
    return cleaned if cleaned else default


def get_secret(name):
    """Секрет из env: strip; пусто/не задано → "".

    Значение не логируется и не включается в сообщения об ошибках.
    """
    return (get_raw(name) or "").strip()


def get_int(name, default, *, on_invalid=None):
    """int из env. Пусто/не задано → default.

    Нераспознанное значение: если передан on_invalid(raw) — он вызывается,
    возвращается default; иначе ValueError с именем переменной и сырым значением.
    """
    raw = _clean(get_raw(name))
    if not raw:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        if on_invalid is not None:
            on_invalid(raw)
            return default
        raise ValueError(f"{name}={raw!r}: ожидается целое число (int)") from None


def get_float(name, default, *, on_invalid=None):
    """float из env. Пусто/не задано → default.

    Нераспознанное значение: если передан on_invalid(raw) — он вызывается,
    возвращается default; иначе ValueError с именем переменной и сырым значением.
    """
    raw = _clean(get_raw(name))
    if not raw:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        if on_invalid is not None:
            on_invalid(raw)
            return default
        raise ValueError(f"{name}={raw!r}: ожидается число (float)") from None


def get_bool(name, default=False, *, on_invalid=None):
    """bool из env: 1/on/yes/true → True; 0/off/no/false → False.

    Пусто/не задано → default. Нераспознанное значение: on_invalid(raw) (если
    передан) и default.
    """
    raw = _clean(get_raw(name)).lower()
    if not raw:
        return default
    if raw in _TRUE_VALUES:
        return True
    if raw in _FALSE_VALUES:
        return False
    if on_invalid is not None:
        on_invalid(raw)
    return default


def get_flag(name, default="on"):
    """Флаг включения в стиле gs_config._flag / gs_notify._flag.

    default="on" (или любое не из off/0/no/false) — флаг включён; default="off"
    — выключен. Явные значения читаются как в get_bool; нераспознанное
    непустое значение считается включённым (как в _flag).
    """
    default_on = str(default).strip().strip('"').strip("'").strip().lower() not in _FALSE_VALUES
    raw = _clean(get_raw(name)).lower()
    if raw and raw not in _KNOWN_BOOL:
        return True
    return get_bool(name, default_on)
