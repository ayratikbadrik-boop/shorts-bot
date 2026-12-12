# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)
#
# Ken Burns теперь делает still-motion (субпиксельный зум/пан с easing),
# а не «сырой» ffmpeg zoompan. Это убирает остаточную дрожь на медленных
# движениях. Поверх базы по-прежнему накладываются субтитры/плашки/водяной знак.
#
# По таймингам первого прогона: 143 с на сцену — слишком долго для 2 ядер
# CI. Причина — дефолтный temp_scale_factor=4 (картинка растягивается
# в 4 раза перед zoompan). Выставлен 2: примерно вдвое быстрее, плавность
# сохраняют easing и финальный даунскейл. Если появится дрожь — вернуть 4.
#
# Правки этого прохода:
# 1. _sanitize_prompt: добавлен .strip() в конце — после удаления годов
#    оставались ведущие/хвостовые пробелы (re.sub(r"\s{2,}") их не ловит).
# 2. Добавлен reset_still_motion_fails() — для тестов и длительных процессов,
#    где счётчик _STILL_MOTION_FAILS не должен накапливаться между прогонами.
# 3. _prepare_audio: в except вычищаются осиротевшие vo*.wav/mp3, если
#    trim/AudioFileClip упали после успешного tts().
# 4. Комментарий у импорта USE_KAGGLE: должен быть в gs_config.py как
#    USE_KAGGLE = _flag("USE_KAGGLE", "on"), иначе модуль не импортируется.
# 5. Комментарий про monkey-patch close() и moviepy 1.x/2.x.

import hashlib, json, os, re, shutil, subprocess, time
import numpy as np
from PIL import Image, ImageDraw, ImageEnhance
from moviepy.editor import (AudioClip, AudioFileClip, CompositeVideoClip, ImageClip,
                            VideoClip, VideoFileClip, vfx)

try:
    from still_motion import KenBurns, RenderConfig
    _STILL_MOTION_AVAILABLE = True
except ImportError:
    _STILL_MOTION_AVAILABLE = False
    print("still-motion не установлен — Ken Burns останется на ffmpeg zoompan")

from gs_api import _flux_safe
from gs_captions import (_cta_overlay, _hook_overlay, _tease_overlay, dynamic_captions,
                         load_font, vignette_clip, watermark_clip, wrap_words)
# ВАЖНО: USE_KAGGLE должен быть объявлен в gs_config.py:
#   USE_KAGGLE = _flag("USE_KAGGLE", "on")
# Если его там нет — ImportError на старте, весь пайплайн не запустится.
from gs_config import (ANSWER_TEASE, HF_I2V_SPACE, IMAGE_CACHE_DIR, MAX_SCENE_DUR,
                       PRE_CROP_H, PRE_CROP_W, PROGRESS_HEIGHT, PROGRESS_MARGIN,
                       RENDER_FPS, USE_KAGGLE, VIEW_H, VIEW_W, ZOOM_AMOUNT)
from gs_tts import mp3_to_wav, trim_wav_edges, tts
from gs_utils import plain_text

MIN_SCENE_DUR = 0.3
# Доли пана считаем от фактического разрешения вывода, а не от магических
# 720×1280 — иначе при смене VIEW_W/VIEW_H смещение поедет.
PAN_DX_FRACTION = 35 / VIEW_W
PAN_DY_FRACTION = 50 / VIEW_H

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
    """Устойчивый парсинг float из env.

    Раньше было `float(os.getenv(...) or "180")` на импорте модуля —
    значение с суффиксом (`180s`, `2m`) валило весь импорт, и модуль
    не загружался. Теперь — fallback на default с предупреждением.
    """
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        print(f"{name}={raw!r} не число — использую {default}")
        return default


HF_ANIM_DEADLINE_SEC = _env_float("HF_ANIM_DEADLINE_SEC", 180.0)

# ---------- ART-санитизация промтов ----------

