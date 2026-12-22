# -*- coding: utf-8 -*-
"""Библиотека визуальных стилей кадров (волна 6).

Стили лежат в prompts/styles.json; при отсутствии или поломке файла
используется встроенный запасной список (FALLBACK_STYLES).

Режим выбора задаётся переменной окружения PROMPT_STYLE:
    auto   — по ключевым словам темы (niches), без повтора прошлого стиля
             (режим по умолчанию);
    random — случайный стиль (как раньше);
    <id>   — закрепить один стиль из библиотеки (например, pixar-3d);
             неизвестный id — предупреждение и откат в auto.
"""
from __future__ import annotations

import json
import random
from pathlib import Path

from shorts_bot.infra.gs_settings import get_str

STYLE_ENV = "PROMPT_STYLE"
DEFAULT_MODE = "auto"
STYLES_PATH = Path(__file__).resolve().parent / "prompts" / "styles.json"

FALLBACK_STYLES = [
    {
        "id": "pixar-3d",
        "title": "Pixar 3D",
        "visual": "современная 3D-анимация в стиле Pixar, мягкий объёмный свет, приятные лица",
        "niches": ["животн", "звер", "птиц", "рыб", "насеком", "динозавр", "питом",
                   "кот", "собак", "еда", "фрукт", "овощ", "праздник", "сказк"],
    },
    {
        "id": "soft-2d",
        "title": "Мягкая 2D-иллюстрация",
        "visual": "качественная 2D-иллюстрация с мягкими градиентами и чистыми линиями",
        "niches": ["природ", "растен", "цвет", "погод", "океан", "море", "космос",
                   "планет", "звезд", "географ", "страны"],
    },
    {
        "id": "flat-2d",
        "title": "Флэт-дизайн",
        "visual": "модный флэт-дизайн с яркими контрастными цветами и мягкими тенями",
        "niches": ["техн", "интернет", "компьютер", "телефон", "гаджет", "изобрет",
                   "механик", "транспорт", "поезд", "самолет", "автомобил", "наук",
                   "физик", "химия"],
    },
    {
        "id": "cinematic-3d",
        "title": "Кинематографичный 3D",
        "visual": "кинематографичная 3D-сцена с мягким боке-размытием фона, тёплая палитра",
        "niches": ["истор", "древн", "цивилизац", "миф", "легенд", "город",
                   "архитектур", "войн", "открыт"],
    },
    {
        "id": "netflix-kids",
        "title": "Детская 2D-анимация",
        "visual": "стильная детская 2D-анимация как в современных мультфильмах Netflix",
        "niches": ["дет", "школ", "игр", "игрушк", "мульт", "сказ", "персонаж"],
    },
    {
        "id": "realistic-3d",
        "title": "Реалистичный 3D",
        "visual": "реалистичный 3D-рендер с детализированными текстурами, мягкое освещение",
        "niches": ["тело", "организм", "мозг", "сердц", "медицин", "биолог",
                   "анатом", "професс", "работ"],
    },
    {
        "id": "pastel-digital",
        "title": "Пастельная цифровая иллюстрация",
        "visual": "аккуратная цифровая иллюстрация с пастельными цветами и мягким светом",
        "niches": ["чувств", "эмоц", "психолог", "сон", "сновиден", "искусств",
                   "музык", "книг", "язык", "слов"],
    },
    {
        "id": "neon-cyberpunk",
        "title": "Неоновый киберпанк",
        "visual": "неоновый киберпанк: ночной мегаполис в фиолетово-голубых огнях, отражения в лужах, футуристичные детали",
        "niches": ["будущ", "робот", "нейросет", "киберпанк", "фантастик",
                   "интеллект", "программ", "алгоритм"],
    },
    {
        "id": "watercolor",
        "title": "Акварельная иллюстрация",
        "visual": "лёгкая акварельная иллюстрация с полупрозрачными заливками, бумажной фактурой и мягкими цветовыми переходами",
        "niches": ["путешеств", "пейзаж", "приключен", "акварел", "закат",
                   "рассвет", "деревн", "остров"],
    },
    {
        "id": "retro-poster",
        "title": "Ретро-плакат",
        "visual": "винтажный рекламный плакат 1950-х: ограниченная палитра, крупная типографика, офсетная зернистость, геометрические фигуры",
        "niches": ["ретро", "винтаж", "мода", "стил", "плакат", "кино",
                   "телевид", "реклам"],
    },
    {
        "id": "claymation",
        "title": "Пластилиновая анимация",
        "visual": "пластилиновая stop-motion анимация: персонажи и декорации из цветного пластилина, тёплый студийный свет, следы пальцев",
        "niches": ["пластилин", "кукол", "поделк", "лепк", "тесто", "рукодел"],
    },
    {
        "id": "comic-ink",
        "title": "Комикс",
        "visual": "динамичный комикс: жирный контур, штриховка, яркие заливки, энергетические лучи и линии скорости",
        "niches": ["супергеро", "комикс", "спорт", "футбол", "бокс", "чемпион",
                   "сражен", "битв"],
    },
    {
        "id": "isometric-3d",
        "title": "Изометрическая инфографика",
        "visual": "изометрическая 3D-инфографика: аккуратные миниатюрные объекты, чистый фон, диаграммы и иконки, мягкие тени",
        "niches": ["деньг", "финанс", "богат", "бизнес", "экономик", "бюджет",
                   "налог", "банк", "крипт", "инвест", "карьер", "продаж", "маркет"],
    },
    {
        "id": "macro-photo",
        "title": "Макросъёмка",
        "visual": "реалистичная макросъёмка: очень крупный план, размытый фон, детализированные текстуры",
        "niches": ["макро", "текстур", "микро", "кристалл", "капля", "роса",
                   "минерал"],
    },
]

