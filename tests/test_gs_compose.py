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
import sys
import tempfile
import unittest
from unittest import mock

import numpy as np

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tests._stubs import install_moviepy_stub  # noqa: E402
install_moviepy_stub()

from shorts_bot.media import gs_compose, gs_render  # noqa: E402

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


class TestFastSwitch(unittest.TestCase):
    def test_default_on(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RENDER_FAST", None)
            self.assertTrue(gs_compose.fast_compose_enabled())

    def test_values(self):
        for val, expected in (("0", False), ("off", False), ("no", False), ("false", False),
                              ("1", True), ("on", True), ("yes", True), ("true", True)):
            with mock.patch.dict(os.environ, {"RENDER_FAST": val}, clear=False):
                self.assertEqual(gs_compose.fast_compose_enabled(), expected, val)


class _WriteClip:
    def __init__(self):
        self.clips = []
        self.write_videofile = mock.Mock()
        self.closed = False

    def close(self):
        self.closed = True


class TestRenderSceneChoice(unittest.TestCase):
    def test_fast_path_skips_moviepy(self):
        clip = _WriteClip()
        with mock.patch.dict(os.environ, {"RENDER_FAST": "1"}, clear=False), \
                mock.patch.object(gs_render, "render_scene_fast", return_value=True) as fast, \
                mock.patch.object(gs_render, "write_videofile", create=True) as wv:
            gs_render._render_scene(clip, "out.mp4")
        fast.assert_called_once()
        self.assertEqual(fast.call_args[0][1], "out.mp4")
        self.assertEqual(fast.call_args[0][2], gs_render.RENDER_FPS)
        wv.assert_not_called()
        clip.write_videofile.assert_not_called()
        self.assertTrue(clip.closed)

    def test_fast_disabled_uses_old_path(self):
        clip = _WriteClip()
        with mock.patch.dict(os.environ, {"RENDER_FAST": "0"}, clear=False), \
                mock.patch.object(gs_render, "render_scene_fast") as fast:
            gs_render._render_scene(clip, "out.mp4")
        fast.assert_not_called()
        clip.write_videofile.assert_called_once()
        self.assertEqual(clip.write_videofile.call_args[0][0], "out.mp4")
        self.assertEqual(clip.write_videofile.call_args[1]["fps"], gs_render.RENDER_FPS)
        self.assertTrue(clip.closed)

    def test_not_applicable_falls_back(self):
        clip = _WriteClip()
        with mock.patch.dict(os.environ, {"RENDER_FAST": "1"}, clear=False), \
                mock.patch.object(gs_render, "render_scene_fast", return_value=False):
            gs_render._render_scene(clip, "out.mp4")
        clip.write_videofile.assert_called_once()

    def test_fast_failure_falls_back(self):
        clip = _WriteClip()
        with mock.patch.dict(os.environ, {"RENDER_FAST": "1"}, clear=False), \
                mock.patch.object(gs_render, "render_scene_fast", side_effect=RuntimeError("ffmpeg упал")):
            gs_render._render_scene(clip, "out.mp4")
        clip.write_videofile.assert_called_once()
        self.assertTrue(clip.closed)


class TestBuildCompositor(unittest.TestCase):
    def setUp(self):
        self.base = _VideoBase("base.mp4")
        self.clip = _Composite([self.base, _vignette(np.zeros((H, W), dtype=np.float32))])

    def test_applicable(self):
        comp = gs_compose.build_compositor(self.clip, FPS)
        self.assertIsNotNone(comp)
        self.assertEqual(comp.size, (W, H))
        self.assertEqual(comp.frame_count(), len(np.arange(0, DUR, 1.0 / FPS)))

    def test_not_applicable_cases(self):
        self.assertIsNone(gs_compose.build_compositor(object(), FPS))
        self.assertIsNone(gs_compose.build_compositor(_Composite([self.base], created_bg=False), FPS))
        self.assertIsNone(gs_compose.build_compositor(_Composite([self.base], ismask=True), FPS))

    def test_base_must_be_fullframe_opaque_file_or_image(self):
        masked = _VideoBase("base.mp4")
        masked.mask = _Mask(np.zeros((H, W)))
        self.assertIsNone(gs_compose.build_compositor(_Composite([masked]), FPS))
        shifted = _VideoBase("base.mp4")
        shifted.start = 0.1
        self.assertIsNone(gs_compose.build_compositor(_Composite([shifted]), FPS))
        short = _VideoBase("base.mp4", end=0.1)
        self.assertIsNone(gs_compose.build_compositor(_Composite([short]), FPS))
        wrong_size = _VideoBase("base.mp4", size=(W + 2, H + 2))
        self.assertIsNone(gs_compose.build_compositor(_Composite([wrong_size]), FPS))

        class _EmptyBase(_VideoBase):
            def __init__(self):
                super().__init__(None)
                self.filename = None

        self.assertIsNone(gs_compose.build_compositor(_Composite([_EmptyBase()]), FPS))
        offscreen = _VideoBase("base.mp4", pos=(lambda t: (5, 0)))
        self.assertIsNone(gs_compose.build_compositor(_Composite([offscreen]), FPS))

    def test_image_base_is_applicable(self):
        img_base = _StaticImage(np.zeros((H, W, 3), dtype=np.uint8), end=None)
        img_base.end = DUR
        comp = gs_compose.build_compositor(_Composite([img_base]), FPS)
        self.assertIsNotNone(comp)

    def test_mask_layer_ismask_rejected(self):
        bad = _DynLayer(np.zeros((2, 2, 3), np.uint8))
        bad.ismask = True
        self.assertIsNone(gs_compose.build_compositor(_Composite([self.base, bad]), FPS))


class TestCompositorFrames(unittest.TestCase):
    def _comp(self, layers, mask_alpha=None):
        if mask_alpha is None:
            mask_alpha = np.zeros((H, W), dtype=np.float32)
        clips = [_VideoBase("base.mp4"), _vignette(mask_alpha)] + layers
        comp = gs_compose.build_compositor(_Composite(clips), FPS)
        self.assertIsNotNone(comp)
        return comp

    def test_vignette_template(self):
        alpha = np.zeros((H, W), dtype=np.float32)
        alpha[0, :] = 0.4
        alpha[:, 0] = 0.2
        comp = self._comp([], mask_alpha=alpha)
        frames = list(comp.iter_overlay_frames())
        self.assertEqual(len(frames), comp.frame_count())
        for fr in frames:
            self.assertEqual(fr.shape, (H, W, 4))
            self.assertEqual(int(fr[0, 5, 3]), int(round(0.4 * 255)))
            self.assertEqual(int(fr[5, 0, 3]), int(round(0.2 * 255)))
            self.assertEqual(int(fr[5, 5, 3]), 0)
            self.assertTrue((fr[..., :3] == 0).all())

    def test_subtitle_active_only_in_its_window(self):
        img = np.full((4, 6, 3), (200, 100, 50), dtype=np.uint8)
        mask = np.full((4, 6), 1.0, dtype=np.float32)
        sub = _DynLayer(img, mask=mask, start=0.1, end=0.3, pos=("center", 0.5), relative_pos=True)
        comp = self._comp([sub])
        frames = list(comp.iter_overlay_frames())
        times = np.arange(0, DUR, 1.0 / FPS)
        x = (W - 6) // 2
        y = int(0.5 * H)
        for t, fr in zip(times, frames, strict=True):
            active = 0.1 <= t < 0.3
            alpha = int(fr[y + 1, x + 1, 3])
            rgb = fr[y + 1, x + 1, :3]
            if active:
                self.assertEqual(alpha, 255)
                self.assertEqual(tuple(int(v) for v in rgb), (200, 100, 50))
            else:
                self.assertEqual(alpha, 0)
                self.assertEqual(tuple(int(v) for v in rgb), (0, 0, 0))

    def test_alpha_over_vignette(self):
        alpha = np.full((H, W), 0.4, dtype=np.float32)
        img = np.full((4, 6, 3), (200, 100, 50), dtype=np.uint8)
        mask = np.full((4, 6), 0.5, dtype=np.float32)
        sub = _DynLayer(img, mask=mask, start=0.0, end=1.0, pos=(0, 0))
        comp = self._comp([sub], mask_alpha=alpha)
        fr = next(comp.iter_overlay_frames())
        sa = round(0.5 * 255) / 255.0
        da = round(0.4 * 255) / 255.0
        out_a = round((sa + da * (1 - sa)) * 255)
        self.assertLessEqual(abs(int(fr[0, 0, 3]) - out_a), 1)
        for c, src in enumerate((200, 100, 50)):
            expected = (src * sa + 0 * da * (1 - sa)) / (sa + da * (1 - sa))
            self.assertLessEqual(abs(int(fr[0, 0, c]) - expected), 2.0)

    def test_opaque_layer_without_mask_overwrites(self):
        img = np.full((4, 6, 3), (10, 20, 30), dtype=np.uint8)
        sub = _DynLayer(img, mask=None, start=0.0, end=1.0, pos=(2, 1))
        comp = self._comp([sub], mask_alpha=np.full((H, W), 0.4, dtype=np.float32))
        fr = next(comp.iter_overlay_frames())
        self.assertEqual(tuple(int(v) for v in fr[2, 3, :3]), (10, 20, 30))
        self.assertEqual(int(fr[2, 3, 3]), 255)
        # вне региона плашки — виньетка как была
        self.assertEqual(int(fr[0, 0, 3]), int(round(0.4 * 255)))

    def test_order_second_layer_on_top(self):
        img1 = np.full((4, 6, 3), (200, 0, 0), dtype=np.uint8)
        img2 = np.full((4, 6, 3), (0, 0, 200), dtype=np.uint8)
        l1 = _DynLayer(img1, mask=np.ones((4, 6), np.float32), start=0.0, end=1.0, pos=(0, 0))
        l2 = _DynLayer(img2, mask=np.ones((4, 6), np.float32), start=0.0, end=1.0, pos=(0, 0))
        comp = self._comp([l1, l2])
        fr = next(comp.iter_overlay_frames())
        self.assertEqual(tuple(int(v) for v in fr[0, 0, :3]), (0, 0, 200))

    def test_partially_offscreen_layer_clipped(self):
        img = np.full((4, 6, 3), (77, 88, 99), dtype=np.uint8)
        mask = np.ones((4, 6), np.float32)
        sub = _DynLayer(img, mask=mask, start=0.0, end=1.0, pos=(-2, -1))
        comp = self._comp([sub])
        fr = next(comp.iter_overlay_frames())
        # слой сдвинут на (-2,-1): видимая часть 4x3 в левом верхнем углу
        self.assertEqual(tuple(int(v) for v in fr[0, 0, :3]), (77, 88, 99))
        self.assertEqual(int(fr[0, 0, 3]), 255)
        self.assertEqual(int(fr[3, 0, 3]), 0)
        self.assertEqual(int(fr[0, 4, 3]), 0)

    def test_relative_pos(self):
        img = np.full((2, 2, 3), (1, 2, 3), dtype=np.uint8)
        sub = _DynLayer(img, mask=np.ones((2, 2), np.float32), start=0.0, end=1.0,
                        pos=(0.5, 0.5), relative_pos=True)
        comp = self._comp([sub])
        fr = next(comp.iter_overlay_frames())
        self.assertEqual(int(fr[H // 2 + 1, W // 2 + 1, 3]), 255)
        self.assertEqual(int(fr[H // 2 - 1, W // 2 - 1, 3]), 0)

    def test_mask_larger_than_image_uses_fill_array(self):
        img = np.full((2, 2, 3), (9, 9, 9), dtype=np.uint8)
        mask = np.ones((4, 3), np.float32)
        sub = _DynLayer(img, filled=mask, start=0.0, end=1.0, pos=(0, 0))
        comp = self._comp([sub])
        fr = next(comp.iter_overlay_frames())
        # заполненные до размера маски пиксели moviepy заполняет единицами
        self.assertEqual(tuple(int(v) for v in fr[3, 2, :3]), (1, 1, 1))
        self.assertEqual(int(fr[3, 2, 3]), 255)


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


class TestFfmpegCommandAndStream(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="gs_compose_test_")
        self.base_path = os.path.join(self._tmp, "base.mp4")
        with open(self.base_path, "wb") as fh:
            fh.write(b"fake")

    def tearDown(self):
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _clip(self, base=None):
        base = base or _VideoBase(self.base_path)
        img = np.full((4, 6, 3), (200, 100, 50), dtype=np.uint8)
        sub = _DynLayer(img, mask=np.ones((4, 6), np.float32), start=0.0, end=1.0, pos=(0, 0))
        return _Composite([base, sub])

    def test_command_contains_expected_ffmpeg_options(self):
        comp = gs_compose.build_compositor(self._clip(), FPS)
        cmd = comp.ffmpeg_command("scene.mp4", ffmpeg_exe="ff", threads=4)
        s = " ".join(cmd)
        self.assertEqual(cmd[0], "ff")
        self.assertIn(f"-i {self.base_path}", s)
        self.assertIn("-f rawvideo -pix_fmt rgba -s 20x12 -r 10 -i -", s)
        self.assertIn("overlay=0:0:format=rgb", s)
        self.assertIn("-c:v libx264 -preset veryfast -crf 16 -pix_fmt yuv420p", s)
        self.assertIn("-threads 4", s)
        self.assertIn("-frames:v 5", s)
        self.assertIn("-an", s)
        self.assertEqual(cmd[-1], "scene.mp4")

    def test_render_scene_fast_streams_frames(self):
        clip = self._clip()
        proc = _FakeProc()
        with mock.patch.object(gs_compose.subprocess, "Popen", return_value=proc) as popen:
            ok = gs_compose.render_scene_fast(clip, "scene.mp4", FPS, ffmpeg_exe="ff", threads=2)
        self.assertTrue(ok)
        popen.assert_called_once()
        args, kwargs = popen.call_args
        self.assertEqual(kwargs.get("stdin"), subprocess.PIPE)
        self.assertIn("ff", args[0])
        written = proc.stdin.written
        comp = gs_compose.build_compositor(clip, FPS)
        self.assertEqual(len(written), comp.frame_count() * W * H * 4)
        # первый кадр: в левом верхнем углу плашка (200,100,50), alpha 255
        px = np.frombuffer(written[: W * H * 4], dtype=np.uint8).reshape(H, W, 4)
        self.assertEqual(tuple(int(v) for v in px[0, 0]), (200, 100, 50, 255))

    def test_render_scene_fast_not_applicable(self):
        with mock.patch.object(gs_compose.subprocess, "Popen") as popen:
            self.assertFalse(gs_compose.render_scene_fast(object(), "scene.mp4", FPS))
        popen.assert_not_called()

    def test_render_scene_fast_nonzero_exit_raises(self):
        clip = self._clip()
        proc = _FakeProc(rc=1, stderr="ошибка ffmpeg".encode("utf-8"))
        with mock.patch.object(gs_compose.subprocess, "Popen", return_value=proc):
            with self.assertRaises(RuntimeError):
                gs_compose.render_scene_fast(clip, "scene.mp4", FPS, ffmpeg_exe="ff")

    def test_image_base_creates_temp_png_and_cleans_up(self):
        img_base = _StaticImage(np.zeros((H, W, 3), dtype=np.uint8))
        img_base.end = DUR
        comp = gs_compose.build_compositor(_Composite([img_base]), FPS)
        args = comp.base_input_args()
        self.assertEqual(args[0], "-loop")
        png = args[args.index("-i") + 1]
        self.assertTrue(os.path.exists(png))
        comp.cleanup()
        self.assertFalse(os.path.exists(png))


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


@unittest.skipUnless(_FFMPEG, "ffmpeg не найден в окружении")
class TestRealFfmpegSmoke(unittest.TestCase):
    """Короткий реальный прогон (без сети): картинка-база + плашка → mp4."""

    def test_smoke(self):
        w, h, fps, dur = 64, 48, 10, 0.5
        base_img = np.full((h, w, 3), 100, dtype=np.uint8)
        base = _StaticImage(base_img, end=dur)
        sub = _DynLayer(np.full((10, 10, 3), 250, dtype=np.uint8), mask=np.ones((10, 10), np.float32),
                        start=0.0, end=1.0, pos=(5, 5))
        clip = _Composite([base, sub], size=(w, h), duration=dur)
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "scene.mp4")
            ok = gs_compose.render_scene_fast(clip, out, fps, ffmpeg_exe=_FFMPEG, threads=1)
            self.assertTrue(ok)
            self.assertTrue(os.path.exists(out))
            self.assertGreater(os.path.getsize(out), 0)


if __name__ == "__main__":
    unittest.main()
