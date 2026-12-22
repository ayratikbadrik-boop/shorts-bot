# -*- coding: utf-8 -*-
"""Тесты gs_qa без реального ffmpeg: subprocess мокается, вывод парсится."""
import json
import os
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from shorts_bot.qa import gs_qa  # noqa: E402

_FULL_STREAMS = [
    {"codec_type": "video", "codec_name": "h264"},
    {"codec_type": "audio", "codec_name": "aac"},
]
_VIDEO_ONLY_STREAMS = [{"codec_type": "video", "codec_name": "h264"}]

def _ebur(lufs="-16.0", lra="4.0", peak="-1.5"):
    return (
        "[Parsed_ebur128_0 @ 0000] Summary:\n\n"
        "Integrated loudness:\n"
        f"  I:         {lufs} LUFS\n"
        "  Threshold: -26.0 LUFS\n\n"
        "Loudness range:\n"
        f"  LRA:         {lra} LU\n\n"
        "True peak:\n"
        f"  Peak:       {peak} dBFS\n"
    )

def _clean_stderr(lufs="-16.0"):
    return _ebur(lufs=lufs)

def _make_run(ffmpeg_stderr="", *, duration=12.0, streams="full", ffmpeg_rc=0,
              ffprobe_exc=None, ffmpeg_exc=None, calls=None):
    """Фейковый subprocess.run: ffprobe отдаёт JSON, ffmpeg — заданный stderr."""
    def _run(args, **kwargs):
        if calls is not None:
            calls.append(list(args))
        exe = os.path.basename(str(args[0])).lower()
        if "ffprobe" in exe:
            if ffprobe_exc is not None:
                raise ffprobe_exc
            payload = {"format": {"duration": str(duration)}}
            if streams == "full":
                payload["streams"] = _FULL_STREAMS
            elif streams is not None:
                payload["streams"] = streams
            return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")
        if ffmpeg_exc is not None:
            raise ffmpeg_exc
        return SimpleNamespace(returncode=ffmpeg_rc, stdout="", stderr=ffmpeg_stderr)
    return _run

def _run_qa(stderr="", *, captions=None, cover_text=None, run_kwargs=None,
            qa_kwargs=None, env=None):
    run_kwargs = run_kwargs or {}
    qa_kwargs = qa_kwargs or {}
    with mock.patch.object(gs_qa.subprocess, "run",
                           side_effect=_make_run(stderr, **run_kwargs)):
        with mock.patch.dict(os.environ, env or {}, clear=False):
            return gs_qa.run_video_qa("video.mp4", captions=captions,
                                      cover_text=cover_text, **qa_kwargs)

def _codes(report):
    return [i["code"] for i in report["issues"]]

def _issue(report, code):
    for item in report["issues"]:
        if item["code"] == code:
            return item
    raise AssertionError(f"issue {code!r} not found in {_codes(report)}")

