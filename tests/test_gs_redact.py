# -*- coding: utf-8 -*-
"""Тесты маскирования секретов (gs_redact)."""

import os
import unittest
from unittest import mock

from gs_redact import redact


class TestRedact(unittest.TestCase):
    def test_none_and_plain_text(self):
        self.assertEqual(redact(None), "")
        self.assertEqual(redact("обычный текст"), "обычный текст")
        self.assertEqual(redact(12345), "12345")

    def test_env_secret_is_replaced(self):
        secret = "supersecretvalue-12345"
        with mock.patch.dict(os.environ, {"HF_TOKEN": secret}, clear=False):
            out = redact(f"Authorization: Bearer {secret} failed")
            self.assertNotIn(secret, out)
            self.assertIn("***", out)

    def test_patterns(self):
        cases = [
            ("Authorization: Bearer abc.def-123", "abc.def-123"),
            ("Api-Key abcdef123456", "abcdef123456"),
            ("token=vk1.a.abcdefghijklmnop", "vk1.a.abcdefghijklmnop"),
            ("ya29.abcdefghijklmnop", "ya29.abcdefghijklmnop"),
            ("ghp_" + "a" * 36, "ghp_" + "a" * 36),
            ("github_pat_" + "b" * 30, "github_pat_" + "b" * 30),
            ("sk-" + "c" * 24, "sk-" + "c" * 24),
            ("hf_" + "e" * 34, "hf_" + "e" * 34),
            ("1//" + "f" * 40, "1//" + "f" * 40),
            ("https://x?token=supersecretvalue", "supersecretvalue"),
            ("https://x?api_key=another_secret", "another_secret"),
            ("AKIA" + "D" * 16, "AKIA" + "D" * 16),
            ("bot12345678:abcdefghijklmnopqrstu", "abcdefghijklmnopqrstu"),
        ]
        for text, secret in cases:
            with self.subTest(secret=secret):
                out = redact(text)
                self.assertNotIn(secret, out)
                self.assertIn("***", out)

    def test_false_positive_sk_prefix(self):
        self.assertEqual(redact("risk-management-system is fine"),
                         "risk-management-system is fine")

    def test_idempotent(self):
        with mock.patch.dict(os.environ, {"YANDEX_API_KEY": "yandex-secret-xyz"}, clear=False):
            once = redact("key=yandex-secret-xyz")
            twice = redact(once)
            self.assertEqual(once, twice)
            self.assertNotIn("yandex-secret-xyz", twice)


if __name__ == "__main__":
    unittest.main()
