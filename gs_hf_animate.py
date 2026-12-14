# -*- coding: utf-8 -*-
# gs_hf_animate.py — батч-оживление через Hugging Face ZeroGPU Space.
#
# Space: multimodalart/Hunyuan-Video-1-5 (HunyuanVideo 1.5 I2V).
# Прямая работа с Gradio API через HTTP (httpx), БЕЗ gradio_client —
# это обходит несовместимость версий, вызывающую JSONDecodeError.
#
# Контракт совпадает с gs_kaggle.animate_scenes_batch:
#   hf_animate_scenes_batch(items, out_dir) -> list[str | None]
#
# HF_I2V_SPACE: owner/name Space'а (по умолчанию HunyuanVideo 1.5).
# HF_TOKEN: токен PRO-аккаунта (квота считается по токену).
#
# v7 (2026-12-14) — прямой HTTP-клиент к Gradio API:
#   * запросы идут на /gradio_api/call/generate (новый путь Gradio 5.x);
#   * параметры: input_image, prompt, length, steps, shift, seed,
#     guidance, do_rewrite — как в view_api() Space'а;
#   * асинхронный вызов: POST для запуска, GET /gradio_api/call/generate/{id}
#     для получения результата (Server-Sent Events);
#   * валидация mp4 и resume сохранены;
#   * обработка квоты и ошибок — через текст ответа.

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
_QUOTA_MARKERS = ("quota", "out of gpu", "exceeded")
_MP4_MAGIC = b"ftyp"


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
    """Преобразовать owner/name в URL Space'а."""
    return f"https://{space.replace('/', '-')}.hf.space"


# ------------------------------------------------- HTTP-клиент Gradio API

class GradioHttpClient:
    """Минимальный клиент для вызова Gradio API через HTTP.

    Работает с эндпоинтами /gradio_api/call/<api_name> (Gradio 5.x).
    Не зависит от версии gradio_client.
    """

    def __init__(self, space: str, token: str, timeout: float = 120.0):
        self.base_url = _space_base_url(space).rstrip("/")
        self.token = token
        self.timeout = timeout
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._client = httpx.Client(
            headers=self.headers,
            timeout=timeout,
            follow_redirects=True,
        )

    def close(self):
        self._client.close()

    def call_generate(self, **params) -> dict:
        """Запустить /generate и дождаться результата.

        Возвращает распарсенный JSON-результат (dict или list).
        Бросает HFQuotaExhausted при исчерпании квоты.
        """
        # Gradio 5.x: POST /gradio_api/call/<api_name> с JSON {"data": [...]}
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

        resp_json = r.json()
        event_id = resp_json.get("event_id")
        if not event_id:
            raise RuntimeError(f"Нет event_id в ответе: {resp_json}")

        # Получаем результат по event_id через SSE (Server-Sent Events).
        # Gradio возвращает поток строк "data: ...\n\n", нужно дождаться
        # события "complete" и распарсить его данные.
        result_url = f"{self.base_url}/gradio_api/call/generate/{event_id}"
        try:
            with self._client.stream("GET", result_url) as stream:
                stream.raise_for_status()
                for line in stream.iter_lines():
                    if not line:
                        continue
                    if line.startswith("data: "):
                        payload = line[6:]  # убираем "data: "
                        if payload.strip() == "[DONE]":
                            break
                        try:
                            parsed = json.loads(payload)
                        except json.JSONDecodeError:
                            continue
                        # Результат может быть списком [video, prompt] или dict.
                        if isinstance(parsed, list) and len(parsed) >= 1:
                            return parsed[0]
                        if isinstance(parsed, dict) and "video" in parsed:
                            return parsed["video"]
                        # Продолжаем, если это промежуточное событие.
        except httpx.HTTPStatusError as e:
            body = e.response.text[:500]
            if _is_quota_error(body):
                raise HFQuotaExhausted(f"quota: {body}") from e
            raise RuntimeError(
                f"GET {result_url} → {e.response.status_code}: {body}"
            ) from e

        raise RuntimeError("SSE-поток завершился без результата")


