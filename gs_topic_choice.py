# -*- coding: utf-8 -*-
"""Вынесено из generate_short.py: поведение и имена сохранены."""
from __future__ import annotations


def _topics_similar(candidate: str, used) -> str | None:
    """Возвращает совпавшую тему из журнала или None.

    Похожесть — по осмысленным словам: если у двух тем совпадает
    хотя бы 2 значимых слова (или >50% слов кандидата), считаем
    темы дубликатами. Стоп-слова и короткие слова (<=4 букв)
    игнорируем, чтобы «мосты» и «мостики» не блокировали, а
    «самые/чтобы/потому» — тем более.
    """
    stop = {
        "что", "как", "почему", "зачем", "если", "когда", "это", "этот",
        "про", "для", "без", "самые", "самый", "какой", "такие", "чтобы",
        "есть", "быть", "были", "будет", "надо", "нужно", "можно",
    }

    def words(s: str) -> set:
        out = set()
        for w in str(s).lower().replace("ё", "е").split():
            w = w.strip(",.!?«»-—:;()\"'")
            if len(w) > 4 and w not in stop:
                out.add(w[:8])  # обрубок корня: «титаны»/«титанов» = одно
        return out

    cand = words(candidate)
    if not cand:
        return None
    for old in used:
        old_w = words(old)
        if not old_w:
            continue
        overlap = cand & old_w
        if len(overlap) >= 2 or len(overlap) / len(cand) > 0.5:
            return str(old)
    return None


_BANNED_STARTS = (
    "а что, если", "а что если", "что, если", "что если",
    "что бы было", "если бы",
)


def _is_template_topic(topic: str) -> bool:
    import generate_short as gs
    t = (topic or "").strip().lower().replace("ё", "е")
    t = gs.re.sub(r'^[«"\'\s]+', "", t)
    return any(t.startswith(b) for b in gs._BANNED_STARTS)


def _choose_topic(used, holiday):
    import generate_short as gs
    if holiday:
        print(
            f"Праздничное окно: {holiday['name']} ({holiday['date']}, через "
            f"{holiday['days_left']} дн.) — тема строится вокруг праздника"
        )
    # Антиповтор: журнал used_topics.txt + ретрай до 3 попыток.
    # Вместо «скипа» прогона просим модель ещё раз — слоты расписания
    # не теряются из-за повтора. v8: добавлен отсев шаблонных зачинов.
    seen = {str(u).strip().lower() for u in used if u}
    topic = None
    candidate = None
    for attempt in range(1, 4):
        candidate = gs.make_topic(used, None, holiday)
        if not candidate:
            print(f"Тема: модель вернула пусто — попытка {attempt}/3")
            continue
        if candidate.strip().lower() in seen:
            print(f"Тема: «{candidate}» уже выходила дословно — "
                  f"подбираю другую ({attempt}/3)")
            continue
        if gs._is_template_topic(candidate):
            print(f"Тема: «{candidate}» — шаблонный зачин "
                  f"(«а что, если» и подобные) — подбираю другую ({attempt}/3)")
            continue
        clash = gs._topics_similar(candidate, used)
        if clash:
            print(f"Тема: «{candidate}» похожа на «{clash}» — "
                  f"подбираю другую ({attempt}/3)")
            continue
        if gs.topic_on_cooldown(candidate):
            print(f"Тема: «{candidate}» на кулдауне — подбираю другую "
                  f"({attempt}/3)")
            continue
        topic = candidate
        break
    if topic is None:
        # 3 попытки не дали свежей темы — берём резервный список, чтобы
        # слот расписания не пропал. Редкий случай.
        # НЕ candidate: это мог быть повтор/шаблон/тема на кулдауне.
        topic = gs._pick_fallback_topic(used) or candidate
        print("Тема: свежих вариантов нет за 3 попытки — беру резервную")
    print("Тема:", topic)
    return topic
