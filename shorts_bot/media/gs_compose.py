# -*- coding: utf-8 -*-
"""Быстрый композит кадров сцены: оверлеи в Python, база и кодирование в ffmpeg.

Прежний путь (`CompositeVideoClip.write_videofile`) на каждый кадр декодирует
базовое видео в Python-moviepy, покадрово накладывает слои numpy-функцией
`drawing.blit` (копия всего кадра + float-умножения) и только затем отдаёт
кадр в ffmpeg. Для RU-ролика (~6 сцен по 8 с) это ~33 с на сцену при ~5 мс на
кадр собственно кодирования x264 (замеры — docs/RENDER_PROFILING.md).

Здесь база (готовый mp4 или картинка) подаётся в ffmpeg напрямую, а Python
формирует только RGBA-поток оверлеев (виньетка + субтитры/плашки/хук/CTA/
водяной знак) и отдаёт его вторым входом в фильтр `overlay`. Декодирование
базы, наложение и кодирование остаются в ffmpeg; рендер сцены ускоряется в
несколько раз при том же пресете/CRF и том же визуальном результате.

Переключатель — переменная окружения RENDER_FAST (по умолчанию включена:
"1"/"on"/"yes"/"true", а также пустое/нераспознанное значение; выключить —
"0"/"off"/"no"/"false"). При выключенной опции или если композит не
применим (например, база — не файл, а произвольный VideoClip, как в
build_anim_clip), `_render_scene` работает прежним путём moviepy.
"""

import os
import subprocess
import tempfile

import numpy as np
from PIL import Image

from shorts_bot.infra.gs_settings import get_flag

#: Имя переменной окружения-переключателя быстрого композита.
FAST_COMPOSE_ENV = "RENDER_FAST"


def fast_compose_enabled():
    """Включён ли быстрый ffmpeg-композит (RENDER_FAST, по умолчанию да)."""
    return bool(get_flag(FAST_COMPOSE_ENV))


def _alpha8(mask):
    """Маска moviepy (float 0..1 или uint8 0/1) → uint8 0..255."""
    arr = np.asarray(mask)
    return np.rint(np.clip(arr.astype(np.float32), 0.0, 1.0) * 255.0).astype(np.uint8)


def _rgb_u8(img):
    """Кадр слоя moviepy → uint8 RGB (H, W, 3)."""
    arr = np.asarray(img)
    if arr.ndim == 2:
        arr = np.dstack([arr, arr, arr])
    arr = arr[:, :, :3]
    if arr.dtype != np.uint8:
        arr = np.clip(arr, 0, 255).astype(np.uint8)
    return arr


def _resolve_pos(layer, ct, frame_h, frame_w, img_h, img_w):
    """Позиция (x, y) слоя в кадре — та же логика, что VideoClip.blit_on."""
    pos = layer.pos(ct) if callable(layer.pos) else layer.pos
    if isinstance(pos, str):
        pos = {"center": ["center", "center"], "left": ["left", "center"],
               "right": ["right", "center"], "top": ["center", "top"],
               "bottom": ["center", "bottom"]}[pos]
    else:
        pos = list(pos)
    if getattr(layer, "relative_pos", False):
        for i, dim in enumerate([frame_w, frame_h]):
            if not isinstance(pos[i], str):
                pos[i] = dim * pos[i]
    if isinstance(pos[0], str):
        pos[0] = {"left": 0, "center": (frame_w - img_w) / 2.0,
                  "right": frame_w - img_w}[pos[0]]
    if isinstance(pos[1], str):
        pos[1] = {"top": 0, "center": (frame_h - img_h) / 2.0,
                  "bottom": frame_h - img_h}[pos[1]]
    return int(pos[0]), int(pos[1])


def _is_active(layer, t):
    """Активен ли слой в момент t (как Clip.is_playing)."""
    start = float(getattr(layer, "start", 0.0) or 0.0)
    end = getattr(layer, "end", None)
    return (t >= start) and ((end is None) or (t < float(end)))


def _is_fullframe_static(layer, size, duration):
    """Ведущий слой — статичная полноэкранная картинка на весь ролик?"""
    img = getattr(layer, "img", None)
    if img is None or not hasattr(img, "shape"):
        return False
    start = float(getattr(layer, "start", 0.0) or 0.0)
    end = getattr(layer, "end", None)
    if start > 1e-9:
        return False
    if end is not None and float(end) < duration - 1e-6:
        return False
    if tuple(int(v) for v in layer.size) != size:
        return False
    return True


