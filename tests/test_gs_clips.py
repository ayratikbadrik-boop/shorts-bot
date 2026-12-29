# -*- coding: utf-8 -*-
"""Unit-тесты gs_clips: env/sanitize, safe_videoclip, zoompan fallback,
image cache, prepare_image, prepare_audio, tease, overlays.

moviepy подменяется заглушкой из tests/_stubs.py (unittest discover не читает
conftest.py), поэтому install_moviepy_stub() вызывается до импорта gs_clips.
"""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from PIL import Image

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tests._stubs import install_moviepy_stub  # noqa: E402

install_moviepy_stub()

from shorts_bot.media import gs_clips  # noqa: E402
from shorts_bot.infra import gs_cache  # noqa: E402
from shorts_bot.infra.gs_errors import ImageFrameFailed  # noqa: E402


def _png_bytes(size=(64, 64), color=(10, 20, 30)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


class _TmpBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))


class TestEnvFloat(unittest.TestCase):
    def test_unset_returns_default(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("_GS_TEST_FLOAT_X", None)
            self.assertEqual(gs_clips._env_float("_GS_TEST_FLOAT_X", 1.25), 1.25)

    def test_valid_value_parsed(self):
        with mock.patch.dict(os.environ, {"_GS_TEST_FLOAT_X": "2.5"}):
            self.assertEqual(gs_clips._env_float("_GS_TEST_FLOAT_X", 0.0), 2.5)

    def test_negative_and_integer_strings(self):
        with mock.patch.dict(os.environ, {"_GS_TEST_FLOAT_X": "-3"}):
            self.assertEqual(gs_clips._env_float("_GS_TEST_FLOAT_X", 0.0), -3.0)

    def test_blank_returns_default(self):
        for raw in ("", "   "):
            with mock.patch.dict(os.environ, {"_GS_TEST_FLOAT_X": raw}):
                self.assertEqual(gs_clips._env_float("_GS_TEST_FLOAT_X", 0.4), 0.4)

    def test_invalid_returns_default(self):
        with mock.patch.dict(os.environ, {"_GS_TEST_FLOAT_X": "abc"}):
            self.assertEqual(gs_clips._env_float("_GS_TEST_FLOAT_X", 0.4), 0.4)


class TestSanitizePrompt(unittest.TestCase):
    def test_replaces_capitalized_name_sequence(self):
        out = gs_clips._sanitize_prompt("Иван Петров и Пётр Сидоров пошли")
        self.assertEqual(out, "известный человек и известный человек пошли")

    def test_removes_years_and_collapses_spaces(self):
        self.assertEqual(gs_clips._sanitize_prompt("В 2020 году это было"),
                         "В году это было")

    def test_removes_all_years(self):
        self.assertEqual(gs_clips._sanitize_prompt("1999 2024"), "")

    def test_plain_text_unchanged(self):
        self.assertEqual(gs_clips._sanitize_prompt("кот на крыше"),
                         "кот на крыше")

    def test_empty_none_and_non_string(self):
        self.assertEqual(gs_clips._sanitize_prompt(""), "")
        self.assertEqual(gs_clips._sanitize_prompt("   "), "   ")
        self.assertIsNone(gs_clips._sanitize_prompt(None))
        self.assertEqual(gs_clips._sanitize_prompt(123), 123)

    def test_latin_name_sequence(self):
        self.assertEqual(gs_clips._sanitize_prompt("Elon Musk flew"),
                         "известный человек flew")


class _FakeClip:
    def __init__(self, duration=10.0, w=1080, h=1920, close_side_effect=None):
        self.duration = duration
        self.w = w
        self.h = h
        self.close_calls = 0
        self._close_side_effect = close_side_effect

    def close(self, *a, **k):
        self.close_calls += 1
        if self._close_side_effect is not None:
            raise self._close_side_effect


class TestSafeVideoclip(_TmpBase):
    def _file(self, data=b"x", name="clip.mp4"):
        p = os.path.join(self.tmp, name)
        with open(p, "wb") as f:
            f.write(data)
        return p

    def test_missing_file_without_fallback_raises(self):
        with self.assertRaises(RuntimeError) as cm:
            gs_clips.safe_videoclip(os.path.join(self.tmp, "nope.mp4"),
                                    label="видео")
        self.assertIn("видео: файл не существует", str(cm.exception))

    def test_missing_file_with_fallback_returns_imageclip(self):
        sentinel = object()
        with mock.patch.object(gs_clips, "ImageClip",
                               return_value=sentinel) as m_ic:
            out = gs_clips.safe_videoclip(
                os.path.join(self.tmp, "nope.mp4"),
                fallback_image="fall.png", label="v")
        self.assertIs(out, sentinel)
        m_ic.assert_called_once_with("fall.png")

    def test_empty_file_falls_back_or_raises(self):
        p = self._file(b"")
        sentinel = object()
        with mock.patch.object(gs_clips, "VideoFileClip") as m_vfc, \
             mock.patch.object(gs_clips, "ImageClip", return_value=sentinel):
            out = gs_clips.safe_videoclip(p, fallback_image="f.png")
        self.assertIs(out, sentinel)
        m_vfc.assert_not_called()

        sentinel2 = object()
        with mock.patch.object(gs_clips, "VideoFileClip") as m_vfc2, \
             mock.patch.object(gs_clips, "ImageClip", return_value=sentinel2):
            with self.assertRaises(RuntimeError) as cm:
                gs_clips.safe_videoclip(p, label="v")
        self.assertIn("файл пуст (0 байт)", str(cm.exception))
        m_vfc2.assert_not_called()

    def test_getsize_oserror_treated_as_empty(self):
        p = self._file(b"x")
        with mock.patch.object(gs_clips.os.path, "exists", return_value=True), \
             mock.patch.object(gs_clips.os.path, "getsize",
                               side_effect=OSError("denied")):
            with self.assertRaises(RuntimeError) as cm:
                gs_clips.safe_videoclip(p, label="v")
        self.assertIn("файл пуст (0 байт)", str(cm.exception))

    def test_two_open_failures_sleep_once_then_raise(self):
        p = self._file(b"x")
        with mock.patch.object(gs_clips, "VideoFileClip",
                               side_effect=RuntimeError("bad")) as m_vfc, \
             mock.patch.object(gs_clips.time, "sleep") as m_sleep:
            with self.assertRaises(RuntimeError) as cm:
                gs_clips.safe_videoclip(p, label="v")
        msg = str(cm.exception)
        self.assertIn("не открылся за 2 попытки", msg)
        self.assertIn("RuntimeError: bad", msg)
        self.assertEqual(m_vfc.call_count, 2)
        m_sleep.assert_called_once_with(0.3)

    def test_two_open_failures_with_fallback_returns_imageclip(self):
        p = self._file(b"x")
        sentinel = object()
        with mock.patch.object(gs_clips, "VideoFileClip",
                               side_effect=RuntimeError("bad")), \
             mock.patch.object(gs_clips.time, "sleep") as m_sleep, \
             mock.patch.object(gs_clips, "ImageClip",
                               return_value=sentinel) as m_ic:
            out = gs_clips.safe_videoclip(p, fallback_image="f.png")
        self.assertIs(out, sentinel)
        m_ic.assert_called_once_with("f.png")
        m_sleep.assert_called_once_with(0.3)

    def test_broken_clip_duration_calls_close_and_falls_back(self):
        p = self._file(b"x")
        for kw in ({"duration": 0.0}, {"duration": -1.0},
                   {"w": 0}, {"h": 0}):
            clip = _FakeClip(**kw)
            sentinel = object()
            with mock.patch.object(gs_clips, "VideoFileClip",
                                   return_value=clip), \
                 mock.patch.object(gs_clips, "ImageClip",
                                   return_value=sentinel):
                out = gs_clips.safe_videoclip(p, fallback_image="f.png")
            self.assertIs(out, sentinel, msg=kw)
            self.assertEqual(clip.close_calls, 1, msg=kw)

    def test_broken_clip_without_fallback_raises(self):
        p = self._file(b"x")
        clip = _FakeClip(duration=0.0)
        with mock.patch.object(gs_clips, "VideoFileClip", return_value=clip):
            with self.assertRaises(RuntimeError) as cm:
                gs_clips.safe_videoclip(p, label="v")
        self.assertIn("битый клип", str(cm.exception))
        self.assertEqual(clip.close_calls, 1)

    def test_valid_clip_close_is_idempotent(self):
        p = self._file(b"x")
        clip = _FakeClip(duration=10.0)
        with mock.patch.object(gs_clips, "VideoFileClip", return_value=clip):
            out = gs_clips.safe_videoclip(p)
        self.assertIs(out, clip)
        out.close()
        out.close()
        out.close()
        self.assertEqual(clip.close_calls, 1)

    def test_close_exceptions_are_swallowed_and_called_once(self):
        p = self._file(b"x")
        clip = _FakeClip(close_side_effect=RuntimeError("fail"))
        with mock.patch.object(gs_clips, "VideoFileClip", return_value=clip):
            out = gs_clips.safe_videoclip(p)
        out.close()
        out.close()
        self.assertEqual(clip.close_calls, 1)


class TestZoompanBase(unittest.TestCase):
    def test_success_resets_fails(self):
        with mock.patch.object(gs_clips, "_STILL_MOTION_AVAILABLE", True), \
             mock.patch.object(gs_clips, "_STILL_MOTION_FAILS", 2), \
             mock.patch.object(gs_clips, "_zoompan_base_still_motion") as m_sm, \
             mock.patch.object(gs_clips, "_zoompan_base_ffmpeg") as m_ff:
            gs_clips._zoompan_base("img.png", 2.0, 0, "out.mp4")
        self.assertEqual(gs_clips._STILL_MOTION_FAILS, 0)
        m_sm.assert_called_once_with("img.png", 2.0, 0, "out.mp4")
        m_ff.assert_not_called()

    def test_three_failures_disable_still_motion_until_reset(self):
        with mock.patch.object(gs_clips, "_STILL_MOTION_AVAILABLE", True), \
             mock.patch.object(gs_clips, "_STILL_MOTION_FAILS", 0), \
             mock.patch.object(gs_clips, "_zoompan_base_still_motion",
                               side_effect=RuntimeError("x")) as m_sm, \
             mock.patch.object(gs_clips, "_zoompan_base_ffmpeg") as m_ff:
            for _ in range(3):
                gs_clips._zoompan_base("img.png", 2.0, 0, "out.mp4")
            self.assertEqual(gs_clips._STILL_MOTION_FAILS, 3)
            self.assertEqual(m_sm.call_count, 3)
            self.assertEqual(m_ff.call_count, 3)
            gs_clips._zoompan_base("img.png", 2.0, 1, "out.mp4")
            self.assertEqual(m_sm.call_count, 3)   # больше не пробуем
            self.assertEqual(m_ff.call_count, 4)
            self.assertEqual(gs_clips._STILL_MOTION_FAILS, 3)

            gs_clips.reset_still_motion_fails()
            self.assertEqual(gs_clips._STILL_MOTION_FAILS, 0)
            gs_clips._zoompan_base("img.png", 2.0, 2, "out.mp4")
            self.assertEqual(m_sm.call_count, 4)   # после сброса пробуем снова
            self.assertEqual(gs_clips._STILL_MOTION_FAILS, 1)

    def test_failures_below_threshold_not_reset(self):
        with mock.patch.object(gs_clips, "_STILL_MOTION_AVAILABLE", True), \
             mock.patch.object(gs_clips, "_STILL_MOTION_FAILS", 1), \
             mock.patch.object(gs_clips, "_zoompan_base_still_motion",
                               side_effect=RuntimeError("x")), \
             mock.patch.object(gs_clips, "_zoompan_base_ffmpeg") as m_ff:
            gs_clips._zoompan_base("img.png", 2.0, 0, "out.mp4")
            self.assertEqual(gs_clips._STILL_MOTION_FAILS, 2)
            m_ff.assert_called_once()

    def test_unavailable_goes_straight_to_ffmpeg(self):
        with mock.patch.object(gs_clips, "_STILL_MOTION_AVAILABLE", False), \
             mock.patch.object(gs_clips, "_STILL_MOTION_FAILS", 0), \
             mock.patch.object(gs_clips, "_zoompan_base_still_motion") as m_sm, \
             mock.patch.object(gs_clips, "_zoompan_base_ffmpeg") as m_ff:
            gs_clips._zoompan_base("img.png", 2.0, 0, "out.mp4")
        m_sm.assert_not_called()
        m_ff.assert_called_once_with("img.png", 2.0, 0, "out.mp4")


class TestCachedImagePath(_TmpBase):
    def test_no_cache_dir_returns_none(self):
        with mock.patch.object(gs_clips, "IMAGE_CACHE_DIR", ""):
            self.assertIsNone(
                gs_clips._cached_image_path("p", "m", "s"))

    def test_path_uses_image_cache_key(self):
        cache_dir = os.path.join(self.tmp, "cache")
        with mock.patch.object(gs_clips, "IMAGE_CACHE_DIR", cache_dir):
            out = gs_clips._cached_image_path("промт", "мастер", "стиль")
        key = gs_clips.image_cache_key("промт", "мастер", "стиль")
        self.assertEqual(out, os.path.join(cache_dir, key + ".png"))
        self.assertRegex(key, r"^[0-9a-f]{16}$")
        self.assertTrue(os.path.isdir(cache_dir))

    def test_key_is_stable_and_depends_on_inputs(self):
        k1 = gs_clips.image_cache_key("p", "m", "s")
        k2 = gs_clips.image_cache_key("p", "m", "s")
        k3 = gs_clips.image_cache_key("p", "m", "s2")
        self.assertEqual(k1, k2)
        self.assertNotEqual(k1, k3)
        self.assertEqual(k1, gs_cache.image_cache_key("p", "m", "s"))

    def test_makedirs_failure_returns_none(self):
        cache_dir = os.path.join(self.tmp, "cache")
        with mock.patch.object(gs_clips, "IMAGE_CACHE_DIR", cache_dir), \
             mock.patch.object(gs_clips.os, "makedirs",
                               side_effect=OSError("denied")):
            self.assertIsNone(
                gs_clips._cached_image_path("p", "m", "s"))


class TestPrepareImage(_TmpBase):
    def _env(self, cache_dir=""):
        return [
            mock.patch.object(gs_clips, "PRE_CROP_W", 64),
            mock.patch.object(gs_clips, "PRE_CROP_H", 64),
            mock.patch.object(gs_clips, "IMAGE_CACHE_DIR", cache_dir),
        ]

    def test_ready_image_of_right_size_is_returned_as_is(self):
        img_path = os.path.join(self.tmp, "img3.png")
        Image.new("RGB", (64, 64), (1, 2, 3)).save(img_path)
        with mock.patch.object(gs_clips, "PRE_CROP_W", 64), \
             mock.patch.object(gs_clips, "PRE_CROP_H", 64), \
             mock.patch.object(gs_clips, "_flux_safe") as m_flux:
            out = gs_clips._prepare_image({"prompt": "x"}, 3, self.tmp,
                                          "style", "master", None)
        self.assertEqual(out, img_path)
        m_flux.assert_not_called()

    def test_ready_image_of_wrong_size_is_regenerated(self):
        img_path = os.path.join(self.tmp, "img3.png")
        Image.new("RGB", (32, 32), (1, 2, 3)).save(img_path)
        with mock.patch.object(gs_clips, "PRE_CROP_W", 64), \
             mock.patch.object(gs_clips, "PRE_CROP_H", 64), \
             mock.patch.object(gs_clips, "IMAGE_CACHE_DIR", ""), \
             mock.patch.object(gs_clips, "_flux_safe",
                               return_value=_png_bytes((32, 32))) as m_flux:
            out = gs_clips._prepare_image({"prompt": "кот"}, 3, self.tmp,
                                          "style", "master", None)
        self.assertEqual(out, img_path)
        m_flux.assert_called_once()
        with Image.open(out) as im:
            self.assertEqual(im.size, (64, 64))

    def test_reuse_image_copied_and_cropped_without_flux(self):
        reuse = os.path.join(self.tmp, "reuse.png")
        Image.new("RGB", (32, 32), (5, 6, 7)).save(reuse)
        with mock.patch.object(gs_clips, "PRE_CROP_W", 64), \
             mock.patch.object(gs_clips, "PRE_CROP_H", 64), \
             mock.patch.object(gs_clips, "_flux_safe") as m_flux:
            out = gs_clips._prepare_image({"prompt": "x"}, 4, self.tmp,
                                          "style", "master", reuse)
        self.assertEqual(out, os.path.join(self.tmp, "img4.png"))
        self.assertTrue(os.path.exists(out))
        with Image.open(out) as im:
            self.assertEqual(im.size, (64, 64))
        m_flux.assert_not_called()

    def test_cache_hit_copies_from_cache_without_flux(self):
        cache_dir = os.path.join(self.tmp, "cache")
        os.makedirs(cache_dir)
        scene = {"prompt": "Иван Петров на фоне"}
        style, master = "style", "master"
        san_prompt = gs_clips._sanitize_prompt(scene["prompt"])
        san_master = gs_clips._sanitize_prompt(master)
        key = gs_clips.image_cache_key(san_prompt, san_master, style)
        cache_file = os.path.join(cache_dir, key + ".png")
        Image.new("RGB", (64, 64), (9, 9, 9)).save(cache_file)
        with mock.patch.object(gs_clips, "PRE_CROP_W", 64), \
             mock.patch.object(gs_clips, "PRE_CROP_H", 64), \
             mock.patch.object(gs_clips, "IMAGE_CACHE_DIR", cache_dir), \
             mock.patch.object(gs_clips, "_flux_safe") as m_flux:
            out = gs_clips._prepare_image(scene, 5, self.tmp, style,
                                          master, None)
        self.assertEqual(out, os.path.join(self.tmp, "img5.png"))
        self.assertTrue(os.path.exists(out))
        with Image.open(out) as im:
            self.assertEqual(im.size, (64, 64))
        m_flux.assert_not_called()

    def test_cache_miss_generates_and_populates_cache(self):
        cache_dir = os.path.join(self.tmp, "cache")
        scene = {"prompt": "кот на крыше"}
        with mock.patch.object(gs_clips, "PRE_CROP_W", 64), \
             mock.patch.object(gs_clips, "PRE_CROP_H", 64), \
             mock.patch.object(gs_clips, "IMAGE_CACHE_DIR", cache_dir), \
             mock.patch.object(gs_clips, "_flux_safe",
                               return_value=_png_bytes((32, 32))) as m_flux:
            out = gs_clips._prepare_image(scene, 6, self.tmp, "style",
                                          "master", None)
        self.assertEqual(out, os.path.join(self.tmp, "img6.png"))
        self.assertTrue(os.path.exists(out))
        m_flux.assert_called_once_with("кот на крыше", "master", "style",
                                       label="кадр 6")
        key = gs_clips.image_cache_key("кот на крыше", "master", "style")
        self.assertTrue(os.path.exists(os.path.join(cache_dir, key + ".png")))

    def test_prompt_is_sanitized_before_flux_and_cache_key(self):
        cache_dir = os.path.join(self.tmp, "cache")
        scene = {"prompt": "Иван Петров в 2020 году"}
        with mock.patch.object(gs_clips, "PRE_CROP_W", 64), \
             mock.patch.object(gs_clips, "PRE_CROP_H", 64), \
             mock.patch.object(gs_clips, "IMAGE_CACHE_DIR", cache_dir), \
             mock.patch.object(gs_clips, "_flux_safe",
                               return_value=_png_bytes()) as m_flux:
            gs_clips._prepare_image(scene, 6, self.tmp, "style",
                                    "master", None)
        prompt_arg = m_flux.call_args[0][0]
        self.assertEqual(prompt_arg, "известный человек в году")
        key = gs_clips.image_cache_key(prompt_arg, "master", "style")
        self.assertTrue(os.path.exists(os.path.join(cache_dir, key + ".png")))

    def test_empty_prompt_uses_master(self):
        with mock.patch.object(gs_clips, "PRE_CROP_W", 64), \
             mock.patch.object(gs_clips, "PRE_CROP_H", 64), \
             mock.patch.object(gs_clips, "IMAGE_CACHE_DIR", ""), \
             mock.patch.object(gs_clips, "_flux_safe",
                               return_value=_png_bytes()) as m_flux:
            gs_clips._prepare_image({"prompt": "   "}, 7, self.tmp, "style",
                                    "мастер", None)
        self.assertEqual(m_flux.call_args[0][0], "мастер")
        self.assertEqual(m_flux.call_args[0][1], "мастер")

    def test_flux_none_draws_placeholder_and_raises(self):
        img_path = os.path.join(self.tmp, "img8.png")
        placeholder_path = os.path.join(self.tmp, "img8.placeholder.png")
        with mock.patch.object(gs_clips, "PRE_CROP_W", 64), \
             mock.patch.object(gs_clips, "PRE_CROP_H", 64), \
             mock.patch.object(gs_clips, "IMAGE_CACHE_DIR", ""), \
             mock.patch.object(gs_clips, "_flux_safe", return_value=None), \
             mock.patch.object(gs_clips, "_placeholder_image",
                               return_value=True) as m_ph:
            with self.assertRaises(ImageFrameFailed) as cm:
                gs_clips._prepare_image({"prompt": "кот"}, 8, self.tmp,
                                        "style", "master", None)
        msg = str(cm.exception)
        self.assertIsInstance(cm.exception, RuntimeError)
        self.assertIn("Кадр 8: не удалось сгенерировать изображение", msg)
        self.assertIn("публиковать заглушку нельзя", msg)
        m_ph.assert_called_once()
        self.assertEqual(m_ph.call_args[0][1], placeholder_path)
        self.assertFalse(os.path.exists(img_path),
                         "финальный img{i}.png при отказе создавать нельзя")

    def test_flux_none_placeholder_failure_still_saves_fallback_and_raises(self):
        img_path = os.path.join(self.tmp, "img9.png")
        placeholder_path = os.path.join(self.tmp, "img9.placeholder.png")
        with mock.patch.object(gs_clips, "PRE_CROP_W", 64), \
             mock.patch.object(gs_clips, "PRE_CROP_H", 64), \
             mock.patch.object(gs_clips, "IMAGE_CACHE_DIR", ""), \
             mock.patch.object(gs_clips, "_flux_safe", return_value=None), \
             mock.patch.object(gs_clips, "_placeholder_image",
                               return_value=False) as m_ph:
            with self.assertRaises(ImageFrameFailed):
                gs_clips._prepare_image({"prompt": "кот"}, 9, self.tmp,
                                        "style", "master", None)
        m_ph.assert_called_once()
        self.assertFalse(os.path.exists(img_path),
                         "финальный img{i}.png при отказе создавать нельзя")
        self.assertTrue(os.path.exists(placeholder_path))
        with Image.open(placeholder_path) as im:
            self.assertEqual(im.size, (64, 64))

    def test_prepare_image_after_failure_does_not_treat_placeholder_as_ready(self):
        img_path = os.path.join(self.tmp, "img10.png")
        placeholder_path = os.path.join(self.tmp, "img10.placeholder.png")
        with mock.patch.object(gs_clips, "PRE_CROP_W", 64), \
             mock.patch.object(gs_clips, "PRE_CROP_H", 64), \
             mock.patch.object(gs_clips, "IMAGE_CACHE_DIR", ""):
            with mock.patch.object(gs_clips, "_flux_safe", return_value=None):
                with self.assertRaises(ImageFrameFailed):
                    gs_clips._prepare_image({"prompt": "кот"}, 10, self.tmp,
                                            "style", "master", None)
            self.assertTrue(os.path.exists(placeholder_path))
            self.assertFalse(os.path.exists(img_path))
            with mock.patch.object(gs_clips, "_flux_safe",
                                   return_value=_png_bytes()) as m_flux:
                out = gs_clips._prepare_image({"prompt": "кот"}, 10, self.tmp,
                                              "style", "master", None)
        self.assertEqual(out, img_path)
        self.assertTrue(os.path.exists(img_path))
        m_flux.assert_called_once()

    def test_prepare_image_accepts_deadline_and_passes_to_flux_safe(self):
        with mock.patch.object(gs_clips, "PRE_CROP_W", 64), \
             mock.patch.object(gs_clips, "PRE_CROP_H", 64), \
             mock.patch.object(gs_clips, "IMAGE_CACHE_DIR", ""), \
             mock.patch.object(gs_clips, "_flux_safe",
                               return_value=_png_bytes()) as m_flux:
            out = gs_clips._prepare_image({"prompt": "кот"}, 11, self.tmp,
                                          "style", "master", None,
                                          deadline_ts=1234.0)
        self.assertTrue(os.path.exists(out))
        self.assertEqual(m_flux.call_args.kwargs.get("deadline_ts"), 1234.0)


class _FakeAudio:
    def __init__(self, duration=5.0):
        self.duration = duration
        self.close_calls = 0
        self.subclip = mock.Mock()

    def close(self):
        self.close_calls += 1


class TestPrepareAudio(_TmpBase):
    def test_duration_is_raw_plus_tail(self):
        audio = _FakeAudio(5.0)
        wav = os.path.join(self.tmp, "vo1_clean.wav")
        with mock.patch.object(gs_clips, "tts") as m_tts, \
             mock.patch.object(gs_clips, "mp3_to_wav",
                               return_value=wav) as m_wav, \
             mock.patch.object(gs_clips, "trim_wav_edges") as m_trim, \
             mock.patch.object(gs_clips, "AudioFileClip",
                               return_value=audio) as m_afc, \
             mock.patch.object(gs_clips, "MIN_SCENE_DUR", 0.3), \
             mock.patch.object(gs_clips, "SCENE_TAIL_SEC", 0.4), \
             mock.patch.object(gs_clips, "SCENE_HARD_CAP", 0.0), \
             mock.patch.object(gs_clips, "MAX_SCENE_DUR", 14.0):
            out_audio, out_wav, out_timing, dur = gs_clips._prepare_audio(
                {"text": "привет"}, 1, self.tmp, "ru")
        audio_path = os.path.join(self.tmp, "vo1.wav")
        timing_path = os.path.join(self.tmp, "cap_t1.json")
        self.assertIs(out_audio, audio)
        self.assertEqual(out_wav, wav)
        self.assertEqual(out_timing, timing_path)
        self.assertAlmostEqual(dur, 5.4)
        m_tts.assert_called_once_with("привет", audio_path, timing_path,
                                      lang="ru")
        m_wav.assert_called_once_with(audio_path)
        m_trim.assert_called_once_with(wav)
        m_afc.assert_called_once_with(wav)

    def test_min_scene_dur_applied(self):
        audio = _FakeAudio(0.1)
        with mock.patch.object(gs_clips, "tts"), \
             mock.patch.object(gs_clips, "mp3_to_wav",
                               return_value=os.path.join(self.tmp, "w.wav")), \
             mock.patch.object(gs_clips, "trim_wav_edges"), \
             mock.patch.object(gs_clips, "AudioFileClip",
                               return_value=audio), \
             mock.patch.object(gs_clips, "MIN_SCENE_DUR", 0.3), \
             mock.patch.object(gs_clips, "SCENE_TAIL_SEC", 0.0), \
             mock.patch.object(gs_clips, "SCENE_HARD_CAP", 0.0), \
             mock.patch.object(gs_clips, "MAX_SCENE_DUR", 14.0):
            _, _, _, dur = gs_clips._prepare_audio(
                {"text": "x"}, 2, self.tmp, "ru")
        self.assertAlmostEqual(dur, 0.3)

    def test_hard_cap_subclips_audio(self):
        audio = _FakeAudio(5.0)
        sub = _FakeAudio(3.0)
        audio.subclip.return_value = sub
        with mock.patch.object(gs_clips, "tts"), \
             mock.patch.object(gs_clips, "mp3_to_wav",
                               return_value=os.path.join(self.tmp, "w.wav")), \
             mock.patch.object(gs_clips, "trim_wav_edges"), \
             mock.patch.object(gs_clips, "AudioFileClip",
                               return_value=audio), \
             mock.patch.object(gs_clips, "MIN_SCENE_DUR", 0.3), \
             mock.patch.object(gs_clips, "SCENE_TAIL_SEC", 0.4), \
             mock.patch.object(gs_clips, "SCENE_HARD_CAP", 3.0), \
             mock.patch.object(gs_clips, "MAX_SCENE_DUR", 14.0):
            out_audio, _, _, dur = gs_clips._prepare_audio(
                {"text": "x"}, 3, self.tmp, "ru")
        self.assertEqual(dur, 3.0)
        self.assertIs(out_audio, sub)
        audio.subclip.assert_called_once_with(0, 3.0)

    def test_no_hard_cap_keeps_long_voice(self):
        audio = _FakeAudio(15.0)
        with mock.patch.object(gs_clips, "tts"), \
             mock.patch.object(gs_clips, "mp3_to_wav",
                               return_value=os.path.join(self.tmp, "w.wav")), \
             mock.patch.object(gs_clips, "trim_wav_edges"), \
             mock.patch.object(gs_clips, "AudioFileClip",
                               return_value=audio), \
             mock.patch.object(gs_clips, "MIN_SCENE_DUR", 0.3), \
             mock.patch.object(gs_clips, "SCENE_TAIL_SEC", 0.4), \
             mock.patch.object(gs_clips, "SCENE_HARD_CAP", 0.0), \
             mock.patch.object(gs_clips, "MAX_SCENE_DUR", 14.0):
            out_audio, _, _, dur = gs_clips._prepare_audio(
                {"text": "x"}, 4, self.tmp, "ru")
        self.assertIs(out_audio, audio)
        self.assertAlmostEqual(dur, 15.4)
        audio.subclip.assert_not_called()

    def test_tts_failure_removes_files_and_raises(self):
        audio_path = os.path.join(self.tmp, "vo2.wav")

        def fake_tts(text, a_path, t_path, lang=None):
            with open(a_path, "wb") as f:
                f.write(b"ID3")
            raise RuntimeError("нет сети")

        with mock.patch.object(gs_clips, "tts", side_effect=fake_tts), \
             mock.patch.object(gs_clips, "mp3_to_wav"), \
             mock.patch.object(gs_clips, "trim_wav_edges"), \
             mock.patch.object(gs_clips, "AudioFileClip"):
            with self.assertRaises(RuntimeError) as cm:
                gs_clips._prepare_audio({"text": "x"}, 2, self.tmp, "ru")
        msg = str(cm.exception)
        self.assertIn("Сцена 2: TTS не удался", msg)
        self.assertIn("публиковать ролик без голоса нельзя", msg)
        self.assertIn("RuntimeError: нет сети", msg)
        self.assertFalse(os.path.exists(audio_path))

    def test_decode_failure_removes_audio_and_wav(self):
        audio_path = os.path.join(self.tmp, "vo3.wav")
        wav_path = os.path.join(self.tmp, "vo3_clean.wav")

        def fake_tts(text, a_path, t_path, lang=None):
            with open(a_path, "wb") as f:
                f.write(b"ID3")

        def fake_mp3(a_path):
            with open(wav_path, "wb") as f:
                f.write(b"RIFF")
            return wav_path

        with mock.patch.object(gs_clips, "tts", side_effect=fake_tts), \
             mock.patch.object(gs_clips, "mp3_to_wav",
                               side_effect=fake_mp3), \
             mock.patch.object(gs_clips, "trim_wav_edges"), \
             mock.patch.object(gs_clips, "AudioFileClip",
                               side_effect=RuntimeError("decode")):
            with self.assertRaises(RuntimeError) as cm:
                gs_clips._prepare_audio({"text": "x"}, 3, self.tmp, "ru")
        msg = str(cm.exception)
        self.assertIn("Сцена 3: TTS не удался", msg)
        self.assertIn("RuntimeError: decode", msg)
        self.assertFalse(os.path.exists(audio_path))
        self.assertFalse(os.path.exists(wav_path))

    def test_zero_duration_closes_audio_and_raises(self):
        audio = _FakeAudio(0.0)
        audio_path = os.path.join(self.tmp, "vo4.wav")
        wav_path = os.path.join(self.tmp, "vo4_clean.wav")

        def fake_tts(text, a_path, t_path, lang=None):
            with open(a_path, "wb") as f:
                f.write(b"ID3")

        def fake_mp3(a_path):
            with open(wav_path, "wb") as f:
                f.write(b"RIFF")
            return wav_path

        with mock.patch.object(gs_clips, "tts", side_effect=fake_tts), \
             mock.patch.object(gs_clips, "mp3_to_wav",
                               side_effect=fake_mp3), \
             mock.patch.object(gs_clips, "trim_wav_edges"), \
             mock.patch.object(gs_clips, "AudioFileClip",
                               return_value=audio):
            with self.assertRaises(RuntimeError) as cm:
                gs_clips._prepare_audio({"text": "x"}, 4, self.tmp, "ru")
        msg = str(cm.exception)
        self.assertIn("Сцена 4: TTS не удался", msg)
        self.assertIn("audio.duration is None/0", msg)
        self.assertEqual(audio.close_calls, 1)
        self.assertFalse(os.path.exists(audio_path))
        self.assertFalse(os.path.exists(wav_path))


class TestTeaseFromTiming(_TmpBase):
    def _write(self, obj, name="t.json"):
        p = os.path.join(self.tmp, name)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(obj, f)
        return p

    def test_answer_tease_off_returns_none(self):
        p = self._write({"raw": [1.0], "tease_after": 1, "tease_dur": 0.5})
        with mock.patch.object(gs_clips, "ANSWER_TEASE", False):
            self.assertIsNone(gs_clips._tease_from_timing(
                p, 2.0, self.tmp, "ru", "tease1"))

    def test_missing_timing_path_returns_none(self):
        with mock.patch.object(gs_clips, "ANSWER_TEASE", True):
            self.assertIsNone(gs_clips._tease_from_timing(
                None, 2.0, self.tmp, "ru", "tease1"))
            self.assertIsNone(gs_clips._tease_from_timing(
                os.path.join(self.tmp, "nope.json"), 2.0, self.tmp,
                "ru", "tease1"))

    def test_tease_after_not_one_returns_none(self):
        for val in (0, 2, None, "not-int"):
            p = self._write({"raw": [1.0], "tease_after": val,
                             "tease_dur": 0.5}, name="t_%s.json" % val)
            with mock.patch.object(gs_clips, "ANSWER_TEASE", True):
                self.assertIsNone(gs_clips._tease_from_timing(
                    p, 2.0, self.tmp, "ru", "tease1"), msg=val)

    def test_valid_timing_computes_start_and_gap(self):
        p = self._write({
            "raw": [2.0, 3.0], "lines": ["a", "b"],
            "pause": 0.5, "tease_after": 1, "tease_dur": 1.0,
        })
        sentinel = object()
        with mock.patch.object(gs_clips, "ANSWER_TEASE", True), \
             mock.patch.object(gs_clips, "tease_overlay",
                               return_value=sentinel) as m_tease:
            out = gs_clips._tease_from_timing(
                p, 13.0, self.tmp, "ru", "tease1")
        self.assertIsNotNone(out)
        badge, t_start, gap = out
        self.assertIs(badge, sentinel)
        self.assertAlmostEqual(t_start, 4.0)
        self.assertAlmostEqual(gap, 3.0)
        m_tease.assert_called_once_with(4.0, 3.0, self.tmp, "ru", "tease1")

    def test_pause_null_and_tease_dur_null_are_safe(self):
        p = self._write({"raw": [2.0], "pause": None, "tease_after": 1,
                         "tease_dur": None})
        sentinel = object()
        with mock.patch.object(gs_clips, "ANSWER_TEASE", True), \
             mock.patch.object(gs_clips, "tease_overlay",
                               return_value=sentinel):
            out = gs_clips._tease_from_timing(
                p, 2.0, self.tmp, "ru", "tease1")
        badge, t_start, gap = out
        self.assertIs(badge, sentinel)
        self.assertAlmostEqual(t_start, 2.0)
        self.assertAlmostEqual(gap, 0.0)

    def test_zero_total_or_empty_raw_returns_none(self):
        p1 = self._write({"raw": [0.0], "tease_after": 1,
                          "tease_dur": 0.0}, "z1.json")
        p2 = self._write({"raw": [], "tease_after": 1,
                          "tease_dur": 0.0}, "z2.json")
        with mock.patch.object(gs_clips, "ANSWER_TEASE", True), \
             mock.patch.object(gs_clips, "tease_overlay") as m_tease:
            self.assertIsNone(gs_clips._tease_from_timing(
                p1, 2.0, self.tmp, "ru", "tease1"))
            self.assertIsNone(gs_clips._tease_from_timing(
                p2, 2.0, self.tmp, "ru", "tease1"))
        m_tease.assert_not_called()

    def test_broken_json_returns_none(self):
        p = os.path.join(self.tmp, "bad.json")
        with open(p, "w", encoding="utf-8") as f:
            f.write("{oops")
        with mock.patch.object(gs_clips, "ANSWER_TEASE", True):
            self.assertIsNone(gs_clips._tease_from_timing(
                p, 2.0, self.tmp, "ru", "tease1"))


class TestBuildOverlays(_TmpBase):
    def test_dynamic_captions_exception_does_not_fail_scene(self):
        with mock.patch.object(gs_clips, "dynamic_captions",
                               side_effect=RuntimeError("boom")), \
             mock.patch.object(gs_clips, "ANSWER_TEASE", False):
            out = gs_clips._build_overlays({"text": "привет"}, 2, self.tmp,
                                           3.0, None, "ru", False)
        self.assertEqual(out, [])

    def test_returns_captions_and_passes_timing_path(self):
        with mock.patch.object(gs_clips, "dynamic_captions",
                               return_value=["c1"]) as m_cap, \
             mock.patch.object(gs_clips, "ANSWER_TEASE", False):
            out = gs_clips._build_overlays({"text": "Анна: привет"}, 2,
                                           self.tmp, 3.0, "t.json", "ru",
                                           False)
        self.assertEqual(out, ["c1"])
        self.assertEqual(m_cap.call_args[0][0], "привет")
        self.assertEqual(m_cap.call_args[0][1:], (self.tmp, "cap2", 3.0))
        self.assertEqual(m_cap.call_args.kwargs.get("timing_path"), "t.json")

    def test_adds_tease_badge_when_enabled(self):
        with mock.patch.object(gs_clips, "dynamic_captions",
                               return_value=["c1"]), \
             mock.patch.object(gs_clips, "ANSWER_TEASE", True), \
             mock.patch.object(gs_clips, "_tease_from_timing",
                               return_value=("badge", 1.0, 0.5)) as m_tease:
            out = gs_clips._build_overlays({"text": "x"}, 3, self.tmp, 4.0,
                                           "t.json", "ru", False)
        self.assertEqual(out, ["c1", "badge"])
        m_tease.assert_called_once_with("t.json", 4.0, self.tmp, "ru",
                                        "tease3")

    def test_skips_tease_when_badge_is_none(self):
        with mock.patch.object(gs_clips, "dynamic_captions",
                               return_value=["c1"]), \
             mock.patch.object(gs_clips, "ANSWER_TEASE", True), \
             mock.patch.object(gs_clips, "_tease_from_timing",
                               return_value=(None, 1.0, 0.5)):
            out = gs_clips._build_overlays({"text": "x"}, 3, self.tmp, 4.0,
                                           "t.json", "ru", False)
        self.assertEqual(out, ["c1"])

    def test_no_tease_on_first_or_last_scene_or_disabled(self):
        for i, is_last, enabled in ((0, False, True), (2, True, True),
                                    (2, False, False)):
            with mock.patch.object(gs_clips, "dynamic_captions",
                                   return_value=[]), \
                 mock.patch.object(gs_clips, "ANSWER_TEASE", enabled), \
                 mock.patch.object(gs_clips, "_tease_from_timing") as m_tease:
                gs_clips._build_overlays({"text": "x"}, i, self.tmp, 4.0,
                                         "t.json", "ru", is_last)
            m_tease.assert_not_called()


class TestAnimFrameIndex(unittest.TestCase):
    """Пункт 4 ROADMAP: moviepy не должен просить несуществующий кадр."""

    def test_in_bounds_and_wrap(self):
        self.assertEqual(gs_clips.anim_frame_index(0.0, 16, 56), 0)
        self.assertEqual(gs_clips.anim_frame_index(3.499, 16, 56), 55)
        # На границе метаданных (3.50/3.56 с) moviepy просил кадр 56/57 —
        # наш индекс циклится по реальным 56 кадрам и остаётся валидным.
        self.assertEqual(gs_clips.anim_frame_index(3.50, 16, 56), 0)
        self.assertEqual(gs_clips.anim_frame_index(3.56, 16, 56), 0)
        self.assertEqual(gs_clips.anim_frame_index(10.0, 16, 56), 48)
        for k in range(0, 300):
            pos = gs_clips.anim_frame_index(k / 30.0, 16, 56)
            self.assertGreaterEqual(pos, 0)
            self.assertLess(pos, 56)

    def test_degenerate_values(self):
        self.assertEqual(gs_clips.anim_frame_index(1.0, 0, 56), 0)
        self.assertEqual(gs_clips.anim_frame_index(1.0, 16, 0), 0)
        self.assertEqual(gs_clips.anim_frame_index(1.0, None, 56), 0)


class _FakeVideoClip:
    def __init__(self, make_frame=None, duration=None):
        self.make_frame = make_frame
        self.duration = duration
        self.size = None


class TestExactAnimClip(unittest.TestCase):
    def test_reads_only_existing_frames_and_keeps_duration(self):
        seen = []

        class _Base:
            size = (1080, 1920)

            def get_frame(self, t):
                idx = int(round(t * 16))
                seen.append(idx)
                return idx

        with mock.patch.object(gs_clips, "VideoClip", _FakeVideoClip):
            clip = gs_clips._exact_anim_clip(_Base(), 16, 56, 3.56)
        self.assertEqual(clip.duration, 3.56)
        self.assertEqual(clip.size, (1080, 1920))
        self.assertEqual(clip.fps, 16)
        self.assertIsNotNone(clip.make_frame)
        for t in (0.0, 3.0, 3.49, 3.5, 3.55):
            idx = clip.make_frame(t)
            self.assertGreaterEqual(idx, 0)
            self.assertLess(idx, 56)
        self.assertIn(55, seen)
        self.assertNotIn(56, seen)


class TestProbeVideoFrames(unittest.TestCase):
    def test_missing_file_returns_none(self):
        self.assertIsNone(
            gs_clips._probe_video_frames("/no/such/file_xyz.mp4"))

    def test_parses_progress_output(self):
        path = os.path.abspath(__file__)
        proc = mock.Mock(returncode=0,
                         stdout=b"frame=10\nframe=56\nprogress=end\n",
                         stderr=b"")
        with mock.patch.object(gs_clips.subprocess, "run",
                               return_value=proc) as run:
            self.assertEqual(gs_clips._probe_video_frames(path), 56)
        cmd = run.call_args.args[0]
        self.assertIn("null", cmd)
        self.assertIn(path, cmd)

    def test_failure_returns_none(self):
        path = os.path.abspath(__file__)
        proc = mock.Mock(returncode=1, stdout=b"", stderr=b"boom")
        with mock.patch.object(gs_clips.subprocess, "run",
                               return_value=proc):
            self.assertIsNone(gs_clips._probe_video_frames(path))
        with mock.patch.object(gs_clips.subprocess, "run",
                               side_effect=OSError("no ffmpeg")):
            self.assertIsNone(gs_clips._probe_video_frames(path))


if __name__ == "__main__":
    unittest.main()
