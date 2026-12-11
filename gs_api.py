# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)

import base64, binascii, io, time
import requests
from PIL import Image
from gs_config import ART_URL, FOLDER, GPT_URL, HEADERS, PROMPT_LIMIT

HARD_DEADLINE_SEC = 300


def _retry_after_seconds(r, default=3, cap=30):
    """P1-4: уважаем Retry-After, если он есть в ответе API."""
    if r is not None:
        ra = r.headers.get("Retry-After")
        if ra and ra.isdigit():
            return min(int(ra), cap)
    return default


def gpt(system, prompt, max_tokens=1400, temperature=0.7):
    payload = {"model": f"gpt://{FOLDER}/yandexgpt-5.1", "temperature": temperature,
               "max_tokens": max_tokens,
               "messages": [{"role": "system", "content": system},
                            {"role": "user", "content": prompt}]}
    last_err = "нет ответа"
    t_all = time.time()
    for attempt in range(3):
        if time.time() - t_all > HARD_DEADLINE_SEC:
            raise RuntimeError(
                f"YandexGPT: общий дедлайн {HARD_DEADLINE_SEC} с истёк за "
                f"{time.time() - t_all:.0f} с. Причина: {last_err}")
        t_att = time.time()
        r = None
        try:
            r = requests.post(GPT_URL, headers=HEADERS, json=payload, timeout=180)
            if r.status_code == 200:
                content, finish = None, None
                try:
                    j = r.json()
                    content = j["choices"][0]["message"]["content"]
                    finish = j["choices"][0].get("finish_reason")
                except (ValueError, KeyError, IndexError, TypeError):
                    last_err = "HTTP 200, но невалидный ответ API"
                if isinstance(content, str) and content.strip():
                    if finish == "length":
                        print("  ВНИМАНИЕ: ответ обрезан по лимиту токенов")
                    print(f"  GPT: OK за {time.time() - t_att:.2f} c "
                          f"(суммарно {time.time() - t_all:.2f} c)")
                    return content
                elif content is not None:
                    last_err = "пришёл пустой ответ"
            elif 400 <= r.status_code < 500 and r.status_code != 429:
                raise RuntimeError(f"YandexGPT HTTP {r.status_code}: {r.text[:300]}")
            else:
                last_err = f"HTTP {r.status_code}: {r.text[:200]}"
        except requests.RequestException as e:
            last_err = f"сеть: {e}"
        print(f"  GPT: попытка {attempt + 1} не удалась за "
              f"{time.time() - t_att:.2f} c — {last_err}")
        if attempt < 2:
            wait = _retry_after_seconds(r, default=3)
            print(f"  ждём {wait} c...")
            time.sleep(wait)
    raise RuntimeError(
        f"YandexGPT: попытки кончились за {time.time() - t_all:.2f} c. "
        f"Причина: {last_err}")


QUALITY_BOOST = "яркий мультяшный стиль, сочные насыщенные цвета, мягкое красивое освещение, детализация, без текста и надписей"


def flux(prompt, master="", style=""):
    room = max(100, PROMPT_LIMIT - len(master) - len(style) - len(QUALITY_BOOST) - 6)
    full = f"{prompt[:room]}, {master}, {style}, {QUALITY_BOOST}"[:PROMPT_LIMIT].rstrip(", ")
    last_err = "нет ответа"
    t_all = time.time()
    for attempt in range(3):
        if time.time() - t_all > HARD_DEADLINE_SEC:
            raise RuntimeError(
                f"Alice AI ART: общий дедлайн {HARD_DEADLINE_SEC} с истёк за "
                f"{time.time() - t_all:.0f} с. Причина: {last_err}")
        t_att = time.time()
        r = None
        try:
            r = requests.post(ART_URL, headers=HEADERS, json={
                "model": f"art://{FOLDER}/aliceai-image-art-3.0", "prompt": full}, timeout=180)
            if r.status_code == 200:
                data = None
                try:
                    data = base64.b64decode(r.json()["data"][0]["b64_json"])
                except (ValueError, KeyError, IndexError, TypeError, binascii.Error):
                    last_err = "HTTP 200, но невалидный ответ API"
                if data is not None:
                    try:
                        img = Image.open(io.BytesIO(data))
                        img.load()
                        if img.size[0] < 50 or img.size[1] < 50:
                            last_err = "пришла картинка меньше 50 px"
                        else:
                            print(f"  генерация кадра: OK за "
                                  f"{time.time() - t_att:.2f} c "
                                  f"(суммарно {time.time() - t_all:.2f} c)")
                            return data
                    except Exception:
                        last_err = "HTTP 200, но это не изображение"
            elif 400 <= r.status_code < 500 and r.status_code != 429:
                raise RuntimeError(f"Alice AI ART HTTP {r.status_code}: {r.text[:300]}")
            else:
                last_err = f"HTTP {r.status_code}: {r.text[:200]}"
        except requests.RequestException as e:
            last_err = f"сеть: {e}"
        print(f"  генерация кадра: попытка {attempt + 1} не удалась за "
              f"{time.time() - t_att:.2f} c — {last_err}")
        if attempt < 2:
            wait = _retry_after_seconds(r, default=3)
            print(f"  ждём {wait} c...")
            time.sleep(wait)
    raise RuntimeError(
        f"Alice AI ART: попытки кончились за {time.time() - t_all:.2f} c. "
        f"Причина: {last_err}")


def _flux_safe(prompt, master="", style="", label=""):
    attempts = [(prompt, master),
                (f"яркая мультяшная иллюстрация, сцена на тему: {prompt[:150]}", ""),
                ("яркая красочная мультяшная иллюстрация для детского видео, пейзаж", "")]
    for idx, (p, m) in enumerate(attempts, 1):
        try:
            return flux(p, m, style)
        except Exception as e:
            err = str(e)
            print(f"  {label or 'кадр'}: попытка {idx}/3 ({p[:60]}…) — {err[:120]}")
            continue
    return None
