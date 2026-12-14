# -*- coding: utf-8 -*-
# Генерация картинок: FLUX через HF Inference Providers (основной)
# → Яндекс ART (запасной, автоматом).
#
# Вынесено из gs_clips.py, чтобы не трогать рендер-логику.
# Переменные (Settings → Variables, все необязательные):
#   IMAGE_PROVIDER    — "hf" (дефолт) или "yandex" (вернуть как было)
#   HF_IMAGE_MODEL    — модель, дефолт black-forest-labs/FLUX.1-schnell
#   HF_IMAGE_TIMEOUT  — таймаут запроса HF, дефолт 120 с

import io
import os


def _hf_image_data(prompt):
    """Картинка через HF Inference Providers. PNG-байты или None."""
    token = (os.getenv("HF_TOKEN") or "").strip()
    if not token:
        print("  HF: нет HF_TOKEN — сразу Яндекс")
        return None
    try:
        from huggingface_hub import InferenceClient
    except ImportError:
        print("  HF: huggingface_hub не установлен — сразу Яндекс")
        return None
    model = (os.getenv("HF_IMAGE_MODEL") or
             "black-forest-labs/FLUX.1-schnell").strip()
    try:
        timeout = max(30, int(os.getenv("HF_IMAGE_TIMEOUT") or "120"))
    except (TypeError, ValueError):
        timeout = 120
    try:
        client = InferenceClient(api_key=token, provider="auto",
                                 timeout=timeout)
        img = client.text_to_image(
            prompt, model=model, width=832, height=1216,
            num_inference_steps=4)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        print(f"  HF: кадр готов ({model}, {img.width}x{img.height})")
        return buf.getvalue()
    except Exception as e:
        print(f"  HF: не получилось ({type(e).__name__}: {str(e)[:100]}) — Яндекс")
        return None


def art_image(prompt, master, style, label=""):
    """Единая точка генерации картинок. PNG-байты или None.

    HF первый; упал/отключён — вызывается штатный Яндекс (_flux_safe),
    его логика не изменена. Если не помогли обе дороги — None,
    дальше gs_clips рисует заглушку как раньше.
    """
    if (os.getenv("IMAGE_PROVIDER", "hf") or "hf").strip().lower() != "yandex":
        data = _hf_image_data(f"{prompt}, {master}, {style}")
        if data is not None:
            return data
    from gs_api import _flux_safe
    return _flux_safe(prompt, master, style, label=label)
