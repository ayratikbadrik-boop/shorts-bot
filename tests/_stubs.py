# -*- coding: utf-8 -*-
"""Заглушка отсутствующей тяжёлой зависимости (moviepy) для тестов.

moviepy не ставится в локальное окружение (нужны бинарные зависимости ffmpeg),
но его импортируют gs_utils / gs_script / gs_clips / gs_tts. Подменяем модуль
фейком до первого импорта — сами тесты moviepy не трогают.
"""
import sys
import types


def install_moviepy_stub():
    if "moviepy" in sys.modules:
        return
    # moviepy использует Image.ANTIALIAS, удалённый в Pillow 10+; шим должен
    # быть установлен до импорта настоящего moviepy (CI job генерации).
    from shorts_bot.infra import gs_pil_compat  # noqa: F401
    try:
        import moviepy.editor  # noqa: F401
        return  # настоящий moviepy установлен (например, в CI) — не подменяем
    except ImportError:
        pass

    class _Dummy:
        def __init__(self, *a, **k):
            pass

        def __getattr__(self, name):
            def _call(*a, **k):
                return _Dummy()
            return _call

    editor = types.ModuleType("moviepy.editor")
    for _name in (
        "VideoFileClip", "AudioFileClip", "AudioClip", "CompositeVideoClip",
        "ImageClip", "VideoClip", "TextClip", "ImageSequenceClip",
        "concatenate_videoclips", "CompositeAudioClip", "afx", "vfx",
    ):
        setattr(editor, _name, _Dummy)

    mp = types.ModuleType("moviepy")
    mp.editor = editor
    sys.modules["moviepy"] = mp
    sys.modules["moviepy.editor"] = editor
