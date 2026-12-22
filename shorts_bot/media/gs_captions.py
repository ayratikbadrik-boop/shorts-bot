# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)
#
# Правки этого прохода:
# 1. load_segments: null-safe для pause / tease_after / tease_dur —
#    раньше "pause": null в timing-json молча ронял сборку субтитров
#    (float(None) → TypeError → try/except → return None).
# 2. build_caption_clips: кешируется один uint8 RGBA-массив вместо пары
#    (RGB-view + float64-маска). Пиковая память на кадр: 4 байта/пиксель
#    вместо ~12. На 30 кадрах × ~10 чанках × 6 сценах экономия ~600 МБ.
# 3. _badge_image: stroke_width включается только при наличии 4-го
#    элемента в stroke — защита от 3-tuple RGB.
# 4. caption_frame: ширина строки считается без двойного getlength(" ").
# 5. Комментарий о том, почему lru_cache пересоздаётся на каждый чанк.

import json
import os
import re
from functools import lru_cache
import numpy as np
import requests
from PIL import Image, ImageDraw, ImageFont
from shorts_bot.infra import gs_pil_compat  # noqa: F401  (фикс Image.ANTIALIAS для MoviePy)
from moviepy.editor import ImageClip, VideoClip
from shorts_bot.infra.gs_config import (CAPTION_ACTIVE, CAPTION_BG, CAPTION_IDLE, CAPTION_KEY, CAPTION_POP,
                       CAPTION_SIZE, CAPTION_WORDS, CAPTION_Y, CAPTION_MAX_W, CTA_DUR,
                       CTA_MAX_W, CTA_SIZE, CTA_Y, HOOK_DUR, HOOK_SIZE, HOOK_Y, LOGO_PATH,
                       TEASE_EN_LABEL, TEASE_RU_LABEL, TEASE_SIZE, TEASE_MAX_W, TEASE_Y,
                       THUMB_FONT, VIEW_H, VIEW_W, WATERMARK_OPACITY, WATERMARK_SIZE, XF,
                       RENDER_FPS)
from shorts_bot.media.gs_utils import scene_hook

_font_ready = False
_font_attempted = False


def ensure_font():
    """Скачивает Nunito, если его ещё нет.

    Логика флагов:
    - _font_ready=True: файл есть (или скачан ранее) — выходим.
    - font.ttf уже лежит на диске — помечаем готовым и выходим.
    - _font_attempted=True, но _font_ready=False: предыдущая попытка упала —
      не долбим сеть повторно, но и _font_ready=True НЕ ставим.
      (Раньше стояло _font_ready=True в этом случае, что врало о статусе.)
    """
    global _font_ready, _font_attempted
    if _font_ready:
        return
    if os.path.exists("font.ttf"):
        _font_ready = True
        return
    if _font_attempted:
        return
    _font_attempted = True
    try:
        css = requests.get("https://fonts.googleapis.com/css2?family=Nunito:wght@800",
                           headers={"User-Agent": "curl/8.0"}, timeout=20).text
        m = re.search(r"url\((https://[^)]+\.ttf)\)", css)
        if not m:
            print("Округлый шрифт не нашёлся")
            return
        data = requests.get(m.group(1), timeout=60).content
        if data[:4] not in (b"\x00\x01\x00\x00", b"true", b"OTTO"):
            print("Скачался не шрифт")
            return
        with open("font.ttf", "wb") as f:
            f.write(data)
        print("Округлый шрифт Nunito готов")
        _font_ready = True
    except Exception as e:
        print(f"Округлый шрифт не скачался ({str(e)[:60]})")


FONT_CANDIDATES = ["font.ttf",
                   "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                   "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                   "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
                   "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
                   "C:/Windows/Fonts/arialbd.ttf"]


def load_font(size):
    ensure_font()
    for p in FONT_CANDIDATES:
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


_thumb_font_ready = False
_thumb_font_attempted = False


