# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)
#
# Правки этого прохода (v8, 2026-12-14):
# 1. Сцена подстраивается под голос: _prepare_audio возвращает
#    dur = длительность озвучки + SCENE_TAIL_SEC. Голос больше НЕ
#    обрезается и НЕ масштабируется — сцена живёт столько, сколько
#    говорит TTS, переход происходит после конца речи. Общий бюджет
#    ≤60 с держится словесным бюджетом в gs_script.py, а не обрезкой.
# 2. SCENE_HARD_CAP (env) — аварийный потолок одной сцены, по умолчанию
#    выключен (0). Штатная защита от перелимита — бюджет слов.
#
# Правки предыдущих проходов (сохранено):
# 1. _sanitize_prompt: добавлен .strip() в конце — после удаления годов
#    оставались ведущие/хвостовые пробелы (re.sub(r"\s{2,}") их не ловит).
# 2. Добавлен reset_still_motion_fails() — для тестов и длительных процессов.
# 3. _prepare_audio: в except вычищаются осиротевшие vo*.wav/mp3.
# 4. _try_kaggle_anim / _try_space_anim вынесены из animate_first_scene
#    (удалены в v8.1 как мёртвый код — см. п. 9).
# 5. _tease_from_timing вынесена из _build_overlays и build_anim_clip.
# 6. _zoompan_base_ffmpeg вынесена из _zoompan_base.
# 7. USE_KAGGLE объявлен в gs_config; в gs_clips импорт удалён в v8.1
#    вместе с legacy-путём оживления (см. п. 9).
# 8. KENBURNS_FADE = 0.0 — оставлено для обратной совместимости, но
#    константа НИГДЕ не используется. В workflow v4 env KENBURNS_FADE
#    закомментирован. Если хочешь реально управлять fade — нужно
#    применить vfx.fadein/fadeout к base-клипу в _build_base_video.
# 9. Удалён мёртвый legacy-путь «Оживление первой сцены»:
#    _log_raw_response, _try_kaggle_anim, _try_space_anim,
#    animate_first_scene. Никто в репозитории их не вызывал (пайплайн
#    использует batch-оживление gs_hf_animate / gs_kaggle); вместе с ними
#    ушли urlopen по произвольному URL, shutil.copy локального пути из
#    ответа Space и зависимость от gradio_client.

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import numpy as np
from PIL import Image, ImageDraw, ImageEnhance
from shorts_bot.infra import gs_pil_compat  # noqa: F401  (фикс Image.ANTIALIAS для MoviePy)
from moviepy.editor import (AudioFileClip, CompositeVideoClip, ImageClip,
                            VideoClip, VideoFileClip, vfx)

try:
    from still_motion import KenBurns, RenderConfig
    _STILL_MOTION_AVAILABLE = True
except ImportError:
    _STILL_MOTION_AVAILABLE = False
    print("still-motion не установлен — Ken Burns останется на ffmpeg zoompan")

from shorts_bot.media.gs_api import _flux_safe
from shorts_bot.infra.gs_errors import ImageFrameFailed
from shorts_bot.infra.gs_redact import redact
from shorts_bot.media.gs_captions import (cta_overlay, hook_overlay, tease_overlay, dynamic_captions,
                         load_font, vignette_clip, watermark_clip, wrap_words)
from shorts_bot.media.gs_imaging import cover_crop as _cover_crop
from shorts_bot.infra.gs_cache import image_cache_key
from shorts_bot.infra.gs_config import (ANSWER_TEASE, IMAGE_CACHE_DIR, MAX_SCENE_DUR,
                       PRE_CROP_H, PRE_CROP_W,
                       RENDER_FPS, VIEW_H, VIEW_W, ZOOM_AMOUNT)
from shorts_bot.content.gs_tts import mp3_to_wav, trim_wav_edges, tts
from shorts_bot.media.gs_utils import plain_text
from shorts_bot.infra.gs_settings import get_float, get_str

MIN_SCENE_DUR = 0.3
PAN_DX_FRACTION = 35 / VIEW_W
PAN_DY_FRACTION = 50 / VIEW_H

log = logging.getLogger(__name__)

# KENBURNS_FADE = 0.0 — НЕ ИСПОЛЬЗУЕТСЯ. Оставлено как маркер: если
# когда-нибудь понадобится fade in/out на Ken Burns base, реализовать
# здесь и применить в _build_base_video через vfx.fadein/fadeout.
# В workflow v4 env KENBURNS_FADE закомментирован (мёртворождённый).
KENBURNS_FADE = 0.0

