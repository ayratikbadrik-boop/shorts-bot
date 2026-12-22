# -*- coding: utf-8 -*-
"""Тесты быстрого ffmpeg-композита сцены (gs_compose + выбор пути в _render_scene).

Реальная сеть/moviepy/ffmpeg не нужны: композитор проверяется на синтетических
слоях-заглушках, ffmpeg-процесс — через мок subprocess.Popen. Отдельный
интеграционный тест с настоящим ffmpeg (если он есть в окружении) проверяет
только то, что команда и поток кадров рабочие; он пропускается, если ffmpeg
не найден.
"""
import io
import os
import shutil
import subprocess
from unittest import mock

import numpy as np
import pytest

from shorts_bot.media import gs_compose, gs_render

W, H, FPS, DUR = 20, 12, 10, 0.5


class _Mask:
    def __init__(self, arr):
        self.arr = arr

    def get_frame(self, t):
        return self.arr


class _StaticImage:
    """Аналог moviepy ImageClip: img + необязательная маска."""

    def __init__(self, img, mask=None, start=0.0, end=None, pos=(0, 0), relative_pos=False):
        self.img = img
        self.size = (img.shape[1], img.shape[0])
        self.mask = _Mask(mask) if mask is not None else None
        self.start = start
        self.end = end
        self.pos = pos
        self.relative_pos = relative_pos
        self.ismask = False

    def get_frame(self, t):
        return self.img

    def close(self):
        pass


class _DynLayer:
    """Аналог moviepy VideoClip с маской (субтитры/плашки)."""

    def __init__(self, img, mask=None, start=0.0, end=None, pos=(0, 0), relative_pos=False, filled=None):
        self._img = img
        self._mask = mask
        self._filled = filled
        self.size = (img.shape[1], img.shape[0])
        self.mask = _Mask(mask) if mask is not None else (None if filled is None else _Mask(filled))
        self.start = start
        self.end = end
        self.pos = pos
        self.relative_pos = relative_pos
        self.ismask = False

    def get_frame(self, t):
        return self._img

    def fill_array(self, pre_array, shape=(0, 0)):
        # как VideoClip.fill_array в moviepy: недостающие пиксели заполняются единицами
        pre_shape = pre_array.shape
        post_array = pre_array
        dx = shape[0] - pre_shape[0]
        dy = shape[1] - pre_shape[1]
        if dx < 0:
            post_array = pre_array[: shape[0]]
        elif dx > 0:
            post_array = np.vstack((pre_array, np.ones((dx, pre_shape[1], 3), dtype=pre_array.dtype)))
        if dy < 0:
            post_array = post_array[:, : shape[1]]
        elif dy > 0:
            post_array = np.hstack((post_array, np.ones((post_array.shape[0], dy, 3), dtype=post_array.dtype)))
        return post_array

    def close(self):
        pass


class _VideoBase:
    """Аналог VideoFileClip: база-файл, полноэкранная, без маски."""

    def __init__(self, filename, size=(W, H), duration=DUR, start=0.0, end=None, pos=None):
        self.filename = filename
        self.size = size
        self.start = start
        self.end = duration if end is None else end
        self.mask = None
        self.ismask = False
        self.pos = pos if pos is not None else (lambda t: (0, 0))

    def get_frame(self, t):
        return np.zeros((self.size[1], self.size[0], 3), dtype=np.uint8)

    def close(self):
        pass


class _Composite:
    def __init__(self, clips, size=(W, H), duration=DUR, created_bg=True, ismask=False):
        self.clips = clips
        self.size = size
        self.duration = duration
        self.created_bg = created_bg
        self.ismask = ismask
        self.mask = "derived-composite-mask"  # у настоящего CompositeVideoClip это композит масок слоёв


def _vignette(mask_alpha):
    """Полноэкранная виньетка: чёрный RGB, маска 0..mask_alpha."""
    h, w = mask_alpha.shape
    return _StaticImage(np.zeros((h, w, 3), dtype=np.uint8), mask=mask_alpha, end=DUR)


# --- Переключатель RENDER_FAST ----------------------------------------------

