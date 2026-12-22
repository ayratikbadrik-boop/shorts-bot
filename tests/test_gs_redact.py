# -*- coding: utf-8 -*-
"""Тесты маскирования секретов (gs_redact)."""

import os
import unittest
from unittest import mock

from shorts_bot.infra.gs_redact import redact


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

    def test_telegram_token_with_and_without_bot_prefix(self):
        secret = "AAFakeSecretForTests0123456789abcdef"
        cases = [
            f"123456789:{secret}",
            f"bot12345678:{secret}",
            f"Bot12345678:{secret}",
            f"https://api.telegram.org/bot12345678:{secret}/getMe",
            f'{{"ok":false,"description":"Unauthorized bot12345678:{secret}"}}',
        ]
        for text in cases:
            with self.subTest(text=text[:48]):
                out = redact(text)
                self.assertNotIn(secret, out)
                self.assertIn("***", out)
        # Граница длины: после двоеточия должно быть не меньше 30 символов.
        almost = "123456789:" + "A" * 29
        self.assertEqual(redact(almost), almost)
        exact = "123456789:" + "A" * 30
        self.assertEqual(redact(exact), "***")

    def test_oauth_and_api_token_formats(self):
        cases = [
            "ya29." + "aB3._-" * 8,
            "sk-proj-" + "Ab3_-" * 10,
            "hf_" + "aB3dE5fG" * 4,
            "vk1.a." + "Ab3._-" * 10,
            "ghp_" + "aB3dE5" * 6,
            "github_pat_" + "aB3dE5_" * 8,
            "xoxb-" + "123456789012-" + "AbCdEfGhIjKlMnOpQrStUvWx",
            "xoxp-" + "123456789012-" + "AbCdEfGhIjKlMnOpQrStUvWx",
            "eyJ" + "h" * 20 + ".eyJ" + "p" * 24 + "." + "s" * 32,
            "AIza" + "SyFakeKeyForTests0123456789_-abc",
        ]
        for secret in cases:
            with self.subTest(prefix=secret[:8]):
                out = redact(f"ошибка запроса: {secret} (повтор)")
                self.assertNotIn(secret, out)
                self.assertIn("***", out)

    def test_new_patterns_idempotent(self):
        jwt = "eyJ" + "h" * 20 + ".eyJ" + "p" * 24 + "." + "s" * 32
        samples = [
            "123456789:" + "A" * 35,
            "bot12345678:" + "A" * 35,
            "ya29." + "aB3._-" * 8,
            "sk-" + "Ab3_-" * 8,
            "hf_" + "aB3dE5fG" * 4,
            "vk1.a." + "Ab3._-" * 10,
            "ghp_" + "aB3dE5" * 6,
            "github_pat_" + "aB3dE5_" * 8,
            "xoxb-" + "123456789012-" + "AbCdEfGhIjKlMnOpQrStUvWx",
            jwt,
            "AIza" + "SyFakeKeyForTests0123456789_-abc",
            "token=abc123&xoxp-123456789012-AbCdEfGhIjKlMnOpQrStUvWx&q=1",
        ]
        for text in samples:
            with self.subTest(text=text[:32]):
                once = redact(text)
                self.assertIn("***", once)
                self.assertEqual(redact(once), once)

    def test_all_secrets_in_one_line(self):
        jwt = "eyJ" + "h" * 20 + ".eyJ" + "p" * 24 + "." + "s" * 32
        parts = [
            "ya29." + "aB3._-" * 8,
            "xoxb-" + "123456789012-" + "AbCdEfGhIjKlMnOpQrStUvWx",
            jwt,
            "123456789:" + "A" * 35,
            "hf_" + "aB3dE5fG" * 4,
        ]
        out = redact(" | ".join(parts))
        for part in parts:
            self.assertNotIn(part, out)
        self.assertNotIn(jwt.split(".")[1], out)

    def test_no_false_positives(self):
        benign = [
            "обычный русский текст без секретов",
            "время 09:01, 12:01, 15:01, 18:01; 12:34:56",
            "2026-12-20T12:43:25+03:00",
            "timestamp=1766233405",
            "версия 1.2.3, сборка 20261220",
            "123456:short и 123456789:1234567890",
            "192.168.1.1:8080 и 127.0.0.1:5000",
            "https://example.com/path?page=2&id=123456#anchor",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://example.com/search?hockey=1&monkey=2&turkey=3",
            "https://oauth2.googleapis.com/token",
            "risk-management-system, task-management, flask-short",
            "xoxb-short, sk-short, hf_short, AIzaShort",
            "eyJhbGciOiJIUzI1NiJ9",
            "sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
        ]
        for text in benign:
            with self.subTest(text=text[:40]):
                self.assertEqual(redact(text), text)

    def test_idempotent(self):
        with mock.patch.dict(os.environ, {"YANDEX_API_KEY": "yandex-secret-xyz"}, clear=False):
            once = redact("key=yandex-secret-xyz")
            twice = redact(once)
            self.assertEqual(once, twice)
            self.assertNotIn("yandex-secret-xyz", twice)


if __name__ == "__main__":
    unittest.main()
