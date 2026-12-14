# -*- coding: utf-8 -*-
# gs_hf_animate.py — оживление кадров через Hugging Face ZeroGPU Space.
#
# Space: zerogpu-aoti/wan2-2-fp8da-aoti-faster (Wan 2.2 14B I2V, FP8).
# Через gradio_client. Один HF_TOKEN (PRO: 40 мин GPU-времени в день).
# 6 сцен ≈ 3–4 минуты квоты.
#
# Контракт: hf_animate_scenes_batch(items, out_dir) -> list[str | None]
# — совпадает с gs_kaggle.animate_scenes_batch, поэтому _animate_batch
# в generate_short.py может вызывать их взаимозаменяемо.

import logging
import os
import shutil
import time

from gradio_client import Client, handle_file

log = logging.getLogger(__name__)

_DEFAULT_SPACE = "zerogpu-aoti/wan2-2-fp8da-aoti-faster"
_DEFAULT_DEADLINE = 180  # секунд на один вызов Space


class HFAnimSkipped(Exception):
    """HF_TOKEN не задан — оживление пропускается (как KaggleSkipped)."""


def _env_int(name, default):
    raw = (os.getenv(name) or "").strip().strip('"').strip("'")
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        print(f"{name}={raw!r} не число — использую {default}")
        return default


def _token():
    tok = (os.getenv("HF_TOKEN") or "").strip()
    if not tok:
        raise HFAnimSkipped("нет HF_TOKEN")
    return tok


def _call_space(space, token, img_path, prompt, deadline_sec):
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
        log.warning(
            "HF: вызов Space не удался (%s: %s)",
            type(e).__name__,
            str(e)[:200],
        )
        return None


def hf_animate_scenes_batch(items, out_dir):
    """Оживляет список (image_path, prompt) через HF Space.

    Возвращает list[str | None] длины len(items): путь к scene{i}_anim.mp4
    или None для упавшей сцены.
    """
    if not items:
        return []

    space = (os.getenv("HF_I2V_SPACE") or _DEFAULT_SPACE).strip()
    token = _token()
    deadline = _env_int("HF_ANIM_DEADLINE_SEC", _DEFAULT_DEADLINE)

    os.makedirs(out_dir, exist_ok=True)
    out_paths = [None] * len(items)

    for i, (img_path, prompt) in enumerate(items):
        log.info("HF: сцена %d, Space %s", i, space)
        t0 = time.time()
        video_path = _call_space(space, token, img_path, prompt, deadline)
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