def test_fast_compose_enabled_default_on(monkeypatch):
    monkeypatch.delenv("RENDER_FAST", raising=False)
    assert gs_compose.fast_compose_enabled()


@pytest.mark.parametrize("val,expected", [
    ("0", False), ("off", False), ("no", False), ("false", False),
    ("1", True), ("on", True), ("yes", True), ("true", True),
])
def test_fast_compose_enabled_values(monkeypatch, val, expected):
    monkeypatch.setenv("RENDER_FAST", val)
    assert gs_compose.fast_compose_enabled() is expected


# --- Выбор пути в _render_scene ---------------------------------------------

class _WriteClip:
    def __init__(self):
        self.clips = []
        self.write_videofile = mock.Mock()
        self.closed = False

    def close(self):
        self.closed = True


def test_fast_path_skips_moviepy(monkeypatch):
    monkeypatch.setenv("RENDER_FAST", "1")
    clip = _WriteClip()
    with mock.patch.object(gs_render, "render_scene_fast", return_value=True) as fast, \
            mock.patch.object(gs_render, "write_videofile", create=True) as wv:
        gs_render._render_scene(clip, "out.mp4")
    fast.assert_called_once()
    assert fast.call_args[0][1] == "out.mp4"
    assert fast.call_args[0][2] == gs_render.RENDER_FPS
    wv.assert_not_called()
    clip.write_videofile.assert_not_called()
    assert clip.closed


def test_fast_disabled_uses_old_path(monkeypatch):
    monkeypatch.setenv("RENDER_FAST", "0")
    clip = _WriteClip()
    with mock.patch.object(gs_render, "render_scene_fast") as fast:
        gs_render._render_scene(clip, "out.mp4")
    fast.assert_not_called()
    clip.write_videofile.assert_called_once()
    assert clip.write_videofile.call_args[0][0] == "out.mp4"
    assert clip.write_videofile.call_args[1]["fps"] == gs_render.RENDER_FPS
    assert clip.closed


def test_not_applicable_falls_back(monkeypatch):
    monkeypatch.setenv("RENDER_FAST", "1")
    clip = _WriteClip()
    with mock.patch.object(gs_render, "render_scene_fast", return_value=False):
        gs_render._render_scene(clip, "out.mp4")
    clip.write_videofile.assert_called_once()


def test_fast_failure_falls_back(monkeypatch):
    monkeypatch.setenv("RENDER_FAST", "1")
    clip = _WriteClip()
    with mock.patch.object(gs_render, "render_scene_fast",
                           side_effect=RuntimeError("ffmpeg упал")):
        gs_render._render_scene(clip, "out.mp4")
    clip.write_videofile.assert_called_once()
    assert clip.closed


# --- Построение композитора -------------------------------------------------

def test_build_compositor_applicable():
    base = _VideoBase("base.mp4")
    clip = _Composite([base, _vignette(np.zeros((H, W), dtype=np.float32))])
    comp = gs_compose.build_compositor(clip, FPS)
    assert comp is not None
    assert comp.size == (W, H)
    assert comp.frame_count() == len(np.arange(0, DUR, 1.0 / FPS))


def test_build_compositor_not_applicable_cases():
    base = _VideoBase("base.mp4")
    assert gs_compose.build_compositor(object(), FPS) is None
    assert gs_compose.build_compositor(_Composite([base], created_bg=False), FPS) is None
    assert gs_compose.build_compositor(_Composite([base], ismask=True), FPS) is None


def test_base_must_be_fullframe_opaque_file_or_image():
    masked = _VideoBase("base.mp4")
    masked.mask = _Mask(np.zeros((H, W)))
    assert gs_compose.build_compositor(_Composite([masked]), FPS) is None
    shifted = _VideoBase("base.mp4")
    shifted.start = 0.1
    assert gs_compose.build_compositor(_Composite([shifted]), FPS) is None
    short = _VideoBase("base.mp4", end=0.1)
    assert gs_compose.build_compositor(_Composite([short]), FPS) is None
    wrong_size = _VideoBase("base.mp4", size=(W + 2, H + 2))
    assert gs_compose.build_compositor(_Composite([wrong_size]), FPS) is None

    class _EmptyBase(_VideoBase):
        def __init__(self):
            super().__init__(None)
            self.filename = None

    assert gs_compose.build_compositor(_Composite([_EmptyBase()]), FPS) is None
    offscreen = _VideoBase("base.mp4", pos=(lambda t: (5, 0)))
    assert gs_compose.build_compositor(_Composite([offscreen]), FPS) is None


