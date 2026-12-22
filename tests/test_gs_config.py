# -*- coding: utf-8 -*-
import os
import unittest
from unittest.mock import patch

from shorts_bot.infra import gs_config


class TestCleanEnv(unittest.TestCase):
    def test_strips_whitespace(self):
        with patch.dict(os.environ, {"T_STRIP": "  abc  "}):
            self.assertEqual(gs_config._clean_env("T_STRIP"), "abc")

    def test_strips_quotes(self):
        with patch.dict(os.environ, {"T_STRIP": '"abc"'}):
            self.assertEqual(gs_config._clean_env("T_STRIP"), "abc")
        with patch.dict(os.environ, {"T_STRIP": "'abc'"}):
            self.assertEqual(gs_config._clean_env("T_STRIP"), "abc")

    def test_missing_returns_empty(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("T_NO_SUCH_VAR", None)
            self.assertEqual(gs_config._clean_env("T_NO_SUCH_VAR"), "")


class TestFlag(unittest.TestCase):
    def test_default_on(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("T_FLAG", None)
            self.assertTrue(gs_config._flag("T_FLAG", "on"))

    def test_off_values(self):
        for v in ("off", "0", "no", "false", "OFF", "False"):
            with patch.dict(os.environ, {"T_FLAG": v}):
                self.assertFalse(gs_config._flag("T_FLAG", "on"), v)

    def test_quoted_off(self):
        # FIX: кавычки снимаются — '"off"' должен отключать флаг.
        with patch.dict(os.environ, {"T_FLAG": '"off"'}):
            self.assertFalse(gs_config._flag("T_FLAG", "on"))

    def test_on_values(self):
        for v in ("on", "1", "yes", "true", "anything"):
            with patch.dict(os.environ, {"T_FLAG": v}):
                self.assertTrue(gs_config._flag("T_FLAG", "off"), v)


class TestSafeInt(unittest.TestCase):
    def test_valid(self):
        with patch.dict(os.environ, {"T_INT": "42"}):
            self.assertEqual(gs_config._safe_int("T_INT", 7), 42)

    def test_quoted_valid(self):
        with patch.dict(os.environ, {"T_INT": '"42"'}):
            self.assertEqual(gs_config._safe_int("T_INT", 7), 42)

    def test_invalid_falls_back(self):
        with patch.dict(os.environ, {"T_INT": "abc"}):
            self.assertEqual(gs_config._safe_int("T_INT", 7), 7)

    def test_missing_falls_back(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("T_INT", None)
            self.assertEqual(gs_config._safe_int("T_INT", 7), 7)


class TestSafeFloat(unittest.TestCase):
    def test_valid(self):
        with patch.dict(os.environ, {"T_FLT": "1.5"}):
            self.assertEqual(gs_config._safe_float("T_FLT", 0.5), 1.5)

    def test_invalid_falls_back(self):
        with patch.dict(os.environ, {"T_FLT": "x"}):
            self.assertEqual(gs_config._safe_float("T_FLT", 0.5), 0.5)


class TestConstants(unittest.TestCase):
    def test_whoosh_volume_clamped(self):
        self.assertTrue(0.0 <= gs_config.WHOOSH_VOLUME <= 1.0)

    def test_max_total_sec_clamped(self):
        self.assertTrue(10 <= gs_config.MAX_TOTAL_SEC <= 60)


if __name__ == "__main__":
    unittest.main()
