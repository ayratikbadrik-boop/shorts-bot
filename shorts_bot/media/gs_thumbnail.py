# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)

import os
import re
from PIL import Image, ImageDraw, ImageEnhance
from shorts_bot.media.gs_api import _flux_safe
from shorts_bot.media.gs_captions import load_thumb_font, wrap_words
from shorts_bot.media.gs_imaging import cover_crop
from shorts_bot.infra.gs_config import THUMB_H, THUMB_MAX_BYTES, THUMB_ON, THUMB_TEXT, THUMB_W


def _log_if_oversize(path, tag):
    # FIX: если даже на q=55 файл > лимита — TG/YouTube его отклонят.
    # Раньше это проходило молча и выяснялось только по факту отказа.
    try:
        size = os.path.getsize(path)
    except OSError:
        return
    if size > THUMB_MAX_BYTES:
        print(f"{tag}: {size // 1024} КБ > лимита {THUMB_MAX_BYTES // 1024} КБ — "
              f"TG/YouTube могут отклонить")


def _thumb_from_scene(img0_path, tmp, bias=0.20):
    try:
        with Image.open(img0_path) as im:
            img = im.convert("RGB")
        scale = max(THUMB_W / img.width, THUMB_H / img.height)
        new_w = max(THUMB_W, int(round(img.width * scale)))
        new_h = max(THUMB_H, int(round(img.height * scale)))
        if (new_w, new_h) != img.size:
            img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        left = (new_w - THUMB_W) // 2
        top = int((new_h - THUMB_H) * bias)
        top = max(0, min(new_h - THUMB_H, top))
        img = img.crop((left, top, left + THUMB_W, top + THUMB_H))
        img = ImageEnhance.Contrast(img).enhance(1.08)
        path = os.path.join(tmp, "thumb_base.jpg")
        rgb = img.convert("RGB")
        rgb.save(path, "JPEG", quality=90, optimize=True)
        q = 90
        while os.path.getsize(path) > THUMB_MAX_BYTES and q > 55:
            q -= 8
            rgb.save(path, "JPEG", quality=q, optimize=True)
        _log_if_oversize(path, "Обложка из img0")
        print(f"Обложка из первого кадра: {path}")
        return path
    except Exception as e:
        print(f"Обложка из первого кадра не получилась ({str(e)[:60]})")
        return None


def make_thumbnail(topic, char, master, style, tmp, fallback_image=None):
    if not THUMB_ON:
        return None
    space_hint = (", главный объект в верхних двух третях кадра, "
                  "нижняя треть — размытый фон, свободное место под заголовок"
                  if THUMB_TEXT else "")
    who = f"{char}, " if char else ""
    thumb_prompt = (f"мультяшный герой, {who}радостное удивление, эмоциональная поза, "
                    f"сочный контрастный фон с лёгким боке на тему «{topic}», тёплый яркий свет{space_hint}")
    data = _flux_safe(thumb_prompt, master, style, label="обложка")
    print("Обложка: сгенерирована" if data else "Обложка: Alice ART отказал — fallback на img0")
    if data is not None:
        raw_path = os.path.join(tmp, "thumb_raw.png")
        path = os.path.join(tmp, "thumb_base.jpg")
        try:
            with open(raw_path, "wb") as f:
                f.write(data)
            with Image.open(raw_path) as im:
                img = im.convert("RGB")
            img = cover_crop(img, THUMB_W, THUMB_H)
            img = ImageEnhance.Contrast(img).enhance(1.08)
            rgb = img.convert("RGB")
            rgb.save(path, "JPEG", quality=90, optimize=True)
            q = 90
            while os.path.getsize(path) > THUMB_MAX_BYTES and q > 55:
                q -= 8
                rgb.save(path, "JPEG", quality=q, optimize=True)
            _log_if_oversize(path, "Обложка (Alice)")
            print(f"Обложка: {path}")
            return path
        except Exception as e:
            print(f"Обложка не сохранилась ({str(e)[:80]})")
    if fallback_image and os.path.exists(fallback_image):
        return _thumb_from_scene(fallback_image, tmp)
    return None


def _add_thumb_caption(src_jpg, dst_dir, caption_text, tag="ru"):
    if not THUMB_TEXT or not caption_text or not src_jpg:
        return src_jpg
    try:
        text = (caption_text or "").strip()
        if not text.endswith("?") and not text.endswith("!"):
            text = text.rstrip(".!") + "?"
        text = re.sub(r"\s+", " ", text).upper()
        with Image.open(src_jpg) as im:
            img = im.convert("RGBA")
        bar_h = int(img.height * 0.42)
        bar = Image.new("RGBA", (img.width, bar_h), (0, 0, 0, 0))
        bd = ImageDraw.Draw(bar)
        for y in range(bar_h):
            alpha = int(160 * (y / bar_h) ** 1.4)
            bd.rectangle([(0, y), (img.width, y + 1)], fill=(4, 4, 10, alpha))
        img.alpha_composite(bar, (0, img.height - bar_h))
        pad_x = int(img.width * 0.06)
        max_w = img.width - pad_x * 2
        chosen_font, chosen_lines, chosen_size = None, None, 60
        for size in (120, 110, 100, 92, 84, 76, 68, 60):
            font = load_thumb_font(size)
            lines = wrap_words(text.split(), font, max_w=max_w)
            if len(lines) <= 2:
                chosen_font, chosen_lines, chosen_size = font, lines, size
                break
        if chosen_font is None or chosen_lines is None:
            chosen_font = load_thumb_font(60)
            chosen_lines = wrap_words(text.split(), chosen_font, max_w=max_w)
            if len(chosen_lines) > 2:
                chosen_lines = chosen_lines[:2]
                chosen_lines[-1] = chosen_lines[-1] + ["…"]
        stroke = max(3, chosen_size // 18)
        shadow_steps = [(stroke + 2, stroke + 4, 180), (stroke, stroke + 2, 150),
                        (max(1, stroke // 2), max(1, stroke // 2 + 1), 120)]
        lh = int(chosen_size * 1.18)
        total_h = lh * len(chosen_lines)
        bottom_margin = int(img.height * 0.08)
        y = img.height - bottom_margin - total_h
        d = ImageDraw.Draw(img)
        for ln in chosen_lines:
            ln_text = " ".join(ln)
            w = int(chosen_font.getlength(ln_text))
            x = (img.width - w) // 2
            for dx, dy, alpha in shadow_steps:
                d.text((x + dx, y + dy), ln_text, font=chosen_font, fill=(0, 0, 0, alpha))
            d.text((x, y), ln_text, font=chosen_font, fill=(255, 220, 30, 255),
                   stroke_width=stroke, stroke_fill=(10, 10, 20, 255))
            y += lh
        out = os.path.join(dst_dir, f"thumb_{tag}.jpg")
        rgb = img.convert("RGB")
        rgb.save(out, "JPEG", quality=88, optimize=True)
        q = 88
        while os.path.getsize(out) > THUMB_MAX_BYTES and q > 55:
            q -= 8
            rgb.save(out, "JPEG", quality=q, optimize=True)
        _log_if_oversize(out, f"Обложка с подписью ({tag})")
        print(f"Обложка с подписью: {out}")
        return out
    except Exception as e:
        print(f"Подпись на обложке не легла ({str(e)[:80]})")
        return src_jpg
