# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)

import random, wave
import numpy as np

def make_music(duration, path):
    sr = 44100
    total = int(duration * sr)
    rng = random.Random(random.randint(1, 10**9))
    audio = np.zeros(total)
    chords = [[220.00, 261.63, 329.63], [174.61, 220.00, 261.63],
              [261.63, 329.63, 392.00], [196.00, 246.94, 293.66]]
    bass_roots = [110.00, 87.31, 130.81, 98.00]
    bpm = 90
    beat = 60.0 / bpm
    bar = 4 * beat
    i = 0
    while i * bar < duration:
        ch = chords[i % len(chords)]
        start = int(i * bar * sr)
        end = min(total, int((i + 1) * bar * sr) + int(1.5 * sr))
        if start >= total:
            break
        t = np.arange(end - start) / sr
        env = np.clip(t / 1.2, 0, 1) * np.clip(((end - start) / sr - t) / 1.5, 0, 1)
        seg_a = np.zeros(end - start)
        for f in ch:
            seg_a += np.sin(2 * np.pi * f * t) + 0.4 * np.sin(2 * np.pi * 2 * f * t + 0.3)
        audio[start:end] += seg_a * env * 0.10
        i += 1
    i = 0
    while i * bar < duration:
        f = bass_roots[i % len(bass_roots)]
        start = int(i * bar * sr)
        ln = int(bar * 0.9 * sr)
        end = min(total, start + ln)
        if end > start:
            t = np.arange(end - start) / sr
            audio[start:end] += np.sin(2 * np.pi * f * t) * np.exp(-2.5 * t) * 0.28
        i += 1
    penta = [220.00, 261.63, 293.66, 329.63, 392.00, 440.00]
    tt = 0.0
    while tt < duration:
        f = penta[rng.randrange(len(penta))]
        start = int(tt * sr)
        ln = int(1.2 * sr)
        end = min(total, start + ln)
        if end > start:
            t = np.arange(end - start) / sr
            note = (np.sin(2 * np.pi * f * t) + 0.3 * np.sin(2 * np.pi * 2 * f * t)) * np.exp(-3.0 * t)
            audio[start:end] += note * 0.09
        tt += rng.choice([0.6, 0.75, 0.9, 1.2])
    kd = 0.15
    kt = np.linspace(0, kd, int(sr * kd), endpoint=False)
    kick = np.sin(2 * np.pi * (80 * np.exp(-kt * 20) + 40) * kt) * np.exp(-kt * 25) * 0.20
    tt = 0.0
    while tt < duration:
        idx = int(tt * sr)
        if idx + len(kick) < total:
            audio[idx:idx + len(kick)] += kick
        tt += beat
    hd = 0.05
    ht = np.linspace(0, hd, int(sr * hd), endpoint=False)
    hat_rng = np.random.RandomState(1)
    hat = hat_rng.randn(len(ht)) * np.exp(-ht * 80) * 0.05
    tt = 0.0
    while tt < duration:
        idx = int(tt * sr)
        if idx + len(hat) < total:
            audio[idx:idx + len(hat)] += hat
        tt += beat / 2
    audio = np.convolve(audio, np.ones(48) / 48, mode="same")
    fade = int(2.0 * sr)
    if total > 2 * fade:
        audio[:fade] *= np.linspace(0, 1, fade)
        audio[-fade:] *= np.linspace(1, 0, fade)
    peak = float(np.max(np.abs(audio))) or 1.0
    audio = audio / peak * 0.5
    delayed = np.zeros_like(audio)
    d = int(0.012 * sr)
    delayed[d:] = audio[:-d]
    pcm = (np.stack([audio, delayed], axis=1) * 32767).astype(np.int16)
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())
    print(f"Музыка: {duration:.0f} сек, 90 BPM")


def make_pop(path, sr=44100):
    dur = 0.22
    t = np.linspace(0, dur, int(sr * dur), endpoint=False)
    f = 700 * np.exp(-t * 14) + 160
    sig = np.sin(2 * np.pi * np.cumsum(f) / sr) * np.exp(-t * 22)
    rng = np.random.RandomState(7)
    sig += 0.12 * rng.randn(len(t)) * np.exp(-t * 60)
    peak = float(np.max(np.abs(sig))) or 1.0
    sig = sig / peak * 0.85
    pcm = (np.stack([sig, sig], axis=1) * 32767).astype(np.int16)
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())


def make_whoosh(path, sr=44100):
    dur = 0.35
    n = int(sr * dur)
    t = np.linspace(0, dur, n, endpoint=False)
    rng = np.random.RandomState(13)
    noise = rng.randn(n)
    smooth = np.convolve(noise, np.ones(60) / 60, mode="same")
    env = np.exp(-((t - dur / 2) / (dur / 3.2)) ** 2)
    # 20 мс fade-in: убирает высокочастотный «тик» в самом начале,
    # когда envelope ещё не нулевой. Финальный хвост не трогаем.
    fade_in = min(n, int(0.02 * sr))
    if fade_in > 0:
        env[:fade_in] *= np.linspace(0.0, 1.0, fade_in)
    sig = smooth * env * 1.6
    peak = float(np.max(np.abs(sig))) or 1.0
    sig = sig / peak * 0.7
    pcm = (np.stack([sig, sig], axis=1) * 32767).astype(np.int16)
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())
