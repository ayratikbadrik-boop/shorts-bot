# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)

import os, shutil, subprocess, wave
import numpy as np
from PIL import Image
from moviepy.editor import (AudioClip, AudioFileClip, CompositeAudioClip,
                            CompositeVideoClip, ImageClip, concatenate_videoclips)
from gs_clips import _cover_crop, make_progress_bar
from gs_config import (LOOP_TAIL, MUSIC_DUCK, MUSIC_VOLUME, POP_VOLUME, RENDER_BUFSIZE,
                       RENDER_CRF, RENDER_FPS, RENDER_MAXRATE, RENDER_PRESET, VIEW_H, VIEW_W,
                       WHOOSH_VOLUME, XF, ZOOM_AMOUNT)
from gs_sound import make_music, make_pop, make_whoosh


def _silent_audio(duration=60.0):
    # было: lambda t: 0  → moviepy ждёт массив на канал, лучше явный массив
    return AudioClip(lambda t: np.zeros(2, dtype=np.float32),
                     duration=duration, fps=44100).set_start(0)


def _ffmpeg_exe():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def normalize_audio(path):
    """Однопроходный loudnorm в -14 LUFS. faststart и стерео 48k сохраняются."""
    if not os.path.exists(path):
        return
    ff = _ffmpeg_exe()
    out = (path[:-4] if path.endswith(".mp4") else path) + "_ln.mp4"
    try:
        p = subprocess.run(
            [ff, "-y", "-i", path,
             "-c:v", "copy",
             "-af", "loudnorm=I=-14:TP=-1.0:LRA=11",
             "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
             "-movflags", "+faststart",          # <-- важно: иначе faststart теряется
             out],
            capture_output=True, timeout=180)
    except subprocess.TimeoutExpired:
        print("loudnorm: таймаут 180 с — пропускаю нормализацию")
        try: os.remove(out)
        except OSError: pass
        return
    except Exception as e:
        print(f"loudnorm не удался ({str(e)[:80]})")
        try: os.remove(out)
        except OSError: pass
        return
    if p.returncode == 0 and os.path.exists(out):
        shutil.move(out, path)
        print("Звук выровнен до -14 LUFS")
    else:
        print(f"loudnorm не удался ({p.stderr.decode('utf-8', 'ignore')[-300:]})")
        try: os.remove(out)
        except OSError: pass


def _moving_avg(a, win):
    win = max(1, int(win))
    if win <= 1 or len(a) <= win:
        return a.astype(np.float32, copy=False)
    c = np.cumsum(np.concatenate(([0.0], a.astype(np.float64))))
    out = (c[win:] - c[:-win]) / win
    left = win // 2
    right = len(a) - len(out) - left
    return np.pad(out, (left, max(0, right)), mode="edge").astype(np.float32)


def _get_voice_envelope(clips, total_dur, xf, fps=44100):
    n = int(total_dur * fps)
    env = np.zeros(n, dtype=np.float32)
    offset = 0.0
    for c in clips:
        wav = getattr(c, "_wav_path", None)
        if wav and os.path.exists(wav):
            try:
                with wave.open(wav, "rb") as w:
                    rate, nch = w.getframerate(), w.getnchannels()
                    raw = (np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
                           .astype(np.float32) / 32767.0)
                if nch > 1:
                    raw = raw.reshape(-1, nch).max(axis=1)
                if rate != fps and len(raw) > 1:
                    idx = np.linspace(0, len(raw) - 1, int(len(raw) * fps / rate))
                    raw = raw[idx.astype(int)]
                chunk = np.abs(raw)[:int(c.duration * fps)]
                start = int(offset * fps)
                end = min(start + len(chunk), n)
                if end > start:
                    env[start:end] = np.maximum(env[start:end], chunk[:end - start])
            except Exception as e:
                print(f"Envelope сцены не получен ({type(e).__name__}: {e})")
        offset += c.duration - xf
    last_nz = np.nonzero(env)[0]
    if len(last_nz):
        j = int(last_nz[-1])
        k = min(n, j + int(1.5 * fps))
        if k > j:
            env[j:k] = np.maximum(env[j:k],
                                  np.linspace(env[j], 0.0, k - j, dtype=np.float32))
    return env


def _duck_music_wav(music_path, voice_env, volume, tmp, fps=44100, duck=MUSIC_DUCK):
    if not os.path.exists(music_path):
        print(f"WARN: музыки нет ({music_path}) — работаю без фона")
        return _silent_audio()
    if duck <= 0 or voice_env is None:
        return AudioFileClip(music_path).volumex(volume).set_start(0)
    try:
        with wave.open(music_path, "rb") as w:
            rate = w.getframerate()
            nch = w.getnchannels()
            raw = (np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
                   .astype(np.float32) / 32767.0)
        if nch > 1:
            raw = raw.reshape(-1, nch)
        else:
            raw = raw.reshape(-1, 1)
        n = min(len(raw), len(voice_env))
        if n < fps:
            return AudioFileClip(music_path).volumex(volume).set_start(0)
        m = raw[:n].copy()
        env = _moving_avg(voice_env[:n], 0.18 * fps)
        threshold = max(0.005, float(env.max()) * 0.07)
        active = _moving_avg((env > threshold).astype(np.float32), 0.25 * fps)
        gain = 1.0 - duck * np.clip(active, 0.0, 1.0)
        gain = np.clip(gain, 0.40, 1.0)
        m *= gain[:, None]
        m *= volume
        out_path = os.path.join(tmp, "music_ducked.wav")
        pcm = (np.clip(m, -1.0, 1.0) * 32767).astype(np.int16)
        with wave.open(out_path, "wb") as w:
            w.setnchannels(nch)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(pcm.tobytes())
        print(f"Музыка: ducking применён ({n / fps:.1f} сек)")
        return AudioFileClip(out_path).set_start(0)
    except Exception as e:
        print(f"Приглушение музыки не удалось ({type(e).__name__}: {e}) — обычный фон")
        if os.path.exists(music_path):
            return AudioFileClip(music_path).volumex(volume).set_start(0)
        return _silent_audio()


