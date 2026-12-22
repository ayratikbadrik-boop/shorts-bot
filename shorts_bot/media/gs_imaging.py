# -*- coding: utf-8 -*-
"""Базовые операции с изображениями (leaf-модуль, без moviepy)."""

from PIL import Image


def cover_crop(img: Image.Image, target_w: int, target_h: int) -> Image.Image:
    """Кадрирование с заполнением целевого прямоугольника (как в gs_clips)."""
    scale = max(target_w / img.width, target_h / img.height)
    new_w = max(target_w, int(round(img.width * scale)))
    new_h = max(target_h, int(round(img.height * scale)))
    if (new_w, new_h) != img.size:
        img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
    left = (new_w - target_w) // 2
    top = (new_h - target_h) // 2
    return img.crop((left, top, left + target_w, top + target_h))
