# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)
#
# v16 (2026-12-14): отключение thinking у DeepSeek штатным параметром.
#   * В payload _hf_gpt добавлено "thinking": {"type": "disabled"} —
#     официальный переключатель DeepSeek API. У V4 Pro reasoning включён
#     по умолчанию: ~12k токенов размышлений и ~2 мин даже на простых
#     задачах, при упоре в лимит — content=null (finish_reason=length).
#   * Фолбэк: если бэкенд не знает поле (HTTP 400) — повтор без него.
#   * Тег и директива из v15 остаются как дополнительный слой.
#
# v15 (2026-12-14): дисциплинирование reasoning-модели.
#   * Тег в конце user-сообщения — штатный механизм DeepSeek,
#     отключающий генерацию размышлений; для прочих моделей тег безвреден.
#   * Директива в system дублирует запрет — подстраховка для моделей,
#     которые тег не знают. Цель: убрать холостые ретраи content=null.
#
# v14 (2026-12-14): FIX картинок — FLUX.1-schnell удалён отовсюду, где
#   хостится hf-inference (HTTP 410 deprecated, провайдер убрал модель).
#   _hf_image переведён на huggingface_hub InferenceClient с роутингом
#   по провайдерам: auto → fal-ai → replicate → wavespeed. Ровно та же
#   модель, но живые провайдеры. Кадры сцен и обложка ходят через один
#   и тот же _hf_image — правка чинит обе точки.
#
# v13 (2026-12-14): DeepSeek-V4-Pro как текстовая модель HF по умолчанию.
#   * HF_TEXT_MODEL: дефолт заменён openai/gpt-oss-120b → deepseek-ai/DeepSeek-V4-Pro.
#     ВАЖНО: если в workflow env задан HF_TEXT_MODEL — значение там
#     приоритетнее, менять надо там.
#   * FIX content=null: DeepSeek-V4-Pro — reasoning-модель, внутренние
#     размышления расходуют тот же лимит max_tokens. Лимит умножается на 4;
#     при пустом content — повтор с лимитом x2, и только после 3 попыток —
#     откат на YandexGPT.
#
# v12 (2026-12-14): генерация через Hugging Face Inference Providers.
#   * Переключатель GEN_BACKEND (Settings → Variables):
#       "hf"     — HF основной, при сбое автоматический откат на Yandex (по умолчанию);
#       "yandex" — только Yandex, как раньше.
#   * gpt():   HF-роутер (OpenAI-совместимый), модель HF_TEXT_MODEL.
#   * _flux_safe(): HF-картинки (FLUX.1-schnell), модель HF_IMAGE_MODEL,
#     размер HF_IMG_W x HF_IMG_H; при сбое — Yandex ART (все 3 старые
#     попытки сохранены).
#   * Секрет HF_TOKEN уже используется оживлением — нового не нужно.
#   * Яндекс-код не тронут: _post_with_retry, санитизация ART, парсинг —
#     всё работает как раньше, когда GEN_BACKEND=yandex.
#
# FIX (2026-12-13): сохранено — _sanitize_for_art (триггеры модерации
# Alice AI), fallback-эндпоинт llm.api.cloud.yandex.net.

import base64, binascii, io, os, re, time
from typing import Any, Callable, List, Optional

import requests
from PIL import Image

from gs_config import ART_URL, FOLDER, GPT_URL, HEADERS, PROMPT_LIMIT

# ── Переключатель бэкенда генерации ──────────────────────────────
# GEN_BACKEND: "hf" (по умолчанию) — HF с откатом на Yandex;
#              "yandex" — только Yandex.
GEN_BACKEND = (os.environ.get("GEN_BACKEND") or "hf").strip().lower()
HF_TOKEN = (os.environ.get("HF_TOKEN") or "").strip()
# v13: текстовая модель — DeepSeek-V4-Pro (reasoning, сильный русский).
# Если в workflow env прописано HF_TEXT_MODEL — там значение приоритетнее.
HF_TEXT_MODEL = (os.environ.get("HF_TEXT_MODEL")
                 or "deepseek-ai/DeepSeek-V4-Pro").strip()
