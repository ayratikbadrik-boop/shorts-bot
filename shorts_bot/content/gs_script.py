# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)
#
# Правки этого прохода (v13, 2026-12-15):
# 1. Бюджет слов согласован с промптом и хронометражем: при MAX_TOTAL_SEC=50
#    потолок 78 слов, при 58 — 92 (коэффициент 1.8 слов/с). Промпт больше не требует 22 слов на сцену
#    (6×22=132 > любого потолка): реплики 5-7 + 7-10 слов, минимум 12 слов
#    на сцену (CTA-сцена — от 10), суммарно 70-hi. _SHORTEN_MIN_WORDS и пол
#    сокращения снижены до 12.
# 2. Если после сокращений сценарий всё ещё выше hi — make_scenes падает
#    RuntimeError (fail-fast до картинок/TTS), а не отдаёт заведомо длинный
#    сценарий в рендер.
#
# Правки этого прохода (v12, 2026-12-14):
# 1. make_topic: формат «загадка-вопрос «а что если…»» удалён из fmts —
#    он выбирался всегда первой попыткой (fmts[attempt % len(fmts)])
#    и штамповал темы «А что, если…» в каждом прогоне. Теперь формат
#    выбирается случайно (random.choice) — каждый прогон даёт новый
#    жанр подачи (парадокс, рекорд, тайна, утверждение и т.д.).
# 2. make_topic: направление тоже стартует со случайной позиции
#    (start = random.randrange(len(dirs))) — «ужин и вечерняя еда»
#    больше не повторяется от прогона к прогону.
# 3. make_topic: в промт добавлен явный запрет зачина «А что, если…»
#    и вопроса через «если бы».
# 4. В лог выбранного варианта добавлен формат — видно, каким стилем
#    рождалась тема.
#
# Правки предыдущих проходов (сохранено, v11, 2026-12-14):
# 1. TOTAL_WORDS_BUDGET: 70-140 → 70-120. Сцена теперь живёт ПОД озвучку
#    (dur = речь + хвост, обрезки голоса нет), поэтому потолок слов
#    ужат, чтобы ролик гарантированно оставался в лимите 60 с Shorts.
#    120 слов ≈ 48 с речи (SpeechKit ~2.5 слова/с) + 2.4 с хвостов ≈ 50 с.
# 2. Реплики в промте make_scenes короче: вопрос 8-12 слов, ответ 14-18
#    (было 8-14 и 16-22). Минимум 22 слова на сцену сохранён.
#    [v13: заменено на 5-7 / 7-10 и минимум 12 — см. выше.]
# 3. Добавлена гарантия бюджета: если после перезапроса сценарий всё ещё
#    выше hi — самые длинные не-CTA сцены сокращаются по одной отдельным
#    запросом (смысл и факт сохраняются, CTA не трогаем). Голос не
#    обрезается: лимит 60 с держится коротким текстом, а не cut'ом.

import json
import random
import re

from shorts_bot.content import gs_styles
from shorts_bot.content.gs_llm import gpt
from shorts_bot.infra.gs_config import MAX_TOTAL_SEC, PROMPT_LIMIT, USED_MEMORY
from shorts_bot.infra.gs_topics import _daypart_msk, _pick_fallback_topic, looks_like_refusal
from shorts_bot.media.gs_utils import plain_text

# Бюджет слов на весь сценарий (6 сцен × 2 реплики). Реальная скорость
# SpeechKit/Silero на диалоге ~1.8-2.05 слова/с; на упавшем прогоне 20.12
# 105 слов дали 58.3 с при лимите 58 с. Поэтому потолок считается по нижней
# границе темпа, с запасом:
#   _MAX_WORDS_SAFE = (MAX_TOTAL_SEC - 6.5) * 1.8
# При MAX_TOTAL_SEC=50 это 78 слов, при 58 — 92. Запас 6.5 с покрывает
# хвосты сцен (SCENE_TAIL_SEC), кроссфейды, паузы между репликами и
# хвост-петлю. Голос НЕ обрезается — лимит держится текстом.
#
# Промпт make_scenes согласован с этим потолком: 5-7 + 7-10 слов на сцену
# (минимум 12), CTA-сцена от 10 слов. Минимум 6 сцен:
# 5×12 + 10 = 70 слов; типичный сценарий ~75-92 — внутри бюджета.
# Старый минимум 22 слова давал 6×22=132 > любого потолка.
_WORD_BUDGET_LO = 70
_WORD_BUDGET_HI_CAP = 120
_WORD_BUDGET_DEFAULT_SPEED = 1.8
_WORD_BUDGET_OVERHEAD_SEC = 6.5