_LAST_CHOICE = None  # {"id", "title", "mode"} — последний выбранный стиль


def _warn(msg):
    print(f"[gs_styles] ВНИМАНИЕ: {msg}")


def _copy_style(style):
    return {
        "id": style["id"],
        "title": style["title"],
        "visual": style["visual"],
        "niches": list(style.get("niches") or []),
    }


def _normalize_styles(raw):
    """Проверить сырой список стилей; вернуть очищенный список или []."""
    if not isinstance(raw, list):
        return []
    out = []
    seen = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        sid = str(item.get("id", "") or "").strip()
        visual = str(item.get("visual", "") or "").strip()
        if not sid or not visual or sid in seen:
            continue
        niches = item.get("niches")
        if not isinstance(niches, list):
            niches = []
        cleaned = []
        for n in niches:
            text = str(n).strip().lower()
            if text and text not in cleaned:
                cleaned.append(text)
        niches = cleaned
        title = str(item.get("title", "") or "").strip() or sid
        out.append({"id": sid, "title": title, "visual": visual, "niches": niches})
        seen.add(sid)
    return out


def load_styles(path=None):
    """Загрузить библиотеку стилей из JSON; при проблеме — встроенный список."""
    p = Path(path) if path is not None else STYLES_PATH
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        raw = data.get("styles") if isinstance(data, dict) else data
        styles = _normalize_styles(raw)
        if styles:
            return styles
        _warn(f"{p}: нет валидных стилей — использую встроенный список")
    except FileNotFoundError:
        _warn(f"{p}: файл не найден — использую встроенный список")
    except (OSError, ValueError, TypeError) as exc:
        _warn(f"{p}: ошибка чтения ({exc}) — использую встроенный список")
    return [_copy_style(s) for s in FALLBACK_STYLES]


def _resolve_mode(mode=None):
    """Вернуть (kind, value): kind ∈ {'auto', 'random', 'id'}."""
    raw = (mode if mode is not None else get_str(STYLE_ENV, DEFAULT_MODE)) or ""
    raw = str(raw).strip()
    if not raw:
        return "auto", None
    low = raw.lower()
    if low == "auto":
        return "auto", None
    if low == "random":
        return "random", None
    return "id", raw


def _score(style, low_topic):
    return sum(1 for n in style.get("niches") or [] if n and n in low_topic)


def choose_style(topic="", mode=None, last_id=None, *, rng=None, path=None):
    """Выбрать стиль кадров по теме и режиму PROMPT_STYLE.

    Возвращает dict({"id", "title", "visual", "niches"}) — копию записи
    библиотеки. Последний выбор запоминается в last_choice().
    """
    styles = load_styles(path)
    rnd = rng if rng is not None else random
    kind, value = _resolve_mode(mode)
    used_mode = kind
    chosen = None

    if kind == "id":
        found = next((s for s in styles if s["id"] == value), None)
        if found is None:
            found = next((s for s in styles if s["id"].lower() == value.lower()), None)
        if found is not None:
            chosen = found
            used_mode = found["id"]
        else:
            _warn(
                f"неизвестный стиль PROMPT_STYLE={value!r}; доступны: "
                f"{', '.join(s['id'] for s in styles)} — режим auto"
            )
            kind = "auto"
            used_mode = "auto"

    if kind == "auto":
        low = (topic or "").lower()
        pool = [s for s in styles if s["id"] != last_id] or styles
        scored = [(_score(s, low), s) for s in pool]
        best = max(sc for sc, _ in scored) if scored else 0
        winners = [s for sc, s in scored if sc == best] if best > 0 else pool
        chosen = rnd.choice(winners)
    elif kind == "random":
        chosen = rnd.choice(styles)

    # Выше chosen присваивается в каждой ветке (id/auto/random), но для mypy
    # сужаем Optional явно — поведение не меняется.
    assert chosen is not None
    global _LAST_CHOICE
    _LAST_CHOICE = {
        "id": chosen["id"],
        "title": chosen["title"],
        "mode": used_mode,
    }
    return _copy_style(chosen)


def last_choice():
    """Метаданные последнего выбора: {"id", "title", "mode"} или None."""
    return dict(_LAST_CHOICE) if _LAST_CHOICE else None


def reset_last_choice():
    """Сбросить запомненный последний выбор."""
    global _LAST_CHOICE
    _LAST_CHOICE = None
