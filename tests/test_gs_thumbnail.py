# -*- coding: utf-8 -*-
"""Unit-тесты gs_thumbnail: make_thumbnail, _thumb_from_scene, _add_thumb_caption."""
import io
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

from shorts_bot.media import gs_thumbnail  # noqa: E402


def _png_bytes(size=(64, 64), color=(10, 20, 30)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


class _FakeFont:
    def __init__(self, size=60, char_w=10):
        self.size = size
        self.char_w = char_w

    def getlength(self, text):
        return len(text) * self.char_w


class _ThumbBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def _make_jpg(self, name, size=(300, 200), color=(20, 30, 40)):
        p = os.path.join(self.tmp, name)
        Image.new("RGB", size, color).save(p, "JPEG")
        return p


class TestMakeThumbnail(_ThumbBase):
    def test_disabled_returns_none_without_generation(self):
        with mock.patch.object(gs_thumbnail, "THUMB_ON", False), \
             mock.patch.object(gs_thumbnail, "_flux_safe") as m_flux:
            out = gs_thumbnail.make_thumbnail("тема", "герой", "мастер",
                                              "стиль", self.tmp)
        self.assertIsNone(out)
        m_flux.assert_not_called()

    def test_generated_image_saved_as_thumb_base(self):
        with mock.patch.object(gs_thumbnail, "THUMB_ON", True), \
             mock.patch.object(gs_thumbnail, "THUMB_W", 64), \
             mock.patch.object(gs_thumbnail, "THUMB_H", 64), \
             mock.patch.object(gs_thumbnail, "THUMB_MAX_BYTES", 10 ** 7), \
             mock.patch.object(gs_thumbnail, "_flux_safe",
                               return_value=_png_bytes((80, 120))) as m_flux:
            out = gs_thumbnail.make_thumbnail("космос", "кот", "мастер",
                                              "стиль", self.tmp)
        self.assertEqual(out, os.path.join(self.tmp, "thumb_base.jpg"))
        self.assertTrue(os.path.exists(out))
        with Image.open(out) as im:
            self.assertEqual(im.size, (64, 64))
        self.assertEqual(m_flux.call_count, 1)
        self.assertEqual(m_flux.call_args.kwargs.get("label"), "обложка")

    def test_prompt_contains_topic_character_and_space_hint(self):
        with mock.patch.object(gs_thumbnail, "THUMB_ON", True), \
             mock.patch.object(gs_thumbnail, "THUMB_TEXT", True), \
             mock.patch.object(gs_thumbnail, "THUMB_W", 64), \
             mock.patch.object(gs_thumbnail, "THUMB_H", 64), \
             mock.patch.object(gs_thumbnail, "THUMB_MAX_BYTES", 10 ** 7), \
             mock.patch.object(gs_thumbnail, "_flux_safe",
                               return_value=_png_bytes()) as m_flux:
            gs_thumbnail.make_thumbnail("космос", "кот", "мастер",
                                        "стиль", self.tmp)
        prompt = m_flux.call_args[0][0]
        self.assertIn("космос", prompt)
        self.assertIn("кот", prompt)
        self.assertIn("нижняя треть", prompt)

    def test_no_space_hint_when_thumb_text_off(self):
        with mock.patch.object(gs_thumbnail, "THUMB_ON", True), \
             mock.patch.object(gs_thumbnail, "THUMB_TEXT", False), \
             mock.patch.object(gs_thumbnail, "THUMB_W", 64), \
             mock.patch.object(gs_thumbnail, "THUMB_H", 64), \
             mock.patch.object(gs_thumbnail, "THUMB_MAX_BYTES", 10 ** 7), \
             mock.patch.object(gs_thumbnail, "_flux_safe",
                               return_value=_png_bytes()) as m_flux:
            gs_thumbnail.make_thumbnail("космос", "", "мастер",
                                        "стиль", self.tmp)
        prompt = m_flux.call_args[0][0]
        self.assertNotIn("нижняя треть", prompt)

    def test_flux_none_falls_back_to_scene(self):
        fallback = self._make_jpg("img0.png", (120, 80))
        with mock.patch.object(gs_thumbnail, "THUMB_ON", True), \
             mock.patch.object(gs_thumbnail, "THUMB_W", 64), \
             mock.patch.object(gs_thumbnail, "THUMB_H", 64), \
             mock.patch.object(gs_thumbnail, "THUMB_MAX_BYTES", 10 ** 7), \
             mock.patch.object(gs_thumbnail, "_flux_safe", return_value=None):
            out = gs_thumbnail.make_thumbnail("т", "к", "м", "с", self.tmp,
                                              fallback_image=fallback)
        self.assertEqual(out, os.path.join(self.tmp, "thumb_base.jpg"))
        self.assertTrue(os.path.exists(out))
        with Image.open(out) as im:
            self.assertEqual(im.size, (64, 64))

    def test_exception_while_processing_flux_data_falls_back(self):
        fallback = self._make_jpg("img0.png", (120, 80))
        with mock.patch.object(gs_thumbnail, "THUMB_ON", True), \
             mock.patch.object(gs_thumbnail, "THUMB_W", 64), \
             mock.patch.object(gs_thumbnail, "THUMB_H", 64), \
             mock.patch.object(gs_thumbnail, "THUMB_MAX_BYTES", 10 ** 7), \
             mock.patch.object(gs_thumbnail, "_flux_safe",
                               return_value=b"not-an-image"):
            out = gs_thumbnail.make_thumbnail("т", "к", "м", "с", self.tmp,
                                              fallback_image=fallback)
        self.assertEqual(out, os.path.join(self.tmp, "thumb_base.jpg"))
        self.assertTrue(os.path.exists(out))

    def test_flux_exception_propagates_and_does_not_fall_back(self):
        # Текущее поведение: _flux_safe вызывается вне try, поэтому его
        # исключение не перехватывается fallback'ом на img0 (см. отчёт).
        fallback = self._make_jpg("img0.png", (120, 80))
        with mock.patch.object(gs_thumbnail, "THUMB_ON", True), \
             mock.patch.object(gs_thumbnail, "_flux_safe",
                               side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                gs_thumbnail.make_thumbnail("т", "к", "м", "с", self.tmp,
                                            fallback_image=fallback)

    def test_none_data_and_no_fallback_returns_none(self):
        with mock.patch.object(gs_thumbnail, "THUMB_ON", True), \
             mock.patch.object(gs_thumbnail, "_flux_safe", return_value=None):
            out = gs_thumbnail.make_thumbnail("т", "к", "м", "с", self.tmp)
        self.assertIsNone(out)

    def test_missing_fallback_file_returns_none(self):
        with mock.patch.object(gs_thumbnail, "THUMB_ON", True), \
             mock.patch.object(gs_thumbnail, "_flux_safe", return_value=None):
            out = gs_thumbnail.make_thumbnail(
                "т", "к", "м", "с", self.tmp,
                fallback_image=os.path.join(self.tmp, "missing.png"))
        self.assertIsNone(out)


class TestThumbFromScene(_ThumbBase):
    def test_scales_and_crops_landscape_to_thumb_size(self):
        src = self._make_jpg("img0.png", (400, 200))
        with mock.patch.object(gs_thumbnail, "THUMB_W", 100), \
             mock.patch.object(gs_thumbnail, "THUMB_H", 100), \
             mock.patch.object(gs_thumbnail, "THUMB_MAX_BYTES", 10 ** 7):
            out = gs_thumbnail._thumb_from_scene(src, self.tmp)
        self.assertEqual(out, os.path.join(self.tmp, "thumb_base.jpg"))
        with Image.open(out) as im:
            self.assertEqual(im.size, (100, 100))

    def test_crops_portrait_with_bias(self):
        src = os.path.join(self.tmp, "img0.png")
        im = Image.new("RGB", (100, 400), (0, 0, 0))
        im.paste((255, 255, 255), (0, 0, 100, 200))
        im.save(src)
        with mock.patch.object(gs_thumbnail, "THUMB_W", 100), \
             mock.patch.object(gs_thumbnail, "THUMB_H", 100), \
             mock.patch.object(gs_thumbnail, "THUMB_MAX_BYTES", 10 ** 7):
            out_top = gs_thumbnail._thumb_from_scene(src, self.tmp, bias=0.2)
            with Image.open(out_top) as o:
                px = o.convert("RGB").getpixel((10, 10))
            out_bottom = gs_thumbnail._thumb_from_scene(src, self.tmp, bias=1.0)
            with Image.open(out_bottom) as o:
                px_b = o.convert("RGB").getpixel((10, 10))
        self.assertGreater(px[0], 200)   # top=int(300*0.2)=60 -> белая зона
        self.assertLess(px_b[0], 50)     # top=300 -> чёрная зона

    def test_quality_loop_steps_down_by_8(self):
        src = self._make_jpg("img0.png", (200, 200))
        with mock.patch.object(gs_thumbnail, "THUMB_W", 100), \
             mock.patch.object(gs_thumbnail, "THUMB_H", 100), \
             mock.patch.object(gs_thumbnail, "THUMB_MAX_BYTES", 10), \
             mock.patch.object(gs_thumbnail.os.path, "getsize",
                               return_value=10 ** 9), \
             mock.patch.object(Image.Image, "save") as m_save:
            out = gs_thumbnail._thumb_from_scene(src, self.tmp)
        qualities = [c.kwargs.get("quality") for c in m_save.call_args_list]
        # 90, 82, 74, 66, 58, 50 (условие цикла q > 55 -> последний шаг 58-8=50)
        self.assertEqual(qualities, [90, 82, 74, 66, 58, 50])
        self.assertEqual(out, os.path.join(self.tmp, "thumb_base.jpg"))

    def test_missing_file_returns_none(self):
        with mock.patch.object(gs_thumbnail, "THUMB_W", 100), \
             mock.patch.object(gs_thumbnail, "THUMB_H", 100):
            out = gs_thumbnail._thumb_from_scene(
                os.path.join(self.tmp, "nope.png"), self.tmp)
        self.assertIsNone(out)

    def test_broken_image_returns_none(self):
        bad = os.path.join(self.tmp, "bad.png")
        with open(bad, "wb") as f:
            f.write(b"garbage")
        with mock.patch.object(gs_thumbnail, "THUMB_W", 100), \
             mock.patch.object(gs_thumbnail, "THUMB_H", 100):
            out = gs_thumbnail._thumb_from_scene(bad, self.tmp)
        self.assertIsNone(out)


class TestAddThumbCaption(_ThumbBase):
    def _src(self):
        return self._make_jpg("src.jpg", (300, 200))

    def test_disabled_returns_src(self):
        src = self._src()
        with mock.patch.object(gs_thumbnail, "THUMB_TEXT", False):
            out = gs_thumbnail._add_thumb_caption(src, self.tmp, "привет")
        self.assertEqual(out, src)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "thumb_ru.jpg")))

    def test_empty_caption_returns_src(self):
        src = self._src()
        with mock.patch.object(gs_thumbnail, "THUMB_TEXT", True):
            self.assertEqual(gs_thumbnail._add_thumb_caption(src, self.tmp, ""), src)
            self.assertEqual(gs_thumbnail._add_thumb_caption(src, self.tmp, None), src)
            self.assertIsNone(gs_thumbnail._add_thumb_caption(None, self.tmp, "x"))

    def test_normalizes_question_mark_and_upper(self):
        src = self._src()
        with mock.patch.object(gs_thumbnail, "THUMB_TEXT", True), \
             mock.patch.object(gs_thumbnail, "THUMB_MAX_BYTES", 10 ** 7), \
             mock.patch.object(gs_thumbnail, "load_thumb_font",
                               side_effect=lambda size: _FakeFont(size)), \
             mock.patch.object(gs_thumbnail.ImageDraw, "Draw") as m_draw:
            out = gs_thumbnail._add_thumb_caption(src, self.tmp,
                                                  "привет   мир.")
        self.assertEqual(out, os.path.join(self.tmp, "thumb_ru.jpg"))
        self.assertTrue(os.path.exists(out))
        texts = [c.args[1] for c in m_draw.return_value.text.call_args_list]
        self.assertIn("ПРИВЕТ МИР?", texts)
        self.assertTrue(all(t == t.upper() for t in texts))

    def test_exclamation_kept_without_question_mark(self):
        src = self._src()
        with mock.patch.object(gs_thumbnail, "THUMB_TEXT", True), \
             mock.patch.object(gs_thumbnail, "THUMB_MAX_BYTES", 10 ** 7), \
             mock.patch.object(gs_thumbnail, "load_thumb_font",
                               side_effect=lambda size: _FakeFont(size)), \
             mock.patch.object(gs_thumbnail.ImageDraw, "Draw") as m_draw:
            gs_thumbnail._add_thumb_caption(src, self.tmp, "ура!")
        texts = [c.args[1] for c in m_draw.return_value.text.call_args_list]
        self.assertIn("УРА!", texts)
        self.assertNotIn("УРА!?", texts)
        self.assertNotIn("УРА?", texts)

    def test_long_caption_truncated_to_two_lines_with_ellipsis(self):
        src = self._src()
        big = _FakeFont(char_w=1000)  # каждое слово не влезает -> по строке
        with mock.patch.object(gs_thumbnail, "THUMB_TEXT", True), \
             mock.patch.object(gs_thumbnail, "THUMB_MAX_BYTES", 10 ** 7), \
             mock.patch.object(gs_thumbnail, "load_thumb_font",
                               side_effect=lambda size: big), \
             mock.patch.object(gs_thumbnail.ImageDraw, "Draw") as m_draw:
            gs_thumbnail._add_thumb_caption(src, self.tmp,
                                            "один два три четыре пять")
        texts = [c.args[1] for c in m_draw.return_value.text.call_args_list]
        self.assertIn("ОДИН", texts)
        self.assertIn("ДВА …", texts)
        unique = list(dict.fromkeys(texts))
        self.assertEqual(unique, ['ОДИН', 'ДВА …'])

    def test_tag_used_in_output_filename(self):
        src = self._src()
        with mock.patch.object(gs_thumbnail, "THUMB_TEXT", True), \
             mock.patch.object(gs_thumbnail, "THUMB_MAX_BYTES", 10 ** 7), \
             mock.patch.object(gs_thumbnail, "load_thumb_font",
                               side_effect=lambda size: _FakeFont(size)), \
             mock.patch.object(gs_thumbnail.ImageDraw, "Draw"):
            out = gs_thumbnail._add_thumb_caption(src, self.tmp, "hello",
                                                  tag="en")
        self.assertEqual(out, os.path.join(self.tmp, "thumb_en.jpg"))
        self.assertTrue(os.path.exists(out))

    def test_exception_returns_src(self):
        src = self._src()
        with mock.patch.object(gs_thumbnail, "THUMB_TEXT", True), \
             mock.patch.object(gs_thumbnail, "load_thumb_font",
                               side_effect=RuntimeError("no font")):
            out = gs_thumbnail._add_thumb_caption(src, self.tmp, "текст")
        self.assertEqual(out, src)


if __name__ == "__main__":
    unittest.main()
