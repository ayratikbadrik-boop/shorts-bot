# -*- coding: utf-8 -*-
# gs_hf_animate.py — батч-оживление через Hugging Face ZeroGPU Space.
#
# Space: multimodalart/Hunyuan-Video-1-5 (HunyuanVideo 1.5 I2V).
# Прямая работа с Gradio API через HTTP (httpx), БЕЗ gradio_client.
#
# Контракт совпадает с gs_kaggle.animate_scenes_batch:
#   hf_animate_scenes_batch(items, out_dir) -> list[str | None]
#
# HF_I2V_SPACE: owner/name Space'а (по умолчанию HunyuanVideo 1.5).
# HF_TOKEN: токен PRO-аккаунта (квота считается по токену).
#
# Требуется в requirements.txt: httpx>=0.27,<1.0
#
# v9 (2026-12-14) — приняты замечания ревью v8:
#   * убрана мёртвая переменная last_activity;
#   * video_ref в логе обрезается до 120 символов — иначе base64-видео
#     заливает лог сотнями килобайт;
#   * ретрай на цикл upload → call_generate (не на HFQuotaExhausted):
#     ZeroGPU Space просыпается на первом запросе, одна попытка — рано;
#   * дедлайн проверяется между попытками ретрая;
#   * всё остальное как в v8.
#
# v8 (сохранено):
#   * upload картинки через /gradio_api/upload → FileData;
#   * MIME-таблица без опечаток;
#   * _QUOTA_MARKERS сужены (без общего "exceeded");
#   * SSE-поток контролирует deadline_ts и ловит event: error;
#   * httpx-таймаут на чтение потока — 30 с;
#   * import base64 наверх; ветка data:-видео логирует ошибки.

import base64
import json
import logging
import os
import shutil
import time
import urllib.request
from typing import Optional

import httpx

log = logging.getLogger(__name__)

_DEFAULT_SPACE = "multimodalart/Hunyuan-Video-1-5"
_DEFAULT_DEADLINE = 300.0

# Однозначные маркеры исчерпания квоты. Общее "exceeded" не берём —
# оно ложно срабатывает на "rate limit exceeded", "timeout exceeded" и т.п.
_QUOTA_MARKERS = (
    "exceeded your gpu quota",
    "gpu quota",
    "quota exceeded",
    "out of gpu",
    "out of gpu capacity",
)

_MP4_MAGIC = b"ftyp"

_MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}

# Ретраи на сцену (upload + call_generate). Не на квоту.
_SCENE_RETRIES = 2
_SCENE_RETRY_DELAY = 5.0


class HFAnimSkipped(Exception):
    """Оживление пропускается (нет токена, Space выключен, ошибка формата)."""


class HFQuotaExhausted(Exception):
    """Дневная квота ZeroGPU исчерпана."""


# ---------------------------------------------------------------- env

def _env_float(name, default):
    raw = (os.getenv(name) or "").strip().strip('"').strip("'")
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        log.warning("%s=%r не число — использую %s", name, raw, default)
        return default


def _env_int(name, default):
    raw = (os.getenv(name) or "").strip().strip('"').strip("'")
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        log.warning("%s=%r не число — использую %s", name, raw, default)
        return default


def _env_bool(name, default=False):
    raw = (os.getenv(name) or "").strip().strip('"').strip("'").lower()
    if not raw:
        return default
    if raw in ("1", "on", "yes", "true"):
        return True
    if raw in ("0", "off", "no", "false"):
        return False
    log.warning("%s=%r не bool — использую %s", name, raw, default)
    return default


def _mask(s: str, token: str) -> str:
    return s.replace(token, "***") if token and token in s else s


def _is_quota_error(msg: str) -> bool:
    low = (msg or "").lower()
    return any(m in low for m in _QUOTA_MARKERS)


def _is_valid_mp4(path: str) -> bool:
    try:
        if os.path.getsize(path) < 1024:
            return False
        with open(path, "rb") as f:
            head = f.read(64)
    except OSError:
        return False
    return _MP4_MAGIC in head