class SceneCompositor:
    """Готовит RGBA-поток оверлеев поверх базового видео/картинки.

    Создаётся через `build_compositor(clip, fps)`; None — быстрый путь не
    применим, нужен прежний moviepy-рендер.
    """

    def __init__(self, base, layers, size, duration, fps):
        self.base = base
        self.layers = list(layers)
        self.size = (int(size[0]), int(size[1]))
        self.duration = float(duration)
        self.fps = int(fps)
        self._pseudo = []  # временные файлы (png базы), удаляются в cleanup()

    def frame_count(self):
        """Сколько кадров отдал бы moviepy: len(np.arange(0, duration, 1/fps))."""
        return len(np.arange(0, self.duration, 1.0 / self.fps))

    def _prepare(self):
        """Разложить слои: ведущие статические полноэкранные → шаблон RGBA."""
        rest = list(self.layers)
        leading = []
        while rest and _is_fullframe_static(rest[0], self.size, self.duration):
            leading.append(rest.pop(0))
        self._dynamic = rest
        w, h = self.size
        canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        for layer in leading:
            img = _rgb_u8(layer.get_frame(0))
            mask = layer.mask
            if mask is not None:
                a8 = _alpha8(mask.get_frame(0))
                patch = np.dstack([img, a8])
            else:
                patch = np.dstack([img, np.full((h, w), 255, np.uint8)])
            canvas = Image.alpha_composite(canvas, Image.fromarray(np.ascontiguousarray(patch), "RGBA"))
        self._template_frame = np.array(canvas)

    def _draw_layer(self, ov, layer, t):
        ct = t - float(getattr(layer, "start", 0.0) or 0.0)
        img = _rgb_u8(layer.get_frame(ct))
        mask = layer.mask.get_frame(ct) if getattr(layer, "mask", None) is not None else None
        if mask is not None and (img.shape[0] != int(mask.shape[0]) or img.shape[1] != int(mask.shape[1])):
            img = np.asarray(layer.fill_array(img, mask.shape))
        hi, wi = img.shape[:2]
        hf, wf = ov.shape[:2]
        xp, yp = _resolve_pos(layer, ct, hf, wf, hi, wi)
        xp1 = max(0, xp)
        yp1 = max(0, yp)
        xp2 = min(wf, xp + wi)
        yp2 = min(hf, yp + hi)
        x1 = max(0, -xp)
        y1 = max(0, -yp)
        x2 = min(wi, wf - xp)
        y2 = min(hi, hf - yp)
        if xp2 <= xp1 or yp2 <= yp1 or x2 <= x1 or y2 <= y1:
            return
        region = ov[yp1:yp2, xp1:xp2]
        patch = img[y1:y2, x1:x2]
        if mask is None:
            region[..., :3] = patch
            region[..., 3] = 255
            return
        a8 = _alpha8(np.asarray(mask)[y1:y2, x1:x2])
        src = np.dstack([patch, a8])
        bg = Image.fromarray(np.ascontiguousarray(region), "RGBA")
        fg = Image.fromarray(np.ascontiguousarray(src), "RGBA")
        comp = np.asarray(Image.alpha_composite(bg, fg))
        region[...] = comp

    def iter_overlay_frames(self):
        """Генератор RGBA-кадров оверлея (H, W, 4), по одному на кадр сцены."""
        self._prepare()
        for t in np.arange(0, self.duration, 1.0 / self.fps):
            ov = self._template_frame.copy()
            for layer in self._dynamic:
                if _is_active(layer, t):
                    self._draw_layer(ov, layer, float(t))
            yield ov

    def base_input_args(self):
        """Аргументы ffmpeg для входа-базы."""
        base = self.base
        filename = getattr(base, "filename", None)
        img = getattr(base, "img", None)
        if filename and os.path.exists(str(filename)):
            return ["-i", str(filename)]
        if img is not None and hasattr(img, "shape"):
            fd, tmp_png = tempfile.mkstemp(suffix=".png", prefix="fast_base_")
            os.close(fd)
            Image.fromarray(np.ascontiguousarray(_rgb_u8(img))).save(tmp_png)
            self._pseudo.append(tmp_png)
            return (["-loop", "1", "-framerate", str(self.fps), "-t", f"{self.duration:.6f}",
                     "-i", tmp_png])
        raise ValueError("база композита не является файлом или картинкой")

    def ffmpeg_command(self, output_path, ffmpeg_exe="ffmpeg", threads=None):
        """Полная команда ffmpeg для быстрого композита."""
        w, h = self.size
        base_args = self.base_input_args()
        n_frames = self.frame_count()
        if threads is None:
            threads = os.cpu_count() or 1
        graph = "[0:v]scale={w}:{h},setsar=1[b];[b][1:v]overlay=0:0:format=rgb,format=yuv420p[v]".format(w=w, h=h)
        cmd = [str(ffmpeg_exe), "-y", "-hide_banner", "-loglevel", "error", "-nostats"]
        cmd += base_args
        cmd += ["-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{w}x{h}", "-r", str(self.fps), "-i", "-"]
        cmd += ["-filter_complex", graph, "-map", "[v]", "-an",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
                "-pix_fmt", "yuv420p", "-threads", str(threads),
                "-frames:v", str(n_frames), "-r", str(self.fps), str(output_path)]
        return cmd

    def cleanup(self):
        for path in self._pseudo:
            try:
                os.remove(path)
            except OSError:
                pass
        self._pseudo = []


