# -*- coding: utf-8 -*-
"""Unit-тесты gs_captions: chunk_text, _is_keyword, wrap_words, load_segments,
dynamic_captions fallback. Без moviepy/сети (moviepy подменяется заглушкой)."""
import json
import os
import sys
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tests._stubs import install_moviepy_stub  # noqa: E402

install_moviepy_stub()

from shorts_bot.media import gs_captions  # noqa: E402


class _FakeFont:
    def __init__(self, char_w=10):
        self.char_w = char_w

    def getlength(self, text):
        return len(text) * self.char_w


class TestChunkText(unittest.TestCase):
    def test_empty_text_returns_single_empty_chunk(self):
        self.assertEqual(gs_captions.chunk_text(""), [""])

    def test_none_text_returns_single_empty_chunk(self):
        self.assertEqual(gs_captions.chunk_text(None), [""])

    def test_splits_by_max_words(self):
        text = "one two three four five six seven"
        self.assertEqual(
            gs_captions.chunk_text(text, max_words=4),
            ["one two three four", "five six seven"],
        )

    def test_exact_multiple_has_no_trailing_empty_chunk(self):
        text = "one two three four"
        self.assertEqual(
            gs_captions.chunk_text(text, max_words=4),
            ["one two three four"],
        )

    def test_tail_shorter_than_max_words(self):
        text = "a b c d e"
        self.assertEqual(
            gs_captions.chunk_text(text, max_words=3),
            ["a b c", "d e"],
        )

    def test_whitespace_only_collapses_to_single_space_chunk(self):
        # split() даёт [], fallback возвращает исходный текст как есть
        self.assertEqual(gs_captions.chunk_text("   "), ["   "])


class TestIsKeyword(unittest.TestCase):
    def test_digits_are_keyword(self):
        self.assertTrue(gs_captions._is_keyword("100"))
        self.assertTrue(gs_captions._is_keyword("2024,"))
        self.assertTrue(gs_captions._is_keyword("5-й"))
        self.assertTrue(gs_captions._is_keyword("(42)"))

    def test_long_word_is_keyword(self):
        self.assertTrue(gs_captions._is_keyword("abcdefgh"))  # ровно 8
        self.assertTrue(gs_captions._is_keyword("«длинноеслово»"))

    def test_short_word_is_not_keyword(self):
        self.assertFalse(gs_captions._is_keyword("abcdefg"))  # 7
        self.assertFalse(gs_captions._is_keyword("слово"))
        self.assertFalse(gs_captions._is_keyword("word!"))

    def test_punctuation_is_stripped_before_length_check(self):
        # 8 символов вместе с пунктуацией, но после strip остаётся 5
        self.assertFalse(gs_captions._is_keyword("«слово»!"))
        # пунктуация не мешает цифрам
        self.assertTrue(gs_captions._is_keyword("!7?"))

    def test_empty_and_punctuation_only(self):
        self.assertFalse(gs_captions._is_keyword(""))
        self.assertFalse(gs_captions._is_keyword("..."))
        self.assertFalse(gs_captions._is_keyword("—–"))


class TestWrapWords(unittest.TestCase):
    def test_wraps_when_line_exceeds_max_w(self):
        font = _FakeFont(char_w=10)
        # "ONE"=30, "ONE TWO"=70>40 -> перенос
        lines = gs_captions.wrap_words(["one", "two", "three"], font, max_w=40)
        self.assertEqual(lines, [["one"], ["two"], ["three"]])

    def test_keeps_words_on_one_line_when_they_fit(self):
        font = _FakeFont(char_w=10)
        lines = gs_captions.wrap_words(["one", "two"], font, max_w=1000)
        self.assertEqual(lines, [["one", "two"]])

    def test_single_word_longer_than_max_w_still_gets_own_line(self):
        font = _FakeFont(char_w=10)
        lines = gs_captions.wrap_words(["verylongword"], font, max_w=10)
        self.assertEqual(lines, [["verylongword"]])

    def test_empty_words_returns_empty(self):
        font = _FakeFont()
        self.assertEqual(gs_captions.wrap_words([], font, max_w=100), [])

    def test_uses_uppercase_for_measurement(self):
        calls = []

        class _Font:
            def getlength(self, text):
                calls.append(text)
                return 1

        gs_captions.wrap_words(["abc", "def"], _Font(), max_w=100)
        self.assertTrue(all(c == c.upper() for c in calls))


