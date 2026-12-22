# -*- coding: utf-8 -*-
"""Автоматический контент-QA готового ролика (ROADMAP, Фаза 2).

Модуль собирает JSON-сериализуемый отчёт контроля качества по файлу видео и
сопутствующим данным:

- тишина / сбой TTS         — ffmpeg silencedetect (+ проверка отсутствия аудио);
- чёрные кадры              — ffmpeg blackdetect;
- громкость                 — ffmpeg ebur128 (integrated LUFS, true peak, LRA);
- рассинхрон субтитров      — чистая проверка сегментов gs_captions.load_segments;
- переполнение текста обложки — чистая проверка по ограничениям gs_thumbnail.

Публичный API:
    run_video_qa(video_path, *, captions=None, cover_text=None, ...) -> dict
    check_captions(captions, duration_sec, ...) -> list[dict]
    check_cover_text(cover_text, ...) -> list[dict]
    parse_blackdetect(...), parse_silencedetect(...), parse_ebur128(...)

Отчёт: {"ok": bool, "issues": [{"code", "severity", "message", ...}], "metrics": {...}}.
ok = False только если есть issue с severity="error" (контентный брак).
Отсутствие ffmpeg/ffprobe, таймаут или ненулевой код возврата — severity="warning":
инфраструктурная проблема не должна молча блокировать публикацию и не должна
ронять пайплайн; вызывающий код сам решает по полю issues. Контентные дефекты
(тишина, чёрные кадры, LUFS вне допуска, рассинхрон субтитров, переполнение
обложки, отсутствие аудио) — severity="error".

Env-пороги читаются через gs_settings в момент вызова (патч os.environ работает):
    QA_SILENCE_MIN_SEC=1.5                минимальная длительность тишины (с)
    QA_SILENCE_DB=-45                     порог silencedetect (дБ)
    QA_BLACK_MIN_SEC=0.4                  минимальная длительность чёрного участка (с)
    QA_BLACK_PIX_TH=0.10                  порог яркости пикселя «чёрный» (pix_th, 0..1; как у ffmpeg)
    QA_BLACK_PIC_TH=0.98                  доля чёрных пикселей в кадре (pic_th, 0..1)
    QA_LUFS_TARGET=-14                    целевая интегрированная громкость (LUFS)
    QA_LUFS_TOLERANCE=3                   допуск ±LUFS
    QA_CAPTION_END_TOLERANCE_SEC=0.35     допуск конца последнего субтитра (с)
    QA_CAPTION_OVERLAP_TOLERANCE_SEC=0.05 допуск перекрытия интервалов (с)
    QA_COVER_MAX_LINES=2                  максимум строк заголовка обложки
    QA_FFMPEG_TIMEOUT_SEC=120             таймаут прохода ffmpeg (с)
    QA_FFPROBE_TIMEOUT_SEC=15             таймаут ffprobe (с)
"""
from __future__ import annotations

import json
import logging
import math
import re
import subprocess

from shorts_bot.infra.gs_config import THUMB_H, THUMB_W
from shorts_bot.infra.gs_settings import get_float, get_int

log = logging.getLogger(__name__)

# Дефолты порогов (перекрываются env-переменными QA_*).
DEFAULT_SILENCE_MIN_SEC = 1.5
DEFAULT_SILENCE_DB = -45.0
DEFAULT_BLACK_MIN_SEC = 0.4
DEFAULT_BLACK_PIX_TH = 0.10   # pix_th: порог яркости пикселя (что считать чёрным)
DEFAULT_BLACK_PIC_TH = 0.98   # pic_th: доля чёрных пикселей в кадре
DEFAULT_LUFS_TARGET = -14.0
DEFAULT_LUFS_TOLERANCE = 3.0
DEFAULT_CAPTION_END_TOLERANCE_SEC = 0.35
DEFAULT_CAPTION_OVERLAP_TOLERANCE_SEC = 0.05
DEFAULT_COVER_MAX_LINES = 2
DEFAULT_FFMPEG_TIMEOUT_SEC = 120.0
DEFAULT_FFPROBE_TIMEOUT_SEC = 15.0
SILENT_LUFS = -60.0

# Те же размеры шрифтов, что перебирает gs_thumbnail._add_thumb_caption.
COVER_FONT_SIZES = (120, 110, 100, 92, 84, 76, 68, 60)
# Средняя ширина заглавного глифа жирного дисплейного шрифта (Lilita One)
# относительно кегля. Используется, если не передан measure_width.
_COVER_CHAR_WIDTH_RATIO = 0.62
_COVER_HEIGHT_MARGIN_RATIO = 0.08
_COVER_SIDE_PADDING_RATIO = 0.06
_COVER_BAR_HEIGHT_RATIO = 0.42
_COVER_LINE_HEIGHT_RATIO = 1.18

