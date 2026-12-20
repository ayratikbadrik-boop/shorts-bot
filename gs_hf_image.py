# -*- coding: utf-8 -*-
# gs_hf_image.py — отдельный блок генерации картинок через Hugging Face
# ZeroGPU Space (Gradio REST API по HTTP, без gradio_client).
#
# ВЫКЛЮЧЕН ПО УМОЛЧАНИЮ: включение только через переменную USE_HF_IMAGE=on.
# Пока флаг off, gs_api.py не обращается к этому модулю и картинки идут
# прежним путём (GEN_BACKEND / Yandex ART).
#
# Контракт: generate(prompt) -> PNG/JPEG/WebP bytes либо исключение.
#   HFImageSkipped          — блок выключен / нет токена / Space отключён
#   HFImageQuotaExhausted   — исчерпана дневная квота ZeroGPU (общая с I2V)
#   RuntimeError            — Space недоступен, таймаут, ошибка ответа
#
# Переменные окружения:
#   USE_HF_IMAGE              on | off (по умолчанию off)
#   HF_IMAGE_SPACE            owner/name[,owner/name...] — первый основной,
#                             остальные запасные. По умолчанию
#                             black-forest-labs/FLUX.1-schnell
#                             off/none — отключить Space-блок.
#   HF_TOKEN                  токен Hugging Face (тот же, что у анимации)
#   HF_IMG_W / HF_IMG_H       размер картинки (по умолчанию 768x1344)
#   HF_IMAGE_STEPS            шаги инференса (пусто — дефолт из схемы Space)
#   HF_IMAGE_SEED             seed (по умолчанию 0)
#   HF_IMAGE_RANDOMIZE_SEED   on/off (по умолчанию on — случайный seed)
#   HF_IMAGE_GUIDANCE_SCALE   guidance_scale, если параметр есть в схеме
#   HF_IMAGE_DEADLINE_SEC     дедлайн одной картинки, с (по умолчанию 120)
#   HF_IMAGE_RETRY            повторов на Space (по умолчанию 1)
#   HF_IMAGE_RETRY_DELAY      пауза между повторами, с (по умолчанию 2)
#
# Требуется в requirements.txt: httpx>=0.27,<1.0 (уже есть).

import base64
import binascii
import io
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from typing import Optional
from urllib.parse import quote, urljoin, urlparse

import httpx
from PIL import Image

from gs_env import env_bool, env_float, env_int
from gs_http import GradioTransport
from gs_redact import redact

log = logging.getLogger(__name__)

_DEFAULT_SPACE = "black-forest-labs/FLUX.1-schnell"
_DEFAULT_DEADLINE = 120.0
_DEAD_STREAK = 2
_SSE_READ_TIMEOUT = 120.0
_MAX_IMAGE_BYTES = 32 * 1024 * 1024
_SPACE_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$"
)

# Однозначные маркеры исчерпания квоты (те же, что в gs_hf_animate.py).
_QUOTA_MARKERS = (
    "exceeded your gpu quota",
    "gpu quota",
    "quota exceeded",
    "out of gpu",
    "out of gpu capacity",
)

_ALLOWED_DOWNLOAD_SUFFIXES = (".hf.space", ".huggingface.co", ".hf.co")
_ALLOWED_DOWNLOAD_HOSTS = ("huggingface.co", "hf.co")

# Состояние в пределах процесса (одного прогона GitHub Actions).
_quota_exhausted = False
_dead_spaces = set()
_fail_streak = {}


class HFImageSkipped(Exception):
    """Генерация через HF Space пропущена (выключено/нет токена/битый env)."""


class HFImageQuotaExhausted(Exception):
    """Дневная квота ZeroGPU исчерпана."""


def reset_hf_image_state():
    """Сбросить состояние предохранителей (для тестов/нового прогона)."""
    global _quota_exhausted
    _quota_exhausted = False
    _dead_spaces.clear()
    _fail_streak.clear()


# ─────────────────────────────────────────────────────────────── env

def hf_image_enabled() -> bool:
    """Включён ли Space-блок картинок (USE_HF_IMAGE=on, по умолчанию off)."""
    return env_bool(
        "USE_HF_IMAGE", False,
        on_invalid=lambda raw: log.warning(
            "USE_HF_IMAGE=%r не bool — считаю off", raw),
    )


