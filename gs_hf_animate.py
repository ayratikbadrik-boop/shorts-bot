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
#   * Промт для I2V собирается в generate_short.py (этап 4) на русском:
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
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from typing import Optional
from urllib.parse import urlparse

from gs_redact import redact
from gs_settings import get_raw, get_secret
import gs_hf_common as _hf_common
from gs_gradio_client import (  # noqa: F401  (реэкспорт: gs_hf_animate.GradioHttpClient)
    GradioHttpClient,
    HFQuotaExhausted,
    _clamp,
    _env_bool,
    _env_float,
    _env_int,
    _mime_for,
)
from gs_hf_common import (  # noqa: F401  (реэкспорт для патчей тестов)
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

try:
    from gs_llm import gpt, translate_prompt_en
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
    cached = _PROMPT_EN_CACHE.get(p)
    if cached is not None:
        _PROMPT_EN_CACHE.move_to_end(p)
        return cached
    if gpt is None or translate_prompt_en is None:
        return p
    # Общий RU→EN переводчик (gs_llm.translate_prompt_en), тот же, что у
    # картинок; здесь — только кеш и motion-хвост.
    en = translate_prompt_en(p, kind="video", gpt_func=gpt)
    if en and len(en) <= 1200:
        # Не дублируем motion-хвост, если модель его уже добавила.
        if _MOTION_TAIL.lower() not in en.lower():
            en = en + _MOTION_TAIL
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

def _scene_with_retry(client, img_path, prompt, deadline_ts, token):
    """Один цикл upload → call_generate с ретраями.

    HFQuotaExhausted не ретраится (квота — не transient).
    RuntimeError / сетевые сбои — до HF_RETRY попыток.
    Дедлайн проверяется между попытками.

    v11: промт переводится на английский (_en_prompt).
    v12: убраны избыточные kwargs — _value_for читает значения из env.
    """
    retries = _env_int("HF_RETRY", 2)
    delay = _env_float("HF_RETRY_DELAY", 5.0)
    last_err = None
    for attempt in range(retries + 1):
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
                left = deadline_ts - time.time()
                if left <= delay:
                    log.warning("HF: дедлайн истекает через %.0f с — пауза "
                                "%.0f с и повтор отменены", left, delay)
                    return None
                time.sleep(delay)
    log.warning("HF: сцена исчерпала ретраи (%s)", last_err)
    return None


# ---------------------------------------------------------------- batch

# Минимальный остаток до абсолютного дедлайна пайплайна (с), с которым
# ещё имеет смысл создавать HTTP-клиент Space и начинать сцену.
_HF_PIPELINE_MIN_LEFT = 5.0


def hf_animate_scenes_batch(items, out_dir, *, deadline_ts=None):
    """Батч-оживление через ZeroGPU Space (прямой HTTP к Gradio API).

    items: list[(image_path, prompt)]
    out_dir: куда сохранять scene{i}_anim.mp4
    Возвращает: list[str | None] длины len(items).

    Space из HF_I2V_SPACE пробуются по порядку. Space с _DEAD_STREAK
    подряд неоживлёнными сценами помечается мёртвым на этот прогон —
    сцены сразу идут на следующий Space (автопадение). Квота общая:
    при исчерпании батч останавливается полностью.
    deadline_ts (опционально, epoch-секунды): абсолютный дедлайн пайплайна —
    при истёкшем/исходящем (< _HF_PIPELINE_MIN_LEFT с) не создаём новых
    клиентов и не начинаем сцены/повторы; дедлайн сцены не позже него.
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
    out_paths = [None] * len(items)

    clients = {}        # space -> GradioHttpClient | None (не поднялся)
    dead = set()        # Space, помеченные мёртвыми на этот прогон
    fail_streak = {}    # space -> сколько сцен подряд не оживилось
    pipeline_expired = False
    last_ok = None      # последний успешный Space — первым на след. сценах

    log.info("HF: Space по порядку: %s",
             ", ".join(_hf_common.order_spaces(spaces)))

    def _get_client(space):
        if space not in clients:
            try:
                clients[space] = GradioHttpClient(space, token)
                log.info("HF: HTTP-клиент готов для Space %s", space)
            except Exception as e:
                log.error("HF: Space %s не поднялся (%s: %s)",
                          space, type(e).__name__, _mask(str(e)[:160], token))
                clients[space] = None
                dead.add(space)
        return clients[space]

    try:
        for i, (img_path, prompt) in enumerate(items):
            final_dst = os.path.join(out_dir, f"scene{i}_anim.mp4")

            if not force_reanimate and _is_valid_mp4(final_dst):
                log.info("HF: сцена %d уже готова — пропускаю (%s)",
                         i, final_dst)
                out_paths[i] = final_dst
                continue

            if pipeline_deadline is not None and (
                    pipeline_deadline - time.time() < _HF_PIPELINE_MIN_LEFT):
                log.warning("HF: дедлайн пайплайна истёк — сцены %d..%d "
                            "останутся статичными", i, len(items) - 1)
                pipeline_expired = True
                break

            if not os.path.exists(img_path):
                log.warning("HF: сцена %d — нет входного изображения %s",
                            i, img_path)
                continue

            log.info("HF: сцена %d", i)
            t0 = time.time()

            for space in _hf_common.order_spaces(
                    spaces, last_ok=last_ok, dead=dead):
                if space in dead:
                    continue
                if pipeline_deadline is not None and (
                        pipeline_deadline - time.time() < _HF_PIPELINE_MIN_LEFT):
                    log.warning("HF: дедлайн пайплайна истёк — сцена %d "
                                "пропущена", i)
                    pipeline_expired = True
                    break
                client = _get_client(space)
                if client is None:
                    continue

                scene_deadline = time.time() + per_scene_sec
                if pipeline_deadline is not None:
                    scene_deadline = min(scene_deadline, float(pipeline_deadline))
                    if scene_deadline - time.time() < _HF_PIPELINE_MIN_LEFT:
                        log.warning("HF: дедлайн пайплайна истёк — сцена %d "
                                    "пропущена", i)
                        pipeline_expired = True
                        break
                log.info("HF: сцена %d, Space %s", i, space)

                try:
                    video_ref = _scene_with_retry(
                        client, img_path, prompt, scene_deadline, token
                    )
                except HFQuotaExhausted as e:
                    log.error(
                        "HF: дневная квота ZeroGPU исчерпана (%s) — сцены "
                        "%d..%d останутся статичными. Квота общая для всех "
                        "Space и обновится через 24 ч после первого "
                        "обращения к GPU.",
                        _mask(str(e)[:120], token), i, len(items) - 1,
                    )
                    return out_paths  # дальше по Space идти бессмысленно

                if video_ref is None:
                    fail_streak[space] = fail_streak.get(space, 0) + 1
                    log.error("HF: сцена %d не оживлена в %s за %.0f с "
                              "(серия неудач: %d/%d)",
                              i, space, time.time() - t0,
                              fail_streak[space], _DEAD_STREAK)
                    if fail_streak[space] >= _DEAD_STREAK:
                        dead.add(space)
                        log.warning("HF: Space %s помечен мёртвым — "
                                    "сцены уходят на следующий по списку",
                                    space)
                    continue  # пробуем следующий Space для этой сцены

                saved = _save_video_ref(video_ref, final_dst, token,
                                        deadline_ts=scene_deadline)
                if saved:
                    out_paths[i] = saved
                    fail_streak.pop(space, None)
                    last_ok = space
                    log.info("HF: сцена %d готова за %.0f с → %s",
                             i, time.time() - t0, saved)
                    break
                else:
                    log.error("HF: сцена %d: video_ref не сохранился (%s)",
                              i, str(video_ref)[:120])
                    fail_streak[space] = fail_streak.get(space, 0) + 1
                    if fail_streak[space] >= _DEAD_STREAK:
                        dead.add(space)
            if pipeline_expired:
                break
    finally:
        for c in clients.values():
            if c is not None:
                try:
                    c.close()
                except Exception:
                    pass

    ok_n = sum(1 for p in out_paths if p)
    log.info("HF: итого клипов %d из %d (мёртвые Space: %s)",
             ok_n, len(items), ", ".join(dead) or "нет")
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
