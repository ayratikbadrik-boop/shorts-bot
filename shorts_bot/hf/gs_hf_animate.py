# -*- coding: utf-8 -*-
# gs_hf_animate.py — батч-оживление через Hugging Face ZeroGPU Space.
#
# Прямая работа с Gradio API через HTTP (httpx), БЕЗ gradio_client.
#
# Контракт совпадает с gs_kaggle.animate_scenes_batch:
#   hf_animate_scenes_batch(items, out_dir) -> list[str | None]
#
# HF_I2V_SPACE: СПИСОК Space через запятую — первый основной, остальные
#   автопадение. Пример:
#     zerogpu-aoti/wan2-2-fp8da-aoti-faster,multimodalart/Hunyuan-Video-1-5
#   off/none — отключить HF целиком (сцены останутся статикой).
#   Пусто — дефолт: HunyuanVideo 1.5.
# HF_TOKEN: токен PRO-аккаунта (квота считается по токену; общая для всех
#   Space аккаунта).
#
# Управление параметрами — через env, с дефолтом из самого Space:
#   HF_I2V_DURATION — длительность клипа Wan2.2, с (0.5..5, дефолт из Space)
#   HF_LENGTH       — длина клипа Hunyuan в кадрах (1..129, дефолт 61 ≈ 2.5 с)
#   HF_STEPS        — шаги инференса (дефолт из Space)
#   HF_SEED, HF_SHIFT, HF_GUIDANCE, HF_DO_REWRITE — как раньше
#   HF_I2V_TIMEOUT / HF_ANIM_DEADLINE_SEC — дедлайн сцены, с
#   HF_RETRY        — попыток на сцену в одном Space (дефолт 2)
#
# Требуется в requirements.txt: httpx>=0.27,<1.0
#
# v12 (2026-12-14) — правки по ревью:
#   * _PROMPT_EN_CACHE → OrderedDict с LRU-вытеснением (лимит 500),
#     защита от дублирования motion-хвоста.
#   * SSE read-таймаут 30 с → 120 с: ZeroGPU-очередь без heartbeat
#     больше не рвёт поток до выделения GPU.
#   * _scene_with_retry: убраны избыточные kwargs — _value_for всё
#     равно читает значения из env.
#   * _save_video_ref: FileData с path без url — явный warning с путём.
#   * _value_for: image-проверка сужена (не ловит negative/mask_image).
#   * _spaces_list: битые элементы логируются и пропускаются; если
#     валидных нет — HFAnimSkipped.
#
# v11 (2026-12-14) — FIX рассинхрона картинки и озвучки:
#   * Промт для I2V собирается в shorts_bot/pipeline.py (этап 4) на русском:
#     «сцена, мастер, стиль». Видеомодели (Wan2.2, HunyuanVideo) и
#     rewrite-модель Space обучены на английских промтах — русский текст
#     rewrite переосмысляет непредсказуемо, вплоть до подмены сцены
#     («ролик не по теме озвучки»). Промт теперь переводится на
#     английский перед отправкой (_en_prompt через gpt, кеш на процесс).
#   * К переведённому промту добавляется motion-хвост: промт сцены
#     описывает статичный кадр, I2V-модели нужен намёк на движение.
#   * Перевод НЕ блокирует оживление: любой сбой gpt → оригинальный промт.
#
# v10 (2026-12-14) — поддержка нескольких Space:
#   * HF_I2V_SPACE — список через запятую; автопадение: Space с двумя
#     подряд неоживлёнными сценами помечается мёртвым на прогон, сцены
#     идут на следующий Space по списку.
#   * Сигнатура вызова определяется по /gradio_api/info Space: эндпоинт
#     (generate или generate_video) и порядок параметров собираются из
#     объявленной схемы — Hunyuan и Wan2.2 работают без правок кода.
#   * Квота ZeroGPU общая для всех Space аккаунта — при HFQuotaExhausted
#     батч останавливается полностью.
#   * Неизвестные параметры получают parameter_default из схемы Space.
#
# v9 (сохранено): upload → FileData; MIME-таблица; _QUOTA_MARKERS сужены;
# SSE с дедлайном и event:error; httpx read-таймаут 30 с; base64-видео;
# ретрай на цикл upload → call_generate; дедлайн между попытками.

