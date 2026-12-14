# -*- coding: utf-8 -*-
# gs_hf_animate.py — батч-оживление через Hugging Face ZeroGPU Space.
#
# Space: zerogpu-aoti/wan2-2-fp8da-aoti-faster (Wan 2.2 14B I2V, FP8).
# Через gradio_client: submit() + polling + deadline, обработка HTTP URL
# в результате (Space возвращает ссылку, а не локальный путь).
# Один HF_TOKEN (PRO: 40 мин GPU/день). 6 сцен ≈ 3–4 мин квоты.
#
# Контракт совпадает с gs_kaggle.animate_scenes_batch:
#   hf_animate_scenes_batch(items, out_dir) -> list[str | None]
#
# HF_I2V_SPACE=off/no/0/false/"" → HFAnimSkipped — _animate_batch
# переключится на Kaggle (если USE_KAGGLE=on) или соберёт статику.

import logging
import os
import shutil
import time

log = logging.getLogger(__name__)

_DEFAULT_SPACE = "zerogpu-aoti/wan2-2-fp8da-aoti-faster"
_DEFAULT_DEADLINE = 180.0  # секунд на одну сцену

_OFF_VALUES = ("off", "no", "0", "false", "")


class HFAnimSkipped(Exception):
    """HF_TOKEN не задан или HF_I2V_SPACE=off — оживление пропускается."""


def _env_float(name, default):
    raw = (os.getenv(name) or "").strip().strip('"').strip("'")
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        log.warning("%s=%r не число — использую %s", name, raw, default)
        return default


def _import_handle_file():
    """handle_file: разные пути импорта в разных версиях gradio_client."""
    try:
        from gradio_client import handle_file
        return handle_file
    except ImportError:
        pass
    try:
        from gradio_client.utils import handle_file
        return handle_file
    except ImportError:
        pass
    log.warning("HF: handle_file не найден — передаю путь как есть")
    return lambda p: p


def _call_space(space, token, img_path, prompt, deadline_ts, out_filename):
    """Один вызов Space: submit + poll + deadline. Возвращает путь или None.

    Обрабатывает три формы результата:
      * HTTP URL (Space обычно возвращает ссылку) — скачиваем;
      * локальный путь (если gradio_client закешировал файл);
      * что-то ещё — warn и None.
    """
    try:
        from gradio_client import Client
    except Exception as e:
        log.warning("HF: gradio_client не установлен (%s)", e)
        return None

    handle_file = _import_handle_file()

    # Разные версии gradio_client принимают разные kwarg'и для токена.
    candidates = []
    if token:
        candidates.append({"hf_token": token})
        candidates.append({"token": token})
    candidates.append({})  # анонимный fallback

    client = None
    last_err = None
    for kw in candidates:
        try:
            client = Client(space, **kw)
            break
        except TypeError as e:
            last_err = e
            continue
        except Exception as e:
            log.warning("HF: Client() упал (%s: %s)", type(e).__name__, str(e)[:200])
            return None
    if client is None:
        log.warning("HF: Client() не удался (%s)", last_err)
        return None

    try:
        job = client.submit(
            input_image=handle_file(img_path),
            prompt=prompt or "gentle cartoon animation, subtle movement",
            steps=6,
            duration_seconds=3.5,
            guidance_scale=1,
            guidance_scale_2=1,
            seed=42,
            randomize_seed=False,
            api_name="/generate_video",
        )
    except Exception as e:
        log.warning("HF: submit не удался (%s: %s)", type(e).__name__, str(e)[:200])
        return None

    # Поллинг с дедлайном — если Space завис, отменяем, не висим.
    while not job.done():
        if time.time() > deadline_ts:
            log.warning("HF: дедлайн истёк до завершения job — отменяю")
            try:
                job.cancel()
            except Exception:
                pass
            return None
        time.sleep(2)

    try:
        result = job.result()
    except Exception as e:
        log.warning("HF: job.result() упал (%s: %s)", type(e).__name__, str(e)[:200])
        return None

    video = result[0] if isinstance(result, (list, tuple)) else result

    if isinstance(video, str) and video.startswith("http"):
        import urllib.request
        try:
            with urllib.request.urlopen(video, timeout=60) as r, open(out_filename, "wb") as f:
                f.write(r.read())
            return out_filename
        except Exception as e:
            log.warning("HF: скачивание не удалось (%s: %s)", type(e).__name__, str(e)[:200])
            return None

    if isinstance(video, str) and os.path.exists(video):
        shutil.copy(video, out_filename)
        return out_filename

    log.warning("HF: непонятный результат Space: %r", video)
    return None


def hf_animate_scenes_batch(items, out_dir):
    """Батч-оживление через HF Space.

    items: list[(image_path, prompt)]
    out_dir: куда сохранять scene{i}_anim.mp4
    Возвращает: list[str | None] длины len(items).

    На каждую сцену отдельный дедлайн HF_ANIM_DEADLINE_SEC (по умолчанию 180 с).
    Если сцена не успела/упала — None, пайплайн идёт дальше (статика
    для этой сцены, без падения всего прогона).
    """
    if not items:
        return []

    space = (os.getenv("HF_I2V_SPACE") or "").strip().strip('"').strip("'")
    if space.lower() in _OFF_VALUES:
        raise HFAnimSkipped(f"HF_I2V_SPACE={space or '<empty>'!r} — HF отключён")
    if not space:
        space = _DEFAULT_SPACE

    token = (os.getenv("HF_TOKEN") or "").strip()
    if not token:
        raise HFAnimSkipped("нет HF_TOKEN")

    os.makedirs(out_dir, exist_ok=True)
    per_scene_sec = _env_float("HF_ANIM_DEADLINE_SEC", _DEFAULT_DEADLINE)
    out_paths = [None] * len(items)

    for i, (img_path, prompt) in enumerate(items):
        deadline_ts = time.time() + per_scene_sec
        final_dst = os.path.join(out_dir, f"scene{i}_anim.mp4")
        log.info("HF: сцена %d, Space %s", i, space)
        t0 = time.time()
        result = _call_space(space, token, img_path, prompt, deadline_ts, final_dst)
        if result and os.path.exists(result):
            out_paths[i] = result
            log.info("HF: сцена %d готова за %.0f с → %s", i, time.time() - t0, result)
        else:
            log.error("HF: сцена %d не оживлена за %.0f с", i, time.time() - t0)

    ok_n = sum(1 for p in out_paths if p)
    log.info("HF: итого клипов %d из %d", ok_n, len(items))
    return out_paths