# Имя реального человека: два и более слова с заглавной буквы подряд,
# кириллицей или латиницей («Андрей Макаревич», «Макаревич, Андрей»).
# Пары слов типа «Новый Год» под паттерн тоже попадают — для ART это
# безопасно и на картинки не влияет.
_CAP_SEQ = re.compile(
    r"(?:[А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)?|[A-Z][a-z]+)"
    r"(?:\s+(?:[А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)?|[A-Z][a-z]+))+"
)
_YEARS_RE = re.compile(r"\b(?:19|20)\d{2}\b")


def _sanitize_prompt(text):
    """Обезличиваем имена реальных людей и даты перед отправкой в ART.

    Yandex ART отклоняет промты с реальными персоналиями (HTTP 400
    «Я не могу сгенерировать…»), а Википедия их регулярно подкидывает,
    и имена просачиваются в промты кадров. Замена на «известный человек»
    убирает этот класс отказов; грамматика для генератора не критична.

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


def safe_videoclip(path, fallback_image=None, label="video"):
    """Открывает VideoFileClip с валидацией и идемпотентным close().

    Закрывает класс проблем, который в пайплайне регулярно всплывал:

    - файл может отсутствовать (ffmpeg ещё не создал / путь собран неверно);
    - файл может быть пустым (ffmpeg упал на середине и оставил 0 байт,
      а `subprocess.run` при этом вернул returncode != 0, который уже
      обработан выше — но защищаемся и здесь, на случай обрезанного файла
      без исключения в вызывающем коде);
    - файл может быть ещё не дописан (гонка с ffmpeg → невнятное
      «moov atom not found» на открытии);
    - у открытого клипа duration/размер могут быть нулевыми или None —
      тогда `.set_duration(dur)` у вызывающего ведёт себя непредсказуемо;
    - close() может вызываться повторно из finally-веток (в make_clip
      и build_anim_clip есть `finally: base.close()`), и второй вызов
      в исходном moviepy валит рендер (`reader=None`).

    При наличии fallback_image ошибка открытия не валит сцену: возвращаем
    ImageClip(fallback_image) — вызывающий код сам выставит duration.
    Без fallback бросаем RuntimeError с понятным текстом, чтобы ошибка
    не тонула в «moov atom not found» из недр moviepy.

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
    # Пара попыток: файл может быть ещё не дописан (moov atom not found).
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

    # Идемпотентный close(): повторный вызов — no-op, первый — реальная работа.
    # В пайплайне close() дёргается из finally-веток путей ошибок, а также
    # финальной склейкой CompositeVideoClip — двойной close в moviepy валит
    # рендер (reader=None), поэтому оборачиваем, а не полагаемся на удачу.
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


def _cover_crop(img, target_w, target_h):
    scale = max(target_w / img.width, target_h / img.height)
    new_w = max(target_w, int(round(img.width * scale)))
    new_h = max(target_h, int(round(img.height * scale)))
    if (new_w, new_h) != img.size:
        img = img.resize((new_w, new_h), Image.LANCZOS)
    left = (new_w - target_w) // 2
    top = (new_h - target_h) // 2
    return img.crop((left, top, left + target_w, top + target_h))


