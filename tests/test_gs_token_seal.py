# -*- coding: utf-8 -*-
"""Тесты шифрования VK refresh-токена (gs_token_seal)."""

import base64
import unittest

from shorts_bot.infra.gs_token_seal import (
    KEY_BYTES,
    TokenSealError,
    generate_keypair,
    open_token,
    seal_token,
)

try:
    import nacl.public  # noqa: F401

    HAS_NACL = True
except Exception:  # pragma: no cover - зависит от окружения
    HAS_NACL = False

SKIP_REASON = "PyNaCl не установлен (pip install pynacl==1.6.2) — тесты шифрования пропущены"


@unittest.skipUnless(HAS_NACL, SKIP_REASON)
class TestTokenSeal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pub_b64, cls.priv_b64 = generate_keypair()
        cls.other_pub_b64, cls.other_priv_b64 = generate_keypair()

    def test_generate_keypair_format(self):
        for value in (self.pub_b64, self.priv_b64):
            raw = base64.b64decode(value, validate=True)
            self.assertEqual(len(raw), KEY_BYTES)
            self.assertEqual(base64.b64encode(raw).decode("ascii"), value)
        self.assertNotEqual(self.pub_b64, self.priv_b64)
        self.assertNotEqual(self.pub_b64, self.other_pub_b64)
        self.assertNotEqual(self.priv_b64, self.other_priv_b64)

    def test_roundtrip_ascii_token(self):
        token = "vk1.a.abcdefghijklmnopqrstuvwxyz0123456789"
        sealed = seal_token(token, self.pub_b64)
        self.assertNotEqual(sealed, token)
        self.assertNotIn(token, sealed)
        self.assertEqual(open_token(sealed, self.priv_b64), token)

    def test_roundtrip_cyrillic_token(self):
        token = "vk1.a.Токен-с-кириллицей-и-пробелами ёЁ"
        sealed = seal_token(token, self.pub_b64)
        self.assertNotIn(token, sealed)
        self.assertEqual(open_token(sealed, self.priv_b64), token)

    def test_roundtrip_long_token(self):
        token = "vk1.a." + ("AbCdEf0123456789-_" * 2500)
        self.assertGreater(len(token), 30000)
        sealed = seal_token(token, self.pub_b64)
        self.assertNotIn(token, sealed)
        self.assertEqual(open_token(sealed, self.priv_b64), token)

    def test_seal_is_randomized(self):
        token = "vk1.a.same-token"
        sealed1 = seal_token(token, self.pub_b64)
        sealed2 = seal_token(token, self.pub_b64)
        self.assertNotEqual(sealed1, sealed2)
        self.assertEqual(open_token(sealed1, self.priv_b64), token)
        self.assertEqual(open_token(sealed2, self.priv_b64), token)

    def test_key_with_whitespace_is_accepted(self):
        wrapped_pub = "\n".join(
            [self.pub_b64[:16], self.pub_b64[16:32], self.pub_b64[32:]]
        ) + "\n"
        sealed = seal_token("vk1.a.whitespace", wrapped_pub)
        wrapped_priv = " " + self.priv_b64 + "\n"
        self.assertEqual(
            open_token(sealed, wrapped_priv), "vk1.a.whitespace"
        )

    def test_wrong_private_key_raises(self):
        sealed = seal_token("vk1.a.secret-token", self.pub_b64)
        with self.assertRaises(TokenSealError) as ctx:
            open_token(sealed, self.other_priv_b64)
        self.assertIn("расшифровать", str(ctx.exception))

    def test_foreign_public_key_ciphertext_fails_with_our_private(self):
        sealed = seal_token("vk1.a.secret-token", self.other_pub_b64)
        with self.assertRaises(TokenSealError) as ctx:
            open_token(sealed, self.priv_b64)
        self.assertIn("расшифровать", str(ctx.exception))

    def test_tampered_ciphertext_raises(self):
        token = "vk1.a.secret-token"
        sealed = seal_token(token, self.pub_b64)
        raw = bytearray(base64.b64decode(sealed, validate=True))
        raw[-1] ^= 0x01
        tampered = base64.b64encode(bytes(raw)).decode("ascii")
        with self.assertRaises(TokenSealError) as ctx:
            open_token(tampered, self.priv_b64)
        self.assertIn("расшифровать", str(ctx.exception))

    def test_truncated_ciphertext_raises(self):
        raw = b"\x00" * 10
        with self.assertRaises(TokenSealError) as ctx:
            open_token(
                base64.b64encode(raw).decode("ascii"), self.priv_b64
            )
        self.assertIn("коротк", str(ctx.exception))

    def test_empty_token_raises(self):
        for bad in ("", "   ", "\n\t"):
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(TokenSealError) as ctx:
                    seal_token(bad, self.pub_b64)
                self.assertIn("пустое", str(ctx.exception))

    def test_non_string_token_raises(self):
        for bad in (None, 123, b"bytes-token"):
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(TokenSealError):
                    seal_token(bad, self.pub_b64)

    def test_empty_sealed_raises(self):
        for bad in ("", "   ", "\n"):
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(TokenSealError) as ctx:
                    open_token(bad, self.priv_b64)
                self.assertIn("пустое", str(ctx.exception))

    def test_empty_public_key_raises(self):
        for bad in ("", "  ", "\n"):
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(TokenSealError) as ctx:
                    seal_token("vk1.a.token", bad)
                self.assertIn("Публичный ключ", str(ctx.exception))
                self.assertIn("пустое", str(ctx.exception))

    def test_empty_private_key_raises(self):
        sealed = seal_token("vk1.a.token", self.pub_b64)
        for bad in ("", "  ", "\n"):
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(TokenSealError) as ctx:
                    open_token(sealed, bad)
                self.assertIn("Приватный ключ", str(ctx.exception))
                self.assertIn("пустое", str(ctx.exception))

    def test_broken_base64_public_key_raises(self):
        for bad in ("not base64!!!", "%%%%", "abc", "@@@@AAAA"):
            with self.subTest(bad=bad):
                with self.assertRaises(TokenSealError) as ctx:
                    seal_token("vk1.a.token", bad)
                self.assertIn("base64", str(ctx.exception))

    def test_broken_base64_private_key_raises(self):
        sealed = seal_token("vk1.a.token", self.pub_b64)
        for bad in ("not base64!!!", "%%%%", "abc"):
            with self.subTest(bad=bad):
                with self.assertRaises(TokenSealError) as ctx:
                    open_token(sealed, bad)
                self.assertIn("base64", str(ctx.exception))

    def test_broken_base64_sealed_raises(self):
        for bad in ("not base64!!!", "%%%%", "abc", "üüüü"):
            with self.subTest(bad=bad):
                with self.assertRaises(TokenSealError) as ctx:
                    open_token(bad, self.priv_b64)
                self.assertIn("base64", str(ctx.exception))

    def test_non_string_keys_raise(self):
        with self.assertRaises(TokenSealError):
            seal_token("vk1.a.token", None)
        with self.assertRaises(TokenSealError):
            open_token("AAAA", None)

    def test_wrong_key_length_raises(self):
        short = base64.b64encode(b"\x01" * 16).decode("ascii")
        long = base64.b64encode(b"\x02" * 64).decode("ascii")
        for bad in (short, long):
            with self.subTest(length=len(bad)):
                with self.assertRaises(TokenSealError) as ctx:
                    seal_token("vk1.a.token", bad)
                self.assertIn("32", str(ctx.exception))
        sealed = seal_token("vk1.a.token", self.pub_b64)
        with self.assertRaises(TokenSealError) as ctx:
            open_token(sealed, short)
        self.assertIn("Приватный ключ", str(ctx.exception))

    def test_errors_do_not_leak_token_or_keys(self):
        token = "vk1.a.very-secret-token-value"
        with self.assertRaises(TokenSealError) as ctx:
            open_token(seal_token(token, self.other_pub_b64), self.priv_b64)
        message = str(ctx.exception)
        self.assertNotIn(token, message)
        self.assertNotIn(self.priv_b64, message)
        self.assertNotIn(self.other_priv_b64, message)

    def test_sealed_is_valid_base64_after_open(self):
        token = "vk1.a.roundtrip"
        sealed = seal_token(token, self.pub_b64)
        raw = base64.b64decode(sealed, validate=True)
        self.assertGreaterEqual(len(raw), 32 + 16)
        self.assertEqual(base64.b64encode(raw).decode("ascii"), sealed)
        self.assertNotIn(token.encode("utf-8"), raw)