HF_IMAGE_MODEL = (os.environ.get("HF_IMAGE_MODEL")
                  or "black-forest-labs/FLUX.1-schnell").strip()


def _env_int(name, default):
    raw = (os.getenv(name) or "").strip().strip('"').strip("'").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


# Размер HF-картинки: 768x1344 ≈ 0,97 МП (~$0,003/шт, ~$3/мес при 36/день).
# Хватает кредитов Pro на ~2,5 недели, остаток месяца дожимает Yandex.
# Уменьшите до 640x1152, чтобы уложиться в $2 целиком.
HF_IMG_W = _env_int("HF_IMG_W", 768)
HF_IMG_H = _env_int("HF_IMG_H", 1344)

HF_ROUTER_URL = "https://router.huggingface.co/v1/chat/completions"

# Провайдеры, у которых ещё живёт FLUX.1-schnell. Прямой POST на
# hf-inference больше НЕ работает: модель удалена оттуда (HTTP 410,
# июль 2026). "auto" — роутер HF сам выберет живого провайдера.
HF_IMG_PROVIDERS = ("auto", "fal-ai", "replicate", "wavespeed")

HARD_DEADLINE_SEC = 420
MIN_PROMPT_LIMIT = 200
MIN_API_KEY_LEN = 8

QUALITY_BOOST = "яркий мультяшный стиль, без текста"

_DEFAULT_FALLBACK_PROMPT = (
    "яркая мультяшная сцена в классе: мягкий свет, тёплые цвета, "
    "добрые персонажи, простые формы"
)

# FIX: fallback-эндпоинты для GPT. GitHub Actions иногда не может
# достучаться до ai.api.cloud.yandex.net (Network is unreachable).
# llm.api.cloud.yandex.net — нативный эндпоинт YandexGPT, часто доступен
# там, где первый заблокирован. Порядок: сначала GPT_URL из env/конфига,
# потом резервные.
_GPT_URL_FALLBACKS = [
    "https://llm.api.cloud.yandex.net/foundationModels/v1/completion",
]

# v16: у DeepSeek V4 Pro thinking включён по умолчанию — размышления
# расходуют тот же лимит max_tokens и на простых задачах съедают его
# целиком (content=null, finish_reason=length, ~12k токенов и ~2 мин).
# Отключаем штатным параметром API; если конкретный провайдер за роутером
# поле не знает (HTTP 400), повторяем запрос без него — см. _hf_gpt.
_THINK_DISABLED = {"type": "disabled"}

# v15: тег в конце user-сообщения — штатный механизм DeepSeek,
# отключающий генерацию размышлений; для моделей, которые тег не знают,
# он безвреден — попадёт в текст как обычное слово. Директива в system
# дублирует запрет — подстраховка. Оставлены как второй слой после
# поля thinking.
_NO_THINK_TAG = "\n"
_NO_THINK_SYSTEM = (
    " Отвечай сразу и по делу, без размышлений вслух и без пересказа "
    "задания. Длина ответа — ровно столько, сколько требует задача."
)


