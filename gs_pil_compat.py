# -*- coding: utf-8 -*-
"""Совместимость Pillow 10+ с MoviePy 1.0.3.

MoviePy 1.0.3 обращается к Image.ANTIALIAS, который удалён в Pillow 10.
Импортировать этот модуль нужно ДО `moviepy`.
"""
import PIL.Image

if not hasattr(PIL.Image, "ANTIALIAS"):
    PIL.Image.ANTIALIAS = PIL.Image.LANCZOS
