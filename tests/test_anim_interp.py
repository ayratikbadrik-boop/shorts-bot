# -*- coding: utf-8 -*-
"""Тесты интерполяции кадров оживлённых клипов (ANIM_INTERP_FPS) в _upscale_anim.

Только моки: ffmpeg/subprocess не запускаются, реального оживления нет.
Проверяется переключатель (по умолчанию выключено — прежнее поведение),
порядок фильтров (minterpolate до scale/unsharp), независимость от
ANIM_UPSCALE, пропуск клипов с уже достаточным fps и откат при ошибке.
"""
import contextlib
import io
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tests._stubs import install_moviepy_stub  # noqa: E402

install_moviepy_stub()

from shorts_bot import pipeline as generate_short  # noqa: E402
from shorts_bot.infra.gs_config_check import check_config  # noqa: E402
from shorts_bot.media import gs_animate_batch  # noqa: E402

_INFO_480P_24FPS = (
    "Stream #0:0: Video: h264 (High), yuv420p(progressive), 480x848, 24 fps, "
    "24 tbr, 12288 tbn\n"
)
_INFO_480P_60FPS = (
    "Stream #0:0: Video: h264 (High), yuv420p(progressive), 480x848, 60 fps, "
    "60 tbr, 12288 tbn\n"
)
_INFO_1080P_24FPS = (
    "Stream #0:0: Video: h264 (High), yuv420p(progressive), 1080x1920, 24 fps, "
    "24 tbr, 12288 tbn\n"
)
_INTERP_60 = (
    "minterpolate=fps=60:mi_mode=mci:mc_mode=aobmc:me_mode=bidir:vsbmc=1"
)
_SCALE_480 = "scale=1080:1908:flags=lanczos,unsharp=5:5:0.7:5:5:0.0"


def _run_anim(path, env, *, info_stderr=_INFO_480P_24FPS, second_rc=1,
              create_tmp=False, tmp_bytes=5000):
    """Вызывает pipeline._upscale_anim с моком subprocess.run.

    Возвращает (результат, список команд, stdout).
    """
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd[1] == "-i":
            return types.SimpleNamespace(returncode=0, stderr=info_stderr, stdout="")
        tmp = cmd[-1]
        if create_tmp:
            Path(tmp).write_bytes(b"\x00" * tmp_bytes)
        return types.SimpleNamespace(returncode=second_rc, stderr="", stdout="")

    with mock.patch.dict(os.environ, env, clear=True), \
            mock.patch.object(generate_short.subprocess, "run",
                              side_effect=fake_run) as run, \
            contextlib.redirect_stdout(io.StringIO()) as out:
        res = generate_short._upscale_anim([path])
    assert run.call_count == len(calls)
    return res, calls, out.getvalue()


def _vf(cmd):
    """Значение аргумента -vf из команды ffmpeg."""
    return cmd[cmd.index("-vf") + 1]


class TestInterpTargetFpsParsing(unittest.TestCase):
    """_interp_target_fps: дефолт 0, допустимо целое 24..120."""

    def _target(self, value):
        env = {} if value is None else {"ANIM_INTERP_FPS": value}
        with mock.patch.dict(os.environ, env, clear=True):
            return gs_animate_batch._interp_target_fps(generate_short)

    def test_default_is_off(self):
        self.assertEqual(self._target(None), 0)
        self.assertEqual(self._target(""), 0)

    def test_valid_values(self):
        for raw, expected in (("60", 60), (" 60 ", 60), ("24", 24),
                              ("30", 30), ("120", 120)):
            self.assertEqual(self._target(raw), expected, raw)

    def test_off_and_garbage_disable(self):
        for raw in ("0", "off", "OFF", "no", "false", "abc", "60.0", "-60",
                    "1", "5", "23", "121", "999"):
            self.assertEqual(self._target(raw), 0, raw)

    def test_interp_filter_string(self):
        vf = gs_animate_batch._interp_filter(60)
        self.assertEqual(vf, _INTERP_60)
        self.assertIn("mi_mode=mci", vf)
        self.assertIn("mc_mode=aobmc", vf)
        self.assertIn("me_mode=bidir", vf)