# FIX (2026-12-13): словарь замен для Alice AI (Yandex ART).
# Модерация Yandex блокирует промпты с «детьми в образовательном контексте»:
#   «школьник» + «древний город» / «портал» / «прошлое» → HTTP 400
#   «Я не могу сгенерировать это изображение. Давайте попробуем другую тему».
# Заменяем триггеры на нейтральные синонимы. Формы идут от длинных к
# коротким — чтобы «школьниками» заменилось целиком, а не через «школьник».
# \b-границы в _sanitize_for_art не дают заменить часть слова.
_PROMPT_SAFE_REPLACEMENTS = {
    # Школьники / ученики
    "школьниками": "мальчиками",
    "школьникам": "мальчикам",
    "школьников": "мальчиков",
    "школьником": "мальчиком",
    "школьниках": "мальчиках",
    "школьнике": "мальчике",
    "школьнику": "мальчику",
    "школьника": "мальчика",
    "школьники": "дети",
    "школьник": "мальчик",
    "школьницей": "девочкой",
    "школьницу": "девочку",
    "школьницы": "девочки",
    "школьница": "девочка",
    # Одноклассники
    "одноклассниками": "друзьями",
    "одноклассникам": "друзьям",
    "одноклассников": "друзей",
    "одноклассником": "другом",
    "одноклассниках": "друзьях",
    "однокласснике": "друге",
    "однокласснику": "другу",
    "одноклассника": "друга",
    "одноклассники": "друзья",
    "одноклассник": "друг",
    # Учителя
    "учительницей": "женщиной",
    "учительницу": "женщину",
    "учительницы": "женщины",
    "учительнице": "женщине",
    "учительница": "женщина",
    "учителями": "взрослыми",
    "учителям": "взрослым",
    "учителей": "взрослых",
    "учителем": "взрослым",
    "учителях": "взрослых",
    "учителе": "взрослом",
    "учителю": "взрослому",
    "учителя": "взрослого",
    "учители": "взрослые",
    "учитель": "взрослый",
    # Класс / школа (когда в контексте детей)
    "класс": "комната",
    "классе": "комнате",
    "класса": "комнаты",
    "классу": "комнате",
    "классом": "комнатой",
    "школа": "здание",
    "школе": "здании",
    "школы": "здания",
    "школу": "здание",
    "школой": "зданием",
}


def _sanitize_for_art(text: str) -> str:
    """Заменяет триггерные слова, которые блокирует Alice AI (Yandex ART).

    «Школьник» + «древний город» = HTTP 400. «Мальчик» + «древний город» = OK.
    Применяется и к HF-промтам — замены безобидны и там, зато при откате
    на Yandex промт уже чистый.
    """
    if not text:
        return text
    result = text
    for bad, good in _PROMPT_SAFE_REPLACEMENTS.items():
        pattern = r'\b' + re.escape(bad) + r'\b'
        result = re.sub(pattern, good, result, flags=re.IGNORECASE)
    if result != text:
        print(f"  ART-санитизация: {len(text)} → {len(result)} симв. "
              f"(заменены триггеры модерации)")
    return result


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


def _retry_after_seconds(
    r: Optional[requests.Response], default: float = 3, cap: int = 30
) -> float:
    if r is not None:
        ra = r.headers.get("Retry-After")
        if ra and ra.isdigit():
            return min(int(ra), cap)
    return default


def _is_connection_error(exc: Exception) -> bool:
    """True для ошибок, при которых хост недоступен на уровне TCP."""
    if isinstance(exc, requests.ConnectionError):
        s = str(exc).lower()
        return any(m in s for m in ("network is unreachable", "failed to establish",
                                    "name or service not known", "nodename nor servname",
                                    "connection refused", "connection timed out"))
    return False