_BLACK_RE = re.compile(
    r"black_start:\s*([0-9]+(?:\.[0-9]+)?)\s+black_end:\s*([0-9]+(?:\.[0-9]+)?)"
    r"\s+black_duration:\s*([0-9]+(?:\.[0-9]+)?)"
)
_SILENCE_START_RE = re.compile(r"silence_start:\s*(-?[0-9]+(?:\.[0-9]+)?)")
_SILENCE_END_RE = re.compile(
    r"silence_end:\s*(-?[0-9]+(?:\.[0-9]+)?)\s*\|\s*silence_duration:\s*([0-9]+(?:\.[0-9]+)?)"
)
_LUFS_RE = re.compile(r"\bI:\s*(-?(?:[0-9]+(?:\.[0-9]+)?|inf))\s*LUFS")
_LRA_RE = re.compile(r"\bLRA:\s*(-?(?:[0-9]+(?:\.[0-9]+)?|inf))\s*LU")
_PEAK_RE = re.compile(r"\bPeak:\s*(-?(?:[0-9]+(?:\.[0-9]+)?|inf))\s*dBFS")
_DURATION_RE = re.compile(r"Duration:\s*([0-9]+):([0-9]+):([0-9]+(?:\.[0-9]+)?)")

def _issue(code, severity, message, **extra):
    item = {"code": code, "severity": severity, "message": message}
    item.update(extra)
    return item

def _env_float(name, default):
    def _warn(raw):
        log.warning("gs_qa: %s=%r не число — беру %s", name, raw, default)
    try:
        return get_float(name, float(default), on_invalid=_warn)
    except Exception:
        return float(default)

def _env_int(name, default):
    def _warn(raw):
        log.warning("gs_qa: %s=%r не int — беру %s", name, raw, default)
    try:
        return get_int(name, int(default), on_invalid=_warn)
    except Exception:
        return int(default)

def _load_thresholds(timeout=None):
    """Текущие пороги QA (env читается в момент вызова)."""
    def _pos(value, floor):
        try:
            value = float(value)
        except (TypeError, ValueError):
            return floor
        if not math.isfinite(value) or value < floor:
            return floor
        return value

    ff_timeout = _env_float("QA_FFMPEG_TIMEOUT_SEC", DEFAULT_FFMPEG_TIMEOUT_SEC)
    if timeout is not None:
        try:
            ff_timeout = float(timeout)
        except (TypeError, ValueError):
            pass
    return {
        "silence_min_sec": _pos(_env_float("QA_SILENCE_MIN_SEC", DEFAULT_SILENCE_MIN_SEC), 0.05),
        "silence_db": _env_float("QA_SILENCE_DB", DEFAULT_SILENCE_DB),
        "black_min_sec": _pos(_env_float("QA_BLACK_MIN_SEC", DEFAULT_BLACK_MIN_SEC), 0.05),
        "black_pix_th": min(1.0, _pos(_env_float("QA_BLACK_PIX_TH", DEFAULT_BLACK_PIX_TH), 0.0)),
        "black_pic_th": min(1.0, _pos(_env_float("QA_BLACK_PIC_TH", DEFAULT_BLACK_PIC_TH), 0.0)),
        "lufs_target": _env_float("QA_LUFS_TARGET", DEFAULT_LUFS_TARGET),
        "lufs_tolerance": _pos(_env_float("QA_LUFS_TOLERANCE", DEFAULT_LUFS_TOLERANCE), 0.0),
        "caption_end_tolerance_sec": _pos(
            _env_float("QA_CAPTION_END_TOLERANCE_SEC", DEFAULT_CAPTION_END_TOLERANCE_SEC), 0.0),
        "caption_overlap_tolerance_sec": _pos(
            _env_float("QA_CAPTION_OVERLAP_TOLERANCE_SEC", DEFAULT_CAPTION_OVERLAP_TOLERANCE_SEC), 0.0),
        "cover_max_lines": max(1, _env_int("QA_COVER_MAX_LINES", DEFAULT_COVER_MAX_LINES)),
        "ffmpeg_timeout_sec": _pos(ff_timeout, 1.0),
        "ffprobe_timeout_sec": _pos(
            _env_float("QA_FFPROBE_TIMEOUT_SEC", DEFAULT_FFPROBE_TIMEOUT_SEC), 1.0),
    }

def _text(value):
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)

def _safe_float(value):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(out):
        return None
    return out

def _round(value, nd=3):
    if value is None:
        return None
    try:
        return round(float(value), nd)
    except (TypeError, ValueError):
        return None

def _fmt_num(value):
    return f"{float(value):g}"

def _ffmpeg_exe():
    """Как в gs_render/gs_clips: imageio_ffmpeg, иначе ffmpeg из PATH."""
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"

def _ffprobe_exe():
    return "ffprobe"

# ---------------------------------------------------------------------------
# Чистые парсеры вывода ffmpeg
# ---------------------------------------------------------------------------