import base64
import logging
import os
import shutil
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from shorts_bot.infra.gs_redact import redact
from shorts_bot.infra.gs_settings import get_raw, get_secret
from shorts_bot.hf import gs_hf_common as _hf_common
from shorts_bot.hf.gs_gradio_client import (  # noqa: F401  (реэкспорт: gs_hf_animate.GradioHttpClient)
    GradioHttpClient,
    HFQuotaExhausted,
    _clamp,
    _env_bool,
    _env_float,
    _env_int,
    _mime_for,
)
from shorts_bot.hf.gs_hf_common import (  # noqa: F401  (реэкспорт для патчей тестов)
    _ALLOWED_DOWNLOAD_HOSTS,
    _ALLOWED_DOWNLOAD_SUFFIXES,
    _QUOTA_MARKERS,
    _SafeRedirectHandler,
    _is_allowed_download_url,
    _is_quota_error,
    _mask,
    _space_base_url,
    _space_hosts,
)

log = logging.getLogger(__name__)

# Опциональный импорт: при недоступном gs_llm промты идут без перевода.
gpt: Optional[Callable[..., Any]]
translate_prompt_en: Optional[Callable[..., Any]]
try:
    from shorts_bot.content.gs_llm import gpt as _gpt_impl, translate_prompt_en as _translate_impl
    gpt = _gpt_impl
    translate_prompt_en = _translate_impl
except Exception as e:  # gs_llm может отсутствовать в тестовом окружении
    gpt = None
    translate_prompt_en = None
    log.warning("gs_llm не импортировался (%s) — промты пойдут без перевода", e)

_DEFAULT_SPACES = "multimodalart/Hunyuan-Video-1-5"
_DEFAULT_DEADLINE = 300.0

# Сколько сцен подряд должен провалить Space, чтобы считаться мёртвым.
_DEAD_STREAK = 2

# Motion-хвост: промт сцены описывает статичную картинку, I2V-модели
# нужен намёк на движение — иначе клип почти не двигается.
_MOTION_TAIL = ", gentle cartoon animation, subtle movement"


_MP4_MAGIC = b"ftyp"

# Лимит записей в кеше переводов. Батч обычно десятки сцен; 500 — с запасом
# на долгоживущий процесс и повторные прогоны с теми же промтами.
_PROMPT_EN_CACHE_MAX = 500



class HFAnimSkipped(Exception):
    """Оживление пропускается (нет токена, Space выключен, ошибка формата)."""




# ------------------------------------------------------------- промты EN

_PROMPT_EN_CACHE: "OrderedDict[str, str]" = OrderedDict()
# Кеш промтов общий для потоков-воркеров параллельного оживления сцен.
_PROMPT_EN_LOCK = threading.Lock()
# Сериализует сам вызов общего переводчика: потокобезопасность gs_llm.gpt не
# гарантирована, а два воркера с одинаковым промтом не должны платить дважды.
# Отдельный лок от _PROMPT_EN_LOCK: чтение кэша им не блокируется.
_PROMPT_EN_FETCH_LOCK = threading.Lock()


def _en_prompt(prompt: str) -> str:
    """Промт для I2V — только на английском.

    Wan2.2 и HunyuanVideo обучены на англоязычных промтах, а rewrite-модель
    Space — англоязычный LLM: русский текст она переосмысляет
    непредсказуемо, вплоть до подмены сцены. Русский промт сцены
    переводим на английский (один вызов gpt на сцену, LRU-кеш на процесс).
    При сбое перевода отдаём оригинал — оживление не должно падать.
    """
    p = (prompt or "").strip()
    if not p:
        return p
    with _PROMPT_EN_LOCK:
        cached = _PROMPT_EN_CACHE.get(p)
        if cached is not None:
            _PROMPT_EN_CACHE.move_to_end(p)
            return cached
    if gpt is None or translate_prompt_en is None:
        return p
    # Общий RU→EN переводчик (gs_llm.translate_prompt_en), тот же, что у
    # картинок; здесь — только кеш, motion-хвост и сериализация вызова.
    with _PROMPT_EN_FETCH_LOCK:
        # Double-checked locking: пока ждали лок перевода, тот же промт мог
        # уже перевести другой поток — второй вызов не нужен.
        with _PROMPT_EN_LOCK:
            cached = _PROMPT_EN_CACHE.get(p)
            if cached is not None:
                _PROMPT_EN_CACHE.move_to_end(p)
                return cached
        try:
            en = translate_prompt_en(p, kind="video", gpt_func=gpt)
        except Exception as e:
            log.warning("HF: перевод промта не удался (%s: %s) — шлю оригинал",
                        type(e).__name__, redact(str(e))[:80])
            return p
        if en and len(en) <= 1200:
            # Не дублируем motion-хвост, если модель его уже добавила.
            if _MOTION_TAIL.lower() not in en.lower():
                en = en + _MOTION_TAIL
            with _PROMPT_EN_LOCK:
                _PROMPT_EN_CACHE[p] = en
                _PROMPT_EN_CACHE.move_to_end(p)
                while len(_PROMPT_EN_CACHE) > _PROMPT_EN_CACHE_MAX:
                    _PROMPT_EN_CACHE.popitem(last=False)
            log.info("HF: промт переведён: %s", en[:120])
            return en
        log.warning("HF: перевод промта не удался/странный — шлю оригинал")
    return p


