# -*- coding: utf-8 -*-
"""run_summary.json: трекинг времени стадий (timings) и кэш-хитов (cache)."""
import json
import os
import sys
import time
import unittest
from types import SimpleNamespace
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tests._stubs import install_moviepy_stub  # noqa: E402
install_moviepy_stub()

from shorts_bot.infra import gs_cache  # noqa: E402
from shorts_bot.infra import gs_run_summary  # noqa: E402


def _st(**kw):
    base = dict(
        run_id="r1",
        topic="Тема",
        started_at="",
        started_mono=time.time() - 3.0,
        current_stage="images",
        stage_started=time.time() - 1.0,
        stage_timings={"script": 0.5},
        stage_retries={},
        video_duration_sec=12.0,
        clips=[],
        publication_results={},
        manual_publications=[],
        ambiguous_publications=[],
        failures=[],
        error=None,
        timings={},
        stage_perf_started=0.0,
    )
    base.update(kw)
    return SimpleNamespace(**base)


class TestRunSummaryTimingsCache(unittest.TestCase):
    def setUp(self):
        gs_cache.reset_cache_stats()
        self.addCleanup(gs_cache.reset_cache_stats)

    def test_build_summary_has_timings_and_cache(self):
        gs_cache.record_cache_hit("tts")
        gs_cache.record_cache_hit("tts")
        gs_cache.record_cache_miss("tts")
        gs_cache.record_cache_hit("images")
        gs_cache.record_cache_miss("images")
        gs_cache.record_cache_miss("images")
        gs_cache.record_cache_miss("images")
        st = _st(
            timings={"script": 1.23456, "tts": 2.0},
            current_stage="images",
            stage_perf_started=time.perf_counter() - 0.5,
        )
        with mock.patch.object(gs_run_summary, "_platform_summary",
                               return_value=[]):
            s = gs_run_summary._build_run_summary(st, status="ok",
                                                  exit_code=0)
        self.assertEqual(s["timings"]["script"], 1.235)
        self.assertEqual(s["timings"]["tts"], 2.0)
        self.assertIn("images", s["timings"])
        self.assertGreaterEqual(s["timings"]["images"], 0.4)
        self.assertEqual(s["cache"], {
            "tts": {"hits": 2, "misses": 1},
            "images": {"hits": 1, "misses": 3},
            "hits": 3,
            "misses": 4,
        })
        # старые ключи на месте
        for key in ("stage_durations_sec", "retries", "duration_sec",
                    "video_duration_sec", "platforms", "failures"):
            self.assertIn(key, s)
        self.assertEqual(s["retries"], {})
        self.assertIn("script", s["stage_durations_sec"])
        json.dumps(s)  # сериализуемо

    def test_build_summary_defaults_when_no_data(self):
        st = _st(current_stage="script", stage_started=0.0,
                 stage_timings={}, timings={}, stage_perf_started=0.0)
        with mock.patch.object(gs_run_summary, "_platform_summary",
                               return_value=[]):
            s = gs_run_summary._build_run_summary(st, status="error",
                                                  exit_code=1,
                                                  error="boom")
        self.assertEqual(s["timings"], {})
        self.assertEqual(s["cache"], {
            "tts": {"hits": 0, "misses": 0},
            "images": {"hits": 0, "misses": 0},
            "hits": 0,
            "misses": 0,
        })
        self.assertEqual(s["error"], "boom")

    def test_early_exit_summary_has_fields(self):
        s = gs_run_summary._early_exit_summary(
            "r1", "Тема", status="error", exit_code=1, stage="script",
            started_at="", started_mono=time.time() - 2.0,
            error="boom", retries={"script": 1}, timings={"script": 0.5},
        )
        self.assertEqual(s["timings"], {"script": 0.5})
        self.assertEqual(s["cache"]["hits"], 0)
        self.assertEqual(s["cache"]["misses"], 0)
        self.assertEqual(s["cache"]["tts"], {"hits": 0, "misses": 0})
        self.assertEqual(s["cache"]["images"], {"hits": 0, "misses": 0})
        self.assertEqual(s["retries"], {"script": 1})
        self.assertEqual(s["stage_durations_sec"], {})
        json.dumps(s)

    def test_early_exit_summary_without_timings(self):
        s = gs_run_summary._early_exit_summary(
            "r1", "Тема", status="error", exit_code=1, stage="publish",
            started_at="", started_mono=0.0,
        )
        self.assertEqual(s["timings"], {})
        self.assertIn("cache", s)
        self.assertEqual(s["duration_sec"], None)

    def test_early_exit_summary_reflects_cache_hits(self):
        gs_cache.record_cache_hit("tts")
        gs_cache.record_cache_miss("images")
        s = gs_run_summary._early_exit_summary(
            "r1", "Тема", status="error", exit_code=1, stage="tts",
            started_at="", started_mono=0.0,
        )
        self.assertEqual(s["cache"], {
            "tts": {"hits": 1, "misses": 0},
            "images": {"hits": 0, "misses": 1},
            "hits": 1,
            "misses": 1,
        })

    def test_timings_summary_raw_and_bad_values(self):
        out = gs_run_summary._timings_summary(None, raw={"a": 1.23456})
        self.assertEqual(out, {"a": 1.235})
        # нечисловое значение → пустой словарь, без исключения
        self.assertEqual(
            gs_run_summary._timings_summary(None, raw={"a": "bad"}), {})
        self.assertEqual(gs_run_summary._timings_summary(
            SimpleNamespace(timings=None, current_stage="",
                            stage_perf_started=0.0)), {})

    def test_cache_summary_zero_on_error(self):
        with mock.patch.object(gs_cache, "get_cache_stats",
                               side_effect=RuntimeError("x")):
            out = gs_run_summary._cache_summary()
        self.assertEqual(out["hits"], 0)
        self.assertEqual(out["misses"], 0)
        self.assertEqual(out["tts"], {"hits": 0, "misses": 0})


if __name__ == "__main__":
    unittest.main()
