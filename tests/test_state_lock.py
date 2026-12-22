# -*- coding: utf-8 -*-
"""Тесты блокировки state.json и учёта youtube_en (идемпотентность)."""
import contextlib
import os
import subprocess
import sys
import threading
import time
import uuid
import unittest
from pathlib import Path
from unittest.mock import patch

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from shorts_bot.infra import gs_state  # noqa: E402


@contextlib.contextmanager
def _env(**values):
    with patch.dict(os.environ, values):
        yield


class _StateLockBase(unittest.TestCase):
    def setUp(self):
        test_dir = os.path.dirname(os.path.abspath(__file__))
        self.state_path = Path(test_dir) / (
            f".state-test-{os.getpid()}-{uuid.uuid4().hex}.json")
        self.lock_path = self.state_path.with_name(self.state_path.name + ".lock")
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
        for leftover in self.state_path.parent.glob(self.state_path.name + ".lock.stale.*"):
            try:
                leftover.unlink(missing_ok=True)
            except OSError:
                pass


class TestStateLock(_StateLockBase):
    def test_lock_acquired_and_released(self):
        self.assertFalse(self.lock_path.exists())
        with gs_state.state_lock():
            self.assertTrue(self.lock_path.exists())
            body = self.lock_path.read_text(encoding="ascii")
            self.assertIn(str(os.getpid()), body)
        self.assertFalse(self.lock_path.exists())

    def test_lock_released_on_exception(self):
        with self.assertRaises(RuntimeError):
            with gs_state.state_lock():
                raise RuntimeError("boom")
        self.assertFalse(self.lock_path.exists())

    def test_reentrant_same_thread(self):
        with gs_state.state_lock():
            with gs_state.state_lock():
                self.assertTrue(self.lock_path.exists())
            # внутренний выход не снимает внешний lock
            self.assertTrue(self.lock_path.exists())
        self.assertFalse(self.lock_path.exists())

    def test_nested_state_ops_do_not_deadlock(self):
        # record_publication → mark_published → record_publication — всё
        # под одним lock, вложенные вызовы не дедлочатся.
        with gs_state.state_lock():
            gs_state.record_publication("r1", "vk", "ok", topic="Тема")
            gs_state.mark_published("r1", "Тема", platform="telegram")
        self.assertEqual(gs_state.published_platforms("r1"), {"vk", "telegram"})

    def test_timeout_when_locked_by_other_process(self):
        self.lock_path.write_text("999999 0.0 other\n", encoding="ascii")
        with _env(STATE_LOCK_TIMEOUT="0.15", STATE_LOCK_STALE="60"):
            started = time.monotonic()
            with self.assertRaises(TimeoutError):
                with gs_state.state_lock():
                    pass
            self.assertGreaterEqual(time.monotonic() - started, 0.1)
        # чужой свежий lock не тронут
        self.assertTrue(self.lock_path.exists())

    def test_waits_for_lock_and_acquires_after_release(self):
        self.lock_path.write_text("999999 0.0 other\n", encoding="ascii")

        def _release_later():
            time.sleep(0.15)
            try:
                self.lock_path.unlink()
            except OSError:
                pass

        t = threading.Thread(target=_release_later)
        t.start()
        acquired = False
        try:
            with _env(STATE_LOCK_TIMEOUT="3", STATE_LOCK_STALE="60"):
                with gs_state.state_lock():
                    acquired = True
        finally:
            t.join()
        self.assertTrue(acquired)
        self.assertFalse(self.lock_path.exists())

    def test_stale_lock_is_broken(self):
        self.lock_path.write_text("999999 0.0 dead\n", encoding="ascii")
        old = time.time() - 600
        os.utime(self.lock_path, (old, old))
        with _env(STATE_LOCK_TIMEOUT="0.5", STATE_LOCK_STALE="1"):
            with gs_state.state_lock():
                self.assertTrue(self.lock_path.exists())
                self.assertNotIn("dead", self.lock_path.read_text(encoding="ascii"))
        self.assertFalse(self.lock_path.exists())

    def test_release_does_not_remove_foreign_lock(self):
        with gs_state.state_lock():
            # Кто-то посчитал наш lock залипшим и перехватил файл.
            self.lock_path.write_text("12345 0.0 foreign\n", encoding="ascii")
        # чужой lock не удалён
        self.assertEqual(self.lock_path.read_text(encoding="ascii").strip(),
                         "12345 0.0 foreign")
        self.lock_path.unlink()

    def test_parallel_threads_no_lost_updates(self):
        errors = []
        n = 12

        def writer(prefix):
            try:
                for i in range(n):
                    gs_state.add_used_topic(f"{prefix}-{i}")
                    gs_state.record_publication(f"{prefix}-run{i}", "vk", "ok",
                                                topic=f"{prefix}-{i}")
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(f"p{k}",)) for k in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
            self.assertFalse(t.is_alive())
        self.assertEqual(errors, [])
        topics = {t.lower() for t in gs_state.used_topics()}
        for k in range(2):
            for i in range(n):
                self.assertIn(f"p{k}-{i}", topics)
                self.assertIn("vk", gs_state.published_platforms(f"p{k}-run{i}"))

    def test_parallel_processes_no_lost_updates(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = dict(os.environ)
        env["STATE_PATH"] = str(self.state_path)
        env["STATE_LOCK_TIMEOUT"] = "20"
        env["PYTHONIOENCODING"] = "utf-8"
        code = (
            "import sys\n"
            "from shorts_bot.infra import gs_state\n"
            "p = sys.argv[1]\n"
            "for i in range(8):\n"
            "    gs_state.add_used_topic(f'{p}-{i}')\n"
            "    gs_state.record_publication(f'{p}-run{i}', 'vk', 'ok', topic=f'{p}-{i}')\n"
        )
        procs = [
            subprocess.Popen([sys.executable, "-X", "utf8", "-c", code, f"proc{k}"],
                             cwd=root, env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            for k in range(3)
        ]
        outs = [p.communicate(timeout=60) for p in procs]
        for p, (_out, err) in zip(procs, outs, strict=True):
            self.assertEqual(p.returncode, 0, err.decode("utf-8", "replace"))
        topics = {t.lower() for t in gs_state.used_topics()}
        for k in range(3):
            for i in range(8):
                self.assertIn(f"proc{k}-{i}", topics)
                self.assertIn("vk", gs_state.published_platforms(f"proc{k}-run{i}"))
        self.assertFalse(self.lock_path.exists())

    def test_save_retries_permission_error_on_replace(self):
        real_replace = os.replace
        calls = []

        def flaky(src, dst):
            calls.append(1)
            if len(calls) == 1:
                raise PermissionError("busy")
            return real_replace(src, dst)

        with patch.object(gs_state.os, "replace", side_effect=flaky):
            gs_state.record_publication("r-retry", "vk", "ok", topic="Тема")
        self.assertEqual(len(calls), 2)
        self.assertTrue(gs_state.is_platform_published("r-retry", "vk"))

    def test_lock_env_settings_parsed(self):
        with _env(STATE_LOCK_TIMEOUT="5.5", STATE_LOCK_STALE="7"):
            self.assertEqual(gs_state._lock_timeout(), 5.5)
            self.assertEqual(gs_state._lock_stale(), 7.0)
        with _env(STATE_LOCK_TIMEOUT="bad", STATE_LOCK_STALE="bad"):
            self.assertEqual(gs_state._lock_timeout(), gs_state.STATE_LOCK_TIMEOUT)
            self.assertEqual(gs_state._lock_stale(), gs_state.STATE_LOCK_STALE)


class TestYoutubeEnPublications(_StateLockBase):
    def test_youtube_en_ok_covers_youtube(self):
        gs_state.record_publication("r-en", "youtube_en", "ok", topic="Тема", lang="en")
        self.assertTrue(gs_state.is_platform_published("r-en", "youtube_en"))
        self.assertTrue(gs_state.is_platform_published("r-en", "youtube"))
        self.assertTrue(gs_state.is_published("r-en"))
        self.assertEqual(gs_state.published_platforms("r-en"), {"youtube_en"})

    def test_youtube_ru_does_not_block_en_retry(self):
        gs_state.record_publication("r-ru", "youtube", "ok", topic="Тема", lang="ru")
        self.assertTrue(gs_state.is_platform_published("r-ru", "youtube"))
        self.assertFalse(gs_state.is_platform_published("r-ru", "youtube_en"))

    def test_youtube_legacy_without_lang_blocks_en_duplicate(self):
        gs_state.record_publication("r-old", "youtube", "ok", topic="Тема")
        self.assertTrue(gs_state.is_platform_published("r-old", "youtube_en"))

    def test_youtube_ru_failed_does_not_block_retry(self):
        gs_state.record_publication("r-f", "youtube", "failed", topic="Тема")
        self.assertFalse(gs_state.is_platform_published("r-f", "youtube"))
        self.assertFalse(gs_state.is_platform_published("r-f", "youtube_en"))


if __name__ == "__main__":
    unittest.main()