class TestDefaultBehaviorUnchanged(unittest.TestCase):
    """Без ANIM_INTERP_FPS команда ffmpeg в точности прежняя (без minterpolate)."""

    def test_upscale_command_has_no_minterpolate(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "clip.mp4")
            Path(path).write_bytes(b"x")
            res, calls, out = _run_anim(path, {"ANIM_UPSCALE": "on"})
            self.assertEqual(res, [path])
            self.assertEqual(len(calls), 2)
            cmd = calls[1]
            self.assertNotIn("minterpolate", " ".join(cmd))
            self.assertEqual(_vf(cmd), _SCALE_480)
            self.assertEqual(cmd[0], calls[0][0])
            self.assertEqual(cmd[1:6], ["-y", "-i", path, "-vf", _SCALE_480])
            self.assertEqual(cmd[6:14], [
                "-c:v", "libx264", "-crf", "17", "-preset", "veryfast",
                "-pix_fmt", "yuv420p",
            ])
            self.assertEqual(cmd[14:], [
                "-c:a", "copy", "-movflags", "+faststart", path + ".up.mp4",
            ])
            self.assertIn("апскейл: ffmpeg код 1", out)

    def test_zero_and_garbage_treat_as_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "clip.mp4")
            Path(path).write_bytes(b"x")
            for raw in ("0", "off", "abc"):
                res, calls, _out = _run_anim(
                    path, {"ANIM_UPSCALE": "on", "ANIM_INTERP_FPS": raw})
                self.assertEqual(res, [path], raw)
                self.assertNotIn("minterpolate", " ".join(calls[1]), raw)
                self.assertEqual(_vf(calls[1]), _SCALE_480, raw)

    def test_both_disabled_returns_without_subprocess(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "clip.mp4")
            Path(path).write_bytes(b"x")
            with mock.patch.dict(os.environ, {"ANIM_UPSCALE": "off"},
                                 clear=True), \
                    mock.patch.object(generate_short.subprocess, "run") as run, \
                    contextlib.redirect_stdout(io.StringIO()):
                res = generate_short._upscale_anim([path])
            self.assertEqual(res, [path])
            self.assertEqual(run.call_count, 0)