def hf_space_skip_reason(token: Optional[str] = None) -> str:
    """Дешёвая проверка (без сети): можно ли пробовать HF Space.

    Вызывается ДО перевода промта (M3), чтобы не тратить LLM-вызов зря.
    Возвращает пустую строку, если Space можно пробовать, иначе причину.
    """
    try:
        spaces = _spaces_list()
    except HFImageSkipped as e:
        return str(e)
    if not spaces:
        return "HF_IMAGE_SPACE пуст или отключён"
    tok = (token if token is not None else os.getenv("HF_TOKEN") or "").strip()
    if not tok:
        return "нет HF_TOKEN"
    if _quota_exhausted:
        return "квота ZeroGPU исчерпана"
    if all(s in _dead_spaces for s in spaces):
        return "все Space помечены мёртвыми"
    return ""

def _spaces_list() -> list:
    raw = os.getenv("HF_IMAGE_SPACE")
    if raw is None:
        raw = _DEFAULT_SPACE
    cleaned = raw.strip().strip('"').strip("'")
    if cleaned.lower() in ("off", "no", "0", "false", "none"):
        return []
    if not cleaned:
        return []
    spaces = []
    for item in cleaned.split(","):
        s = item.strip().strip('"').strip("'")
        if not s:
            continue
        if not _SPACE_RE.match(s):
            log.warning(
                "HF_IMAGE_SPACE: элемент не owner/name — пропускаю: %r", s)
            continue
        spaces.append(s)
    if not spaces:
        raise HFImageSkipped(
            f"HF_IMAGE_SPACE={raw!r} — нет валидных элементов (owner/name)")
    return spaces


def _space_base_url(space: str) -> str:
    # HF subdomain: lower-case, разделители (/, ., _, …) → дефис.
    # Пример: black-forest-labs/FLUX.1-schnell →
    #         black-forest-labs-flux-1-schnell.hf.space
    slug = re.sub(r"[^a-z0-9-]+", "-", space.lower().replace("/", "-"))
    return f"https://{slug.strip('-')}.hf.space"


def _trusted_download_hosts(spaces) -> set:
    hosts = set()
    for space in spaces:
        try:
            host = (urlparse(_space_base_url(space)).hostname or "").lower()
        except Exception:
            continue
        if host:
            hosts.add(host.rstrip("."))
    return hosts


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
    s = redact(s)
    return s.replace(token, "***") if token and token in s else s


# ────────────────────────────────────────────────────── schema/payload

def _choose_endpoint(named: dict) -> Optional[str]:
    """Выбрать эндпоинт генерации картинки по /gradio_api/info."""
    preferred = ("infer", "generate_image", "generate", "predict", "run")
    by_stripped = {}
    for n in named:
        key = n.strip("/").lower()
        by_stripped.setdefault(key, n)
    for pref in preferred:
        if pref in by_stripped:
            return by_stripped[pref]
    for n, meta in named.items():
        params = [
            (p.get("parameter_name") or "").lower()
            for p in (meta or {}).get("parameters", [])
        ]
        if any("prompt" in p or p == "text" for p in params):
            return n
    return None


def _parse_schema(named: dict, endpoint: str) -> list:
    meta = named.get(endpoint) or {}
    return [
        {
            "name": p.get("parameter_name") or "",
            "default": p.get("parameter_default"),
        }
        for p in meta.get("parameters", [])
    ]


def _env_int_opt(name: str) -> Optional[int]:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        log.warning("%s=%r не число — беру дефолт схемы", name, raw)
        return None


