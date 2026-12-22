# -*- coding: utf-8 -*-
import json
import os
import uuid
import unittest
from pathlib import Path
from unittest.mock import patch

from shorts_bot.infra import gs_state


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
        for suffix in ("", ".corrupt", ".tmp", ".lock"):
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


class TestPlatformPublications(unittest.TestCase):
    def setUp(self):
        test_dir = os.path.dirname(os.path.abspath(__file__))
        self.state_path = Path(test_dir) / (
            f".state-test-{os.getpid()}-{uuid.uuid4().hex}.json")
        patcher = patch.object(gs_state, "STATE_PATH", self.state_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for suffix in ("", ".corrupt", ".tmp", ".lock"):
            try:
                self.state_path.with_name(self.state_path.name + suffix).unlink(
                    missing_ok=True)
            except OSError:
                pass

    def test_legacy_state_reads_as_published_everywhere(self):
        self.state_path.write_text(
            json.dumps({"published": ["old1"], "topics_used": {},
                        "failed": []}), encoding="utf-8")
        self.assertTrue(gs_state.is_published("old1"))
        for p in ("youtube", "vk", "vk_clip", "telegram"):
            self.assertTrue(gs_state.is_platform_published("old1", p))
        self.assertEqual(gs_state.published_platforms("old1"), {"*"})
        self.assertFalse(gs_state.is_platform_published("other", "vk"))

    def test_partial_success_recorded_per_platform(self):
        gs_state.record_publication("run1", "vk", "ok", topic="Тема")
        gs_state.record_publication("run1", "telegram", "failed",
                                    topic="Тема")
        self.assertTrue(gs_state.is_platform_published("run1", "vk"))
        self.assertFalse(gs_state.is_platform_published("run1", "telegram"))
        self.assertFalse(gs_state.is_platform_published("run1", "youtube"))
        self.assertTrue(gs_state.is_published("run1"))
        self.assertEqual(gs_state.published_platforms("run1"), {"vk"})
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertIn("run1", data["published"])
        self.assertIn("Тема", data["topics_used"])
        self.assertEqual(data["publications"]["run1"]["vk"]["status"], "ok")
        self.assertEqual(data["publications"]["run1"]["telegram"]["status"],
                         "failed")

    def test_failed_platform_alone_is_not_published(self):
        gs_state.record_publication("run2", "youtube", "failed")
        self.assertFalse(gs_state.is_published("run2"))
        self.assertFalse(gs_state.is_platform_published("run2", "youtube"))
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertNotIn("run2", data.get("published", []))

    def test_ok_never_downgraded_and_idempotent(self):
        gs_state.record_publication("run3", "vk", "ok", topic="Тема")
        gs_state.record_publication("run3", "vk", "failed", topic="Тема")
        gs_state.record_publication("run3", "vk", "ok", topic="Тема")
        self.assertTrue(gs_state.is_platform_published("run3", "vk"))
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(data["published"].count("run3"), 1)
        self.assertEqual(data["publications"]["run3"]["vk"]["status"], "ok")

    def test_invalid_platform_or_status_raises(self):
        with self.assertRaises(ValueError):
            gs_state.record_publication("r", "", "ok")
        with self.assertRaises(ValueError):
            gs_state.record_publication("r", "vk", "weird")

    def test_save_error_is_raised(self):
        with patch.object(gs_state.os, "replace",
                          side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                gs_state.record_publication("run4", "vk", "ok")
        # состояние не должно было измениться/появиться
        self.assertFalse(self.state_path.exists())
        tmp = self.state_path.with_name(self.state_path.name + ".tmp")
        self.assertFalse(tmp.exists())

    def test_mark_published_legacy_api_still_works(self):
        gs_state.mark_published("old2", "Тема")
        gs_state.mark_published("old2", "Тема")
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(data["published"], ["old2"])
        self.assertIn("Тема", data["topics_used"])


class TestTopicsJournal(unittest.TestCase):
    def setUp(self):
        test_dir = os.path.dirname(os.path.abspath(__file__))
        self.state_path = Path(test_dir) / (
            f".state-test-{os.getpid()}-{uuid.uuid4().hex}.json")
        patcher = patch.object(gs_state, "STATE_PATH", self.state_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        try:
            self.state_path.unlink(missing_ok=True)
        except OSError:
            pass

    def test_add_dedupe_case_insensitive_and_order(self):
        self.assertTrue(gs_state.add_used_topic("Тема А"))
        self.assertFalse(gs_state.add_used_topic("тема а"))
        self.assertTrue(gs_state.add_used_topic("Тема Б"))
        self.assertEqual(gs_state.used_topics(), ["Тема А", "Тема Б"])
        self.assertTrue(gs_state.has_used_topic("ТЕМА А"))
        self.assertFalse(gs_state.has_used_topic("Тема В"))

    def test_import_used_topics_merges_and_is_idempotent(self):
        gs_state.add_used_topic("Тема А")
        added = gs_state.import_used_topics(["Тема А", "Тема Б", " тема б ", ""])
        self.assertEqual(added, 1)
        self.assertEqual(gs_state.used_topics(), ["Тема А", "Тема Б"])
        self.assertEqual(gs_state.import_used_topics(["Тема Б"]), 0)


if __name__ == "__main__":
    unittest.main()