class TestInterpolationEnabled(unittest.TestCase):
    """ANIM_INTERP_FPS=60: minterpolate в проходе ffmpeg, дефолты остаются мягкими."""

    def test_upscale_plus_interp_filters_before_scale(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "clip.mp4")
            Path(path).write_bytes(b"x")
            res, calls, out = _run_anim(
                path, {"ANIM_UPSCALE": "on", "ANIM_INTERP_FPS": "60"},
                second_rc=0, create_tmp=True)
            self.assertEqual(res, [path])
            self.assertEqual(len(calls), 2)
            cmd = calls[1]
            self.assertEqual(_vf(cmd), _INTERP_60 + "," + _SCALE_480)
            self.assertLess(_vf(cmd).index("minterpolate"),
                            _vf(cmd).index("scale="))
            self.assertEqual(cmd[cmd.index("-crf") + 1], "17")
            self.assertEqual(cmd[cmd.index("-preset") + 1], "veryfast")
            self.assertEqual(cmd[cmd.index("-pix_fmt") + 1], "yuv420p")
            self.assertEqual(cmd[cmd.index("-c:a") + 1], "copy")
            self.assertEqual(Path(path).read_bytes(), b"\x00" * 5000)
            self.assertIn("24→60 fps", out)

    def test_interp_only_when_upscale_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "clip.mp4")
            Path(path).write_bytes(b"x")
            res, calls, out = _run_anim(
                path, {"ANIM_UPSCALE": "off", "ANIM_INTERP_FPS": "60"},
                second_rc=0, create_tmp=True)
            self.assertEqual(res, [path])
            self.assertEqual(len(calls), 2)
            vf = _vf(calls[1])
            self.assertEqual(vf, _INTERP_60)
            self.assertNotIn("scale=", vf)
            self.assertNotIn("unsharp", vf)
            self.assertIn("интерполяция", out)
            self.assertNotIn("апскейл", out)

    def test_interp_default_on_when_upscale_flag_unset(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "clip.mp4")
            Path(path).write_bytes(b"x")
            res, calls, _out = _run_anim(path, {"ANIM_INTERP_FPS": "60"})
            self.assertEqual(res, [path])
            vf = _vf(calls[1])
            self.assertIn("minterpolate=fps=60", vf)
            self.assertIn("scale=1080:1908", vf)

    def test_already_60fps_not_touched(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "clip.mp4")
            Path(path).write_bytes(b"x")
            res, calls, out = _run_anim(
                path, {"ANIM_UPSCALE": "on", "ANIM_INTERP_FPS": "60"},
                info_stderr=_INFO_480P_60FPS)
            # апскейл 480p→1080p всё ещё нужен, но без minterpolate
            self.assertEqual(res, [path])
            self.assertEqual(len(calls), 2)
            self.assertNotIn("minterpolate", _vf(calls[1]))
            self.assertEqual(_vf(calls[1]), _SCALE_480)
            self.assertNotIn("fps", out)

    def test_already_60fps_interp_only_skips(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "clip.mp4")
            Path(path).write_bytes(b"x")
            res, calls, _out = _run_anim(
                path, {"ANIM_UPSCALE": "off", "ANIM_INTERP_FPS": "60"},
                info_stderr=_INFO_480P_60FPS)
            self.assertEqual(res, [path])
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][1], "-i")

    def test_target_not_above_current_fps_skips(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "clip.mp4")
            Path(path).write_bytes(b"x")
            res, calls, _out = _run_anim(
                path, {"ANIM_UPSCALE": "off", "ANIM_INTERP_FPS": "30"},
                info_stderr=_INFO_480P_24FPS.replace("24 fps", "30 fps"))
            self.assertEqual(res, [path])
            self.assertEqual(len(calls), 1)

    def test_1080p_clip_interpolated_without_scale(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "clip.mp4")
            Path(path).write_bytes(b"x")
            res, calls, out = _run_anim(
                path, {"ANIM_UPSCALE": "on", "ANIM_INTERP_FPS": "60"},
                info_stderr=_INFO_1080P_24FPS, second_rc=0, create_tmp=True)
            self.assertEqual(res, [path])
            self.assertEqual(len(calls), 2)
            vf = _vf(calls[1])
            self.assertEqual(vf, _INTERP_60)
            self.assertNotIn("scale=", vf)
            self.assertIn("интерполяция, 24→60 fps", out)
            self.assertEqual(Path(path).read_bytes(), b"\x00" * 5000)

    def test_unknown_source_fps_still_interpolates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "clip.mp4")
            Path(path).write_bytes(b"x")
            res, calls, _out = _run_anim(
                path, {"ANIM_UPSCALE": "off", "ANIM_INTERP_FPS": "60"},
                info_stderr="Stream #0:0: Video: h264, yuv420p, 480x848\n")
            self.assertEqual(res, [path])
            self.assertEqual(len(calls), 2)
            self.assertEqual(_vf(calls[1]), _INTERP_60)

    def test_ffmpeg_failure_keeps_original_and_removes_tmp(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "clip.mp4")
            Path(path).write_bytes(b"x")
            res, calls, out = _run_anim(
                path, {"ANIM_UPSCALE": "on", "ANIM_INTERP_FPS": "60"},
                second_rc=1, create_tmp=True)
            self.assertEqual(res, [path])
            self.assertEqual(Path(path).read_bytes(), b"x")
            self.assertFalse(Path(path + ".up.mp4").exists())
            self.assertIn("апскейл: ffmpeg код 1", out)

    def test_ffmpeg_exception_keeps_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "clip.mp4")
            Path(path).write_bytes(b"x")
            calls = []

            def boom(cmd, **kwargs):
                calls.append(list(cmd))
                if cmd[1] == "-i":
                    return types.SimpleNamespace(returncode=0, stderr=_INFO_480P_24FPS)
                raise OSError("timeout")

            with mock.patch.dict(os.environ, {"ANIM_UPSCALE": "off",
                                              "ANIM_INTERP_FPS": "60"},
                                 clear=True), \
                    mock.patch.object(generate_short.subprocess, "run",
                                      side_effect=boom), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                res = generate_short._upscale_anim([path])
            self.assertEqual(res, [path])
            self.assertEqual(Path(path).read_bytes(), b"x")
            self.assertIn("интерполяция: пропущен", out.getvalue())
            self.assertEqual(len(calls), 2)
            self.assertIn("minterpolate", " ".join(calls[1]))


class TestConfigCheckInterp(unittest.TestCase):
    """--check-config: ANIM_INTERP_FPS — 0/off или целое 24..120."""

    def test_valid_values(self):
        for raw in ("0", "off", "60", "24", "120"):
            errors, warnings = check_config({"ANIM_INTERP_FPS": raw})
            self.assertEqual((errors, warnings), ([], []), raw)

    def test_invalid_values_reported(self):
        for raw in ("abc", "60.0", "5", "23", "121", "-60", "999"):
            errors, _warnings = check_config({"ANIM_INTERP_FPS": raw})
            self.assertTrue(any(e.startswith("ANIM_INTERP_FPS:") for e in errors),
                            f"{raw}: {errors}")

    def test_unset_is_valid(self):
        self.assertEqual(check_config({}), ([], []))


if __name__ == "__main__":
    unittest.main()
