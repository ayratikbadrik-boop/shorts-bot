# -*- coding: utf-8 -*-
"""Unit-тесты gs_utils: dialogue_lines, plain_text, scene_hook."""
import os
import sys
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tests._stubs import install_moviepy_stub  # noqa: E402

install_moviepy_stub()

from shorts_bot.media import gs_utils  # noqa: E402


class TestDialogueLines(unittest.TestCase):
    def test_speaker_is_lowercased_and_text_kept(self):
        self.assertEqual(
            gs_utils.dialogue_lines("Анна: Привет, мир!"),
            [("анна", "Привет, мир!")],
        )

    def test_two_word_name_is_speaker(self):
        self.assertEqual(
            gs_utils.dialogue_lines("Иван Петров: Это факт."),
            [("иван петров", "Это факт.")],
        )

    def test_hyphenated_name_is_speaker(self):
        self.assertEqual(
            gs_utils.dialogue_lines("Иван-Пётр: ок"),
            [("иван-пётр", "ок")],
        )

    def test_latin_speaker(self):
        self.assertEqual(
            gs_utils.dialogue_lines("Alice: hello"),
            [("alice", "hello")],
        )

    def test_not_speakers_are_stripped(self):
        for word in ("Факт", "Внимание", "Итог", "Вывод", "Совет", "Ответ",
                     "Вопрос", "Привет", "Итак", "Например", "Секрет",
                     "Правда", "Фокус", "Проверь", "Кстати", "Важно",
                     "Интересно", "Запомни"):
            out = gs_utils.dialogue_lines(f"{word}: содержимое")
            self.assertEqual(out, [(None, "содержимое")], msg=word)

    def test_not_speakers_set_matches_stripped_lowercase(self):
        for word in ("факт", "внимание", "итог", "вывод", "совет", "ответ",
                     "вопрос", "привет", "итак", "например", "запомни",
                     "секрет", "правда", "фокус", "проверь", "кстати",
                     "интересно", "важно"):
            self.assertIn(word, gs_utils._NOT_SPEAKERS)

    def test_filler_yes_is_not_stripped(self):
        # филлеры ("да"/"нет"/"ок") намеренно НЕ в _NOT_SPEAKERS
        self.assertEqual(
            gs_utils.dialogue_lines("Да: это правда"),
            [("да", "это правда")],
        )

    def test_line_without_colon_is_plain_text(self):
        self.assertEqual(
            gs_utils.dialogue_lines("Просто строка без спикера"),
            [(None, "Просто строка без спикера")],
        )

    def test_empty_lines_are_skipped(self):
        text = "Анна: раз\n\n   \nБорис: два\n"
        self.assertEqual(
            gs_utils.dialogue_lines(text),
            [("анна", "раз"), ("борис", "два")],
        )

    def test_empty_string_returns_empty_list(self):
        self.assertEqual(gs_utils.dialogue_lines(""), [])
        self.assertEqual(gs_utils.dialogue_lines("   \n  "), [])

    def test_speaker_with_extra_spaces_before_colon(self):
        self.assertEqual(
            gs_utils.dialogue_lines("Анна   :   текст"),
            [("анна", "текст")],
        )

    def test_lowercase_word_before_colon_is_not_speaker(self):
        self.assertEqual(
            gs_utils.dialogue_lines("привет: мир"),
            [(None, "привет: мир")],
        )


class TestPlainText(unittest.TestCase):
    def test_removes_plus_and_asterisk(self):
        self.assertEqual(
            gs_utils.plain_text("Это +важно+ и *очень* нужно"),
            "Это важно и очень нужно",
        )

    def test_keeps_underscore_and_hash(self):
        self.assertEqual(
            gs_utils.plain_text("#1 факт про snake_case"),
            "#1 факт про snake_case",
        )

    def test_strips_speaker_prefix_via_dialogue_lines(self):
        out = gs_utils.plain_text("Анна: +привет+ *мир*")
        self.assertEqual(out, "привет мир")

    def test_joins_multiple_lines_with_space(self):
        out = gs_utils.plain_text("А: раз\nБ: два")
        self.assertEqual(out, "раз два")

    def test_empty_text(self):
        self.assertEqual(gs_utils.plain_text(""), "")

    def test_strips_markdown_bold_and_italic(self):
        self.assertEqual(
            gs_utils.plain_text("**жирный** и *курсив*"),
            "жирный и курсив",
        )


class TestSceneHook(unittest.TestCase):
    def test_takes_first_five_words_upper_with_question(self):
        self.assertEqual(
            gs_utils.scene_hook("один два три четыре пять шесть семь"),
            "ОДИН ДВА ТРИ ЧЕТЫРЕ ПЯТЬ?",
        )

    def test_short_text(self):
        self.assertEqual(gs_utils.scene_hook("привет мир"), "ПРИВЕТ МИР?")

    def test_really_exclamation_question_gives_single_question_mark(self):
        hook = gs_utils.scene_hook("Really?!")
        self.assertEqual(hook, "REALLY?")
        self.assertEqual(hook.count("?"), 1)

    def test_trailing_punctuation_is_stripped(self):
        self.assertEqual(gs_utils.scene_hook("Вау!!!"), "ВАУ?")
        self.assertEqual(gs_utils.scene_hook("Точка."), "ТОЧКА?")
        self.assertEqual(gs_utils.scene_hook("Тире —"), "ТИРЕ?")

    def test_strips_speaker_prefix(self):
        self.assertEqual(
            gs_utils.scene_hook("Анна: один два три четыре пять шесть"),
            "ОДИН ДВА ТРИ ЧЕТЫРЕ ПЯТЬ?",
        )

    def test_empty_text_returns_empty(self):
        self.assertEqual(gs_utils.scene_hook(""), "")
        self.assertEqual(gs_utils.scene_hook(None), "")
        self.assertEqual(gs_utils.scene_hook("   "), "")

    def test_only_punctuation_returns_empty(self):
        self.assertEqual(gs_utils.scene_hook("?!"), "")
        self.assertEqual(gs_utils.scene_hook("..."), "")

    def test_collapses_whitespace(self):
        self.assertEqual(
            gs_utils.scene_hook("один    два\tтри"),
            "ОДИН ДВА ТРИ?",
        )

    def test_legacy_alias_exists(self):
        self.assertIs(gs_utils._scene_hook, gs_utils.scene_hook)


if __name__ == "__main__":
    unittest.main()