# После стольких подряд падений still-motion уходим на ffmpeg до конца прогона.
_STILL_MOTION_FAILS = 0
_STILL_MOTION_DISABLE_AFTER = 3


def reset_still_motion_fails():
    """Сбрасывает счётчик подряд-падений still-motion.

    В штатном one-shot CI не нужен: счётчик сам сбрасывается при первом
    успехе. Полезен в тестах и в длительных процессах, где после трёх
    транзиентных сбоев still-motion иначе останется выключенным до конца
    жизни процесса.
    """
    global _STILL_MOTION_FAILS
    _STILL_MOTION_FAILS = 0


def _env_float(name, default):
    """Устойчивый парсинг float из env."""
    raw = get_str(name, "")
    if not raw:
        return default
    try:
        return get_float(name, default)
    except ValueError:
        print(f"{name}={raw!r} не число — использую {default}")
        return default


# Пауза после конца речи перед переходом сцены (сцена живёт на 0,4 с дольше
# голоса, чтобы фраза не упиралась в стык). Крутится через env.
SCENE_TAIL_SEC = _env_float("SCENE_TAIL_SEC", 0.4)
# Аварийный потолок одной сцены в секундах. 0 = никогда не обрезать голос.
# Штатная защита от 60 с — словесный бюджет в gs_script, не здесь.
SCENE_HARD_CAP = _env_float("SCENE_HARD_CAP", 0.0)

# ---------- ART-санитизация промтов ----------

_CAP_SEQ = re.compile(
    r"(?:[А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)?|[A-Z][a-z]+)"
    r"(?:\s+(?:[А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)?|[A-Z][a-z]+))+"
)
_YEARS_RE = re.compile(r"\b(?:19|20)\d{2}\b")


def _sanitize_prompt(text):
    """Обезличиваем имена реальных людей и даты перед отправкой в ART.

    После удаления годов остаются ведущие/хвостовые пробелы, которые
    re.sub(r"\\s{2,}") не ловит (он про 2+ подряд), поэтому в конце .strip().
    """
    if not isinstance(text, str) or not text.strip():
        return text
    cleaned = _CAP_SEQ.sub("известный человек", text)
    cleaned = _YEARS_RE.sub("", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if cleaned != text:
        print("  ART-санитизация: имя/даты обезличены в промте")
    return cleaned


def _ffmpeg_exe():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def anim_frame_index(t, fps, n_frames):
    """Индекс реально существующего кадра анимации для момента времени t.

    Циклический: t берётся по модулю длительности реального числа кадров
    (n_frames / fps), поэтому индекс всегда в [0, n_frames - 1] и moviepy
    никогда не просит кадр за пределами файла (предупреждение «Using the
    last valid frame instead» на последнем кадре/при loop).
    """
    if fps is None or n_frames is None:
        return 0
    fps = float(fps)
    n_frames = int(n_frames)
    if fps <= 0 or n_frames <= 0:
        return 0
    period = n_frames / fps
    pos = int(fps * (float(t) % period) + 0.00001)
    return min(max(pos, 0), n_frames - 1)


def _probe_video_frames(path):
    """Число реально декодируемых видеокадров файла (None, если не узнать).

    Нужно, чтобы не запрашивать у moviepy кадр за пределами клипа: контейнер
    mp4 может заявлять кадров больше, чем реально декодируется (например,
    анимация 16 fps: 56 декодируемых кадров = 3.50 с, а длительность в
    метаданных 3.56 с → moviepy просит кадр 56/57 и пишет warning).
    Считаем через полный декод в null-муксер ffmpeg (без сети и без
    внешних Python-зависимостей); при любой ошибке — None (старый путь).
    """
    if not path or not os.path.isfile(path):
        return None
    cmd = [_ffmpeg_exe(), "-hide_banner", "-nostats", "-progress", "pipe:1",
           "-i", path, "-map", "0:v:0", "-an", "-f", "null", "-"]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=60)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    out = proc.stdout.decode("utf-8", "ignore")
    vals = re.findall(r"^frame=(\d+)\s*$", out, re.M)
    if not vals:
        err = proc.stderr.decode("utf-8", "ignore")
        vals = re.findall(r"frame=\s*(\d+)", err)
    if not vals:
        return None
    n = int(vals[-1])
    return n if n > 0 else None