def _zoompan_base_still_motion(img_path, dur, i, out_path):
    """Ken Burns через still-motion: субпиксельный зум/пан с easing.

    still-motion сам делает временный апскейл перед zoompan и даунскейл после,
    поэтому движение остаётся плавным на финальном разрешении.
    """
    z = max(0.0, float(ZOOM_AMOUNT))
    mode = i % 4

    if mode == 0:      # классический зум-ин
        zoom_start, zoom_end = 1.0, 1.0 + z
        focus = (0.5, 0.5)
        focus_end = (0.5 + PAN_DX_FRACTION, 0.5 - PAN_DY_FRACTION)
    elif mode == 1:    # зум-аут
        zoom_start, zoom_end = 1.0 + z, 1.0
        focus = (0.5 - PAN_DX_FRACTION, 0.5 + PAN_DY_FRACTION)
        focus_end = (0.5, 0.5)
    elif mode == 2:    # старт с пол-зума, мягкий догон
        zoom_start, zoom_end = 1.0 + z * 0.6, 1.0 + z
        focus = (0.5 + PAN_DX_FRACTION, 0.5 - PAN_DY_FRACTION)
        focus_end = (0.5 - PAN_DX_FRACTION, 0.5 + PAN_DY_FRACTION)
    else:              # туда-обратно «дыхание»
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
        crf=14,
        preset="veryfast",
        fps=RENDER_FPS,
        ffmpeg_binary=_ffmpeg_exe(),
        # ×2 вместо дефолтного ×4: на 2 ядрах CI сцена укладывается
        # примерно вдвое быстрее (~70 с вместо ~143 с). Плавность держится
        # за счёт easing и даунскейла. Дрожь появится — вернуть 4.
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
    args = [_ffmpeg_exe(), "-y", "-loglevel", "error", "-i", img_path,
            "-vf", vf, "-frames:v", str(N),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "14",
            "-pix_fmt", "yuv420p", out_path]
    p = subprocess.run(args, capture_output=True, timeout=300)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.decode("utf-8", "ignore")[-300:])


def _zoompan_base(img_path, dur, i, out_path):
    """Ken Burns: still-motion, если доступен; иначе — ffmpeg zoompan.

    Счётчик подряд падений спасает от шумных логов, если still-motion
    несовместим с текущим ffmpeg: три раза попробовали — дальше идём
    ffmpeg-путём до конца прогона. reset_still_motion_fails() сбрасывает
    счётчик вручную (для тестов и длительных процессов).
    """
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
    key = hashlib.sha1(f"{img_prompt}|{master}|{style}".encode("utf-8")).hexdigest()[:16]
    return os.path.join(IMAGE_CACHE_DIR, f"{key}.png")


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


# ---------- make_clip: разбит на хелперы ----------

def _prepare_image(scene, i, tmp, style, master, reuse_image):
    """Кадр сцены: reuse → кеш → генерация → заглушка, плюс лёгкая коррекция.

    Промт и мастер-описание перед ART проходят санитизацию: имена реальных
    людей и годы заменяются на обезличенные формулировки — иначе фильтр
    ART отклоняет кадр (см. _sanitize_prompt). Санитизация стоит ДО
    подсчёта ключа кеша, чтобы кешировался обезличенный вариант.

    Санитизация каждого источника выполняется ровно один раз: если
    img_prompt наследуется из master (у сцены нет своего prompt), повторно
    master уже не обрабатываем — иначе в логе дублируется сообщение.

    Идемпотентна по пути: если img{i}.png уже существует и нужного размера
    (например, кадр подготовлен в отдельном шаге батч-оживления), функция
    возвращает его как есть — без повторной генерации, без повторного
    усиления контраста/яркости и без shutil.copy(src == dst), который
    падает с SameFileError. Это важно для generate_short.py: prepared-сцены
    проходят через make_clip без reuse_image, полагаясь на существующий файл.
    """
    img_path = os.path.join(tmp, f"img{i}.png")
    # Ранний выход: файл уже подготовлен в этом tmp (шагом предварительной
    # генерации кадров перед Kaggle-батчем). Проверяем размер, чтобы
    # перегенерировать случай недописанного/чужого файла.
    if os.path.exists(img_path):
        try:
            with Image.open(img_path) as im:
                if im.size == (PRE_CROP_W, PRE_CROP_H):
                    return img_path
        except Exception:
            pass  # битый файл — пойдём обычным путём и перезапишем
    if reuse_image and os.path.exists(reuse_image):
        # SameFileError, если src==dst: CTA-сцена переиспользует кадр
        # предыдущей, но при повторном вызове (prepared-сцены) img_path
        # может совпасть с reuse_image. Skip copy в этом случае.
        if os.path.abspath(reuse_image) != os.path.abspath(img_path):
            shutil.copy(reuse_image, img_path)
    else:
        raw_prompt = scene.get("prompt")
        if isinstance(raw_prompt, str) and raw_prompt.strip():
            img_prompt = _sanitize_prompt(raw_prompt)
            master = _sanitize_prompt(master)
        else:
            # img_prompt унаследован от master — санитизируем один раз
            # и присваиваем результат обоим, чтобы не дублировать работу.
            img_prompt = _sanitize_prompt(master)
            master = img_prompt
        cached = False
        cache_path = _cached_image_path(img_prompt, master, style)
        if cache_path and os.path.exists(cache_path):
            try:
                shutil.copy(cache_path, img_path)
                cached = True
                print(f"  кадр {i}: из кеша")
            except Exception as e:
                print(f"  кадр {i}: кеш не прочитался ({str(e)[:60]})")
        if not cached:
            print(f"Промт кадра {i}: {img_prompt[:100]}...")
            data = _flux_safe(img_prompt, master, style, label=f"кадр {i}")
            if data is not None:
                with open(img_path, "wb") as f:
                    f.write(data)
                if cache_path:
                    try:
                        shutil.copy(img_path, cache_path)
                    except Exception:
                        pass
            else:
                print(f"  кадр {i}: Alice ART отказал — рисую заглушку")
                if not _placeholder_image(img_prompt, img_path):
                    Image.new("RGB", (PRE_CROP_W, PRE_CROP_H), (30, 40, 90)).save(img_path)

    with Image.open(img_path) as im:
        pil = im.convert("RGB")
    if pil.size != (PRE_CROP_W, PRE_CROP_H):
        pil = _cover_crop(pil, PRE_CROP_W, PRE_CROP_H)
    pil = ImageEnhance.Contrast(pil).enhance(1.06)
    pil = ImageEnhance.Brightness(pil).enhance(1.02)
    pil.save(img_path)
    return img_path