def parse_blackdetect(stderr, *, min_duration=0.0):
    """Участки из строк blackdetect: [{start, end, duration}]."""
    text = _text(stderr)
    segments = []
    for m in _BLACK_RE.finditer(text):
        start = float(m.group(1))
        end = float(m.group(2))
        dur = float(m.group(3))
        if dur <= 0:
            dur = max(0.0, end - start)
        if dur + 1e-6 < float(min_duration or 0.0):
            continue
        segments.append({"start": _round(start), "end": _round(end), "duration": _round(dur)})
    return segments

def parse_silencedetect(stderr, *, min_duration=0.0, duration_sec=None):
    """Участки из строк silencedetect: [{start, end, duration}].

    Незакрытый silence_start в конце файла закрывается по duration_sec
    (если длительность известна).
    """
    text = _text(stderr)
    min_duration = float(min_duration or 0.0)
    segments = []
    open_start = None
    for line in text.splitlines():
        if "silence_start:" in line:
            m = _SILENCE_START_RE.search(line)
            if m:
                open_start = max(0.0, float(m.group(1)))
        if "silence_end:" in line:
            m = _SILENCE_END_RE.search(line)
            if m and open_start is not None:
                end = float(m.group(1))
                dur = end - open_start
                if dur < 0:
                    dur = float(m.group(2))
                if duration_sec is not None and end > duration_sec:
                    end = float(duration_sec)
                    dur = max(0.0, end - open_start)
                if dur > 0 and dur + 1e-6 >= min_duration:
                    segments.append({"start": _round(open_start), "end": _round(end),
                                     "duration": _round(dur)})
                open_start = None
    if open_start is not None and duration_sec is not None:
        end = float(duration_sec)
        dur = end - open_start
        if dur > 0 and dur + 1e-6 >= min_duration:
            segments.append({"start": _round(open_start), "end": _round(end),
                             "duration": _round(dur)})
    return segments

def parse_ebur128(stderr):
    """Итоговые метрики ebur128: {lufs_integrated, lra_lu, true_peak_dbfs}.

    -inf/nan и отсутствие строки → None.
    """
    text = _text(stderr)

    def _last(pattern):
        matches = pattern.findall(text)
        if not matches:
            return None
        token = matches[-1].strip().lower()
        if token in ("inf", "+inf", "-inf", "nan"):
            return None
        try:
            value = float(token)
        except ValueError:
            return None
        return value if math.isfinite(value) else None

    return {
        "lufs_integrated": _last(_LUFS_RE),
        "lra_lu": _last(_LRA_RE),
        "true_peak_dbfs": _last(_PEAK_RE),
    }

def _parse_duration_from_stderr(stderr):
    m = _DURATION_RE.search(_text(stderr))
    if not m:
        return None
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))

# ---------------------------------------------------------------------------
# Чистая проверка субтитров
# ---------------------------------------------------------------------------

def _normalize_captions(captions):
    """Сегменты субтитров → (spans, invalid_issues).

    spans: [(index, start, end)]. Поддерживается формат gs_captions.load_segments
    ({"text", "start", "dur"}), а также {"start", "end"}, пары (start, end)
    и обёртка {"segments"|"segs"|"captions": [...]}.
    """
    invalid = []
    if captions is None:
        return [], invalid
    data = captions
    if isinstance(data, dict):
        for key in ("segments", "segs", "captions"):
            if key in data:
                data = data.get(key)
                break
        else:
            data = [data]
    if data is None:
        return [], invalid
    if isinstance(data, (str, bytes)):
        invalid.append(_issue("captions_invalid_data", "warning",
                              "Субтитры переданы строкой — проверка пропущена",
                              count=1))
        return [], invalid
    try:
        items = list(data)
    except TypeError:
        invalid.append(_issue("captions_invalid_data", "warning",
                              "Субтитры не являются списком сегментов — проверка пропущена",
                              count=1))
        return [], invalid

    spans = []
    bad = 0
    for idx, item in enumerate(items):
        start = end = None
        dur = None
        if isinstance(item, dict):
            start = _safe_float(item.get("start"))
            dur = _safe_float(item.get("dur")) if item.get("dur") is not None else None
            end = _safe_float(item.get("end")) if item.get("end") is not None else None
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            start = _safe_float(item[0])
            end = _safe_float(item[1])
        if start is None:
            bad += 1
            continue
        if end is None:
            if dur is None:
                bad += 1
                continue
            end = start + dur
        spans.append((idx, start, end))
    if bad:
        invalid.append(_issue("captions_invalid_data", "warning",
                              f"Некорректных сегментов субтитров: {bad} — пропущены",
                              count=bad))
    return spans, invalid

