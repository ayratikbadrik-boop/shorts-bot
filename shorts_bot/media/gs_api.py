# -*- coding: utf-8 -*-
# Часть проекта generate_short: генерация изображений (HF FLUX.1-schnell
# с откатом на Yandex ART). Текстовый LLM-слой вынесен в gs_llm.py,
# HTTP-ретраи и проверка кредов — в gs_http.py.
#
# v15 (2026-12-20): отдельный блок картинок через HF ZeroGPU Space
#   (gs_hf_image.py). Выключен по умолчанию (USE_HF_IMAGE=off): пока флаг
#   off, порядок прежний. При USE_HF_IMAGE=on кадры и обложка сначала идут
#   в Space, при сбое/квоте — штатный откат (HF Inference / Yandex ART).
#
# Совместимость: gpt, HF_TOKEN, GEN_BACKEND, HARD_DEADLINE_SEC,
# check_yandex_credentials (как _check_credentials), post_with_retry
# по-прежнему доступны как атрибуты gs_api.
#
# v14 (2026-12-14): FIX картинок — FLUX.1-schnell удалён отовсюду, где
#   хостится hf-inference (HTTP 410 deprecated, провайдер убрал модель).
#   _hf_image переведён на huggingface_hub InferenceClient с роутингом
#   по провайдерам: auto → fal-ai → replicate → wavespeed. Ровно та же
#   модель, но живые провайдеры. Кадры сцен и обложка ходят через один
#   и тот же _hf_image — правка чинит обе точки.
#
# FIX (2026-12-13): сохранено — _sanitize_for_art (триггеры модерации
# Alice AI), fallback-эндпоинт llm.api.cloud.yandex.net.

import base64
import binascii
import io
import logging
import re
import time
from typing import Any, List, Optional

import requests
from PIL import Image

from shorts_bot.infra.gs_config import ART_URL, FOLDER, PROMPT_LIMIT
from shorts_bot.infra.gs_settings import get_float, get_int, get_raw
from shorts_bot.infra.gs_http import (
    HARD_DEADLINE_SEC,
    # Реэкспорт: тесты проверяют gs_api._check_credentials is gs_http.check_yandex_credentials.
    check_yandex_credentials as _check_credentials,  # noqa: F401
    post_with_retry,
)
from shorts_bot.content.gs_llm import GEN_BACKEND, HF_TOKEN, gpt, translate_prompt_en
from shorts_bot.infra.gs_redact import redact
from shorts_bot.hf.gs_hf_image import (
    HFImageQuotaExhausted,
    HFImageSkipped,
    generate as _hf_space_generate,
    hf_image_enabled,
    hf_space_skip_reason as _hf_space_skip_reason,
)

# GEN_BACKEND и HF_TOKEN реэкспортированы из gs_llm: для картинок
# GEN_BACKEND ("hf" / "yandex") переключает основной путь так же, как раньше.

log = logging.getLogger(__name__)

HF_IMAGE_MODEL = (get_raw("HF_IMAGE_MODEL")
                  or "black-forest-labs/FLUX.1-schnell").strip()


def _env_int(name, default):
    return get_int(name, default, on_invalid=lambda raw: None)


# Размер HF-картинки: 768x1344 ≈ 0,97 МП (~$0,003/шт, ~$3/мес при 36/день).
# Хватает кредитов Pro на ~2,5 недели, остаток месяца дожимает Yandex.
# Уменьшите до 640x1152, чтобы уложиться в $2 целиком.
HF_IMG_W = _env_int("HF_IMG_W", 768)
HF_IMG_H = _env_int("HF_IMG_H", 1344)


# Провайдеры, у которых ещё живёт FLUX.1-schnell. Прямой POST на
# hf-inference больше НЕ работает: модель удалена оттуда (HTTP 410,
# июль 2026). "auto" — роутер HF сам выберет живого провайдера.
HF_IMG_PROVIDERS = ("auto", "fal-ai", "replicate", "wavespeed")

MIN_PROMPT_LIMIT = 200


QUALITY_BOOST = "яркий мультяшный стиль, без текста"


