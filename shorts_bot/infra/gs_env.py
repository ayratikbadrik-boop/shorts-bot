# -*- coding: utf-8 -*-
"""Совместимый фасад чтения настроек из переменных окружения.

Реализация живёт в gs_settings; имена clean_env/env_int/env_float/env_bool
и их поведение (включая on_invalid и дефолт при кривом значении) сохранены.
"""

from shorts_bot.infra.gs_settings import get_bool, get_float, get_int, get_str


def clean_env(name):
    return get_str(name, "")


def _ignore_invalid(raw):
    return None


def env_int(name, default, *, on_invalid=None):
    return get_int(name, default, on_invalid=on_invalid or _ignore_invalid)


def env_float(name, default, *, on_invalid=None):
    return get_float(name, default, on_invalid=on_invalid or _ignore_invalid)


def env_bool(name, default=False, *, on_invalid=None):
    return get_bool(name, default, on_invalid=on_invalid or _ignore_invalid)