def _exact_anim_clip(base, fps, n_frames, duration):
    """Клип-обёртка над base, читающая только реально существующие кадры.

    В отличие от anim.loop(duration=dur) не зависит от длительности в
    метаданных контейнера: индекс кадра считается от n_frames/fps и всегда
    валиден; длительность итогового клипа остаётся duration.
    make_frame передаём не в конструктор, а ставим после — чтобы не
    спотыкаться о проверку чётности размеров в VideoClip.__init__.
    """
    fps = float(fps)
    n_frames = int(n_frames)

    def make_frame(t):
        return base.get_frame(anim_frame_index(t, fps, n_frames) / fps)

    clip = VideoClip(make_frame=None, duration=duration)
    clip.make_frame = make_frame
    try:
        clip.size = tuple(base.size)
    except Exception:
        pass
    clip.fps = fps
    return clip


def safe_videoclip(path, fallback_image=None, label="video"):
    """Открывает VideoFileClip с валидацией и идемпотентным close().

    Про monkey-patch close() и moviepy 2.x: _safe_close навешивается на
    исходный VideoFileClip. Если clip оборачивают (.resize/.loop/.set_duration),
    в finally закрывается ПОСЛЕДНИЙ клип в цепочке. В moviepy 1.x composite
    close() каскадит до reader'а, поэтому утечки нет. При переезде на
    moviepy 2.x это место надо перепроверить.
    """
    def _fallback_or_raise(msg):
        if fallback_image:
            print(f"{label}: {msg} — статика")
            return ImageClip(fallback_image)
        raise RuntimeError(f"{label}: {msg}")

    if not os.path.exists(path):
        return _fallback_or_raise(f"файл не существует: {path}")
    try:
        size = os.path.getsize(path)
    except OSError as e:
        size = 0
        print(f"{label}: getsize упал ({type(e).__name__}: {str(e)[:60]})")
    if size <= 0:
        return _fallback_or_raise(f"файл пуст ({size} байт): {path}")

    clip = None
    last_err = None
    for attempt in range(2):
        try:
            clip = VideoFileClip(path)
            break
        except Exception as e:
            last_err = e
            if attempt == 0:
                time.sleep(0.3)
    if clip is None:
        return _fallback_or_raise(
            f"не открылся за 2 попытки "
            f"({type(last_err).__name__}: {str(last_err)[:120]})")

    dur = float(clip.duration or 0.0)
    if dur <= 0 or clip.w <= 0 or clip.h <= 0:
        try:
            clip.close()
        except Exception:
            pass
        return _fallback_or_raise(
            f"битый клип (duration={dur}, size={clip.w}x{clip.h})")

    _orig_close = clip.close
    _closed = [False]

    def _safe_close(*args, **kwargs):
        if _closed[0]:
            return
        _closed[0] = True
        try:
            _orig_close(*args, **kwargs)
        except Exception:
            pass

    clip.close = _safe_close
    return clip


def _zoompan_base_still_motion(img_path, dur, i, out_path):
    z = max(0.0, float(ZOOM_AMOUNT))
    mode = i % 4

    if mode == 0:
        zoom_start, zoom_end = 1.0, 1.0 + z
        focus = (0.5, 0.5)
        focus_end = (0.5 + PAN_DX_FRACTION, 0.5 - PAN_DY_FRACTION)
    elif mode == 1:
        zoom_start, zoom_end = 1.0 + z, 1.0
        focus = (0.5 - PAN_DX_FRACTION, 0.5 + PAN_DY_FRACTION)
        focus_end = (0.5, 0.5)
    elif mode == 2:
        zoom_start, zoom_end = 1.0 + z * 0.6, 1.0 + z
        focus = (0.5 + PAN_DX_FRACTION, 0.5 - PAN_DY_FRACTION)
        focus_end = (0.5 - PAN_DX_FRACTION, 0.5 + PAN_DY_FRACTION)
    else:
        zoom_start, zoom_end = 1.0 + z * 0.5, 1.0 + z
        focus = (0.5, 0.5)
        focus_end = (0.5 + PAN_DX_FRACTION, 0.5 + PAN_DY_FRACTION)

    clip = KenBurns(
        image=img_path,
        duration=dur,
        zoom_start=zoom_start,
        zoom_end=zoom_end,
        focus=focus,
        focus_end=focus_end,
        easing="ease-in-out",
    )
    config = RenderConfig(
        width=VIEW_W,
        height=VIEW_H,
        # OPT: crf 18 вместо 14. Этот base.mp4 потом пережимается дважды
        # (scene.mp4 в gs_render._render_scene → final.mp4 в _build_video).
        # Точность crf 14 в промежуточном файле полностью съедается этими
        # перекодированиями, но времени рендера base отнимает на 20–25%
        # больше. crf 18 не даёт видимой разницы после двух пережимов.
        # ВАЖНО: RENDER_CRF из gs_config применяется только в финальном
        # энкоде (gs_render.py), промежуточные base.mp4 всегда crf=18.
        crf=18,
        preset="veryfast",
        fps=RENDER_FPS,
        ffmpeg_binary=_ffmpeg_exe(),
        temp_scale_factor=2,
    )
    clip.render(out_path, config=config)


