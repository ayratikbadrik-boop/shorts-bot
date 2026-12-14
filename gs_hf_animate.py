# -*- coding: utf-8 -*-
# gs_hf_animate.py — батч-оживление через Hugging Face ZeroGPU Space.
#
# Space по умолчанию: multimodalart/Hunyuan-Video-1-5 (HunyuanVideo 1.5 I2V).
# Через gradio_client: submit() + polling + deadline, обработка HTTP URL,
# валидация mp4 по magic-байтам, маскирование токена в логах.
#
# Один HF_TOKEN (PRO: 40 мин GPU/день). 6 сцен ≈ 12–18 мин квоты,
# 36 сцен — впритык к дневной квоте, разбивайте на два прогона (resume
# подхватит готовое).
#
# Контракт совпадает с gs_kaggle.animate_scenes_batch:
#   hf_animate_scenes_batch(items, out_dir) -> list[str | None]
#
# HF_I2V_SPACE:
#   * не задана        → _DEFAULT_SPACE (HunyuanVideo 1.5);
#   * off/no/0/false   → HFAnimSkipped (пайплайн уйдёт на Kaggle/статику);
#   * пустая строка    → как «не задана», тоже _DEFAULT_SPACE;
#   * owner/name       → используется как есть.
#   Мусор без "/" (например, "in") → HFAnimSkipped с понятным сообщением
#   вместо 404 от Hugging Face.
#
# v6 (2026-12-14) — переход на HunyuanVideo 1.5 I2V:
#   * api_name="/generate" (было "/generate_video" у Wan);
#   * параметры Hunyuan: length (кадры), steps, shift, seed, guidance,
#     do_rewrite (вместо duration_seconds / guidance_scale*);
#   * result — кортеж (video, actual_prompt_used) → _extract_video
#     рекурсивно достаёт video и понимает dict-обёртки gradio.File;
#   * _make_client: сначала token=, потом hf_token= (новые gradio_client);
#   * валидация формата owner/name в _resolve_space (защита от "in");
#   * env HF_LENGTH / HF_STEPS / HF_SHIFT / HF_SEED / HF_GUIDANCE /
#     HF_DO_REWRITE — все параметры Hunyuan настраиваются без правок кода.
#
# v5 (сохранено):
#   * _make_client НЕ уходит в аноним молча — HFAnimSkipped;
#   * недоступный Space → break батч целиком;
#   * quota-ошибка ловится и в job.result() через str(result);
#   * resume: готовые scene{i}_anim.mp4 не перегенерируются
#     (HF_FORCE_REANIMATE=1 — принудительно заново);
#   * клиент один на батч, close() в finally; handshake в дедлайне сцены 0.
#
# ВАЖНО: HF_TOKEN — токен PRO-аккаунта (квота считается по токену).

import logging
import os
import shutil
import time
import urllib.request

log = logging.getLogger(__name__)

_DEFAULT_SPACE = "multimodalart/Hunyuan-Video-1-5"
_DEFAULT_DEADLINE = 300.0   # Hunyuan на ZeroGPU: 2–3 мин/сцену + запас
_SUBMIT_RETRIES = 2
_SUBMIT_RETRY_DELAY = 5.0

_OFF_VALUES = ("off", "no", "0", "false")

_QUOTA_MARKERS = (
    "exceeded your gpu quota",
    "gpu quota",
    "out of gpu",
    "quota exceeded",
)
_MP4_MAGIC = b"ftyp"


class HFAnimSkipped(Exception):
    """HF_TOKEN не задан, HF_I2V_SPACE=off, кривой формат Space
    или PRO-токен не пробрасывается — оживление пропускается."""


class HFQuotaExhausted(Exception):
    """Дневная квота ZeroGPU исчерпана — батч прерывается досрочно."""


# ---------------------------------------------------------------- env

def _env_float(name, default):
    raw = (os.getenv(name) or "").strip().strip('"').strip("'")
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        log.warning("%s=%r не число — использую %s", name, raw, default)
        return default