def _clamp_size(v, default: int) -> int:
    try:
        v = int(v)
    except (TypeError, ValueError):
        v = default
    # Слайдеры FLUX.1-schnell: 256..2048, шаг 32.
    v = max(256, min(2048, v))
    return max(256, (v // 32) * 32)


def _build_payload(schema: list, prompt: str) -> list:
    """Собрать data[] строго в порядке параметров, объявленных Space."""
    values = []
    has_prompt = False
    for p in schema:
        name = (p.get("name") or "").lower()
        default = p.get("default")
        if ("prompt" in name or name == "text") and "negative" not in name:
            values.append(prompt)
            has_prompt = True
        elif "negative" in name:
            values.append(default if default is not None else "")
        elif "random" in name and "seed" in name:
            values.append(env_bool("HF_IMAGE_RANDOMIZE_SEED", True))
        elif name == "seed" or name.endswith("_seed"):
            v = _env_int_opt("HF_IMAGE_SEED")
            if v is None:
                v = default if isinstance(default, int) else 0
            values.append(v)
        elif "width" in name:
            v = _env_int_opt("HF_IMG_W")
            values.append(_clamp_size(v if v is not None else 768, 768))
        elif "height" in name:
            v = _env_int_opt("HF_IMG_H")
            values.append(_clamp_size(v if v is not None else 1344, 1344))
        elif "steps" in name:
            v = _env_int_opt("HF_IMAGE_STEPS")
            if v is None:
                v = default if isinstance(default, int) and default > 0 else 4
            values.append(max(1, min(50, v)))
        elif "guidance" in name or name in ("cfg", "cfg_scale"):
            raw = (os.getenv("HF_IMAGE_GUIDANCE_SCALE") or "").strip()
            if raw:
                try:
                    values.append(float(raw))
                except ValueError:
                    log.warning(
                        "HF_IMAGE_GUIDANCE_SCALE=%r не число — дефолт Space",
                        raw)
                    values.append(default)
            else:
                values.append(default)
        else:
            values.append(default)
    if not has_prompt:
        raise RuntimeError(
            "Space не объявил prompt-параметр: "
            + ", ".join(p["name"] for p in schema))
    return values


# ───────────────────────────────────────────────────────────── image

def _normalize_image(data: bytes) -> bytes:
    """Проверить, что ответ — картинка, и вернуть PNG-байты."""
    if not data:
        raise RuntimeError("пустой ответ (0 байт)")
    if len(data) > _MAX_IMAGE_BYTES:
        raise RuntimeError(f"картинка слишком большая ({len(data)} байт)")
    try:
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            if im.size[0] < 50 or im.size[1] < 50:
                raise RuntimeError(f"картинка меньше 50 px ({im.size})")
            if im.mode not in ("RGB", "RGBA", "L", "LA"):
                im = im.convert("RGB")
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            return buf.getvalue()
    except RuntimeError:
        raise
    except Exception as e:
        raise RuntimeError(
            f"ответ Space не является изображением ({type(e).__name__}: "
            f"{redact(str(e))[:120]})") from e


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


_SAFE_OPENER = urllib.request.build_opener(_SafeRedirectHandler())


def _download_image_bytes(url: str, token: str, trusted_hosts: set,
                          timeout: float = 120.0, *,
                          deadline_ts: Optional[float] = None) -> bytes:
    if deadline_ts is not None:
        left = deadline_ts - time.time()
        if left <= 0:
            raise RuntimeError("скачивание результата: дедлайн пайплайна истёк")
        timeout = max(1.0, min(timeout, left))
    if not _is_allowed_download_url(url):
        raise RuntimeError(
            f"URL результата отклонён (не https/HF): {str(url)[:160]}")
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    req = urllib.request.Request(url)
    if token and host in trusted_hosts:
        req.add_header("Authorization", f"Bearer {token}")
    chunks = []
    total = 0
    try:
        with _SAFE_OPENER.open(req, timeout=timeout) as r:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > _MAX_IMAGE_BYTES:
                    raise RuntimeError(
                        f"картинка слишком большая (> {_MAX_IMAGE_BYTES} байт)")
                if deadline_ts is not None and time.time() > deadline_ts:
                    raise RuntimeError(
                        "скачивание результата превысило дедлайн пайплайна")
    except urllib.error.HTTPError as e:
        raise RuntimeError(
            f"скачивание результата: HTTP {e.code}: {redact(str(e))[:120]}")
    except Exception as e:
        raise RuntimeError(
            f"скачивание результата не удалось ({type(e).__name__}: "
            f"{redact(str(e))[:160]})")
    return _normalize_image(b"".join(chunks))


def _decode_data_uri(uri: str) -> bytes:
    try:
        header, b64data = uri.split(",", 1)
    except ValueError:
        raise RuntimeError("data:-URI без запятой")
    if ";base64" not in header.lower():
        raise RuntimeError("data:-URI не в base64 — не поддерживается")
    try:
        raw = base64.b64decode(b64data, validate=False)
    except (ValueError, binascii.Error) as e:
        raise RuntimeError(f"data:-URI не декодируется ({e})")
    return _normalize_image(raw)


def _image_ref_to_bytes(ref, base_url: str, token: str,
                        trusted_hosts: set, *,
                        deadline_ts: Optional[float] = None) -> bytes:
    """Достать картинку из ответа Space: URL / FileData / data: / путь."""
    if isinstance(ref, dict):
        if isinstance(ref.get("image"), (str, dict)):
            return _image_ref_to_bytes(
                ref["image"], base_url, token, trusted_hosts,
                deadline_ts=deadline_ts)
        url = ref.get("url")
        path = ref.get("path")
        if isinstance(url, str) and url.strip():
            url = url.strip()
            if url.startswith("data:"):
                return _decode_data_uri(url)
            if url.startswith("/"):
                url = urljoin(base_url + "/", url.lstrip("/"))
            return _download_image_bytes(url, token, trusted_hosts,
                                         deadline_ts=deadline_ts)
        if isinstance(path, str) and path.strip():
            path = path.strip()
            if path.startswith("data:"):
                return _decode_data_uri(path)
            if path.startswith("http://") or path.startswith("https://"):
                return _download_image_bytes(path, token, trusted_hosts,
                                             deadline_ts=deadline_ts)
            if path.startswith("/") and not path.startswith("/tmp/"):
                # относительная ссылка Gradio на файл этого же Space
                rel = base_url + "/gradio_api/file=" + quote(path, safe="/:@-._~")
                return _download_image_bytes(rel, token, trusted_hosts,
                                             deadline_ts=deadline_ts)
            raise RuntimeError(
                f"FileData без URL/с локальным путём отклонён: {str(path)[:120]}")
        raise RuntimeError("FileData без url/path")
    if isinstance(ref, str):
        s = ref.strip()
        if s.startswith("data:"):
            return _decode_data_uri(s)
        if s.startswith("https://") or s.startswith("http://"):
            return _download_image_bytes(s, token, trusted_hosts,
                                         deadline_ts=deadline_ts)
        if s.startswith("/"):
            rel = base_url + "/gradio_api/file=" + quote(s, safe="/:@-._~")
            return _download_image_bytes(rel, token, trusted_hosts,
                                         deadline_ts=deadline_ts)
        raise RuntimeError(
            f"строковый результат не URL/data: — отклонён: {str(s)[:120]}")
    raise RuntimeError(f"неожиданный тип ссылки на картинку: {type(ref).__name__}")


def _extract_image_ref(parsed):
    """Из data complete-события вытащить ссылку на картинку."""
    if isinstance(parsed, list) and parsed:
        return parsed[0]
    if isinstance(parsed, dict):
        for key in ("image", "images", "data"):
            if key in parsed:
                v = parsed[key]
                if isinstance(v, list):
                    if v:
                        return v[0]
                elif v is not None:
                    return v
        if "url" in parsed or "path" in parsed:
            return parsed
    raise RuntimeError(
        f"Space вернул неожиданный результат: {str(parsed)[:160]}")


# ──────────────────────────────────────────────────────────── HTTP

class HFImageClient:
    """Минимальный клиент Gradio 5.x REST API для картинок.

    HTTP-транспорт (info / call / SSE / дедлайн) — общий GradioTransport
    из gs_http.py (используется также gs_hf_animate.py).
    """

    def __init__(self, space: str, token: str, timeout: float = 120.0,
                 *, deadline_ts: Optional[float] = None):
        # M1: дедлайн передаётся в транспорт и покрывает инициализацию
        # (запрос /info) и скачивание, а не только стрим ответа.
        self.space = space
        self.transport = GradioTransport(
            space, token, timeout,
            base_url=_space_base_url(space),
            deadline_ts=deadline_ts,
            follow_redirects=False,
        )
        self.base_url = self.transport.base_url
        self.token = token
        self.timeout = timeout
        self.headers = self.transport.headers
        self._client = self.transport._client
        self._deadline_ts = deadline_ts
        self.endpoint = None
        self._schema = []
        self._load_schema()

    def close(self):
        self.transport.close()

    def _load_schema(self):
        info = self.transport.fetch_info(self._deadline_ts)
        if not info:
            raise RuntimeError(
                "Space не отдал /gradio_api/info — возможно, ещё строится")
        named = info.get("named_endpoints") or {}
        if not named:
            raise RuntimeError("Space не отдал named_endpoints")
        picked = _choose_endpoint(named)
        if not picked:
            raise RuntimeError(
                f"Не нашёл эндпоинт генерации картинки среди {list(named)}")
        self.endpoint = picked
        self._schema = _parse_schema(named, picked)
        log.info("HF Space image: %s → %s (%s)", self.base_url, picked,
                 ", ".join(p["name"] for p in self._schema))

    def generate(self, prompt: str, deadline_ts: float) -> bytes:
        """POST call → SSE GET → ссылка на картинку → bytes (PNG)."""
        if time.time() > deadline_ts:
            raise RuntimeError("дедлайн Space-картинки истёк до запроса")
        data = _build_payload(self._schema, prompt)
        url = f"{self.base_url}/gradio_api/call/{self.endpoint.strip('/')}"
        try:
            r = self.transport.submit(self.endpoint, data, deadline_ts)
            r.raise_for_status()
        except httpx.HTTPStatusError as e:
            body = redact(e.response.text[:500])
            if _is_quota_error(body):
                raise HFImageQuotaExhausted(f"quota: {body}") from e
            raise RuntimeError(
                f"POST Space → HTTP {e.response.status_code}: {body[:300]}")
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(
                f"POST Space не удался ({type(e).__name__}: "
                f"{redact(str(e))[:160]})") from e
        try:
            payload = r.json()
        except ValueError as e:
            raise RuntimeError(
                f"POST Space: не JSON в ответе: {redact(r.text[:200])}") from e
        event_id = payload.get("event_id") if isinstance(payload, dict) else None
        if not event_id:
            raise RuntimeError(
                f"Нет event_id в ответе Space: {str(payload)[:160]}")
        result_url = f"{url}/{event_id}"
        ref = None
        try:
            for current_event, raw in self.transport.stream_events(
                    result_url, deadline_ts, read_timeout=_SSE_READ_TIMEOUT):
                if raw is None:
                    continue
                if raw == "[DONE]":
                    break
                if raw in ("", "null"):
                    continue
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError:
                    if current_event == "error":
                        msg = redact(raw[:300])
                        if _is_quota_error(msg):
                            raise HFImageQuotaExhausted(msg[:300])
                        raise RuntimeError(f"SSE error: {msg[:300]}")
                    continue
                if current_event == "error":
                    msg = (parsed.get("error", parsed.get("message", parsed))
                           if isinstance(parsed, dict)
                           and "error" in parsed else parsed)
                    msg = str(msg)
                    if _is_quota_error(msg):
                        raise HFImageQuotaExhausted(msg[:300])
                    raise RuntimeError(f"SSE error: {msg[:300]}")
                # complete-событие Gradio: [image_ref, seed]. Служебные
                # dict/list прогресса (generating/heartbeat) без ссылки
                # на картинку пропускаем до complete.
                if isinstance(parsed, (list, dict)):
                    try:
                        ref = _extract_image_ref(parsed)
                    except RuntimeError:
                        if current_event == "complete":
                            raise
                        continue
                    if ref is not None:
                        break
        except (RuntimeError, HFImageQuotaExhausted):
            raise
        except httpx.HTTPStatusError as e:
            body = redact(e.response.text[:500])
            if _is_quota_error(body):
                raise HFImageQuotaExhausted(f"quota: {body}") from e
            raise RuntimeError(
                f"GET Space → HTTP {e.response.status_code}: {body[:300]}")
        except Exception as e:
            raise RuntimeError(
                f"SSE-поток Space прервался ({type(e).__name__}: "
                f"{redact(str(e))[:160]})") from e
        if ref is None:
            raise RuntimeError("SSE-поток завершился без результата")
        trusted = _trusted_download_hosts([self.space])
        return _image_ref_to_bytes(ref, self.base_url, self.token, trusted,
                                   deadline_ts=deadline_ts)

# ───────────────────────────────────────────────────────── top-level

def generate(prompt: str, token: Optional[str] = None, *,
             deadline_ts: Optional[float] = None) -> bytes:
    """Сгенерировать картинку через ZeroGPU Space (по умолчанию выключено).

    Возвращает PNG-байты. Бросает HFImageSkipped / HFImageQuotaExhausted /
    RuntimeError. Предохранители в пределах процесса:
      * исчерпание квоты — все следующие картинки сразу HFImageQuotaExhausted;
      * Space с _DEAD_STREAK подряд неудачными картинками помечается мёртвым
        и пропускается до конца процесса (следующие Space пробуются).
    deadline_ts (опционально): абсолютный epoch-дедлайн пайплайна — итоговый
    дедлайн Space не позже него; за истёкшим дедлайном новый Space/клиент
    не создаётся и клиент.generate не вызывается.
    """
    global _quota_exhausted
    if not hf_image_enabled():
        raise HFImageSkipped("USE_HF_IMAGE=off (блок Space-картинок выключен)")
    spaces = _spaces_list()
    if not spaces:
        raise HFImageSkipped("HF_IMAGE_SPACE пуст или отключён")
    if not (prompt or "").strip():
        raise RuntimeError("пустой промт для Space-картинки")
    tok = (token if token is not None else os.getenv("HF_TOKEN") or "").strip()
    if not tok:
        raise HFImageSkipped("нет HF_TOKEN")
    if _quota_exhausted:
        raise HFImageQuotaExhausted(
            "дневная квота ZeroGPU уже исчерпана в этом прогоне")

    deadline = time.time() + env_float("HF_IMAGE_DEADLINE_SEC", _DEFAULT_DEADLINE)
    if deadline_ts is not None:
        deadline = min(deadline, float(deadline_ts))
        if time.time() >= deadline:
            raise RuntimeError(
                "HF Space image: дедлайн пайплайна истёк до запроса")
    retries = env_int("HF_IMAGE_RETRY", 1)
    delay = env_float("HF_IMAGE_RETRY_DELAY", 2.0)
    clients = {}
    last_err = None
    try:
        for space in spaces:
            if space in _dead_spaces:
                continue
            if time.time() >= deadline:
                last_err = RuntimeError("дедлайн картинки истёк")
                break
            try:
                if space not in clients:
                    # M1: дедлайн покрывает и конструктор (GET /info).
                    clients[space] = HFImageClient(space, tok,
                                                   deadline_ts=deadline)
                client = clients[space]
            except Exception as e:
                # M2: одна ошибка конструктора не убивает Space — считаем
                # серию; мёртвым помечаем только после _DEAD_STREAK подряд.
                last_err = e
                _fail_streak[space] = _fail_streak.get(space, 0) + 1
                if _fail_streak[space] >= _DEAD_STREAK:
                    _dead_spaces.add(space)
                log.warning("HF Space image: %s не поднялся (%s: %s)",
                            space, type(e).__name__, _mask(str(e)[:160], tok))
                continue
            deadline_hit = False
            for attempt in range(retries + 1):
                if time.time() >= deadline:
                    last_err = RuntimeError("дедлайн картинки истёк")
                    deadline_hit = True
                    break
                try:
                    data = client.generate(prompt, deadline_ts=deadline)
                    _fail_streak.pop(space, None)
                    return data
                except HFImageQuotaExhausted as e:
                    _quota_exhausted = True
                    last_err = e
                    log.warning("HF Space image: квота ZeroGPU исчерпана (%s)",
                                _mask(str(e)[:160], tok))
                    raise
                except Exception as e:
                    last_err = e
                    log.warning(
                        "HF Space image: %s попытка %d/%d не удалась (%s: %s)",
                        space, attempt + 1, retries + 1, type(e).__name__,
                        _mask(str(e)[:200], tok))
                    if attempt < retries and time.time() + delay < deadline:
                        time.sleep(delay)
                    elif time.time() >= deadline:
                        deadline_hit = True
                        break
            if deadline_hit:
                # Дедлайн истёк — не помечаем Space мёртвым и не идём
                # к следующему: любой новый клиент/запрос выйдет за лимит.
                break
            _fail_streak[space] = _fail_streak.get(space, 0) + 1
            if _fail_streak[space] >= _DEAD_STREAK:
                _dead_spaces.add(space)
                log.warning(
                    "HF Space image: %s помечен мёртвым после %d картинок "
                    "подряд — пропускаю до конца прогона",
                    space, _fail_streak[space])
        if last_err is not None:
            raise RuntimeError(
                f"HF Space image: все Space не ответили ({type(last_err).__name__}: "
                f"{_mask(str(last_err)[:240], tok)})")
        raise RuntimeError("HF Space image: нет доступных Space")
    finally:
        for c in clients.values():
            try:
                c.close()
            except Exception:
                pass


# ───────────────────────────── самопроверка (без сети) ───────────

def _self_test(verbose: bool = True) -> bool:
    failures = []

    def check(cond, msg):
        if not cond:
            failures.append(msg)

    # allowlist / anti-SSRF
    check(_is_allowed_download_url(
        "https://black-forest-labs-flux-1-schnell.hf.space/x.png"),
        "URL настроенного Space отклонён")
    check(_is_allowed_download_url("https://huggingface.co/x/img.png"),
          "URL huggingface.co отклонён")
    check(not _is_allowed_download_url("http://x.hf.space/a.png"),
          "http-URL не отклонён")
    check(not _is_allowed_download_url("https://x.hf.space.evil.com/a.png"),
          "суффиксная подделка хоста не отклонена")
    check(not _is_allowed_download_url("file:///etc/passwd"),
          "file:// не отклонён")
    check("black-forest-labs-flux-1-schnell.hf.space" in
          _trusted_download_hosts(["black-forest-labs/FLUX.1-schnell"]),
          "хост Space не попал в доверенные")

    # выбор эндпоинта и порядок параметров
    named = {"/infer": {"parameters": [
        {"parameter_name": "prompt", "parameter_default": None},
        {"parameter_name": "seed", "parameter_default": 0},
        {"parameter_name": "randomize_seed", "parameter_default": True},
        {"parameter_name": "width", "parameter_default": 1024},
        {"parameter_name": "height", "parameter_default": 1024},
        {"parameter_name": "num_inference_steps", "parameter_default": 4},
    ]}}
    ep = _choose_endpoint(named)
    check(ep == "/infer", "эндпоинт /infer не выбран")
    schema = _parse_schema(named, ep)
    try:
        payload = _build_payload(schema, "кот")
        check(len(payload) == 6 and payload[0] == "кот",
              "payload собран не по схеме")
        check(payload[3] % 32 == 0 and payload[4] % 32 == 0,
              "ширина/высота не кратны 32")
        check(_space_base_url("black-forest-labs/FLUX.1-schnell") ==
              "https://black-forest-labs-flux-1-schnell.hf.space",
              "subdomain Space собран неверно")
    except Exception as e:
        failures.append(f"payload упал: {e}")

    # нормализация картинки
    try:
        buf = io.BytesIO()
        Image.new("RGB", (64, 64), (10, 20, 30)).save(buf, format="JPEG")
        out = _normalize_image(buf.getvalue())
        with Image.open(io.BytesIO(out)) as im:
            check(im.size == (64, 64), "размер картинки потерян")
        try:
            _normalize_image(b"<html>not an image</html>")
            failures.append("HTML принят за картинку")
        except RuntimeError:
            pass
    except Exception as e:
        failures.append(f"нормализация картинки упала: {e}")

    # data:-URI
    try:
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        check(_decode_data_uri("data:image/jpeg;base64," + b64) == out,
              "data:-URI декодирована неверно")
    except Exception as e:
        failures.append(f"data:-URI упала: {e}")

    if verbose:
        if failures:
            print("gs_hf_image self-test: FAIL")
            for f in failures:
                print(f"  FAIL: {f}")
        else:
            print("gs_hf_image self-test: OK")
    return not failures


if __name__ == "__main__":
    import sys
    if "--self-test" in sys.argv:
        raise SystemExit(0 if _self_test() else 1)
