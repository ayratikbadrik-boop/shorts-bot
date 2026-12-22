# -*- coding: utf-8 -*-
"""Тесты видеоядра gs_render без реального ffmpeg/moviepy (всё мокается)."""
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import types
import unittest
from types import SimpleNamespace
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tests._stubs import install_moviepy_stub  # noqa: E402
install_moviepy_stub()

from shorts_bot.media import gs_render  # noqa: E402


class _Clip:
    def __init__(self, duration):
        self.duration = duration


@contextlib.contextmanager
def _render_patches(**overrides):
    """Заменить все внешние эффекты assemble_and_render моками."""
    def _fake_render_scene(clip, path):
        with open(path, "wb") as f:
            f.write(b"scene")

    def _fake_build_video(*args, **kwargs):
        # out_path — последний позиционный аргумент
        out = args[9] if len(args) > 9 else kwargs.get("out_path")
        with open(out, "wb") as f:
            f.write(b"video")

    defaults = {
        "make_music": mock.Mock(),
        "make_pop": mock.Mock(),
        "make_whoosh": mock.Mock(),
        "_render_scene": mock.Mock(side_effect=_fake_render_scene),
        "_build_audio_mix_sidechain": mock.Mock(),
        "_probe_audio_dur": mock.Mock(return_value=1.75),
        "_build_video": mock.Mock(side_effect=_fake_build_video),
        "normalize_audio": mock.Mock(),
        "_run_ffmpeg": mock.Mock(),
    }
    defaults.update(overrides)
    with contextlib.ExitStack() as stack:
        patched = {}
        for name, value in defaults.items():
            patched[name] = stack.enter_context(
                mock.patch.object(gs_render, name, value)
            )
        yield patched


class TestTimelineXf(unittest.TestCase):
    def test_one_scene_returns_xf(self):
        with mock.patch.object(gs_render, "XF", 0.5):
            self.assertEqual(gs_render._timeline_xf([10.0]), 0.5)

    def test_empty_returns_xf(self):
        with mock.patch.object(gs_render, "XF", 0.5):
            self.assertEqual(gs_render._timeline_xf([]), 0.5)

    def test_normal_scene_keeps_xf(self):
        with mock.patch.object(gs_render, "XF", 0.5):
            self.assertEqual(gs_render._timeline_xf([10.0, 5.0, 3.0]), 0.5)

    def test_boundary_equal_half_keeps_xf(self):
        # XF == min_d * 0.5 → условие строго >, уменьшения нет
        with mock.patch.object(gs_render, "XF", 0.5):
            self.assertEqual(gs_render._timeline_xf([1.0, 5.0]), 0.5)

    def test_short_scene_reduces_xf(self):
        with mock.patch.object(gs_render, "XF", 0.5):
            self.assertAlmostEqual(
                gs_render._timeline_xf([0.6, 10.0]), 0.6 * 0.4
            )

    def test_reduction_floors_at_0_1(self):
        with mock.patch.object(gs_render, "XF", 0.5):
            self.assertEqual(gs_render._timeline_xf([0.1, 5.0]), 0.1)

    def test_zero_scene_keeps_xf(self):
        # min_d == 0 → защита от деления/отрицательного XF не срабатывает
        with mock.patch.object(gs_render, "XF", 0.5):
            self.assertEqual(gs_render._timeline_xf([0.0, 5.0]), 0.5)


