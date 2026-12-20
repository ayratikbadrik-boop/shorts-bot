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

import gs_tts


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


if __name__ == "__main__":
    unittest.main()
