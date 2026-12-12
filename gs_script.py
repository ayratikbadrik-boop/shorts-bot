# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)
#
# Правки этого прохода (баги + читаемость + производительность):
# 1. Убран неиспользуемый импорт QUALITY_BOOST (должен применяться в gs_clips).
# 2. _parse_scene_array: исправлена потеря сцен при ответе {"scenes": [], ...}.
#    Сначала парсится срез [...] — он короче и парсится быстрее.
# 3. Заголовки: единая _make_title(topic, lang), лимит 60 (как в промте),
#    random.choice по всем вариантам, а не только по первым трём.
# 4. _as_question: снимает «…» и прочие хвостовые знаки.
# 5. _is_cta: расширены маркеры (лайк, коммент, смотри дальше, не пропусти).
# 6. _filler_scenes: гарантированно возвращает need сцен (без guard-обрыва).
# 7. fallback_scenes: всегда ровно 6 сцен.
# 8. make_scenes: перезапрос по бюджету принимается только с CTA;
#    дедупликация вынесена в _dedupe_scenes.
# 9. make_scenes_en: сохраняет оригинальный prompt из RU-сцены.
# 10. Регулярки скомпилированы на уровне модуля.

import json
import random
import re

from gs_api import gpt
from gs_config import PROMPT_LIMIT, STYLES, USED_MEMORY
from gs_topics import _daypart_msk, _pick_fallback_topic, looks_like_refusal
from gs_utils import plain_text

# Бюджет слов на весь сценарий (6 сцен × 2 реплики). ~2.5 слова/с TTS
# даёт 36–52 с речи. Ниже 70 слов — ролик слишком короткий и «пустой»;
# выше 140 — риск выйти за 60 с Shorts или обрезать TTS по MAX_SCENE_DUR.
TOTAL_WORDS_BUDGET = (70, 140)

# Признаки «action»-темы. Для них допустим режим «погоня/спасение» в
# story_mode. Для спокойных познавательных тем (небо, сон, шоколад)
# этот режим превращает ролик в приключение и уводит от факта.
_ACTION_TOPIC_MARKERS = (
    "погон", "спасен", "спасёт", "спасет", "убега", "догоня", "охота", "охот",
    "полёт", "полет", "лета", "летит", "скорост", "быстрее", "рекорд",
    "прыжок", "прыга", "плава", "ныря", "бой", "битв", "сражен", "драк",
    "опасн", "риск", "путешеств", "приключен", "побег", "преслед",
)

# CTA-маркеры: «подпишись» — не единственный вариант от модели.
_CTA_MARKERS = (
    "подпис", "подпиш", "лайк", "коммент",
    "смотри дальше", "не пропусти", "оставайся",
)

# Скомпилированные регулярки — не пересоздаются в горячих путях.
_LIST_MARKER_RE = re.compile(r"^\s*(?:\d+[.)]\s*|[-•]\s*)")
_HASHTAG_RE = re.compile(r"#[A-Za-zА-Яа-яЁё0-9_]+")
_HOLIDAY_SPLIT_RE = re.compile(r"[\s,\-]+")

# Кавычки, которые модель любит добавлять вокруг заголовков.
_QUOTES = "«»\"'"

# Конфиг заголовков RU/EN — единая точка, легко добавить третий язык.
_TITLE_CFG = {
    "ru": {
        "sys": "Ты — копирайтер вирусных YouTube Shorts для детей и родителей. Пиши только на русском.",
        "prompt": (
            "Тема ролика: {topic}. Придумай 3 варианта цепляющего заголовка для YouTube Shorts:\n"
            "до 60 символов каждый, с интригой, цифрой или вопросом.\n"
            "Без клише вида «вы не поверите», «шок», «секрет».\n"
            "По одному заголовку в строке, без нумерации и кавычек."
        ),
        "fallback": "{topic} 🤓",
        "label": "Заголовок",
    },
    "en": {
        "sys": "You are a copywriter for viral YouTube Shorts for kids and parents. Answer in English only.",
        "prompt": (
            "Video topic: {topic}. Come up with 3 catchy English titles for a YouTube Short:\n"
            "up to 60 characters each, with intrigue, a number or a question.\n"
            'No cliches like "you won\'t believe", "shocking", "secret".\n'
            "One title per line, no numbering or quotes."
        ),
        "fallback": "Amazing Facts You Didn't Know! 🤓",
        "label": "Заголовок EN",
    },
}


