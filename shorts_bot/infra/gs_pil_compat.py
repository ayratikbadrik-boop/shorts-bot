# -*- coding: utf-8 -*-
"""Совместимость Pillow 10+ с MoviePy 1.0.3.

MoviePy 1.0.3 обращается к Image.ANTIALIAS, который удалён в Pillow 10.
Импортировать этот модуль нужно ДО `moviepy`.
"""
import PIL.Image

# Типы Pillow не объявляют устаревший алиас ANTIALIAS, а на Pillow < 9.1
# у Image нет перечисления Resampling — берём LANCZOS оттуда, где он есть.
_pil_lanczos = getattr(PIL.Image, "Resampling", PIL.Image).LANCZOS
if not hasattr(PIL.Image, "ANTIALIAS"):
    # Алиаса ANTIALIAS нет в типах Pillow — присваиваем его точечно.
    PIL.Image.ANTIALIAS = _pil_lanczos  # type: ignore[attr-defined]
