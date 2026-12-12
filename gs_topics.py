# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)

import os, random, re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

import requests

from gs_config import HOLIDAY_WINDOW, USED_MEMORY, USED_TOPICS_FILE, WIKI_API, WIKI_HEADERS

HOLIDAYS = [
    (1, 1, "Новый год", "подарки и сюрпризы, как встречают Новый год в разных странах, салюты"),
    (1, 7, "Рождество", "рождественские традиции в разных странах, пряники и ёлки, зимние чудеса"),
    (1, 25, "День студента", "студенты и учёба, Татьянин день, как учились раньше"),
    (2, 8, "День российской науки", "учёные и изобретения, лаборатории и открытия"),
    (2, 14, "День всех влюблённых", "валентинки и история праздника, добрые слова и дружба"),
    (2, 21, "Международный день родного языка", "языки мира, редкие алфавиты, как учат слова"),
    (2, 23, "День защитника Отечества", "армия и техника, защитники и герои"),
    (3, 3, "Всемирный день дикой природы", "редкие животные, заповедники, как помочь природе"),
    (3, 8, "Международный женский день", "мамы и бабушки, подарки своими руками, весенние цветы"),
    (3, 20, "День счастья", "что такое счастье, самые счастливые страны, привычки счастливых людей"),
    (3, 21, "Всемирный день поэзии", "поэты и стихи, рифмы, как сочинять стихи"),
    (3, 27, "Всемирный день театра", "театр и актёры, закулисье, как делают спектакль"),
    (4, 1, "День смеха", "первоапрельские розыгрыши, почему мы смеёмся, шутки народов мира"),
    (4, 7, "Всемирный день здоровья", "здоровые привычки, спорт, почему важен сон"),
    (4, 12, "День космонавтики", "Гагарин и первый полёт, ракеты, жизнь на космической станции"),
    (4, 22, "День Земли", "экология, переработка отходов, как беречь планету"),
    (5, 1, "Праздник весны и труда", "весна, первые цветы, профессии и труд"),
    (5, 9, "День Победы", "салют Победы, георгиевская ленточка, память о войне"),
    (5, 18, "Международный день музеев", "самые необычные музеи, ночные экскурсии, экспонаты"),
    (5, 24, "День славянской письменности", "кириллица и её создатели, как появились буквы"),
    (6, 1, "День защиты детей", "права детей, детство в разных странах"),
    (6, 6, "Пушкинский день", "сказки Пушкина, русский язык, золотая рыбка"),
    (6, 12, "День России", "символы России, флаг и герб, просторы страны"),
    (7, 8, "День семьи, любви и верности", "семейные традиции, ромашка, верность в природе"),
    (7, 11, "День шоколада", "как делают шоколад, какао, самое большое шоколадное изделие"),
    (7, 30, "Международный день дружбы", "дружба у животных и людей, верные друзья в природе"),
    (8, 12, "День физкультурника", "спорт и рекорды, олимпийские чемпионы"),
    (8, 22, "День флага России", "белый, синий, красный — что означают цвета флага"),
    (9, 1, "День знаний", "первое сентября, школьные традиции, как учились в старину"),
    (9, 27, "Всемирный день туризма", "путешествия, самые удивительные места планеты"),
    (9, 30, "Всемирный день интернета", "как работает интернет, первые сайты, безопасность в сети"),
    (10, 1, "Международный день пожилых людей", "бабушки и дедушки, традиции старших поколений"),
    (10, 4, "Всемирный день животных", "самые удивительные животные, как заботиться о питомцах"),
    (10, 5, "Всемирный день учителя", "учителя и школы в разных странах, любимые предметы"),
    (10, 31, "Хэллоуин", "тыквы и костюмы, история праздника, нестрашные страшилки"),
    (11, 4, "День народного единства", "народы России, единство, традиции разных народов"),
    (11, 13, "Всемирный день доброты", "добрые поступки, доброта у животных, волонтёры"),
    (11, 21, "Всемирный день телевидения", "как делают телевизор и мультики, первые передачи"),
    (12, 5, "Международный день добровольцев", "волонтёры и помощь, добрые дела"),
    (12, 10, "День прав человека", "права и обязанности детей, правила в школе"),
    (12, 19, "Никола Зимний", "традиции Николы Чудотворца, подарки в сапоге"),
    (12, 25, "Рождество (католическое)", "традиции Рождества в Европе, рождественские сюрпризы, зимние чудеса"),
    (12, 31, "Канун Нового года", "подготовка к празднику, ёлки, подарки и ожидание чуда"),
]


def _msk_now():
    """Текущее время в UTC+3 (МСК, без перехода на летнее время)."""
    return datetime.now(timezone(timedelta(hours=3)))


