# -*- coding: utf-8 -*-
# Утилиты для работы с текстом и видео

import re
from shorts_bot.infra import gs_pil_compat  # noqa: F401  (фикс Image.ANTIALIAS для MoviePy)
from moviepy.editor import VideoFileClip

# Слова, которые GPT любит писать перед двоеточием ("Факт: ...") — это не спикеры.
# ВАЖНО: слова отсюда срезаются из текста целиком — поэтому в сете только
# структурные ярлыки. Слова-филлеры ("да", "нет", "ок") сюда НЕ добавляем:
# "Да: это правда" — это реплика с содержанием, обрезка "Да" меняет смысл.
# Если LLM злоупотребляет филлерами перед двоеточием — правим промт, не код.
_NOT_SPEAKERS = {"факт", "внимание", "итог", "вывод", "кстати", "совет", "ответ",
                "вопрос", "интересно", "важно", "привет", "итак", "например",
                "запомни", "секрет", "правда", "фокус", "проверь"}

# FIX: класс символов имени был [а-яёa-zА-ЯЁa-zA-z\-], и `a-zA-z` — это
# диапазон ASCII 65-122, включающий мусор `[ \ ] ^ _ ` `. Явно
# перечисляем: кириллица нижний/верхний, латиница нижний/верхний, дефис.
_NAME_TAIL = r"[а-яёa-zА-ЯЁA-Z\-]"
_SPEAKER_RE = re.compile(
    r"^([А-ЯЁA-Z]" + _NAME_TAIL + r"{0,19}"
    r"(?:\s[А-ЯЁA-Z]" + _NAME_TAIL + r"{0,19})?)"
    r"\s*:\s*(.+)$")


def safe_videoclip(path, **kwargs):
    """Безопасное чтение видеофайла с обрезкой последнего кадра.

    FIX:
    - `clip.duration` может быть None на битом файле — раньше `None - 1/fps`
      падал TypeError. Теперь ранний возврат.
    - При subclip оригинальный VideoFileClip не закрывался: reader ffmpeg
      оставался открыт до GC (на Windows — лок файла). Перевешиваем close
      sub'а на закрытие и оригинала: reader у них общий, а .audio оригинал
      держит отдельно.
    """
    clip = VideoFileClip(path, **kwargs)
    fps = clip.fps or 30
    dur_total = clip.duration
    if dur_total is None or dur_total <= 0:
        return clip
    dur = dur_total - 1.0 / fps  # Обрезаем последний кадр
    if dur <= 0.05:
        return clip
    try:
        sub = clip.subclip(0, dur)
    except Exception:
        try:
            clip.close()
        except Exception:
            pass
        raise
    # FIX: перевешиваем close на sub, чтобы при его закрытии закрывался
    # и оригинал. reader общий — повторный close безопасен (moviepy
    # игнорирует повторное закрытие уже закрытого proc).
    try:
        _orig_close = sub.close

        def _close_with_parent():
            try:
                _orig_close()
            finally:
                try:
                    clip.close()
                except Exception:
                    pass

        sub.close = _close_with_parent
    except Exception:
        # На случай экзотических версий moviepy, где instance-атрибут
        # close не встаёт — оставляем как было (GC доберёт).
        pass
    return sub


def dialogue_lines(text: str) -> list[tuple[str | None, str]]:
    out: list[tuple[str | None, str]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        m = _SPEAKER_RE.match(line)
        if not m:
            out.append((None, line))
            continue
        # FIX: .strip().lower() вызывался дважды (в if и elif) — свернул.
        speaker = m.group(1).strip().lower()
        rest = m.group(2).strip()
        if speaker in _NOT_SPEAKERS:
            out.append((None, rest))
        else:
            out.append((speaker, rest))
    return out


def plain_text(text):
    # Оставляем вырезание "+" — маркер акцента от GPT (`+слово+`).
    # Заодно снимаем `*` (markdown *italic* / **bold** — иначе он
    # попадает в субтитры и озвучку как "звёздочка").
    # `_` и `#` не трогаем: `_` может быть частью технического текста,
    # `#` — частью "#1 факт".
    joined = " ".join(line for _, line in dialogue_lines(text))
    return joined.replace("+", "").replace("*", "")


def scene_hook(text):
    lines = [line for _, line in dialogue_lines(text or "") if line.strip()]
    first = lines[0] if lines else (text or "")
    words = re.sub(r"\s+", " ", first).strip().split()
    if not words:
        return ""
    # FIX: раньше strip() убирал только " ,.;:—–-" и потом добавлял "?"
    # через rstrip("!.") — на входе "Really?!" получалось "Really??"
    # (двойной знак), на "Что? Правда" — "ЧТО? ПРАВДА?" (тоже два "?").
    # Теперь strip снимает и ?/!, а хвостовой "?" ставим ровно один.
    hook = " ".join(words[:5]).strip(" ,.;:—–-!?")
    if not hook:
        return ""
    return (hook + "?").upper()


# Совместимость со старым приватным именем.
_scene_hook = scene_hook