class TestParsers(unittest.TestCase):
    def test_parse_blackdetect(self):
        text = (
            "[blackdetect @ 0x1] black_start:0.5 black_end:1.2 black_duration:0.7\n"
            "[blackdetect @ 0x1] black_start:5 black_end:5.1 black_duration:0.1\n"
        )
        segs = gs_qa.parse_blackdetect(text, min_duration=0.4)
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0], {"start": 0.5, "end": 1.2, "duration": 0.7})

    def test_parse_silencedetect_closed(self):
        text = (
            "[silencedetect @ 0x1] silence_start: 3\n"
            "[silencedetect @ 0x1] silence_end: 5.25 | silence_duration: 2.25\n"
        )
        segs = gs_qa.parse_silencedetect(text, min_duration=1.5, duration_sec=12.0)
        self.assertEqual(segs, [{"start": 3.0, "end": 5.25, "duration": 2.25}])

    def test_parse_silencedetect_open_until_eof(self):
        text = "[silencedetect @ 0x1] silence_start: 10.0\n"
        segs = gs_qa.parse_silencedetect(text, min_duration=1.5, duration_sec=12.0)
        self.assertEqual(segs, [{"start": 10.0, "end": 12.0, "duration": 2.0}])

    def test_parse_silencedetect_filters_short(self):
        text = (
            "[silencedetect @ 0x1] silence_start: 3\n"
            "[silencedetect @ 0x1] silence_end: 3.4 | silence_duration: 0.4\n"
        )
        self.assertEqual(
            gs_qa.parse_silencedetect(text, min_duration=1.5, duration_sec=12.0), [])

    def test_parse_ebur128(self):
        eb = gs_qa.parse_ebur128(
            "[Parsed_ebur128_0 @ 0x1] t: 1.0 TARGET:-23 LUFS M: -20.0 S:-20.0 I: -20.0 LUFS\n"
            + _ebur(lufs="-16.0", lra="4.5", peak="-1.2"))
        self.assertEqual(eb, {"lufs_integrated": -16.0, "lra_lu": 4.5,
                              "true_peak_dbfs": -1.2})

    def test_parse_ebur128_neg_inf(self):
        eb = gs_qa.parse_ebur128(_ebur(lufs="-inf", lra="0.0", peak="-inf"))
        self.assertIsNone(eb["lufs_integrated"])
        self.assertIsNone(eb["true_peak_dbfs"])
        self.assertEqual(eb["lra_lu"], 0.0)

    def test_parse_ebur128_empty(self):
        eb = gs_qa.parse_ebur128("")
        self.assertEqual(eb, {"lufs_integrated": None, "lra_lu": None,
                              "true_peak_dbfs": None})

class TestRunVideoQaClean(unittest.TestCase):
    def test_clean_video_ok(self):
        calls = []
        report = _run_qa(_clean_stderr(), run_kwargs={"calls": calls})
        self.assertTrue(report["ok"], report["issues"])
        self.assertEqual(report["issues"], [])
        m = report["metrics"]
        self.assertEqual(m["duration_sec"], 12.0)
        self.assertEqual(m["lufs_integrated"], -16.0)
        self.assertTrue(m["lufs_ok"])
        self.assertEqual(m["silence_count"], 0)
        self.assertEqual(m["black_count"], 0)
        self.assertEqual(m["true_peak_dbfs"], -1.5)
        self.assertEqual(m["lra_lu"], 4.0)
        self.assertEqual(m["tools"], {"ffprobe": "ok", "ffmpeg": "ok"})
        # Один проход ffmpeg с объединёнными фильтрами
        ffmpeg_calls = [c for c in calls if "ffprobe" not in os.path.basename(c[0]).lower()]
        self.assertEqual(len(ffmpeg_calls), 1)
        cmd = " ".join(ffmpeg_calls[0])
        self.assertIn("blackdetect=", cmd)
        # pix_th — порог яркости пикселя (0.1), pic_th — доля чёрных пикселей (0.98)
        self.assertIn("pix_th=0.1:pic_th=0.98", cmd)
        self.assertIn("silencedetect=", cmd)
        self.assertIn("ebur128=peak=true", cmd)
        self.assertIn("-f null -", cmd)
        # JSON-сериализуемость (без NaN/inf)
        json.dumps(report, allow_nan=False)

    def test_short_silence_below_threshold_ignored(self):
        stderr = _clean_stderr() + (
            "[silencedetect @ 0x1] silence_start: 2.0\n"
            "[silencedetect @ 0x1] silence_end: 2.4 | silence_duration: 0.4\n"
        )
        report = _run_qa(stderr)
        self.assertTrue(report["ok"])
        self.assertEqual(report["metrics"]["silence_count"], 0)

    def test_env_thresholds_applied_to_filters(self):
        calls = []
        report = _run_qa(_clean_stderr(), run_kwargs={"calls": calls}, env={
            "QA_SILENCE_MIN_SEC": "0.7", "QA_SILENCE_DB": "-35",
            "QA_BLACK_MIN_SEC": "0.25", "QA_LUFS_TARGET": "-14",
            "QA_LUFS_TOLERANCE": "2",
            "QA_BLACK_PIX_TH": "0.2", "QA_BLACK_PIC_TH": "0.9",
        })
        self.assertTrue(report["ok"])
        cmd = " ".join(calls[-1])
        self.assertIn("silencedetect=noise=-35dB:d=0.7", cmd)
        self.assertIn("blackdetect=d=0.25:pix_th=0.2:pic_th=0.9", cmd)
        self.assertEqual(report["metrics"]["thresholds"]["silence_min_sec"], 0.7)
        self.assertEqual(report["metrics"]["lufs_target"], -14.0)
        self.assertEqual(report["metrics"]["lufs_tolerance"], 2.0)

    def test_invalid_env_falls_back_to_defaults(self):
        report = _run_qa(_clean_stderr(), env={
            "QA_SILENCE_MIN_SEC": "abc", "QA_LUFS_TOLERANCE": "",
        })
        self.assertTrue(report["ok"])
        self.assertEqual(report["metrics"]["thresholds"]["silence_min_sec"], 1.5)
        self.assertEqual(report["metrics"]["lufs_tolerance"], 3.0)

