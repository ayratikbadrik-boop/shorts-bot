# -*- coding: utf-8 -*-
"""Локальный стенд профилирования сборки RU-видео.

Стенд воспроизводит стадии `clips` (make_clip) и `render_ru`
(assemble_and_render) на СИНТЕТИЧЕСКИХ данных: без сети, без TTS,
без генерации изображений и без оживления. TTS подменяется локальной
функцией, которая пишет тональный WAV и timing-json; картинки сцен —
цветной шум с фигурами (достаточно деталей для честной работы Ken Burns
и кодера).

Запуск (нужен установленный moviepy 1.0.3 и imageio-ffmpeg):
    python -X utf8 scripts/profile_render.py --workdir .profile-render \
        --out .profile-render/result.json

Результат: таблица таймингов по шагам и JSON с разбиением сборки.
"""
import argparse
import io
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import wave

import numpy as np
from PIL import Image, ImageDraw

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import shorts_bot.infra.gs_pil_compat  # noqa: E402,F401  (PIL.ANTIALIAS для moviepy 1.x)
import shorts_bot.media.gs_clips as gs_clips  # noqa: E402
from shorts_bot.media import gs_render  # noqa: E402

# Сценарии: 6 сцен, в каждой 3 предложения (по 2-3 «фразы» субтитров).
SCENES = [
    {
        "text": "Почему кофе бодрит? Кофеин блокирует аденозин в мозге. "
                "Поэтому усталость отступает на несколько часов.",
        "voice_sec": 7.45,
    },
    {
        "text": "Но есть и обратная сторона. К вечеру печень перерабатывает кофеин. "
                "А если пить поздно, сон становится короче и тревожнее.",
        "voice_sec": 7.50,
    },
    {
        "text": "Учёные советуют знать свой предел. Для взрослого это примерно "
                "четыре чашки в день. И последняя — не позже шести вечера.",
        "voice_sec": 7.40,
    },
    {
        "text": "Запомни главное правило. Кофе — это инструмент, а не привычка. "
                "Пей его тогда, когда действительно нужна ясность.",
        "voice_sec": 7.55,
    },
    {
        "text": "Ещё один неожиданный факт. Кофеин не даёт энергии напрямую. "
                "Он лишь временно скрывает сигналы усталости.",
        "voice_sec": 7.45,
    },
    {
        "text": "Теперь ты знаешь больше. Проверь, сколько чашек пьёшь ты. "
                "И напиши в комментариях свой предел.",
        "voice_sec": 7.50,
    },
]

VOICE_FADE_END_PAD = 0.12  # apad=pad_dur=0.12 в mp3_to_wav


def _sentences(text):
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", text) if p.strip()]
    return parts or [text]


def _make_voice_wav(path, seconds, seed, sr=44100):
    """Похожий на речь сигнал: тональные гармоники с слоговой огибающей."""
    rng = np.random.RandomState(seed)
    n = int(seconds * sr)
    t = np.arange(n, dtype=np.float64) / sr
    env = 0.55 + 0.45 * np.sin(2 * np.pi * 4.2 * t + seed)
    carrier = (0.50 * np.sin(2 * np.pi * (165 + 25 * np.sin(2 * np.pi * 0.7 * t)) * t)
               + 0.30 * np.sin(2 * np.pi * (310 + 35 * np.sin(2 * np.pi * 1.1 * t)) * t)
               + 0.15 * rng.normal(0, 1, n))
    mono = np.clip(carrier * env * 0.28, -1.0, 1.0)
    stereo = np.stack([mono, mono * 0.96], axis=1)
    pcm = (stereo * 32767.0).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())


def _make_image(path, seed, size=(gs_clips.PRE_CROP_W, gs_clips.PRE_CROP_H)):
    """Цветной фон с градиентом, шумом и простыми фигурами."""
    rng = np.random.RandomState(seed)
    w, h = size
    x = np.linspace(0, 1, w)[None, :, None]
    y = np.linspace(0, 1, h)[:, None, None]
    base = rng.uniform(40, 200, size=3)
    img = (base + (x - 0.5) * rng.uniform(-80, 80, 3)
           + (y - 0.5) * rng.uniform(-100, 100, 3)
           + rng.normal(0, 16, (h, w, 3)))
    im = Image.fromarray(np.clip(img, 0, 255).astype(np.uint8))
    d = ImageDraw.Draw(im)
    for _ in range(9):
        cx, cy = int(rng.uniform(0, w)), int(rng.uniform(0, h))
        rx, ry = int(rng.uniform(40, 260)), int(rng.uniform(40, 360))
        color = tuple(int(c) for c in rng.uniform(10, 245, 3))
        d.ellipse([cx - rx, cy - ry, cx + rx, cy + ry], fill=color)
    im.save(path)


class _LocalTTS:
    """Заглушка TTS: пишет WAV и timing-json, никуда не ходит."""

    def __init__(self, scenes):
        self.scenes = scenes

    def __call__(self, text, path, timing_path=None, lang="ru"):
        idx = int(re.search(r"vo(\d+)\.wav$", path).group(1))
        voice = self.scenes[idx]["voice_sec"]
        _make_voice_wav(path, voice, seed=idx + 1)
        if timing_path:
            lines = _sentences(text)
            weights = np.array([max(1, len(s)) for s in lines], dtype=np.float64)
            raw = [round(float(voice * w / weights.sum()), 3) for w in weights]
            with open(timing_path, "w", encoding="utf-8") as fh:
                json.dump({"raw": raw, "lines": lines, "pause": 0.10,
                           "tease_after": 0, "tease_dur": 0.0}, fh,
                          ensure_ascii=False)
        return path