def test_image_base_is_applicable():
    img_base = _StaticImage(np.zeros((H, W, 3), dtype=np.uint8), end=None)
    img_base.end = DUR
    comp = gs_compose.build_compositor(_Composite([img_base]), FPS)
    assert comp is not None


def test_mask_layer_ismask_rejected():
    base = _VideoBase("base.mp4")
    bad = _DynLayer(np.zeros((2, 2, 3), np.uint8))
    bad.ismask = True
    assert gs_compose.build_compositor(_Composite([base, bad]), FPS) is None


# --- Кадры композитора ------------------------------------------------------

def _comp(layers, mask_alpha=None):
    if mask_alpha is None:
        mask_alpha = np.zeros((H, W), dtype=np.float32)
    clips = [_VideoBase("base.mp4"), _vignette(mask_alpha)] + layers
    comp = gs_compose.build_compositor(_Composite(clips), FPS)
    assert comp is not None
    return comp


def test_vignette_template():
    alpha = np.zeros((H, W), dtype=np.float32)
    alpha[0, :] = 0.4
    alpha[:, 0] = 0.2
    comp = _comp([], mask_alpha=alpha)
    frames = list(comp.iter_overlay_frames())
    assert len(frames) == comp.frame_count()
    for fr in frames:
        assert fr.shape == (H, W, 4)
        assert int(fr[0, 5, 3]) == int(round(0.4 * 255))
        assert int(fr[5, 0, 3]) == int(round(0.2 * 255))
        assert int(fr[5, 5, 3]) == 0
        assert (fr[..., :3] == 0).all()


def test_subtitle_active_only_in_its_window():
    img = np.full((4, 6, 3), (200, 100, 50), dtype=np.uint8)
    mask = np.full((4, 6), 1.0, dtype=np.float32)
    sub = _DynLayer(img, mask=mask, start=0.1, end=0.3, pos=("center", 0.5), relative_pos=True)
    comp = _comp([sub])
    frames = list(comp.iter_overlay_frames())
    times = np.arange(0, DUR, 1.0 / FPS)
    x = (W - 6) // 2
    y = int(0.5 * H)
    for t, fr in zip(times, frames, strict=True):
        active = 0.1 <= t < 0.3
        alpha = int(fr[y + 1, x + 1, 3])
        rgb = fr[y + 1, x + 1, :3]
        if active:
            assert alpha == 255
            assert tuple(int(v) for v in rgb) == (200, 100, 50)
        else:
            assert alpha == 0
            assert tuple(int(v) for v in rgb) == (0, 0, 0)


def test_alpha_over_vignette():
    alpha = np.full((H, W), 0.4, dtype=np.float32)
    img = np.full((4, 6, 3), (200, 100, 50), dtype=np.uint8)
    mask = np.full((4, 6), 0.5, dtype=np.float32)
    sub = _DynLayer(img, mask=mask, start=0.0, end=1.0, pos=(0, 0))
    comp = _comp([sub], mask_alpha=alpha)
    fr = next(comp.iter_overlay_frames())
    sa = round(0.5 * 255) / 255.0
    da = round(0.4 * 255) / 255.0
    out_a = round((sa + da * (1 - sa)) * 255)
    assert abs(int(fr[0, 0, 3]) - out_a) <= 1
    for c, src in enumerate((200, 100, 50)):
        expected = (src * sa + 0 * da * (1 - sa)) / (sa + da * (1 - sa))
        assert abs(int(fr[0, 0, c]) - expected) <= 2.0