def check_captions(captions, duration_sec, *, tolerance_sec=None,
                   overlap_tolerance_sec=None):
    """Чистая проверка таймингов субтитров → список issues.

    Проверяет: отрицательные старты, перевёрнутые/нулевые интервалы,
    перекрытия соседних сегментов и выход за длительность ролика
    (последний субтитр не позже duration_sec + tolerance_sec).
    """
    issues = []
    spans, invalid = _normalize_captions(captions)
    issues.extend(invalid)
    if not spans:
        return issues
    if tolerance_sec is None:
        tolerance_sec = _env_float("QA_CAPTION_END_TOLERANCE_SEC", DEFAULT_CAPTION_END_TOLERANCE_SEC)
    if overlap_tolerance_sec is None:
        overlap_tolerance_sec = _env_float(
            "QA_CAPTION_OVERLAP_TOLERANCE_SEC", DEFAULT_CAPTION_OVERLAP_TOLERANCE_SEC)
    tolerance_sec = float(tolerance_sec)
    overlap_tolerance_sec = max(0.0, float(overlap_tolerance_sec))

    negative = [{"index": idx, "start": _round(start)} for idx, start, _end in spans if start < 0]
    if negative:
        issues.append(_issue(
            "captions_negative_start", "error",
            f"Субтитры: отрицательный старт у {len(negative)} сегмент(ов): "
            f"{negative[0]['start']} с",
            segments=negative[:10], count=len(negative)))

    inverted = [{"index": idx, "start": _round(start), "end": _round(end)}
                for idx, start, end in spans if end < start - 1e-9]
    if inverted:
        issues.append(_issue(
            "captions_negative_duration", "error",
            f"Субтитры: конец раньше старта у {len(inverted)} сегмент(ов)",
            segments=inverted[:10], count=len(inverted)))

    zero = [idx for idx, start, end in spans if abs(end - start) <= 1e-9]
    if zero:
        issues.append(_issue(
            "captions_zero_duration", "warning",
            f"Субтитры: нулевая длительность у {len(zero)} сегмент(ов)",
            indices=zero[:10], count=len(zero)))

    valid = sorted((s for s in spans if s[2] >= s[1]), key=lambda s: (s[1], s[2]))
    overlaps = []
    for prev, cur in zip(valid, valid[1:], strict=False):
        if cur[1] < prev[2] - overlap_tolerance_sec - 1e-9:
            overlaps.append({
                "prev_index": prev[0], "next_index": cur[0],
                "prev_end": _round(prev[2]), "next_start": _round(cur[1]),
                "overlap_sec": _round(prev[2] - cur[1]),
            })
    if overlaps:
        issues.append(_issue(
            "captions_overlap", "error",
            f"Субтитры: перекрытие интервалов в {len(overlaps)} месте(ах) "
            f"(макс. {max(o['overlap_sec'] for o in overlaps)} с)",
            overlaps=overlaps[:10], count=len(overlaps)))

    if duration_sec is not None:
        duration_sec = float(duration_sec)
        limit = duration_sec + tolerance_sec
        late = [{"index": idx, "start": _round(start), "end": _round(end)}
                for idx, start, end in spans if end > limit + 1e-9]
        if late:
            last_end = max(end for _idx, _start, end in spans)
            issues.append(_issue(
                "captions_desync", "error",
                f"Субтитры расходятся с видео: последний конец {last_end:.2f} с > "
                f"длительность {duration_sec:.2f} с + допуск {tolerance_sec:.2f} с",
                last_end_sec=_round(last_end), duration_sec=_round(duration_sec),
                tolerance_sec=_round(tolerance_sec),
                overshoot_sec=_round(last_end - duration_sec),
                segments=late[:10], count=len(late)))
    return issues

def _caption_metrics(captions, duration_sec, tolerance_sec):
    spans, invalid = _normalize_captions(captions)
    last_end = max((end for _idx, _start, end in spans), default=None)
    return {
        "checked": True,
        "count": len(spans),
        "invalid": len(invalid),
        "last_end_sec": _round(last_end),
        "duration_sec": _round(duration_sec),
        "tolerance_sec": _round(tolerance_sec),
    }

# ---------------------------------------------------------------------------
# Чистая проверка текста обложки (по ограничениям gs_thumbnail._add_thumb_caption)
# ---------------------------------------------------------------------------

def _normalize_cover_text(text):
    text = (text or "").strip()
    if not text:
        return ""
    if not text.endswith("?") and not text.endswith("!"):
        text = text.rstrip(".!") + "?"
    return re.sub(r"\s+", " ", text).upper()

def _estimate_text_width(text, size):
    return _COVER_CHAR_WIDTH_RATIO * float(size) * len(text)

def _wrap_by_width(words, measure, max_w):
    lines, cur = [], []
    for w in words:
        test = " ".join(cur + [w])
        if cur and measure(test) > max_w:
            lines.append(cur)
            cur = [w]
        else:
            cur.append(w)
    if cur:
        lines.append(cur)
    return lines

