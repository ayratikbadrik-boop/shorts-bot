# -*- coding: utf-8 -*-
# LLM-шлюз: deepseek-ai/DeepSeek-V4-Pro через HF Inference Providers
# (основной) → Яндекс GPT (запасной, автоматом).
#
# Модель зовётся тем же HF_TOKEN, что и картинки. Никакого отдельного
# ключа DeepSeek не нужно. Кредиты тратятся с того же Pro-баланса.
# Переменные (Settings → Variables, необязательные):
#   LLM_MODEL    — модель, дефолт deepseek-ai/DeepSeek-V4-Pro
#   LLM_TIMEOUT  — таймаут запроса, дефолт 120 с
#
# Фолбэк на Яндекс срабатывает при: ошибке запроса, пустом ответе
# или отказе модели (looks_like_refusal).

import os


def gpt(sys_msg, prompt, max_tokens=None, temperature=None, **kwargs):
    token = (os.getenv("HF_TOKEN") or "").strip()
    if token:
        try:
            from huggingface_hub import InferenceClient
            model = (os.getenv("LLM_MODEL") or
                     "deepseek-ai/DeepSeek-V4-Pro").strip()
            try:
                timeout = max(30, int(os.getenv("LLM_TIMEOUT") or "120"))
            except (TypeError, ValueError):
                timeout = 120
            client = InferenceClient(
                api_key=token, provider="auto", timeout=timeout)
            params = {
                "model": model,
                "messages": [
                    {"role": "system", "content": sys_msg},
                    {"role": "user", "content": prompt},
                ],
            }
            if max_tokens is not None:
                params["max_tokens"] = max_tokens
            if temperature is not None:
                params["temperature"] = temperature
            text = client.chat.completions.create(
                **params).choices[0].message.content
            if text and text.strip():
                from gs_topics import looks_like_refusal
                if looks_like_refusal(text):
                    print(f"  {model}: отказ модели — fallback на Яндекс")
                else:
                    print(f"  LLM: {model} ответил")
                    return text
            else:
                print(f"  {model}: пустой ответ — fallback на Яндекс")
        except Exception as e:
            print(f"  HF-LLM не ответил ({type(e).__name__}: {str(e)[:100]}) — Яндекс")
    else:
        print("  HF: нет HF_TOKEN — сразу Яндекс")
    from gs_api import gpt as _yandex_gpt
    yk = {}
    if max_tokens is not None:
        yk["max_tokens"] = max_tokens
    if temperature is not None:
        yk["temperature"] = temperature
    return _yandex_gpt(sys_msg, prompt, **yk, **kwargs)