def holiday_seed():
    if HOLIDAY_WINDOW <= 0:
        return None
    today = _msk_now().date()
    best = None
    for m, d, name, tips in HOLIDAYS:
        try:
            dt = date(today.year, m, d)
        except ValueError:
            continue
        if dt < today:
            try:
                dt = date(today.year + 1, m, d)
            except ValueError:
                continue
        days = (dt - today).days
        if days > HOLIDAY_WINDOW:
            continue
        if best is None or days < best["days_left"]:
            best = {"name": name, "date": f"{d:02d}.{m:02d}",
                    "days_left": days, "tips": tips}
    return best


DAYPART_DIRECTIONS = {
    "утро": ["завтраки и утренняя еда", "рассветы и утро в природе", "сон и как просыпается мозг", "животные, которые встают рано"],
    "день": ["школа и учёба", "технологии и механизмы", "еда и напитки", "спорт и рекорды", "животные днём"],
    "вечер": ["ужин и вечерняя еда", "семейные вечерние традиции", "сказки и мифы", "космос и звёздное небо"],
    "ночь": ["сон и сновидения", "ночные животные", "звёзды и космос", "тайны ночи"],
}


def _daypart_msk():
    h = _msk_now().hour
    if 6 <= h < 11:
        return "утро", DAYPART_DIRECTIONS["утро"]
    if 11 <= h < 17:
        return "день", DAYPART_DIRECTIONS["день"]
    if 17 <= h < 22:
        return "вечер", DAYPART_DIRECTIONS["вечер"]
    return "ночь", DAYPART_DIRECTIONS["ночь"]


# Короткие "не буду" убраны: тема от первого лица ребёнка ("Я не буду
# есть брокколи") — легитимна. Оставляем только явные маркеры отказа.
_REFUSAL_STARTERS = [
    "не могу ответить", "не могу помочь", "не могу выполнить", "не могу обсуждать",
    "не буду отвечать", "не умею",
    "as an ai", "i can't", "i cannot", "i won't",
]
_REFUSAL_ANYWHERE = [
    "поговорим о чём-нибудь ещё", "другую тему", "let's talk about something else",
]


_LEADING_FILLERS = ("я ", "к сожалению,", "к сожалению ", "увы,", "увы ",
                    "простите,", "простите ", "прости,", "прости ")


def looks_like_refusal(text):
    t = (text or "").strip().lower()
    if not t:
        return True
    if any(p in t for p in _REFUSAL_ANYWHERE):
        return True
    head = t.lstrip('"«\'—- ')
    for w in _LEADING_FILLERS:
        if head.startswith(w):
            head = head[len(w):]
            break
    head = head[:80]
    return any(head.startswith(p) for p in _REFUSAL_STARTERS)


_FALLBACK_TOPICS = [
    "Почему кит не задыхается под водой",
    "Какая птица умеет летать назад",
    "Почему небо голубое, а закат красный",
    "Сколько шагов делает человек за жизнь",
    "Почему кошки всегда приземляются на лапы",
    "Что громче грома и почему",
    "Как пчёлы рассказывают друг другу о цветах",
    "Почему море солёное, а реки пресные",
    "Как летучие мыши видят ушами",
    "Почему звёзды мерцают, а планеты нет",
]


def _pick_fallback_topic(used=None):
    """Аварийная тема, когда модель не дала ни одной свежей.

    Если весь пул уже израсходован, НЕ берём случайную тему (это давало
    мгновенный повтор: все 10 fallback-тем к этому моменту обычно уже
    в журнале) — берём самую давнюю по журналу, чтобы повтор был
    максимально отложен.
    """
    used = used or []
    seen = {u.strip().lower() for u in used}
    fresh = [t for t in _FALLBACK_TOPICS if t.lower() not in seen]
    if fresh:
        return random.choice(fresh)
    order = {u.strip().lower(): i for i, u in enumerate(used)}
    print("Все fallback-темы уже использованы — беру самую давнюю")
    return min(_FALLBACK_TOPICS, key=lambda t: order.get(t.lower(), -1))


# --- Фильтр персоналий ---
# Википедия в mostread часто выдаёт биографические статьи (актёры, политики,
# спортсмены). На таких фактах генератор видеопромтов получает отказы модели
# («попытка 1/2/3 — отказ») — модель избегает персоналий в детском контенте.
# Решение: факты о конкретных людях не возвращаем вообще.

_PERSON_MARKERS = [
    "актриса", "актёр", "актер", "певец", "певица", "политик",
    "футболист", "хоккеист", "шахматист", "писатель", "поэт", "учёный",
    "композитор", "режиссёр", "режиссер", "художник", "президент",
    "премьер", "гимнастка", "фигуристка", "теннисист", "боксёр", "боксер",
    "государственный деятель", "маршал", "полководец", "царь", "император",
    "чемпион мира", "олимпийский чемпион", "нобелевский лауреат",
]
# Годы жизни/рождения в скобках — почти всегда биография:
#   "(1982)", "(1964—2025)", "(род. 1985)"
_PERSON_YEARS_RE = re.compile(
    r"\(\s*(?:18|19|20)\d\d(?:\s*[—–-]\s*(?:18|19|20)\d\d)?\s*\)"
    r"|\(\s*род\.?\s", re.IGNORECASE)


