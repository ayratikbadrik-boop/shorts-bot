# -*- coding: utf-8 -*-
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tests._stubs import install_moviepy_stub  # noqa: E402
install_moviepy_stub()

from shorts_bot import pipeline as generate_short  # noqa: E402
from shorts_bot.media.gs_render import XF, base_timeline_seconds  # noqa: E402


class _Clip:
    def __init__(self, duration):
        self.duration = duration
        self.closed = 0

    def close(self):
        self.closed += 1


class TestBaseTimeline(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(base_timeline_seconds([]), 0.0)

    def test_overlap_formula(self):
        # 3 сцены по 10 с: 30 с минус 2 кроссфейда по дефолтному XF.
        expected = 30.0 - XF * 2
        self.assertAlmostEqual(base_timeline_seconds([10.0, 10.0, 10.0]), expected)


class TestFitClipsDuration(unittest.TestCase):
    def _st(self):
        return SimpleNamespace(style="style", master="master")

    def test_under_limit_does_nothing(self):
        clips = [_Clip(5.0) for _ in range(6)]
        scenes = [{"text": "Слова " * 10} for _ in range(6)]
        with mock.patch.object(generate_short, "make_clip") as mk:
            out = generate_short._fit_clips_duration(self._st(), clips, scenes, "/tmp")
        self.assertIs(out, clips)
        mk.assert_not_called()

    def test_fake_clips_without_duration_are_skipped(self):
        class Fake:
            pass

        clips = [Fake() for _ in range(6)]
        scenes = [{"text": "Слова " * 10} for _ in range(6)]
        with mock.patch.object(generate_short, "make_clip") as mk:
            generate_short._fit_clips_duration(self._st(), clips, scenes, "/tmp")
        mk.assert_not_called()

    def test_overflow_shortens_and_rebuilds_longest_scene(self):
        clips = [_Clip(11.0), _Clip(11.0), _Clip(11.0), _Clip(11.0), _Clip(11.0), _Clip(11.0)]
        old_first = clips[0]
        scenes = [{"text": "Один два три четыре пять шесть семь восемь девять десять"} for _ in range(6)]
        rebuilt = _Clip(4.0)
        with mock.patch.object(generate_short, "MAX_TOTAL_SEC", 58), \
                mock.patch.object(generate_short, "_fit_scene_text", return_value="Один два три"), \
                mock.patch.object(generate_short, "make_clip", return_value=rebuilt) as mk:
            out = generate_short._fit_clips_duration(self._st(), clips, scenes, "/tmp")
        mk.assert_called_once()
        self.assertEqual(mk.call_args.args[1], 0)
        self.assertEqual(scenes[0]["text"], "Один два три")
        self.assertEqual(out[0], rebuilt)
        self.assertEqual(old_first.closed, 1)
        self.assertLessEqual(base_timeline_seconds([c.duration for c in out]), 58)

    def test_impossible_shortening_raises_clear_error(self):
        clips = [_Clip(11.0) for _ in range(6)]
        scenes = [{"text": "Один два три четыре пять"} for _ in range(6)]
        with mock.patch.object(generate_short, "MAX_TOTAL_SEC", 58), \
                mock.patch.object(generate_short, "make_clip") as mk:
            with self.assertRaisesRegex(RuntimeError, "Хронометраж"):
                generate_short._fit_clips_duration(self._st(), clips, scenes, "/tmp")
        mk.assert_not_called()


if __name__ == "__main__":
    unittest.main()
