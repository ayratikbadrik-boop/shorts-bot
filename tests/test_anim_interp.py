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
import types
from pathlib import Path
from unittest import mock

import pytest

from shorts_bot import pipeline as generate_short
from shorts_bot.infra.gs_config_check import check_config
from shorts_bot.media import gs_animate_batch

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
_ENV_OFF = {"ANIM_UPSCALE": "off"}
_ENV_ON_60 = {"ANIM_UPSCALE": "on", "ANIM_INTERP_FPS": "60"}
_ENV_OFF_60 = {"ANIM_UPSCALE": "off", "ANIM_INTERP_FPS": "60"}


@pytest.fixture
def clip(tmp_path):
    """Путь к существующему «исходному» клипу 1 байт."""
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"x")
    return str(path)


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


def _target(value):
    env = {} if value is None else {"ANIM_INTERP_FPS": value}
    with mock.patch.dict(os.environ, env, clear=True):
        return gs_animate_batch._interp_target_fps(generate_short)


# --- _interp_target_fps: дефолт 0, допустимо целое 24..120 ------------------

@pytest.mark.parametrize("raw", [None, ""])
def test_default_is_off(raw):
    assert _target(raw) == 0


@pytest.mark.parametrize("raw,expected", [
    ("60", 60), (" 60 ", 60), ("24", 24), ("30", 30), ("120", 120),
])
def test_valid_values(raw, expected):
    assert _target(raw) == expected


@pytest.mark.parametrize("raw", [
    "0", "off", "OFF", "no", "false", "abc", "60.0", "-60",
    "1", "5", "23", "121", "999",
])
def test_off_and_garbage_disable(raw):
    assert _target(raw) == 0


def test_interp_filter_string():
    vf = gs_animate_batch._interp_filter(60)
    assert vf == _INTERP_60
    assert "mi_mode=mci" in vf
    assert "mc_mode=aobmc" in vf
    assert "me_mode=bidir" in vf


# --- Без ANIM_INTERP_FPS команда ffmpeg в точности прежняя -------------------

def test_upscale_command_has_no_minterpolate(clip):
    res, calls, out = _run_anim(clip, {"ANIM_UPSCALE": "on"})
    assert res == [clip]
    assert len(calls) == 2
    cmd = calls[1]
    assert "minterpolate" not in " ".join(cmd)
    assert _vf(cmd) == _SCALE_480
    assert cmd[0] == calls[0][0]
    assert cmd[1:6] == ["-y", "-i", clip, "-vf", _SCALE_480]
    assert cmd[6:14] == [
        "-c:v", "libx264", "-crf", "17", "-preset", "veryfast",
        "-pix_fmt", "yuv420p",
    ]
    assert cmd[14:] == [
        "-c:a", "copy", "-movflags", "+faststart", clip + ".up.mp4",
    ]
    assert "апскейл: ffmpeg код 1" in out


@pytest.mark.parametrize("raw", ["0", "off", "abc"])
def test_zero_and_garbage_treat_as_disabled(clip, raw):
    res, calls, _out = _run_anim(
        clip, {"ANIM_UPSCALE": "on", "ANIM_INTERP_FPS": raw})
    assert res == [clip]
    assert "minterpolate" not in " ".join(calls[1])
    assert _vf(calls[1]) == _SCALE_480


def test_both_disabled_returns_without_subprocess(clip):
    with mock.patch.dict(os.environ, _ENV_OFF, clear=True), \
            mock.patch.object(generate_short.subprocess, "run") as run, \
            contextlib.redirect_stdout(io.StringIO()):
        res = generate_short._upscale_anim([clip])
    assert res == [clip]
    assert run.call_count == 0


# --- ANIM_INTERP_FPS=60: minterpolate в проходе ffmpeg -----------------------

def test_upscale_plus_interp_filters_before_scale(clip):
    res, calls, out = _run_anim(
        clip, _ENV_ON_60, second_rc=0, create_tmp=True)
    assert res == [clip]
    assert len(calls) == 2
    cmd = calls[1]
    assert _vf(cmd) == _INTERP_60 + "," + _SCALE_480
    assert _vf(cmd).index("minterpolate") < _vf(cmd).index("scale=")
    assert cmd[cmd.index("-crf") + 1] == "17"
    assert cmd[cmd.index("-preset") + 1] == "veryfast"
    assert cmd[cmd.index("-pix_fmt") + 1] == "yuv420p"
    assert cmd[cmd.index("-c:a") + 1] == "copy"
    assert Path(clip).read_bytes() == b"\x00" * 5000
    assert "24→60 fps" in out