def assemble_and_render(clips, tmp, out_path):
    if not clips:
        raise RuntimeError("assemble_and_render: пустой список клипов")
    resources = []

    def _track(c):
        if c is not None:
            resources.append(c)
        return c

    try:
        if XF > 0:
            faded = [c.crossfadein(XF) for c in clips[1:]]
            final = _track(concatenate_videoclips([clips[0]] + faded, method="compose", padding=-XF))
        else:
            final = _track(concatenate_videoclips(clips, method="compose"))
        if LOOP_TAIL > 0 and clips:
            try:
                first_img = os.path.join(tmp, "img0.png")
                if os.path.exists(first_img):
                    with Image.open(first_img) as im:
                        pil0 = im.convert("RGB")
                    if pil0.size != (VIEW_W, VIEW_H):
                        pil0 = _cover_crop(pil0, VIEW_W, VIEW_H)
                    tail_img = os.path.join(tmp, "loop_tail.png")
                    pil0.save(tail_img)
                    tail = ImageClip(tail_img).set_duration(LOOP_TAIL)
                    if ZOOM_AMOUNT > 0:
                        tail = tail.resize(lambda t, d=LOOP_TAIL, z=ZOOM_AMOUNT * 0.5: 1 + z * (t / d))
                    fade = min(0.4, LOOP_TAIL / 2)
                    tail = tail.crossfadein(fade).set_position("center")
                    final = _track(concatenate_videoclips([final, tail], method="compose", padding=-fade))
                    print(f"Петля финала: кроссфейд последней сцены в первый кадр (+{LOOP_TAIL:.1f} с)")
            except Exception as e:
                print(f"Хвост петли не добавился ({str(e)[:80]})")
        pops, whooshes = [], []
        if POP_VOLUME > 0:
            try:
                pop_path = os.path.join(tmp, "pop.wav")
                make_pop(pop_path)
                starts = [0.0]
                for c in clips[:-1]:
                    starts.append(starts[-1] + c.duration - XF)
                pops = [_track(AudioFileClip(pop_path).volumex(POP_VOLUME).set_start(s)) for s in starts]
                if WHOOSH_VOLUME > 0:
                    whoosh_path = os.path.join(tmp, "whoosh.wav")
                    make_whoosh(whoosh_path)
                    whooshes = [_track(AudioFileClip(whoosh_path).volumex(WHOOSH_VOLUME)
                                .set_start(max(0.0, s - 0.15))) for s in starts[1:]]
            except Exception as e:
                print(f"Звуковые эффекты не добавились ({e})")
        music_path = os.path.join(tmp, "music.wav")
        make_music(final.duration + 0.5, music_path)
        voice_env = _get_voice_envelope(clips, final.duration, XF)
        music = _track(_duck_music_wav(music_path, voice_env, MUSIC_VOLUME, tmp))
        parts = ([final.audio] if final.audio is not None else []) + [music] + pops + whooshes
        final = _track(final.set_audio(CompositeAudioClip(parts)))
        orig_audio = final.audio
        bar = make_progress_bar(final.duration)
        final = _track(CompositeVideoClip([final, bar], size=(VIEW_W, VIEW_H)))
        if orig_audio is not None:
            final = _track(final.set_audio(orig_audio))
        else:
            print("WARN: у итогового клипа нет аудио — музыка не сгенерировалась?")

        tmp_out = out_path + ".tmp.mp4"
        print(f"Итоговая длительность: {final.duration:.1f} с (цель 38-50)")
        try:
            # --- ключевая правка: типы, preset через аргумент, явный audio_bitrate ---
            final.write_videofile(
                tmp_out,
                fps=RENDER_FPS,
                codec="libx264",
                audio_codec="aac",
                audio_bitrate="192k",                       # было по умолчанию
                preset=str(RENDER_PRESET),                  # вынесено из ffmpeg_params
                threads=os.cpu_count(),                     # ускорение x264
                ffmpeg_params=[
                    "-crf",     str(RENDER_CRF),            # <-- str() обязателен
                    "-pix_fmt", "yuv420p",
                    "-profile:v", "high",
                    "-level",   "4.1",
                    "-maxrate", str(RENDER_MAXRATE),        # <-- str() обязателен
                    "-bufsize", str(RENDER_BUFSIZE),        # <-- str() обязателен
                    "-color_primaries", "bt709",
                    "-color_trc",       "bt709",
                    "-colorspace",      "bt709",
                    "-movflags", "+faststart",
                ],
            )
            normalize_audio(tmp_out)
            os.replace(tmp_out, out_path)
        except Exception:
            for p in (tmp_out,):
                try:
                    if os.path.exists(p):
                        os.remove(p)
                except Exception:
                    pass
            raise
        try:
            size_mib = os.path.getsize(out_path) // 1024 // 1024
        except OSError:
            size_mib = -1
        print(f"Файл готов: {out_path} ({size_mib} MiB)")
    finally:
        for c in resources:
            try: c.close()
            except Exception: pass