def _zoompan_base_ffmpeg(img_path, dur, i, out_path):
    """Fallback: прежний ffmpeg zoompan (без still-motion)."""
    N = max(2, int(round(dur * RENDER_FPS)))
    z = max(0.0, float(ZOOM_AMOUNT))
    e = f"(0.5-0.5*cos(PI*on/{N}))"
    mode = i % 4
    if mode == 0:
        zexpr = f"1+{z:.6f}*{e}"
    elif mode == 1:
        zexpr = f"1+{z:.6f}-{z:.6f}*{e}"
    elif mode == 2:
        zexpr = f"1+{z:.6f}*(0.6+0.4*{e})"
    else:
        zexpr = f"1+{z:.6f}*(0.5+0.5*sin(PI*on/{N}))"
    sgn_x = 1 if mode in (0, 2) else -1
    sgn_y = 1 if i % 2 == 0 else -1
    dx = 2 * PAN_DX_FRACTION * PRE_CROP_W * sgn_x
    dy = 2 * PAN_DY_FRACTION * PRE_CROP_H * sgn_y
    W2, H2 = PRE_CROP_W * 2, PRE_CROP_H * 2
    vf = (f"scale={W2}:{H2}:flags=lanczos,"
          f"zoompan=z='{zexpr}'"
          f":x='iw/2-(iw/zoom/2)+{dx:.1f}*{e}'"
          f":y='ih/2-(ih/zoom/2)+{dy:.1f}*(1-{e})'"
          f":d={N}:s={VIEW_W}x{VIEW_H}:fps={RENDER_FPS}")
    # OPT: -crf 18 вместо 14 — та же логика, что в _zoompan_base_still_motion.
    args = [_ffmpeg_exe(), "-y", "-loglevel", "error", "-i", img_path,
            "-vf", vf, "-frames:v", str(N),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
            "-pix_fmt", "yuv420p", out_path]
    p = subprocess.run(args, capture_output=True, timeout=300)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.decode("utf-8", "ignore")[-300:])


def _zoompan_base(img_path, dur, i, out_path):
    """Ken Burns: still-motion, если доступен; иначе — ffmpeg zoompan."""
    global _STILL_MOTION_FAILS
    if _STILL_MOTION_AVAILABLE and _STILL_MOTION_FAILS < _STILL_MOTION_DISABLE_AFTER:
        try:
            _zoompan_base_still_motion(img_path, dur, i, out_path)
            _STILL_MOTION_FAILS = 0
            return
        except Exception as e:
            _STILL_MOTION_FAILS += 1
            if _STILL_MOTION_FAILS >= _STILL_MOTION_DISABLE_AFTER:
                print(f"still-motion упал {_STILL_MOTION_FAILS} раз подряд "
                      f"({type(e).__name__}: {str(e)[:80]}) — до конца прогона ffmpeg")
            else:
                print(f"still-motion не сработал ({type(e).__name__}: {str(e)[:80]}) — "
                      f"падаю обратно на ffmpeg zoompan")

    _zoompan_base_ffmpeg(img_path, dur, i, out_path)


def _cached_image_path(img_prompt, master, style):
    if not IMAGE_CACHE_DIR:
        return None
    try:
        os.makedirs(IMAGE_CACHE_DIR, exist_ok=True)
    except Exception:
        return None
    key = image_cache_key(img_prompt, master, style)
    return os.path.join(IMAGE_CACHE_DIR, f"{key}.png")