_DEFAULT_FALLBACK_PROMPT = (
    "яркая мультяшная сцена в классе: мягкий свет, тёплые цвета, "
    "добрые персонажи, простые формы"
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
    Применяется к Yandex ART и HF Inference-промтам. HF Space
    (USE_HF_IMAGE=on) получает оригинал, переведённый на английский,
    поэтому ART-эвфемизмы («комната» вместо «класс») его не портят.
    """
    if not text:
        return text
    result = text
    for bad, good in _PROMPT_SAFE_REPLACEMENTS.items():
        pattern = r'\b' + re.escape(bad) + r'\b'
        result = re.sub(pattern, good, result, flags=re.IGNORECASE)
    if result != text:
        print(f"  ART-санитизация: {len(text)} -> {len(result)} симв. "
              f"(заменены триггеры модерации)")
    return result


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



_EN_PROMPT_SYSTEM = (
    "You translate prompts for AI image generation. Translate the Russian "
    "prompt into natural, vivid English suitable for FLUX.1. Preserve every "
    "visual detail, characters, setting, style, lighting and composition. "
    "Do not add new details. Keep it as a single comma-separated prompt. "
    "Reply with the English prompt only, no quotes, labels or explanations."
)


# Минимальный остаток до абсолютного дедлайна пайплайна (с), при котором
# ещё имеет смысл начинать новую сетевую попытку картинки. Попытка с
# меньшим остатком только выходит за PIPELINE_BUDGET_SEC.
_FLUX_MIN_DEADLINE_LEFT = 8.0
# Нижняя граница таймаута одного провайдера HF Inference (с).
_HF_PROVIDER_MIN_TIMEOUT = 15.0
# M4: общий предел отката HF Inference на один кадр, с (env-переопределение).
_HF_IMAGE_TOTAL_TIMEOUT_SEC = 120.0
# Общий бюджет ART-каскада на один кадр, с (env ART_TOTAL_BUDGET_SEC).
# По умолчанию равен жёсткому дедлайну одного запроса ART (420 с):
# три варианта промта больше не могут занять ~21 минуту на один кадр.
ART_TOTAL_BUDGET_SEC = HARD_DEADLINE_SEC

# Абсолютный дедлайн текущего прогона (epoch-секунды) для вызовов, которые
# идут через модули без параметра deadline_ts (например, gs_clips/обложка).
# None — ограничения нет (прежнее поведение).
_PIPELINE_DEADLINE_TS: Optional[float] = None


def set_pipeline_deadline(deadline_ts: Optional[float]) -> None:
    """Задаёт/сбрасывает абсолютный дедлайн пайплайна для неявных вызовов."""
    global _PIPELINE_DEADLINE_TS
    _PIPELINE_DEADLINE_TS = None if deadline_ts is None else float(deadline_ts)


def get_pipeline_deadline() -> Optional[float]:
    return _PIPELINE_DEADLINE_TS


def _deadline_left(deadline_ts: Optional[float]) -> Optional[float]:
    """Остаток до дедлайна (с) или None, если дедлайн не задан."""
    if deadline_ts is None:
        return None
    return float(deadline_ts) - time.time()


def _with_deadline(fn, *args, deadline_ts: Optional[float] = None, **kwargs):
    """Вызывает fn с deadline_ts, если дедлайн задан.

    При deadline_ts=None вызов идёт ровно с прежними аргументами (старые
    тесты, проверяющие kwargs, не ломаются). Если дедлайн задан, kwarg
    deadline_ts передаётся всегда: вызывающий гарантирует, что fn его
    поддерживает (gpt/_hf_gpt/_yandex_gpt/_hf_space_image/generate) либо
    это мок, принимающий произвольные kwargs.
    """
    if deadline_ts is not None:
        kwargs["deadline_ts"] = deadline_ts
    return fn(*args, **kwargs)


def _translate_prompt_en(prompt: str, *, deadline_ts: Optional[float] = None) -> str:
    """Переводит русский промт картинки на английский (FLUX, HF Space).

    Тонкая обёртка над общим переводчиком gs_llm.translate_prompt_en
    (тот же используется для видео в gs_hf_animate). При ошибке/не-английском
    ответе возвращает "" — HF Space пропускается, работает штатный путь.
    """
    text = (prompt or "").strip()
    if not text:
        return ""
    # gpt передаём явно: тесты и вызывающий код патчат gs_api.gpt.
    out = translate_prompt_en(
        text, kind="image", deadline_ts=deadline_ts, gpt_func=gpt)
    if not out:
        print("  HF Space: перевод промта на английский пустой или не на "
              "английском — HF Space пропущен")
        return ""
    return out

# ── HF: картинки ─────────────────────────────────────────────────

def _hf_space_image(full_prompt: str, *, deadline_ts: Optional[float] = None) -> bytes:
    """Картинка через HF ZeroGPU Space (gs_hf_image.py).

    Включается только USE_HF_IMAGE=on; при off бросает HFImageSkipped.
    Квота ZeroGPU общая с анимацией (gs_hf_animate.py).
    Промт должен быть на английском (см. _translate_prompt_en).
    deadline_ts — абсолютный epoch-дедлайн пайплайна (опционально).
    """
    return _with_deadline(
        _hf_space_generate, full_prompt, token=HF_TOKEN, deadline_ts=deadline_ts
    )

def _hf_image(full_prompt: str, *, deadline_ts: Optional[float] = None) -> bytes:
    """Картинка через Inference Providers (FLUX.1-schnell, кредиты Pro).

    v14: прямой POST на hf-inference больше не работает — модель удалена
    оттуда (HTTP 410 deprecated). Ходим через huggingface_hub
    InferenceClient с роутингом: auto → fal-ai → replicate → wavespeed.

    deadline_ts (опционально): не начинаем нового провайдера, если до
    абсолютного дедлайна меньше _HF_PROVIDER_MIN_TIMEOUT секунд, таймаут
    провайдера ограничен остатком (не больше 180 с, не меньше 15 с).
    """
    if not HF_TOKEN:
        raise RuntimeError("HF_TOKEN не задан")
    try:
        from huggingface_hub import InferenceClient
    except ImportError as e:
        raise RuntimeError("huggingface_hub не установлен — нужен для картинок") from e
    # M4: общий предел отката на один кадр (с): все провайдеры вместе,
    # чтобы один кадр не мог занять ~12 минут (4 провайдера × 180 с).
    try:
        total_sec = float(get_float("HF_IMAGE_TOTAL_TIMEOUT_SEC",
                                  _HF_IMAGE_TOTAL_TIMEOUT_SEC))
    except Exception:
        total_sec = _HF_IMAGE_TOTAL_TIMEOUT_SEC
    total_sec = max(_HF_PROVIDER_MIN_TIMEOUT, total_sec)
    eff_deadline = time.time() + total_sec
    if deadline_ts is not None:
        eff_deadline = min(eff_deadline, float(deadline_ts))
    last = None
    for prov in HF_IMG_PROVIDERS:
        remaining = _deadline_left(eff_deadline)
        if remaining is not None:
            if remaining < _HF_PROVIDER_MIN_TIMEOUT:
                print(f"  HF image: до дедлайна {remaining:.1f} с — "
                      f"провайдер {prov} не запускаю")
                log.warning(
                    "HF image: дедлайн на исходе (осталось %.1f с, порог %.0f с) "
                    "— провайдер %s не запускаю",
                    remaining, _HF_PROVIDER_MIN_TIMEOUT, prov,
                )
                if last is not None:
                    break
                raise RuntimeError(
                    f"HF image: дедлайн пайплайна истёк/на исходе "
                    f"({remaining:.1f} с) — провайдеры не запускались")
            prov_timeout = max(
                _HF_PROVIDER_MIN_TIMEOUT, min(180.0, remaining)
            )
        else:
            prov_timeout = 180
        t_att = time.time()
        log.info("HF image: провайдер %s — старт (timeout=%.0f с, "
                 "промт %d симв.)", prov, prov_timeout, len(full_prompt))
        try:
            client = InferenceClient(api_key=HF_TOKEN, provider=prov, timeout=prov_timeout)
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
            log.info("HF image: провайдер %s OK за %.2f с (%dx%d, %d байт)",
                     prov, time.time() - t_att, img.size[0], img.size[1],
                     len(buf.getvalue()))
            return buf.getvalue()
        except Exception as e:
            last = e
            remaining = _deadline_left(eff_deadline)
            err_text = redact(str(e))[:300]
            log.warning(
                "HF image: провайдер %s не сработал за %.2f с "
                "(%s: %s); осталось до дедлайна %.1f с",
                prov, time.time() - t_att, type(e).__name__, err_text,
                remaining if remaining is not None else -1.0,
            )
            if remaining is not None and remaining < _HF_PROVIDER_MIN_TIMEOUT:
                print(f"  HF image: провайдер {prov} не сработал "
                      f"({type(e).__name__}: {redact(str(e))[:120]}) — "
                      f"дедлайн на исходе ({remaining:.1f} с), перебор прекращён")
                break
            print(f"  HF image: провайдер {prov} не сработал "
                  f"({type(e).__name__}: {redact(str(e))[:120]}) — пробую следующего")
    if last is None:
        log.error("HF image: дедлайн истёк до запуска провайдеров")
        raise RuntimeError("HF image: дедлайн пайплайна истёк — провайдеры не запускались")
    log.error("HF image: ни один провайдер не ответил (последняя ошибка: %s: %s)",
              type(last).__name__, redact(str(last))[:300])
    raise RuntimeError(f"HF image: ни один провайдер не ответил "
                       f"({type(last).__name__}: {redact(str(last))[:200]})")



def _yandex_flux(prompt: str, master: str = "", style: str = "",
                *, deadline_ts: Optional[float] = None) -> bytes:
    full = _compose_prompt(prompt, master, style)
    limit = max(MIN_PROMPT_LIMIT, PROMPT_LIMIT)

    def _parse(r: requests.Response) -> bytes:
        try:
            raw = r.json()
            data = base64.b64decode(raw["data"][0]["b64_json"])
        except (ValueError, KeyError, IndexError, TypeError, binascii.Error):
            raise ValueError("HTTP 200, но невалидный ответ API") from None
        try:
            img = Image.open(io.BytesIO(data))
            img.load()
        except Exception:
            raise ValueError("HTTP 200, но это не изображение") from None
        if img.size[0] < 50 or img.size[1] < 50:
            raise ValueError("пришла картинка меньше 50 px")
        print(f"  промт {len(full)}/{limit} симв.")
        return data

    extra: dict[str, Any] = {}
    if deadline_ts is not None:
        left = _deadline_left(deadline_ts)
        if left is None or left <= 0:
            log.warning(
                "Alice AI ART: дедлайн истёк (осталось %.1f с) — запрос не отправляю",
                left if left is not None else -1.0,
            )
            raise RuntimeError("Alice AI ART: дедлайн пайплайна истёк — "
                               "запрос не отправляю")
        extra["deadline_sec"] = min(HARD_DEADLINE_SEC, max(1.0, left))

    t0 = time.time()
    deadline_sec = extra.get("deadline_sec", HARD_DEADLINE_SEC)
    log.info("Alice AI ART: запрос (промт %d симв., deadline_sec=%.1f с)",
             len(full), deadline_sec)
    try:
        data = post_with_retry(
            ART_URL,
            {"model": f"art://{FOLDER}/aliceai-image-art-3.0", "prompt": full},
            label="Alice AI ART",
            parser=_parse,
            **extra,
        )
    except Exception as e:
        log.warning(
            "Alice AI ART: отказ за %.2f с (deadline_sec=%.1f с): %s: %s",
            time.time() - t0, deadline_sec, type(e).__name__,
            redact(str(e))[:300],
        )
        raise
    log.info("Alice AI ART: OK за %.2f с (%d байт)",
             time.time() - t0, len(data) if isinstance(data, (bytes, bytearray)) else 0)
    return data



def _flux_safe(
    prompt: str,
    master: str = "",
    style: str = "",
    label: str = "",
    fallback_prompt: Optional[str] = None,
    *,
    deadline_ts: Optional[float] = None,
) -> Optional[bytes]:
    # Явный deadline_ts приоритетнее; иначе — дедлайн, объявленный пайплайном
    # (set_pipeline_deadline) для вызовов из gs_clips/обложки.
    if deadline_ts is None:
        deadline_ts = _PIPELINE_DEADLINE_TS
    scene = (prompt or "").strip()
    fb = fallback_prompt or _DEFAULT_FALLBACK_PROMPT
    tag = label or "кадр"

    def _expired(at: Optional[float]) -> bool:
        left = _deadline_left(at)
        return left is not None and left < _FLUX_MIN_DEADLINE_LEFT

    def _bail(at: Optional[float]) -> Optional[bytes]:
        left = _deadline_left(at)
        print(f"  {label or 'кадр'}: дедлайн пайплайна истёк/на исходе "
              f"({left:.1f} с) — прекращаю попытки генерации картинки")
        log.warning("%s: дедлайн истёк/на исходе (осталось %.1f с) — "
                    "прекращаю попытки генерации картинки",
                    tag, left if left is not None else -1.0)
        return None

    # Санитизация по scene и master — нужна для Yandex ART, для HF безобидна.
    scene_clean = _sanitize_for_art(scene)
    master_clean = _sanitize_for_art(master)
    style_clean = _sanitize_for_art(style)

    if _expired(deadline_ts):
        return _bail(deadline_ts)

    # Отдельный HF Space (ZeroGPU) — выключен по умолчанию.
    if hf_image_enabled():
        t_space = time.time()
        try:
            # M3: сначала дешёвая проверка (токен/квота/список и статус Space)
            # без сети — до платного перевода промта.
            reason = _hf_space_skip_reason(HF_TOKEN)
            if reason:
                raise HFImageSkipped(reason)
            # Оригинал, а не ART-очищенный текст: HF-перевод должен сохранить
            # смысл («класс», «школа»), а не эвфемизмы для модерации Яндекса.
            full = _compose_prompt(scene, master, style)
            en_prompt = _translate_prompt_en(full, deadline_ts=deadline_ts)
            if not en_prompt:
                raise HFImageSkipped(
                    "не удалось перевести промт на английский")
            if _expired(deadline_ts):
                return _bail(deadline_ts)
            print(f"  {label or 'кадр'}: HF Space промт (EN): {en_prompt}")
            data = _hf_space_image(en_prompt, deadline_ts=deadline_ts)
            print(f"  {label or 'кадр'}: HF Space image OK")
            log.info("%s: HF Space OK за %.2f с", tag, time.time() - t_space)
            return data
        except HFImageQuotaExhausted as e:
            print(f"  {label or 'кадр'}: HF Space квота ZeroGPU исчерпана "
                  f"({redact(str(e))[:120]}) — откат на штатный путь")
            log.warning("%s: HF Space квота исчерпана за %.2f с (%s) — "
                        "откат на штатный путь", tag, time.time() - t_space,
                        redact(str(e))[:200])
        except HFImageSkipped as e:
            print(f"  {label or 'кадр'}: HF Space пропущен "
                  f"({redact(str(e))[:120]}) — штатный путь")
            log.info("%s: HF Space пропущен за %.2f с (%s) — штатный путь",
                     tag, time.time() - t_space, redact(str(e))[:200])
        except Exception as e:
            print(f"  {label or 'кадр'}: HF Space не ответил "
                  f"({type(e).__name__}: {redact(str(e))[:120]}) — "
                  f"откат на штатный путь")
            log.warning("%s: HF Space не ответил за %.2f с (%s: %s) — "
                        "откат на штатный путь", tag, time.time() - t_space,
                        type(e).__name__, redact(str(e))[:200])
        if _expired(deadline_ts):
            return _bail(deadline_ts)

    # HF основной путь (GEN_BACKEND=yandex выключает).
    if GEN_BACKEND != "yandex":
        if _expired(deadline_ts):
            return _bail(deadline_ts)
        t_hf = time.time()
        try:
            full = _compose_prompt(scene_clean, master_clean, style_clean)
            data = _hf_image(full, deadline_ts=deadline_ts)
            print(f"  {label or 'кадр'}: HF image OK")
            log.info("%s: HF image OK за %.2f с", tag, time.time() - t_hf)
            return data
        except Exception as e:
            print(f"  {label or 'кадр'}: HF image не ответил "
                  f"({type(e).__name__}: {redact(str(e))[:120]}) — откат на Yandex ART")
            log.warning("%s: HF image не ответил за %.2f с (%s: %s) — "
                        "откат на Yandex ART", tag, time.time() - t_hf,
                        type(e).__name__, redact(str(e))[:200])
            if _expired(deadline_ts):
                return _bail(deadline_ts)

    # Общий бюджет ART-каскада: три варианта промта не должны занимать
    # больше ART_TOTAL_BUDGET_SEC (по умолчанию HARD_DEADLINE_SEC = 420 с).
    try:
        art_budget = float(get_float("ART_TOTAL_BUDGET_SEC",
                                     ART_TOTAL_BUDGET_SEC))
    except Exception:
        art_budget = float(ART_TOTAL_BUDGET_SEC)
    if art_budget <= 0:
        art_budget = float(ART_TOTAL_BUDGET_SEC)
    art_deadline_ts = time.time() + art_budget
    if deadline_ts is not None:
        art_deadline_ts = min(art_deadline_ts, float(deadline_ts))
    log.info("%s: ART-каскад — бюджет %.0f с, дедлайн через %.0f с "
             "(общий дедлайн %s)", tag, art_budget,
             max(0.0, art_deadline_ts - time.time()),
             "не задан" if deadline_ts is None else f"{deadline_ts:.0f}")

    # Yandex: три прежние попытки — полный промт, обрезанный, fallback.
    attempts = [
        (scene_clean, master_clean, style_clean),
        (scene_clean[:120], master_clean, style_clean),
        (fb, "", ""),
    ]
    last_err: Optional[str] = None
    for idx, (p, m, s) in enumerate(attempts, 1):
        if _expired(art_deadline_ts):
            log.warning("%s: ART-бюджет исчерпан — вариант %d/3 не запускаю "
                        "(последняя ошибка: %s)", tag, idx, last_err or "нет")
            return _bail(art_deadline_ts)
        t_art = time.time()
        try:
            data = _yandex_flux(p, m, s, deadline_ts=art_deadline_ts)
            log.info("%s: ART вариант %d/3 OK за %.2f с",
                     tag, idx, time.time() - t_art)
            return data
        except Exception as e:
            err = redact(str(e))
            last_err = f"{type(e).__name__}: {err[:200]}"
            print(f"  {label or 'кадр'}: попытка {idx}/3 ({p[:60]}…) — {err[:300]}")
            log.warning("%s: ART вариант %d/3 не удался за %.2f с (%s: %s)",
                        tag, idx, time.time() - t_art, type(e).__name__,
                        err[:300])

    # GEN_BACKEND=yandex отключает HF как основной путь, но при полном
    # отказе ART HF-картинка лучше, чем остановка/заглушка.
    if GEN_BACKEND == "yandex" and HF_TOKEN:
        if _expired(art_deadline_ts):
            log.warning("%s: ART-каскад исчерпан — fallback HF не запускаю",
                        tag)
            return _bail(art_deadline_ts)
        t_fb = time.time()
        try:
            full = _compose_prompt(scene_clean, master_clean, style_clean)
            data = _hf_image(full, deadline_ts=art_deadline_ts)
            print(f"  {label or 'кадр'}: ART не ответил — fallback HF image OK")
            log.info("%s: fallback HF image OK за %.2f с",
                     tag, time.time() - t_fb)
            return data
        except Exception as e:
            print(f"  {label or 'кадр'}: fallback HF image не удался "
                  f"({type(e).__name__}: {redact(str(e))[:120]})")
            log.warning("%s: fallback HF image не удался за %.2f с (%s: %s)",
                        tag, time.time() - t_fb, type(e).__name__,
                        redact(str(e))[:300])
    log.error("%s: все провайдеры отказали — ART-каскад исчерпан "
              "(последняя ошибка: %s)", tag, last_err or "нет")
    return None