class TestRunVideoQaAudioIssues(unittest.TestCase):
    def test_silence_detected(self):
        stderr = _clean_stderr() + (
            "[silencedetect @ 0x1] silence_start: 3.0\n"
            "[silencedetect @ 0x1] silence_end: 5.2 | silence_duration: 2.2\n"
        )
        report = _run_qa(stderr)
        self.assertFalse(report["ok"])
        issue = _issue(report, "silence_detected")
        self.assertEqual(issue["severity"], "error")
        self.assertEqual(issue["count"], 1)
        self.assertAlmostEqual(issue["max_sec"], 2.2)
        m = report["metrics"]
        self.assertEqual(m["silence_count"], 1)
        self.assertAlmostEqual(m["silence_total_sec"], 2.2)
        self.assertAlmostEqual(m["silence_max_sec"], 2.2)

    def test_silence_until_eof(self):
        stderr = _clean_stderr() + "[silencedetect @ 0x1] silence_start: 10.0\n"
        report = _run_qa(stderr)
        self.assertFalse(report["ok"])
        issue = _issue(report, "silence_detected")
        self.assertAlmostEqual(issue["max_sec"], 2.0)

    def test_lufs_too_quiet(self):
        report = _run_qa(_clean_stderr(lufs="-24.0"))
        self.assertFalse(report["ok"])
        issue = _issue(report, "lufs_out_of_range")
        self.assertEqual(issue["lufs_integrated"], -24.0)
        self.assertEqual(issue["target"], -14.0)
        self.assertEqual(issue["tolerance"], 3.0)
        self.assertFalse(report["metrics"]["lufs_ok"])

    def test_lufs_too_loud(self):
        report = _run_qa(_clean_stderr(lufs="-9.0"))
        self.assertFalse(report["ok"])
        self.assertIn("lufs_out_of_range", _codes(report))

    def test_lufs_target_and_tolerance_env(self):
        report = _run_qa(_clean_stderr(lufs="-14.0"), env={
            "QA_LUFS_TARGET": "-16", "QA_LUFS_TOLERANCE": "1",
        })
        self.assertFalse(report["ok"])
        self.assertIn("lufs_out_of_range", _codes(report))

    def test_zero_audio_lufs_neg_inf_is_audio_silence(self):
        report = _run_qa(_ebur(lufs="-inf", lra="0.0", peak="-inf"))
        self.assertFalse(report["ok"])
        issue = _issue(report, "audio_silence")
        self.assertEqual(issue["severity"], "error")
        self.assertIsNone(report["metrics"]["lufs_integrated"])

    def test_no_audio_stream(self):
        calls = []
        report = _run_qa(_clean_stderr(), run_kwargs={
            "streams": _VIDEO_ONLY_STREAMS, "calls": calls,
        })
        self.assertFalse(report["ok"])
        issue = _issue(report, "no_audio")
        self.assertEqual(issue["severity"], "error")
        ffmpeg_cmd = [c for c in calls if "ffprobe" not in os.path.basename(c[0]).lower()][0]
        self.assertIn("-an", ffmpeg_cmd)
        self.assertNotIn("-af", ffmpeg_cmd)

    def test_no_video_stream(self):
        report = _run_qa(_clean_stderr(), run_kwargs={
            "streams": [{"codec_type": "audio", "codec_name": "aac"}],
        })
        self.assertFalse(report["ok"])
        self.assertIn("no_video", _codes(report))