class _Tee(io.TextIOBase):
    def __init__(self, stream):
        self.stream = stream
        self.buf = []

    def write(self, s):
        self.buf.append(s)
        return self.stream.write(s)

    def flush(self):
        self.stream.flush()


def _host_info():
    info = {
        "python": platform.python_version(),
        "os": platform.platform(),
        "cpu_count": os.cpu_count(),
        "processor": platform.processor(),
    }
    for mod in ("moviepy", "imageio", "imageio_ffmpeg", "numpy", "PIL"):
        try:
            m = __import__(mod)
            info[mod] = getattr(m, "__version__", "?")
        except Exception as e:  # pragma: no cover - диагностика
            info[mod] = f"нет ({type(e).__name__})"
    try:
        exe = gs_render._ffmpeg_exe()
        r = subprocess.run([exe, "-version"], capture_output=True, text=True, timeout=20)
        info["ffmpeg"] = (r.stdout.splitlines() or [""])[0]
    except Exception as e:  # pragma: no cover
        info["ffmpeg"] = f"нет ({type(e).__name__})"
    return info


def run_profile(scenes=None, workdir=".profile-render"):
    scenes = scenes or SCENES
    n = len(scenes)
    tmp = os.path.join(workdir, "tmp")
    if os.path.isdir(tmp):
        shutil.rmtree(tmp)
    os.makedirs(tmp, exist_ok=True)
    out_dir = os.path.join(workdir, "out")
    if os.path.isdir(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir, exist_ok=True)

    t_prep = time.time()
    for i in range(n):
        _make_image(os.path.join(tmp, f"img{i}.png"), seed=i + 1)
    prep_sec = time.time() - t_prep

    gs_clips.tts = _LocalTTS(scenes)
    clips = []
    clip_build_sec = []
    try:
        for i, scene in enumerate(scenes):
            t = time.time()
            clip = gs_clips.make_clip(
                scene, i, tmp, style="profile", master="profile",
                reuse_image=None, lang="ru", is_last=(i == n - 1))
            clips.append(clip)
            clip_build_sec.append(round(time.time() - t, 3))
    finally:
        gs_clips.tts = _orig_tts

    print("--- assemble_and_render ---")
    tee = _Tee(sys.stdout)
    old_stdout = sys.stdout
    sys.stdout = tee
    t = time.time()
    try:
        gs_render.assemble_and_render(clips, tmp, os.path.join(out_dir, "short_ru.mp4"))
    finally:
        sys.stdout = old_stdout
        for c in clips:
            try:
                c.close()
            except Exception:
                pass
    assemble_wall_sec = round(time.time() - t, 3)

    text = "".join(tee.buf)
    profile = {}
    m = re.search(r"\[profile\] сборка: (.*?), итого ([\d.]+) с", text)
    if m:
        for key, val in re.findall(r"([а-яё]+) ([0-9.]+) с", m.group(1)):
            profile[key] = float(val)
        profile["итого"] = float(m.group(2))
    size_mb = None
    m2 = re.search(r"\((\d+) MiB\)", text)
    if m2:
        size_mb = int(m2.group(1))
    out_file = os.path.join(out_dir, "short_ru.mp4")
    if os.path.exists(out_file):
        size_mb = round(os.path.getsize(out_file) / 1024 / 1024, 2)

    return {
        "time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "workdir": os.path.abspath(workdir),
        "host": _host_info(),
        "params": {
            "scenes": n,
            "scene_durations_sec": [round(float(c.duration), 3) for c in clips],
            "RENDER_FPS": gs_render.RENDER_FPS,
            "RENDER_CRF": gs_render.RENDER_CRF,
            "RENDER_PRESET": gs_render.RENDER_PRESET,
            "LOOP_TAIL": gs_render.LOOP_TAIL,
            "XF": gs_render.XF,
            "MAX_TOTAL_SEC": gs_render.MAX_TOTAL_SEC,
            "still_motion_disabled": getattr(gs_clips, "_STILL_MOTION_DISABLE_AFTER", None),
        },
        "prep_sec": round(prep_sec, 3),
        "clip_build_sec": clip_build_sec,
        "clips_total_sec": round(sum(clip_build_sec), 3),
        "assemble_wall_sec": assemble_wall_sec,
        "assemble_profile_sec": profile,
        "out_size_mb": size_mb,
    }


_orig_tts = gs_clips.tts


def _print_summary(res):
    print("\n=== Итог профилирования ===")
    print("хост:", res["host"])
    print(f"сцены: {res['params']['scenes']} шт, длительности {res['params']['scene_durations_sec']}")
    print(f"make_clip: {res['clips_total_sec']} с (по сценам: {res['clip_build_sec']})")
    print(f"assemble_and_render: {res['assemble_wall_sec']} с")
    for k, v in res["assemble_profile_sec"].items():
        print(f"  {k}: {v} с")
    print(f"итоговый файл: {res['out_size_mb']} MiB")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Профилирование локальной сборки RU-видео")
    ap.add_argument("--workdir", default=".profile-render")
    ap.add_argument("--out", default=None, help="куда сохранить JSON с замерами")
    ap.add_argument("--scenes", type=int, default=None, help="взять первые N сцен")
    args = ap.parse_args(argv)
    scenes = SCENES[: args.scenes] if args.scenes else SCENES
    res = run_profile(scenes, args.workdir)
    _print_summary(res)
    out = args.out or os.path.join(args.workdir, "result.json")
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(res, fh, ensure_ascii=False, indent=2)
    print("JSON:", out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