def _atomic_write_bytes(path, data):
    """Атомарно записать байты: уникальный tmp в том же каталоге + os.replace.

    При параллельной генерации (IMAGES_PARALLEL>1) несколько потоков могут
    писать один и тот же файл кэша или читать кадр — читатель не должен
    увидеть частично записанный PNG.
    """
    d = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(
        prefix=f".{os.path.basename(path)}.", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _atomic_copy(src, dst):
    """Атомарная копия файла: tmp рядом с dst + os.replace."""
    d = os.path.dirname(dst) or "."
    fd, tmp = tempfile.mkstemp(
        prefix=f".{os.path.basename(dst)}.", suffix=".tmp", dir=d)
    os.close(fd)
    try:
        shutil.copyfile(src, tmp)
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _placeholder_image(prompt, path, w=PRE_CROP_W, h=PRE_CROP_H):
    try:
        top = np.array([30, 40, 90], dtype=np.float32)
        bottom = np.array([90, 40, 110], dtype=np.float32)
        ramp = np.linspace(0, 1, h, dtype=np.float32)[:, None]
        row = (top * (1 - ramp) + bottom * ramp).astype(np.uint8)
        arr = np.tile(row[:, None, :], (1, w, 1))
        img = Image.fromarray(arr, "RGB")
        font = load_font(min(60, w // 12))
        text = (prompt or "").strip().upper()[:80] or "ИЛЛЮСТРАЦИЯ"
        lines = wrap_words(text.split(), font, max_w=w - 100)
        if len(lines) > 4:
            lines = lines[:4]
            lines[-1].append("…")
        lh = int(font.size * 1.25)
        d = ImageDraw.Draw(img)
        y = (h - lh * len(lines)) // 2
        for ln in lines:
            ln_text = " ".join(ln)
            tw = int(font.getlength(ln_text))
            x = (w - tw) // 2
            d.text((x + 2, y + 3), ln_text, font=font, fill=(0, 0, 0))
            d.text((x, y), ln_text, font=font, fill=(255, 255, 255))
            y += lh
        img.save(path)
        print(f"  Заглушка вместо кадра: {path}")
        return True
    except Exception as e:
        print(f"  Заглушка тоже не получилась ({str(e)[:60]})")
        return False


def _prepare_image(scene, i, tmp, style, master, reuse_image, *,
                   deadline_ts=None):
    """Кадр сцены: reuse → кеш → генерация → заглушка, плюс лёгкая коррекция.

    Промт и мастер-описание перед ART проходят санитизацию. Санитизация
    стоит ДО подсчёта ключа кеша, чтобы кешировался обезличенный вариант.

    Идемпотентна по пути: если img{i}.png уже существует и нужного размера
    (кадр подготовлен в отдельном шаге батч-оживления), функция возвращает
    его как есть — без повторной генерации и без shutil.copy(src == dst),
    который падает с SameFileError.

    deadline_ts (keyword, по умолчанию None) — абсолютный epoch-дедлайн
    пайплайна; пробрасывается в _flux_safe (ART-каскад/HF/перевод).
    При отказе всех провайдеров финальный img{i}.png НЕ создаётся: заглушка
    сохраняется только под диагностическим именем img{i}.placeholder.png,
    чтобы повторный вызов снова шёл в генерацию, а не принимал заглушку за
    готовый кадр. Бросается ImageFrameFailed (неретраибельно).
    """
    t0 = time.time()
    img_path = os.path.join(tmp, f"img{i}.png")
    if os.path.exists(img_path):
        try:
            with Image.open(img_path) as im:
                if im.size == (PRE_CROP_W, PRE_CROP_H):
                    log.info("кадр %d: готовый кадр уже в tmp — путь=%s "
                             "(reuse без генерации, %.2f с)",
                             i, img_path, time.time() - t0)
                    return img_path
        except Exception:
            pass
    if reuse_image and os.path.exists(reuse_image):
        if os.path.abspath(reuse_image) != os.path.abspath(img_path):
            _atomic_copy(reuse_image, img_path)
            log.info("кадр %d: путь=reuse (%s), %.2f с",
                     i, reuse_image, time.time() - t0)
    else:
        raw_prompt = scene.get("prompt")
        if isinstance(raw_prompt, str) and raw_prompt.strip():
            img_prompt = _sanitize_prompt(raw_prompt)
            master = _sanitize_prompt(master)
        else:
            img_prompt = _sanitize_prompt(master)
            master = img_prompt
        cached = False
        cache_path = _cached_image_path(img_prompt, master, style)
        if cache_path and os.path.exists(cache_path):
            try:
                _atomic_copy(cache_path, img_path)
                cached = True
                print(f"  кадр {i}: из кеша")
                log.info("кадр %d: путь=кэш (%s), %.2f с",
                         i, cache_path, time.time() - t0)
            except Exception as e:
                print(f"  кадр {i}: кеш не прочитался ({str(e)[:60]})")
                log.warning("кадр %d: кэш не прочитался (%s: %s)",
                            i, type(e).__name__, redact(str(e))[:200])
        if not cached:
            print(f"Промт кадра {i}: {img_prompt[:100]}...")
            t_gen = time.time()
            log.info("кадр %d: путь=генерация (промт %d симв., deadline_ts=%s)",
                     i, len(img_prompt or ""),
                     "нет" if deadline_ts is None else f"{float(deadline_ts):.0f}")
            if deadline_ts is not None:
                data = _flux_safe(img_prompt, master, style,
                                  label=f"кадр {i}", deadline_ts=deadline_ts)
            else:
                data = _flux_safe(img_prompt, master, style, label=f"кадр {i}")
            gen_elapsed = time.time() - t_gen
            if data is not None:
                _atomic_write_bytes(img_path, data)
                if cache_path:
                    try:
                        _atomic_write_bytes(cache_path, data)
                    except Exception:
                        pass
                log.info("кадр %d: путь=генерация OK за %.2f с "
                         "(всего %.2f с)", i, gen_elapsed, time.time() - t0)
            else:
                print(f"  кадр {i}: Alice ART отказал — рисую заглушку")
                # Заглушка — только диагностический артефакт: финальный
                # img{i}.png при отказе не создаём, иначе повторный вызов
                # примет её за готовый кадр (существующий файл нужного
                # размера возвращается без генерации).
                placeholder_path = os.path.join(tmp, f"img{i}.placeholder.png")
                try:
                    if not _placeholder_image(img_prompt, placeholder_path):
                        Image.new("RGB", (PRE_CROP_W, PRE_CROP_H),
                                  (30, 40, 90)).save(placeholder_path)
                except Exception as e:
                    log.warning("кадр %d: заглушку не удалось сохранить (%s: %s)",
                                i, type(e).__name__, redact(str(e))[:200])
                log.error(
                    "кадр %d: ОКОНЧАТЕЛЬНЫЙ ОТКАЗ генерации (путь=генерация, "
                    "%.2f с, заглушка=%s, финальный %s не создан)",
                    i, gen_elapsed, placeholder_path, img_path,
                )
                # Заглушка с текстом промта в готовом ролике — брак.
                # Лучше упасть, чем публиковать такое.
                raise ImageFrameFailed(
                    f"Кадр {i}: не удалось сгенерировать изображение "
                    f"(ART/HF) — публиковать заглушку нельзя"
                )

    with Image.open(img_path) as im:
        pil = im.convert("RGB")
    if pil.size != (PRE_CROP_W, PRE_CROP_H):
        pil = _cover_crop(pil, PRE_CROP_W, PRE_CROP_H)
    pil = ImageEnhance.Contrast(pil).enhance(1.06)
    pil = ImageEnhance.Brightness(pil).enhance(1.02)
    d = os.path.dirname(img_path) or "."
    fd, tmp_png = tempfile.mkstemp(
        prefix=f".{os.path.basename(img_path)}.", suffix=".png", dir=d)
    os.close(fd)
    try:
        pil.save(tmp_png)
        os.replace(tmp_png, img_path)
    except BaseException:
        try:
            os.unlink(tmp_png)
        except OSError:
            pass
        raise
    log.info("кадр %d: готов (путь=reuse/кэш, итог %.2f с)",
             i, time.time() - t0)
    return img_path


def _prepare_audio(scene, i, tmp, lang):
    """TTS без обрезки. Возвращает (audio, wav_path, timing_path, dur).

    Сцена подстраивается под голос: dur = длительность озвучки +
    SCENE_TAIL_SEC. Голос не режется и не ускоряется; тайминги субтитров
    (timing-json от SpeechKit) идут по реальным значениям TTS —
    рассинхрона из-за ratio больше нет. Общий бюджет ≤60 с гарантируется
    словесным бюджетом в gs_script.py, а не обрезкой здесь.
    SCENE_HARD_CAP>0 — аварийный потолок, по умолчанию выключен.
    """
    audio_path = os.path.join(tmp, f"vo{i}.wav")
    timing_path = os.path.join(tmp, f"cap_t{i}.json")
    wav_path = None
    audio = None
    try:
        tts(scene["text"], audio_path, timing_path, lang=lang)
        wav_path = mp3_to_wav(audio_path)
        trim_wav_edges(wav_path)
        audio = AudioFileClip(wav_path)
        raw_dur = float(audio.duration or 0.0)
        if raw_dur <= 0:
            raise RuntimeError("audio.duration is None/0")
        dur = max(MIN_SCENE_DUR, raw_dur + SCENE_TAIL_SEC)
        if SCENE_HARD_CAP > 0 and dur > SCENE_HARD_CAP:
            dur = SCENE_HARD_CAP
            audio = audio.subclip(0, dur)
            print(f"!!! Сцена {i}: озвучка {raw_dur:.1f} с > аварийного потолка "
                  f"{SCENE_HARD_CAP} с — обрезаю (SCENE_HARD_CAP). Реплика слишком "
                  f"длинная для лимита 60 с — проверь словесный бюджет в gs_script")
        elif raw_dur > MAX_SCENE_DUR:
            print(f"Сцена {i}: озвучка {raw_dur:.1f} с — сцена продлена до "
                  f"{dur:.1f} с под речь (без обрезки)")
    except Exception as e:
        # Раньше здесь был плейсхолдер 2.5 с тишины, и ролик всё равно
        # публиковался без голоса. Теперь это фатальная ошибка качества:
        # оба TTS-бэкенда (Yandex → Silero) должны были отказать.
        if audio is not None:
            try:
                audio.close()
            except Exception:
                pass
        for p in (audio_path, wav_path):
            if p:
                try:
                    os.remove(p)
                except Exception:
                    pass
        raise RuntimeError(
            f"Сцена {i}: TTS не удался ({type(e).__name__}: {str(e)[:100]}) — "
            f"публиковать ролик без голоса нельзя"
        ) from e
    return audio, wav_path, timing_path, dur


def _build_base_video(img_path, dur, i, tmp):
    base_path = os.path.join(tmp, f"base{i}.mp4")
    try:
        _zoompan_base(img_path, dur, i, base_path)
    except Exception as e:
        print(f"Сцена {i}: Ken Burns не удался ({type(e).__name__}: {str(e)[:80]}) — статика")
        return ImageClip(img_path).set_duration(dur)
    clip = safe_videoclip(base_path, fallback_image=img_path, label=f"base{i}")
    return clip.set_duration(dur)


def _tease_from_timing(timing_path, dur, tmp, lang, prefix):
    """Собирает tease-плашку из timing-json. None, если нечего показывать.

    dur теперь = реальная речь + хвост, а timing-json соответствует
    реальной речи, поэтому ratio близок к 1 и плашки остаются в такт.
    """
    if not (ANSWER_TEASE and timing_path and os.path.exists(timing_path)):
        return None
    try:
        with open(timing_path, encoding="utf-8") as f:
            tdata = json.load(f)
        if int(tdata.get("tease_after", 0) or 0) != 1:
            return None
        traw = tdata.get("raw") or []
        tpause = float(tdata.get("pause", 0.0) or 0.0)
        ttease = float(tdata.get("tease_dur", 0.0) or 0.0)
        ttotal = sum(traw) + tpause * max(0, len(traw) - 1) + ttease
        if ttotal <= 0 or not traw:
            return None
        ratio = dur / ttotal
        t_start = traw[0] * ratio
        gap = (tpause + ttease) * ratio
        return tease_overlay(t_start, gap, tmp, lang, prefix), t_start, gap
    except Exception as e:
        print(f"Тизер-плашка не собралась ({str(e)[:60]})")
        return None


def _build_overlays(scene, i, tmp, dur, timing_path, lang, is_last):
    """Субтитры + тизер-плашка. Ошибки не валят сцену — просто без плашек."""
    overlays = []
    try:
        overlays = dynamic_captions(plain_text(scene["text"]), tmp, f"cap{i}", dur,
                                    timing_path=timing_path)
    except Exception as e:
        print(f"Сцена {i}: субтитры не собрались ({type(e).__name__}: {str(e)[:80]}) — без плашек")
        overlays = []
    if ANSWER_TEASE and i > 0 and not is_last:
        tease = _tease_from_timing(timing_path, dur, tmp, lang, f"tease{i}")
        if tease:
            badge, t_start, gap = tease
            if badge:
                overlays.append(badge)
                print(f"  тизер-плашка: {t_start:.2f}-{t_start + min(gap + 0.8, 2.2):.2f} с")
    return overlays


def make_clip(scene, i, tmp, style, master, reuse_image=None, lang="ru", is_last=False):
    img_path = _prepare_image(scene, i, tmp, style, master, reuse_image)
    audio, wav_path, timing_path, dur = _prepare_audio(scene, i, tmp, lang)
    base = _build_base_video(img_path, dur, i, tmp)

    ok = False
    try:
        overlays = _build_overlays(scene, i, tmp, dur, timing_path, lang, is_last)
        layers = [base, vignette_clip(dur, tmp)] + overlays
        if i == 0:
            hook = hook_overlay(scene["text"], dur, tmp, f"hook{i}",
                                 hook_text=scene.get("hook") if lang == "ru" else None)
            if hook:
                layers.append(hook)
        if is_last:
            cta = cta_overlay(lang, dur, tmp)
            if cta:
                layers.append(cta)
        wm = watermark_clip(dur, tmp)
        if wm:
            layers.append(wm.set_position((VIEW_W - wm.w - 18, 20)))
        clip = CompositeVideoClip(layers, size=(VIEW_W, VIEW_H))
        clip._wav_path = wav_path
        ok = True
        return clip.set_audio(audio).set_duration(dur)
    finally:
        if not ok:
            if audio is not None:
                try:
                    audio.close()
                except Exception:
                    pass
            try:
                base.close()
            except Exception:
                pass


def build_anim_clip(anim_path, text, tmp, source_clip, hook_text=None, cap_index=0,
                    is_last=False, lang="ru"):
    """Собирает клип с оживлённым визуалом поверх исходного (статика/Ken Burns).

    cap_index — уникальный префикс для файлов субтитров, хук-плашки и
    timing-json. Без него батч-оживление нескольких сцен в одном tmp_ru
    писало бы в одни и те же файлы и затирало друг друга.

    is_last пробрасывается из shorts_bot/pipeline.py, чтобы на оживлённой
    последней сцене не терять CTA-плашку (паритет с make_clip).

    source_clip.duration теперь равен реальной озвучке + хвост (из
    _prepare_audio), поэтому голос всегда укладывается целиком. Если
    анимация короче сцены — зацикливается до конца речи (anim.loop).
    """
    dur = source_clip.duration
    anim = safe_videoclip(anim_path, label=f"anim{cap_index}")
    raw_anim = anim
    ok = False
    try:
        scale = max(VIEW_W / anim.w, VIEW_H / anim.h)
        anim = anim.resize(scale).set_position(("center", "center"))
        n_frames = _probe_video_frames(anim_path)
        try:
            fps = float(getattr(raw_anim, "fps", 0) or 0)
        except Exception:
            fps = 0.0
        if n_frames and fps > 0:
            # Покадровый цикл по реально декодируемым кадрам: moviepy не
            # запрашивает несуществующий последний кадр (без warning'а
            # «Using the last valid frame instead»), длительность та же.
            anim = _exact_anim_clip(anim, fps, n_frames, dur)
        else:
            if anim.duration < dur:
                anim = anim.loop(duration=dur)
            anim = anim.set_duration(dur)
        try:
            anim = anim.fx(vfx.lum_contrast, lum=2, contrast=0.04)
        except Exception:
            pass
        cap_prefix = f"cap{cap_index}a"
        hook_prefix = f"hook{cap_index}a"
        anim_timing = os.path.join(tmp, f"cap_t{cap_index}.json")
        try:
            overlays = dynamic_captions(plain_text(text), tmp, cap_prefix, dur,
                                        timing_path=anim_timing)
        except Exception as e:
            print(f"Субтитры анимации не собрались ({type(e).__name__}: {str(e)[:80]}) — без плашек")
            overlays = []
        if ANSWER_TEASE and cap_index > 0 and not is_last:
            tease = _tease_from_timing(anim_timing, dur, tmp, lang,
                                       f"tease{cap_index}a")
            if tease:
                badge, t_start, gap = tease
                if badge:
                    overlays.append(badge)
                    print(f"  тизер-плашка (анимация): "
                          f"{t_start:.2f}-{t_start + min(gap + 0.8, 2.2):.2f} с")
        layers = [anim, vignette_clip(dur, tmp)] + overlays
        if cap_index == 0:
            hook = hook_overlay(text, dur, tmp, hook_prefix, hook_text=hook_text)
            if hook:
                layers.append(hook)
        if is_last:
            cta = cta_overlay(lang, dur, tmp)
            if cta:
                layers.append(cta)
        wm = watermark_clip(dur, tmp)
        if wm:
            layers.append(wm.set_position((VIEW_W - wm.w - 18, 20)))
        clip = CompositeVideoClip(layers, size=(VIEW_W, VIEW_H))
        clip._wav_path = getattr(source_clip, "_wav_path", None)
        result = clip.set_audio(source_clip.audio).set_duration(dur)
        ok = True
        return result
    finally:
        if not ok:
            for _c in (anim, raw_anim):
                try:
                    _c.close()
                except Exception:
                    pass