# ------------------------------------------------------------- download

def _download_video(url: str, dst: str, token: str, retries: int = 2) -> Optional[str]:
    """Скачать mp4 по URL (если вернулся HTTP-адрес)."""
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


# ---------------------------------------------------------------- batch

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

    # Создаём HTTP-клиент один раз на батч.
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

            # Resume: готовый валидный файл не перегенерируем.
            if not force_reanimate and _is_valid_mp4(final_dst):
                log.info("HF: сцена %d уже готова — пропускаю (%s)", i, final_dst)
                out_paths[i] = final_dst
                continue

            if not os.path.exists(img_path):
                log.warning("HF: сцена %d — нет входного изображения %s", i, img_path)
                continue

            deadline_ts = time.time() + per_scene_sec
            log.info("HF: сцена %d, Space %s", i, space)
            t0 = time.time()

            # Путь к изображению для API: Space принимает локальный файл?
            # Нет — Gradio API принимает base64 data URL или HTTP URL.
            # Проще всего передать файл как base64 data URL.
            try:
                with open(img_path, "rb") as f:
                    img_bytes = f.read()
                import base64
                b64 = base64.b64encode(img_bytes).decode("ascii")
                # MIME по расширению
                ext = os.path.splitext(img_path)[1].lower()
                mime = {" .png": "image/png", ".jpg": "image/jpeg",
                        ".jpeg": "image/jpeg"}.get(ext, "image/png")
                data_url = f"data:{mime};base64,{b64}"
            except Exception as e:
                log.warning("HF: сцена %d — не удалось прочитать %s: %s",
                            i, img_path, e)
                continue

            params = dict(
                input_image=data_url,
                prompt=prompt or "gentle cartoon animation, subtle movement",
                length=_env_float("HF_LENGTH", 61),
                steps=_env_int("HF_STEPS", 6),
                shift=_env_float("HF_SHIFT", 5.0),
                seed=_env_int("HF_SEED", -1),
                guidance=_env_float("HF_GUIDANCE", 1.0),
                do_rewrite=_env_bool("HF_DO_REWRITE", True),
            )

            try:
                video_ref = client.call_generate(**params)
            except HFQuotaExhausted as e:
                log.error(
                    "HF: дневная квота ZeroGPU исчерпана (%s) — сцены %d..%d "
                    "останутся статичными. Квота обновится через 24 ч.",
                    _mask(str(e)[:120], token), i, len(items) - 1,
                )
                break
            except Exception as e:
                log.warning("HF: сцена %d упала целиком (%s: %s)",
                            i, type(e).__name__, _mask(str(e)[:200], token))
                continue

            # video_ref может быть HTTP URL, локальным путём (если Space
            # вернул filepath в общем хранилище) или data URL.
            saved = None
            if isinstance(video_ref, str):
                if video_ref.startswith("http"):
                    saved = _download_video(video_ref, final_dst, token)
                elif video_ref.startswith("data:"):
                    # data:video/mp4;base64,...
                    try:
                        header, b64data = video_ref.split(",", 1)
                        import base64
                        with open(final_dst, "wb") as f:
                            f.write(base64.b64decode(b64data))
                        if _is_valid_mp4(final_dst):
                            saved = final_dst
                        else:
                            os.remove(final_dst)
                    except Exception:
                        pass
                elif os.path.exists(video_ref):
                    shutil.copy(video_ref, final_dst)
                    if _is_valid_mp4(final_dst):
                        saved = final_dst
                    else:
                        os.remove(final_dst)

            if saved:
                out_paths[i] = saved
                log.info("HF: сцена %d готова за %.0f с → %s",
                         i, time.time() - t0, saved)
            else:
                log.error("HF: сцена %d не оживлена (непонятный результат: %r)",
                          i, video_ref)
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    ok_n = sum(1 for p in out_paths if p)
    log.info("HF: итого клипов %d из %d", ok_n, len(items))
    return out_paths