def _env_int(name, default):
    raw = (os.getenv(name) or "").strip().strip('"').strip("'")
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        log.warning("%s=%r не число — использую %s", name, raw, default)
        return default


def _env_bool(name, default=False):
    raw = (os.getenv(name) or "").strip().strip('"').strip("'").lower()
    if not raw:
        return default
    if raw in ("1", "on", "yes", "true"):
        return True
    if raw in ("0", "off", "no", "false"):
        return False
    log.warning("%s=%r не bool — использую %s", name, raw, default)
    return default


# ------------------------------------------------------------- helpers

def _mask(s, token):
    if token and token in s:
        return s.replace(token, "***")
    return s


def _import_handle_file():
    try:
        from gradio_client import handle_file
        return handle_file
    except ImportError:
        pass
    try:
        from gradio_client.utils import handle_file
        return handle_file
    except ImportError:
        pass
    return None


_HANDLE_FILE = None


def _get_handle_file():
    global _HANDLE_FILE
    if _HANDLE_FILE is None:
        _HANDLE_FILE = _import_handle_file()
    return _HANDLE_FILE


def _is_quota_error(msg):
    low = (msg or "").lower()
    return any(m in low for m in _QUOTA_MARKERS)


def _is_valid_mp4(path):
    try:
        if os.path.getsize(path) < 1024:
            return False
        with open(path, "rb") as f:
            head = f.read(64)
    except OSError:
        return False
    return _MP4_MAGIC in head


def _extract_video(result):
    """Достать видео из ответа Space.

    HunyuanVideo 1.5 возвращает (video, actual_prompt_used) — кортеж из
    двух элементов, video — filepath (str) или dict от gradio.File.
    Wan возвращал list/tuple/str/dict. Рекурсивно разворачиваем.
    """
    if isinstance(result, (list, tuple)):
        if not result:
            return None
        return _extract_video(result[0])
    if isinstance(result, dict):
        return (result.get("video")
                or result.get("path")
                or result.get("url"))
    return result


# ---------------------------------------------------------------- client

def _make_client(space, token):
    """Клиент один на батч.

    Токен обязателен: если ни token=, ни hf_token= не приняты этой
    версией gradio_client — HFAnimSkipped, а не тихий аноним (иначе
    сожжём чужую IP-квоту вместо PRO).
    """
    from gradio_client import Client

    assert token, "token проверен в hf_animate_scenes_batch"

    last_err = None
    # gradio_client 2.x: token=; 1.x: hf_token=. Пробуем оба.
    for kw in ({"token": token}, {"hf_token": token}):
        try:
            return Client(space, **kw)
        except TypeError as e:
            last_err = e
            continue
    log.error(
        "HF: gradio_client не принял ни token=, ни hf_token= (%s) — "
        "PRO-квота НЕ пробрасывается. Проверьте версию gradio_client",
        _mask(str(last_err)[:120], token) if last_err else "нет ошибки",
    )
    raise HFAnimSkipped(
        "gradio_client не пробрасывает HF_TOKEN — PRO-квота недоступна"
    )


def _submit_with_retry(client, kwargs, token, deadline_ts):
    last_err = None
    for attempt in range(_SUBMIT_RETRIES + 1):
        if time.time() > deadline_ts:
            log.warning("HF: дедлайн истёк до submit — отменяю")
            return None
        try:
            return client.submit(**kwargs)
        except Exception as e:
            last_err = _mask(f"{type(e).__name__}: {str(e)[:200]}", token)
            if _is_quota_error(str(e)):
                raise HFQuotaExhausted(str(e)[:200]) from e
            log.warning("HF: submit попытка %d/%d не удалась (%s)",
                        attempt + 1, _SUBMIT_RETRIES + 1, last_err)
            if attempt < _SUBMIT_RETRIES:
                time.sleep(_SUBMIT_RETRY_DELAY)
    log.warning("HF: submit исчерпал ретраи (%s)", last_err)
    return None


