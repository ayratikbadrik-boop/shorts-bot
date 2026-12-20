# -*- coding: utf-8 -*-
# Telegram-публикатор, вынесен из gs_publish.py (волна 3 рефакторинга).
# TG/TG_CHAT/PublishSkipped/redact читаются из gs_publish лениво внутри
# функции, чтобы patch.object(gs_publish, ...) в тестах продолжал действовать.

import os
import time

import requests


def send_tg(path, caption):
    import gs_publish

    tg = gs_publish.TG
    tg_chat = gs_publish.TG_CHAT
    if not (tg and tg_chat):
        raise RuntimeError("Telegram: не заданы TG_BOT_TOKEN или TG_CHAT_ID")
    size_mb = os.path.getsize(path) / 1024 / 1024
    if size_mb > 50:
        raise gs_publish.PublishSkipped(f"Telegram: файл {size_mb:.1f} МБ > 50 МБ")
    r = None
    for attempt in range(4):
        try:
            with open(path, "rb") as f:
                r = requests.post(f"https://api.telegram.org/bot{tg}/sendVideo",
                                  data={"chat_id": tg_chat, "caption": caption[:1000]},
                                  files={"video": f}, timeout=900)
            if r.status_code == 429:
                try:
                    wait = int((r.json().get("parameters") or {}).get("retry_after", 5))
                except (ValueError, TypeError):
                    wait = 5
                print(f"Telegram: 429, ждём {min(wait, 30)} с...")
                time.sleep(min(wait, 30))
                continue
            if r.status_code >= 500:
                # 5xx — перегрузка TG, ретраим с паузой. Один и тот же
                # файл повторно не проблема: TG отвечает 5xx до приёма.
                if attempt == 3:
                    break
                print(f"Telegram: HTTP {r.status_code} ({attempt + 1}/4), ждём 5 с...")
                time.sleep(5)
                continue
            break
        except requests.RequestException as e:
            if attempt == 3:
                raise RuntimeError(f"Telegram: сеть — {type(e).__name__}") from None
            print(f"Telegram: сеть моргнула ({attempt + 1}/4), ждём 5 с...")
            time.sleep(5)
    if r is None:
        raise RuntimeError("Telegram: запрос не выполнился")
    if r.status_code != 200:
        try:
            desc = (r.json().get("description") or "")[:300]
        except ValueError:
            desc = ""
        raise RuntimeError(f"Telegram: HTTP {r.status_code}" + (f" — {desc}" if desc else "")) from None
    try:
        j = r.json()
    except ValueError:
        raise RuntimeError("Telegram: ответ не JSON") from None
    res = j.get("result") or {}
    if not j.get("ok") or not (res.get("video") or res.get("document")):
        raise RuntimeError(f"Telegram: {gs_publish.redact(str(j))[:300]}")
