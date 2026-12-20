# -*- coding: utf-8 -*-
"""Статические проверки-guard'ы для критичных мест workflow.

Это не запуск shell, а защита от случайного возврата опасных конструкций:
- VK refresh-токен не должен уходить в artifact открытым текстом;
- rotate-token не должен удалять зашифрованный токен после сбоя ротации;
- save-state не должен молча игнорировать конфликт rebase и ложный push.
"""
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHORTS = (ROOT / ".github" / "workflows" / "shorts.yml").read_text(encoding="utf-8")
TESTS = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")


def _between(text: str, start: str, end: str) -> str:
    i = text.index(start)
    j = text.index(end, i)
    return text[i:j]


class TestVkTokenArtifactGuards(unittest.TestCase):
    def test_plaintext_token_is_not_uploaded(self):
        self.assertNotIn("path: vk_new_refresh.txt", SHORTS)
        self.assertIn("path: vk_refresh_sealed.json", SHORTS)
        self.assertIn("seal_token(token, os.environ[\"VK_TOKEN_SEAL_PUBKEY\"])", SHORTS)
        self.assertIn("VK_TOKEN_SEAL_KEY", SHORTS)
        self.assertIn("open_token(sealed, priv)", SHORTS)

    def test_plaintext_file_is_removed_even_after_failure(self):
        block = _between(SHORTS, "- name: Remove plaintext VK refresh token",
                         "- name: Upload sealed VK refresh token")
        self.assertIn("if: always()", block)
        self.assertIn("rm -f vk_new_refresh.txt", block)

    def test_missing_token_artifact_is_not_treated_as_no_rotation(self):
        block = _between(SHORTS, "- name: Rotate VK refresh token",
                         "- name: Delete token artifact")
        self.assertIn("vk_refresh_sealed.json", block)
        self.assertIn("не скачан", block)
        self.assertIn("payload.get(\"empty\") is True", block)
        self.assertIn("raise SystemExit(1)", block)

    def test_artifact_is_deleted_only_after_success(self):
        block = _between(SHORTS, "- name: Delete token artifact", "\n  # ")
        self.assertIn("if: success()", block)
        self.assertNotIn("if: always()", block)


class TestSaveStateGuards(unittest.TestCase):
    def setUp(self):
        self.block = _between(SHORTS, "- name: Save used topics and state",
                              "if [ \"$pushed\" -ne 1 ]")

    def test_rebase_failure_is_not_ignored(self):
        self.assertNotIn("git pull --rebase --autostash origin main || true", self.block)
        self.assertIn("if ! git pull --rebase --autostash origin main", self.block)
        self.assertIn("git rebase --abort", self.block)

    def test_push_is_verified_against_remote_sha(self):
        self.assertIn("git ls-remote origin refs/heads/main", self.block)
        self.assertIn("remote_sha", self.block)
        self.assertIn("local_sha", self.block)
        self.assertIn('if [ "$remote_sha" = "$local_sha" ]', self.block)

    def test_failure_exits_nonzero(self):
        tail = SHORTS[SHORTS.index("if [ \"$pushed\" -ne 1 ]"):]
        self.assertIn("exit 1", tail[:700])
        self.assertIn("Не удалось сохранить state", tail[:700])


class TestTestsWorkflowGuards(unittest.TestCase):
    def test_utf8_mode_enabled(self):
        self.assertIn('PYTHONUTF8: "1"', TESTS)
        self.assertIn('PYTHONIOENCODING: "utf-8"', TESTS)
        self.assertIn("python -X utf8 -m unittest", TESTS)

    def test_runtime_commits_do_not_trigger_tests(self):
        self.assertIn("paths-ignore:", TESTS)
        self.assertIn('- "state.json"', TESTS)
        self.assertIn('- "used_topics.txt"', TESTS)


if __name__ == "__main__":
    unittest.main()
