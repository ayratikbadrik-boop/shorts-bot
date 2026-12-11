# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)

import base64, binascii, io, time
import requests
from PIL import Image
from gs_config import ART_URL, FOLDER, GPT_URL, HEADERS, PROMPT_LIMIT

# Раньше 300 с при timeout=180 не давало третьей попытке шанса
# (3×180 = 540 > 300). 600 с оставляет запас на 3 полные попытки
# и retry-паузы.
HARD_DEADLINE_SEC = 600


def _check_credentials():
    """Ранняя валидация: 401 от API с непонятным «Api-Key » — плохой UX."""
    if not FOLDER:
        raise RuntimeError(
            "YANDEX_FOLDER_ID не задан — запросы к Yandex Cloud API не имеют смысла")
    auth = HEADERS.get("Authorization", "")
    if auth == "Api-Key " or len(auth) <= len("Api-Key ") + 4:
        raise RuntimeError(
            "YANDEX_API_KEY не задан или слишком короткий — проверь секреты")


def _retry_after_seconds(r, default=3, cap=30):
    """P1-4: уважаем Retry-After, если он есть в ответе API."""
    if r is not None:
        ra = r.headers.get("Retry-After")
        if ra and ra.isdigit():
            return min(int(ra), cap)
    return default


def gpt(system, prompt, max_tokens=1400, temperature=0.7):
    _check_credentials()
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


# Сокращён с ~113 до ~33 символов: "сочные цвета / освещение / детализация"
# уже приходят из STYLES в style, а "без текста" — ключевая инструкция,
# которую оставляем. Освободившиеся 80 символов уходят сцене.
QUALITY_BOOST = "яркий мультяшный стиль, без текста"


def _compose_prompt(scene_prompt, master, style):
    """Собирает промт под PROMPT_LIMIT с приоритетом scene > master > style > quality.

    Сцена — самое важное (что рисуем), получает минимум половину бюджета.
    Master (внешность героя) — якорь согласованности кадров, сохраняется
    следующим. Style и quality — хвост, режется первым: style частично
    дублирует описание сцены от LLM, а quality сокращён заранее.
    """
    scene = (scene_prompt or "").strip().rstrip(", ")
    master = (master or "").strip().rstrip(", ")
    style = (style or "").strip().rstrip(", ")
    quality = QUALITY_BOOST.strip().rstrip(", ")

    limit = max(200, PROMPT_LIMIT)
    sep = 2  # ", " между частями

    # Минимальные слоты под хвост — чтобы сцена не съела всё.
    min_master = 50 if master else 0
    min_style = 30 if style else 0
    min_quality = 25 if quality else 0
    reserve_tail = min_master + min_style + min_quality + 3 * sep

    parts = []
    used = 0

    def push(chunk, reserve=0, floor=0):
        nonlocal used
        if not chunk:
            return
        s = sep if parts else 0
        room = limit - used - s - reserve
        if room < floor:
            return
        piece = chunk if len(chunk) <= room else chunk[:room].rstrip(", ")
        if piece:
            parts.append(piece)
            used += s + len(piece)

    scene_cap = max(160, limit - reserve_tail)
    push(scene[:scene_cap].rstrip(", ") if scene else "")
    push(master, reserve=min_style + min_quality, floor=20)
    push(style, reserve=min_quality, floor=20)
    push(quality, floor=15)

    return ", ".join(parts)[:limit].rstrip(", ")


def flux(prompt, master="", style=""):
    _check_credentials()
    limit = max(200, PROMPT_LIMIT)
    full = _compose_prompt(prompt, master, style)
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
                                  f"(промт {len(full)}/{limit} симв.)")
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
    """Три стратегии на один кадр. Master (внешность героя) сохраняем
    во ВСЕХ — иначе при fallback кадры перестают быть про одного персонажа,
    и картинка «уезжает» в случайную тему. Раньше 2-я и 3-я попытки шли
    с master="" — это была вторая причина «разных тем» в видео."""
    scene = (prompt or "").strip()
    attempts = [
        (scene, master),                                          # полный
        (scene[:120], master),                                    # сцена короче
        ("яркая мультяшная сцена для детского видео", master),    # generic + master
    ]
    for idx, (p, m) in enumerate(attempts, 1):
        try:
            return flux(p, m, style)
        except Exception as e:
            err = str(e)
            print(f"  {label or 'кадр'}: попытка {idx}/3 ({p[:60]}…) — {err[:120]}")
            continue
    return None
