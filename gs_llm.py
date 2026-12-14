# -*- coding: utf-8 -*-
# LLM-шлюз: DeepSeek через HF (основной) → Яндекс GPT (запасной).
#
# v2: у DeepSeek-V4-Pro размышления тратят тот же лимит max_tokens,
# поэтому без запаса приходит пустой ответ (content=null). Фиксы:
# запас токенов x4, один повтор с ещё большим лимитом, диагностика.

import os
import re

_THINK_RE = re.compile(r"ancement<(think|thinking|reasoning)>.*?</\1>", re.S | re.I)

_TOKEN_MULTIPLIER = 4
_FALLBACK_TOKENS = 6000


def _yandex_fallback(sys_msg, prompt, max_tokens, temperature, kwargs):
    """Запасная дорога — gs_api.gpt (Яндекс). Сигнатура не меняется."""
    from gs_api import gpt as _yandex_gpt
    yk = {}
    if max_tokens is not None:
        yk["max_tokens"] = max_tokens
    if temperature is not None:
        yk["temperature"] = temperature
    return _yandex_gpt(sys_msg, prompt, **yk, **kwargs)


def gpt(sys_msg, prompt, max_tokens=None, temperature=None, **kwargs):
    token = (os.getenv("HF_TOKEN") or "").strip()
    if not token:
        print("  HF: нет HF_TOKEN — сразу Яндекс")
        return _yandex_fallback(sys_msg, prompt, max_tokens, temperature, kwargs)
    try:
        from huggingface_hub import InferenceClient
    except ImportError:
        print("  HF: библиотека не установлена — сразу Яндекс")
        return _yandex_fallback(sys_msg, prompt, max_tokens, temperature, kwargs)

    model = (os.getenv("LLM_MODEL") or "deepseek-ai/DeepSeek-V4-Pro").strip()
    try:
        timeout = max(30, int(os.getenv("LLM_TIMEOUT") or "180"))
    except (TypeError, ValueError):
        timeout = 180
    client = InferenceClient(api_key=token, provider="auto", timeout=timeout)

    budget = (max_tokens or _FALLBACK_TOKENS) * _TOKEN_MULTIPLIER

    for attempt in range(2):
        params = {
            "model": model,
            "messages": [
                {"role": "system", "content": sys_msg},
                {"role": "user", "content": prompt},
            ],
            "max_tokens": budget,
        }
        if temperature is not None:
            params["temperature"] = temperature
        try:
            resp = client.chat.completions.create(**params)
        except Exception as e:
            print(f"  DeepSeek не ответил ({type(e).__name__}: {str(e)[:100]}) — Яндекс")
            return _yandex_fallback(sys_msg, prompt, max_tokens, temperature, kwargs)

        choice = resp.choices[0] if getattr(resp, "choices", None) else None
        message = getattr(choice, "message", None) if choice else None
        text = getattr(message, "content", None) if message else None
        if isinstance(text, str) and text.strip():
            text = _THINK_RE.sub("", text).strip()
            if text:
                from gs_topics import looks_like_refusal
                if looks_like_refusal(text):
                    print("  DeepSeek: отказ модели — fallback на Яндекс")
                    return _yandex_fallback(sys_msg, prompt, max_tokens,
                                            temperature, kwargs)
                if attempt:
                    print("  DeepSeek: ответ получен со второго захода")
                return text
            text = None

        fr = getattr(choice, "finish_reason", None) if choice else None
        if attempt == 0:
            print(f"  DeepSeek: пустой ответ (finish_reason={fr}) — "
                  f"повтор с лимитом {budget * 2} токенов")
            budget *= 2
        else:
            print(f"  DeepSeek: пустой ответ и на повторе (finish_reason={fr}) — Яндекс")

    return _yandex_fallback(sys_msg, prompt, max_tokens, temperature, kwargs)
