# -*- coding: utf-8 -*-
"""Политика ретраев и таймаутов на стадию (leaf-модуль: stdlib + gs_settings).

Настройки читаются в момент вызова (как в gs_settings):

  STAGE_RETRIES           — сколько ПОВТОРНЫХ попыток стадии после первой
                            ошибки (int, дефолт 1; 0 — без повторов).
  STAGE_RETRY_BACKOFF_SEC — пауза перед первым повтором, с (float, дефолт 5.0);
                            каждый следующий повтор ×2, потолок 60 с.
  STAGE_TIMEOUT_SEC       — общий таймаут стадии, с (float, дефолт 0 — выкл.).
  STAGE_TIMEOUT_<STAGE>   — таймаут конкретной стадии, с (float; 0/не задано —
                            берётся общий). Имена: SCRIPT, IMAGES, ANIMATE,
                            TTS, RENDER_RU, RENDER_EN, PUBLISH (и любые другие
                            имена стадий, напр. CLIPS).

Что НЕ ретраится:
  * KeyboardInterrupt / SystemExit;
  * ошибки программирования: TypeError, KeyError, AttributeError, ValueError,
    IndexError, AssertionError, NameError, ImportError, SyntaxError
    (ValueError намеренно неретраибелен: в gs_api это «невалидный ответ API»);
  * исчерпание бюджета/квот/дедлайна: HFQuotaExhausted, HFImageQuotaExhausted,
    HFImageSkipped, HFAnimSkipped, KaggleSkipped, PublishSkipped, VkAmbiguous,
    а также RuntimeError с текстом про дедлайн/бюджет/квоту/таймаут;
  * StageTimeout (таймаут политики стадии);
  * стадия publish — принудительно 0 повторов (идемпотентность публикаций
    держится на state.json/манифесте, а не на слепом повторе).

Ретраибельные: OSError (включая TimeoutError/ConnectionError), RuntimeError
(если это не сообщение про дедлайн/бюджет), сетевые ошибки httpx/requests,
если эти пакеты установлены. Для стадии script ретраятся ТОЛЬКО сетевые
ошибки (OSError/TimeoutError/httpx/requests): LLM-вызовы платные и долгие,
повтор на любую RuntimeError от Yandex API — двойная оплата.
"""
import importlib

from shorts_bot.infra import gs_settings
from shorts_bot.infra.gs_errors import ImageFrameFailed

STAGES = ("script", "images", "animate", "tts", "render_ru", "render_en", "publish")

DEFAULT_RETRIES = 1
DEFAULT_BACKOFF_SEC = 5.0
MAX_BACKOFF_SEC = 60.0
DEFAULT_TIMEOUT_SEC = 0.0
NO_RETRY_STAGES = frozenset({"publish"})
RETRY_ONLY_NETWORK_STAGES = frozenset({"script"})


class StageTimeout(RuntimeError):
    """Стадия превысила таймаут STAGE_TIMEOUT_SEC / STAGE_TIMEOUT_<STAGE>."""


def _norm_stage(stage) -> str:
    return str(stage or "").strip().lower().replace("-", "_")


def retries_for(stage) -> int:
    """Число повторных попыток стадии stage (0 — одна попытка)."""
    name = _norm_stage(stage)
    if name in NO_RETRY_STAGES:
        return 0
    try:
        n = gs_settings.get_int("STAGE_RETRIES", DEFAULT_RETRIES)
    except Exception:
        n = DEFAULT_RETRIES
    return max(0, int(n))


def backoff_for(attempt) -> float:
    """Пауза перед повтором номер attempt (1-based): base × 2^(attempt-1), ≤ 60 с."""
    try:
        base = gs_settings.get_float("STAGE_RETRY_BACKOFF_SEC", DEFAULT_BACKOFF_SEC)
    except Exception:
        base = DEFAULT_BACKOFF_SEC
    if base < 0:
        base = 0.0
    try:
        n = max(1, int(attempt))
    except (TypeError, ValueError):
        n = 1
    return float(min(MAX_BACKOFF_SEC, base * (2 ** (n - 1))))