def _resolve_space() -> str:
    raw = os.getenv("HF_I2V_SPACE")
    if raw is None:
        return _DEFAULT_SPACE
    space = raw.strip().strip('"').strip("'")
    if space.lower() in ("off", "no", "0", "false"):
        raise HFAnimSkipped(f"HF_I2V_SPACE={raw!r} — HF отключён")
    if not space:
        return _DEFAULT_SPACE
    parts = space.split("/")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise HFAnimSkipped(
            f"HF_I2V_SPACE={raw!r} — не owner/name. "
            f"Пример: 'multimodalart/Hunyuan-Video-1-5'"
        )
    return space


def _space_base_url(space: str) -> str:
    """owner/name → https://owner-name.hf.space"""
    return f"https://{space.replace('/', '-')}.hf.space"


def _mime_for(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    return _MIME_BY_EXT.get(ext, "image/png")


# ------------------------------------------------- HTTP-клиент Gradio API

class GradioHttpClient:
    """Минимальный клиент Gradio 5.x REST API.

    * upload_file(path) → FileData dict (для Image-компонента);
    * call_generate(deadline_ts, **params) → video_ref (URL/path/FileData);
    * SSE-поток с контролем дедлайна и ловлей event: error.
    """

    def __init__(self, space: str, token: str, timeout: float = 120.0):
        self.base_url = _space_base_url(space).rstrip("/")
        self.token = token
        self.timeout = timeout
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._client = httpx.Client(
            headers=self.headers,
            timeout=httpx.Timeout(
                connect=10.0, read=timeout, write=30.0, pool=10.0
            ),
            follow_redirects=True,
        )

    def close(self):
        self._client.close()

    # ---------------------------------------------------------- upload

    def upload_file(self, img_path: str) -> dict:
        """Загрузить файл в Space через /gradio_api/upload.

        Возвращает FileData-объект, который понимает Gradio API:
            {"path": "<server-side path>",
             "meta": {"_type": "gradio.FileData"}}
        """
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
                f"upload: не JSON в ответе ({r.status_code}): "
                f"{r.text[:200]}"
            ) from e
        if not isinstance(payload, list) or not payload:
            raise RuntimeError(f"upload: неожиданный ответ: {payload!r}")
        server_path = payload[0]
        return {
            "path": server_path,
            "meta": {"_type": "gradio.FileData"},
        }

    # ---------------------------------------------------------- call

    def call_generate(self, deadline_ts: float, **params):
        """Запустить /generate и дождаться результата через SSE.

        Возвращает video_ref (str/FileData).
        HFQuotaExhausted при исчерпании квоты.
        RuntimeError при прочих ошибках / таймауте / error-событии.
        """
        # Порядок параметров соответствует view_api():
        # input_image, prompt, length, steps, shift, seed, guidance, do_rewrite
        data = [
            params["input_image"],
            params["prompt"],
            params.get("length", 61),
            params.get("steps", 6),
            params.get("shift", 5.0),
            params.get("seed", -1),
            params.get("guidance", 1.0),
            params.get("do_rewrite", True),
        ]

        url = f"{self.base_url}/gradio_api/call/generate"
        try:
            r = self._client.post(url, json={"data": data})
            r.raise_for_status()
        except httpx.HTTPStatusError as e:
            body = e.response.text[:500]
            if _is_quota_error(body):
                raise HFQuotaExhausted(f"quota: {body}") from e
            raise RuntimeError(
                f"POST {url} → {e.response.status_code}: {body}"
            ) from e
        except Exception as e:
            raise RuntimeError(f"POST {url} failed: {e}") from e

        try:
            resp_json = r.json()
        except json.JSONDecodeError as e:
            raise RuntimeError(
                f"POST {url}: не JSON в ответе: {r.text[:200]}"
            ) from e

        event_id = resp_json.get("event_id")
        if not event_id:
            raise RuntimeError(f"Нет event_id в ответе: {resp_json}")

        # SSE: GET /gradio_api/call/generate/{event_id}
        result_url = f"{self.base_url}/gradio_api/call/generate/{event_id}"

        stream_timeout = httpx.Timeout(
            connect=10.0, read=30.0, write=10.0, pool=10.0
        )

        try:
            with self._client.stream(
                "GET", result_url, timeout=stream_timeout
            ) as stream:
                stream.raise_for_status()

                current_event = None

                for line in stream.iter_lines():
                    if time.time() > deadline_ts:
                        raise RuntimeError(
                            "SSE-поток превысил дедлайн сцены"
                        )

                    if not line:
                        continue

                    if line.startswith("event: "):
                        current_event = line[7:].strip()
                        if current_event == "error":
                            log.warning(
                                "HF: SSE event=error (поток %s)", event_id
                            )
                        continue

                    if line.startswith("id: "):
                        continue

                    if not line.startswith("data: "):
                        continue

                    payload = line[6:].strip()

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
                            )
                        continue

                    if current_event == "error":
                        if isinstance(parsed, dict) and "error" in parsed:
                            msg = str(parsed["error"])
                        else:
                            msg = str(parsed)
                        if _is_quota_error(msg):
                            raise HFQuotaExhausted(msg[:300])
                        raise RuntimeError(f"SSE error: {msg[:300]}")

                    # complete-событие: [video_ref, actual_prompt_used]
                    if isinstance(parsed, list) and parsed:
                        return parsed[0]
                    if isinstance(parsed, dict):
                        for key in ("video", "path", "url"):
                            if key in parsed:
                                return parsed[key]
                        if "error" in parsed:
                            msg = str(parsed["error"])
                            if _is_quota_error(msg):
                                raise HFQuotaExhausted(msg[:300])
                            raise RuntimeError(f"SSE error: {msg[:300]}")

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