class TestRunVideoQaVideoIssues(unittest.TestCase):
    def test_black_frames_detected(self):
        stderr = _clean_stderr() + (
            "[blackdetect @ 0x1] black_start:0.5 black_end:2.5 black_duration:2.0\n"
        )
        report = _run_qa(stderr)
        self.assertFalse(report["ok"])
        issue = _issue(report, "black_frames")
        self.assertEqual(issue["severity"], "error")
        self.assertEqual(issue["count"], 1)
        self.assertAlmostEqual(issue["total_sec"], 2.0)
        m = report["metrics"]
        self.assertEqual(m["black_count"], 1)
        self.assertAlmostEqual(m["black_total_sec"], 2.0)
        self.assertAlmostEqual(m["black_fraction"], 2.0 / 12.0, places=3)

    def test_black_frame_shorter_than_threshold_ignored(self):
        stderr = _clean_stderr() + (
            "[blackdetect @ 0x1] black_start:0.5 black_end:0.7 black_duration:0.2\n"
        )
        report = _run_qa(stderr)
        self.assertTrue(report["ok"])
        self.assertEqual(report["metrics"]["black_count"], 0)

    def test_black_threshold_env(self):
        stderr = _clean_stderr() + (
            "[blackdetect @ 0x1] black_start:0.5 black_end:0.9 black_duration:0.4\n"
        )
        report = _run_qa(stderr, env={"QA_BLACK_MIN_SEC": "0.4"})
        self.assertFalse(report["ok"])
        self.assertIn("black_frames", _codes(report))

class TestRunVideoQaToolFailures(unittest.TestCase):
    def test_missing_ffmpeg_is_warning_not_exception(self):
        report = _run_qa(run_kwargs={"ffmpeg_exc": FileNotFoundError("ffmpeg")})
        self.assertTrue(report["ok"])
        issue = _issue(report, "qa_ffmpeg_missing")
        self.assertEqual(issue["severity"], "warning")
        self.assertEqual(report["metrics"]["tools"]["ffmpeg"], "missing")
        self.assertEqual(report["metrics"]["duration_sec"], 12.0)
        json.dumps(report, allow_nan=False)

    def test_missing_ffmpeg_and_ffprobe(self):
        report = _run_qa(run_kwargs={
            "ffprobe_exc": FileNotFoundError("ffprobe"),
            "ffmpeg_exc": FileNotFoundError("ffmpeg"),
        })
        self.assertTrue(report["ok"])
        self.assertEqual(sorted(_codes(report)),
                         ["qa_ffmpeg_missing", "qa_ffprobe_missing"])
        for item in report["issues"]:
            self.assertEqual(item["severity"], "warning")
        self.assertIsNone(report["metrics"]["duration_sec"])

    def test_ffmpeg_timeout_is_warning(self):
        exc = subprocess.TimeoutExpired(cmd="ffmpeg", timeout=5)
        report = _run_qa(run_kwargs={"ffmpeg_exc": exc})
        self.assertTrue(report["ok"])
        issue = _issue(report, "qa_ffmpeg_timeout")
        self.assertEqual(issue["severity"], "warning")

    def test_ffmpeg_nonzero_exit_is_warning(self):
        report = _run_qa("Conversion failed!", run_kwargs={"ffmpeg_rc": 1})
        self.assertTrue(report["ok"])
        issue = _issue(report, "qa_ffmpeg_failed")
        self.assertEqual(issue["severity"], "warning")
        self.assertIn("Conversion failed!", issue["stderr_tail"])

    def test_ffprobe_failed_falls_back_to_ffmpeg_duration(self):
        stderr = ("  Duration: 00:00:10.50, start: 0.000000, bitrate: 1000 kb/s\n"
                  + _clean_stderr(lufs="-14.0"))
        report = _run_qa(stderr, run_kwargs={"ffmpeg_rc": 0})
        # ffprobe выключим отдельно: без потоков ffmpeg запускается с обоими фильтрами
        self.assertEqual(report["metrics"]["duration_sec"], 12.0)  # ffprobe ещё жив
        with mock.patch.object(gs_qa, "_probe_media", return_value=(None, "failed")):
            with mock.patch.object(gs_qa.subprocess, "run",
                                   side_effect=_make_run(stderr)):
                rep2 = gs_qa.run_video_qa("video.mp4")
        self.assertEqual(rep2["metrics"]["duration_sec"], 10.5)
        self.assertIn("qa_ffprobe_failed", _codes(rep2))

    def test_captions_desync_checked_without_ffmpeg(self):
        report = _run_qa(run_kwargs={"ffmpeg_exc": FileNotFoundError("ffmpeg")},
                         captions=[{"text": "a", "start": 11.0, "dur": 2.0}])
        self.assertFalse(report["ok"])
        self.assertIn("captions_desync", _codes(report))
        self.assertIn("qa_ffmpeg_missing", _codes(report))