def _words_budget_for_speed(speed):
    """Бюджет слов (lo, hi) под скорость речи speed слов/с.

    Бюджет = (MAX_TOTAL_SEC - накладные) × скорость, с клампами:
    lo >= 70 (минимум 6 сцен: 5×12 + CTA 10), hi в [70, 120].
    """
    try:
        speed = float(speed)
    except (TypeError, ValueError):
        speed = _WORD_BUDGET_DEFAULT_SPEED
    if not (speed > 0):
        speed = _WORD_BUDGET_DEFAULT_SPEED
    safe = int(max(0.0, MAX_TOTAL_SEC - _WORD_BUDGET_OVERHEAD_SEC) * speed)
    return _WORD_BUDGET_LO, max(_WORD_BUDGET_LO, min(_WORD_BUDGET_HI_CAP, safe))


def words_budget(lang="ru"):
    """Актуальный бюджет слов: от фактической скорости TTS (если замеров
    ещё нет — дефолт 1.8 слов/с, т.е. прежний TOTAL_WORDS_BUDGET)."""
    speed = _WORD_BUDGET_DEFAULT_SPEED
    try:
        from shorts_bot.content.gs_tts import tts_words_per_sec
        speed = tts_words_per_sec(lang)
    except Exception:
        pass
    return _words_budget_for_speed(speed)


_MAX_WORDS_SAFE = int(max(0.0, MAX_TOTAL_SEC - _WORD_BUDGET_OVERHEAD_SEC)
                      * _WORD_BUDGET_DEFAULT_SPEED)
TOTAL_WORDS_BUDGET = _words_budget_for_speed(_WORD_BUDGET_DEFAULT_SPEED)

# Сцена короче 12 слов не сокращается — это минимум промпта (CTA-сцену
# _enforce_word_budget не трогает; она может быть от 10 слов).
_SHORTEN_MIN_WORDS = 12

# Признаки «action»-темы. Для них допустим режим «погоня/спасение» в
# story_mode. Для спокойных познавательных тем (небо, сон, шоколад)
# этот режим превращает ролик в приключение и уводит от факта.
_ACTION_TOPIC_MARKERS = (
    "погон", "спасен", "спасёт", "спасет", "убега", "догоня", "охота", "охот",
    "полёт", "полет", "лета", "летит", "скорост", "быстрее", "рекорд",
    "прыжок", "прыга", "плава", "ныря", "бой", "битв", "сражен", "драк",
    "опасн", "риск", "путешеств", "приключен", "побег", "преслед",
)

