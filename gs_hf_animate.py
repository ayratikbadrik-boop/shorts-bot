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
#
# HF_I2V_SPACE=off / "no" / "0" / "false" / "" — штатное отключение HF.
# Раньше (см. комментарий в gs_config.py) Space="'off'" уходил в
# gradio_client как URL и давал три фейла по 0.5 с вместо чистого skip.

import logging
import os
import shutil
import time

from gradio_client import Client, handle_file

log = logging.getLogger(__name__)

_DEFAULT_SPACE = "zerogpu-aoti/wan2-2-fp8da-aoti-faster"
# HF_ANIM_DEADLINE_SEC трактуется как «секунд на одну сцену»;
# общий бюджет на батч = deadline × len(items).
_DEFAULT_DEADLINE = 180

_OFF_VALUES = ("off", "no", "0", "false", "")


class HFAnimSkipped(Exception):
    """HF_TOKEN не задан или HF_I2V_SPACE=off — оживление пропускается."""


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


def _call_space(space, token, img_path, prompt):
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
            type(e).__name__, str(e)[:200],
        )
        return None


def hf_animate_scenes_batch(items, out_dir):
    """Оживляет список (image_path, prompt) через HF Space.

    Возвращает list[str | None] длины len(items): путь к scene{i}_anim.mp4
    или None для упавшей сцены.

    Общий бюджет на батч = HF_ANIM_DEADLINE_SEC × len(items).
    Если исчерпан — оставшиеся сцены остаются статичными (None),
    пайплайн идёт дальше без падения.

    HF_I2V_SPACE=off (или пусто/no/0/false) → HFAnimSkipped —
    _animate_batch поймает и переключится на Kaggle (если USE_KAGGLE=on)
    или соберёт статику.
    """
    if not items:
        return []

    space = (os.getenv("HF_I2V_SPACE") or "").strip().strip('"').strip("'")
    if space.lower() in _OFF_VALUES:
        # Явное отключение HF через env — не ошибка, штатный skip.
        raise HFAnimSkipped(f"HF_I2V_SPACE={space or '<empty>'!r} — HF-оживление отключено")
    if not space:
        space = _DEFAULT_SPACE

    token = _token()
    per_scene_sec = _env_int("HF_ANIM_DEADLINE_SEC", _DEFAULT_DEADLINE)
    total_budget_sec = max(60, per_scene_sec) * len(items)

    os.makedirs(out_dir, exist_ok=True)
    out_paths = [None] * len(items)
    t_start = time.time()

    for i, (img_path, prompt) in enumerate(items):
        if time.time() - t_start > total_budget_sec:
            log.warning(
                "HF: общий бюджет %d с исчерпан на сцене %d — "
                "остальные %d сцен останутся статичными",
                total_budget_sec, i, len(items) - i,
            )
            break
        log.info("HF: сцена %d, Space %s", i, space)
        t0 = time.time()
        video_path = _call_space(space, token, img_path, prompt)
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
