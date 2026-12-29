# -*- coding: utf-8 -*-
# HTTP-слой проекта generate_short: проверка кредов Yandex Cloud,
# POST с повторами, fallback между эндпоинтами и жёстким дедлайном.
#
# Зависимости: stdlib + requests + gs_config (+ gs_redact — leaf только на stdlib).

import logging
import time
from typing import Any, Callable, Iterator, List, Optional, Tuple

import httpx
import requests

from shorts_bot.infra.gs_config import FOLDER, HEADERS
from shorts_bot.infra.gs_redact import redact

HARD_DEADLINE_SEC = 420

log = logging.getLogger(__name__)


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
            status_code: Optional[int] = None
            if remaining <= 0:
                log.warning(
                    "%s: общий дедлайн %.0f с истёк за %.0f с — прерываю "
                    "(последняя ошибка: %s)",
                    label, deadline_sec, time.time() - t_all, last_err,
                )
                raise RuntimeError(
                    f"{label}: общий дедлайн {deadline_sec} с истёк за "
                    f"{time.time() - t_all:.0f} с. Причина: {last_err}"
                )

            t_att = time.time()
            log.info(
                "%s: попытка %d/%d старт (url=%s, timeout=%.0f с, "
                "deadline_sec=%.0f с)",
                label, attempt, attempts_for_url, current_url,
                min(timeout_per_attempt, remaining), deadline_sec,
            )
            r: Optional[requests.Response] = None
            try:
                r = requests.post(
                    current_url,
                    headers=headers,
                    json=request_payload,
                    timeout=min(timeout_per_attempt, remaining),
                )
                status_code = r.status_code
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
                        log.info(
                            "%s: попытка %d/%d OK (HTTP 200) за %.2f с "
                            "(суммарно %.2f с, deadline_sec=%.0f с)",
                            label, attempt, attempts_for_url,
                            time.time() - t_att, time.time() - t_all,
                            deadline_sec,
                        )
                        return result
                elif 400 <= r.status_code < 500 and r.status_code != 429:
                    # 4xx (кроме 429) на этом URL повторять бессмысленно, но
                    # резервный эндпоинт может быть работоспособен — идём к нему.
                    last_err = redact(f"HTTP {r.status_code}: {r.text[:300]}")
                    print(f"  {label}: {current_url} отклонил запрос — {last_err}")
                    log.warning(
                        "%s: попытка %d/%d — HTTP %d (4xx, без повтора на этом "
                        "URL) за %.2f с: %s",
                        label, attempt, attempts_for_url, r.status_code,
                        time.time() - t_att, last_err,
                    )
                    break
                else:
                    last_err = redact(f"HTTP {r.status_code}: {r.text[:200]}")
            except requests.RequestException as e:
                last_err = redact(f"сеть: {e}")
                if is_connection_error(e):
                    print(f"  {label}: {current_url} недоступен ({last_err[:120]})")
                    log.warning(
                        "%s: попытка %d/%d — сеть: %s недоступен за %.2f с (%s)",
                        label, attempt, attempts_for_url, current_url,
                        time.time() - t_att, last_err[:200],
                    )
                    if is_fallback:
                        break
            except RuntimeError:
                raise

            print(
                f"  {label}: попытка {attempt}/{attempts_for_url} не удалась за "
                f"{time.time() - t_att:.2f} c — {last_err}"
            )
            log.warning(
                "%s: попытка %d/%d не удалась за %.2f с "
                "(HTTP=%s, deadline_sec=%.0f с) — %s",
                label, attempt, attempts_for_url, time.time() - t_att,
                status_code if status_code is not None else "нет ответа",
                deadline_sec, last_err,
            )
            if attempt < attempts_for_url:
                remaining = deadline_sec - (time.time() - t_all)
                if remaining <= 0:
                    log.warning(
                        "%s: после попытки %d/%d дедлайн %.0f с истёк — пауза "
                        "и повтор не выполняются (last_err=%s)",
                        label, attempt, attempts_for_url, deadline_sec, last_err,
                    )
                    break
                wait = min(retry_after_seconds(r, default=3), remaining)
                print(f"  ждём {wait:.1f} c...")
                log.info(
                    "%s: пауза %.1f с перед попыткой %d/%d "
                    "(deadline_sec=%.0f с, last_err=%s)",
                    label, wait, attempt + 1, attempts_for_url,
                    deadline_sec, last_err,
                )
                time.sleep(wait)

    log.error(
        "%s: попытки кончились за %.2f с (deadline_sec=%.0f с) — %s",
        label, time.time() - t_all, deadline_sec, last_err,
    )
    raise RuntimeError(
        f"{label}: попытки кончились за {time.time() - t_all:.2f} c. "
        f"Причина: {last_err}"
    )