class TestRunVideoQaCaptionsAndCover(unittest.TestCase):
    def test_captions_ok_in_report(self):
        captions = [{"text": "раз", "start": 0.0, "dur": 2.0},
                    {"text": "два", "start": 2.5, "dur": 3.0}]
        report = _run_qa(_clean_stderr(), captions=captions)
        self.assertTrue(report["ok"], report["issues"])
        self.assertTrue(report["metrics"]["captions"]["checked"])
        self.assertEqual(report["metrics"]["captions"]["count"], 2)
        self.assertEqual(report["metrics"]["captions"]["last_end_sec"], 5.5)

    def test_captions_desync_in_report(self):
        captions = [{"text": "a", "start": 0.0, "dur": 2.0},
                    {"text": "b", "start": 11.0, "dur": 2.0}]
        report = _run_qa(_clean_stderr(), captions=captions)
        self.assertFalse(report["ok"])
        issue = _issue(report, "captions_desync")
        self.assertEqual(issue["severity"], "error")
        self.assertEqual(issue["last_end_sec"], 13.0)
        self.assertEqual(issue["duration_sec"], 12.0)
        self.assertAlmostEqual(issue["overshoot_sec"], 1.0)

    def test_captions_overlap_in_report(self):
        captions = [{"start": 0.0, "dur": 2.0}, {"start": 1.0, "dur": 2.0}]
        report = _run_qa(_clean_stderr(), captions=captions)
        self.assertFalse(report["ok"])
        self.assertIn("captions_overlap", _codes(report))

    def test_captions_skipped_when_none(self):
        report = _run_qa(_clean_stderr())
        self.assertFalse(report["metrics"]["captions"]["checked"])
        self.assertEqual(report["metrics"]["captions"], {"checked": False})

    def test_cover_ok(self):
        report = _run_qa(_clean_stderr(), cover_text="Короткий заголовок")
        self.assertTrue(report["ok"], report["issues"])
        cover = report["metrics"]["cover"]
        self.assertTrue(cover["checked"])
        self.assertTrue(cover["fits"])
        self.assertEqual(cover["font_size"], 120)
        self.assertEqual(cover["lines"], ["КОРОТКИЙ", "ЗАГОЛОВОК?"])
        self.assertEqual(cover["text"], "КОРОТКИЙ ЗАГОЛОВОК?")

    def test_cover_overflow(self):
        text = ("Очень длинный заголовок обложки который ну никак не помещается "
                "в две строки даже самым мелким шрифтом вообще")
        report = _run_qa(_clean_stderr(), cover_text=text)
        self.assertFalse(report["ok"])
        issue = _issue(report, "cover_text_overflow")
        self.assertEqual(issue["severity"], "error")
        self.assertTrue(issue["truncated"])
        self.assertEqual(issue["max_lines"], 2)
        self.assertFalse(report["metrics"]["cover"]["fits"])

    def test_cover_skipped_when_none(self):
        report = _run_qa(_clean_stderr())
        self.assertEqual(report["metrics"]["cover"], {"checked": False})

    def test_cover_custom_size_fits(self):
        report = _run_qa(_clean_stderr(), cover_text="Привет",
                         qa_kwargs={"cover_width": 640, "cover_height": 360})
        self.assertTrue(report["ok"], report["issues"])
        self.assertEqual(report["metrics"]["cover"]["width"], 640)

    def test_cover_custom_size_overflow(self):
        report = _run_qa(_clean_stderr(), cover_text="Привет",
                         qa_kwargs={"cover_width": 300, "cover_height": 100})
        self.assertFalse(report["ok"])
        issue = _issue(report, "cover_text_overflow")
        self.assertFalse(issue["truncated"])

