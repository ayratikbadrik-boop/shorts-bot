# -*- coding: utf-8 -*-
"""HF-оживление через ZeroGPU Space zerogpu-aoti/wan2-2-fp8da-aoti-faster."""

import logging
import os
import shutil
import time

from gradio_client import Client, handle_file

log = logging.getLogger(__name__)

_DEFAULT_SPACE = "zerogpu-aoti/wan2-2-fp8da-aoti-faster"
_DEFAULT_DEADLINE = 180  # секунд на один вызов


class HFAnimSkipped(Exception):
    """HF_TOKEN не задан или Space недоступен — оживление пропускается."""


def _env_int(name, default):
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _token():
    """Возвращает HF_TOKEN или бросает HFAnimSkipped."""
    tok = (os.getenv("HF_TOKEN") or "").strip()
    if not tok:
        raise HFAnimSkipped("нет HF_TOKEN")
    return tok


def _call_space(space, token, img_path, prompt, deadline):
    """Один вызов Space. Возвращает путь к mp4 или None."""
    client = Client(space, token=token, verbose=False)
    try:
        result = client.predict(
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
        video_path = result[0] if isinstance(result, (tuple, list)) else result
        if video_path and os.path.exists(video_path):
            return video_path
        log.warning("HF: Space вернул несуществующий путь: %r", video_path)
        return None
    except Exception as e:
        log.warning("HF: вызов Space не удался (%s: %s)", type(e).__name__, str(e)[:200])
        return None


def hf_animate_scenes_batch(items, out_dir):
    """Аналог animate_scenes_batch, но через HF Space.

    items: список (image_path, prompt)
    out_dir: куда сохранять scene{i}_anim.mp4
    Возвращает: list[str | None] длины len(items)
    """
    if not items:
        return []

    space = (os.getenv("HF_I2V_SPACE") or _DEFAULT_SPACE).strip()
    token = _token()

    os.makedirs(out_dir, exist_ok=True)
    out_paths = [None] * len(items)

    for i, (img_path, prompt) in enumerate(items):
        log.info("HF: сцена %d, Space %s", i, space)
        t0 = time.time()
        video_path = _call_space(space, token, img_path, prompt, deadline=_env_int("HF_ANIM_DEADLINE_SEC", _DEFAULT_DEADLINE))
        elapsed = time.time() - t0
        if video_path:
            dst = os.path.join(out_dir, f"scene{i}_anim.mp4")
            shutil.copyfile(video_path, dst)
            out_paths[i] = dst
            log.info("HF: сцена %d готова за %.0f с → %s", i, elapsed, dst)
        else:
            log.error("HF: сцена %d не оживлена за %.0f с", i, elapsed)

    ok_n = sum(1 for p in out_paths if p)
    log.info("HF: итого клипов %d из %d", ok_n, len(items))
    return out_paths