def test_opaque_layer_without_mask_overwrites():
    img = np.full((4, 6, 3), (10, 20, 30), dtype=np.uint8)
    sub = _DynLayer(img, mask=None, start=0.0, end=1.0, pos=(2, 1))
    comp = _comp([sub], mask_alpha=np.full((H, W), 0.4, dtype=np.float32))
    fr = next(comp.iter_overlay_frames())
    assert tuple(int(v) for v in fr[2, 3, :3]) == (10, 20, 30)
    assert int(fr[2, 3, 3]) == 255
    # вне региона плашки — виньетка как была
    assert int(fr[0, 0, 3]) == int(round(0.4 * 255))


def test_order_second_layer_on_top():
    img1 = np.full((4, 6, 3), (200, 0, 0), dtype=np.uint8)
    img2 = np.full((4, 6, 3), (0, 0, 200), dtype=np.uint8)
    l1 = _DynLayer(img1, mask=np.ones((4, 6), np.float32), start=0.0, end=1.0, pos=(0, 0))
    l2 = _DynLayer(img2, mask=np.ones((4, 6), np.float32), start=0.0, end=1.0, pos=(0, 0))
    comp = _comp([l1, l2])
    fr = next(comp.iter_overlay_frames())
    assert tuple(int(v) for v in fr[0, 0, :3]) == (0, 0, 200)


def test_partially_offscreen_layer_clipped():
    img = np.full((4, 6, 3), (77, 88, 99), dtype=np.uint8)
    mask = np.ones((4, 6), np.float32)
    sub = _DynLayer(img, mask=mask, start=0.0, end=1.0, pos=(-2, -1))
    comp = _comp([sub])
    fr = next(comp.iter_overlay_frames())
    # слой сдвинут на (-2,-1): видимая часть 4x3 в левом верхнем углу
    assert tuple(int(v) for v in fr[0, 0, :3]) == (77, 88, 99)
    assert int(fr[0, 0, 3]) == 255
    assert int(fr[3, 0, 3]) == 0
    assert int(fr[0, 4, 3]) == 0


