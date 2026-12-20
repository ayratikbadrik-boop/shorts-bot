# -*- coding: utf-8 -*-
"""Вынесено из generate_short.py: поведение и имена сохранены."""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from generate_short import _RunState


_FIT_MIN_WORDS = 5


_FIT_MARGIN_SEC = 0.15


_FIT_MAX_ROUNDS = 24


def _fit_clips_duration(st: _RunState, clips, scenes, tmp, lang="ru"):
    """Подгоняет длительность клипов под MAX_TOTAL_SEC до рендера.

    Проверяет фактический хронометраж по длительностям TTS-сцен. Если ролик
    не влезает в лимит, сокращает текст самой длинной сцены (сначала не-CTA),
    пересобирает только её клип (картинка уже в tmp — не генерируется заново)
    и повторяет проверку. Голос не обрезается. Если подогнать не удалось —
    понятная ошибка, а не обрезанный ролик.
    """
    import generate_short as gs
    if not clips or not scenes or len(clips) != len(scenes) or gs.MAX_TOTAL_SEC <= 0:
        return clips
    limit = float(gs.MAX_TOTAL_SEC)
    target = max(0.0, limit - gs._FIT_MARGIN_SEC)

    for _round in range(gs._FIT_MAX_ROUNDS):
        durs = [float(getattr(c, "duration", 0.0) or 0.0) for c in clips]
        if any(d <= 0 for d in durs):
            # Заглушки/клипы без длительности (например, в юнит-тестах) не
            # подгоняем: проверка всё равно повторится в assemble_and_render.
            return clips
        total = gs.base_timeline_seconds(durs)
        if total <= limit:
            return clips

        excess = max(0.1, total - target)
        order = sorted(range(len(scenes)), key=lambda j: durs[j], reverse=True)
        non_cta = [j for j in order if not gs._is_cta(scenes[j])]
        cta = [j for j in order if gs._is_cta(scenes[j])]
        rebuilt = False
        for i in non_cta + cta:
            s = scenes[i]
            text = s.get("text") or ""
            cur_words = len(gs.plain_text(text).split())
            if cur_words <= gs._FIT_MIN_WORDS:
                continue
            cur_dur = durs[i]
            ratio = max(0.4, min(0.95, (cur_dur - excess) / cur_dur))
            max_words = max(
                gs._FIT_MIN_WORDS,
                min(cur_words - 1, int(cur_words * ratio)),
            )
            new_text = gs._fit_scene_text(text, max_words, min_words=gs._FIT_MIN_WORDS)
            if not new_text:
                continue
            s["text"] = new_text
            old = clips[i]
            try:
                old.close()
            except Exception:
                pass
            new_clip = gs.make_clip(
                s,
                i,
                tmp,
                st.style,
                st.master,
                reuse_image=None,
                lang=lang,
                is_last=(i == len(scenes) - 1),
            )
            clips[i] = new_clip
            new_durs = [float(getattr(c, "duration", 0.0) or 0.0) for c in clips]
            new_total = gs.base_timeline_seconds(new_durs)
            print(
                f"Хронометраж: сцена {i + 1} сокращена с {cur_words} до "
                f"{len(gs.plain_text(new_text).split())} слов "
                f"({cur_dur:.1f} -> {new_durs[i]:.1f} с; "
                f"всего {total:.1f} -> {new_total:.1f} с)"
            )
            rebuilt = True
            break
        if not rebuilt:
            raise RuntimeError(
                f"Хронометраж {total:.1f} с > лимита {limit:.0f} с: "
                f"не удалось сократить сцены до лимита без обрезки голоса"
            )

    durs = [float(getattr(c, "duration", 0.0) or 0.0) for c in clips]
    total = gs.base_timeline_seconds(durs)
    if total > limit:
        raise RuntimeError(
            f"Хронометраж {total:.1f} с > лимита {limit:.0f} с после "
            f"{gs._FIT_MAX_ROUNDS} раундов сокращения сценария"
        )
    return clips
