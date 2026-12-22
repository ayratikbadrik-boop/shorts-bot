# -*- coding: utf-8 -*-
# gs_gradio_client.py — HTTP-клиент Gradio 5.x REST API.
# Вынесен из gs_hf_animate.py (волна 3 рефакторинга); gs_hf_animate
# реэкспортирует GradioHttpClient и HFQuotaExhausted.

import json
import logging
import os

import httpx

from shorts_bot.hf.gs_hf_common import _is_quota_error, _space_base_url
from shorts_bot.infra.gs_http import GradioTransport
from shorts_bot.infra.gs_redact import redact
from shorts_bot.infra.gs_settings import get_bool, get_float, get_int

log = logging.getLogger(__name__)

# SSE read-таймаут: ZeroGPU-очередь может молчать минутами до выделения GPU,
# короткий read рвёт поток. 120 с — компромисс между отзывчивостью на
# реальный обрыв и ожиданием очереди.
_SSE_READ_TIMEOUT = 120.0

_MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}


def _env_float(name, default):
    return get_float(
        name, default,
        on_invalid=lambda raw: log.warning(
            "%s=%r не число — использую %s", name, raw, default),
    )


def _env_int(name, default):
    return get_int(
        name, default,
        on_invalid=lambda raw: log.warning(
            "%s=%r не число — использую %s", name, raw, default),
    )