def _words_count(scenes):
    return sum(len(plain_text(s.get("text") or "").split()) for s in scenes)


def _dedupe_scenes(scenes):
    """Убирает сцены с одинаковым (нормализованным) текстом."""
    seen, out = set(), []
    for s in scenes:
        key = plain_text(s.get("text") or "").strip().lower()
        if key and key not in seen:
            seen.add(key)
            out.append(s)
    return out


def _pick_story_mode(topic):
    """Возвращает режим повествования, совместимый с темой.

    «Погоня/спасение» оставляем только для action-тем: на спокойной
    познавательной теме (небо, сон, шоколад) этот режим подменяет факт
    приключением и зритель видит «другую тему». Для остальных тем —
    безопасный набор (POV, репортаж, сон, эксперимент).
    """
    t = (topic or "").lower()
    is_action = any(m in t for m in _ACTION_TOPIC_MARKERS)
    safe_modes = [
        "показать всё глазами персонажа, как будто зритель сам там находится",
        "снять как репортаж с места событий с шутливыми комментаторами",
        "рассказать через сон или воображаемое путешествие персонажа",
        "провести смешной эксперимент с неожиданным результатом",
    ]
    action_modes = safe_modes + [
        "построить как погоню или спасение, где ответ на вопрос спасает героя",
    ]
    return random.choice(action_modes if is_action else safe_modes)


def _topic_about_holiday(topic, holiday):
    """True, если тема сама про праздник (а не просто праздник скоро)."""
    t = (topic or "").lower()
    name = (holiday.get("name") or "").lower()
    words = [w for w in _HOLIDAY_SPLIT_RE.split(name) if len(w) > 4]
    return any(w in t for w in words) if words else False


def _strip_list_marker(t):
    """Снимает нумерацию/буллет в начале строки: «1. », «2)», «- », «• ».

    Модель нумерует варианты заголовков даже когда промт просит «без
    нумерации» — в логе был заголовок «2. Школьные принадлежности…»,
    потому что random.choice выбрал вторую строку с номером впридачу.
    """
    return _LIST_MARKER_RE.sub("", t).strip()


def _make_title(topic, lang="ru"):
    """Единая функция для RU/EN заголовков (было две почти копии)."""
    cfg = _TITLE_CFG[lang]
    fallback = cfg["fallback"].format(topic=topic)
    try:
        raw = gpt(cfg["sys"], cfg["prompt"].format(topic=topic))
        if not isinstance(raw, str):
            print(f"{cfg['label']}: невалидный ответ ({type(raw).__name__})")
            return fallback
        titles = []
        for line in raw.splitlines():
            t = _strip_list_marker(line).strip(_QUOTES).strip()
            if 10 <= len(t) <= 60:
                titles.append(t)
        if titles:
            chosen = random.choice(titles)
            print(f"{cfg['label']}: {chosen}")
            return chosen
    except Exception as e:
        print(f"{cfg['label']} через ИИ не вышел ({str(e)[:80]}) — беру fallback")
    return fallback


def make_title(topic):
    return _make_title(topic, "ru")


def make_title_en(topic):
    return _make_title(topic, "en")


def make_hashtags(topic, lang="ru"):
    if lang == "ru":
        sys_msg = "Ты — SEO-специалист детских познавательных YouTube Shorts, VK и Telegram. Пиши только на русском."
        prompt = f"""Тема видео: {topic}. Подбери 6 хештегов для YouTube Shorts, VK и Telegram:
- каждый начинается с #, без пробелов внутри, строчными буквами;
- первый — тематический хештег из 1-2 слов по теме видео;
- остальные пять — популярные общеформатные для детского познавательного контента;
- без повторов по смыслу.
Ответ — только хештеги через пробел, без пояснений."""
        fallback = "#факты #длядетей #познавательное #детям #интересное #shorts"
    else:
        sys_msg = "You are an SEO specialist for kids' educational YouTube Shorts. Answer in English only."
        prompt = f"""Video topic: {topic}. Suggest 6 hashtags for YouTube Shorts:
- each starts with #, no spaces inside, lowercase;
- the first one is a topical hashtag (1-2 words) based on the video topic;
- the other five are popular general hashtags for kids' educational content;
- no meaning duplicates.
Answer with hashtags separated by spaces only, no explanations."""
        fallback = "#facts #forkids #kidslearning #shorts #education #learning"
    try:
        raw = gpt(sys_msg, prompt)
        tags = []
        for t in raw.split():
            t = t.strip()
            if t.startswith("#") and 3 <= len(t) <= 25 and _HASHTAG_RE.fullmatch(t):
                tags.append(t.lower())
        tags = list(dict.fromkeys(tags))[:6]
        if len(tags) >= 3:
            out = " ".join(tags)
            print(f"Хештеги ({lang}): {out}")
            return out
    except Exception as e:
        print(f"Хештеги через ИИ не вышли ({str(e)[:80]})")
    print(f"Хештеги ({lang}): {fallback}")
    return fallback