def _is_person_fact(title, extract=""):
    """True, если статья о конкретном человеке. Эвристики:

    1. Запятая в заголовке — инвертированный формат «Фамилия, Имя Отчество».
    2. Годы жизни/рождения в скобках в extract.
    3. Профессиональные маркеры в extract.
    Ложные срабатывания возможны (редко), но цена ошибки низкая:
    пропустить факт — просто взять другой заголовок.
    """
    t = (title or "")
    if "," in t:
        return True
    text = (extract or "")
    if _PERSON_YEARS_RE.search(text):
        return True
    low = text.lower()
    return any(m in low for m in _PERSON_MARKERS)


def wiki_seed():
    def _get(url, timeout=20):
        return requests.get(url, headers=WIKI_HEADERS, timeout=timeout)
    titles = []
    try:
        t = _msk_now().timetuple()
        feed = _get(f"{WIKI_API}/feed/featured/{t.tm_year:04d}/{t.tm_mon:02d}/{t.tm_mday:02d}")
        if feed.status_code == 200:
            data = feed.json()
            tfa = (data.get("tfa") or {}).get("title")
            if tfa and not _is_person_fact(tfa):
                titles.append(tfa)
            for a in (data.get("mostread") or {}).get("articles") or []:
                tt = a.get("title") or ""
                if (tt and tt != "Главная страница"
                        and not tt.startswith("Служебная")
                        and not _is_person_fact(tt)):
                    titles.append(tt)
    except Exception as e:
        print(f"Википедия: лента дня недоступна ({str(e)[:80]})")
    random.shuffle(titles)
    for title in titles[:8]:
        try:
            # Двойная проверка: заголовок без запятой может всё равно быть
            # о человеке — смотрим extract перед возвратом факта.
            s = _get(f"{WIKI_API}/page/summary/{quote(title)}")
            if s.status_code != 200:
                continue
            j = s.json()
            extract = (j.get("extract") or "").strip()
            if len(extract) < 120:
                continue
            if _is_person_fact(j.get("title") or title, extract):
                print(f"Википедия: факт про персону пропущен («{title}»)")
                continue
            return {"title": j.get("title") or title, "extract": extract[:400]}
        except Exception:
            continue
    print("Википедия: подходящий факт не подобрался — тема без заземления")
    return None


def _compact_used_topics_if_needed():
    """Усекает журнал до USED_MEMORY*2 записей. Побочный эффект вынесен
    из read_used_topics в отдельную функцию, чтобы чтение не модифицировало
    файл (например, когда его читает дашборд/тесты)."""
    try:
        with open(USED_TOPICS_FILE, encoding="utf-8") as f:
            lines = [t.strip() for t in f.read().splitlines() if t.strip()]
    except (FileNotFoundError, OSError):
        return
    if len(lines) <= USED_MEMORY * 2:
        return
    lines = lines[-USED_MEMORY * 2:]
    tmp_path = USED_TOPICS_FILE + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp_path, USED_TOPICS_FILE)
        print(f"Журнал тем усечён до последних {USED_MEMORY * 2}")
    except OSError as e:
        print(f"Усечение журнала не удалось ({e})")
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass


def read_used_topics():
    """Только читает. Компактация — в save_used_topic."""
    try:
        with open(USED_TOPICS_FILE, encoding="utf-8") as f:
            return [t.strip() for t in f.read().splitlines() if t.strip()]
    except FileNotFoundError:
        return []
    except OSError as e:
        print(f"Журнал тем недоступен ({e}) — стартую с пустого списка")
        return []


def save_used_topic(topic):
    """Пишет тему в журнал только после успешного прогона и только не-отказ.

    Заодно убирает точные повторы (без учёта регистра): в старом журнале
    уже была одна такая пара, а модель иногда возвращает тему, которую
    фильтр не поймал из-за пунктуации. Повторно тему не дописываем —
    она уже отмечена как использованная.
    """
    topic = (topic or "").strip()
    if not topic or looks_like_refusal(topic):
        print("Журнал тем: запись пропущена (пустая тема или отказ)")
        return
    tmp_path = USED_TOPICS_FILE + ".tmp"
    try:
        lines = read_used_topics()
        seen = set()
        unique = []
        for line in lines:
            key = line.strip().lower()
            if key and key not in seen:
                seen.add(key)
                unique.append(line)
        lines = unique
        if topic.lower() in seen:
            print("Журнал тем: тема уже была — повторно не пишу")
        else:
            lines.append(topic)
        if len(lines) > USED_MEMORY * 2:
            lines = lines[-USED_MEMORY * 2:]
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp_path, USED_TOPICS_FILE)
        print(f"Тема записана в журнал (всего записей: {len(lines)})")
    except OSError as e:
        print(f"Журнал тем: не удалось записать ({e})")
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
    _compact_used_topics_if_needed()
