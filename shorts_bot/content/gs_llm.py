# -*- coding: utf-8 -*-
# Текстовый LLM-слой проекта generate_short: HF Inference Providers
# (OpenAI-совместимый роутер) с автоматическим откатом на YandexGPT.
#
# v13 (2026-12-14): DeepSeek-V4-Pro как текстовая модель HF по умолчанию.
#   ВАЖНО: если в workflow env задан HF_TEXT_MODEL — значение там
#   приоритетнее, менять надо там.
# v15 (2026-12-14): дисциплинирование reasoning-модели: тег в конце
#   user-сообщения и директива в system как второй слой.
# v16 (2026-12-14): отключение thinking у DeepSeek штатным параметром
#   "thinking": {"type": "disabled"}; при HTTP 400 — повтор без него.
#
# Перенесено из gs_api.py; имена для импорта сохранены (gpt, _hf_gpt,
# _yandex_gpt, _parse_gpt_response).

import re
import time
from typing import Any, Optional

import requests

from shorts_bot.infra.gs_config import FOLDER, GPT_URL
from shorts_bot.infra.gs_http import (
    HARD_DEADLINE_SEC,
    check_yandex_credentials,
    post_with_retry,
)
from shorts_bot.infra.gs_redact import redact
from shorts_bot.infra.gs_settings import get_raw, get_secret

# ── Переключатель бэкенда генерации ──────────────────────────────
# GEN_BACKEND: "hf" (по умолчанию) — HF с откатом на Yandex;
#              "yandex" — только Yandex.
GEN_BACKEND = (get_raw("GEN_BACKEND") or "hf").strip().lower()
HF_TOKEN = get_secret("HF_TOKEN")
# v13: текстовая модель — DeepSeek-V4-Pro (reasoning, сильный русский).
HF_TEXT_MODEL = (get_raw("HF_TEXT_MODEL")
                 or "deepseek-ai/DeepSeek-V4-Pro").strip()
HF_ROUTER_URL = "https://router.huggingface.co/v1/chat/completions"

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


# ── Парсинг ответа ───────────────────────────────────────────────

def parse_gpt_response(
    r: requests.Response, strict_truncation: bool = False
) -> str:
    """Парсит ответ OpenAI-style (ai.api) или нативный YandexGPT."""
    try:
        j = r.json()
    except ValueError:
        raise ValueError("HTTP 200, но невалидный ответ API") from None
    content = None
    finish = None
    if isinstance(j, dict) and "choices" in j:
        try:
            content = j["choices"][0]["message"]["content"]
            finish = j["choices"][0].get("finish_reason")
        except (KeyError, IndexError, TypeError, AttributeError):
            raise ValueError("HTTP 200, но невалидный ответ API") from None
    elif isinstance(j, dict) and "result" in j:
        # Нативный YandexGPT: result.alternatives[0].message.text
        try:
            alt = j["result"]["alternatives"][0]
            content = alt["message"]["text"]
            status = str(alt.get("status") or "").upper()
            if "TRUNCATED" in status:
                finish = "length"
        except (KeyError, IndexError, TypeError, AttributeError):
            raise ValueError("HTTP 200, но невалидный ответ API") from None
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


_parse_gpt_response = parse_gpt_response


# ── HF: текст ────────────────────────────────────────────────────

def _retry_wait(delay: float, deadline_ts: Optional[float]) -> bool:
    """Пауза перед повтором с учётом абсолютного дедлайна.

    Без deadline_ts — прежний time.sleep(delay), всегда True.
    С дедлайном: если до него осталось <= delay, пауза только вышла бы
    за лимит — возвращаем False (повтор начинать нельзя).
    """
    if deadline_ts is None:
        time.sleep(delay)
        return True
    left = deadline_ts - time.time()
    if left <= delay:
        return False
    time.sleep(delay)
    return True


