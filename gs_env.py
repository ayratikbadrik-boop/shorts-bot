# -*- coding: utf-8 -*-
"""Чтение настроек из переменных окружения (leaf-модуль, только stdlib)."""

import os


def clean_env(name):
    return (os.environ.get(name) or "").strip().strip('"').strip("'").strip()


def env_int(name, default, *, on_invalid=None):
    raw = clean_env(name)
    if not raw:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        if on_invalid is not None:
            on_invalid(raw)
        return default


def env_float(name, default, *, on_invalid=None):
    raw = clean_env(name)
    if not raw:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        if on_invalid is not None:
            on_invalid(raw)
        return default


def env_bool(name, default=False, *, on_invalid=None):
    raw = clean_env(name).lower()
    if not raw:
        return default
    if raw in ("1", "on", "yes", "true"):
        return True
    if raw in ("0", "off", "no", "false"):
        return False
    if on_invalid is not None:
        on_invalid(raw)
    return default