def _layout_cover_text(cover_text, *, width=None, height=None, max_lines=None,
                       measure_width=None):
    """Раскладка заголовка обложки по тем же правилам, что gs_thumbnail.

    Возвращает dict с метриками и флагом fits. Чистая функция: не грузит
    шрифты и не ходит в сеть (ширина оценивается эвристикой или measure_width).
    """
    width = int(width if width is not None else THUMB_W)
    height = int(height if height is not None else THUMB_H)
    max_lines = max(1, int(max_lines if max_lines is not None else DEFAULT_COVER_MAX_LINES))
    text = _normalize_cover_text(cover_text)
    if not text:
        return {"checked": False, "fits": True}

    measure = measure_width if measure_width is not None else _estimate_text_width
    pad_x = int(width * _COVER_SIDE_PADDING_RATIO)
    max_w = width - pad_x * 2
    bottom_margin = int(height * _COVER_HEIGHT_MARGIN_RATIO)
    available_h = height - bottom_margin
    words = text.split()

    chosen_size, chosen_lines, truncated = None, None, False
    for size in COVER_FONT_SIZES:
        lines = _wrap_by_width(words, lambda s, sz=size: measure(s, sz), max_w)
        if len(lines) <= max_lines:
            chosen_size, chosen_lines = size, lines
            break
    full_lines_at_min = None
    if chosen_size is None:
        chosen_size = COVER_FONT_SIZES[-1]
        full_lines_at_min = _wrap_by_width(words, lambda s: measure(s, chosen_size), max_w)
        chosen_lines = [list(ln) for ln in full_lines_at_min[:max_lines]]
        chosen_lines[-1] = chosen_lines[-1] + ["…"]
        truncated = True

    line_texts = [" ".join(ln) for ln in chosen_lines]
    widths = [float(measure(ln, chosen_size)) for ln in line_texts]
    line_width = max(widths) if widths else 0.0
    lh = int(chosen_size * _COVER_LINE_HEIGHT_RATIO)
    total_h = lh * len(line_texts)
    width_ok = line_width <= max_w + 1e-6
    height_ok = total_h <= available_h + 1e-6
    fits = (not truncated) and width_ok and height_ok and len(line_texts) <= max_lines
    required_lines = len(full_lines_at_min) if full_lines_at_min is not None else None
    if required_lines is None and not fits and len(line_texts) <= max_lines and width_ok and not height_ok:
        required_lines = len(line_texts)

    return {
        "checked": True,
        "text": text,
        "width": width,
        "height": height,
        "max_lines": max_lines,
        "font_size": chosen_size,
        "lines": line_texts,
        "line_count": len(line_texts),
        "required_lines": required_lines,
        "truncated": truncated,
        "fits": fits,
        "width_ok": width_ok,
        "height_ok": height_ok,
        "max_width": _round(max_w),
        "line_width": _round(line_width),
        "total_height": total_h,
        "available_height": available_h,
    }

def _cover_issues(layout):
    if not layout.get("checked") or layout.get("fits"):
        return []
    reasons = []
    if layout.get("truncated"):
        reasons.append(
            f"не помещается в {layout['max_lines']} строк(и) даже кеглем {layout['font_size']} "
            f"(нужно строк: {layout.get('required_lines')})")
    if not layout.get("width_ok", True):
        reasons.append(f"строка шире {layout['max_width']} px ({layout['line_width']} px)")
    if not layout.get("height_ok", True):
        reasons.append(
            f"блок текста выше доступной высоты ({layout['total_height']} > {layout['available_height']} px)")
    message = "Текст обложки не помещается: " + "; ".join(reasons or ["переполнение"])
    return [_issue(
        "cover_text_overflow", "error", message,
        font_size=layout.get("font_size"), lines=layout.get("lines"),
        line_count=layout.get("line_count"), max_lines=layout.get("max_lines"),
        required_lines=layout.get("required_lines"), truncated=layout.get("truncated"),
        line_width=layout.get("line_width"), max_width=layout.get("max_width"),
        total_height=layout.get("total_height"), available_height=layout.get("available_height"),
        width=layout.get("width"), height=layout.get("height"))]

def check_cover_text(cover_text, *, width=None, height=None, max_lines=None,
                     measure_width=None):
    """Чистая проверка переполнения текста обложки → список issues."""
    if cover_text is None or not str(cover_text).strip():
        return []
    if max_lines is None:
        max_lines = max(1, _env_int("QA_COVER_MAX_LINES", DEFAULT_COVER_MAX_LINES))
    layout = _layout_cover_text(cover_text, width=width, height=height,
                                max_lines=max_lines, measure_width=measure_width)
    return _cover_issues(layout)

# ---------------------------------------------------------------------------
# Вызовы ffprobe / ffmpeg
# ---------------------------------------------------------------------------

