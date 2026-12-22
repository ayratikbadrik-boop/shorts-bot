# -*- coding: utf-8 -*-
"""Тесты подгонки длительности клипов (_fit_clips_duration) и базового таймлайна."""

from types import SimpleNamespace
from unittest import mock

import pytest

from shorts_bot import pipeline as generate_short
from shorts_bot.media.gs_render import XF, base_timeline_seconds


class _Clip:
    def __init__(self, duration):
        self.duration = duration
        self.closed = 0

    def close(self):
        self.closed += 1


def _st():
    return SimpleNamespace(style="style", master="master")


def test_base_timeline_empty():
    assert base_timeline_seconds([]) == 0.0


def test_base_timeline_overlap_formula():
    # 3 сцены по 10 с: 30 с минус 2 кроссфейда по дефолтному XF.
    expected = 30.0 - XF * 2
    assert base_timeline_seconds([10.0, 10.0, 10.0]) == pytest.approx(expected)


def test_fit_under_limit_does_nothing():
    clips = [_Clip(5.0) for _ in range(6)]
    scenes = [{"text": "Слова " * 10} for _ in range(6)]
    with mock.patch.object(generate_short, "make_clip") as mk:
        out = generate_short._fit_clips_duration(_st(), clips, scenes, "/tmp")
    assert out is clips
    mk.assert_not_called()


def test_fit_fake_clips_without_duration_are_skipped():
    class Fake:
        pass

    clips = [Fake() for _ in range(6)]
    scenes = [{"text": "Слова " * 10} for _ in range(6)]
    with mock.patch.object(generate_short, "make_clip") as mk:
        generate_short._fit_clips_duration(_st(), clips, scenes, "/tmp")
    mk.assert_not_called()


def test_fit_overflow_shortens_and_rebuilds_longest_scene():
    clips = [_Clip(11.0) for _ in range(6)]
    old_first = clips[0]
    scenes = [{"text": "Один два три четыре пять шесть семь восемь девять десять"}
              for _ in range(6)]
    rebuilt = _Clip(4.0)
    with mock.patch.object(generate_short, "MAX_TOTAL_SEC", 58), \
            mock.patch.object(generate_short, "_fit_scene_text", return_value="Один два три"), \
            mock.patch.object(generate_short, "make_clip", return_value=rebuilt) as mk:
        out = generate_short._fit_clips_duration(_st(), clips, scenes, "/tmp")
    mk.assert_called_once()
    assert mk.call_args.args[1] == 0
    assert scenes[0]["text"] == "Один два три"
    assert out[0] == rebuilt
    assert old_first.closed == 1
    assert base_timeline_seconds([c.duration for c in out]) <= 58


def test_fit_impossible_shortening_raises_clear_error():
    clips = [_Clip(11.0) for _ in range(6)]
    scenes = [{"text": "Один два три четыре пять"} for _ in range(6)]
    with mock.patch.object(generate_short, "MAX_TOTAL_SEC", 58), \
            mock.patch.object(generate_short, "make_clip") as mk:
        with pytest.raises(RuntimeError, match="Хронометраж"):
            generate_short._fit_clips_duration(_st(), clips, scenes, "/tmp")
    mk.assert_not_called()
