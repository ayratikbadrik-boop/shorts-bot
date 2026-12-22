# -*- coding: utf-8 -*-
# gs_hf_common.py — общие хелперы HF-модулей (gs_hf_animate / gs_hf_image).
# Leaf-модуль: зависит только от stdlib, без импортов HF-модулей.

import logging
import re
import urllib.error
import urllib.request
from urllib.parse import urlparse

from shorts_bot.infra.gs_settings import get_raw

log = logging.getLogger(__name__)

# Однозначные маркеры исчерпания квоты ZeroGPU. Общее "exceeded" не берём —
# оно ложно срабатывает на "rate limit exceeded", "timeout exceeded" и т.п.
_QUOTA_MARKERS = (
    "exceeded your gpu quota",
    "gpu quota",
    "quota exceeded",
    "out of gpu",
    "out of gpu capacity",
)

_ALLOWED_DOWNLOAD_SUFFIXES = (".hf.space", ".huggingface.co", ".hf.co")
_ALLOWED_DOWNLOAD_HOSTS = ("huggingface.co", "hf.co")


def _spaces_list(env_name, default, error_cls, *, validator,
                 strip_item_quotes=False) -> list:
    """Список Space из env_name (или default). off/none → [].

    Битые элементы (не прошедшие validator) логируются и пропускаются.
    Если валидных нет, но в env было что-то кроме off/none — error_cls.
    """
    raw = get_raw(env_name)
    if raw is None:
        raw = default
    cleaned = raw.strip().strip('"').strip("'")
    if cleaned.lower() in ("off", "no", "0", "false", "none"):
        return []
    parts = []
    for item in cleaned.split(","):
        s = item.strip()
        if strip_item_quotes:
            s = s.strip('"').strip("'")
        if not s:
            continue
        if not validator(s):
            log.warning("%s: элемент не owner/name — пропускаю: %r",
                        env_name, s)
            continue
        parts.append(s)
    if not parts and cleaned:
        raise error_cls(
            f"{env_name}={raw!r} — нет валидных элементов (owner/name)")
    return parts


def order_spaces(spaces, last_ok=None, dead=()) -> list:
    """Детерминированный порядок кандидатов Space по приоритету.

    * пустые, мёртвые (dead) и дубликаты исключаются;
    * последний успешный Space (last_ok), если он есть в списке и не мёртв,
      идёт первым;
    * остальные — в порядке исходного списка (env / приоритет по умолчанию).
    """
    dead_set = set(dead or ())
    ordered = []
    seen = set()
    for space in spaces or ():
        if not space or space in dead_set or space in seen:
            continue
        seen.add(space)
        ordered.append(space)
    if last_ok in seen:
        ordered.remove(last_ok)
        ordered.insert(0, last_ok)
    return ordered


def _space_base_url(space: str) -> str:
    # HF subdomain: lower-case, разделители (/, ., _, …) → дефис.
    # Пример: black-forest-labs/FLUX.1-schnell →
    #         black-forest-labs-flux-1-schnell.hf.space
    slug = re.sub(r"[^a-z0-9-]+", "-", space.lower().replace("/", "-"))
    return f"https://{slug.strip('-')}.hf.space"


def _space_hosts(spaces) -> set:
    """Хосты Space (owner-name.hf.space) из списка owner/name."""
    hosts = set()
    for space in spaces:
        try:
            host = (urlparse(_space_base_url(space)).hostname or "").lower()
        except Exception:
            continue
        if host:
            hosts.add(host.rstrip("."))
    return hosts


def _trusted_download_hosts(spaces) -> set:
    """Хосты указанных Space: только им можно передавать HF_TOKEN при
    скачивании результата."""
    return _space_hosts(spaces)


def _is_allowed_download_url(url: str) -> bool:
    """Только https и домены HF (токен не уйдёт на чужой хост/file://)."""
    try:
        p = urlparse(url)
    except Exception:
        return False
    if p.scheme != "https":
        return False
    host = (p.hostname or "").lower().rstrip(".")
    if not host:
        return False
    return host in _ALLOWED_DOWNLOAD_HOSTS or any(
        host.endswith(s) for s in _ALLOWED_DOWNLOAD_SUFFIXES)


def _is_quota_error(msg: str) -> bool:
    low = (msg or "").lower()
    return any(m in low for m in _QUOTA_MARKERS)


def _mask(s: str, token: str) -> str:
    return s.replace(token, "***") if token and token in s else s


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Не даёт редиректу увести Authorization на чужой хост."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _is_allowed_download_url(newurl):
            raise urllib.error.HTTPError(
                newurl, code, "redirect to disallowed host", headers, fp)
        newreq = super().redirect_request(req, fp, code, msg, headers, newurl)
        if newreq is not None:
            old_host = (urlparse(req.full_url).hostname or "").lower()
            new_host = (urlparse(newurl).hostname or "").lower()
            if old_host != new_host:
                newreq.remove_header("Authorization")
        return newreq