def make_topic(used, wiki=None, holiday=None):
    used_line = ""
    if used:
        used_line = (f"\nЗАПРЕЩЕНО: эти темы уже выходили, не повторяй их и не давай "
                     f"вариантов с тем же предметом: {', '.join(used[-USED_MEMORY:])}.")
    wiki_line = ""
    if wiki:
        wiki_line = (f"\nОПОРНЫЙ ФАКТ ИЗ ВИКИПЕДИИ — можешь использовать как источник идей, "
                     f"но максимум ДВЕ из 7 тем должны опираться на него:\n"
                     f"«{wiki['title']}»: {wiki['extract']}")
    holiday_line = ""
    if holiday:
        name_words = [w for w in _HOLIDAY_SPLIT_RE.split((holiday.get("name") or "").lower())
                      if len(w) > 4]
        already = (any(any(w in u.lower() for w in name_words) for u in (used or []))
                   if name_words else False)
        if already:
            holiday_line = ""
            print("  Праздник уже был в журнале тем — работаем без него")
        else:
            holiday_line = (f"\nСКОРО ПРАЗДНИК ЗАВТРА: {holiday['name']} ({holiday['date']}). "
                            f"ВНИМАНИЕ: праздник — НЕ обязательная тема. "
                            f"Из 7 тем максимум ОДНА может быть про этот праздник, остальные шесть — "
                            f"обычные познавательные темы (наука, природа, техника), не связанные "
                            f"с праздником. Подсказки к праздничной теме, если её предложишь: {holiday['tips']}.")
    part, dirs = _daypart_msk()
    fmts = [
        "загадка-вопрос «а что если…»", "парадокс, который ломает здравый смысл",
        "мировой рекорд или экстремальный факт", "тайна или неразгаданное явление",
        "сравнение двух неожиданных вещей", "вопрос, который дети часто задают родителям"]
    sys_msg = ("Ты — методист детского научно-популярного канала для детей 6-12 лет. "
               "Твоя работа — придумывать безопасные познавательные темы для обучающих "
               "роликов (наука, природа, техника, явления вокруг нас). Это легальная "
               "образовательная задача, все темы проходят редакцию для семейного "
               "просмотра. Пиши только на русском.")
    last = ""
    for attempt in range(3):
        seed = random.randint(1000, 999999)
        fmt = fmts[attempt % len(fmts)]
        direction = dirs[attempt % len(dirs)]
        prompt = f"""Придумай 7 РАЗНЫХ тем для шортса 40-45 секунд с эффектом «воу, не знал!».
Формат подачи всех тем: {fmt}
Все 7 тем — вокруг одного направления: {direction}.
ЗАПРЕЩЕНО: упоминать конкретных людей, имена, фамилии, персоны и биографии.
Темы — только о предметах, явлениях, процессах и общих понятиях.{holiday_line}{wiki_line}
Время суток (МСК): {part} — учитывай его в подаче.{used_line}
Правила к каждой теме: 3-7 слов, без кавычек и точек в конце, конкретика вместо общих
слов, подходит для мультяшной визуализации, безопасна для семейного просмотра.
ВАЖНО: темы не должны выглядеть типичными для ИИ — избегай штампов вида
«удивительный мир вокруг нас», «интересные факты о…».
Ответь только списком: по одной теме в строке, без нумерации и пояснений.
Число для случайности: {seed}."""
        try:
            raw = gpt(sys_msg, prompt)
        except Exception as e:
            last = f"ошибка запроса: {str(e)[:80]}"
            print(f"  Тема: попытка {attempt + 1} не удалась — {last}")
            continue
        if not isinstance(raw, str):
            last = "невалидный ответ"
            print(f"  Тема: попытка {attempt + 1} — невалидный ответ")
            continue
        # Собираем кандидатов из всех строк ответа: срезаем нумерацию,
        # отсеиваем отказы и повторы (внутри ответа и против журнала).
        used_l = {u.strip().lower() for u in (used or [])}
        fresh, seen = [], set()
        for line in raw.splitlines():
            t = _LIST_MARKER_RE.sub("", line.strip())
            t = t.strip(_QUOTES + " -•")
            if not (3 <= len(t) <= 80) or looks_like_refusal(t):
                continue
            key = t.lower()
            if key in used_l or key in seen:
                continue
            seen.add(key)
            fresh.append(t)
        if fresh:
            topic = random.choice(fresh)
            print(f"  Тема: выбрана из {len(fresh)} вариантов (попытка {attempt + 1}, "
                  f"направление «{direction}»)")
            return topic
        last = "модель не дала подходящих тем"
        print(f"  Тема: попытка {attempt + 1} отклонена — {last}")
    print(f"  Тема: перехожу на резервный список ({last})")
    return _pick_fallback_topic(used)