def ensure_thumb_font():
    global _thumb_font_ready, _thumb_font_attempted
    if _thumb_font_ready:
        return
    if os.path.exists("thumb_font.ttf"):
        _thumb_font_ready = True
        return
    if _thumb_font_attempted:
        return
    _thumb_font_attempted = True
    family = (THUMB_FONT or "Lilita+One").strip()
    try:
        css = requests.get(f"https://fonts.googleapis.com/css2?family={family}",
                           headers={"User-Agent": "curl/8.0"}, timeout=20).text
        m = re.search(r"url\((https://[^)]+\.ttf)\)", css)
        if not m:
            print("Шрифт для обложки не нашёлся")
            return
        data = requests.get(m.group(1), timeout=60).content
        if data[:4] not in (b"\x00\x01\x00\x00", b"true", b"OTTO"):
            print("Для обложки скачался не шрифт")
            return
        with open("thumb_font.ttf", "wb") as f:
            f.write(data)
        print(f"Шрифт для обложки {family} готов")
        _thumb_font_ready = True
    except Exception as e:
        print(f"Шрифт для обложки не скачался ({str(e)[:60]})")


def load_thumb_font(size):
    ensure_thumb_font()
    if os.path.exists("thumb_font.ttf"):
        try:
            return ImageFont.truetype("thumb_font.ttf", size)
        except Exception:
            pass
    return load_font(size)


def chunk_text(text, max_words=CAPTION_WORDS):
    words = (text or "").split()
    chunks, cur = [], []
    for w in words:
        cur.append(w)
        if len(cur) >= max_words:
            chunks.append(" ".join(cur))
            cur = []
    if cur:
        chunks.append(" ".join(cur))
    return chunks or [text or ""]


def wrap_words(words, font, max_w=None):
    if max_w is None:
        max_w = CAPTION_MAX_W
    lines: list[list[str]] = []
    cur: list[str] = []
    for w in words:
        test = " ".join(cur + [w]).upper()
        if cur and font.getlength(test) > max_w:
            lines.append(cur)
            cur = [w]
        else:
            cur.append(w)
    if cur:
        lines.append(cur)
    return lines


def _is_keyword(w):
    w = w.strip(".,!?;:«»\"'()…—–-")
    if not w:
        return False
    if any(c.isdigit() for c in w):
        return True
    return len(w) >= 8


def caption_frame(words, active_idx, font):
    """Рендер плашки субтитров.

    Обводка 4 px + двойная тень вместо одной — субтитры уверенно читаются
    на светлом фоне (небо, снег), где раньше белый текст «плавал».
    """
    if not words:
        return Image.new("RGBA", (10, 10), (0, 0, 0, 0))
    lines = wrap_words(words, font)
    if not lines:
        return Image.new("RGBA", (10, 10), (0, 0, 0, 0))
    lh = int(CAPTION_SIZE * 1.3)
    pad_x, pad_y = 30, 16
    space_w = font.getlength(" ")
    widths = [int(sum(font.getlength(w.upper()) for w in ln)
                  + space_w * max(0, len(ln) - 1))
              for ln in lines]
    bw = max(widths) + pad_x * 2
    bh = lh * len(lines) + pad_y * 2
    img = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, bw - 1, bh - 1], radius=bh // 2, fill=CAPTION_BG)
    y, idx = pad_y, 0
    for li, ln in enumerate(lines):
        x = (bw - widths[li]) / 2
        for w in ln:
            if idx == active_idx:
                col = CAPTION_ACTIVE
            elif _is_keyword(w):
                col = CAPTION_KEY
            else:
                col = CAPTION_IDLE
            wu = w.upper()
            # Двойная тень + толстая обводка: объём и читаемость на светлом фоне.
            d.text((x + 3, y + 5), wu, font=font, fill=(0, 0, 0, 100))
            d.text((x + 1, y + 2), wu, font=font, fill=(0, 0, 0, 160))
            d.text((x, y), wu, font=font, fill=col,
                   stroke_width=4, stroke_fill=(0, 0, 0, 240))
            x += font.getlength(wu) + space_w
            idx += 1
        y += lh
    return img


