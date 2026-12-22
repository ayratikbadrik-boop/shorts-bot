# -*- coding: utf-8 -*-
"""Единая система прогресса пайплайна.

Печатает в лог крупные заголовки этапов, чтобы даже без чтения
технических строк было понятно: где мы, что делаем, сколько прошло.

Использование:
    import gs_progress

    with gs_progress.stage(2, "Придумываю тему", hint="YandexGPT + Википедия"):
        ...  # код этапа

    # Или вручную (когда этап может быть условно пропущен):
    gs_progress.step(8, "Собираю английское видео")
    if not needed:
        gs_progress.skip(8, "Собираю английское видео", reason="не требуется")
    else:
        ...  # код этапа
        gs_progress.ok(8, "Собираю английское видео")
"""
import time

from shorts_bot.infra.gs_redact import redact

TOTAL_STEPS = 9

_LINE = "─" * 60
_BANNER = "═" * 60


def _emit(msg):
    """Печать с flush — чтобы GitHub Actions показывал сразу."""
    print(msg, flush=True)


def info(msg):
    """Информация внутри этапа."""
    _emit(f"   ℹ️  {msg}")


def warn(msg):
    """Предупреждение внутри этапа."""
    _emit(f"   ⚠️  {msg}")


def step(n, name, total=TOTAL_STEPS, hint=""):
    """Начало этапа. Возвращает t0 — передать в ok()."""
    _emit("")
    _emit(_LINE)
    _emit(f"▶️  ЭТАП {n}/{total}: {name}")
    if hint:
        _emit(f"    {hint}")
    _emit(_LINE)
    return time.time()


def _fmt_dur(sec):
    if sec < 60:
        return f"{sec:.0f} с"
    return f"{sec / 60:.1f} мин"


def ok(n, name, total=TOTAL_STEPS, t0=None):
    """Этап успешно завершён."""
    if t0 is None:
        _emit(f"✅ ЭТАП {n}/{total}: {name} — готово")
    else:
        _emit(f"✅ ЭТАП {n}/{total}: {name} — готово за {_fmt_dur(time.time() - t0)}")


def fail(n, name, total=TOTAL_STEPS, err=""):
    """Этап упал."""
    _emit(f"❌ ЭТАП {n}/{total}: {name} — ОШИБКА")
    if err:
        _emit(f"    {err}")


def skip(n, name, total=TOTAL_STEPS, reason=""):
    """Этап пропущен (не ошибка — просто не требовался)."""
    _emit(f"⏭️  ЭТАП {n}/{total}: {name} — пропущено")
    if reason:
        _emit(f"    Причина: {reason}")


def banner(lines, emoji="🎉"):
    """Крупный баннер в начале или конце пайплайна."""
    _emit("")
    _emit(_BANNER)
    for line in lines:
        _emit(f"{emoji}  {line}")
    _emit(_BANNER)


class stage:
    """Контекстный менеджер для этапа.

    При успехе печатает ✅ и время, при ошибке — ❌ и пробрасывает
    исключение дальше (внешний try/except поймает, как раньше).

    Пример:
        with gs_progress.stage(3, "Пишу сценарий"):
            scenes = make_scenes(...)
    """
    def __init__(self, n, name, hint="", total=TOTAL_STEPS):
        self.n = n
        self.name = name
        self.hint = hint
        self.total = total
        self.t0 = None

    def __enter__(self):
        self.t0 = step(self.n, self.name, self.total, self.hint)
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            ok(self.n, self.name, self.total, self.t0)
        else:
            fail(self.n, self.name, self.total,
                 redact(f"{exc_type.__name__}: {exc}")[:150])
        return False   # не глотаем исключение