# CTA-маркеры: «подпись» — не единственный вариант от модели.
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
            "Не начинай заголовок с «А что, если…» и с вопроса через «если бы».\n"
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
            'Don\'t start the title with "What if..." or an "if" question.\n'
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
    # v12: формат «загадка-вопрос «а что если…»» удалён — он выбирался всегда
    # первой попыткой (fmts[attempt % len(fmts)]) и штамповал заголовки
    # «А что, если…» в каждом прогоне. Каждый прогон теперь стартует со
    # случайного формата И случайного направления.
    fmts = [
        "парадокс, который ломает здравый смысл",
        "мировой рекорд или экстремальный факт", "тайна или неразгаданное явление",
        "сравнение двух неожиданных вещей", "вопрос, который дети часто задают родителям",
        "неожиданное свойство обычного предмета", "заголовок-утверждение без вопроса",
        "скрытая функция вещи, о которой не догадываются",
    ]
    sys_msg = ("Ты — методист детского научно-популярного канала для детей 6-12 лет. "
               "Твоя работа — придумывать безопасные познавательные темы для обучающих "
               "роликов (наука, природа, техника, явления вокруг нас). Это легальная "
               "образовательная задача, все темы проходят редакцию для семейного "
               "просмотра. Пиши только на русском.")
    # Случайный старт, чтобы «ужин и вечерняя еда» не повторялась от
    # прогона к прогону: направление тоже крутится от случайной позиции.
    start = random.randrange(len(dirs))
    for attempt in range(3):
        seed = random.randint(1000, 999999)
        fmt = random.choice(fmts)
        direction = dirs[(start + attempt) % len(dirs)]
        prompt = f"""Придумай 7 РАЗНЫХ тем для шортса 40-45 секунд с эффектом «воу, не знал!».
Формат подачи всех тем: {fmt}
Все 7 тем — вокруг одного направления: {direction}.
ЗАПРЕЩЕНО: начинать тему с «А что, если…» и с вопросом через «если бы».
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
                  f"формат «{fmt}», направление «{direction}»)")
            return topic
        last = "модель не дала подходящих тем"
        print(f"  Тема: попытка {attempt + 1} отклонена — {last}")
    print(f"  Тема: перехожу на резервный список ({last})")
    return _pick_fallback_topic(used)


def make_video_prompt(topic, wiki=None, holiday=None):
    try:
        from shorts_bot.infra.gs_state import last_prompt_style as _lps
        last_id = _lps()
    except Exception:
        last_id = ""
    style_info = gs_styles.choose_style(topic, last_id=last_id or None)
    visual = style_info["visual"]
    print(f"Стиль: {style_info['title']} ({style_info['id']}), режим {(gs_styles.last_choice() or {}).get('mode', 'auto')}")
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
            break
        print(f"  Видеопромт: попытка {attempt + 1} без блока СЮЖЕТ, переспрашиваю")
        raw = ""
    story, master, style, char = "", "", "", ""
    for line in raw.splitlines():
        s = line.strip()
        if s.upper().startswith("СЮЖЕТ:"):
            story = s[6:].strip()
        elif s.upper().startswith("МАСТЕР:"):
            master = s[7:].strip()
        elif s.upper().startswith("СТИЛЬ:"):
            style = s[6:].strip()
        elif s.upper().startswith("ПЕРСОНАЖ:"):
            char = s[9:].strip()
    if len(master) > 150:
        master = master[:147].rstrip(", ") + "..."
    style = f"{visual}, {style}".strip(", ").rstrip(", ")[:130].rstrip(", ") or visual
    print("Видеопромт:", story[:80], "...")
    print("Мастер-описание:", master)
    print(f"Стиль кадров: {style}")
    print(f"Бюджет промта кадра: сцена до {max(160, PROMPT_LIMIT - 50 - 30 - 25 - 6)} символов")
    return (
        story or f"Познавательный ролик на тему: {topic}",
        master or "милый рыжий зверёк в синем шарфе, цветочные луга, тёплый утренний свет",
        style or visual,
        char or "любопытный зверёк в синем шарфе",
    )


def _filler_scenes(topic, char, need, existing):
    """Возвращает РОВНО need сцен: сначала осмысленные филлеры, потом
    нумерованные (гарантированно уникальные, без guard-обрыва)."""
    if need <= 0:
        return []
    topic_lc = topic.lower()
    fillers = [
        f"А это ещё не всё про {topic_lc}!",
        "Дальше — интереснее, оставайтесь с нами!",
        "Тут начинается самое любопытное.",
        "Держитесь — дальше будет ещё круче.",
        "И это только начало истории.",
        f"Что ещё мы узнали про {topic_lc}?",
        "Но самое интересное — впереди.",
        "А теперь внимание, вопрос на засыпку!",
    ]
    seen = {plain_text(t).strip().lower() for t in existing}
    out: list[dict] = []
    for t in fillers:
        if len(out) >= need:
            break
        key = t.strip().lower()
        if key not in seen:
            seen.add(key)
            out.append({"text": t, "prompt": f"{char} в центре событий на тему «{topic}»"})
    n = 1
    while len(out) < need:
        t = f"Продолжаем про {topic_lc} — часть {n}!"
        key = t.strip().lower()
        if key not in seen:
            seen.add(key)
            out.append({"text": t, "prompt": f"{char} с любопытным лицом на фоне декорации на тему «{topic}»"})
        n += 1
    return out


def _cta_scene(char):
    return {
        "text": "Подписывайся — дальше ещё интереснее!",
        "prompt": f"{char} весело машет зрителю лапой и подмигивает, вокруг яркий фон и конфетти",
    }


def _as_question(topic):
    t = (topic or "").strip()
    if not t:
        return "О чём этот ролик?"
    if t.endswith("?"):
        return t
    return t.rstrip(".!?… ") + "?"


def fallback_scenes(topic, raw, char):
    """Резервный сценарий — всегда ровно 6 сцен (5 + CTA)."""
    lines = []
    for line in (raw or "").splitlines():
        s = line.strip().strip(" -•")
        if len(s) > 25 and "подпис" not in s.lower():
            lines.append(s)
    intro = _as_question(topic)
    scenes = [{
        "text": f"{intro}\nСейчас расскажу!",
        "prompt": f"{char} с круглыми от удивления глазами смотрит в камеру, крупный план, вокруг яркая декорация на тему «{topic}»",
    }]
    for s in lines[:4]:
        scenes.append({"text": s, "prompt": f"{char} в центре событий на тему «{topic}»: {s[:80]}"})
    need = 5 - len(scenes)
    if need > 0:
        scenes += _filler_scenes(topic, char, need, [s["text"] for s in scenes])
    scenes = scenes[:5] + [_cta_scene(char)]
    scenes[0]["hook"] = intro
    return scenes


def _is_valid_scene(s):
    return isinstance(s, dict) and isinstance(s.get("text"), str) and s["text"].strip()


def _is_cta(s):
    if not isinstance(s, dict):
        return False
    p = plain_text(s.get("text") or "").lower()
    return any(m in p for m in _CTA_MARKERS)


def _parse_scene_array(txt):
    if isinstance(txt, dict):
        txt = txt.get("text") or json.dumps(txt, ensure_ascii=False)
    if not isinstance(txt, str):
        return None
    cleaned = txt.replace("```json", "").replace("```", "").strip()

    def _try(s):
        try:
            arr = json.loads(s)
        except Exception:
            return None
        if isinstance(arr, dict):
            if "scenes" in arr and isinstance(arr["scenes"], list):
                arr = arr["scenes"]
            elif len(arr) == 1:
                arr = next(iter(arr.values()))
            else:
                return None
        if not isinstance(arr, list) or not arr:
            return None
        out = []
        for x in arr:
            if isinstance(x, dict):
                out.append(x)
            elif isinstance(x, str):
                try:
                    d = json.loads(x)
                    if isinstance(d, dict):
                        out.append(d)
                except Exception:
                    pass
        return out or None

    # Сначала пробуем срез [...] — он короче и парсится быстрее.
    start, end = cleaned.find("["), cleaned.rfind("]")
    if start != -1 and end > start:
        result = _try(cleaned[start:end + 1])
        if result:
            return result
    return _try(cleaned)


def _build_scenes_prompt(topic, story, style, char, wiki, holiday, word_hint=""):
    lo, hi = words_budget("ru")
    wiki_line = ""
    if wiki:
        wiki_line = (f"\nФАКТ-ОСНОВА: «{wiki['title']}»: {wiki['extract']}\n"
                     "Каждый факт во вторых репликах должен согласовываться с ним. Ничего не выдумывай сверх него.\n"
                     "Если тема связана с фактом — используй факт как ядро сюжета; если явно не связана — не противоречь ему.")
    holiday_line = ""
    if holiday and _topic_about_holiday(topic, holiday):
        holiday_line = (f"\nСКОРО ПРАЗДНИК: {holiday['name']} ({holiday['date']}). Факты и сюжет должны "
                        f"согласовываться с праздником. Подсказки: {holiday['tips']}.")
    hint_line = f"\n{word_hint}" if word_hint else ""
    return f"""Тема: {topic}. Сюжет видео: {story}{wiki_line}{holiday_line}{hint_line}