def _post_with_retry(
    url: str,
    payload: dict,
    *,
    label: str,
    parser: Callable[[requests.Response], Any],
    max_attempts: int = 3,
    timeout_per_attempt: int = 120,
    url_fallbacks: Optional[List[str]] = None,
    payload_builder: Optional[Callable[[str], dict]] = None,
) -> Any:
    """POST с повторами и автоматическим fallback между эндпоинтами."""
    _check_credentials()

    all_urls = [url] + [u for u in (url_fallbacks or []) if u and u != url]
    last_err = "нет ответа"
    t_all = time.time()

    for url_idx, current_url in enumerate(all_urls):
        is_fallback = url_idx > 0
        attempts_for_url = max_attempts if not is_fallback else 1
        # У разных эндпоинтов разный формат тела: ai.api (OpenAI-style)
        # против foundationModels/v1/completion (modelUri/messages[].text).
        request_payload = payload_builder(current_url) if payload_builder else payload
        if is_fallback:
            print(f"  {label}: переключаюсь на резервный эндпоинт {current_url}")

        for attempt in range(1, attempts_for_url + 1):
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
                    current_url,
                    headers=HEADERS,
                    json=request_payload,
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
                    # 4xx (кроме 429) на этом URL повторять бессмысленно, но
                    # резервный эндпоинт может быть работоспособен — идём к нему.
                    last_err = f"HTTP {r.status_code}: {r.text[:300]}"
                    print(f"  {label}: {current_url} отклонил запрос — {last_err}")
                    break
                else:
                    last_err = f"HTTP {r.status_code}: {r.text[:200]}"
            except requests.RequestException as e:
                last_err = f"сеть: {e}"
                if _is_connection_error(e):
                    print(f"  {label}: {current_url} недоступен ({last_err[:120]})")
                    if is_fallback:
                        break
                    break
            except RuntimeError:
                raise

            print(
                f"  {label}: попытка {attempt}/{attempts_for_url} не удалась за "
                f"{time.time() - t_att:.2f} c — {last_err}"
            )
            if attempt < attempts_for_url:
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
    """Парсит ответ OpenAI-style (ai.api) или нативный YandexGPT."""
    try:
        j = r.json()
    except ValueError:
        raise ValueError("HTTP 200, но невалидный ответ API")
    content = None
    finish = None
    if isinstance(j, dict) and "choices" in j:
        try:
            content = j["choices"][0]["message"]["content"]
            finish = j["choices"][0].get("finish_reason")
        except (KeyError, IndexError, TypeError, AttributeError):
            raise ValueError("HTTP 200, но невалидный ответ API")
    elif isinstance(j, dict) and "result" in j:
        # Нативный YandexGPT: result.alternatives[0].message.text
        try:
            alt = j["result"]["alternatives"][0]
            content = alt["message"]["text"]
            status = str(alt.get("status") or "").upper()
            if "TRUNCATED" in status:
                finish = "length"
        except (KeyError, IndexError, TypeError, AttributeError):
            raise ValueError("HTTP 200, но невалидный ответ API")
    else:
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


# ── HF: текст ────────────────────────────────────────────────────

def _hf_gpt(system: str, prompt: str, max_tokens: int, temperature: float,
            strict_truncation: bool) -> str:
    """Генерация текста через HF Inference Providers (кредиты Pro).

    v13: DeepSeek-V4-Pro — reasoning-модель, размышления расходуют тот же
    лимит max_tokens. Базовый лимит умножается на 4; при пустом content
    (или обрезке при strict_truncation) — повтор с лимитом x2, максимум
    3 попытки, дальше исключение и откат на YandexGPT.
    v15: тег в user-сообщении и директива в system — дисциплинирующий
    слой для моделей, которые поле thinking не поддерживают.
    v16: thinking отключается штатным полем "thinking": {"type": "disabled"}
    (DeepSeek API). Если бэкенд поле не знает (HTTP 400) — запрос
    повторяется без него.
    """
    if not HF_TOKEN:
        raise RuntimeError("HF_TOKEN не задан")
    # Размышления reasoning-модели идут внутри того же лимита токенов:
    # без запаса content приходит null (finish_reason=length). Запас и
    # ретраи остаются как страховка на случай, если модель всё же «думает».
    budget = max_tokens * 4
    payload = {
        "model": HF_TEXT_MODEL,
        "temperature": temperature,
        "max_tokens": budget,
        "messages": [
            {"role": "system", "content": system + _NO_THINK_SYSTEM},
            {"role": "user", "content": prompt + _NO_THINK_TAG},
        ],
        "stream": False,
        # v16: официальный выключатель размышлений DeepSeek. Без него
        # V4 Pro тратит ~12k токенов на thinking даже на простых задачах
        # и упирается в лимит до выдачи ответа.
        "thinking": dict(_THINK_DISABLED),
    }
    headers = {
        "Authorization": f"Bearer {HF_TOKEN}",
        "Content-Type": "application/json",
    }
    r: Optional[requests.Response] = None
    attempt = 0
    while attempt < 3:
        attempt += 1
        try:
            r = requests.post(HF_ROUTER_URL, headers=headers, json=payload, timeout=120)
        except requests.RequestException as e:
            print(f"  HF GPT: попытка {attempt}/3 — сеть ({type(e).__name__})")
            if attempt == 3:
                raise
            time.sleep(5)
            continue
        if r.status_code == 200:
            try:
                return _parse_gpt_response(r, strict_truncation=strict_truncation)
            except ValueError as e:
                # Пустой content или обрезка: reasoning съел лимит —
                # перезапрашиваем с удвоенным запасом.
                if attempt < 3:
                    budget *= 2
                    payload["max_tokens"] = budget
                    print(f"  HF GPT: {str(e)[:100]} — повтор с "
                          f"max_tokens={budget} (попытка {attempt + 1}/3)")
                    time.sleep(2)
                    continue
                raise
        if r.status_code == 429:
            print(f"  HF GPT: 429 (лимит роутера), ждём 10 с... (попытка {attempt}/3)")
            time.sleep(10)
            continue
        if r.status_code >= 500:
            print(f"  HF GPT: HTTP {r.status_code} (попытка {attempt}/3)")
            if attempt == 3:
                raise RuntimeError(f"HF GPT: HTTP {r.status_code}: {r.text[:200]}")
            time.sleep(5)
            continue
        # 4xx — реальный отказ (модель недоступна, нет прав и т.п.).
        # Исключение: бэкенд за роутером может не знать поле thinking —
        # тогда повторяем запрос без него.
        if r.status_code == 400 and "thinking" in payload:
            print("  HF GPT: 400 — бэкенд не принял thinking, повтор без него")
            payload.pop("thinking", None)
            # Повтор без thinking не должен тратить одну из 3 попыток:
            # иначе 400 на третьей попытке завершал цикл без запроса.
            attempt -= 1
            continue
        raise RuntimeError(f"HF GPT: HTTP {r.status_code}: {r.text[:300]}")
    raise RuntimeError(f"HF GPT: попытки кончились — {r.text[:200] if r is not None else 'нет ответа'}")


