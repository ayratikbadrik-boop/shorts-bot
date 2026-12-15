# -*- coding: utf-8 -*-
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import gs_topics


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


if __name__ == "__main__":
    unittest.main()