def _probe_media(path, timeout):
    """ffprobe → (info_dict|None, error_kind|None). error_kind: missing/timeout/failed."""
    args = [_ffprobe_exe(), "-v", "error", "-show_entries",
            "format=duration:stream=codec_type,codec_name", "-of", "json", str(path)]
    try:
        p = subprocess.run(args, capture_output=True, timeout=timeout)
    except FileNotFoundError:
        return None, "missing"
    except subprocess.TimeoutExpired:
        return None, "timeout"
    except (OSError, subprocess.SubprocessError):
        return None, "failed"
    if getattr(p, "returncode", 0) != 0:
        return None, "failed"
    try:
        data = json.loads(_text(getattr(p, "stdout", "")) or "{}")
    except (ValueError, TypeError):
        return None, "failed"
    if not isinstance(data, dict):
        return None, "failed"
    fmt = data.get("format") if isinstance(data.get("format"), dict) else {}
    duration = _safe_float(fmt.get("duration"))
    streams = data.get("streams")
    has_video = has_audio = None
    video_codec = audio_codec = None
    if isinstance(streams, list):
        has_video = has_audio = False
        for st in streams:
            if not isinstance(st, dict):
                continue
            ctype = st.get("codec_type")
            if ctype == "video":
                has_video = True
                video_codec = st.get("codec_name") or video_codec
            elif ctype == "audio":
                has_audio = True
                audio_codec = st.get("codec_name") or audio_codec
    return {"duration_sec": duration, "has_video": has_video, "has_audio": has_audio,
            "video_codec": video_codec, "audio_codec": audio_codec}, None

def _build_ffmpeg_args(ffmpeg, video_path, *, use_video, use_audio, th):
    args = [ffmpeg, "-hide_banner", "-nostats", "-nostdin", "-i", str(video_path)]
    if use_video:
        args += ["-vf", f"blackdetect=d={_fmt_num(th['black_min_sec'])}"
                        f":pix_th={_fmt_num(th['black_pix_th'])}"
                        f":pic_th={_fmt_num(th['black_pic_th'])}"]
    if use_audio:
        args += ["-af", (f"silencedetect=noise={_fmt_num(th['silence_db'])}dB"
                         f":d={_fmt_num(th['silence_min_sec'])}"
                         ",ebur128=peak=true")]
    if not use_video:
        args += ["-vn"]
    if not use_audio:
        args += ["-an"]
    args += ["-f", "null", "-"]
    return args

def _invoke_ffmpeg(args, timeout):
    try:
        p = subprocess.run(args, capture_output=True, timeout=timeout)
    except FileNotFoundError:
        return None, "missing"
    except subprocess.TimeoutExpired as e:
        return {"stderr": _text(getattr(e, "stderr", "")),
                "stdout": _text(getattr(e, "stdout", "")),
                "returncode": -1}, "timeout"
    except (OSError, subprocess.SubprocessError):
        return None, "failed"
    return {"stderr": _text(getattr(p, "stderr", "")),
            "stdout": _text(getattr(p, "stdout", "")),
            "returncode": getattr(p, "returncode", 0)}, None

def _run_ffmpeg_analysis(video_path, *, has_video, has_audio, th):
    """Один проход ffmpeg: blackdetect + silencedetect + ebur128 → null."""
    use_video = has_video is not False
    use_audio = has_audio is not False
    if not use_video and not use_audio:
        return {"status": "skipped", "stderr": "", "use_video": False,
                "use_audio": False, "audio_absent": False}
    ff = _ffmpeg_exe()
    timeout = th["ffmpeg_timeout_sec"]
    args = _build_ffmpeg_args(ff, video_path, use_video=use_video,
                              use_audio=use_audio, th=th)
    res, err = _invoke_ffmpeg(args, timeout)
    if err is not None:
        return {"status": err, "stderr": (res or {}).get("stderr", ""),
                "use_video": use_video, "use_audio": use_audio, "audio_absent": False}
    if res["returncode"] != 0 and use_audio and has_audio is None:
        # ffprobe не подсказал состав потоков, а ffmpeg ругнулся на аудио —
        # пробуем ещё раз только с видеофильтрами.
        low = res["stderr"].lower()
        audio_problem = ("matches no streams" in low or "no such stream" in low
                         or "does not contain any stream" in low
                         or ("audio" in low and "stream" in low))
        if audio_problem:
            retry_args = _build_ffmpeg_args(ff, video_path, use_video=use_video,
                                            use_audio=False, th=th)
            res2, err2 = _invoke_ffmpeg(retry_args, timeout)
            if err2 is None and res2["returncode"] == 0:
                return {"status": "ok", "stderr": res2["stderr"],
                        "use_video": use_video, "use_audio": False, "audio_absent": True}
    if res["returncode"] != 0:
        return {"status": "failed", "stderr": res["stderr"],
                "use_video": use_video, "use_audio": use_audio, "audio_absent": False}
    return {"status": "ok", "stderr": res["stderr"], "use_video": use_video,
            "use_audio": use_audio, "audio_absent": False}

# ---------------------------------------------------------------------------
# Главная функция
# ---------------------------------------------------------------------------