Главный персонаж: {char}. Стиль кадров: {style}

ЖЁСТКОЕ ТРЕБОВАНИЕ К ЕДИНСТВУ ТЕМЫ:
- ВСЕ 6 сцен — строго про одну тему: «{topic}». Каждая сцена раскрывает именно её, а не соседнюю или абстрактную.
- Запрещено вводить новых персонажей, места, предметы и явления, не относящиеся к теме «{topic}». Если тема про кота — не появляются ракеты; если про небо — не появляются динозавры.
- Запрещены конкретные люди, имена и фамилии — только животные, предметы и явления.
- Все 6 кадров — кадры ОДНОГО мультфильма: один и тот же герой, один и тот же мир/локация, одна палитра. Никаких «путешествий» по разным вселенным между сценами.

Сценарий шортса 35-45 секунд, 6 сцен, познавательный ДИАЛОГ двух собеседников (без имён).
Верни JSON-массив из 6 объектов:
"text" — ЦЕЛЬНЫЙ диалог на русском: ровно 2 реплики, разделённые переносом строки. Первая строка — вопрос или удивление (5-7 слов), вторая — ответ с фактом (7-10 слов). Диалог сквозной. Никаких имён. В первой сцене — сильный вопрос-крючок, в последней — первая реплика 6-8 слов и призыв подписаться (3-5 слов).
МИНИМУМ 12 СЛОВ НА СЦЕНУ, в последней сцене с призывом — от 10 слов. Обычная сцена из 10-11 слов — брак.
СУММАРНО по всем 6 сценам — от {lo} до {hi} слов (жёсткий бюджет при MAX_TOTAL_SEC={MAX_TOTAL_SEC:.0f} с).
УДАРЕНИЯ: после ударной гласной сложных слов ставь +.
ЖИВАЯ ПУНКТУАЦИЯ: разбивай ответ на короткие фразы по 4-6 слов. Вопрос + ответ за 7-10 секунд.
"prompt" — ГОТОВЫЙ ПРОМТ ДЛЯ ГЕНЕРАЦИИ КАРТИНКИ на русском 20-25 слов. Промт должен иллюстрировать ИМЕННО ВТОРУЮ РЕПЛИКУ этой сцены (ответ с фактом), а не первую и не соседние сцены. Что происходит в кадре, что делает герой, окружение, освещение, ракурс. Внешность героя и стиль НЕ описывай — они уже зафиксированы в МАСТЕР и СТИЛЬ.
РАКУРСЫ: чередуй планы — 1) крупный, 2) общий, 3) макро, 4) средний, 5) реакция крупным, 6) общий.
Пример: [{{"text": "Почему кит не задыхается в океане?\\nОн дышит через дыхало и запасает много кислорода!", "prompt": "огромный синий кит всплывает к поверхности, фонтан брызг, золотистое утро"}}]
Только JSON, без пояснений."""


def _shorten_scene(text, max_words, min_words=_SHORTEN_MIN_WORDS):
    """Сокращает диалог одной сцены отдельным запросом.

    Голос не обрезается — лимит 60 с держится коротким текстом. Смысл и
    факт сохраняются; обе реплики, перенос строки между ними.
    Возвращает новый текст или None (сократить не удалось).
    """
    sys_msg = ("Ты — редактор сценариев детских познавательных видео. "
               "Пиши только на русском. Отвечай только текстом диалога, без пояснений.")
    floor = max(1, min(int(min_words), int(max_words)))
    prompt = (f"Сократи этот диалог двух собеседников до {max_words} слов суммарно "
              f"(сейчас больше, минимум {floor} слов), сохрани смысл и факт полностью, живую подачу и "
              f"ударения «+» в сложных словах. Ровно 2 реплики, каждая с новой строки, "
              f"без имён:\n\n{text}")
    try:
        raw = gpt(sys_msg, prompt, max_tokens=250, temperature=0.3)
        if not isinstance(raw, str) or looks_like_refusal(raw):
            return None
        t = raw.strip().strip(_QUOTES).strip()
        if not t:
            return None
        lines = [ln.strip() for ln in t.splitlines() if ln.strip()]
        if len(lines) >= 2:
            return "\n".join(lines[:2])
        # Однострочный ответ: берём только если он и правда короче.
        if len(t.split()) <= max_words:
            return t
    except Exception as e:
        print(f"  Сокращение сцены не удалось ({str(e)[:80]})")
    return None


def _trim_dialogue_words(text, max_words):
    """Детерминированно укорачивает реплики до max_words слов.

    Аварийный fallback, когда LLM не сократил сцену. Слова убираются с конца
    самых длинных реплик; обе реплики сохраняются, пока хватает слов.
    """
    limit = max(1, int(max_words))
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    if not lines:
        return ""
    words = [ln.split() for ln in lines]
    while sum(len(ws) for ws in words) > limit:
        idx = max(range(len(words)), key=lambda j: (len(words[j]), j))
        if len(words[idx]) > 1:
            words[idx].pop()
        elif len(words) > 1:
            words.pop(idx)
        else:
            break
    out = []
    for ws in words:
        line = " ".join(ws)
        line = re.sub(r"\s+([,.;:!?])", r"\1", line).rstrip(" ,;:—–-")
        if line:
            out.append(line)
    return "\n".join(out)


def _fit_scene_text(text, max_words, min_words=5):
    """Сокращает текст сцены до max_words слов: сначала LLM, затем fallback.

    Возвращает новый текст или None, если текст уже короче/сократить не вышло.
    """
    cur = len(plain_text(text or "").split())
    if cur <= max_words:
        return None
    limit = max(1, min(int(max_words), cur - 1))
    floor = max(1, min(int(min_words), limit))
    new_text = None
    try:
        new_text = _shorten_scene(text, limit, min_words=floor)
    except Exception as e:
        print(f"  Сокращение сцены не удалось ({str(e)[:80]})")
    if new_text:
        wc = len(plain_text(new_text).split())
        if wc > limit:
            new_text = _trim_dialogue_words(new_text, limit)
        if new_text and len(plain_text(new_text).split()) < cur:
            return new_text
    trimmed = _trim_dialogue_words(text, limit)
    if trimmed and len(plain_text(trimmed).split()) < cur:
        return trimmed
    return None


def _enforce_word_budget(scenes, hi):
    """Сокращает самые длинные не-CTA сцены, пока сумма не войдёт в бюджет.

    CTA не трогаем (призыв подписаться должен остаться). Каждая сцена —
    не ниже 12 слов (_SHORTEN_MIN_WORDS — новый минимум промпта), поэтому пол
    не блокирует сокращение до hi. Принимаем только реально более короткий
    вариант, иначе крутим раунды без прогресса.
    """
    for _ in range(6):  # с запасом: каждая сцена уменьшается минимум на слово
        wc = _words_count(scenes)
        if wc <= hi:
            return
        cands = sorted(
            (s for s in scenes if not _is_cta(s)),
            key=lambda s: len(plain_text(s.get("text") or "").split()),
            reverse=True,
        )
        shortened = False
        for s in cands:
            if _words_count(scenes) <= hi:
                break
            cur = len(plain_text(s.get("text") or "").split())
            if cur <= _SHORTEN_MIN_WORDS:
                continue
            target = max(_SHORTEN_MIN_WORDS, cur - 8)
            new_text = _shorten_scene(s["text"], target)
            if not new_text:
                continue
            new_words = len(plain_text(new_text).split())
            if new_words >= cur:
                continue
            s["text"] = new_text
            shortened = True
            print(f"  Сцена сокращена: {cur} → {new_words} слов")
        if not shortened:
            break


def make_scenes(topic, story, style, char, wiki=None, holiday=None):
    def ask(prompt_text, strict):
        sys_msg = "Ты — сценарист детских познавательных видео. Пиши только на русском. Отвечай ТОЛЬКО валидным JSON."
        if strict:
            sys_msg += " ПЕРВЫЙ СИМВОЛ — [, ПОСЛЕДНИЙ — ]."
        return gpt(sys_msg, prompt_text, max_tokens=2200, temperature=0.4)

    prompt = _build_scenes_prompt(topic, story, style, char, wiki, holiday)
    raw = ""
    for attempt in range(3):
        try:
            raw = ask(prompt, False)
        except Exception as e:
            print(f"  Сценарий: попытка {attempt + 1} не удалась — {str(e)[:80]}")
            continue
        if looks_like_refusal(raw):
            print(f"  Сценарий: попытка {attempt + 1} — отказ модели, переспрашиваю")
            continue
        break
    scenes = _parse_scene_array(raw)
    if not scenes:
        print("ИИ не вернул JSON, переспрашиваю жёстче...")
        try:
            raw2 = ask(prompt, True)
            if not looks_like_refusal(raw2):
                raw = raw2
                scenes = _parse_scene_array(raw)
        except Exception as e:
            print(f"  Сценарий: строгий ретрай не удался — {str(e)[:80]}")
    good = _dedupe_scenes([s for s in (scenes or []) if _is_valid_scene(s)])
    if not good:
        print("ИИ снова не вернул JSON, собираю резервный сценарий")
        scenes = fallback_scenes(topic, raw, char)
        good = _dedupe_scenes([s for s in scenes if _is_valid_scene(s)])

    lo, hi = words_budget("ru")
    wc = _words_count(good)
    if good and not (lo <= wc <= hi):
        print(f"Сценарий: {wc} слов вне бюджета {lo}-{hi} — один перезапрос")
        hint = (f"ВАЖНО: суммарно по всем 6 сценам ровно {lo}-{hi} слов "
                f"(сейчас было {wc}). Держи бюджет строго.")
        try:
            raw2 = ask(_build_scenes_prompt(topic, story, style, char, wiki, holiday, hint), False)
            if not looks_like_refusal(raw2):
                retry = _dedupe_scenes(
                    [s for s in (_parse_scene_array(raw2) or []) if _is_valid_scene(s)]
                )
                # Принимаем перезапрос только если он и по бюджету, и с CTA —
                # иначе можно потерять финальный призыв подписаться.
                if (retry and lo <= _words_count(retry) <= hi
                        and any(_is_cta(s) for s in retry)):
                    good = retry
                    print(f"Сценарий: перезапрос удался, {_words_count(good)} слов")
                else:
                    print("Сценарий: перезапрос не улучшил бюджет/CTA — оставляю как есть")
        except Exception as e:
            print(f"  Сценарий: перезапрос по бюджету не удался — {str(e)[:80]}")

    cta = next((s for s in good if _is_cta(s)), None)
    non_cta = [s for s in good if not _is_cta(s)]
    if len(non_cta) < 5:
        non_cta += _filler_scenes(
            topic, char, 5 - len(non_cta),
            [s["text"] for s in non_cta] + ([cta["text"]] if cta else []),
        )
    non_cta = non_cta[:5]
    if not non_cta:
        print("Сценарий: non_cta пуст — добавляю филлер")
        non_cta = _filler_scenes(topic, char, 5, [])
    scenes = non_cta + [cta or _cta_scene(char)]

    # Гарантия бюджета на ФИНАЛЬНЫХ 6 сценах (после добора филлеров и
    # нормализации): сокращаем самые длинные не-CTA сцены. Голос не режется
    # никогда — лимит держится коротким текстом. Если даже после сокращений
    # сумма выше hi, останавливаем прогон ДО картинок/TTS: заведомо длинный
    # сценарий не должен доходить до gs_render и падать там по хронометражу.
    if _words_count(scenes) > hi:
        _enforce_word_budget(scenes, hi)
    wc = _words_count(scenes)
    if wc > hi:
        raise RuntimeError(
            f"Сценарий: {wc} слов выше бюджета {hi} при MAX_TOTAL_SEC="
            f"{MAX_TOTAL_SEC:.0f} с даже после сокращений — голос и CTA не "
            f"влезают в лимит без обрезки, публиковать такой ролик нельзя"
        )
    if wc < lo:
        print(f"Сценарий: {wc} слов ниже бюджета {lo} — ролик будет коротким")

    for s in scenes:
        if not (isinstance(s.get("prompt"), str) and s["prompt"].strip()):
            s["prompt"] = f"{char} в центре событий на тему «{topic}»"
    for i, s in enumerate(scenes, 1):
        print(f"Сцена {i}: {plain_text(s['text'])[:90]}...")
        print(f"  промт: {s['prompt'][:90]}...")
    if scenes:
        scenes[0]["hook"] = _as_question(topic)
    return scenes


def make_scenes_en(scenes):
    """Перевод сцен на английский: 3 попытки с диагностикой каждой.

    Возвращает None только если все попытки провалились — вызывающая
    сторона (shorts_bot.pipeline) трактует это как «YouTube пойдёт с русской».
    При успехе сохраняет оригинальный prompt из RU-сцены, если модель
    не вернула свой (раньше подставлялась пустая строка).
    """
    en_lo, en_hi = words_budget("en")
    ru = json.dumps(scenes, ensure_ascii=False)
    prompt = f"""Here is a kids' educational short video script (JSON):
{ru}
Translate it into simple, lively English for kids aged 6-12.
Keep translations compact: the total should stay within {en_lo}-{en_hi} words so the voiceover fits the {MAX_TOTAL_SEC}-second limit.
"text" — dialogue of two speakers: first line is a short question (5-7 words), second line is a clear answer (7-10 words); in the LAST scene the second line must be the CTA "Subscribe for more amazing facts!" (5 words). Exactly 2 lines per scene, separated by a newline.
Remove any "+" stress markers.
"prompt" — leave unchanged.
Return ONLY a JSON array of {len(scenes)} objects."""

    def ask(strict):
        sys_msg = "You are a translator for children's educational videos. Answer ONLY with valid JSON."
        if strict:
            sys_msg += " FIRST character must be [, LAST — ]."
        return gpt(sys_msg, prompt, max_tokens=3000, temperature=0.4)

    out = None
    last_reason = "неизвестно"
    for attempt in range(3):
        try:
            raw = ask(strict=(attempt > 0))
        except Exception as e:
            last_reason = f"ошибка запроса: {str(e)[:80]}"
            print(f"  EN-перевод: попытка {attempt + 1} не удалась — {last_reason}")
            continue
        if looks_like_refusal(raw):
            last_reason = "отказ модели"
            print(f"  EN-перевод: попытка {attempt + 1} — отказ модели")
            continue
        out = _parse_scene_array(raw)
        if not out:
            last_reason = "ответ не в JSON"
            print(f"  EN-перевод: попытка {attempt + 1} — {last_reason}")
            continue
        if len(out) != len(scenes):
            last_reason = f"вернулось сцен {len(out)} вместо {len(scenes)}"
            print(f"  EN-перевод: попытка {attempt + 1} — {last_reason}")
            out = None
            continue
        if not all(isinstance(s, dict) and isinstance(s.get("text"), str)
                   and s["text"].strip() for s in out):
            last_reason = "сцены без текста"
            print(f"  EN-перевод: попытка {attempt + 1} — {last_reason}")
            out = None
            continue
        en_words = _words_count(out)
        if en_words > en_hi:
            last_reason = (f"{en_words} слов > лимита "
                           f"{en_hi} — перевод не влезает в лимит")
            print(f"  EN-перевод: попытка {attempt + 1} — {last_reason}")
            out = None
            continue
        break
    if not out:
        print(f"EN-перевод: не удался за 3 попытки ({last_reason}) — YouTube пойдёт с русской")
        return None
    for i, s in enumerate(out):
        s["text"] = (s.get("text") or "").replace("+", "")
        if not (isinstance(s.get("prompt"), str) and s["prompt"].strip()):
            # Сохраняем оригинальный промт из RU-сцены, а не пустую строку.
            s["prompt"] = scenes[i].get("prompt", "") if i < len(scenes) else ""
    for i, s in enumerate(out, 1):
        print(f"EN сцена {i}: {plain_text(s['text'])[:90]}...")
    return out
