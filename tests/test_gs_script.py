# -*- coding: utf-8 -*-
import os
import sys
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tests._stubs import install_moviepy_stub  # noqa: E402
install_moviepy_stub()

from shorts_bot.content import gs_script  # noqa: E402


class TestWordBudget(unittest.TestCase):
    def test_formula(self):
        expected = int(max(0.0, gs_script.MAX_TOTAL_SEC - 6.5) * 1.8)
        self.assertEqual(gs_script._MAX_WORDS_SAFE, expected)

    def test_budget_shape(self):
        lo, hi = gs_script.TOTAL_WORDS_BUDGET
        self.assertEqual(lo, 70)
        self.assertEqual(hi, max(70, min(120, gs_script._MAX_WORDS_SAFE)))

    def test_budget_from_speed(self):
        # (MAX_TOTAL_SEC - 6.5) * скорость, кламп 70..120
        expected_hi = max(70, min(120, int((gs_script.MAX_TOTAL_SEC - 6.5) * 2.0)))
        with mock.patch("shorts_bot.content.gs_tts.tts_words_per_sec", return_value=2.0):
            lo, hi = gs_script.words_budget("ru")
        self.assertEqual(lo, 70)
        self.assertEqual(hi, expected_hi)

    def test_budget_clamps_low_and_high(self):
        with mock.patch("shorts_bot.content.gs_tts.tts_words_per_sec", return_value=0.1):
            self.assertEqual(gs_script.words_budget("ru"), (70, 70))
        with mock.patch("shorts_bot.content.gs_tts.tts_words_per_sec", return_value=50.0):
            self.assertEqual(gs_script.words_budget("ru"), (70, 120))
        # отрицательная/мусорная скорость → дефолт
        with mock.patch("shorts_bot.content.gs_tts.tts_words_per_sec", return_value=-1):
            self.assertEqual(gs_script.words_budget("ru"),
                             gs_script.TOTAL_WORDS_BUDGET)

    def test_budget_no_data_uses_default(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            env = {"TTS_CACHE_DIR": td}
            old = os.environ.pop("TTS_SPEED_FILE", None)
            try:
                with mock.patch.dict(os.environ, env):
                    self.assertEqual(gs_script.words_budget("ru"),
                                     gs_script.TOTAL_WORDS_BUDGET)
            finally:
                if old is not None:
                    os.environ["TTS_SPEED_FILE"] = old

    def test_budget_uses_recorded_speed(self):
        import tempfile
        from shorts_bot.content import gs_tts
        with tempfile.TemporaryDirectory() as td:
            old_file = os.environ.pop("TTS_SPEED_FILE", None)
            try:
                with mock.patch.dict(os.environ, {"TTS_CACHE_DIR": td}):
                    gs_tts.record_tts_speed(36, 20.0, "ru")  # 1.8 → дефолт
                    gs_tts.record_tts_speed(20, 10.0, "ru")  # 2.0 → EMA 1.86
                    wps = gs_tts.tts_words_per_sec("ru")
                    expected_hi = max(
                        70, min(120, int((gs_script.MAX_TOTAL_SEC - 6.5) * wps)))
                    self.assertEqual(gs_script.words_budget("ru"),
                                     (70, expected_hi))
            finally:
                if old_file is not None:
                    os.environ["TTS_SPEED_FILE"] = old_file


class TestFitSceneText(unittest.TestCase):
    def test_trim_keeps_both_lines(self):
        out = gs_script._trim_dialogue_words(
            "Почему небо синее?\nСолнечный свет рассеивается в атмосфере сильнее всего.",
            8,
        )
        self.assertEqual(len(out.splitlines()), 2)
        self.assertLessEqual(len(out.split()), 8)

    def test_trim_removes_whole_extra_lines(self):
        out = gs_script._trim_dialogue_words("а б в\nг д\nе ж", 4)
        self.assertEqual(len(out.split()), 4)

    def test_fit_uses_llm_result(self):
        with mock.patch.object(
            gs_script, "_shorten_scene",
            return_value="Почему?\nПотому что.",
        ) as shorten:
            out = gs_script._fit_scene_text("Очень длинный вопрос?\nОчень длинный ответ!", 4)
        self.assertEqual(out, "Почему?\nПотому что.")
        shorten.assert_called_once()
        self.assertEqual(shorten.call_args.kwargs["min_words"], 4)

    def test_fit_falls_back_when_llm_fails(self):
        with mock.patch.object(gs_script, "_shorten_scene", return_value=None):
            out = gs_script._fit_scene_text("Слова слова слова\nЕщё слова слова слова", 5)
        self.assertIsNotNone(out)
        self.assertLessEqual(len(gs_script.plain_text(out).split()), 5)

    def test_fit_returns_none_if_already_short(self):
        self.assertIsNone(gs_script._fit_scene_text("Коротко и ясно.", 5))


class TestWordsCount(unittest.TestCase):
    def test_simple(self):
        self.assertEqual(gs_script._words_count([{"text": "a b c"}, {"text": "d e"}]), 5)

    def test_stress_markers_removed(self):
        # plain_text вырезает "+" — маркеры акцента не должны считаться словами.
        self.assertEqual(gs_script._words_count([{"text": "при+вет ми+р"}]), 2)

    def test_speaker_prefix_stripped(self):
        # "Факт: ..." — структурный ярлык, а не слово.
        self.assertEqual(gs_script._words_count([{"text": "Факт: кит дышит"}]), 2)


class TestParseSceneArray(unittest.TestCase):
    def test_plain_array(self):
        out = gs_script._parse_scene_array('[{"text": "Привет", "prompt": "к"}]')
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["text"], "Привет")

    def test_fenced_json(self):
        out = gs_script._parse_scene_array('```json\n[{"text": "x"}]\n```')
        self.assertEqual(len(out), 1)

    def test_scenes_key(self):
        out = gs_script._parse_scene_array('{"scenes": [{"text": "x"}, {"text": "y"}]}')
        self.assertEqual(len(out), 2)

    def test_single_key_dict(self):
        out = gs_script._parse_scene_array('{"data": [{"text": "x"}]}')
        self.assertEqual(len(out), 1)

    def test_string_items(self):
        raw = '[{"text": "x"}, "{\\"text\\": \\"y\\"}"]'
        out = gs_script._parse_scene_array(raw)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[1]["text"], "y")

    def test_not_json(self):
        self.assertIsNone(gs_script._parse_scene_array("не json"))

    def test_empty_list(self):
        self.assertIsNone(gs_script._parse_scene_array("[]"))

    def test_dict_input(self):
        # dict без ключа "text" сериализуется в JSON и парсится как массив сцен.
        out = gs_script._parse_scene_array({"scenes": [{"text": "x"}]})
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["text"], "x")

    def test_list_input_none(self):
        # list — не сырой ответ модели, а уже распарсенный массив: функция его не принимает.
        self.assertIsNone(gs_script._parse_scene_array([{"text": "x"}]))