def run_video_qa(video_path, *, captions=None, cover_text=None, cover_width=None,
                 cover_height=None, measure_width=None, timeout=None):
    """Собирает QA-отчёт по готовому ролику.

    Параметры:
        video_path      — путь к mp4 (или любому файлу, читаемому ffmpeg);
        captions        — сегменты субтитров (gs_captions.load_segments: список
                          {"text","start","dur"} или {"start","end"}); None — пропуск;
        cover_text      — заголовок обложки (как в gs_thumbnail._add_thumb_caption);
        cover_width/height — размеры обложки (по умолчанию THUMB_W/THUMB_H);
        measure_width   — callable(text, font_size) -> px для проверки обложки;
        timeout         — таймаут ffmpeg-прохода, с (перекрывает QA_FFMPEG_TIMEOUT_SEC).

    Возвращает {"ok": bool, "issues": [...], "metrics": {...}}.
    Никогда не бросает исключение: инфраструктурные сбои → warning-issue.
    """
    issues = []
    metrics = {
        "video_path": str(video_path),
        "duration_sec": None,
        "has_video": None,
        "has_audio": None,
        "video_codec": None,
        "audio_codec": None,
        "silence_segments": [],
        "silence_count": 0,
        "silence_total_sec": 0.0,
        "silence_max_sec": 0.0,
        "black_segments": [],
        "black_count": 0,
        "black_total_sec": 0.0,
        "black_fraction": 0.0,
        "lufs_integrated": None,
        "lufs_target": None,
        "lufs_tolerance": None,
        "lufs_ok": None,
        "true_peak_dbfs": None,
        "lra_lu": None,
        "captions": {"checked": False},
        "cover": {"checked": False},
        "thresholds": {},
        "tools": {"ffprobe": "ok", "ffmpeg": "ok"},
    }
    try:
        th = _load_thresholds(timeout)
        metrics["thresholds"] = {k: v for k, v in th.items() if not k.endswith("_timeout_sec")}
        metrics["lufs_target"] = _round(th["lufs_target"])
        metrics["lufs_tolerance"] = _round(th["lufs_tolerance"])

        # 1. ffprobe: длительность + состав потоков
        probe, probe_err = _probe_media(video_path, th["ffprobe_timeout_sec"])
        has_video = has_audio = None
        if probe is None:
            metrics["tools"]["ffprobe"] = probe_err or "failed"
            if probe_err == "missing":
                issues.append(_issue(
                    "qa_ffprobe_missing", "warning",
                    "ffprobe не найден — длительность ролика неизвестна, "
                    "проверка состава потоков пропущена"))
            elif probe_err == "timeout":
                issues.append(_issue(
                    "qa_ffprobe_timeout", "warning",
                    "ffprobe: таймаут — длительность ролика неизвестна"))
            else:
                issues.append(_issue(
                    "qa_ffprobe_failed", "warning",
                    "ffprobe не смог прочитать файл — длительность ролика неизвестна"))
        else:
            metrics["duration_sec"] = _round(probe.get("duration_sec"))
            has_video = probe.get("has_video")
            has_audio = probe.get("has_audio")
            metrics["has_video"] = has_video
            metrics["has_audio"] = has_audio
            metrics["video_codec"] = probe.get("video_codec")
            metrics["audio_codec"] = probe.get("audio_codec")
            if has_video is False:
                issues.append(_issue("no_video", "error",
                                     "В файле нет видеодорожки"))
            if has_audio is False:
                issues.append(_issue("no_audio", "error",
                                     "В файле нет аудиодорожки (сбой TTS/микса)"))

        # 2. Один проход ffmpeg: blackdetect + silencedetect + ebur128
        analysis = _run_ffmpeg_analysis(video_path, has_video=has_video,
                                        has_audio=has_audio, th=th)
        status = analysis.get("status")
        stderr = analysis.get("stderr") or ""
        metrics["tools"]["ffmpeg"] = status
        if status == "missing":
            issues.append(_issue(
                "qa_ffmpeg_missing", "warning",
                "ffmpeg не найден — проверки тишины, чёрных кадров и громкости пропущены"))
        elif status == "timeout":
            issues.append(_issue(
                "qa_ffmpeg_timeout", "warning",
                f"ffmpeg QA-проход превысил таймаут {th['ffmpeg_timeout_sec']:g} с — "
                "проверки тишины, чёрных кадров и громкости пропущены"))
        elif status == "failed":
            tail = stderr.strip()[-300:]
            issues.append(_issue(
                "qa_ffmpeg_failed", "warning",
                "ffmpeg QA-проход завершился с ошибкой — проверки тишины, чёрных кадров "
                "и громкости пропущены", stderr_tail=tail))
        elif analysis.get("audio_absent") and has_audio is None:
            has_audio = False
            metrics["has_audio"] = False
            issues.append(_issue("no_audio", "error",
                                 "В файле нет аудиодорожки (сбой TTS/микса)"))

        if status == "ok":
            # Длительность из stderr ffmpeg, если ffprobe не смог
            if metrics["duration_sec"] is None:
                d = _parse_duration_from_stderr(stderr)
                if d is not None:
                    metrics["duration_sec"] = _round(d)
            duration_sec = metrics["duration_sec"]

            # 3. Чёрные кадры
            if analysis.get("use_video"):
                black = parse_blackdetect(stderr, min_duration=th["black_min_sec"])
                black_total = sum(seg["duration"] for seg in black)
                metrics["black_segments"] = black
                metrics["black_count"] = len(black)
                metrics["black_total_sec"] = _round(black_total)
                if duration_sec and duration_sec > 0:
                    metrics["black_fraction"] = _round(black_total / duration_sec, 4)
                if black:
                    frac = metrics["black_fraction"] or 0.0
                    issues.append(_issue(
                        "black_frames", "error",
                        f"Чёрные кадры: {len(black)} участк(ов), {black_total:.2f} с "
                        f"({frac * 100:.1f}% ролика)",
                        segments=black[:10], count=len(black),
                        total_sec=_round(black_total), fraction=metrics["black_fraction"]))

            # 4. Тишина и громкость
            if analysis.get("use_audio"):
                silence = parse_silencedetect(stderr, min_duration=th["silence_min_sec"],
                                              duration_sec=duration_sec)
                silence_total = sum(seg["duration"] for seg in silence)
                silence_max = max((seg["duration"] for seg in silence), default=0.0)
                metrics["silence_segments"] = silence
                metrics["silence_count"] = len(silence)
                metrics["silence_total_sec"] = _round(silence_total)
                metrics["silence_max_sec"] = _round(silence_max)
                if silence:
                    issues.append(_issue(
                        "silence_detected", "error",
                        f"Тишина в аудио: {len(silence)} участк(ов), суммарно "
                        f"{silence_total:.2f} с, макс. пауза {silence_max:.2f} с "
                        f"(порог {th['silence_min_sec']:g} с)",
                        segments=silence[:10], count=len(silence),
                        total_sec=_round(silence_total), max_sec=_round(silence_max),
                        min_sec=_round(th["silence_min_sec"])))

                eb = parse_ebur128(stderr)
                lufs = eb.get("lufs_integrated")
                metrics["lufs_integrated"] = _round(lufs)
                metrics["true_peak_dbfs"] = _round(eb.get("true_peak_dbfs"))
                metrics["lra_lu"] = _round(eb.get("lra_lu"))
                target = th["lufs_target"]
                tolerance = th["lufs_tolerance"]
                if lufs is None or lufs <= SILENT_LUFS:
                    metrics["lufs_ok"] = False
                    issues.append(_issue(
                        "audio_silence", "error",
                        "Аудиодорожка тихая или пустая: интегрированная громкость "
                        f"{'не измерена (-inf/тишина)' if lufs is None else f'{lufs:.1f} LUFS'}",
                        lufs_integrated=_round(lufs), target=_round(target),
                        tolerance=_round(tolerance)))
                else:
                    lufs_ok = abs(lufs - target) <= tolerance + 1e-9
                    metrics["lufs_ok"] = lufs_ok
                    if not lufs_ok:
                        issues.append(_issue(
                            "lufs_out_of_range", "error",
                            f"Громкость {lufs:.1f} LUFS вне допуска "
                            f"{target:g} ± {tolerance:g} LUFS",
                            lufs_integrated=_round(lufs), target=_round(target),
                            tolerance=_round(tolerance),
                            delta=_round(lufs - target)))

        # 5. Субтитры (без ffmpeg)
        if captions is not None:
            issues.extend(check_captions(
                captions, metrics["duration_sec"],
                tolerance_sec=th["caption_end_tolerance_sec"],
                overlap_tolerance_sec=th["caption_overlap_tolerance_sec"]))
            metrics["captions"] = _caption_metrics(
                captions, metrics["duration_sec"], th["caption_end_tolerance_sec"])
            if metrics["duration_sec"] is None and metrics["captions"].get("count"):
                issues.append(_issue(
                    "captions_desync_unchecked", "warning",
                    "Длительность ролика неизвестна — рассинхрон субтитров не проверен"))

        # 6. Текст обложки (без ffmpeg)
        if cover_text is not None and str(cover_text).strip():
            w = cover_width if cover_width is not None else THUMB_W
            h = cover_height if cover_height is not None else THUMB_H
            layout = _layout_cover_text(
                cover_text, width=w, height=h, max_lines=th["cover_max_lines"],
                measure_width=measure_width)
            metrics["cover"] = layout
            issues.extend(_cover_issues(layout))
    except Exception as e:  # QA не должен ронять пайплайн
        log.warning("gs_qa: внутренняя ошибка QA: %s", e)
        issues.append(_issue("qa_internal_error", "warning",
                             f"Внутренняя ошибка QA: {str(e)[:200]}"))

    ok = not any(item.get("severity") == "error" for item in issues)
    return {"ok": ok, "issues": issues, "metrics": metrics}
