# -*- coding: utf-8 -*-
"""Тесты leaf-модуля gs_dotenv (без сети и без зависимости от python-dotenv)."""

import os
import sys
import tempfile
import types
import unittest
from unittest import mock

from shorts_bot.infra import gs_dotenv


class TestLoadEnvFile(unittest.TestCase):
    def test_missing_file_is_silent_noop(self):
        calls = []

        def fake_load(*args, **kwargs):
            calls.append((args, kwargs))
            return True

        fake = types.SimpleNamespace(load_dotenv=fake_load)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "missing.env")
            with mock.patch.dict(sys.modules, {"dotenv": fake}):
                self.assertFalse(gs_dotenv.load_env_file(path))
        self.assertEqual(calls, [])

    def test_missing_package_is_silent_noop(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, ".env")
            with open(path, "w", encoding="utf-8") as f:
                f.write("GS_DOTENV_X=1\n")
            with mock.patch.dict(sys.modules, {"dotenv": None}):
                self.assertFalse(gs_dotenv.load_env_file(path))

    def test_default_path_used(self):
        calls = []

        def fake_load(path, override=False, **kwargs):
            calls.append((path, override))
            return True

        fake = types.SimpleNamespace(load_dotenv=fake_load)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, ".env")
            with open(path, "w", encoding="utf-8") as f:
                f.write("GS_DOTENV_X=1\n")
            with mock.patch.dict(sys.modules, {"dotenv": fake}):
                self.assertTrue(gs_dotenv.load_env_file(path))
        self.assertEqual(calls, [(path, False)])

    def test_load_dotenv_failure_is_silent_noop(self):
        def fake_load(*args, **kwargs):
            raise RuntimeError("boom")

        fake = types.SimpleNamespace(load_dotenv=fake_load)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, ".env")
            with open(path, "w", encoding="utf-8") as f:
                f.write("GS_DOTENV_X=1\n")
            with mock.patch.dict(sys.modules, {"dotenv": fake}):
                self.assertFalse(gs_dotenv.load_env_file(path))

    def test_existing_env_not_overridden(self):
        try:
            import dotenv  # noqa: F401
        except Exception:
            self.skipTest("python-dotenv не установлен")
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, ".env")
            with open(path, "w", encoding="utf-8") as f:
                f.write("GS_DOTENV_KEEP=from_file\nGS_DOTENV_FILL=from_file\n")
            with mock.patch.dict(
                os.environ, {"GS_DOTENV_KEEP": "from_env"}, clear=False
            ):
                os.environ.pop("GS_DOTENV_FILL", None)
                self.assertTrue(gs_dotenv.load_env_file(path))
                self.assertEqual(os.environ.get("GS_DOTENV_KEEP"), "from_env")
                self.assertEqual(os.environ.get("GS_DOTENV_FILL"), "from_file")


if __name__ == "__main__":
    unittest.main()
