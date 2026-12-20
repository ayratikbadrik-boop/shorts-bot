# -*- coding: utf-8 -*-
"""Интеграция контент-QA (gs_qa) в прогон: стадия qa, gate, run_summary["qa"]."""
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tests._stubs import install_moviepy_stub  # noqa: E402
install_moviepy_stub()

import generate_short  # noqa: E402
import gs_qa  # noqa: E402
import gs_run_summary  # noqa: E402


def _report(ok=True, issues=None):
    return {"ok": ok, "issues": issues or [], "metrics": {}}


def _timing(path, raw=(1.0, 1.0), lines=("а", "б"), pause=0.2):
    data = {"raw": list(raw), "lines": list(lines), "pause": pause,
            "tease_after": 0, "tease_dur": 0.0}
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)


def _st(tmp_ru, tmp_en=None, clips=None, clips_en=None, **kw):
    base = dict(
        run_id="r1", video_ru="short_ru.mp4", tmp_ru=tmp_ru, tmp_en=tmp_en,
        clips=clips or [], clips_en=clips_en or [],
        title_ru="Заголовок обложки", yt_title="EN cover title", yt_lang="ru",
        qa={},
    )
    base.update(kw)
    return SimpleNamespace(**base)


class TestStageQa(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.rd = pathlib.Path(self._td.name)
        (self.rd / "short_ru.mp4").write_bytes(b"x")
        self._p = mock.patch.object(generate_short, "run_dir", return_value=self.rd)
        self._p.start()
        self.addCleanup(self._p.stop)
        env = mock.patch.dict(os.environ, {"QA_ENABLED": "on", "QA_GATE": "on"},
                              clear=False)
        env.start()
        self.addCleanup(env.stop)

    def _call(self, st, side_effect=None):
        rv = mock.Mock(return_value=_report(), side_effect=side_effect)
        with mock.patch.object(gs_qa, "run_video_qa", rv), \
                redirect_stdout(io.StringIO()):
            generate_short._stage_qa(st)
        return rv

    def test_disabled_skips(self):
        with mock.patch.dict(os.environ, {"QA_ENABLED": "off"}):
            rv = self._call(_st(str(self.rd)))
        self.assertEqual(rv.call_count, 0)
        self.assertEqual(rv.call_args_list, [])

    def test_disabled_result_shape(self):
        st = _st(str(self.rd))
        with mock.patch.dict(os.environ, {"QA_ENABLED": "off"}):
            self._call(st)
        self.assertEqual(st.qa["enabled"], False)
        self.assertEqual(st.qa["ok"], True)
        self.assertEqual(st.qa["reports"], {})
        self.assertFalse((self.rd / "qa_ru.json").exists())

    def test_ok_report_ru_only(self):
        st = _st(str(self.rd), clips=[SimpleNamespace(duration=2.4)])
        _timing(os.path.join(str(self.rd), "cap_t1.json"))
        rv = self._call(st)
        self.assertEqual(rv.call_count, 1)
        args, kwargs = rv.call_args
        self.assertEqual(args[0], str(self.rd / "short_ru.mp4"))
        self.assertEqual(kwargs["cover_text"], "Заголовок обложки")
        caps = kwargs["captions"]
        self.assertEqual(len(caps), 2)
        self.assertEqual(caps[0]["start"], 0.0)
        self.assertAlmostEqual(caps[1]["start"] + caps[1]["dur"], 2.4, places=3)
        self.assertTrue(st.qa["ok"])
        self.assertEqual(set(st.qa["reports"]), {"ru"})
        self.assertTrue((self.rd / "qa_ru.json").exists())
        self.assertFalse((self.rd / "qa_en.json").exists())

    def test_gate_raises_on_error(self):
        err = [{"severity": "error", "code": "silence_detected",
                "message": "Тишина 2.0 с"}]
        st = _st(str(self.rd))
        with self.assertRaises(RuntimeError) as cm:
            self._call(st, side_effect=[_report(False, err)])
        self.assertIn("Тишина 2.0 с", str(cm.exception))
        self.assertIn("публикация остановлена", str(cm.exception))
        self.assertFalse(st.qa["ok"])
        self.assertFalse(st.qa["reports"]["ru"]["ok"])

    def test_gate_off_no_raise(self):
        err = [{"severity": "error", "code": "silence_detected",
                "message": "Тишина 2.0 с"}]
        st = _st(str(self.rd))
        with mock.patch.dict(os.environ, {"QA_GATE": "off"}):
            self._call(st, side_effect=[_report(False, err)])
        self.assertFalse(st.qa["ok"])
        self.assertEqual(st.qa["gate"], False)

    def test_en_checked_when_built(self):
        (self.rd / "short_en.mp4").write_bytes(b"x")
        timing_ru = self.rd / "tru"
        timing_en = self.rd / "ten"
        timing_ru.mkdir()
        timing_en.mkdir()
        _timing(str(timing_ru / "cap_t1.json"))
        _timing(str(timing_en / "cap_t1.json"))
        st = _st(str(timing_ru), tmp_en=str(timing_en),
                 clips=[SimpleNamespace(duration=2.4)],
                 clips_en=[SimpleNamespace(duration=2.4)], yt_lang="en")
        rv = self._call(st, side_effect=[_report(), _report()])
        self.assertEqual(rv.call_count, 2)
        self.assertEqual(rv.call_args_list[1].args[0],
                         str(self.rd / "short_en.mp4"))
        self.assertEqual(rv.call_args_list[1].kwargs["cover_text"],
                         "EN cover title")
        self.assertEqual(set(st.qa["reports"]), {"ru", "en"})
        self.assertTrue((self.rd / "qa_en.json").exists())
        self.assertTrue(st.qa["ok"])

    def test_en_present_gate_raises_if_en_broken(self):
        (self.rd / "short_en.mp4").write_bytes(b"x")
        err = [{"severity": "error", "code": "black_frames",
                "message": "Чёрные кадры"}]
        st = _st(str(self.rd), tmp_en=str(self.rd),
                 clips_en=[SimpleNamespace(duration=2.4)])
        with self.assertRaises(RuntimeError) as cm:
            self._call(st, side_effect=[_report(), _report(False, err)])
        self.assertIn("en:", str(cm.exception))

    def test_ru_falls_back_to_video_ru_if_not_in_run_dir(self):
        (self.rd / "short_ru.mp4").unlink()
        st = _st(str(self.rd), video_ru="fallback_ru.mp4")
        rv = self._call(st)
        self.assertEqual(rv.call_args.args[0], "fallback_ru.mp4")


class TestQaCaptions(unittest.TestCase):
    def test_offsets_and_scaling(self):
        with tempfile.TemporaryDirectory() as td:
            _timing(os.path.join(td, "cap_t1.json"))
            _timing(os.path.join(td, "cap_t2.json"))
            caps = generate_short._qa_captions(
                td, [SimpleNamespace(duration=2.4),
                     SimpleNamespace(duration=1.2)], 2)
        self.assertEqual(len(caps), 4)
        self.assertEqual(caps[0]["start"], 0.0)
        self.assertAlmostEqual(caps[1]["start"], 1.3091, places=3)
        # Вторая сцена начинается раньше суммы длительностей на кроссфейд XF=0.25
        self.assertEqual(caps[2]["start"], 2.15)
        self.assertAlmostEqual(caps[3]["start"], 2.8045, places=3)
        self.assertAlmostEqual(caps[3]["start"] + caps[3]["dur"], 3.35,
                               places=3)
        self.assertEqual([c["text"] for c in caps], ["а", "б", "а", "б"])

    def test_captions_fit_render_timeline_with_crossfades(self):
        # Регрессия прогона #152: сумма сцен 42.2 с, а тайм-линия рендера
        # с кроссфейдами 40.95 с — субтитры должны кончаться в её пределах.
        durs = [6.0, 8.6, 7.2, 7.4, 7.1, 5.9]
        with tempfile.TemporaryDirectory() as td:
            for i in range(1, len(durs) + 1):
                _timing(os.path.join(td, f"cap_t{i}.json"))
            caps = generate_short._qa_captions(
                td, [SimpleNamespace(duration=d) for d in durs], len(durs))
        self.assertIsNotNone(caps)
        import gs_render
        base = gs_render.base_timeline_seconds(durs)
        self.assertAlmostEqual(base, 40.95, places=3)
        self.assertAlmostEqual(caps[10]["start"], 35.05, places=3)
        self.assertLessEqual(max(c["start"] + c["dur"] for c in caps), base + 1e-6)
        self.assertAlmostEqual(caps[-1]["start"] + caps[-1]["dur"], base, places=3)

    def test_missing_timings_is_none(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertIsNone(generate_short._qa_captions(
                td, [SimpleNamespace(duration=1.0)], 1))
        self.assertIsNone(generate_short._qa_captions(
            "", [SimpleNamespace(duration=1.0)], 1))

    def test_clip_without_duration_is_skipped_with_offset(self):
        with tempfile.TemporaryDirectory() as td:
            _timing(os.path.join(td, "cap_t2.json"))
            caps = generate_short._qa_captions(
                td, [SimpleNamespace(duration=1.0), SimpleNamespace()], 2)
        self.assertIsNone(caps)


class TestRunSummaryQa(unittest.TestCase):
    def _st(self, qa):
        return SimpleNamespace(
            run_id="r1", topic="Тема", started_at="", started_mono=0.0,
            current_stage="publish", stage_started=0.0, stage_timings={},
            stage_retries={}, video_duration_sec=12.0, clips=[],
            publication_results={}, manual_publications=[],
            ambiguous_publications=[], failures=[], error=None, timings={},
            stage_perf_started=0.0, qa=qa,
        )

    def test_build_summary_carries_qa(self):
        qa = {"ok": True, "enabled": True, "gate": True,
              "reports": {"ru": _report()}}
        with mock.patch.object(gs_run_summary, "_platform_summary",
                               return_value=[]):
            s = gs_run_summary._build_run_summary(
                self._st(qa), status="ok", exit_code=0)
        self.assertEqual(s["qa"], qa)

    def test_build_summary_without_qa_attr_is_empty(self):
        st = self._st(None)
        del st.qa
        with mock.patch.object(gs_run_summary, "_platform_summary",
                               return_value=[]):
            s = gs_run_summary._build_run_summary(
                st, status="ok", exit_code=0)
        self.assertEqual(s["qa"], {})

    def test_early_exit_has_empty_qa(self):
        with mock.patch("generate_short._utc_iso", return_value="T"):
            s = gs_run_summary._early_exit_summary(
                "r1", "Тема", status="failed", exit_code=1, stage="script",
                started_at="", started_mono=0.0)
        self.assertEqual(s["qa"], {})


class TestDefaultLufsTarget(unittest.TestCase):
    def test_default_target_matches_render_loudnorm(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("QA_LUFS_TARGET", None)
            self.assertEqual(gs_qa.DEFAULT_LUFS_TARGET, -14.0)
            th = gs_qa._load_thresholds()
        self.assertEqual(th["lufs_target"], -14.0)


if __name__ == "__main__":
    unittest.main()
