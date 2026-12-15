# -*- coding: utf-8 -*-
"""Маскирование секретов в логах, ошибках и state.json."""

import os
import re

_SECRET_ENV_NAMES = (
    "YANDEX_API_KEY", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN",
    "VK_COMMUNITY_TOKEN", "VK_USER_TOKEN", "VK_USER_REFRESH",
    "TG_BOT_TOKEN", "HF_TOKEN", "KAGGLE_KEY", "GH_PAT", "GITHUB_TOKEN",
    "GH_TOKEN",
)

_PATTERNS = (
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+"), r"\1***"),
    (re.compile(r"(?i)(api-key\s+)[A-Za-z0-9._~+/=-]+"), r"\1***"),
    (re.compile(r"(?i)((?:access_token|token|api[_-]?key|key)=)[A-Za-z0-9._~+/%-]+"),
     r"\1***"),
    (re.compile(r"vk1\.a\.[A-Za-z0-9._-]+"), "vk1.a.***"),
    (re.compile(r"ya29\.[A-Za-z0-9._-]+"), "ya29.***"),
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"), "gh*_***"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), "github_pat_***"),
    (re.compile(r"hf_[A-Za-z0-9]{30,}"), "hf_***"),
    (re.compile(r"1//[A-Za-z0-9_-]{30,}"), "1//***"),
    (re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}"), "sk-***"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "AKIA***"),
    (re.compile(r"(?i)(bot)[0-9]{6,}:[A-Za-z0-9_-]{20,}"), r"\1***"),
)


def redact(value) -> str:
    """Возвращает строку с замаскированными секретами из env и по паттернам."""
    text = "" if value is None else str(value)
    for name in _SECRET_ENV_NAMES:
        secret = (os.environ.get(name) or "").strip()
        if len(secret) >= 8:
            text = text.replace(secret, "***")
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text