class TestTokenSealWithoutCryptoInputValidation(unittest.TestCase):
    """Валидация входа работает до импорта nacl и не зависит от PyNaCl."""

    def test_empty_token_rejected_even_without_nacl(self):
        with self.assertRaises(TokenSealError) as ctx:
            seal_token("", "not-a-key")
        self.assertIn("пустое", str(ctx.exception))

    def test_lazy_import_no_nacl_attribute(self):
        # Проверяем, что модуль импортируется без nacl (ленивый импорт).
        from shorts_bot.infra import gs_token_seal

        self.assertNotIn("nacl", gs_token_seal.__dict__)

    def test_missing_nacl_gives_clear_error_on_seal(self):
        if HAS_NACL:
            self.skipTest("PyNaCl установлен")
        pub = base64.b64encode(b"\x01" * KEY_BYTES).decode("ascii")
        with self.assertRaises(TokenSealError) as ctx:
            seal_token("vk1.a.token", pub)
        self.assertIn("PyNaCl", str(ctx.exception))

    def test_missing_nacl_gives_clear_error_on_open(self):
        if HAS_NACL:
            self.skipTest("PyNaCl установлен")
        sealed = base64.b64encode(b"\x00" * 80).decode("ascii")
        priv = base64.b64encode(b"\x02" * KEY_BYTES).decode("ascii")
        with self.assertRaises(TokenSealError) as ctx:
            open_token(sealed, priv)
        self.assertIn("PyNaCl", str(ctx.exception))

    def test_missing_nacl_gives_clear_error_on_generate(self):
        if HAS_NACL:
            self.skipTest("PyNaCl установлен")
        with self.assertRaises(TokenSealError) as ctx:
            generate_keypair()
        self.assertIn("PyNaCl", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