def timeout_for(stage) -> float:
    """Таймаут стадии в секундах; 0 — выключен.

    STAGE_TIMEOUT_<STAGE> (если > 0) имеет приоритет над общим STAGE_TIMEOUT_SEC.
    """
    name = _norm_stage(stage)
    if name:
        try:
            specific = gs_settings.get_float(
                f"STAGE_TIMEOUT_{name.upper()}", 0.0)
        except Exception:
            specific = 0.0
        if specific > 0:
            return float(specific)
    try:
        common = gs_settings.get_float("STAGE_TIMEOUT_SEC", DEFAULT_TIMEOUT_SEC)
    except Exception:
        common = DEFAULT_TIMEOUT_SEC
    return float(common) if common > 0 else 0.0


def format_timeout(seconds) -> str:
    """600.0 → "600", 2.5 → "2.5" (для текста ошибки)."""
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return str(seconds)
    if abs(value - round(value)) < 1e-9:
        return str(int(round(value)))
    return f"{value:g}"


def timeout_message(stage, timeout_sec) -> str:
    """Текст StageTimeout: «стадия images превысила таймаут 600 с»."""
    name = _norm_stage(stage)
    return f"стадия {name} превысила таймаут {format_timeout(timeout_sec)} с"


_BUDGET_TYPES = None
_NET_TYPES = None


def _import_exception_types(spec):
    types_ = []
    for mod_name, names in spec:
        try:
            mod = importlib.import_module(mod_name)
        except Exception:
            continue
        for n in names:
            cls = getattr(mod, n, None)
            if isinstance(cls, type) and issubclass(cls, BaseException):
                types_.append(cls)
    return tuple(types_)


def _budget_types():
    """Исключения бюджета/квот/пропусков из смежных модулей (если импортируются)."""
    global _BUDGET_TYPES
    if _BUDGET_TYPES is None:
        _BUDGET_TYPES = _import_exception_types((
            ("shorts_bot.hf.gs_gradio_client", ("HFQuotaExhausted",)),
            ("shorts_bot.hf.gs_hf_image", ("HFImageQuotaExhausted", "HFImageSkipped")),
            ("shorts_bot.hf.gs_hf_animate", ("HFAnimSkipped",)),
            ("shorts_bot.media.gs_kaggle", ("KaggleSkipped",)),
            ("shorts_bot.publish.gs_publish", ("PublishSkipped", "VkAmbiguous")),
        ))
    return _BUDGET_TYPES


def _network_types():
    """Сетевые исключения httpx/requests (если пакеты установлены)."""
    global _NET_TYPES
    if _NET_TYPES is None:
        _NET_TYPES = _import_exception_types((
            ("httpx", ("HTTPError",)),
            ("requests", ("RequestException",)),
        ))
    return _NET_TYPES


def is_network_error(exc) -> bool:
    if isinstance(exc, (OSError, TimeoutError)):
        return True
    net = _network_types()
    return bool(net) and isinstance(exc, net)


_PROGRAMMING_ERRORS = (
    TypeError, KeyError, AttributeError, ValueError, IndexError,
    AssertionError, NameError, ImportError, SyntaxError,
)
_NON_RETRYABLE_TEXT = (
    "дедлайн", "deadline", "бюджет", "budget", "квота", "quota",
    "таймаут", "timeout",
    # Страховка: отказ генерации кадра (все провайдеры ART/HF исчерпаны).
    "не удалось сгенерировать изображение",
)


def is_retryable(exc, stage=None) -> bool:
    """Стоит ли повторять стадию stage после исключения exc."""
    if isinstance(exc, (KeyboardInterrupt, SystemExit)):
        return False
    if not isinstance(exc, Exception):
        return False
    if isinstance(exc, StageTimeout):
        return False
    if isinstance(exc, ImageFrameFailed):
        return False
    budget = _budget_types()
    if budget and isinstance(exc, budget):
        return False
    if isinstance(exc, _PROGRAMMING_ERRORS):
        return False
    name = _norm_stage(stage)
    if name in NO_RETRY_STAGES:
        return False
    text = str(exc).lower()
    if isinstance(exc, RuntimeError) and any(w in text for w in _NON_RETRYABLE_TEXT):
        return False
    if is_network_error(exc):
        return True
    if name in RETRY_ONLY_NETWORK_STAGES:
        return False
    return isinstance(exc, RuntimeError)