class TestCheckCaptionsPure(unittest.TestCase):
    def test_none_and_empty(self):
        self.assertEqual(gs_qa.check_captions(None, 10.0), [])
        self.assertEqual(gs_qa.check_captions([], 10.0), [])

    def test_valid_segments(self):
        segs = [{"text": "a", "start": 0.0, "dur": 1.5},
                {"text": "b", "start": 1.7, "dur": 2.0}]
        self.assertEqual(gs_qa.check_captions(segs, 12.0), [])

    def test_last_end_within_tolerance(self):
        segs = [{"text": "a", "start": 10.0, "dur": 2.2}]  # конец 12.2 <= 12.0+0.35
        self.assertEqual(gs_qa.check_captions(segs, 12.0), [])

    def test_last_end_beyond_tolerance(self):
        segs = [{"text": "a", "start": 10.0, "dur": 2.5}]  # конец 12.5 > 12.35
        issues = gs_qa.check_captions(segs, 12.0)
        self.assertEqual([i["code"] for i in issues], ["captions_desync"])
        issue = issues[0]
        self.assertEqual(issue["severity"], "error")
        self.assertEqual(issue["last_end_sec"], 12.5)
        self.assertAlmostEqual(issue["overshoot_sec"], 0.5)

    def test_negative_start(self):
        issues = gs_qa.check_captions([{"start": -0.5, "dur": 1.0}], 10.0)
        self.assertIn("captions_negative_start", [i["code"] for i in issues])
        self.assertEqual(issues[0]["severity"], "error")

    def test_overlap(self):
        segs = [{"start": 0.0, "dur": 2.0}, {"start": 1.5, "dur": 1.0}]
        issues = gs_qa.check_captions(segs, 10.0)
        code_map = {i["code"]: i for i in issues}
        self.assertIn("captions_overlap", code_map)
        self.assertAlmostEqual(code_map["captions_overlap"]["overlaps"][0]["overlap_sec"], 0.5)

    def test_overlap_within_tolerance_ok(self):
        segs = [{"start": 0.0, "dur": 2.0}, {"start": 1.98, "dur": 1.0}]
        self.assertEqual(gs_qa.check_captions(segs, 10.0), [])

    def test_inverted_interval(self):
        segs = [{"start": 2.0, "end": 1.0}]
        issues = gs_qa.check_captions(segs, 10.0)
        self.assertIn("captions_negative_duration", [i["code"] for i in issues])

    def test_zero_duration_is_warning(self):
        segs = [{"start": 2.0, "end": 2.0}]
        issues = gs_qa.check_captions(segs, 10.0)
        self.assertEqual([i["code"] for i in issues], ["captions_zero_duration"])
        self.assertEqual(issues[0]["severity"], "warning")

    def test_tuples_and_wrapper_dict(self):
        self.assertEqual(gs_qa.check_captions([(0.0, 1.0), (1.5, 2.5)], 5.0), [])
        wrapped = {"segments": [{"start": 0.0, "dur": 1.0}]}
        self.assertEqual(gs_qa.check_captions(wrapped, 5.0), [])

    def test_invalid_items_produce_warning(self):
        issues = gs_qa.check_captions([{"foo": 1}, {"start": 0.0, "dur": 1.0}], 5.0)
        self.assertEqual([i["code"] for i in issues], ["captions_invalid_data"])
        self.assertEqual(issues[0]["severity"], "warning")

    def test_unknown_duration_only_structural_checks(self):
        segs = [{"start": 0.0, "dur": 100.0}]
        self.assertEqual(gs_qa.check_captions(segs, None), [])

    def test_tolerance_argument(self):
        segs = [{"start": 9.0, "dur": 2.0}]  # конец 11.0, duration 10.0
        self.assertTrue(gs_qa.check_captions(segs, 10.0, tolerance_sec=1.0) == [])
        self.assertIn("captions_desync",
                      [i["code"] for i in gs_qa.check_captions(segs, 10.0, tolerance_sec=0.1)])