# ---------------------------------------------------------------- env



def _is_valid_mp4(path: str) -> bool:
    try:
        if os.path.getsize(path) < 1024:
            return False
        with open(path, "rb") as f:
            head = f.read(64)
    except OSError:
        return False
    return _MP4_MAGIC in head


def _spaces_list() -> list:
    """HF_I2V_SPACE → список Space. off/none → [] (HF отключён).

    Битые элементы (не owner/name) логируются и пропускаются. Если
    валидных нет, но в env было что-то кроме off/none — HFAnimSkipped.
    """
    return _hf_common._spaces_list(
        "HF_I2V_SPACE", _DEFAULT_SPACES, HFAnimSkipped,
        validator=lambda s: len(s.split("/")) == 2 and all(s.split("/")),
        strip_item_quotes=False,
    )


def _trusted_download_hosts() -> set:
    """Хосты настроенных Space (HF_I2V_SPACE или дефолт): только им можно
    передавать HF_TOKEN при скачивании результата.

    Источник — наша конфигурация, а не URL из ответа сервера: иначе чужой
    Space (или подменённый HF_I2V_SPACE) мог бы прислать ссылку на свой
    *.hf.space и получить токен. При битом HF_I2V_SPACE доверенных хостов
    нет — токен не отправляется.
    """
    try:
        return _hf_common._trusted_download_hosts(_spaces_list())
    except Exception as e:
        log.warning("HF: не удалось определить доверенные хосты Space (%s)", e)
        return set()



# ------------------------------------------------------------- download





_SAFE_OPENER = urllib.request.build_opener(_SafeRedirectHandler())


def _download_video(url: str, dst: str, token: str, retries: int = 2,
                    deadline_ts: Optional[float] = None) -> Optional[str]:
    """Скачать mp4 по HTTP URL."""
    if not _is_allowed_download_url(url):
        log.warning("HF: отклонён download URL недопустимого хоста: %s",
                    str(url)[:200])
        return None
    trusted_hosts = _trusted_download_hosts()
    url_host = (urlparse(url).hostname or "").lower().rstrip(".")
    tmp = dst + ".part"
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url)
            # Токен — только хосту настроенного Space (не любому *.hf.space).
            # Медиа с huggingface.co/hf.co или чужого Space скачиваем без него.
            if token and url_host in trusted_hosts:
                req.add_header("Authorization", f"Bearer {token}")
            with _SAFE_OPENER.open(req, timeout=120) as r, \
                    open(tmp, "wb") as f:
                shutil.copyfileobj(r, f, length=1 << 20)
            if not _is_valid_mp4(tmp):
                raise ValueError("не mp4")
            os.replace(tmp, dst)
            return dst
        except Exception as e:
            try:
                os.remove(tmp)
            except OSError:
                pass
            log.warning("HF: download попытка %d/%d не удалась (%s: %s)",
                        attempt + 1, retries + 1,
                        type(e).__name__, _mask(str(e)[:200], token))
            if attempt < retries:
                if deadline_ts is not None and deadline_ts - time.time() <= 3:
                    log.warning("HF: дедлайн истекает — повтор загрузки отменён")
                    return None
                time.sleep(3)
    return None