# ------------------------------------------------------------- download

def _download_video(url: str, dst: str, token: str, retries: int = 2) -> Optional[str]:
    """Скачать mp4 по HTTP URL."""
    tmp = dst + ".part"
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url)
            if token:
                req.add_header("Authorization", f"Bearer {token}")
            with urllib.request.urlopen(req, timeout=120) as r, \
                    open(tmp, "wb") as f:
                shutil.copyfileobj(r, f, length=1 << 20)
            if not _is_valid_mp4(tmp):
                raise ValueError("не mp4")
            os.replace(tmp, dst)
            return dst
        except Exception as e:
            try:
                os.remove(tmp)
            except OSError:
                pass
            log.warning("HF: download попытка %d/%d не удалась (%s: %s)",
                        attempt + 1, retries + 1,
                        type(e).__name__, _mask(str(e)[:200], token))
            if attempt < retries:
                time.sleep(3)
    return None


def _save_video_ref(video_ref, final_dst: str, token: str) -> Optional[str]:
    """Сохранить видео из video_ref в final_dst.

    video_ref может быть:
      * HTTP URL — скачиваем;
      * FileData dict {"path": "..."} или {"url": "..."};
      * локальный путь (если Space расшарил файл);
      * data:video/mp4;base64,... — декодируем.
    """
    if isinstance(video_ref, dict):
        url = video_ref.get("url")
        path = video_ref.get("path")
        if url:
            return _download_video(url, final_dst, token)
        if path:
            video_ref = path
        else:
            log.warning("HF: FileData без url/path: %s",
                        str(video_ref)[:120])
            return None

    if not isinstance(video_ref, str):
        log.warning("HF: непонятный video_ref: %s",
                    str(video_ref)[:120])
        return None

    if video_ref.startswith("http"):
        return _download_video(video_ref, final_dst, token)

    if video_ref.startswith("data:"):
        try:
            header, b64data = video_ref.split(",", 1)
            raw = base64.b64decode(b64data)
            with open(final_dst, "wb") as f:
                f.write(raw)
            if _is_valid_mp4(final_dst):
                return final_dst
            log.warning("HF: data:video не похож на mp4 — удаляю")
            try:
                os.remove(final_dst)
            except OSError:
                pass
            return None
        except Exception as e:
            log.warning("HF: data:-видео не декодировалось (%s: %s)",
                        type(e).__name__, str(e)[:200])
            return None

    if os.path.exists(video_ref):
        shutil.copy(video_ref, final_dst)
        if _is_valid_mp4(final_dst):
            return final_dst
        log.warning("HF: скопированный файл не похож на mp4: %s", final_dst)
        try:
            os.remove(final_dst)
        except OSError:
            pass
        return None

    log.warning("HF: непонятный video_ref: %s", str(video_ref)[:120])
    return None


# ---------------------------------------------------------------- batch