def _prepare_audio(scene, i, tmp, lang):
    """TTS с обрезкой. Возвращает (audio, wav_path, timing_path, dur).

    subclip оборачивает ИСХОДНЫЙ AudioFileClip: закрывать оригинал нельзя,
    иначе в финальном миксе reader станет None и рендер упадёт.

    Обрезка по MAX_SCENE_DUR безопасна для субтитров: gs_captions.load_segments
    делает ratio = dur / total и пропорционально сжимает тайминги под новую
    длительность. Предупреждение «субтитры поплывут» здесь было ложным.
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
        if raw_dur > MAX_SCENE_DUR:
            print(f"Сцена {i}: озвучка {raw_dur:.1f} с > {MAX_SCENE_DUR} — обрезаю "
                  f"(ratio={MAX_SCENE_DUR / raw_dur:.3f}, тайминги субтитров масштабируются)")
        dur = max(MIN_SCENE_DUR, min(raw_dur, MAX_SCENE_DUR))
        if dur < raw_dur:
            audio = audio.subclip(0, dur)
    except Exception as e:
        print(f"Сцена {i}: TTS упал ({type(e).__name__}: {str(e)[:100]}) — плейсхолдер 2.5 с")
        if audio is not None:
            try: audio.close()
            except Exception: pass
        # Чистим осиротевшие файлы: tts() мог успеть создать mp3/wav,
        # а trim/AudioFileClip упасть следом. При KEEP_TMP=on они бы
        # остались в tmp «мусором».
        for p in (audio_path, wav_path):
            if p:
                try: os.remove(p)
                except Exception: pass
        audio = AudioClip(lambda t: 0, duration=2.5, fps=44100)
        timing_path = None
        wav_path = None
        dur = 2.5
    return audio, wav_path, timing_path, dur


def _build_base_video(img_path, dur, i, tmp):
    """Ken Burns (still-motion/zoompan) с fallback на статичный ImageClip.

    try/except вокруг `_zoompan_base` ловит падения ffmpeg-сабпроцесса
    (returncode != 0, timeout, отсутствие бинаря). Открытие самого файла
    и проверка его целостности — уже забота safe_videoclip, у него же
    fallback на ImageClip, если base{i}.mp4 пуст/битый/недописан.
    """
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

    Логика общая для make_clip и build_anim_clip — вынесена сюда, чтобы
    не дублировать разбор traw/tpause/ttease и расчёт ratio.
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
        return _tease_overlay(t_start, gap, tmp, lang, prefix), t_start, gap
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
            hook = _hook_overlay(scene["text"], dur, tmp, f"hook{i}",
                                 hook_text=scene.get("hook") if lang == "ru" else None)
            if hook:
                layers.append(hook)
        if is_last:
            cta = _cta_overlay(lang, dur, tmp)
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
                try: audio.close()
                except Exception: pass
            try: base.close()
            except Exception: pass


# ---------- Оживление первой сцены ----------

def _log_raw_response(e, context):
    """Достаём тело ответа из исключения gradio_client, если оно есть.

    JSONDecodeError значит «ответ не JSON» — обычно это HTML-страница
    с 4xx/5xx. Без тела невозможно понять, signature это, auth или 500.
    """
    resp = getattr(getattr(e, "response", None), "text", None)
    if not resp:
        # gradio_client кладёт ответ в .response или .body в разных версиях
        resp = getattr(e, "body", None)
    if resp:
        if isinstance(resp, bytes):
            try: resp = resp.decode("utf-8", "ignore")
            except Exception: resp = repr(resp)
        print(f"Оживление: {context}, тело ответа Space: {str(resp)[:400]}")


def _try_kaggle_anim(image_path, prompt, tmp):
    """Один заход в Kaggle. Возвращает путь к mp4 или None.

    None означает «Kaggle не дал результата» — вызывающий идёт в Space.
    Исключения не пробрасываются: любая проблема Kaggle для сцены
    эквивалентна «Kaggle не сработал».
    """
    try:
        from gs_kaggle import animate_kaggle, KaggleSkipped
    except ImportError as e:
        print(f"Kaggle: gs_kaggle.py не импортировался ({e}) — пробую Space")
        return None
    out = os.path.join(tmp, "scene1_anim.mp4")
    try:
        kaggle_path = animate_kaggle(image_path, prompt[:500], out)
        if kaggle_path and os.path.exists(kaggle_path):
            return kaggle_path
    except KaggleSkipped as e:
        print(f"Kaggle: пропущен ({e}) — пробую Space")
    except Exception as e:
        print(f"Kaggle: не удалось ({type(e).__name__}: {str(e)[:120]}) — пробую Space")
    return None


def _try_space_anim(image_path, prompt, tmp, deadline_ts):
    """Fallback через HF Space. Возвращает путь к mp4 или None.

    deadline_ts — абсолютный unix-тайм, после которого попытки прекращаются.
    """
    try:
        from gradio_client import Client
    except Exception as e:
        print(f"gradio_client не установлен ({type(e).__name__}: {e})")
        return None
    handle_file = None
    try:
        from gradio_client import handle_file as _hf
        handle_file = _hf
    except ImportError:
        try:
            from gradio_client.utils import handle_file as _hf
            handle_file = _hf
        except ImportError:
            def handle_file(p):
                return p
    tokens = []
    for name in ("HF_TOKEN", "HF_TOKEN_2"):
        t = (os.environ.get(name) or "").strip()
        if t:
            tokens.append((name, t))
    last_err = None
    for attempt in range(3):
        if attempt:
            time.sleep(3)
        if time.time() > deadline_ts:
            print(f"Оживление: исчерпан общий дедлайн — оставляю статику "
                  f"(последняя причина: {last_err})")
            return None
        token_name, token = tokens[attempt % len(tokens)] if tokens else ("анонимный", None)
        print(f"Оживление: попытка {attempt + 1}, токен {token_name}")
        t_att = time.time()
        try:
            candidates = []
            if token:
                candidates.append({"hf_token": token})
                candidates.append({"token": token})
            candidates.append({})
            client = None
            c_err = None
            for kw in candidates:
                try:
                    client = Client(HF_I2V_SPACE, **kw)
                    break
                except TypeError as e:
                    c_err = e
                    continue
            if client is None:
                raise RuntimeError(f"Client() не удался: {c_err}")

            # submit и result обёрнуты отдельно: JSONDecodeError на submit
            # значит signature mismatch (Space вернул HTML с 400), а на
            # result — уже ошибка выполнения. Без разделения в логе было
            # просто "JSONDecodeError", по которому ничего не диагностировать.
            try:
                job = client.submit(
                    input_image=handle_file(image_path),
                    prompt=prompt[:400],
                    # randomize_seed=True переопределял seed=42; фиксируем сид,
                    # чтобы прогоны были воспроизводимы.
                    steps=6, duration_seconds=4.0, guidance_scale=1, guidance_scale_2=1,
                    seed=42, randomize_seed=False, api_name="/generate_video")
            except json.JSONDecodeError as e:
                _log_raw_response(e, "submit: ответ не JSON")
                raise
            while not job.done():
                if time.time() > deadline_ts:
                    print("Оживление: дедлайн истёк, job не завершён — оставляю статику")
                    try:
                        job.cancel()
                    except Exception:
                        pass
                    return None
                time.sleep(2)
            try:
                result = job.result()
            except json.JSONDecodeError as e:
                _log_raw_response(e, "result: ответ не JSON")
                raise
            video = result[0] if isinstance(result, (list, tuple)) else result
            out = os.path.join(tmp, "scene1_anim.mp4")
            if isinstance(video, str) and video.startswith("http"):
                import urllib.request
                try:
                    with urllib.request.urlopen(video, timeout=60) as r, open(out, "wb") as f:
                        f.write(r.read())
                except Exception as e:
                    print(f"Оживление: скачивание не удалось ({type(e).__name__}: {e})")
                    return None
            else:
                shutil.copy(video, out)
            print(f"Сцена 1 оживлена за {time.time() - t_att:.0f} c")
            return out
        except Exception as e:
            last_err = e
            elapsed = time.time() - t_att
            print(f"Оживление: попытка {attempt + 1}/3 не удалась за "
                  f"{elapsed:.2f} c ({type(e).__name__}: {e})")
            # Быстрый отказ (<2 с) — это не временный сбой Space, а
            # signature mismatch или 401/403 по токену. Ретраить
            # бессмысленно: 3 попытки по 0.5 с только шумят в логах.
            if elapsed < 2.0:
                print("Оживление: быстрый отказ — вероятно signature/auth, "
                      "retry не поможет")
                break
    print(f"Space не сработала (последняя причина: {last_err}) — сцена останется статичной")
    return None


def animate_first_scene(image_path, prompt, tmp):
    """Оживление первой сцены. Основной путь — Kaggle GPU, фолбэк — HF Space.

    Порядок обратный прежнему: Space (ZeroGPU ~5 мин GPU в день) стала
    ненадёжной, а Kaggle (~30 ч в неделю) — стабильной, поэтому Kaggle
    идёт первым. Если Kaggle-секреты не заданы (KaggleSkipped) или ядро
    упало — включается старый путь через Space. Если и Space выключена
    (HF_I2V_SPACE пуст/off) — сцена остаётся статичной.

    USE_KAGGLE=off полностью выключает Kaggle-путь: без обращений к API,
    без 403 в логах, сцена сразу идёт в Space (или остаётся статичной,
    если и Space выключена).

    Замечание: в батч-пайплайне (generate_short.py) эта функция НЕ
    используется — там animate_scenes_batch вызывается напрямую. Функция
    оставлена для обратной совместимости со старым однопоточным режимом.
    """
    start = time.time()
    prompt = (prompt or "").strip() or \
        "gentle cartoon animation, subtle movement, smooth motion"

    # ---------- Основной путь: Kaggle ----------
    if not USE_KAGGLE:
        print("Kaggle отключен (USE_KAGGLE=off) — сразу пробую Space")
    else:
        kaggle_path = _try_kaggle_anim(image_path, prompt, tmp)
        if kaggle_path:
            print(f"Сцена 1 оживлена через Kaggle ({time.time() - start:.0f} c)")
            return kaggle_path

    # ---------- Фолбэк: HF Space ----------
    if not HF_I2V_SPACE or HF_I2V_SPACE.lower() in ("off", "no", "0", "false"):
        print("Space отключена (HF_I2V_SPACE пуст или off) — сцена останется статичной")
        return None
    return _try_space_anim(image_path, prompt, tmp,
                           deadline_ts=start + HF_ANIM_DEADLINE_SEC)


def build_anim_clip(anim_path, text, tmp, source_clip, hook_text=None, cap_index=0,
                    is_last=False, lang="ru"):
    """Собирает клип с оживлённым визуалом поверх исходного (статика/Ken Burns).

    cap_index — уникальный префикс для файлов субтитров, хук-плашки и
    timing-json. Без него батч-оживление нескольких сцен в одном tmp_ru
    писало бы в одни и те же файлы cap0a_*.png / hook0a_*.png / cap_t0.json
    и затирало друг друга: субтитры сцены N перекрывали бы субтитры сцены
    N+1, а hook-плашка первой сцены повисла бы на всех. generate_short.py
    передаёт cap_index=i (индекс сцены).

    anim_path открывается через safe_videoclip без fallback: анимация уже
    прошла animate_* и путь сюда попадает только при валидном файле —
    если он битый, лучше бросить понятную ошибку, чем молча подменить
    «оживление» статикой.

    is_last пробрасывается из generate_short.py, чтобы на оживлённой
    последней сцене не терять CTA-плашку (паритет с make_clip).
    """
    dur = source_clip.duration
    anim = safe_videoclip(anim_path, label=f"anim{cap_index}")
    ok = False
    try:
        scale = max(VIEW_W / anim.w, VIEW_H / anim.h)
        anim = anim.resize(scale).set_position(("center", "center"))
        if anim.duration < dur:
            # loop оборачивает исходный VideoFileClip: закрывать оригинал нельзя —
            # иначе рендер упадёт так же, как падал на обрезке озвучки.
            anim = anim.loop(duration=dur)
        anim = anim.set_duration(dur)
        try:
            anim = anim.fx(vfx.lum_contrast, lum=2, contrast=0.04)
        except Exception:
            pass
        # Уникальные префиксы на сцену — иначе файлы разных сцен затираются.
        cap_prefix = f"cap{cap_index}a"
        hook_prefix = f"hook{cap_index}a"
        anim_timing = os.path.join(tmp, f"cap_t{cap_index}.json")
        try:
            overlays = dynamic_captions(plain_text(text), tmp, cap_prefix, dur,
                                        timing_path=anim_timing)
        except Exception as e:
            print(f"Субтитры анимации не собрались ({type(e).__name__}: {str(e)[:80]}) — без плашек")
            overlays = []
        # Паритет с make_clip: тизер-плашка на не-последней оживлённой сцене.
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
        # Паритет с make_clip: хук — только у первой сцены, CTA — только
        # у последней.
        if cap_index == 0:
            hook = _hook_overlay(text, dur, tmp, hook_prefix, hook_text=hook_text)
            if hook:
                layers.append(hook)
        if is_last:
            cta = _cta_overlay(lang, dur, tmp)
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
            try: anim.close()
            except Exception: pass


def make_progress_bar(dur, height=PROGRESS_HEIGHT, color=(255, 210, 0), margin=PROGRESS_MARGIN):
    bottom = VIEW_H - height - margin

    def make_rgb(t):
        w = int(VIEW_W * min(1.0, max(0.0, t / max(0.001, dur))))
        frame = np.zeros((height, VIEW_W, 3), dtype=np.uint8)
        frame[:, :w] = color
        return frame

    def make_mask(t):
        w = int(VIEW_W * min(1.0, max(0.0, t / max(0.001, dur))))
        m = np.zeros((height, VIEW_W), dtype=np.float32)
        m[:, :w] = 1.0
        return m
    return (VideoClip(make_rgb, duration=dur)
            .set_mask(VideoClip(make_mask, ismask=True, duration=dur))
            .set_position((0, bottom)))