def _save_video_ref(video_ref, final_dst: str, token: str,
                    deadline_ts: Optional[float] = None) -> Optional[str]:
    """Сохранить видео из video_ref в final_dst.

    video_ref может быть:
      * HTTP URL — скачиваем;
      * FileData dict {"path": "..."} или {"url": "..."} — при необходимости
        достраиваем URL от базового адреса Space;
      * локальный путь (если Space расшарил файл);
      * data:video/mp4;base64,... — декодируем.
    """
    if isinstance(video_ref, dict):
        url = video_ref.get("url")
        path = video_ref.get("path")
        if url:
            return _download_video(url, final_dst, token,
                                   deadline_ts=deadline_ts)
        if path:
            # v12: явный warning — path из FileData указывает внутрь
            # контейнера Space, а не на локальную ФС. Если Space не отдал
            # url, скорее всего видео не сохранится.
            log.warning(
                "HF: FileData без url, path=%s — пробую как локальный путь",
                str(path)[:200],
            )
            video_ref = path
        else:
            log.warning("HF: FileData без url/path: %s",
                        str(video_ref)[:120])
            return None

    if not isinstance(video_ref, str):
        log.warning("HF: непонятный video_ref: %s",
                    str(video_ref)[:120])
        return None

    if video_ref.startswith("http"):
        return _download_video(video_ref, final_dst, token,
                               deadline_ts=deadline_ts)

    if video_ref.startswith("data:"):
        try:
            header, b64data = video_ref.split(",", 1)
            raw = base64.b64decode(b64data)
            with open(final_dst, "wb") as f:
                f.write(raw)
            if _is_valid_mp4(final_dst):
                return final_dst
            log.warning("HF: data:video не похож на mp4 — удаляю")
            try:
                os.remove(final_dst)
            except OSError:
                pass
            return None
        except Exception as e:
            log.warning("HF: data:-видео не декодировалось (%s: %s)",
                        type(e).__name__, redact(str(e))[:200])
            return None

    # Локальный путь от удалённого Space — подозрительно (может указывать
    # на любой файл runner'а), не копируем. Видео должно прийти по URL
    # разрешённого HF-хоста или data:.
    log.warning("HF: локальный path из Space отклонён: %s", str(video_ref)[:200])
    return None

    log.warning("HF: непонятный video_ref: %s", str(video_ref)[:120])
    return None


# ---------------------------------------------------------------- scene

def _scene_with_retry(client, img_path, prompt, deadline_ts, token,
                      stop_event=None):
    """Один цикл upload → call_generate с ретраями.

    HFQuotaExhausted не ретраится (квота — не transient).
    RuntimeError / сетевые сбои — до HF_RETRY попыток.
    Дедлайн проверяется между попытками.

    stop_event: необязательный threading.Event. Если он взведён (квота
    исчерпана другой сценой параллельного батча), новые попытки и повторы
    уже запущенной сцены не начинаются — сцена сразу возвращает None.

    v11: промт переводится на английский (_en_prompt).
    v12: убраны избыточные kwargs — _value_for читает значения из env.
    v13: stop_event — остановка ретраев при исчерпании квоты в параллели.
    """
    retries = _env_int("HF_RETRY", 2)
    delay = _env_float("HF_RETRY_DELAY", 5.0)
    last_err = None
    for attempt in range(retries + 1):
        if stop_event is not None and stop_event.is_set():
            log.info("HF: квота исчерпана — новых попыток для сцены не будет")
            return None
        if time.time() > deadline_ts:
            log.warning("HF: дедлайн истёк до попытки %d/%d",
                        attempt + 1, retries + 1)
            return None
        try:
            filedata = client.upload_file(img_path)
            video_ref = client.call_generate(
                deadline_ts=deadline_ts,
                input_image=filedata,
                prompt=_en_prompt(prompt) or "gentle cartoon animation, subtle movement",
            )
            return video_ref
        except HFQuotaExhausted:
            # квота — не transient, пробрасываем наверх
            raise
        except Exception as e:
            last_err = _mask(f"{type(e).__name__}: {str(e)[:200]}", token)
            log.warning("HF: попытка %d/%d не удалась (%s)",
                        attempt + 1, retries + 1, last_err)
            if attempt < retries:
                if stop_event is not None and stop_event.is_set():
                    log.info("HF: квота исчерпана — повтор сцены отменён")
                    return None
                if stop_event is not None:
                    # Ожидание прерывается сразу, как только квота исчерпана
                    # другой сценой: не спим впустую до конца HF_RETRY_DELAY.
                    stop_event.wait(delay)
                else:
                    time.sleep(delay)
    log.warning("HF: сцена исчерпала ретраи (%s)", last_err)
    return None


