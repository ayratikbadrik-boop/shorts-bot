# -*- coding: utf-8 -*-
# HTTP-слой проекта generate_short: проверка кредов Yandex Cloud,
# POST с повторами, fallback между эндпоинтами и жёстким дедлайном.
#
# Зависимости: stdlib + requests + gs_config (+ gs_redact — leaf только на stdlib).

import time
from typing import Any, Callable, List, Optional

import requests

from gs_config import FOLDER, HEADERS
from gs_redact import redact

HARD_DEADLINE_SEC = 420


def check_yandex_credentials() -> None:
    if not FOLDER:
        raise RuntimeError(
            "YANDEX_FOLDER_ID не задан — запросы к Yandex Cloud API не имеют смысла"
        )
    auth = HEADERS.get("Authorization") or HEADERS.get("authorization") or ""
    if not auth.startswith("Api-Key "):
        raise RuntimeError(
            "YANDEX_API_KEY не задан — в HEADERS нет 'Authorization: Api-Key ...'"
        )


def retry_after_seconds(
    r: Optional[requests.Response], default: float = 3, cap: int = 30
) -> float:
    if r is not None:
        ra = r.headers.get("Retry-After")
        if ra and ra.isdigit():
            return min(int(ra), cap)
    return default


def is_connection_error(exc: Exception) -> bool:
    """True для ошибок, при которых хост недоступен на уровне TCP."""
    if isinstance(exc, requests.ConnectionError):
        s = str(exc).lower()
        return any(m in s for m in ("network is unreachable", "failed to establish",
                                    "name or service not known", "nodename nor servname",
                                    "connection refused", "connection timed out"))
    return False


def post_with_retry(
    url: str,
    payload: dict,
    *,
    label: str,
    parser: Callable[[requests.Response], Any],
    headers: Optional[dict] = HEADERS,
    preflight: Optional[Callable[[], None]] = check_yandex_credentials,
    deadline_sec: float = HARD_DEADLINE_SEC,
    max_attempts: int = 3,
    timeout_per_attempt: int = 120,
    url_fallbacks: Optional[List[str]] = None,
    payload_builder: Optional[Callable[[str], dict]] = None,
) -> Any:
    """POST с повторами и автоматическим fallback между эндпоинтами."""
    if preflight is not None:
        preflight()

    all_urls = [url] + [u for u in (url_fallbacks or []) if u and u != url]
    last_err = "нет ответа"
    t_all = time.time()

    for url_idx, current_url in enumerate(all_urls):
        is_fallback = url_idx > 0
        attempts_for_url = max_attempts if not is_fallback else 1
        # У разных эндпоинтов разный формат тела: ai.api (OpenAI-style)
        # против foundationModels/v1/completion (modelUri/messages[].text).
        request_payload = payload_builder(current_url) if payload_builder else payload
        if is_fallback:
            print(f"  {label}: переключаюсь на резервный эндпоинт {current_url}")

        for attempt in range(1, attempts_for_url + 1):
            remaining = deadline_sec - (time.time() - t_all)
            if remaining <= 0:
                raise RuntimeError(
                    f"{label}: общий дедлайн {deadline_sec} с истёк за "
                    f"{time.time() - t_all:.0f} с. Причина: {last_err}"
                )

            t_att = time.time()
            r: Optional[requests.Response] = None
            try:
                r = requests.post(
                    current_url,
                    headers=headers,
                    json=request_payload,
                    timeout=min(timeout_per_attempt, remaining),
                )
                if r.status_code == 200:
                    try:
                        result = parser(r)
                    except ValueError as e:
                        last_err = redact(str(e)) or "HTTP 200, но невалидный ответ API"
                    else:
                        print(
                            f"  {label}: OK за {time.time() - t_att:.2f} c "
                            f"(суммарно {time.time() - t_all:.2f} c)"
                        )
                        return result
                elif 400 <= r.status_code < 500 and r.status_code != 429:
                    # 4xx (кроме 429) на этом URL повторять бессмысленно, но
                    # резервный эндпоинт может быть работоспособен — идём к нему.
                    last_err = redact(f"HTTP {r.status_code}: {r.text[:300]}")
                    print(f"  {label}: {current_url} отклонил запрос — {last_err}")
                    break
                else:
                    last_err = redact(f"HTTP {r.status_code}: {r.text[:200]}")
            except requests.RequestException as e:
                last_err = redact(f"сеть: {e}")
                if is_connection_error(e):
                    print(f"  {label}: {current_url} недоступен ({last_err[:120]})")
                    if is_fallback:
                        break
            except RuntimeError:
                raise

            print(
                f"  {label}: попытка {attempt}/{attempts_for_url} не удалась за "
                f"{time.time() - t_att:.2f} c — {last_err}"
            )
            if attempt < attempts_for_url:
                remaining = deadline_sec - (time.time() - t_all)
                if remaining <= 0:
                    break
                wait = min(retry_after_seconds(r, default=3), remaining)
                print(f"  ждём {wait:.1f} c...")
                time.sleep(wait)

    raise RuntimeError(
        f"{label}: попытки кончились за {time.time() - t_all:.2f} c. "
        f"Причина: {last_err}"
    )