# ------------------------------------------------------------- download

def _download_video(url, dst, token, retries=2):
    """Скачать mp4 атомарно (через .part) + валидация magic-байтов."""
    tmp = dst + ".part"
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(url, timeout=120) as r, \
                    open(tmp, "wb") as f:
                shutil.copyfileobj(r, f, length=1 << 20)
            if not _is_valid_mp4(tmp):
                raise ValueError("не похож на mp4")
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
                time.sleep(3)
    return None


# ---------------------------------------------------------- space call

def _call_space(client, token, img_path, prompt, deadline_ts, out_filename):
    """Один вызов HunyuanVideo 1.5: submit + poll + download.

    HFQuotaExhausted — если квота кончилась в submit, в result или в теле
    результата. None — любая другая ошибка сцены.
    """
    if not os.path.exists(img_path):
        log.warning("HF: входного изображения нет: %s", img_path)
        return None

    handle_file = _get_handle_file()
    if handle_file is None:
        log.warning("HF: handle_file не найден в gradio_client — пропускаю")
        return None

    # Параметры HunyuanVideo 1.5 (см. view_api):
    #   input_image, prompt, length, steps, shift, seed, guidance,
    #   do_rewrite → (result: Video, actual_prompt_used: str)
    # length — КАДРЫ (61 кадр ≈ 3.8 с при 16 fps), не секунды.
    submit_kwargs = dict(
        input_image=handle_file(img_path),
        prompt=prompt or "gentle cartoon animation, subtle movement",
        length=_env_float("HF_LENGTH", 61),
        steps=_env_int("HF_STEPS", 6),
        shift=_env_float("HF_SHIFT", 5.0),
        seed=_env_int("HF_SEED", -1),
        guidance=_env_float("HF_GUIDANCE", 1.0),
        do_rewrite=_env_bool("HF_DO_REWRITE", True),
        api_name="/generate",
    )

    job = _submit_with_retry(client, submit_kwargs, token, deadline_ts)
    if job is None:
        return None

    while not job.done():
        if time.time() > deadline_ts:
            log.warning("HF: дедлайн истёк до завершения job — отменяю")
            try:
                job.cancel()
            except Exception:
                pass
            return None
        time.sleep(2)

    try:
        result = job.result()
    except Exception as e:
        if _is_quota_error(str(e)):
            raise HFQuotaExhausted(str(e)[:200]) from e
        log.warning("HF: job.result() упал (%s)",
                    _mask(f"{type(e).__name__}: {str(e)[:200]}", token))
        return None

    # Space может вернуть квоту как dict {"error": "..."} вместо raise.
    if _is_quota_error(str(result)):
        raise HFQuotaExhausted(str(result)[:200])

    video = _extract_video(result)

    if isinstance(video, str) and video.startswith("http"):
        return _download_video(video, out_filename, token)

    if isinstance(video, str) and os.path.exists(video):
        shutil.copy(video, out_filename)
        if not _is_valid_mp4(out_filename):
            log.warning("HF: скопированный файл не похож на mp4: %s",
                        out_filename)
            try:
                os.remove(out_filename)
            except OSError:
                pass
            return None
        return out_filename

    log.warning("HF: непонятный результат Space: %r", video)
    return None


# ------------------------------------------------------------- resolve

def _resolve_space():
    raw = os.getenv("HF_I2V_SPACE")
    if raw is None:
        return _DEFAULT_SPACE
    space = raw.strip().strip('"').strip("'")
    if space.lower() in _OFF_VALUES:
        raise HFAnimSkipped(f"HF_I2V_SPACE={raw!r} — HF отключён")
    if not space:
        return _DEFAULT_SPACE
    # Space-имя: owner/name, оба непустые, без пробелов.
    parts = space.split("/")
    if (len(parts) != 2 or not parts[0] or not parts[1]
            or any(" " in p for p in parts)):
        raise HFAnimSkipped(
            f"HF_I2V_SPACE={raw!r} — не похоже на owner/name "
            f"(ожидается, например, 'multimodalart/Hunyuan-Video-1-5')"
        )
    return space