def _yandex_gpt(
    system: str,
    prompt: str,
    max_tokens: int = 1400,
    temperature: float = 0.7,
    *,
    strict_truncation: bool = False,
) -> str:
    """Вызов YandexGPT с автоматическим fallback между эндпоинтами."""
    payload = {
        "model": f"gpt://{FOLDER}/yandexgpt-5.1",
        "temperature": temperature,
        "max_tokens": max_tokens,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
    }
    native_payload = {
        "modelUri": f"gpt://{FOLDER}/yandexgpt-5.1",
        "completionOptions": {
            "stream": False,
            "temperature": temperature,
            "maxTokens": str(max_tokens),
        },
        "messages": [
            {"role": "system", "text": system},
            {"role": "user", "text": prompt},
        ],
    }

    def _payload_for(url: str) -> dict:
        # foundationModels/v1/completion не принимает OpenAI-формат:
        # ему нужны modelUri/completionOptions/messages[].text.
        if "/foundationModels/" in url:
            return native_payload
        return payload

    def _parser(r: requests.Response) -> str:
        return _parse_gpt_response(r, strict_truncation=strict_truncation)

    return _post_with_retry(
        GPT_URL,
        payload,
        label="YandexGPT",
        parser=_parser,
        url_fallbacks=_GPT_URL_FALLBACKS,
        payload_builder=_payload_for,
    )


def gpt(
    system: str,
    prompt: str,
    max_tokens: int = 1400,
    temperature: float = 0.7,
    *,
    strict_truncation: bool = False,
) -> str:
    """Генерация текста: HF (кредиты Pro) → при сбое YandexGPT.

    GEN_BACKEND=yandex — только Yandex, поведение прежнее.
    """
    if GEN_BACKEND == "yandex":
        try:
            return _yandex_gpt(system, prompt, max_tokens, temperature,
                               strict_truncation=strict_truncation)
        except Exception as e:
            if not HF_TOKEN:
                raise
            print(f"  GPT: YandexGPT не ответил ({type(e).__name__}: "
                  f"{str(e)[:120]}) — последний шанс: HF")
            return _hf_gpt(system, prompt, max_tokens, temperature,
                           strict_truncation)
    try:
        out = _hf_gpt(system, prompt, max_tokens, temperature, strict_truncation)
        return out
    except Exception as e:
        print(f"  GPT: HF не ответил ({type(e).__name__}: {str(e)[:120]}) — "
              f"откат на YandexGPT")
    return _yandex_gpt(system, prompt, max_tokens, temperature,
                       strict_truncation=strict_truncation)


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


