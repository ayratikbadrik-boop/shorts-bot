# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)

import base64, binascii, io, time
from typing import Any, Callable, List, Optional

import requests
from PIL import Image

from gs_config import ART_URL, FOLDER, GPT_URL, HEADERS, PROMPT_LIMIT

HARD_DEADLINE_SEC = 420
MIN_PROMPT_LIMIT = 200
MIN_API_KEY_LEN = 8

QUALITY_BOOST = "яркий мультяшный стиль, без текста"

_DEFAULT_FALLBACK_PROMPT = (
    "яркая мультяшная сцена в классе: мягкий свет, тёплые цвета, "
    "добрые персонажи, простые формы"
)


def _check_credentials() -> None:
    if not FOLDER:
        raise RuntimeError(
            "YANDEX_FOLDER_ID не задан — запросы к Yandex Cloud API не имеют смысла"
        )
    auth = HEADERS.get("Authorization") or HEADERS.get("authorization") or ""
    if not auth.startswith("Api-Key "):
        raise RuntimeError(
            "YANDEX_API_KEY не задан — в HEADERS нет 'Authorization: Api-Key ...'"
        )
    key = auth[len("Api-Key "):].strip()
    if len(key) < MIN_API_KEY_LEN:
        raise RuntimeError(
            f"YANDEX_API_KEY слишком короткий ({len(key)} симв.) — проверь секреты"
        )


def _retry_after_seconds(
    r: Optional[requests.Response], default: float = 3, cap: int = 30
) -> float:
    if r is not None:
        ra = r.headers.get("Retry-After")
        if ra and ra.isdigit():
            return min(int(ra), cap)
    return default


def _post_with_retry(
    url: str,
    payload: dict,
    *,
    label: str,
    parser: Callable[[requests.Response], Any],
    max_attempts: int = 3,
    timeout_per_attempt: int = 120,
) -> Any:
    _check_credentials()
    last_err = "нет ответа"
    t_all = time.time()

    for attempt in range(1, max_attempts + 1):
        remaining = HARD_DEADLINE_SEC - (time.time() - t_all)
        if remaining <= 0:
            raise RuntimeError(
                f"{label}: общий дедлайн {HARD_DEADLINE_SEC} с истёк за "
                f"{time.time() - t_all:.0f} с. Причина: {last_err}"
            )

        t_att = time.time()
        r: Optional[requests.Response] = None
        try:
            r = requests.post(
                url,
                headers=HEADERS,
                json=payload,
                timeout=min(timeout_per_attempt, remaining),
            )
            if r.status_code == 200:
                try:
                    result = parser(r)
                except ValueError as e:
                    last_err = str(e) or "HTTP 200, но невалидный ответ API"
                else:
                    print(
                        f"  {label}: OK за {time.time() - t_att:.2f} c "
                        f"(суммарно {time.time() - t_all:.2f} c)"
                    )
                    return result
            elif 400 <= r.status_code < 500 and r.status_code != 429:
                raise RuntimeError(f"{label} HTTP {r.status_code}: {r.text[:300]}")
            else:
                last_err = f"HTTP {r.status_code}: {r.text[:200]}"
        except requests.RequestException as e:
            last_err = f"сеть: {e}"

        print(
            f"  {label}: попытка {attempt}/{max_attempts} не удалась за "
            f"{time.time() - t_att:.2f} c — {last_err}"
        )
        if attempt < max_attempts:
            remaining = HARD_DEADLINE_SEC - (time.time() - t_all)
            if remaining <= 0:
                break
            wait = min(_retry_after_seconds(r, default=3), remaining)
            print(f"  ждём {wait:.1f} c...")
            time.sleep(wait)

    raise RuntimeError(
        f"{label}: попытки кончились за {time.time() - t_all:.2f} c. "
        f"Причина: {last_err}"
    )


def _parse_gpt_response(
    r: requests.Response, strict_truncation: bool = False
) -> str:
    """FIX: `finish_reason=length` теперь может валить попытку.

    Старое поведение (strict_truncation=False) — warning и возврат
    усечённого текста. Это правильно для free-text (заголовки, описания),
    но если вызывающий парсит JSON — усечённый JSON даст непонятную
    ошибку глубоко в caller'е. `strict_truncation=True` превращает
    усечение в ValueError → _post_with_retry сделает retry (может помочь,
    если причина — случайный «дополнительный» токен).
    """
    try:
        j = r.json()
        content = j["choices"][0]["message"]["content"]
        finish = j["choices"][0].get("finish_reason")
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        raise ValueError("HTTP 200, но невалидный ответ API")
    if content is None:
        raise ValueError("пришёл пустой ответ (content=null)")
    if not isinstance(content, str):
        raise ValueError(f"неожиданный тип content: {type(content).__name__}")
    if not content.strip():
        raise ValueError("пришёл пустой ответ")
    if finish == "length":
        msg = f"ответ обрезан по лимиту токенов (finish_reason=length, {len(content)} симв.)"
        if strict_truncation:
            raise ValueError(msg)
        print(f"  ВНИМАНИЕ: {msg}")
    return content