# ---------------------------------------------------------------- batch

def hf_animate_scenes_batch(items, out_dir):
    """Батч-оживление через HF Space (по умолчанию HunyuanVideo 1.5).

    items: list[(image_path, prompt)]
    out_dir: куда сохранять scene{i}_anim.mp4
    Возвращает: list[str | None] длины len(items).

    На каждую сцену свой дедлайн HF_ANIM_DEADLINE_SEC (по умолчанию 300 с),
    включающий handshake клиента на сцене 0. Упавшая сцена → None,
    пайплайн идёт дальше без падения.

    Resume: если scene{i}_anim.mp4 уже существует и валиден — сцена
    пропускается. HF_FORCE_REANIMATE=1 — перегенерировать.

    Исчерпание квоты ZeroGPU → оставшиеся сцены сразу None + лог:
    квота обновится через 24 ч после первого обращения к GPU.

    HF_TOKEN не пробрасывается в gradio_client или Space-имя кривое
    → HFAnimSkipped (пайплайн уйдёт на Kaggle/статику).
    """
    if not items:
        return []

    space = _resolve_space()

    token = (os.getenv("HF_TOKEN") or "").strip()
    if not token:
        raise HFAnimSkipped("нет HF_TOKEN")

    os.makedirs(out_dir, exist_ok=True)
    per_scene_sec = _env_float("HF_ANIM_DEADLINE_SEC", _DEFAULT_DEADLINE)
    force_reanimate = _env_bool("HF_FORCE_REANIMATE", False)
    out_paths = [None] * len(items)

    client = None
    try:
        for i, (img_path, prompt) in enumerate(items):
            final_dst = os.path.join(out_dir, f"scene{i}_anim.mp4")

            # Resume: валидный готовый файл не перегенерируем.
            if not force_reanimate and _is_valid_mp4(final_dst):
                log.info("HF: сцена %d уже готова — пропускаю (%s)",
                         i, final_dst)
                out_paths[i] = final_dst
                continue

            deadline_ts = time.time() + per_scene_sec
            log.info("HF: сцена %d, Space %s", i, space)
            t0 = time.time()

            if client is None:
                t_c = time.time()
                try:
                    client = _make_client(space, token)
                except HFAnimSkipped:
                    raise
                except Exception as e:
                    log.error(
                        "HF: клиент не создан (%s: %s) — батч прерывается, "
                        "остальные сцены пойдут статикой",
                        type(e).__name__, _mask(str(e)[:200], token),
                    )
                    break
                log.info("HF: клиент создан за %.1f с", time.time() - t_c)

            try:
                result = _call_space(client, token, img_path, prompt,
                                     deadline_ts, final_dst)
            except HFQuotaExhausted as e:
                log.error(
                    "HF: дневная квота ZeroGPU исчерпана (%s) — сцены %d..%d "
                    "останутся статичными. Квота обновится через 24 ч после "
                    "первого обращения к GPU; до обновления канал не трогать",
                    _mask(str(e)[:120], token), i, len(items) - 1,
                )
                break
            except Exception as e:
                log.warning("HF: сцена %d упала целиком (%s: %s)",
                            i, type(e).__name__,
                            _mask(str(e)[:200], token))
                result = None

            if result and os.path.exists(result):
                out_paths[i] = result
                log.info("HF: сцена %d готова за %.0f с → %s",
                         i, time.time() - t0, result)
            else:
                log.error("HF: сцена %d не оживлена за %.0f с",
                          i, time.time() - t0)
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    ok_n = sum(1 for p in out_paths if p)
    log.info("HF: итого клипов %d из %d", ok_n, len(items))
    return out_paths