class TestLoadSegments(unittest.TestCase):
    def setUp(self):
        import shutil
        import tempfile
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def _write(self, name, obj):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f)
        return path

    def test_missing_file_returns_none(self):
        self.assertIsNone(gs_captions.load_segments(
            os.path.join(self.tmp, "nope.json"), 5.0))

    def test_broken_json_returns_none(self):
        path = os.path.join(self.tmp, "broken.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("{not json")
        self.assertIsNone(gs_captions.load_segments(path, 5.0))

    def test_len_mismatch_returns_none(self):
        path = self._write("mm.json", {"raw": [1.0, 2.0], "lines": ["a"]})
        self.assertIsNone(gs_captions.load_segments(path, 5.0))

    def test_empty_raw_or_lines_returns_none(self):
        p1 = self._write("e1.json", {"raw": [], "lines": ["a"]})
        p2 = self._write("e2.json", {"raw": [1.0], "lines": []})
        p3 = self._write("e3.json", {})
        for p in (p1, p2, p3):
            self.assertIsNone(gs_captions.load_segments(p, 5.0))

    def test_zero_total_returns_none(self):
        path = self._write("zero.json", {"raw": [0.0, 0.0], "lines": ["a", "b"]})
        self.assertIsNone(gs_captions.load_segments(path, 5.0))

    def test_ratio_scales_segments(self):
        path = self._write("ok.json", {
            "raw": [1.0, 2.0], "lines": ["a", "b"],
            "pause": 0.0, "tease_after": 0, "tease_dur": 0.0,
        })
        segs = gs_captions.load_segments(path, 6.0)  # total=3 -> ratio=2
        self.assertIsNotNone(segs)
        self.assertEqual(len(segs), 2)
        self.assertAlmostEqual(segs[0]["start"], 0.0)
        self.assertAlmostEqual(segs[0]["dur"], 2.0)
        self.assertAlmostEqual(segs[1]["start"], 2.0)
        self.assertAlmostEqual(segs[1]["dur"], 4.0)
        self.assertEqual([s["text"] for s in segs], ["a", "b"])

    def test_pause_null_does_not_break(self):
        path = self._write("nulls.json", {
            "raw": [1.0, 1.0], "lines": ["a", "b"],
            "pause": None, "tease_after": None, "tease_dur": None,
        })
        segs = gs_captions.load_segments(path, 4.0)  # total=2 -> ratio=2
        self.assertIsNotNone(segs)
        self.assertAlmostEqual(segs[0]["start"], 0.0)
        self.assertAlmostEqual(segs[0]["dur"], 2.0)
        self.assertAlmostEqual(segs[1]["start"], 2.0)
        self.assertAlmostEqual(segs[1]["dur"], 2.0)

    def test_pause_adds_gap_between_segments_scaled(self):
        path = self._write("pause.json", {
            "raw": [1.0, 1.0], "lines": ["a", "b"],
            "pause": 0.5, "tease_after": 0, "tease_dur": 0.0,
        })
        # total = 2 + 0.5 = 2.5; dur=5 -> ratio=2
        segs = gs_captions.load_segments(path, 5.0)
        self.assertAlmostEqual(segs[0]["start"], 0.0)
        self.assertAlmostEqual(segs[0]["dur"], 2.0)
        self.assertAlmostEqual(segs[1]["start"], 3.0)
        self.assertAlmostEqual(segs[1]["dur"], 2.0)

    def test_tease_after_adds_tease_dur_scaled(self):
        path = self._write("tease.json", {
            "raw": [1.0, 1.0], "lines": ["a", "b"],
            "pause": 0.5, "tease_after": 1, "tease_dur": 1.0,
        })
        # total = 2 + 0.5 + 1.0 = 3.5; dur=7 -> ratio=2
        segs = gs_captions.load_segments(path, 7.0)
        self.assertAlmostEqual(segs[0]["start"], 0.0)
        self.assertAlmostEqual(segs[0]["dur"], 2.0)
        # после первого: 1*2 + 0.5*2 + 1.0*2 = 5.0
        self.assertAlmostEqual(segs[1]["start"], 5.0)
        self.assertAlmostEqual(segs[1]["dur"], 2.0)

    def test_tease_after_other_index_does_not_shift(self):
        path = self._write("tease2.json", {
            "raw": [1.0, 1.0], "lines": ["a", "b"],
            "pause": 0.5, "tease_after": 2, "tease_dur": 1.0,
        })
        # total = 3.5; dur=7 -> ratio=2; сдвиг только ПОСЛЕ idx==2
        segs = gs_captions.load_segments(path, 7.0)
        self.assertAlmostEqual(segs[1]["start"], 3.0)
        self.assertAlmostEqual(segs[1]["dur"], 2.0)


class TestDynamicCaptions(unittest.TestCase):
    def test_timing_path_none_uses_fallback_segment(self):
        text = "привет мир"
        with mock.patch.object(gs_captions, "build_caption_clips",
                               return_value=["clip"]) as m_build:
            out = gs_captions.dynamic_captions(text, "/tmp", "cap1", 5.0,
                                               timing_path=None)
        self.assertEqual(out, ["clip"])
        pad = gs_captions.XF if gs_captions.XF > 0 else 0
        segs = m_build.call_args[0][0]
        self.assertEqual(segs, [{
            "text": text, "start": 0.0, "dur": max(1.0, 5.0 - pad),
        }])
        self.assertEqual(m_build.call_args[0][1:], ("/tmp", "cap1", 5.0))

    def test_fallback_dur_has_minimum_one_second(self):
        text = "коротко"
        with mock.patch.object(gs_captions, "build_caption_clips",
                               return_value=[]) as m_build:
            gs_captions.dynamic_captions(text, "/tmp", "cap1", 0.5,
                                         timing_path=None)
        segs = m_build.call_args[0][0]
        self.assertEqual(segs[0]["dur"], 1.0)

    def test_fallback_with_zero_xf_uses_full_dur(self):
        with mock.patch.object(gs_captions, "XF", 0.0), \
             mock.patch.object(gs_captions, "build_caption_clips",
                               return_value=[]) as m_build:
            gs_captions.dynamic_captions("t", "/tmp", "c", 3.0, timing_path=None)
        segs = m_build.call_args[0][0]
        self.assertEqual(segs[0]["dur"], 3.0)

    def test_missing_timing_file_falls_back(self):
        with mock.patch.object(gs_captions, "build_caption_clips",
                               return_value=[]) as m_build:
            gs_captions.dynamic_captions("текст", "/tmp", "c", 4.0,
                                         timing_path="/nonexistent/cap_t1.json")
        segs = m_build.call_args[0][0]
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0]["text"], "текст")
        self.assertEqual(segs[0]["start"], 0.0)

    def test_load_segments_none_falls_back(self):
        with mock.patch.object(gs_captions, "load_segments", return_value=None) as m_ls, \
             mock.patch.object(gs_captions, "build_caption_clips",
                               return_value=[]) as m_build:
            gs_captions.dynamic_captions("текст", "/tmp", "c", 4.0,
                                         timing_path="t.json")
        m_ls.assert_called_once_with("t.json", 4.0)
        segs = m_build.call_args[0][0]
        self.assertEqual(segs[0]["text"], "текст")

    def test_valid_segments_are_passed_through(self):
        segs = [{"text": "a", "start": 0.0, "dur": 2.0}]
        with mock.patch.object(gs_captions, "load_segments",
                               return_value=segs) as m_ls, \
             mock.patch.object(gs_captions, "build_caption_clips",
                               return_value=["x"]) as m_build:
            out = gs_captions.dynamic_captions("t", "/tmp", "c", 10.0,
                                               timing_path="t.json")
        self.assertEqual(out, ["x"])
        m_ls.assert_called_once_with("t.json", 10.0)
        self.assertIs(m_build.call_args[0][0], segs)


if __name__ == "__main__":
    unittest.main()