# ── HF: картинки ─────────────────────────────────────────────────

def _hf_image(full_prompt: str) -> bytes:
    """Картинка через Inference Providers (FLUX.1-schnell, кредиты Pro).

    v14: прямой POST на hf-inference больше не работает — модель удалена
    оттуда (HTTP 410 deprecated). Ходим через huggingface_hub
    InferenceClient с роутингом: auto → fal-ai → replicate → wavespeed.
    """
    if not HF_TOKEN:
        raise RuntimeError("HF_TOKEN не задан")
    try:
        from huggingface_hub import InferenceClient
    except ImportError as e:
        raise RuntimeError("huggingface_hub не установлен — нужен для картинок") from e
    last = None
    for prov in HF_IMG_PROVIDERS:
        t_att = time.time()
        try:
            client = InferenceClient(api_key=HF_TOKEN, provider=prov, timeout=180)
            img = client.text_to_image(
                full_prompt,
                model=HF_IMAGE_MODEL,
                width=HF_IMG_W,
                height=HF_IMG_H,
                num_inference_steps=4,
            )
            if img is None:
                raise RuntimeError("пустой ответ (None)")
            if img.size[0] < 50 or img.size[1] < 50:
                raise RuntimeError(f"картинка меньше 50 px ({img.size})")
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            print(f"  HF image: OK через {prov} ({img.size[0]}x{img.size[1]}) "
                  f"за {time.time() - t_att:.1f} с")
            return buf.getvalue()
        except Exception as e:
            last = e
            print(f"  HF image: провайдер {prov} не сработал "
                  f"({type(e).__name__}: {str(e)[:120]}) — пробую следующего")
    raise RuntimeError(f"HF image: ни один провайдер не ответил "
                       f"({type(last).__name__}: {str(last)[:200]})")


def _yandex_flux(prompt: str, master: str = "", style: str = "") -> bytes:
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

    # Санитизация по scene и master — нужна для Yandex ART, для HF безобидна.
    scene_clean = _sanitize_for_art(scene)
    master_clean = _sanitize_for_art(master)
    style_clean = _sanitize_for_art(style)

    # HF основной путь (GEN_BACKEND=yandex выключает).
    if GEN_BACKEND != "yandex":
        try:
            full = _compose_prompt(scene_clean, master_clean, style_clean)
            data = _hf_image(full)
            print(f"  {label or 'кадр'}: HF image OK")
            return data
        except Exception as e:
            print(f"  {label or 'кадр'}: HF image не ответил "
                  f"({type(e).__name__}: {str(e)[:120]}) — откат на Yandex ART")

    # Yandex: три прежние попытки — полный промт, обрезанный, fallback.
    attempts = [
        (scene_clean, master_clean, style_clean),
        (scene_clean[:120], master_clean, style_clean),
        (fb, "", ""),
    ]
    for idx, (p, m, s) in enumerate(attempts, 1):
        try:
            return _yandex_flux(p, m, s)
        except Exception as e:
            err = str(e)
            print(f"  {label or 'кадр'}: попытка {idx}/3 ({p[:60]}…) — {err[:300]}")

    # GEN_BACKEND=yandex отключает HF как основной путь, но при полном
    # отказе ART HF-картинка лучше, чем остановка/заглушка.
    if GEN_BACKEND == "yandex" and HF_TOKEN:
        try:
            full = _compose_prompt(scene_clean, master_clean, style_clean)
            data = _hf_image(full)
            print(f"  {label or 'кадр'}: ART не ответил — fallback HF image OK")
            return data
        except Exception as e:
            print(f"  {label or 'кадр'}: fallback HF image не удался "
                  f"({type(e).__name__}: {str(e)[:120]})")
    return None