def _scene_with_retry(client, img_path, prompt, deadline_ts, token):
    """Один цикл upload → call_generate с ретраями.

    HFQuotaExhausted не ретраится (квота — не transient).
    RuntimeError / сетевые сбои — до _SCENE_RETRIES попыток.
    Дедлайн проверяется между попытками.
    """
    last_err = None
    for attempt in range(_SCENE_RETRIES + 1):
        if time.time() > deadline_ts:
            log.warning("HF: дедлайн истёк до попытки %d/%d",
                        attempt + 1, _SCENE_RETRIES + 1)
            return None
        try:
            filedata = client.upload_file(img_path)
            video_ref = client.call_generate(
                deadline_ts=deadline_ts,
                input_image=filedata,
                prompt=prompt or "gentle cartoon animation, subtle movement",
                length=_env_float("HF_LENGTH", 61),
                steps=_env_int("HF_STEPS", 6),
                shift=_env_float("HF_SHIFT", 5.0),
                seed=_env_int("HF_SEED", -1),
                guidance=_env_float("HF_GUIDANCE", 1.0),
                do_rewrite=_env_bool("HF_DO_REWRITE", True),
            )
            return video_ref
        except HFQuotaExhausted:
            # квота — не transient, пробрасываем наверх
            raise
        except Exception as e:
            last_err = _mask(f"{type(e).__name__}: {str(e)[:200]}", token)
            log.warning("HF: попытка %d/%d не удалась (%s)",
                        attempt + 1, _SCENE_RETRIES + 1, last_err)
            if attempt < _SCENE_RETRIES:
                time.sleep(_SCENE_RETRY_DELAY)
    log.warning("HF: сцена исчерпала ретраи (%s)", last_err)
    return None


def hf_animate_scenes_batch(items, out_dir):
    """Батч-оживление через HunyuanVideo 1.5 (прямой HTTP к Gradio API).

    items: list[(image_path, prompt)]
    out_dir: куда сохранять scene{i}_anim.mp4
    Возвращает: list[str | None] длины len(items).
    """
    if not items:
        return []

    space = _resolve_space()

    token = (os.getenv("HF_TOKEN") or "").strip()
    if not token:
        raise HFAnimSkipped("нет HF_TOKEN")

    os.makedirs(out_dir, exist_ok=True)
    per_scene_sec = _env_float("HF_ANIM_DEADLINE_SEC", _DEFAULT_DEADLINE)
    force_reanimate = _env_bool("HF_FORCE_REANIMATE", False)
    out_paths = [None] * len(items)

    client = None
    try:
        client = GradioHttpClient(space, token)
        log.info("HF: HTTP-клиент готов для Space %s", space)
    except Exception as e:
        log.error("HF: не удалось создать HTTP-клиент (%s: %s)",
                  type(e).__name__, _mask(str(e)[:200], token))
        return out_paths

    try:
        for i, (img_path, prompt) in enumerate(items):
            final_dst = os.path.join(out_dir, f"scene{i}_anim.mp4")

            if not force_reanimate and _is_valid_mp4(final_dst):
                log.info("HF: сцена %d уже готова — пропускаю (%s)",
                         i, final_dst)
                out_paths[i] = final_dst
                continue

            if not os.path.exists(img_path):
                log.warning("HF: сцена %d — нет входного изображения %s",
                            i, img_path)
                continue

            deadline_ts = time.time() + per_scene_sec
            log.info("HF: сцена %d, Space %s", i, space)
            t0 = time.time()

            try:
                video_ref = _scene_with_retry(
                    client, img_path, prompt, deadline_ts, token
                )
            except HFQuotaExhausted as e:
                log.error(
                    "HF: дневная квота ZeroGPU исчерпана (%s) — сцены "
                    "%d..%d останутся статичными. Квота обновится через "
                    "24 ч после первого обращения к GPU.",
                    _mask(str(e)[:120], token), i, len(items) - 1,
                )
                break

            if video_ref is None:
                log.error("HF: сцена %d не оживлена за %.0f с",
                          i, time.time() - t0)
                continue

            saved = _save_video_ref(video_ref, final_dst, token)
            if saved:
                out_paths[i] = saved
                log.info("HF: сцена %d готова за %.0f с → %s",
                         i, time.time() - t0, saved)
            else:
                log.error("HF: сцена %d не оживлена (video_ref=%s)",
                          i, str(video_ref)[:120])
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    ok_n = sum(1 for p in out_paths if p)
    log.info("HF: итого клипов %d из %d", ok_n, len(items))
    return out_paths