def _hf_gpt(system: str, prompt: str, max_tokens: int, temperature: float,
            strict_truncation: bool,
            *, deadline_ts: Optional[float] = None) -> str:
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
    deadline_ts (опционально, epoch-секунды): не начинаем попытку/паузу
    за пределами абсолютного дедлайна пайплайна, таймаут запроса
    ограничен остатком (не больше 120 с).
    """
    if not HF_TOKEN:
        raise RuntimeError("HF_TOKEN не задан")
    if deadline_ts is not None and time.time() >= deadline_ts:
        raise RuntimeError("HF GPT: дедлайн пайплайна истёк — запрос не отправляю")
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
        timeout: float = 120
        if deadline_ts is not None:
            left = deadline_ts - time.time()
            if left <= 0:
                raise RuntimeError(
                    "HF GPT: дедлайн пайплайна истёк — новые попытки не начинаю")
            timeout = min(120, max(1.0, left))
        try:
            r = requests.post(HF_ROUTER_URL, headers=headers, json=payload, timeout=timeout)
        except requests.RequestException as e:
            print(f"  HF GPT: попытка {attempt}/3 — сеть ({type(e).__name__})")
            if attempt == 3:
                raise
            if not _retry_wait(5, deadline_ts):
                raise RuntimeError(
                    "HF GPT: дедлайн пайплайна истёк — повтор после сетевой ошибки отменён") from e
            continue
        if r.status_code == 200:
            try:
                return parse_gpt_response(r, strict_truncation=strict_truncation)
            except ValueError as e:
                # Пустой content или обрезка: reasoning съел лимит —
                # перезапрашиваем с удвоенным запасом.
                if attempt < 3:
                    if not _retry_wait(2, deadline_ts):
                        raise
                    budget *= 2
                    payload["max_tokens"] = budget
                    print(f"  HF GPT: {redact(str(e))[:100]} — повтор с "
                          f"max_tokens={budget} (попытка {attempt + 1}/3)")
                    continue
                raise
        if r.status_code == 429:
            print(f"  HF GPT: 429 (лимит роутера), ждём 10 с... (попытка {attempt}/3)")
            if attempt == 3:
                raise RuntimeError(
                    f"HF GPT: HTTP 429 после 3 попыток: {redact(r.text[:200])}"
                )
            if not _retry_wait(10, deadline_ts):
                raise RuntimeError(
                    "HF GPT: дедлайн пайплайна истёк — повтор после 429 отменён")
            continue
        if r.status_code >= 500:
            print(f"  HF GPT: HTTP {r.status_code} (попытка {attempt}/3)")
            if attempt == 3:
                raise RuntimeError(f"HF GPT: HTTP {r.status_code}: {redact(r.text[:200])}")
            if not _retry_wait(5, deadline_ts):
                raise RuntimeError(
                    "HF GPT: дедлайн пайплайна истёк — повтор после HTTP "
                    f"{r.status_code} отменён")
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
        raise RuntimeError(f"HF GPT: HTTP {r.status_code}: {redact(r.text[:300])}")
    raise RuntimeError(f"HF GPT: попытки кончились — {redact(r.text[:200]) if r is not None else 'нет ответа'}")


def _yandex_gpt(
    system: str,
    prompt: str,
    max_tokens: int = 1400,
    temperature: float = 0.7,
    *,
    strict_truncation: bool = False,
    deadline_ts: Optional[float] = None,
) -> str:
    """Вызов YandexGPT с автоматическим fallback между эндпоинтами.

    deadline_ts (опционально): общий дедлайн post_with_retry ограничен
    остатком до абсолютного дедлайна пайплайна (не больше HARD_DEADLINE_SEC).
    """
    deadline_sec: float = HARD_DEADLINE_SEC
    if deadline_ts is not None:
        left = deadline_ts - time.time()
        if left <= 0:
            raise RuntimeError(
                "YandexGPT: дедлайн пайплайна истёк — запрос не отправляю")
        deadline_sec = min(HARD_DEADLINE_SEC, max(1.0, left))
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
        return parse_gpt_response(r, strict_truncation=strict_truncation)

    return post_with_retry(
        GPT_URL,
        payload,
        label="YandexGPT",
        parser=_parser,
        preflight=check_yandex_credentials,
        deadline_sec=deadline_sec,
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
    deadline_ts: Optional[float] = None,
) -> str:
    """Генерация текста: HF (кредиты Pro) → при сбое YandexGPT.

    GEN_BACKEND=yandex — только Yandex, поведение прежнее.
    deadline_ts (опционально): абсолютный epoch-дедлайн пайплайна — не
    начинаем запрос/fallback после него, таймауты ограничены остатком.
    """
    if deadline_ts is not None and time.time() >= deadline_ts:
        raise RuntimeError("GPT: дедлайн пайплайна истёк — запрос не отправляю")

    def _call_hf():
        # При deadline_ts=None — ровно прежние аргументы (моки/тесты).
        if deadline_ts is None:
            return _hf_gpt(system, prompt, max_tokens, temperature, strict_truncation)
        return _hf_gpt(system, prompt, max_tokens, temperature, strict_truncation,
                       deadline_ts=deadline_ts)

    def _call_yandex():
        if deadline_ts is None:
            return _yandex_gpt(system, prompt, max_tokens, temperature,
                               strict_truncation=strict_truncation)
        return _yandex_gpt(system, prompt, max_tokens, temperature,
                           strict_truncation=strict_truncation,
                           deadline_ts=deadline_ts)

    if GEN_BACKEND == "yandex":
        try:
            return _call_yandex()
        except Exception as e:
            if not HF_TOKEN:
                raise
            if deadline_ts is not None and time.time() >= deadline_ts:
                raise RuntimeError(
                    "GPT: дедлайн пайплайна истёк — HF fallback не запускаю "
                    f"(YandexGPT: {type(e).__name__}: {redact(str(e))[:120]})"
                ) from e
            print(f"  GPT: YandexGPT не ответил ({type(e).__name__}: "
                  f"{redact(str(e))[:120]}) — последний шанс: HF")
            return _call_hf()
    try:
        out = _call_hf()
        return out
    except Exception as e:
        if deadline_ts is not None and time.time() >= deadline_ts:
            raise RuntimeError(
                "GPT: дедлайн пайплайна истёк — YandexGPT fallback не запускаю "
                f"(HF: {type(e).__name__}: {redact(str(e))[:120]})"
            ) from e
        print(f"  GPT: HF не ответил ({type(e).__name__}: {redact(str(e))[:120]}) — "
              f"откат на YandexGPT")
    return _call_yandex()


# ── RU→EN переводчик промтов для HF Space (один на проект) ────────
_EN_SYSTEM_IMAGE = (
    "You translate prompts for AI image generation. Translate the Russian "
    "prompt into natural, vivid English suitable for FLUX.1. Preserve every "
    "visual detail, characters, setting, style, lighting and composition. "
    "Do not add new details. Keep it as a single comma-separated prompt. "
    "Reply with the English prompt only, no quotes, labels or explanations."
)
_EN_SYSTEM_VIDEO = (
    "You translate short animation prompts for video generation models. "
    "Translate the Russian prompt into simple English. Keep only what is "
    "written, do not add or invent anything. Answer in English only."
)
_EN_PREFIX_RE = re.compile(
    r"^(?:(?:sure|ok(?:ay)?|certainly)[,!. ]+\s*)?"
    r"(?:(?:here (?:is|are)|this is)[^:]{0,80}:|translation:|english(?:\s+prompt)?:)\s*",
    re.IGNORECASE,
)
_EN_NOTE_TAIL_RE = re.compile(
    r"\s*\(?(?:translation\s+)?note(?::|\))[^\n]*$",
    re.IGNORECASE,
)


def clean_en_prompt(raw: str) -> str:
    """Очистить ответ LLM: пробелы, префиксы, кавычки; пусто — отказ."""
    out = re.sub(r"\s+", " ", (raw or "").strip())
    out = _EN_PREFIX_RE.sub("", out).strip().strip("\"'«»“”").strip()
    out = _EN_NOTE_TAIL_RE.sub("", out).strip().strip("\"'«»“”").strip()
    if (len(out) < 10 or not re.search(r"[A-Za-z]", out)
            or re.findall(r"[А-Яа-яЁё]", out)):
        return ""
    return out


def translate_prompt_en(prompt: str, *, kind: str = "image",
                        deadline_ts: Optional[float] = None,
                        max_tokens: Optional[int] = None,
                        temperature: Optional[float] = None,
                        gpt_func=None) -> str:
    """RU→EN промт для HF Space ("image" — FLUX, "video" — I2V).

    При ошибке/пустом ответе возвращает "" (не бросает).
    """
    text = (prompt or "").strip()
    if not text:
        return ""
    if kind == "video":
        system = _EN_SYSTEM_VIDEO
        user = ("Translate this image-to-video prompt into simple English. "
                "Keep only what is written, do not add or invent anything:\n\n"
                + text)
        max_tokens = 300 if max_tokens is None else max_tokens
        temperature = 0.2 if temperature is None else temperature
    else:
        system = _EN_SYSTEM_IMAGE
        user = f"Russian prompt to translate:\n{text}"
        max_tokens = 600 if max_tokens is None else max_tokens
        temperature = 0.1 if temperature is None else temperature
    kwargs: dict[str, Any] = {"max_tokens": max_tokens, "temperature": temperature}
    if deadline_ts is not None:
        kwargs["deadline_ts"] = deadline_ts
    try:
        raw = (gpt_func or gpt)(system, user, **kwargs)
    except Exception as e:
        print(f"  перевод промта на английский не удался "
              f"({type(e).__name__}: {redact(str(e))[:120]})")
        return ""
    return clean_en_prompt(raw)