class TestCheckCoverTextPure(unittest.TestCase):
    def test_none_and_empty(self):
        self.assertEqual(gs_qa.check_cover_text(None), [])
        self.assertEqual(gs_qa.check_cover_text("   "), [])

    def test_normalization(self):
        self.assertEqual(gs_qa._normalize_cover_text("  привет   мир. "), "ПРИВЕТ МИР?")
        self.assertEqual(gs_qa._normalize_cover_text("вау!"), "ВАУ!")
        self.assertEqual(gs_qa._normalize_cover_text("что?"), "ЧТО?")

    def test_fits_short_text(self):
        self.assertEqual(gs_qa.check_cover_text("Короткий заголовок"), [])
        layout = gs_qa._layout_cover_text("Короткий заголовок")
        self.assertTrue(layout["fits"])
        self.assertEqual(layout["width"], 1280)
        self.assertEqual(layout["height"], 720)
        self.assertLessEqual(layout["line_count"], 2)

    def test_overflow_long_text(self):
        text = ("Очень длинный заголовок обложки который ну никак не помещается "
                "в две строки даже самым мелким шрифтом вообще")
        issues = gs_qa.check_cover_text(text)
        self.assertEqual([i["code"] for i in issues], ["cover_text_overflow"])
        issue = issues[0]
        self.assertEqual(issue["severity"], "error")
        self.assertTrue(issue["truncated"])
        self.assertGreater(issue["required_lines"], 2)
        self.assertEqual(issue["max_lines"], 2)

    def test_custom_measure_width_overflow(self):
        # Одно длинное «слово», которое шире max_w при любой ширине.
        text = "А" * 40
        measure = lambda t, size: 50.0 * len(t)  # noqa: E731
        issues = gs_qa.check_cover_text(text, measure_width=measure)
        self.assertEqual([i["code"] for i in issues], ["cover_text_overflow"])
        self.assertFalse(issues[0]["truncated"])
        self.assertGreater(issues[0]["line_width"], issues[0]["max_width"])

    def test_custom_measure_width_fits(self):
        measure = lambda t, size: 10.0 * len(t)  # noqa: E731
        self.assertEqual(gs_qa.check_cover_text("Привет мир", measure_width=measure), [])

    def test_height_overflow(self):
        issues = gs_qa.check_cover_text("Привет", height=60)
        self.assertEqual([i["code"] for i in issues], ["cover_text_overflow"])
        self.assertFalse(issues[0]["truncated"])
        self.assertGreater(issues[0]["total_height"], issues[0]["available_height"])

    def test_max_lines_env(self):
        # Слова по отдельности влезают, но вместе в одну строку — нет → 2 строки.
        measure = lambda t, s: 150.0 * len(t)  # noqa: E731
        self.assertEqual(gs_qa.check_cover_text("Два слова", measure_width=measure), [])
        with mock.patch.dict(os.environ, {"QA_COVER_MAX_LINES": "1"}, clear=False):
            issues = gs_qa.check_cover_text("Два слова", measure_width=measure)
        self.assertEqual([i["code"] for i in issues], ["cover_text_overflow"])
        self.assertEqual(issues[0]["max_lines"], 1)
        self.assertTrue(issues[0]["truncated"])
        self.assertEqual(issues[0]["required_lines"], 2)

    def test_no_network_or_font_loading(self):
        # Проверка обложки — чистый расчёт: не грузит шрифты из сети и не
        # зависит от gs_captions/moviepy (только оценка ширины).
        self.assertEqual(gs_qa.check_cover_text("Привет"), [])
        src = open(gs_qa.__file__, encoding="utf-8").read()
        self.assertNotIn("ensure_thumb_font", src)
        self.assertNotIn("load_thumb_font", src)
        self.assertNotIn("requests", src)

if __name__ == "__main__":
    unittest.main()
