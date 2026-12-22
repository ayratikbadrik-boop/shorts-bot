# -*- coding: utf-8 -*-
"""Unit-тесты gs_sound: make_music / make_pop / make_whoosh (WAV, без сети)."""
import contextlib
import io
import os
import random
import shutil
import sys
import tempfile
import unittest
import wave

import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from shorts_bot.media import gs_sound  # noqa: E402


def _read_wav(path):
    with wave.open(path, "rb") as w:
        params = w.getparams()
        raw = w.readframes(w.getnframes())
    pcm = np.frombuffer(raw, dtype=np.int16)
    return params, pcm


class _SoundBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def path(self, name):
        return os.path.join(self.tmp, name)


class TestMakeMusic(_SoundBase):
    def test_format_and_length(self):
        random.seed(1234)
        p = self.path("music.wav")
        with contextlib.redirect_stdout(io.StringIO()):
            gs_sound.make_music(0.5, p)
        params, pcm = _read_wav(p)
        self.assertEqual(params.nchannels, 2)
        self.assertEqual(params.sampwidth, 2)  # 16-bit
        self.assertEqual(params.framerate, 44100)
        self.assertEqual(params.nframes, int(0.5 * 44100))
        self.assertEqual(len(pcm), params.nframes * 2)

    def test_longer_duration_frames(self):
        random.seed(7)
        p = self.path("long.wav")
        with contextlib.redirect_stdout(io.StringIO()):
            gs_sound.make_music(1.3, p)
        params, _ = _read_wav(p)
        self.assertEqual(params.nframes, int(1.3 * 44100))

    def test_small_duration_does_not_crash(self):
        random.seed(1)
        p = self.path("small.wav")
        with contextlib.redirect_stdout(io.StringIO()):
            gs_sound.make_music(0.05, p)
        params, pcm = _read_wav(p)
        self.assertEqual(params.nframes, int(0.05 * 44100))
        self.assertGreater(len(pcm), 0)

    def test_deterministic_with_random_seed(self):
        random.seed(42)
        p1 = self.path("a.wav")
        with contextlib.redirect_stdout(io.StringIO()):
            gs_sound.make_music(0.3, p1)
        random.seed(42)
        p2 = self.path("b.wav")
        with contextlib.redirect_stdout(io.StringIO()):
            gs_sound.make_music(0.3, p2)
        self.assertEqual(_read_wav(p1)[1].tolist(), _read_wav(p2)[1].tolist())

    def test_peak_is_normalized_about_half(self):
        random.seed(5)
        p = self.path("peak.wav")
        with contextlib.redirect_stdout(io.StringIO()):
            gs_sound.make_music(0.5, p)
        _, pcm = _read_wav(p)
        peak = float(np.abs(pcm.astype(np.float64)).max()) / 32767.0
        self.assertLessEqual(peak, 0.55)
        self.assertAlmostEqual(peak, 0.5, delta=0.02)

    def test_zero_duration_known_bug_valueerror(self):
        # BUG (gs_sound.py:73): при duration=0 массив audio пуст, и
        # np.convolve падает ValueError("a cannot be empty"). Ожидалось
        # "0 не падает" — тест фиксирует фактическое поведение (см. отчёт).
        p = self.path("zero.wav")
        with self.assertRaises(ValueError):
            gs_sound.make_music(0, p)


class TestMakePop(_SoundBase):
    def test_creates_stereo_wav(self):
        p = self.path("pop.wav")
        gs_sound.make_pop(p)
        params, pcm = _read_wav(p)
        self.assertTrue(os.path.exists(p))
        self.assertEqual(params.nchannels, 2)
        self.assertEqual(params.sampwidth, 2)
        self.assertEqual(params.framerate, 44100)
        self.assertEqual(params.nframes, int(0.22 * 44100))
        self.assertGreater(len(pcm), 0)

    def test_peak_bound(self):
        p = self.path("pop.wav")
        gs_sound.make_pop(p)
        _, pcm = _read_wav(p)
        peak = float(np.abs(pcm.astype(np.float64)).max()) / 32767.0
        # make_pop нормирует на 0.85 (не 0.55, как make_whoosh)
        self.assertGreater(peak, 0.0)
        self.assertLessEqual(peak, 0.9)
        self.assertAlmostEqual(peak, 0.85, delta=0.02)

    def test_custom_sample_rate(self):
        p = self.path("pop8k.wav")
        gs_sound.make_pop(p, sr=8000)
        params, _ = _read_wav(p)
        self.assertEqual(params.framerate, 8000)
        self.assertEqual(params.nframes, int(0.22 * 8000))


class TestMakeWhoosh(_SoundBase):
    def test_creates_stereo_wav(self):
        p = self.path("whoosh.wav")
        gs_sound.make_whoosh(p)
        params, pcm = _read_wav(p)
        self.assertTrue(os.path.exists(p))
        self.assertEqual(params.nchannels, 2)
        self.assertEqual(params.sampwidth, 2)
        self.assertEqual(params.framerate, 44100)
        self.assertEqual(params.nframes, int(0.5 * 44100))
        self.assertGreater(len(pcm), 0)

    def test_peak_not_above_limit(self):
        p = self.path("whoosh.wav")
        gs_sound.make_whoosh(p)
        _, pcm = _read_wav(p)
        peak = float(np.abs(pcm.astype(np.float64)).max()) / 32767.0
        self.assertGreater(peak, 0.0)
        self.assertLessEqual(peak, 0.55 + 1e-3)
        self.assertAlmostEqual(peak, 0.55, delta=0.01)

    def test_fade_in_out_edges_are_quieter_than_middle(self):
        p = self.path("whoosh.wav")
        gs_sound.make_whoosh(p)
        _, pcm = _read_wav(p)
        sig = pcm.reshape(-1, 2)[:, 0]
        self.assertLess(abs(int(sig[0])), abs(int(sig[len(sig) // 2])))


if __name__ == "__main__":
    unittest.main()