def gpt(
    system: str,
    prompt: str,
    max_tokens: int = 1400,
    temperature: float = 0.7,
    *,
    strict_truncation: bool = False,
) -> str:
    """Вызов YandexGPT.

    ``strict_truncation=True`` — усечённый ответ считается ошибкой и
    ретраится. Включайте, если результат парсится как JSON.
    """
    payload = {
        "model": f"gpt://{FOLDER}/yandexgpt-5.1",
        "temperature": temperature,
        "max_tokens": max_tokens,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
    }

    def _parser(r: requests.Response) -> str:
        return _parse_gpt_response(r, strict_truncation=strict_truncation)

    return _post_with_retry(GPT_URL, payload, label="YandexGPT", parser=_parser)


def _compose_prompt(scene_prompt: str, master: str, style: str) -> str:
    scene = (scene_prompt or "").strip().rstrip(", ")
    master = (master or "").strip().rstrip(", ")
    style = (style or "").strip().rstrip(", ")
    quality = QUALITY_BOOST.strip().rstrip(", ")

    limit = max(MIN_PROMPT_LIMIT, PROMPT_LIMIT)
    sep = 2

    min_master = 50 if master else 0
    min_style = 30 if style else 0
    min_quality = 25 if quality else 0
    reserve_tail = min_master + min_style + min_quality + 3 * sep

    parts: List[str] = []
    used = 0

    def push(chunk: str, reserve: int = 0, floor: int = 0) -> bool:
        nonlocal used
        if not chunk:
            return False
        s = sep if parts else 0
        room = limit - used - s - reserve
        if room < floor:
            return False
        piece = chunk if len(chunk) <= room else chunk[:room].rstrip(", ")
        if piece:
            parts.append(piece)
            used += s + len(piece)
            return True
        return False

    scene_cap = max(160, limit - reserve_tail)
    push(scene[:scene_cap].rstrip(", ") if scene else "")
    pushed_master = push(master, reserve=min_style + min_quality, floor=20)
    pushed_style = push(style, reserve=min_quality, floor=20)
    push(quality, floor=15)

    if master and not pushed_master:
        print("  промт: master не влез, сцена заняла весь бюджет")
    if style and not pushed_style:
        print("  промт: style не влез, сцена+master заняли весь бюджет")

    return ", ".join(parts)[:limit].rstrip(", ")


def flux(prompt: str, master: str = "", style: str = "") -> bytes:
    full = _compose_prompt(prompt, master, style)
    limit = max(MIN_PROMPT_LIMIT, PROMPT_LIMIT)

    def _parse(r: requests.Response) -> bytes:
        try:
            raw = r.json()
            data = base64.b64decode(raw["data"][0]["b64_json"])
        except (ValueError, KeyError, IndexError, TypeError, binascii.Error):
            raise ValueError("HTTP 200, но невалидный ответ API")
        try:
            img = Image.open(io.BytesIO(data))
            img.load()
        except Exception:
            raise ValueError("HTTP 200, но это не изображение")
        if img.size[0] < 50 or img.size[1] < 50:
            raise ValueError("пришла картинка меньше 50 px")
        print(f"  промт {len(full)}/{limit} симв.")
        return data

    return _post_with_retry(
        ART_URL,
        {"model": f"art://{FOLDER}/aliceai-image-art-3.0", "prompt": full},
        label="Alice AI ART",
        parser=_parse,
    )


def _flux_safe(
    prompt: str,
    master: str = "",
    style: str = "",
    label: str = "",
    fallback_prompt: Optional[str] = None,
) -> Optional[bytes]:
    scene = (prompt or "").strip()
    fb = fallback_prompt or _DEFAULT_FALLBACK_PROMPT
    attempts = [
        (scene, master, style),
        (scene[:120], master, style),
        (fb, "", ""),
    ]
    for idx, (p, m, s) in enumerate(attempts, 1):
        try:
            return flux(p, m, s)
        except Exception as e:
            err = str(e)
            print(f"  {label or 'кадр'}: попытка {idx}/3 ({p[:60]}…) — {err[:300]}")
    return None