class TestAssembleAndRender(unittest.TestCase):
    def test_empty_clips_raises(self):
        with mock.patch.object(gs_render, "_render_scene") as rs:
            with self.assertRaises(RuntimeError) as cm:
                gs_render.assemble_and_render([], "tmp", "out.mp4")
            self.assertEqual(
                str(cm.exception),
                "assemble_and_render: пустой список клипов",
            )
            self.assertEqual(rs.call_count, 0)

    def test_fail_fast_over_max_total_sec(self):
        clips = [_Clip(10.0), _Clip(10.0)]
        with _render_patches() as p, \
                mock.patch.object(gs_render, "MAX_TOTAL_SEC", 5.0), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError) as cm:
                gs_render.assemble_and_render(clips, "tmp", "out.mp4")
            self.assertIn("лимита", str(cm.exception))
            self.assertEqual(p["_render_scene"].call_count, 0)
            self.assertEqual(p["_build_video"].call_count, 0)
            self.assertEqual(p["_run_ffmpeg"].call_count, 0)
            self.assertEqual(p["make_music"].call_count, 0)

    def test_render_scene_error_cleans_scene_files(self):
        clips = [_Clip(1.0), _Clip(1.0), _Clip(1.0)]
        calls = {"n": 0}

        def flaky(clip, path):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("render boom")
            with open(path, "wb") as f:
                f.write(b"scene")

        with tempfile.TemporaryDirectory() as tmp, \
                _render_patches(_render_scene=mock.Mock(side_effect=flaky)) as p, \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError) as cm:
                gs_render.assemble_and_render(clips, tmp, os.path.join(tmp, "out.mp4"))
            self.assertIn("render boom", str(cm.exception))
            self.assertFalse(os.path.exists(os.path.join(tmp, "scene_0.mp4")))
            self.assertFalse(os.path.exists(os.path.join(tmp, "scene_1.mp4")))
            self.assertEqual(p["_build_video"].call_count, 0)
            self.assertEqual(p["make_music"].call_count, 0)

    def test_success_writes_atomically_via_tmp_and_replace(self):
        clips = [_Clip(1.0), _Clip(1.0)]
        with tempfile.TemporaryDirectory() as tmp, \
                _render_patches() as p, \
                contextlib.redirect_stdout(io.StringIO()):
            out_path = os.path.join(tmp, "final.mp4")
            tmp_out = out_path + ".tmp.mp4"
            gs_render.assemble_and_render(clips, tmp, out_path)
            self.assertTrue(os.path.exists(out_path))
            self.assertFalse(os.path.exists(tmp_out))
            self.assertEqual(p["_render_scene"].call_count, 2)
            self.assertEqual(p["make_music"].call_count, 1)
            self.assertEqual(p["_build_audio_mix_sidechain"].call_count, 1)
            self.assertEqual(p["_build_video"].call_count, 1)
            build_args = p["_build_video"].call_args[0]
            self.assertEqual(build_args[9], tmp_out)
            p["normalize_audio"].assert_called_once_with(tmp_out)
            self.assertTrue(os.path.exists(os.path.join(tmp, "scene_0.mp4")))
            self.assertTrue(os.path.exists(os.path.join(tmp, "scene_1.mp4")))

    def test_build_video_failure_removes_tmp_out(self):
        clips = [_Clip(1.0), _Clip(1.0)]

        def failing_build(*args, **kwargs):
            out = args[9]
            with open(out, "wb") as f:
                f.write(b"partial")
            raise RuntimeError("ffmpeg boom")

        with tempfile.TemporaryDirectory() as tmp, \
                _render_patches(_build_video=mock.Mock(side_effect=failing_build)) as p, \
                contextlib.redirect_stdout(io.StringIO()):
            out_path = os.path.join(tmp, "final.mp4")
            tmp_out = out_path + ".tmp.mp4"
            with self.assertRaises(RuntimeError):
                gs_render.assemble_and_render(clips, tmp, out_path)
            self.assertFalse(os.path.exists(tmp_out))
            self.assertFalse(os.path.exists(out_path))
            p["normalize_audio"].assert_not_called()

    def test_normalize_failure_removes_tmp_out(self):
        clips = [_Clip(1.0), _Clip(1.0)]
        with tempfile.TemporaryDirectory() as tmp, \
                _render_patches(normalize_audio=mock.Mock(side_effect=RuntimeError("norm boom"))) as p, \
                contextlib.redirect_stdout(io.StringIO()):
            out_path = os.path.join(tmp, "final.mp4")
            tmp_out = out_path + ".tmp.mp4"
            with self.assertRaises(RuntimeError):
                gs_render.assemble_and_render(clips, tmp, out_path)
            self.assertFalse(os.path.exists(tmp_out))
            self.assertFalse(os.path.exists(out_path))
            self.assertEqual(p["_build_video"].call_count, 1)


class TestFfmpegExe(unittest.TestCase):
    def test_fallback_to_ffmpeg_when_imageio_missing(self):
        with mock.patch.dict(sys.modules, {"imageio_ffmpeg": None}):
            self.assertEqual(gs_render._ffmpeg_exe(), "ffmpeg")

    def test_uses_imageio_ffmpeg_when_available(self):
        fake = types.ModuleType("imageio_ffmpeg")
        fake.get_ffmpeg_exe = lambda: "/fake/ffmpeg"
        with mock.patch.dict(sys.modules, {"imageio_ffmpeg": fake}):
            self.assertEqual(gs_render._ffmpeg_exe(), "/fake/ffmpeg")


class TestProbeAudioDur(unittest.TestCase):
    def test_ffprobe_success_returns_duration(self):
        res = SimpleNamespace(returncode=0, stdout=b"12.5\n", stderr=b"")
        with mock.patch.object(gs_render.subprocess, "run", return_value=res) as run:
            self.assertEqual(gs_render._probe_audio_dur("a.wav"), 12.5)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args[0][0][0], "ffprobe")

    def test_ffprobe_failure_falls_back_to_ffmpeg_stderr(self):
        bad = SimpleNamespace(returncode=1, stdout=b"", stderr=b"err")
        good = SimpleNamespace(
            returncode=0, stdout=b"",
            stderr=b"  Duration: 00:01:02.50, start: 0.0, bitrate: 128 kb/s",
        )
        with mock.patch.object(gs_render.subprocess, "run", side_effect=[bad, good]) as run, \
                mock.patch.object(gs_render, "_ffmpeg_exe", return_value="FF"):
            self.assertEqual(gs_render._probe_audio_dur("a.wav"), 62.5)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args[0][0], ["FF", "-i", "a.wav"])

    def test_ffprobe_empty_stdout_falls_back(self):
        bad = SimpleNamespace(returncode=0, stdout=b"  \n", stderr=b"")
        good = SimpleNamespace(returncode=0, stdout=b"", stderr=b"Duration: 00:00:07.25")
        with mock.patch.object(gs_render.subprocess, "run", side_effect=[bad, good]) as run, \
                mock.patch.object(gs_render, "_ffmpeg_exe", return_value="FF"):
            self.assertEqual(gs_render._probe_audio_dur("a.wav"), 7.25)
            self.assertEqual(run.call_count, 2)

    def test_both_fail_returns_none(self):
        with mock.patch.object(gs_render.subprocess, "run",
                               side_effect=OSError("no ffmpeg")):
            self.assertIsNone(gs_render._probe_audio_dur("a.wav"))

    def test_nonzero_without_duration_returns_none(self):
        bad = SimpleNamespace(returncode=1, stdout=b"", stderr=b"no duration here")
        with mock.patch.object(gs_render.subprocess, "run", return_value=bad), \
                mock.patch.object(gs_render, "_ffmpeg_exe", return_value="FF"):
            self.assertIsNone(gs_render._probe_audio_dur("a.wav"))


