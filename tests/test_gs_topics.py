# -*- coding: utf-8 -*-
import contextlib
import io
import json
import os
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from shorts_bot.infra import gs_state
from shorts_bot.infra import gs_topics


class TestRefusal(unittest.TestCase):
    def test_empty(self):
        self.assertTrue(gs_topics.looks_like_refusal(""))
        self.assertTrue(gs_topics.looks_like_refusal(None))

    def test_refusal_starters(self):
        self.assertTrue(gs_topics.looks_like_refusal("Не могу ответить на это"))
        self.assertTrue(gs_topics.looks_like_refusal("I can't help with that"))

    def test_leading_filler(self):
        self.assertTrue(gs_topics.looks_like_refusal("К сожалению, не могу помочь"))

    def test_normal_topic(self):
        self.assertFalse(gs_topics.looks_like_refusal("Почему кит не задыхается под водой"))

    def test_refusal_anywhere(self):
        self.assertTrue(gs_topics.looks_like_refusal("Поговорим о чём-нибудь ещё, ок?"))


class TestBadFact(unittest.TestCase):
    def test_normal(self):
        self.assertFalse(gs_topics._is_bad_fact("Почему кит не задыхается под водой"))

    def test_forbidden(self):
        self.assertTrue(gs_topics._is_bad_fact("Лечение рака"))
        self.assertTrue(gs_topics._is_bad_fact("Война и её последствия"))

    def test_word_boundary_no_false_positive(self):
        # «рак» не должен ловить «ракета», «мат» — «математика».
        self.assertFalse(gs_topics._is_bad_fact("Математика и матч по шахматам"))
        self.assertFalse(gs_topics._is_bad_fact("Ракетка для тенниса"))

    def test_word_forms(self):
        self.assertTrue(gs_topics._is_bad_fact("Смертей не избежать"))
        self.assertTrue(gs_topics._is_bad_fact("Танки и танков"))


class TestPickFallback(unittest.TestCase):
    def test_returns_fresh(self):
        used = ["Почему кит не задыхается под водой"]
        out = gs_topics._pick_fallback_topic(used)
        self.assertIn(out, gs_topics._FALLBACK_TOPICS)
        self.assertNotIn(out, used)

    def test_all_used_returns_member(self):
        out = gs_topics._pick_fallback_topic(list(gs_topics._FALLBACK_TOPICS))
        self.assertIn(out, gs_topics._FALLBACK_TOPICS)


class TestSelfTest(unittest.TestCase):
    def test_self_test_passes(self):
        self.assertTrue(gs_topics._self_test_blacklist(verbose=False))


class TestHolidaySeed(unittest.TestCase):
    def test_window_zero(self):
        with patch.object(gs_topics, "HOLIDAY_WINDOW", 0):
            self.assertIsNone(gs_topics.holiday_seed())

    def test_new_year_today(self):
        tz = timezone(timedelta(hours=3))
        with patch.object(gs_topics, "HOLIDAY_WINDOW", 21), \
             patch.object(gs_topics, "_msk_now",
                          return_value=datetime(2026, 1, 1, 12, 0, 0, tzinfo=tz)):
            seed = gs_topics.holiday_seed()
            self.assertEqual(seed["name"], "Новый год")
            self.assertEqual(seed["date"], "01.01")


class TestTopicsJournalSingleSource(unittest.TestCase):
    def setUp(self):
        self.dir = Path(os.path.dirname(os.path.abspath(__file__)))
        tag = f"{os.getpid()}-{uuid.uuid4().hex}"
        self.state_path = self.dir / f".state-topics-{tag}.json"
        self.legacy_path = self.dir / f".used-topics-{tag}.txt"
        for patcher in (
            patch.object(gs_state, "STATE_PATH", self.state_path),
            patch.object(gs_topics, "USED_TOPICS_FILE", str(self.legacy_path)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for p in (self.state_path, self.legacy_path,
                  self.state_path.with_name(self.state_path.name + ".tmp")):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass

    def _state(self):
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def test_read_migrates_legacy_file_into_state_once(self):
        gs_state.add_used_topic("Тема 1")
        self.legacy_path.write_text("Тема 1\nТема 2\nТема 2\n",
                                    encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            topics = gs_topics.read_used_topics()
        self.assertEqual(topics, ["Тема 1", "Тема 2"])
        self.assertIn("перенесено", out.getvalue())
        state = self._state()
        self.assertEqual(list(state["topics_used"].keys()),
                         ["Тема 1", "Тема 2"])
        # старый файл не переписываем
        self.assertEqual(self.legacy_path.read_text(encoding="utf-8"),
                         "Тема 1\nТема 2\nТема 2\n")
        # state — источник истины: без файла темы те же, дублей нет
        self.legacy_path.unlink()
        self.assertEqual(gs_topics.read_used_topics(), ["Тема 1", "Тема 2"])

    def test_save_writes_state_only_not_legacy_file(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            gs_topics.save_used_topic("Новая тема")
        self.assertIn("Тема записана в журнал", out.getvalue())
        self.assertFalse(self.legacy_path.exists())
        self.assertIn("Новая тема", self._state()["topics_used"])
        with contextlib.redirect_stdout(io.StringIO()) as out2:
            gs_topics.save_used_topic("новая тема")
        self.assertIn("уже была", out2.getvalue())
        self.assertEqual(list(self._state()["topics_used"].keys()),
                         ["Новая тема"])

    def test_save_skips_refusal_and_empty(self):
        gs_topics.save_used_topic("Не могу ответить на это")
        gs_topics.save_used_topic("   ")
        self.assertFalse(self.state_path.exists())

    def test_save_propagates_save_error(self):
        with patch.object(gs_state, "add_used_topic",
                          side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                gs_topics.save_used_topic("Тема")

    def test_read_respects_memory_limit(self):
        for t in ("Т1", "Т2", "Т3"):
            gs_state.add_used_topic(t)
        with patch.object(gs_topics, "USED_MEMORY", 1):
            self.assertEqual(gs_topics.read_used_topics(), ["Т2", "Т3"])


if __name__ == "__main__":
    unittest.main()