def test_relative_pos():
    img = np.full((2, 2, 3), (1, 2, 3), dtype=np.uint8)
    sub = _DynLayer(img, mask=np.ones((2, 2), np.float32), start=0.0, end=1.0,
                    pos=(0.5, 0.5), relative_pos=True)
    comp = _comp([sub])
    fr = next(comp.iter_overlay_frames())
    assert int(fr[H // 2 + 1, W // 2 + 1, 3]) == 255
    assert int(fr[H // 2 - 1, W // 2 - 1, 3]) == 0


def test_mask_larger_than_image_uses_fill_array():
    img = np.full((2, 2, 3), (9, 9, 9), dtype=np.uint8)
    mask = np.ones((4, 3), np.float32)
    sub = _DynLayer(img, filled=mask, start=0.0, end=1.0, pos=(0, 0))
    comp = _comp([sub])
    fr = next(comp.iter_overlay_frames())
    # заполненные до размера маски пиксели moviepy заполняет единицами
    assert tuple(int(v) for v in fr[3, 2, :3]) == (1, 1, 1)
    assert int(fr[3, 2, 3]) == 255


# --- Команда ffmpeg и поток кадров ------------------------------------------

class _FakeStdin(io.BytesIO):
    def close(self):
        # не даём BytesIO освободить буфер: тест читает записанные байты
        self.written = self.getvalue()


class _FakeProc:
    def __init__(self, rc=0, stderr=b""):
        self.stdin = _FakeStdin()
        self.stdout = None
        self.stderr = io.BytesIO(stderr)
        self._rc = rc
        self.returncode = None
        self.killed = False

    def wait(self):
        self.returncode = self._rc
        return self._rc

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed = True


@pytest.fixture
def base_path(tmp_path):
    path = tmp_path / "base.mp4"
    path.write_bytes(b"fake")
    return str(path)


def _clip(base):
    img = np.full((4, 6, 3), (200, 100, 50), dtype=np.uint8)
    sub = _DynLayer(img, mask=np.ones((4, 6), np.float32), start=0.0, end=1.0, pos=(0, 0))
    return _Composite([base, sub])


def test_command_contains_expected_ffmpeg_options(base_path):
    comp = gs_compose.build_compositor(_clip(_VideoBase(base_path)), FPS)
    cmd = comp.ffmpeg_command("scene.mp4", ffmpeg_exe="ff", threads=4)
    s = " ".join(cmd)
    assert cmd[0] == "ff"
    assert f"-i {base_path}" in s
    assert "-f rawvideo -pix_fmt rgba -s 20x12 -r 10 -i -" in s
    assert "overlay=0:0:format=rgb" in s
    assert "-c:v libx264 -preset veryfast -crf 16 -pix_fmt yuv420p" in s
    assert "-threads 4" in s
    assert "-frames:v 5" in s
    assert "-an" in s
    assert cmd[-1] == "scene.mp4"


def test_render_scene_fast_streams_frames(base_path):
    clip = _clip(_VideoBase(base_path))
    proc = _FakeProc()
    with mock.patch.object(gs_compose.subprocess, "Popen", return_value=proc) as popen:
        ok = gs_compose.render_scene_fast(clip, "scene.mp4", FPS, ffmpeg_exe="ff", threads=2)
    assert ok
    popen.assert_called_once()
    args, kwargs = popen.call_args
    assert kwargs.get("stdin") == subprocess.PIPE
    assert "ff" in args[0]
    written = proc.stdin.written
    comp = gs_compose.build_compositor(clip, FPS)
    assert len(written) == comp.frame_count() * W * H * 4
    # первый кадр: в левом верхнем углу плашка (200,100,50), alpha 255
    px = np.frombuffer(written[: W * H * 4], dtype=np.uint8).reshape(H, W, 4)
    assert tuple(int(v) for v in px[0, 0]) == (200, 100, 50, 255)


def test_render_scene_fast_not_applicable():
    with mock.patch.object(gs_compose.subprocess, "Popen") as popen:
        assert not gs_compose.render_scene_fast(object(), "scene.mp4", FPS)
    popen.assert_not_called()


def test_render_scene_fast_nonzero_exit_raises(base_path):
    clip = _clip(_VideoBase(base_path))
    proc = _FakeProc(rc=1, stderr="ошибка ffmpeg".encode("utf-8"))
    with mock.patch.object(gs_compose.subprocess, "Popen", return_value=proc):
        with pytest.raises(RuntimeError):
            gs_compose.render_scene_fast(clip, "scene.mp4", FPS, ffmpeg_exe="ff")


def test_image_base_creates_temp_png_and_cleans_up():
    img_base = _StaticImage(np.zeros((H, W, 3), dtype=np.uint8))
    img_base.end = DUR
    comp = gs_compose.build_compositor(_Composite([img_base]), FPS)
    args = comp.base_input_args()
    assert args[0] == "-loop"
    png = args[args.index("-i") + 1]
    assert os.path.exists(png)
    comp.cleanup()
    assert not os.path.exists(png)


def _find_ffmpeg():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


_FFMPEG = _find_ffmpeg()


@pytest.mark.skipif(_FFMPEG is None, reason="ffmpeg не найден в окружении")
def test_real_ffmpeg_smoke(tmp_path):
    """Короткий реальный прогон (без сети): картинка-база + плашка → mp4."""
    w, h, fps, dur = 64, 48, 10, 0.5
    base_img = np.full((h, w, 3), 100, dtype=np.uint8)
    base = _StaticImage(base_img, end=dur)
    sub = _DynLayer(np.full((10, 10, 3), 250, dtype=np.uint8), mask=np.ones((10, 10), np.float32),
                    start=0.0, end=1.0, pos=(5, 5))
    clip = _Composite([base, sub], size=(w, h), duration=dur)
    out = str(tmp_path / "scene.mp4")
    ok = gs_compose.render_scene_fast(clip, out, fps, ffmpeg_exe=_FFMPEG, threads=1)
    assert ok
    assert os.path.exists(out)
    assert os.path.getsize(out) > 0