class TestDedupe(unittest.TestCase):
    def test_duplicates(self):
        scenes = [{"text": "Привет"}, {"text": " привет "}, {"text": "Другой"}]
        out = gs_script._dedupe_scenes(scenes)
        self.assertEqual(len(out), 2)


class TestCta(unittest.TestCase):
    def test_is_cta(self):
        self.assertTrue(gs_script._is_cta({"text": "Подписывайся — дальше ещё интереснее!"}))
        self.assertTrue(gs_script._is_cta({"text": "поставь лайк"}))
        self.assertFalse(gs_script._is_cta({"text": "Кит дышит через дыхало"}))
        self.assertFalse(gs_script._is_cta("not a dict"))


class TestAsQuestion(unittest.TestCase):
    def test_adds_question(self):
        self.assertEqual(gs_script._as_question("Почему кит"), "Почему кит?")

    def test_keeps_question(self):
        self.assertEqual(gs_script._as_question("Почему кит?"), "Почему кит?")

    def test_empty(self):
        self.assertEqual(gs_script._as_question(""), "О чём этот ролик?")


class TestStripListMarker(unittest.TestCase):
    def test_markers(self):
        self.assertEqual(gs_script._strip_list_marker("1. Заголовок"), "Заголовок")
        self.assertEqual(gs_script._strip_list_marker("2) Заголовок"), "Заголовок")
        self.assertEqual(gs_script._strip_list_marker("- Заголовок"), "Заголовок")
        self.assertEqual(gs_script._strip_list_marker("• Заголовок"), "Заголовок")


class TestTopicAboutHoliday(unittest.TestCase):
    def test_match(self):
        self.assertTrue(gs_script._topic_about_holiday("Новый год", {"name": "Новый год"}))

    def test_no_match(self):
        self.assertFalse(gs_script._topic_about_holiday("Космос", {"name": "Новый год"}))


class TestFallbackScenes(unittest.TestCase):
    def test_six_scenes_cta_last(self):
        scenes = gs_script.fallback_scenes("Почему кит", "", "зверёк")
        self.assertEqual(len(scenes), 6)
        self.assertTrue(gs_script._is_cta(scenes[-1]))
        self.assertIn("hook", scenes[0])


if __name__ == "__main__":
    unittest.main()