def build_compositor(clip, fps, size=None):
    """Собрать SceneCompositor для clip или вернуть None, если не применимо.

    Применимо, когда clip — CompositeVideoClip с созданным фоном (первый
    слой списка — полноэкранная непрозрачная база: VideoFileClip или
    ImageClip), все слои — растровые VideoClip/ImageClip без ismask.
    """
    clips = list(getattr(clip, "clips", None) or [])
    if not clips:
        return None
    if not getattr(clip, "created_bg", False):
        return None
    # Внимание: у CompositeVideoClip атрибут clip.mask — производный композит
    # масок слоёв (moviepy 1.0.3); make_frame его не использует, поэтому
    # проверяется только ismask самого клипа.
    if getattr(clip, "ismask", False):
        return None
    duration = getattr(clip, "duration", None)
    if not duration or float(duration) <= 0:
        return None
    duration = float(duration)
    frame_size = tuple(int(v) for v in size) if size is not None else tuple(int(v) for v in clip.size)
    base = clips[0]
    if getattr(base, "ismask", False) or getattr(base, "mask", None) is not None:
        return None
    if getattr(base, "size", None) is None or tuple(int(v) for v in base.size) != frame_size:
        return None
    if float(getattr(base, "start", 0.0) or 0.0) > 1e-9:
        return None
    end = getattr(base, "end", None)
    if end is None or float(end) < duration - 1e-6:
        return None
    # база должна быть файлом или картинкой, а не «пустым» ColorClip
    if not (getattr(base, "filename", None) or getattr(base, "img", None) is not None):
        return None
    if not hasattr(base, "pos"):
        return None
    # позиция базы — полноэкранная: левый/верхний угол кадра
    try:
        pos = base.pos(0) if callable(base.pos) else base.pos
    except Exception:
        return None
    if isinstance(pos, str):
        pos = {"center": ["center", "center"], "left": ["left", "center"],
               "right": ["right", "center"], "top": ["center", "top"],
               "bottom": ["center", "bottom"]}[pos]
    pos = list(pos)
    if pos[0] not in ("center", "left", 0) or pos[1] not in ("top", "center", 0):
        return None
    for layer in clips[1:]:
        if getattr(layer, "ismask", False):
            return None
        if not (hasattr(layer, "get_frame") and hasattr(layer, "pos") and hasattr(layer, "mask")):
            return None
    return SceneCompositor(base, clips[1:], frame_size, duration, int(fps))


def render_scene_fast(clip, path, fps, ffmpeg_exe="ffmpeg", threads=None):
    """Записать сцену быстрым путём; вернуть True при успехе, False — неприменимо."""
    comp = build_compositor(clip, fps)
    if comp is None:
        return False
    cmd = comp.ffmpeg_command(path, ffmpeg_exe=ffmpeg_exe, threads=threads)
    proc = None
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            for frame in comp.iter_overlay_frames():
                if proc.stdin is not None:
                    proc.stdin.write(np.ascontiguousarray(frame).tobytes())
            if proc.stdin is not None:
                proc.stdin.close()
            stderr = proc.stderr.read().decode("utf-8", "ignore") if proc.stderr is not None else ""
            rc = proc.wait()
        except BrokenPipeError:
            stderr = proc.stderr.read().decode("utf-8", "ignore") if proc.stderr is not None else ""
            rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"ffmpeg быстрого композита завершился с кодом {rc}: {stderr[-400:]}")
        return True
    finally:
        comp.cleanup()
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
