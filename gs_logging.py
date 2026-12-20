# -*- coding: utf-8 -*-
"""Вынесено из generate_short.py: поведение и имена сохранены."""
from __future__ import annotations
import logging


def _setup_logging():
    """Тихий лог: только этапы + важные события.

    Шумные библиотеки (moviepy, still_motion, imageio_ffmpeg, urllib3,
    requests, PIL) — WARNING и выше. Технический print из них
    (SpeechKit:, [Kernels], [WanGP], [MMGP], Hooked to, Async loading,
    Reserved RAM, py.warnings) — отфильтрован. В файл run.log всё
    пишется как есть (на случай разбора).
    """
    import generate_short as gs
    for noisy in (
        "moviepy", "PIL", "urllib3", "requests", "still_motion",
        "proglog", "imageio", "matplotlib", "httpx", "gradio_client",
        "imageio_ffmpeg", "py.warnings",
    ):
        gs.logging.getLogger(noisy).setLevel(gs.logging.WARNING)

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
        safe_args = tuple(gs.redact(a) for a in args)
        _orig_print(*safe_args, **kwargs)

    builtins.print = _clean_print

    gs.logging.basicConfig(
        level=gs.logging.INFO,
        handlers=[
            gs.logging.FileHandler("run.log", encoding="utf-8"),
            gs.logging.StreamHandler(),
        ],
        force=True,
    )
    fmt = gs._RedactingFormatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    for handler in gs.logging.getLogger().handlers:
        handler.setFormatter(fmt)


class _RedactingFormatter(logging.Formatter):
    """Маскирует секреты, включая traceback в exc_text."""

    def format(self, record):
        import generate_short as gs
        return gs.redact(super().format(record))