class TestNormalizeAudio(unittest.TestCase):
    def test_missing_file_is_noop(self):
        with mock.patch.object(gs_render.subprocess, "run") as run, \
                contextlib.redirect_stdout(io.StringIO()):
            gs_render.normalize_audio("definitely_missing_file.mp4")
            self.assertEqual(run.call_count, 0)

    def test_timeout_is_swallowed_and_out_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "final.mp4")
            with open(path, "wb") as f:
                f.write(b"orig")
            out = os.path.join(tmp, "final_ln.mp4")
            with open(out, "wb") as f:
                f.write(b"partial")

            def fake_run(*a, **k):
                raise subprocess.TimeoutExpired(cmd="ffmpeg", timeout=180)

            with mock.patch.object(gs_render.subprocess, "run", side_effect=fake_run), \
                    contextlib.redirect_stdout(io.StringIO()) as buf:
                gs_render.normalize_audio(path)
            self.assertIn("таймаут", buf.getvalue())
            self.assertFalse(os.path.exists(out))
            with open(path, "rb") as f:
                self.assertEqual(f.read(), b"orig")

    def test_nonzero_returncode_keeps_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "final.mp4")
            with open(path, "wb") as f:
                f.write(b"orig")
            out = os.path.join(tmp, "final_ln.mp4")
            with open(out, "wb") as f:
                f.write(b"partial")
            res = SimpleNamespace(returncode=1, stdout=b"", stderr=b"loudnorm error")
            with mock.patch.object(gs_render.subprocess, "run", return_value=res), \
                    contextlib.redirect_stdout(io.StringIO()) as buf:
                gs_render.normalize_audio(path)
            self.assertIn("loudnorm не удался", buf.getvalue())
            self.assertFalse(os.path.exists(out))
            with open(path, "rb") as f:
                self.assertEqual(f.read(), b"orig")

    def test_success_moves_normalized_file_over_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "final.mp4")
            with open(path, "wb") as f:
                f.write(b"orig")
            out = os.path.join(tmp, "final_ln.mp4")
            res = SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
            with mock.patch.object(gs_render.subprocess, "run", return_value=res) as run, \
                    contextlib.redirect_stdout(io.StringIO()):
                # эмуляция: ffmpeg создал выходной файл
                def create_out(*a, **k):
                    with open(out, "wb") as f:
                        f.write(b"norm")
                    return res
                run.side_effect = create_out
                gs_render.normalize_audio(path)
            self.assertFalse(os.path.exists(out))
            with open(path, "rb") as f:
                self.assertEqual(f.read(), b"norm")


class TestRunFfmpeg(unittest.TestCase):
    def test_success_invokes_ffmpeg_with_args(self):
        res = SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        with mock.patch.object(gs_render, "_ffmpeg_exe", return_value="FF"), \
                mock.patch.object(gs_render.subprocess, "run", return_value=res) as run:
            gs_render._run_ffmpeg(["-y", "x.mp4"], timeout=5, what="тест")
            self.assertEqual(run.call_args[0][0], ["FF", "-y", "x.mp4"])
            self.assertEqual(run.call_args[1]["timeout"], 5)

    def test_timeout_raises_runtime_error(self):
        with mock.patch.object(gs_render, "_ffmpeg_exe", return_value="FF"), \
                mock.patch.object(gs_render.subprocess, "run",
                                  side_effect=subprocess.TimeoutExpired("FF", 9)):
            with self.assertRaises(RuntimeError) as cm:
                gs_render._run_ffmpeg([], timeout=9, what="сборка")
            self.assertIn("сборка: таймаут 9 с", str(cm.exception))

    def test_nonzero_returncode_raises_with_stderr(self):
        res = SimpleNamespace(returncode=2, stdout=b"", stderr=b"bad codec detail")
        with mock.patch.object(gs_render, "_ffmpeg_exe", return_value="FF"), \
                mock.patch.object(gs_render.subprocess, "run", return_value=res):
            with self.assertRaises(RuntimeError) as cm:
                gs_render._run_ffmpeg([], what="сборка")
            self.assertIn("сборка не удался", str(cm.exception))
            self.assertIn("bad codec detail", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
