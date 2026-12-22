# -*- coding: utf-8 -*-
import contextlib
import io
import json
import os
import shutil
import unittest
import uuid
import wave
from pathlib import Path
from unittest.mock import patch

try:  # moviepy тянется через gs_utils только для видео; в тестах он не нужен
    import moviepy  # noqa: F401
except ImportError:
    import sys
    import types
    _mp = types.ModuleType("moviepy")
    _ed = types.ModuleType("moviepy.editor")
    _ed.VideoFileClip = object
    _ed.AudioFileClip = object
    _mp.editor = _ed
    sys.modules.setdefault("moviepy", _mp)
    sys.modules.setdefault("moviepy.editor", _ed)

from shorts_bot.content import gs_tts


def _write_wav(path, seconds=0.1, rate=8000):
    n = int(seconds * rate)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * n)


class TestTtsCache(unittest.TestCase):
    def setUp(self):
        tests_dir = Path(os.path.dirname(os.path.abspath(__file__)))
        tag = f"{os.getpid()}-{uuid.uuid4().hex}"
        self.work = tests_dir / f".tts-test-{tag}"
        self.work.mkdir()
        self.cache_dir = self.work / "cache"
        self.addCleanup(shutil.rmtree, self.work, True)
        self.env = patch.dict(os.environ, {
            "TTS_CACHE": "1",
            "TTS_CACHE_DIR": str(self.cache_dir),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.synth_calls = []

    def _fake_synth_factory(self):
        def fake(backend, text, path, timing_path, lang):
            self.synth_calls.append(text)
            _write_wav(path, seconds=0.05 + 0.01 * len(self.synth_calls))
            if timing_path:
                Path(timing_path).write_text(json.dumps({
                    "raw": [{"text": text, "pause": 0}],
                    "real_dur": 0.06,
                }, ensure_ascii=False), encoding="utf-8")
            return [{"text": text, "pause": 0}]
        return fake

    def _call(self, out_name="out", timing=True):
        out_wav = self.work / f"{out_name}.wav"
        out_timing = self.work / f"{out_name}.json" if timing else None
        with patch.object(gs_tts, "_tts_synthesize",
                          side_effect=self._fake_synth_factory()):
            raw = gs_tts._tts_cached("yandex", "Привет", str(out_wav),
                                     str(out_timing) if out_timing else None,
                                     "ru")
        return raw, out_wav, out_timing

    def test_miss_then_hit_reuses_cache(self):
        with contextlib.redirect_stdout(io.StringIO()):
            raw1, wav1, timing1 = self._call("a")
            self.assertEqual(len(self.synth_calls), 1)
            self.assertTrue(wav1.exists() and timing1.exists())
            raw2, wav2, timing2 = self._call("b")
        self.assertEqual(len(self.synth_calls), 1)  # хит — синтеза не было
        self.assertEqual(raw1[0]["text"], "Привет")
        self.assertEqual(raw2[0]["text"], "Привет")
        self.assertTrue(wav2.exists() and timing2.exists())
        self.assertEqual(wav1.read_bytes(), wav2.read_bytes())
        names = sorted(p.name for p in self.cache_dir.iterdir())
        self.assertEqual(len(names), 2)
        self.assertTrue(names[0].endswith(".json"))
        self.assertTrue(names[1].endswith(".wav"))
        data = json.loads(timing2.read_text(encoding="utf-8"))
        self.assertIn("_cache", data)
        self.assertEqual(data["_cache"]["wav_size"],
                         wav2.stat().st_size)

    def test_corrupted_wav_triggers_resynthesis_and_repairs(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self._call("a")
        cached_wav = next(self.cache_dir.glob("*.wav"))
        cached_wav.write_bytes(b"not a wav at all" * 4)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            raw, wav, timing = self._call("b")
        self.assertEqual(len(self.synth_calls), 2)
        self.assertIn("повреждён", out.getvalue())
        self.assertTrue(gs_tts._tts_cache_validate(
            str(next(self.cache_dir.glob("*.wav"))),
            str(next(self.cache_dir.glob("*.json")))))
        self.assertTrue(wav.exists())

    def test_meta_size_mismatch_rejected(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self._call("a")
        cached_json = next(self.cache_dir.glob("*.json"))
        data = json.loads(cached_json.read_text(encoding="utf-8"))
        data["_cache"]["wav_size"] += 1
        cached_json.write_text(json.dumps(data, ensure_ascii=False),
                               encoding="utf-8")
        self.assertFalse(gs_tts._tts_cache_validate(
            str(next(self.cache_dir.glob("*.wav"))), str(cached_json)))
        with contextlib.redirect_stdout(io.StringIO()):
            self._call("b")
        self.assertEqual(len(self.synth_calls), 2)

    def test_bad_json_pair_rejected(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self._call("a")
        cached_json = next(self.cache_dir.glob("*.json"))
        cached_json.write_text("{broken", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            self._call("b")
        self.assertEqual(len(self.synth_calls), 2)

    def test_store_failure_leaves_no_partial_cache(self):
        with contextlib.redirect_stdout(io.StringIO()):
            with patch.object(gs_tts.os, "replace",
                              side_effect=OSError("disk full")):
                raw, wav, timing = self._call("a")
        # сам синтез и выдача результата не пострадали
        self.assertTrue(wav.exists())
        self.assertEqual(raw[0]["text"], "Привет")
        # в кэше не осталось ни пары, ни временных файлов
        self.assertEqual(list(self.cache_dir.iterdir()), [])

    def test_tts_cache_disabled_always_synthesizes(self):
        with patch.dict(os.environ, {"TTS_CACHE": "0"}):
            with contextlib.redirect_stdout(io.StringIO()):
                self._call("a")
                self._call("b")
        self.assertEqual(len(self.synth_calls), 2)
        self.assertFalse(self.cache_dir.exists())

    def test_hit_without_timing_path(self):
        with contextlib.redirect_stdout(io.StringIO()):
            raw1, wav1, _ = self._call("a", timing=False)
            raw2, wav2, _ = self._call("b", timing=False)
        self.assertEqual(len(self.synth_calls), 1)
        self.assertEqual(raw1, [{"text": "Привет", "pause": 0}])
        self.assertEqual(raw2, raw1)
        self.assertTrue(wav2.exists())

    def test_validate_rejects_missing_and_empty(self):
        self.assertFalse(gs_tts._tts_cache_validate(
            str(self.work / "nope.wav"), str(self.work / "nope.json")))
        empty = self.work / "empty.wav"
        empty.write_bytes(b"")
        j = self.work / "empty.json"
        j.write_text('{"raw": []}', encoding="utf-8")
        self.assertFalse(gs_tts._tts_cache_validate(str(empty), str(j)))

    def test_cache_stats_counts_miss_and_hit(self):
        from shorts_bot.infra import gs_cache
        gs_cache.reset_cache_stats()
        self.addCleanup(gs_cache.reset_cache_stats)
        with contextlib.redirect_stdout(io.StringIO()):
            self._call("s1")
            self.assertEqual(gs_cache.get_cache_stats()["tts"],
                             {"hits": 0, "misses": 1})
            self._call("s2")
            self.assertEqual(gs_cache.get_cache_stats()["tts"],
                             {"hits": 1, "misses": 1})
        stats = gs_cache.get_cache_stats()
        self.assertEqual(stats["hits"], 1)
        self.assertEqual(stats["misses"], 1)
        self.assertEqual(stats["images"], {"hits": 0, "misses": 0})

    def test_cache_disabled_does_not_count(self):
        from shorts_bot.infra import gs_cache
        gs_cache.reset_cache_stats()
        self.addCleanup(gs_cache.reset_cache_stats)
        with patch.dict(os.environ, {"TTS_CACHE": "0"}):
            with contextlib.redirect_stdout(io.StringIO()):
                self._call("off1")
        self.assertEqual(gs_cache.get_cache_stats()["tts"],
                         {"hits": 0, "misses": 0})


class TestTtsSpeed(unittest.TestCase):
    """Адаптивный бюджет: сглаженная скорость речи (слов/с)."""

    def setUp(self):
        tests_dir = Path(os.path.dirname(os.path.abspath(__file__)))
        tag = f"{os.getpid()}-{uuid.uuid4().hex}"
        self.work = tests_dir / f".tts-speed-test-{tag}"
        self.work.mkdir()
        self.cache_dir = self.work / "cache"
        self.addCleanup(shutil.rmtree, self.work, True)
        self.env = patch.dict(os.environ, {
            "TTS_CACHE_DIR": str(self.cache_dir),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        for k in ("TTS_SPEED_FILE", "TTS_SPEED_DEFAULT",
                  "TTS_SPEED_MIN", "TTS_SPEED_MAX"):
            os.environ.pop(k, None)

    def _file(self):
        return self.cache_dir / gs_tts.TTS_SPEED_FILE

    def test_no_data_returns_default(self):
        self.assertFalse(self._file().exists())
        self.assertAlmostEqual(gs_tts.tts_words_per_sec("ru"),
                               gs_tts.TTS_SPEED_DEFAULT)
        self.assertAlmostEqual(gs_tts.tts_words_per_sec("en"),
                               gs_tts.TTS_SPEED_DEFAULT)

    def test_record_then_read(self):
        new = gs_tts.record_tts_speed(18, 10.0, "ru")  # 1.8 слов/с
        self.assertAlmostEqual(new, 1.8, places=4)
        self.assertTrue(self._file().exists())
        self.assertAlmostEqual(gs_tts.tts_words_per_sec("ru"), 1.8, places=3)
        # другой язык не затронут
        self.assertAlmostEqual(gs_tts.tts_words_per_sec("en"),
                               gs_tts.TTS_SPEED_DEFAULT)

    def test_ema_smoothing(self):
        gs_tts.record_tts_speed(18, 10.0, "ru")       # старт 1.8
        # 20 слов / 8 с = 2.5 → кламп 2.4; EMA(0.3): 0.7*1.8 + 0.3*2.4 = 1.98
        new = gs_tts.record_tts_speed(20, 8.0, "ru")
        self.assertAlmostEqual(new, 1.98, places=3)
        self.assertAlmostEqual(gs_tts.tts_words_per_sec("ru"), 1.98, places=3)
        data = json.loads(self._file().read_text(encoding="utf-8"))
        self.assertEqual(data["langs"]["ru"]["samples"], 2)

    def test_clamped_low(self):
        new = gs_tts.record_tts_speed(6, 10.0, "ru")  # 0.6 → min 1.4
        self.assertAlmostEqual(new, gs_tts.TTS_SPEED_MIN, places=4)
        self.assertAlmostEqual(gs_tts.tts_words_per_sec("ru"),
                               gs_tts.TTS_SPEED_MIN, places=3)

    def test_clamped_high(self):
        new = gs_tts.record_tts_speed(50, 10.0, "ru")  # 5.0 → max 2.4
        self.assertAlmostEqual(new, gs_tts.TTS_SPEED_MAX, places=4)
        self.assertAlmostEqual(gs_tts.tts_words_per_sec("ru"),
                               gs_tts.TTS_SPEED_MAX, places=3)

    def test_bounds_override_via_env(self):
        with patch.dict(os.environ, {"TTS_SPEED_MIN": "1.0",
                                     "TTS_SPEED_MAX": "2.0"}):
            new = gs_tts.record_tts_speed(50, 10.0, "ru")
            self.assertAlmostEqual(new, 2.0, places=4)
            self.assertAlmostEqual(gs_tts.tts_words_per_sec("ru"), 2.0, places=3)

    def test_tiny_samples_ignored(self):
        self.assertIsNone(gs_tts.record_tts_speed(2, 5.0, "ru"))
        self.assertIsNone(gs_tts.record_tts_speed(10, 0.2, "ru"))
        self.assertIsNone(gs_tts.record_tts_speed("abc", 3.0, "ru"))
        self.assertFalse(self._file().exists())
        self.assertAlmostEqual(gs_tts.tts_words_per_sec("ru"),
                               gs_tts.TTS_SPEED_DEFAULT)

    def test_corrupt_file_falls_back_to_default(self):
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._file().write_text("{не json", encoding="utf-8")
        self.assertAlmostEqual(gs_tts.tts_words_per_sec("ru"),
                               gs_tts.TTS_SPEED_DEFAULT)
        # запись чинит файл
        gs_tts.record_tts_speed(18, 10.0, "ru")
        self.assertAlmostEqual(gs_tts.tts_words_per_sec("ru"), 1.8, places=3)

    def test_file_value_clamped_on_read(self):
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._file().write_text(json.dumps(
            {"langs": {"ru": {"words_per_sec": 9.9}}}), encoding="utf-8")
        self.assertAlmostEqual(gs_tts.tts_words_per_sec("ru"),
                               gs_tts.TTS_SPEED_MAX, places=3)
        self._file().write_text(json.dumps(
            {"langs": {"ru": {"words_per_sec": 0.1}}}), encoding="utf-8")
        self.assertAlmostEqual(gs_tts.tts_words_per_sec("ru"),
                               gs_tts.TTS_SPEED_MIN, places=3)


if __name__ == "__main__":
    unittest.main()