def _badge_image(text, tmp, tag, size, fg, bg, stroke=(0, 0, 0, 0),
                 max_w=None, pad_x=28, pad_y=15):
    """Универсальная плашка: хук, CTA, тизер.

    stroke_width включается только если в stroke есть 4-й элемент
    и он ненулевой — иначе 3-tuple RGB вызовет IndexError.
    """
    if max_w is None:
        max_w = CAPTION_MAX_W
    font = load_font(size)
    lines = wrap_words(text.split(), font, max_w=max_w - pad_x * 2)
    lh = int(size * 1.22)
    widths = [int(font.getlength(" ".join(ln))) for ln in lines]
    bw = min(max_w, max(widths) + pad_x * 2) if widths else pad_x * 2
    bh = lh * len(lines) + pad_y * 2
    img = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, bw - 1, bh - 1], radius=min(28, bh // 2), fill=bg)
    has_stroke = len(stroke) > 3 and bool(stroke[3])
    y = pad_y
    for ln, width in zip(lines, widths, strict=False):
        ln_text = " ".join(ln)
        x = (bw - width) / 2
        d.text((x + 2, y + 3), ln_text, font=font, fill=(0, 0, 0, 90))
        d.text((x, y), ln_text, font=font, fill=fg,
               stroke_width=2 if has_stroke else 0,
               stroke_fill=stroke if has_stroke else None)
        y += lh
    path = os.path.join(tmp, f"{tag}.png")
    img.save(path)
    return path


def hook_overlay(text, dur, tmp, tag="hook", hook_text=None):
    text = ((hook_text or scene_hook(text) or "")).strip().upper()
    if not text or dur < 0.6:
        return None
    try:
        path = _badge_image(text, tmp, tag, HOOK_SIZE, (255, 255, 255, 255),
                            (8, 8, 14, 165), (0, 0, 0, 210), max_w=CAPTION_MAX_W)
        show = min(HOOK_DUR, dur)
        base = ImageClip(path, transparent=True).set_duration(show)

        def scale_at(t):
            if t < 0.22:
                return 0.6 + 0.55 * (t / 0.22)
            if t < 0.32:
                return 1.15 - 0.15 * ((t - 0.22) / 0.10)
            return 1.0
        base = base.resize(scale_at)
        return base.crossfadeout(min(0.25, show * 0.35)).set_position(("center", HOOK_Y))
    except Exception as e:
        print(f"Хук-плашка не собралась ({str(e)[:60]})")
        return None


def cta_overlay(lang, dur, tmp):
    if dur < 1.0:
        return None
    label = "SUBSCRIBE!" if lang == "en" else "ПОДПИШИСЬ!"
    try:
        path = _badge_image(label, tmp, f"cta_{lang}", CTA_SIZE, (10, 10, 15, 255),
                            (255, 210, 0, 238), (0, 0, 0, 0),
                            max_w=CTA_MAX_W, pad_x=34, pad_y=16)
        show = min(CTA_DUR, dur)
        return (ImageClip(path, transparent=True)
                .set_start(max(0.0, dur - show)).set_duration(show)
                .crossfadein(min(0.2, show * 0.3)).set_position(("center", CTA_Y)))
    except Exception as e:
        print(f"CTA-плашка не собралась ({str(e)[:60]})")
        return None


def tease_overlay(start, gap, tmp, lang, tag="tease"):
    if gap <= 0.05 or start < 0:
        return None
    label = TEASE_EN_LABEL if lang == "en" else TEASE_RU_LABEL
    try:
        path = _badge_image(label, tmp, tag, TEASE_SIZE, (255, 244, 214, 255),
                            (232, 119, 34, 235), (0, 0, 0, 170),
                            max_w=TEASE_MAX_W, pad_x=26, pad_y=13)
        vis = min(gap + 0.8, 2.2)
        return (ImageClip(path, transparent=True)
                .set_duration(vis)
                .crossfadein(min(0.12, max(gap * 0.3, 0.05)))
                .crossfadeout(min(0.3, vis * 0.35))
                .set_start(max(0.0, start))
                .set_position(("center", TEASE_Y)))
    except Exception as e:
        print(f"Плашка тизера не собралась ({str(e)[:60]})")
        return None


# Совместимость со старыми приватными именами (их используют gs_clips
# и потенциальный внешний код).
_hook_overlay = hook_overlay
_cta_overlay = cta_overlay
_tease_overlay = tease_overlay


def load_segments(timing_path, dur):
    """Тайминги субтитров, отмасштабированные под фактическую длительность.

    ratio = dur / total: если озвучку обрезали по MAX_SCENE_DUR, все
    сегменты пропорционально сжимаются под новую длину. Поэтому
    предупреждение «субтитры поплывут при обрезке» в gs_clips — ложное.

    None-safe для pause / tease_after / tease_dur: JSON может содержать
    "pause": null — раньше float(None) падал, try/except возвращал None,
    и субтитры молча переставали строиться вообще.
    """
    try:
        with open(timing_path, encoding="utf-8") as f:
            data = json.load(f)
        raw, lines = data.get("raw") or [], data.get("lines") or []
        pause = float(data.get("pause") or 0.0)
        tease_after = int(data.get("tease_after") or 0)
        tease_dur = float(data.get("tease_dur") or 0.0)
        if not raw or not lines or len(raw) != len(lines):
            return None
        total = sum(raw) + pause * (len(raw) - 1) + tease_dur
        if total <= 0:
            return None
        ratio = dur / total
        segs, t = [], 0.0
        for idx, (d, line) in enumerate(zip(raw, lines, strict=False), 1):
            segs.append({"text": line, "start": t, "dur": d * ratio})
            t += d * ratio + pause * ratio
            if tease_after and idx == tease_after:
                t += tease_dur * ratio
        return segs
    except Exception:
        return None


def build_caption_clips(segs, tmp, tag, dur):
    pad = XF if XF > 0 else 0
    font = load_font(CAPTION_SIZE)
    frame_cache: dict[tuple, Image.Image] = {}

    def _cached_frame(words, idx):
        key = (tuple(words), idx)
        img = frame_cache.get(key)
        if img is None:
            img = caption_frame(words, idx, font)
            frame_cache[key] = img
        return img

    overlays = []
    for s_i, seg in enumerate(segs):
        chunks = chunk_text(seg["text"])
        weights = [max(1, len(c)) for c in chunks]
        total = float(sum(weights))
        nxt = segs[s_i + 1]["start"] if s_i + 1 < len(segs) else dur
        t = seg["start"]
        for k, ch in enumerate(chunks):
            d = seg["dur"] * weights[k] / total
            start, end = t, t + d
            t = end
            if k == len(chunks) - 1:
                end = nxt
            start = max(0.0, start)
            end = min(end, dur - pad)
            if end - start < 0.15:
                continue
            words = ch.split()
            if not words:
                continue
            ww = [max(1, len(w)) for w in words]
            wsum = float(sum(ww))
            edges, wt = [0.0], 0.0
            for wc in ww:
                wt += d * wc / wsum
                edges.append(wt)
            base_size = _cached_frame(words, -1).size
            words_t = tuple(words)
            edges_t = tuple(edges)

            # lru_cache пересоздаётся на каждый чанк (функция объявлена
            # в цикле) — кеш локален для чанка. Это ожидаемо: между
            # чанками разделяется только _cached_frame (PIL-картинка
            # без pop-скейла), а дорогая часть — caption_frame — уже
            # кешируется там. make_rgba кеширует композит (RGBA-массив)
            # для rgb_frame и mask_frame одного tt_r.
            @lru_cache(maxsize=32)
            def make_rgba(tt_r, words_t=words_t, edges_t=edges_t,
                          base_size=base_size):
                idx = 0
                for wi in range(len(words_t)):
                    if tt_r + 1e-6 >= edges_t[wi]:
                        idx = wi
                    else:
                        break
                scale = 1.0
                if CAPTION_POP > 0 and tt_r - edges_t[idx] < CAPTION_POP:
                    scale = 1 + 0.14 * max(0.0, 1 - (tt_r - edges_t[idx]) / CAPTION_POP)
                img = _cached_frame(list(words_t), idx)
                if scale > 1.0:
                    img = img.resize((max(1, int(img.width * scale)),
                                      max(1, int(img.height * scale))), Image.Resampling.LANCZOS)
                canvas = Image.new("RGBA", base_size, (0, 0, 0, 0))
                # paste с alpha-каналом как маской, а не alpha_composite:
                # при pop-скейле img может вылезти за base_size, а
                # alpha_composite требует dest >= 0 — падает ValueError.
                # paste корректно обрезает по краям холста.
                canvas.paste(img, ((base_size[0] - img.width) // 2,
                                   (base_size[1] - img.height) // 2), img.split()[3])
                return np.array(canvas)

            def rgb_frame(tt, mk=make_rgba):
                # view (без копии): moviepy 1.x не модифицирует кадр in-place.
                return mk(round(tt * RENDER_FPS) / RENDER_FPS)[:, :, :3]

            def mask_frame(tt, mk=make_rgba):
                return (mk(round(tt * RENDER_FPS) / RENDER_FPS)[:, :, 3]
                        .astype(np.float32) / 255.0)

            clip = (VideoClip(rgb_frame, ismask=False).set_duration(end - start)
                    .set_mask(VideoClip(mask_frame, ismask=True).set_duration(end - start))
                    .set_start(start).set_position(("center", CAPTION_Y), relative=True))
            overlays.append(clip)
    return overlays


def dynamic_captions(text, tmp, tag, dur, timing_path=None):
    pad = XF if XF > 0 else 0
    segs = load_segments(timing_path, dur) if timing_path else None
    if not segs:
        segs = [{"text": text, "start": 0.0, "dur": max(1.0, dur - pad)}]
    return build_caption_clips(segs, tmp, tag, dur)


def watermark_clip(dur, tmp):
    if not os.path.exists(LOGO_PATH):
        return None
    try:
        with Image.open(LOGO_PATH) as im:
            logo = im.convert("RGBA")
        target = WATERMARK_SIZE
        logo = logo.resize((target, max(1, int(logo.height * target / logo.width))), Image.Resampling.LANCZOS)
        alpha = logo.split()[3].point(lambda a: int(a * WATERMARK_OPACITY))
        logo.putalpha(alpha)
        path = os.path.join(tmp, "wm.png")
        logo.save(path)
        return ImageClip(path, transparent=True).set_duration(dur)
    except Exception as e:
        print(f"Водяной знак не собрался ({str(e)[:60]})")
        return None


def vignette_clip(dur, tmp, strength=0.30, tag="vignette"):
    path = os.path.join(tmp, f"{tag}.png")
    if not os.path.exists(path):
        y, x = np.ogrid[:VIEW_H, :VIEW_W]
        cx, cy = VIEW_W / 2, VIEW_H / 2
        r = np.sqrt((x - cx) ** 2 + (y - cy) ** 2) / max(cx, cy)
        alpha = np.clip(strength * (r ** 2.2), 0, 1)
        rgba = np.zeros((VIEW_H, VIEW_W, 4), dtype=np.uint8)
        rgba[..., 3] = (alpha * 255).astype(np.uint8)
        Image.fromarray(rgba, "RGBA").save(path)
    return ImageClip(path, transparent=True).set_duration(dur)
