# -*- coding: utf-8 -*-
# Утилиты для работы с текстом и видео

import re
from moviepy.editor import VideoFileClip

# Слова, которые GPT любит писать перед двоеточием ("Факт: ...") — это не спикеры
_NOT_SPEAKERS = {"факт", "внимание", "итог", "вывод", "кстати", "совет", "ответ",
                "вопрос", "интересно", "важно", "привет", "итак", "например",
                "запомни", "секрет", "правда", "фокус", "проверь"}

_SPEAKER_RE = re.compile(
    r"^([А-ЯЁA-Z][а-яёa-zА-ЯЁa-zA-z\-]{0,19}(?:\s[А-ЯЁA-Z][а-яёa-zА-ЯЁa-zA-z\-]{0,19})?)\s*:\s*(.+)$")

def safe_videoclip(path, **kwargs):
    """Безопасное чтение видеофайла с обрезкой последнего кадра"""
    clip = VideoFileClip(path, **kwargs)
    fps = clip.fps or 30
    dur = clip.duration - 1.0 / fps  # Обрезаем последний кадр
    if dur > 0.05:
        clip = clip.subclip(0, dur)
    return clip

def dialogue_lines(text):
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        m = _SPEAKER_RE.match(line)
        if m and m.group(1).strip().lower() not in _NOT_SPEAKERS:
            out.append((m.group(1).strip().lower(), m.group(2).strip()))
        elif m and m.group(1).strip().lower() in _NOT_SPEAKERS:
            # Ярлык-не-спикер ("Факт: ...", "Итог: ...") — срезаем префикс
            out.append((None, m.group(2).strip()))
        else:
            out.append((None, line))
    return out

def plain_text(text):
    return " ".join(line for _, line in dialogue_lines(text)).replace("+", "")

def _scene_hook(text):
    lines = [line for _, line in dialogue_lines(text or "") if line.strip()]
    first = lines[0] if lines else (text or "")
    words = re.sub(r"\s+", " ", first).strip().split()
    if not words:
        return ""
    hook = " ".join(words[:5]).strip(" ,.;:—–-")
    if not hook:
        return ""
    if not hook.endswith("?"):
        hook = hook.rstrip("!.") + "?"
    return hook.upper()
