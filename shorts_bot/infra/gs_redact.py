# -*- coding: utf-8 -*-
"""Маскирование секретов в логах, ошибках и state.json."""

import re

from shorts_bot.infra.gs_settings import get_secret

_SECRET_ENV_NAMES = (
    "YANDEX_API_KEY", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN",
    "VK_COMMUNITY_TOKEN", "VK_USER_TOKEN", "VK_USER_REFRESH",
    "TG_BOT_TOKEN", "HF_TOKEN", "KAGGLE_KEY", "GH_PAT", "GITHUB_TOKEN",
    "GH_TOKEN",
)

_PATTERNS = (
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+"), r"\1***"),
    (re.compile(r"(?i)(api-key\s+)[A-Za-z0-9._~+/=-]+"), r"\1***"),
    # Имя параметра должно начинаться с границы слова: иначе "hockey=1"
    # или "monkey=2" в обычном URL превращаются в "hockey=***"/"monkey=***".
    (re.compile(r"(?i)(?<![A-Za-z0-9_])((?:access_token|token|api[_-]?key|key)=)[A-Za-z0-9._~+/%-]+"),
     r"\1***"),
    # Telegram bot-токен: с префиксом bot (порог 20 — как раньше) и без него.
    # Общий шаблон требует длинный секрет после двоеточия, чтобы не задевать
    # числа, время, версии и адреса вида host:port.
    (re.compile(r"(?i)(bot)[0-9]{6,}:[A-Za-z0-9_-]{20,}"), r"\1***"),
    (re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}"), "***"),
    # OAuth/API-токены провайдеров (пороги vk1.a./ya29. сохранены мягкими —
    # их проверяют существующие тесты на коротких примерах).
    (re.compile(r"vk1\.a\.[A-Za-z0-9._-]+"), "vk1.a.***"),
    (re.compile(r"ya29\.[A-Za-z0-9._-]+"), "ya29.***"),
    (re.compile(r"AIza[0-9A-Za-z_-]{30,}"), "***"),
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"), "gh*_***"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), "github_pat_***"),
    (re.compile(r"hf_[A-Za-z0-9]{20,}"), "hf_***"),
    (re.compile(r"1//[A-Za-z0-9_-]{30,}"), "1//***"),
    (re.compile(r"(?<![A-Za-z0-9_])sk-[A-Za-z0-9_-]{20,}"), "sk-***"),
    # Slack-подобные токены (xoxb-, xoxp-, xoxa-, xoxr-, xoxs-).
    (re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"), "***"),
    # JWT: заголовок и payload в base64url начинаются с eyJ, затем подпись.
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), "***"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "AKIA***"),
)


def redact(value) -> str:
    """Возвращает строку с замаскированными секретами из env и по паттернам."""
    text = "" if value is None else str(value)
    for name in _SECRET_ENV_NAMES:
        secret = get_secret(name)
        if len(secret) >= 8:
            text = text.replace(secret, "***")
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text