def make_video_prompt(topic, wiki=None, holiday=None):
    visual = random.choice(STYLES)
    story_mode = _pick_story_mode(topic)
    print(f"Режим повествования: {story_mode}")
    wiki_line = ""
    if wiki:
        wiki_line = (f"\nФАКТ-ОСНОВА (сюжет и все упомянутые факты должны согласовываться с ним, "
                     f"если тема связана с фактом — используй факт как ядро сюжета; "
                     f"если явно не связана — не противоречь ему): «{wiki['title']}»: {wiki['extract']}")
    holiday_line = ""
    if holiday and _topic_about_holiday(topic, holiday):
        holiday_line = (f"\nСКОРО ПРАЗДНИК: {holiday['name']} ({holiday['date']}). "
                        f"Сюжет можно приурочить к празднику. Подсказки: {holiday['tips']}.")
    base_prompt = f"""Тема: {topic}.{wiki_line}{holiday_line}
Визуальный стиль кадров (закреплён): {visual}
Приём повествования (используй его): {story_mode}
Ролик озвучивается как ПОЗНАВАТЕЛЬНЫЙ ДИАЛОГ двух собеседников без имён: один задаёт вопросы и удивляется, второй объясняет по-простому и с юмором. Никакого монолога диктора.
ЗАПРЕЩЕНО: конкретные люди, имена, фамилии и биографии — ни в сюжете, ни в мастер-описании, ни в промтах кадров. Только животные, предметы и явления.
Напиши ВИДЕОПРОМТ для мультипликационного шортса 40-45 секунд. Формат ответа, строго четыре блока:
СЮЖЕТ: сюжет из 3-4 предложений по выбранному приёму — что показываем, в каком порядке, чем заканчиваем (финал — ответ на вопрос темы). Сюжет должен напрямую раскрывать тему «{topic}», не уходить в посторонние истории и не вводить персонажей/места/предметы, не относящиеся к теме. Без клише вида «и вот тогда он понял», без морализаторства, концовка живая.
МАСТЕР: единое описание мира для ВСЕХ кадров одним предложением до 150 символов. ОБЯЗАТЕЛЬНО зафиксируй конкретно: вид и окрас героя, цвет глаз, одну приметную деталь одежды или аксессуар, место действия, освещение. Место действия и окружение должны СООТВЕТСТВОВАТЬ теме «{topic}» (не подставляй нейтральные «цветочные луга», если тема про космос, океан, город или кухню). Только конкретные цвета. Это описание будет повторяться ДОСЛОВНО.
СТИЛЬ: подтверди визуальный стиль одним-двумя словами.
ПЕРСОНАЖ: имя-ярлык героя (2-3 слова), совпадает с внешностью из блока МАСТЕР.
Без пояснений, только эти четыре строки."""
    raw = ""
    for attempt in range(3):
        try:
            raw = gpt("Ты — режиссёр коротких познавательных видео для детей. Пиши только на русском. Отвечай кратко.",
                      base_prompt)
        except Exception as e:
            print(f"  Видеопромт: попытка {attempt + 1} не удалась — {str(e)[:80]}")
            raw = ""
            continue
        if looks_like_refusal(raw):
            print(f"  Видеопромт: попытка {attempt + 1} — отказ модели, переспрашиваю")
            raw = ""
            continue
        if "СЮЖЕТ" in raw.upper():
           
