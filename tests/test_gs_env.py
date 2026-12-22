# -*- coding: utf-8 -*-
"""Тесты leaf-модуля gs_env (без moviepy и сети)."""

import os
import unittest
from unittest import mock

from shorts_bot.infra import gs_env


class TestCleanEnv(unittest.TestCase):
    def test_strips_quotes_and_spaces(self):
        with mock.patch.dict(os.environ, {"T": '  "hello"  '}, clear=False):
            self.assertEqual(gs_env.clean_env("T"), "hello")
        with mock.patch.dict(os.environ, {"T": "  'hello'  "}, clear=False):
            self.assertEqual(gs_env.clean_env("T"), "hello")
        with mock.patch.dict(os.environ, {"T": "   "}, clear=False):
            self.assertEqual(gs_env.clean_env("T"), "")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(gs_env.clean_env("MISSING"), "")


class TestEnvInt(unittest.TestCase):
    def test_valid_and_empty(self):
        with mock.patch.dict(os.environ, {"N": " 42 "}, clear=False):
            self.assertEqual(gs_env.env_int("N", 7), 42)
        with mock.patch.dict(os.environ, {"N": "  "}, clear=False):
            self.assertEqual(gs_env.env_int("N", 7), 7)

    def test_invalid_calls_callback_once_and_returns_default_object(self):
        default = object()
        seen = []
        with mock.patch.dict(os.environ, {"N": '"42.5"'}, clear=False):
            got = gs_env.env_int("N", default, on_invalid=seen.append)
        self.assertIs(got, default)
        self.assertEqual(seen, ["42.5"])

    def test_quoted_int(self):
        with mock.patch.dict(os.environ, {"N": '" -3 "'}, clear=False):
            self.assertEqual(gs_env.env_int("N", 0), -3)


class TestEnvFloat(unittest.TestCase):
    def test_valid_invalid_and_quoted(self):
        with mock.patch.dict(os.environ, {"F": " 0.25 "}, clear=False):
            self.assertEqual(gs_env.env_float("F", 1.0), 0.25)
        with mock.patch.dict(os.environ, {"F": "'1.5'"}, clear=False):
            self.assertEqual(gs_env.env_float("F", 0.0), 1.5)
        seen = []
        with mock.patch.dict(os.environ, {"F": "abc"}, clear=False):
            self.assertEqual(gs_env.env_float("F", 2.5, on_invalid=seen.append), 2.5)
        self.assertEqual(seen, ["abc"])

    def test_empty_returns_default_without_callback(self):
        seen = []
        with mock.patch.dict(os.environ, {"F": ""}, clear=False):
            self.assertEqual(gs_env.env_float("F", 3.0, on_invalid=seen.append), 3.0)
        self.assertEqual(seen, [])


class TestEnvBool(unittest.TestCase):
    def test_truthy_and_falsy(self):
        for raw in ("1", "on", "yes", "true", " On ", '"TRUE"'):
            with mock.patch.dict(os.environ, {"B": raw}, clear=False):
                self.assertIs(gs_env.env_bool("B", False), True, raw)
        for raw in ("0", "off", "no", "false", " OFF "):
            with mock.patch.dict(os.environ, {"B": raw}, clear=False):
                self.assertIs(gs_env.env_bool("B", True), False, raw)

    def test_unknown_uses_callback_and_default(self):
        seen = []
        with mock.patch.dict(os.environ, {"B": "maybe"}, clear=False):
            self.assertIs(gs_env.env_bool("B", False, on_invalid=seen.append), False)
            self.assertIs(gs_env.env_bool("B", True), True)
        self.assertEqual(seen, ["maybe"])

    def test_empty_returns_default_without_callback(self):
        seen = []
        with mock.patch.dict(os.environ, {"B": ""}, clear=False):
            self.assertIs(gs_env.env_bool("B", True, on_invalid=seen.append), True)
        self.assertEqual(seen, [])


if __name__ == "__main__":
    unittest.main()