def test_interp_only_when_upscale_off(clip):
    res, calls, out = _run_anim(
        clip, _ENV_OFF_60, second_rc=0, create_tmp=True)
    assert res == [clip]
    assert len(calls) == 2
    vf = _vf(calls[1])
    assert vf == _INTERP_60
    assert "scale=" not in vf
    assert "unsharp" not in vf
    assert "интерполяция" in out
    assert "апскейл" not in out


def test_interp_default_on_when_upscale_flag_unset(clip):
    res, calls, _out = _run_anim(clip, {"ANIM_INTERP_FPS": "60"})
    assert res == [clip]
    vf = _vf(calls[1])
    assert "minterpolate=fps=60" in vf
    assert "scale=1080:1908" in vf


def test_already_60fps_not_touched(clip):
    # апскейл 480p→1080p всё ещё нужен, но без minterpolate
    res, calls, out = _run_anim(
        clip, _ENV_ON_60, info_stderr=_INFO_480P_60FPS)
    assert res == [clip]
    assert len(calls) == 2
    assert "minterpolate" not in _vf(calls[1])
    assert _vf(calls[1]) == _SCALE_480
    assert "fps" not in out


def test_already_60fps_interp_only_skips(clip):
    res, calls, _out = _run_anim(
        clip, _ENV_OFF_60, info_stderr=_INFO_480P_60FPS)
    assert res == [clip]
    assert len(calls) == 1
    assert calls[0][1] == "-i"


def test_target_not_above_current_fps_skips(clip):
    res, calls, _out = _run_anim(
        clip, {"ANIM_UPSCALE": "off", "ANIM_INTERP_FPS": "30"},
        info_stderr=_INFO_480P_24FPS.replace("24 fps", "30 fps"))
    assert res == [clip]
    assert len(calls) == 1


def test_1080p_clip_interpolated_without_scale(clip):
    res, calls, out = _run_anim(
        clip, _ENV_ON_60, info_stderr=_INFO_1080P_24FPS,
        second_rc=0, create_tmp=True)
    assert res == [clip]
    assert len(calls) == 2
    vf = _vf(calls[1])
    assert vf == _INTERP_60
    assert "scale=" not in vf
    assert "интерполяция, 24→60 fps" in out
    assert Path(clip).read_bytes() == b"\x00" * 5000


def test_unknown_source_fps_still_interpolates(clip):
    res, calls, _out = _run_anim(
        clip, _ENV_OFF_60,
        info_stderr="Stream #0:0: Video: h264, yuv420p, 480x848\n")
    assert res == [clip]
    assert len(calls) == 2
    assert _vf(calls[1]) == _INTERP_60


def test_ffmpeg_failure_keeps_original_and_removes_tmp(clip):
    res, _calls, out = _run_anim(
        clip, _ENV_ON_60, second_rc=1, create_tmp=True)
    assert res == [clip]
    assert Path(clip).read_bytes() == b"x"
    assert not Path(clip + ".up.mp4").exists()
    assert "апскейл: ffmpeg код 1" in out


def test_ffmpeg_exception_keeps_original(clip):
    calls = []

    def boom(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd[1] == "-i":
            return types.SimpleNamespace(returncode=0, stderr=_INFO_480P_24FPS)
        raise OSError("timeout")

    with mock.patch.dict(os.environ, _ENV_OFF_60, clear=True), \
            mock.patch.object(generate_short.subprocess, "run",
                              side_effect=boom), \
            contextlib.redirect_stdout(io.StringIO()) as out:
        res = generate_short._upscale_anim([clip])
    assert res == [clip]
    assert Path(clip).read_bytes() == b"x"
    assert "интерполяция: пропущен" in out.getvalue()
    assert len(calls) == 2
    assert "minterpolate" in " ".join(calls[1])


# --- --check-config: ANIM_INTERP_FPS — 0/off или целое 24..120 ---------------

@pytest.mark.parametrize("raw", ["0", "off", "60", "24", "120"])
def test_check_config_accepts_valid_interp_fps(raw):
    errors, warnings = check_config({"ANIM_INTERP_FPS": raw})
    assert (errors, warnings) == ([], [])


@pytest.mark.parametrize("raw", ["abc", "60.0", "5", "23", "121", "-60", "999"])
def test_check_config_reports_invalid_interp_fps(raw):
    errors, _warnings = check_config({"ANIM_INTERP_FPS": raw})
    assert any(e.startswith("ANIM_INTERP_FPS:") for e in errors), f"{raw}: {errors}"


def test_check_config_unset_is_valid():
    assert check_config({}) == ([], [])