# ---------------------------------------------------------------- batch

# Минимальный остаток до абсолютного дедлайна пайплайна (с), с которым
# ещё имеет смысл создавать HTTP-клиент Space и начинать сцену.
_HF_PIPELINE_MIN_LEFT = 5.0


# Сколько сцен оживлять одновременно (env HF_ANIM_PARALLEL).
_HF_ANIM_PARALLEL_DEFAULT = 2
_HF_ANIM_PARALLEL_MAX = 4


def _hf_anim_parallel() -> int:
    """Число потоков-воркеров оживления HF из env HF_ANIM_PARALLEL.

    Дефолт 2; 1 — прежнее последовательное поведение; максимум 4.
    Нечисловое значение трактуется как дефолт, неположительное — как 1,
    слишком большое ограничивается максимумом.
    """
    try:
        n = int(_env_int("HF_ANIM_PARALLEL", _HF_ANIM_PARALLEL_DEFAULT))
    except (TypeError, ValueError):
        n = _HF_ANIM_PARALLEL_DEFAULT
    if n < 1:
        return 1
    return min(n, _HF_ANIM_PARALLEL_MAX)


def hf_animate_scenes_batch(items, out_dir, *, deadline_ts=None):
    """Батч-оживление через ZeroGPU Space (прямой HTTP к Gradio API).

    items: list[(image_path, prompt)]
    out_dir: куда сохранять scene{i}_anim.mp4
    Возвращает: list[str | None] длины len(items) — out[i] для items[i].

    Space из HF_I2V_SPACE пробуются по порядку. Space с _DEAD_STREAK
    подряд неоживлёнными сценами помечается мёртвым на этот прогон —
    сцены сразу идут на следующий Space (автопадение). Квота общая:
    при исчерпании новые сцены не начинаются, уже запущенные дожидаются,
    их результаты сохраняются.
    deadline_ts (опционально, epoch-секунды): абсолютный дедлайн пайплайна —
    при истёкшем/исходящем (< _HF_PIPELINE_MIN_LEFT с) не создаём новых
    клиентов и не начинаем сцены/повторы; дедлайн сцены не позже него.

    Сцены оживляются параллельно: число воркеров — env HF_ANIM_PARALLEL
    (дефолт 2, 1 — последовательно, максимум 4). Порядок результатов
    соответствует items. Общие dead/fail_streak/epoch/quota защищены Lock;
    у каждого потока свой GradioHttpClient на Space (httpx-клиент не
    разделяется между потоками). Если Space несколько и живой ещё не
    известен, первая сцена идёт отдельно (разведка) и задаёт last_ok,
    затем остальные сцены оживляются параллельно.

    v13: epoch-защита от запоздавших неудач, сбой конструктора клиента не
    убивает Space сразу, stop_event в _scene_with_retry (при квоте ретраи
    прекращаются сразу).
    """
    if not items:
        return []

    pipeline_deadline = deadline_ts
    if (pipeline_deadline is not None
            and pipeline_deadline - time.time() < _HF_PIPELINE_MIN_LEFT):
        raise HFAnimSkipped("дедлайн пайплайна истёк — HF-оживление не запускаю")

    spaces = _spaces_list()
    if not spaces:
        raise HFAnimSkipped("HF_I2V_SPACE пуст или отключён")

    token = get_secret("HF_TOKEN")
    if not token:
        raise HFAnimSkipped("нет HF_TOKEN")

    os.makedirs(out_dir, exist_ok=True)
    per_scene_sec = _env_float("HF_ANIM_DEADLINE_SEC", _DEFAULT_DEADLINE)
    force_reanimate = _env_bool("HF_FORCE_REANIMATE", False)
    workers = _hf_anim_parallel()
    out_paths: list[str | None] = [None] * len(items)

    # Общие структуры батча: воркеры обращаются к ним только под _lock.
    _lock = threading.Lock()
    # (thread_id, space) -> GradioHttpClient.
    # Свой клиент на поток и Space: httpx-клиент не делится между потоками.
    clients: dict[tuple[int, str], GradioHttpClient] = {}
    dead: set[str] = set()          # Space, помеченные мёртвыми на этот прогон
    fail_streak: dict[str, int] = {}  # space -> сколько сцен подряд не оживилось
    epoch: dict[str, int] = {}      # space -> поколение: растёт с каждым успехом
    last_ok: str | None = None      # последний успешный Space — первым на след. сценах
    quota_hit = threading.Event()   # квота исчерпана — новые сцены не начинаем
    expired_logged = False          # лог «дедлайн истёк» печатаем один раз

    log.info("HF: Space по порядку: %s",
             ", ".join(_hf_common.order_spaces(spaces)))
    log.info("HF: параллельное оживление: воркеров %d, сцен %d",
             workers, len(items))

    def _get_client(space):
        key = (threading.get_ident(), space)
        with _lock:
            # Уже поднятый этим потоком клиент отдаём сразу: успешная сцена
            # могла идти на Space, который другой поток успел пометить мёртвым.
            cached = clients.get(key)
            if cached is not None:
                return cached
            if space in dead:
                return None
        try:
            client = GradioHttpClient(space, token)
            log.info("HF: HTTP-клиент готов для Space %s", space)
        except Exception as e:
            # Одиночный сбой конструктора (таймаут fetch_info, Space ещё
            # просыпается) НЕ помечает Space мёртвым: это лишь неудача в
            # серии, а не приговор. None не кэшируем — повтор поднимет клиент.
            log.error("HF: Space %s: клиент не поднялся (%s: %s)",
                      space, type(e).__name__, _mask(str(e)[:160], token))
            return None
        with _lock:
            clients[key] = client
        return client

    def _pick_space(tried):
        """Следующий Space для сцены по актуальному порядку приоритета."""
        with _lock:
            ordered = _hf_common.order_spaces(
                spaces, last_ok=last_ok, dead=set(dead))
        for cand in ordered:
            if cand not in tried:
                return cand
        return None

    def _note_failure(space, *, log_dead, epoch_token=None):
        """Учесть неудачу Space; вернуть длину серии неудач подряд.

        epoch_token — поколение Space на момент старта сцены. Если Space
        с тех пор успел оживить другую сцену (поколение выросло), запоздавшая
        неудача старой сцены не относится к текущей серии и не учитывается
        (возвращается 0). Иначе две «старые» неудачи после успеха ложно
        пометили бы живой Space мёртвым.
        """
        with _lock:
            if epoch_token is not None and epoch.get(space, 0) != epoch_token:
                return 0
            streak = fail_streak.get(space, 0) + 1
            fail_streak[space] = streak
            became_dead = streak >= _DEAD_STREAK
            if became_dead:
                dead.add(space)
        if became_dead and log_dead:
            log.warning("HF: Space %s помечен мёртвым — сцены уходят на следующий по списку",
                        space)
        return streak

    def _note_success(space):
        nonlocal last_ok
        with _lock:
            fail_streak.pop(space, None)
            # Успех возвращает Space в строй, даже если другая параллельная
            # сцена только что довела серию неудач до порога; новое поколение
            # отсекает запоздавшие неудачи сцен, стартовавших до успеха.
            dead.discard(space)
            epoch[space] = epoch.get(space, 0) + 1
            last_ok = space

    def _note_quota(i, exc):
        """Зафиксировать исчерпание квоты (один лог на батч)."""
        with _lock:
            first = not quota_hit.is_set()
            quota_hit.set()
        if first:
            log.error(
                "HF: дневная квота ZeroGPU исчерпана (%s) — новые сцены не запускаю "
                "(сцена %d и дальше), уже запущенные дожидаюсь. Квота общая для всех "
                "Space и обновится через 24 ч после первого обращения к GPU.",
                _mask(str(exc)[:120], token), i,
            )

    def _log_expired(i):
        nonlocal expired_logged
        with _lock:
            if expired_logged:
                return
            expired_logged = True
        log.warning("HF: дедлайн пайплайна истёк — сцены %d..%d останутся статичными",
                    i, len(items) - 1)

    def _animate_inner(i, img_path, prompt, final_dst):
        if quota_hit.is_set():
            return None
        if (pipeline_deadline is not None
                and pipeline_deadline - time.time() < _HF_PIPELINE_MIN_LEFT):
            _log_expired(i)
            return None
        if not os.path.exists(img_path):
            log.warning("HF: сцена %d — нет входного изображения %s",
                        i, img_path)
            return None
        log.info("HF: сцена %d", i)
        t0 = time.time()
        tried: set[str] = set()
        client_fails: dict[str, int] = {}  # space -> сколько раз у сцены не поднялся клиент
        while True:
            if quota_hit.is_set():
                return None
            space = _pick_space(tried)
            if space is None:
                return None
            with _lock:
                scene_epoch = epoch.get(space, 0)
            if (pipeline_deadline is not None
                    and pipeline_deadline - time.time() < _HF_PIPELINE_MIN_LEFT):
                log.warning("HF: дедлайн пайплайна истёк — сцена %d пропущена", i)
                return None
            client = _get_client(space)
            if client is None:
                # Клиент не поднялся — это неудача Space, а не сцены: считаем
                # её в серию неудач. Здесь epoch-фильтр НЕ применяется: сбой
                # конструктора у этого потока не опровергается успехом другого
                # потока, иначе цикл «снова тот же Space» мог не завершиться.
                _note_failure(space, log_dead=True)
                # Страховка от чередования «сбой конструктора / чужой успех
                # сбрасывает серию»: не больше _DEAD_STREAK попыток подъёма
                # клиента на Space в рамках одной сцены.
                client_fails[space] = client_fails.get(space, 0) + 1
                if client_fails[space] >= _DEAD_STREAK:
                    tried.add(space)
                continue
            tried.add(space)
            # Квота могла быть исчерпана другой сценой, пока поднимался клиент
            # или выбирался Space: новую GPU-задачу уже не запускаем.
            if quota_hit.is_set():
                return None
            scene_deadline = time.time() + per_scene_sec
            if pipeline_deadline is not None:
                scene_deadline = min(scene_deadline, float(pipeline_deadline))
            if scene_deadline - time.time() < _HF_PIPELINE_MIN_LEFT:
                log.warning("HF: дедлайн истёк — сцена %d пропущена", i)
                return None
            log.info("HF: сцена %d, Space %s", i, space)
            try:
                video_ref = _scene_with_retry(
                    client, img_path, prompt, scene_deadline, token,
                    stop_event=quota_hit)
            except HFQuotaExhausted as e:
                _note_quota(i, e)
                return None
            if video_ref is None:
                streak = _note_failure(space, log_dead=True,
                                       epoch_token=scene_epoch)
                log.error("HF: сцена %d не оживлена в %s за %.0f с "
                          "(серия неудач: %d/%d)",
                          i, space, time.time() - t0, streak, _DEAD_STREAK)
                continue  # пробуем следующий Space для этой сцены
            saved = _save_video_ref(video_ref, final_dst, token,
                                    deadline_ts=scene_deadline)
            if saved:
                _note_success(space)
                log.info("HF: сцена %d готова за %.0f с → %s",
                         i, time.time() - t0, saved)
                return saved
            log.error("HF: сцена %d: video_ref не сохранился (%s)",
                      i, str(video_ref)[:120])
            _note_failure(space, log_dead=True, epoch_token=scene_epoch)

    def _animate_one(i, img_path, prompt):
        """Оживить одну сцену; вернуть путь к клипу или None.

        Исключение в сцене не должно ронять батч: логируем и отдаём None.
        """
        try:
            final_dst = os.path.join(out_dir, f"scene{i}_anim.mp4")
            if not force_reanimate and _is_valid_mp4(final_dst):
                log.info("HF: сцена %d уже готова — пропускаю (%s)",
                         i, final_dst)
                return final_dst
            return _animate_inner(i, img_path, prompt, final_dst)
        except HFQuotaExhausted as e:
            _note_quota(i, e)
            return None
        except Exception as e:
            log.error("HF: сцена %d — непредвиденная ошибка (%s: %s)",
                      i, type(e).__name__, _mask(str(e)[:200], token))
            return None

    try:
        pending = []
        for i, (img_path, prompt) in enumerate(items):
            final_dst = os.path.join(out_dir, f"scene{i}_anim.mp4")
            if not force_reanimate and _is_valid_mp4(final_dst):
                log.info("HF: сцена %d уже готова — пропускаю (%s)",
                         i, final_dst)
                out_paths[i] = final_dst
            else:
                pending.append((i, img_path, prompt))

        if workers <= 1 or len(pending) <= 1:
            # HF_ANIM_PARALLEL=1 (или одна сцена) — прежний последовательный
            # путь в текущем потоке, без пула.
            for i, img_path, prompt in pending:
                saved = _animate_one(i, img_path, prompt)
                if saved:
                    out_paths[i] = saved
        else:
            # Пока живой Space не известен, не шлём несколько сцен на один и тот
            # же непроверенный Space: первая сцена идёт отдельно и задаёт
            # last_ok, остальные — параллельно через пул воркеров.
            if len(spaces) > 1 and last_ok is None and pending:
                i, img_path, prompt = pending.pop(0)
                saved = _animate_one(i, img_path, prompt)
                if saved:
                    out_paths[i] = saved
            if pending:
                with ThreadPoolExecutor(max_workers=workers,
                                        thread_name_prefix="hf-anim") as pool:
                    futures = [pool.submit(_animate_one, i, img_path, prompt)
                               for i, img_path, prompt in pending]
                    for (i, _img, _prompt), fut in zip(pending, futures, strict=True):
                        try:
                            saved = fut.result()
                        except Exception as e:
                            log.error("HF: сцена %d — поток завершился с ошибкой (%s: %s)",
                                      i, type(e).__name__, _mask(str(e)[:200], token))
                            saved = None
                        if saved:
                            out_paths[i] = saved
    finally:
        # Клиенты закрываем после завершения всех потоков-воркеров.
        with _lock:
            to_close = [c for c in clients.values() if c is not None]
            clients.clear()
        for c in to_close:
            try:
                c.close()
            except Exception as e:
                log.debug("HF: ошибка закрытия HTTP-клиента: %s", e)

    ok_n = sum(1 for p in out_paths if p)
    log.info("HF: итого клипов %d из %d (мёртвые Space: %s)",
             ok_n, len(items), ", ".join(sorted(dead)) or "нет")
    return out_paths