# =====================================================================
# Общий Gradio-транспорт для HF Space (картинки gs_hf_image и видео
# gs_hf_animate): единая база URL, /info, POST /call, SSE-поток и учёт
# дедлайна на каждом шаге (инициализация, запрос, чтение потока).
# =====================================================================

INFO_PATHS = ("/gradio_api/info", "/info")
_SSE_READ_TIMEOUT = 120.0


def space_base_url(space: str) -> str:
    """Базовый URL HF Space: owner/name -> https://owner-name.hf.space."""
    return f"https://{space.replace('/', '-')}.hf.space"


class GradioTransport:
    """HTTP-транспорт Gradio Space: info, call и SSE-поток."""

    def __init__(
        self,
        space: str,
        token: str,
        timeout: float = 120.0,
        *,
        base_url: Optional[str] = None,
        deadline_ts: Optional[float] = None,
        follow_redirects: bool = False,
    ):
        self.space = space
        self.base_url = (base_url or space_base_url(space)).rstrip("/")
        self.token = token or ""
        self.timeout = float(timeout)
        self.deadline_ts = deadline_ts
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._client = httpx.Client(
            headers=self.headers,
            timeout=httpx.Timeout(connect=10.0, read=self.timeout,
                                  write=30.0, pool=10.0),
            follow_redirects=follow_redirects,
        )

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass

    def _deadline(self, deadline_ts: Optional[float]) -> Optional[float]:
        if deadline_ts is not None:
            return float(deadline_ts)
        return self.deadline_ts

    def _request_timeout(self, deadline_ts: Optional[float]) -> Optional[httpx.Timeout]:
        """Таймаут запроса, урезанный остатком дедлайна (None — без дедлайна)."""
        dl = self._deadline(deadline_ts)
        if dl is None:
            return None
        left = dl - time.time()
        if left <= 0:
            raise RuntimeError("дедлайн истёк до запроса к Space")
        return httpx.Timeout(
            connect=max(1.0, min(10.0, left)),
            read=max(1.0, min(self.timeout, left)),
            write=max(1.0, min(30.0, left)),
            pool=max(1.0, min(10.0, left)),
        )

    def fetch_info(self, deadline_ts: Optional[float] = None) -> Optional[dict]:
        """GET /gradio_api/info (или /info) с дедлайном; None — не ответил."""
        for path in INFO_PATHS:
            try:
                timeout = self._request_timeout(deadline_ts)
                if timeout is None:
                    r = self._client.get(self.base_url + path)
                else:
                    r = self._client.get(self.base_url + path, timeout=timeout)
                if getattr(r, "status_code", None) == 200:
                    try:
                        return r.json()
                    except ValueError:
                        raise RuntimeError(
                        f"Space info {path}: не JSON ({r.text[:160]})") from None
            except RuntimeError:
                raise
            except Exception as e:
                log.warning("HF Space: info %s не отвечает (%s)",
                            path, type(e).__name__)
        return None

    def submit(self, endpoint: str, data: list,
               deadline_ts: Optional[float] = None):
        """POST /gradio_api/call/{endpoint} → ответ с event_id."""
        url = f"{self.base_url}/gradio_api/call/{endpoint.strip('/')}"
        timeout = self._request_timeout(deadline_ts)
        if timeout is None:
            return self._client.post(url, json={"data": data})
        return self._client.post(url, json={"data": data}, timeout=timeout)

    def stream_events(self, result_url: str, deadline_ts: float,
                      read_timeout: Optional[float] = None
                      ) -> Iterator[Tuple[Optional[str], Optional[str]]]:
        """Читает SSE-поток result_url; yield (event, data).

        Таймаут чтения урезан остатком дедлайна; перед каждой строкой
        проверяется, что дедлайн не истёк.
        """
        left = float(deadline_ts) - time.time()
        if left <= 0:
            raise RuntimeError("SSE-поток превысил дедлайн")
        read = max(1.0, min(read_timeout or self.timeout, left))
        stream_timeout = httpx.Timeout(connect=max(1.0, min(10.0, left)),
                                       read=read, write=10.0, pool=10.0)
        current_event = None
        with self._client.stream("GET", result_url,
                                 timeout=stream_timeout) as stream:
            stream.raise_for_status()
            for line in stream.iter_lines():
                if time.time() > deadline_ts:
                    raise RuntimeError("SSE-поток превысил дедлайн")
                if not line:
                    continue
                if line.startswith("event: "):
                    current_event = line[7:].strip()
                    continue
                if line.startswith("id: "):
                    continue
                if line.startswith("data: "):
                    yield current_event, line[6:].strip()