def _env_bool(name, default=False):
    return get_bool(
        name, default,
        on_invalid=lambda raw: log.warning(
            "%s=%r не bool — использую %s", name, raw, default),
    )


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def _mime_for(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    return _MIME_BY_EXT.get(ext, "image/png")


class HFQuotaExhausted(Exception):
    """Дневная квота ZeroGPU исчерпана."""


class GradioHttpClient:
    """Клиент Gradio 5.x REST API с автоопределением сигнатуры.

    При создании читает /gradio_api/info Space и выбирает эндпоинт
    (generate / generate_video / любой с параметром-картинкой).
    Порядок и значения параметров собираются из объявленной схемы,
    поэтому Hunyuan и Wan2.2 работают одним кодом.
    """

    def __init__(self, space: str, token: str, timeout: float = 120.0):
        # HTTP-транспорт общий с картинками — gs_http.GradioTransport.
        self.transport = GradioTransport(
            space, token, timeout,
            base_url=_space_base_url(space),
            follow_redirects=True,
        )
        self.base_url = self.transport.base_url
        self.token = token
        self.timeout = timeout
        self.headers = self.transport.headers
        self._client = self.transport._client
        self.endpoint: str | None = None  # например "/generate" или "/generate_video"
        self._schema: list[dict] = []     # [{"name": ..., "default": ...}, ...]
        self._load_schema()

    def close(self):
        self.transport.close()

    # ------------------------------------------------------ introspection

    def _load_schema(self):
        info = self.transport.fetch_info()
        if not info:
            raise RuntimeError(
                "Space не отдал /gradio_api/info — возможно, ещё строится"
            )
        named = info.get("named_endpoints") or {}
        if not named:
            raise RuntimeError("Space не отдал named_endpoints")

        names = list(named.keys())
        picked = None
        for pref in ("generate_video", "generate"):
            for n in names:
                if n.lstrip("/").rstrip("/") == pref:
                    picked = n
                    break
            if picked:
                break
        if not picked:
            for n in names:
                params = [
                    (p.get("parameter_name") or "").lower()
                    for p in named[n].get("parameters", [])
                ]
                if any("image" in p for p in params):
                    picked = n
                    break
        if not picked:
            raise RuntimeError(f"Не нашёл эндпоинт с картинкой среди {names}")

        self.endpoint = picked
        self._schema = [
            {
                "name": p.get("parameter_name") or "",
                "default": p.get("parameter_default"),
            }
            for p in named[picked].get("parameters", [])
        ]
        log.info(
            "HF: сигнатура %s → %s (%s)",
            self.base_url,
            picked,
            ", ".join(s["name"] for s in self._schema),
        )

    # ---------------------------------------------------------- upload

    def upload_file(self, img_path: str) -> dict:
        """Загрузить файл в Space через /gradio_api/upload → FileData."""
        url = f"{self.base_url}/gradio_api/upload"
        with open(img_path, "rb") as f:
            files = {
                "files": (os.path.basename(img_path), f, _mime_for(img_path)),
            }
            r = self._client.post(url, files=files)
        r.raise_for_status()
        try:
            payload = r.json()
        except json.JSONDecodeError as e:
            raise RuntimeError(
                f"upload: не JSON в ответе ({r.status_code}): {redact(r.text[:200])}"
            ) from e
        if not isinstance(payload, list) or not payload:
            raise RuntimeError(f"upload: неожиданный ответ: {payload!r}")
        return {
            "path": payload[0],
            "meta": {"_type": "gradio.FileData"},
        }

    # ---------------------------------------------------------- call

    def _value_for(self, name: str, default, params: dict):
        """Значение одного параметра по его имени в схеме Space."""
        n = (name or "").lower()
        # image-параметр: не путать с negative_image / mask_image
        if "image" in n and "negative" not in n and "mask" not in n:
            return params["input_image"]
        if "prompt" in n:
            if "negative" in n:
                return params.get("negative_prompt", default or "")
            return params["prompt"]
        if "duration" in n:
            v = _env_float("HF_I2V_DURATION", default if default else 5.0)
            return _clamp(float(v), 0.5, 5.0)
        if n == "length" or "video_length" in n or "num_frames" in n:
            v = _env_int("HF_LENGTH", default if default else 61)
            return _clamp(int(v), 1, 129)
        if "steps" in n:
            return _env_int("HF_STEPS", default if default is not None else 6)
        if "seed" in n:
            if "random" in n:
                return params.get("randomize_seed", default if default is not None else True)
            return _env_int("HF_SEED", default if default is not None else -1)
        if "rewrite" in n:
            return _env_bool("HF_DO_REWRITE", default if isinstance(default, bool) else True)
        if "shift" in n:
            return _env_float("HF_SHIFT", default if default else 5.0)
        if "guidance" in n:
            if n.endswith("2") or "_2" in n:
                return _env_float("HF_GUIDANCE_2", default if default else 3.5)
            return _env_float("HF_GUIDANCE", default if default is not None else 1.0)
        # Неизвестный параметр — берём дефолт из схемы Space.
        return default

    def call_generate(self, deadline_ts: float, **params):
        """Запустить выбранный эндпоинт и дождаться результата через SSE.

        Возвращает video_ref (str/FileData).
        HFQuotaExhausted при исчерпании квоты.
        RuntimeError при прочих ошибках / таймауте / error-событии.
        """
        data = [self._value_for(s["name"], s.get("default"), params)
                for s in self._schema]

        endpoint = self.endpoint
        if endpoint is None:
            raise RuntimeError("эндпоинт генерации не выбран (_load_schema не отработал)")
        url = f"{self.base_url}/gradio_api/call/{endpoint.strip('/')}"
        try:
            r = self.transport.submit(endpoint, data, deadline_ts)
            r.raise_for_status()
        except httpx.HTTPStatusError as e:
            body = e.response.text[:500]
            if _is_quota_error(body):
                raise HFQuotaExhausted(f"quota: {body}") from e
            raise RuntimeError(
                f"POST {url} → {e.response.status_code}: {body}"
            ) from e
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(f"POST {url} failed: {e}") from e

        try:
            resp_json = r.json()
        except json.JSONDecodeError as e:
            raise RuntimeError(
                f"POST {url}: не JSON в ответе: {redact(r.text[:200])}"
            ) from e

        event_id = resp_json.get("event_id")
        if not event_id:
            raise RuntimeError(f"Нет event_id в ответе: {resp_json}")

        result_url = f"{url}/{event_id}"

        # v12: read-таймаут 120 с (ZeroGPU-очередь может молчать дольше 30 с);
        # общий транспорт урезает его остатком дедлайна сцены.
        try:
            for current_event, payload in self.transport.stream_events(
                    result_url, deadline_ts, read_timeout=_SSE_READ_TIMEOUT):
                if payload is None:
                    if current_event == "error":
                        log.warning(
                            "HF: SSE event=error (поток %s)", event_id
                        )
                    continue

                if payload == "[DONE]":
                    break

                if payload == "" or payload == "null":
                    continue

                try:
                    parsed = json.loads(payload)
                except json.JSONDecodeError:
                    if current_event == "error":
                        raise RuntimeError(
                            f"SSE error: {payload[:300]}"
                        ) from None
                    continue

                if current_event == "error":
                    if isinstance(parsed, dict) and "error" in parsed:
                        msg = str(parsed["error"])
                    else:
                        msg = str(parsed)
                    if _is_quota_error(msg):
                        raise HFQuotaExhausted(msg[:300])
                    raise RuntimeError(f"SSE error: {msg[:300]}")

                # R1: complete-событие: у Hunyuan это [video_ref, prompt],
                # у Wan — [FileData, seed]; нужно [0]. Служебные события
                # generating/heartbeat (в т.ч. list-прогресс) без
                # current_event == "complete" результатом НЕ считаем.
                if current_event == "complete":
                    if isinstance(parsed, list) and parsed:
                        return parsed[0]
                    if isinstance(parsed, dict):
                        for key in ("video", "path", "url"):
                            if key in parsed:
                                return parsed[key]

                if isinstance(parsed, dict) and "error" in parsed:
                    msg = str(parsed["error"])
                    if _is_quota_error(msg):
                        raise HFQuotaExhausted(msg[:300])
                    raise RuntimeError(f"SSE error: {msg[:300]}")

        except (RuntimeError, HFQuotaExhausted):
            raise
        except httpx.HTTPStatusError as e:
            body = e.response.text[:500]
            if _is_quota_error(body):
                raise HFQuotaExhausted(f"quota: {body}") from e
            raise RuntimeError(
                f"GET {result_url} → {e.response.status_code}: {body}"
            ) from e
        except httpx.ReadTimeout as e:
            raise RuntimeError(
                f"SSE: таймаут чтения (поток {event_id})"
            ) from e

        raise RuntimeError("SSE-поток завершился без результата")