# ---------- самопроверка (python gs_hf_animate.py --self-test) ----------

def _self_test_download_auth(verbose=True):
    """Локальная проверка: HF_TOKEN допустим только для хостов настроенных Space."""
    old = get_raw("HF_I2V_SPACE")
    failures = []
    try:
        os.environ["HF_I2V_SPACE"] = "owner/name,Second/Other-Space"
        trusted = _trusted_download_hosts()
        if "owner-name.hf.space" not in trusted:
            failures.append("нет хоста owner-name.hf.space")
        if "second-other-space.hf.space" not in trusted:
            failures.append("нет хоста second-other-space.hf.space")
        if "attacker.hf.space" in trusted:
            failures.append("чужой *.hf.space попал в доверенные")
        if not _is_allowed_download_url("https://owner-name.hf.space/file.mp4"):
            failures.append("URL настроенного Space отклонён")
        if not _is_allowed_download_url("https://huggingface.co/x/file.mp4"):
            failures.append("URL huggingface.co отклонён")
        if _is_allowed_download_url("http://owner-name.hf.space/file.mp4"):
            failures.append("http-URL не отклонён")
        if _is_allowed_download_url("https://owner-name.hf.space.evil.com/file.mp4"):
            failures.append("суффиксная подделка хоста не отклонена")

        os.environ["HF_I2V_SPACE"] = "off"
        if _trusted_download_hosts():
            failures.append("при HF_I2V_SPACE=off доверенные хосты не пусты")

        os.environ.pop("HF_I2V_SPACE", None)
        default_trusted = _trusted_download_hosts()
        if _space_hosts(_spaces_list()) != default_trusted:
            failures.append("дефолтный Space не в доверенных хостах")
    finally:
        if old is None:
            os.environ.pop("HF_I2V_SPACE", None)
        else:
            os.environ["HF_I2V_SPACE"] = old
    if verbose:
        if failures:
            print("gs_hf_animate download-auth self-test: FAIL")
            for f in failures:
                print(f"  FAIL: {f}")
        else:
            print("gs_hf_animate download-auth self-test: OK")
    return not failures


if __name__ == "__main__":
    import sys
    if "--self-test" in sys.argv:
        raise SystemExit(0 if _self_test_download_auth() else 1)
