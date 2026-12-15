# -*- coding: utf-8 -*-
import json
import os
import uuid
import unittest
from pathlib import Path
from unittest.mock import patch

import gs_state


class TestState(unittest.TestCase):
    def setUp(self):
        # Файл состояния рядом с тестом — внутри workspace. Иначе
        # DSH-песочница блокирует запись в %TEMP% (PermissionError).
        test_dir = os.path.dirname(os.path.abspath(__file__))
        probe_path = os.path.join(test_dir, f".write-probe-{os.getpid()}")
        try:
            with open(probe_path, "w", encoding="utf-8") as fh:
                fh.write("1")
            os.remove(probe_path)
        except OSError as exc:
            # Ограничение окружения (файловая песочница), а не ошибка кода:
            # в обычном терминале и в CI тесты выполняются полностью.
            self.skipTest(f"запись в tests/ запрещена окружением: {exc}")
        self.state_path = Path(test_dir) / (
            f".state-test-{os.getpid()}-{uuid.uuid4().hex}.json")
        patcher = patch.object(gs_state, "STATE_PATH", self.state_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._cleanup_state_files)

    def _cleanup_state_files(self):
        for suffix in ("", ".corrupt", ".tmp"):
            try:
                self.state_path.with_name(self.state_path.name + suffix).unlink(
                    missing_ok=True)
            except OSError:
                pass

    def test_load_missing_empty(self):
        self.assertEqual(gs_state._load(), {"published": [], "topics_used": {}, "failed": []})

    def test_load_corrupt_backs_up(self):
        self.state_path.write_text("не json", encoding="utf-8")
        self.assertEqual(gs_state._load(), {"published": [], "topics_used": {}, "failed": []})
        self.assertTrue(
            self.state_path.with_name(self.state_path.name + ".corrupt").exists())

    def test_mark_published_idempotent(self):
        gs_state.mark_published("run1", "Тема")
        gs_state.mark_published("run1", "Тема")
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(data["published"], ["run1"])

    def test_is_published(self):
        self.assertFalse(gs_state.is_published("run1"))
        gs_state.mark_published("run1", "Тема")
        self.assertTrue(gs_state.is_published("run1"))
        self.assertFalse(gs_state.is_published("run2"))

    def test_topic_on_cooldown(self):
        self.assertFalse(gs_state.topic_on_cooldown("Тема"))
        gs_state.mark_published("run1", "Тема")
        self.assertTrue(gs_state.topic_on_cooldown("Тема"))

    def test_mark_failed_appends(self):
        gs_state.mark_failed("run1", "render", "ошибка")
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(len(data["failed"]), 1)
        self.assertEqual(data["failed"][0]["run_id"], "run1")
        self.assertEqual(data["failed"][0]["stage"], "render")


if __name__ == "__main__":
    unittest.main()
