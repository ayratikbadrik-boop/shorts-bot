# -*- coding: utf-8 -*-
"""Шифрование VK refresh-токена для передачи между job'ами GitHub Actions.

Формат: sealed box (libsodium `crypto_box_seal`): эфемерный X25519 ключ +
XSalsa20-Poly1305. Шифрует любой, у кого есть публичный ключ; расшифровать
может только держатель приватного ключа.

Схема использования в workflow `shorts.yml`:
  * приватный ключ хранится ТОЛЬКО в GitHub secret `VK_TOKEN_SEAL_KEY`,
    в job `rotate-token` передаётся через `env:`;
  * публичный ключ не секретен и лежит в workflow (env
    `VK_TOKEN_SEAL_PUBKEY` в шаге `Encrypt rotated VK refresh token`);
  * plaintext токена никогда не попадает в artifact: в artifact кладётся только
    base64-шифротекст `vk_refresh_sealed.json`.

Модуль намеренно не импортирует PyNaCl на верхнем уровне: `import gs_token_seal`
работает без установленного pynacl, а понятная ошибка выбрасывается только
при вызове криптофункций.

Публичный API:
    seal_token(token, public_key_b64) -> str
    open_token(sealed_b64, private_key_b64) -> str
    generate_keypair() -> tuple[str, str]
"""

from __future__ import annotations

import base64
import binascii

__all__ = [
    "KEY_BYTES",
    "TokenSealError",
    "seal_token",
    "open_token",
    "generate_keypair",
]

#: Размер сырого ключа X25519 (публичного или приватного), байт.
KEY_BYTES = 32

#: Минимальная длина sealed box: эфемерный публичный ключ (32) + MAC (16).
_SEALED_MIN_BYTES = 32 + 16


class TokenSealError(ValueError):
    """Ошибка шифрования/расшифровки токена.

    Текст ошибки никогда не содержит сам токен, ключи или шифротекст.
    """


def _require_nacl():
    """Лениво импортирует PyNaCl; без него — понятная ошибка."""
    try:
        import nacl.exceptions
        import nacl.public
    except ImportError as exc:  # pragma: no cover - зависит от окружения
        raise TokenSealError(
            "Для шифрования токена нужен пакет PyNaCl "
            "(pip install pynacl==1.6.2)"
        ) from exc
    return nacl.public, nacl.exceptions


def _decode_b64(value: object, what: str) -> bytes:
    """Строгий base64 -> bytes; пробелы/переводы строк игнорируются."""
    if not isinstance(value, str):
        raise TokenSealError(f"{what}: ожидается строка в base64")
    compact = "".join(value.split())
    if not compact:
        raise TokenSealError(f"{what}: пустое значение")
    try:
        return base64.b64decode(compact.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise TokenSealError(f"{what}: некорректный base64") from exc


def _decode_key(value: object, what: str) -> bytes:
    """Декодирует ключ X25519 и проверяет его длину (ровно 32 байта)."""
    raw = _decode_b64(value, what)
    if len(raw) != KEY_BYTES:
        raise TokenSealError(
            f"{what}: ключ должен быть ровно {KEY_BYTES} байта "
            f"(получено {len(raw)})"
        )
    return raw


def seal_token(token: str, public_key_b64: str) -> str:
    """Шифрует токен публичным ключом X25519 (sealed box).

    Аргументы:
        token: строковый токен (UTF-8), непустой.
        public_key_b64: base64 сырого 32-байтного публичного ключа.

    Возвращает:
        base64-шифротекст sealed box (ASCII-строка).

    Исключения:
        TokenSealError: пустой/нестроковый токен, битый base64 или ключ не
        32 байта, отсутствует PyNaCl.
    """
    if not isinstance(token, str):
        raise TokenSealError("Токен: ожидается строка")
    if not token.strip():
        raise TokenSealError("Токен: пустое значение")
    pub_raw = _decode_key(public_key_b64, "Публичный ключ")
    nacl_public, _ = _require_nacl()
    try:
        box = nacl_public.SealedBox(nacl_public.PublicKey(pub_raw))
        sealed = box.encrypt(token.encode("utf-8"))
    except Exception as exc:
        raise TokenSealError(
            "Не удалось зашифровать токен публичным ключом"
        ) from exc
    return base64.b64encode(bytes(sealed)).decode("ascii")


def open_token(sealed_b64: str, private_key_b64: str) -> str:
    """Расшифровывает sealed box и возвращает строку токена.

    Аргументы:
        sealed_b64: base64-шифротекст из `seal_token`.
        private_key_b64: base64 сырого 32-байтного приватного ключа X25519.

    Возвращает:
        исходный токен (UTF-8).

    Исключения:
        TokenSealError: пустые/битые base64, ключ не 32 байта, шифротекст
        слишком короткий, неверный приватный ключ, повреждённый шифротекст
        или не-UTF-8 открытый текст, отсутствует PyNaCl.
    """
    sealed = _decode_b64(sealed_b64, "Шифротекст")
    priv_raw = _decode_key(private_key_b64, "Приватный ключ")
    if len(sealed) < _SEALED_MIN_BYTES:
        raise TokenSealError(
            "Шифротекст: слишком короткий для sealed box "
            f"(минимум {_SEALED_MIN_BYTES} байт)"
        )
    nacl_public, nacl_exceptions = _require_nacl()
    try:
        box = nacl_public.SealedBox(nacl_public.PrivateKey(priv_raw))
        plain = box.decrypt(sealed)
    except nacl_exceptions.CryptoError as exc:
        raise TokenSealError(
            "Не удалось расшифровать токен: неверный приватный ключ "
            "или повреждённый шифротекст"
        ) from exc
    try:
        token = plain.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TokenSealError(
            "Расшифрованные данные не являются корректным UTF-8"
        ) from exc
    if not token.strip():
        raise TokenSealError("Расшифрованный токен пуст")
    return token


def generate_keypair() -> tuple[str, str]:
    """Генерирует пару ключей X25519 для настройки секрета.

    Возвращает:
        (public_key_b64, private_key_b64) — base64 сырых 32-байтных ключей.
        Публичный ключ можно положить в workflow, приватный — только в
        GitHub secret. Никогда не печатайте приватный ключ в логах.
    """
    nacl_public, _ = _require_nacl()
    private = nacl_public.PrivateKey.generate()
    pub_b64 = base64.b64encode(bytes(private.public_key)).decode("ascii")
    priv_b64 = base64.b64encode(bytes(private)).decode("ascii")
    return pub_b64, priv_b64
