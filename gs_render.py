# -*- coding: utf-8 -*-
# gs_render.py — сборка ролика: поэтапный рендер сцен + ffmpeg-сборка.
# Сцены (Ken Burns, субтитры, оверлеи) рендерятся по одной в scene_i.mp4,
# а склейка с кроссфейдами, хвост-петля, прогресс-бар и микс звука — ffmpeg.
# Это убирает монолитный 15-минутный CompositeVideoClip-рендер.

import os, shutil, subprocess, time, wave
import numpy as np
from PIL import Image
from gs_clips import _cover_crop
from gs_config import (AUDIO_COMP_RATIO, AUDIO_COMP_THRESHOLD_DB, AUDIO_HIGHPASS_HZ,
                       AUDIO_LOWPASS_HZ, LOOP_TAIL, MUSIC_DUCK, MUSIC_VOLUME, POP_VOLUME,
                       PROGRESS_HEIGHT, PROGRESS_MARGIN, RENDER_BUFSIZE, RENDER_CRF,
                       RENDER_FPS, RENDER_MAXRATE, VIEW_H, VIEW_W, WHOOSH_VOLUME,
                       XF, ZOOM_AMOUNT)
from gs_sound import make_music, make_pop, make_whoosh

# Раньше дефолт был "slow": на 2 ядрах CI это давало 16+ минут рендера.
# veryfast при том же CRF почти не теряет в качестве, но в разы быстрее.
# Переменная RENDER_PRESET в окружении по-прежнему перекрывает этот дефолт.
RENDER_PRESET = (os.getenv("RENDER_PRESET") or "veryfast").strip().lower()

# Жёсткий потолок итоговой длительности, сек. 0 = не обрезать.
# Включается переменной MAX_TOTAL_SEC=50 в окружении/workflow.
MAX_TOTAL_SEC = max(0.0, float(os.getenv("MAX_TOTAL_SEC") or "0"))


def _ffmpeg_exe():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


# _run_ffmpeg всегда добавляет путь к ffmpeg первым аргументом —
# в передаваемых списках его НЕТ (иначе будет дубликат).
def _run_ffmpeg(args, timeout=900, what="ffmpeg"):
    ff = _ffmpeg_exe()
    try:
        p = subprocess.run([ff] + list(args), capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{what}: таймаут {timeout} с")
    if p.returncode != 0:
        err = p.stderr.decode("utf-8", "ignore")[-600:]
        raise RuntimeError(f"{what} не удался: {err}")


def normalize_audio(path):
    """Финальная обработка звука: cleanup → loudnorm в -14 LUFS.

    Порядок фильтров ВАЖЕН: highpass → lowpass → acompressor → loudnorm.
    Компрессор идёт ДО loudnorm: иначе loudnorm «съест» динамику.
    -c:v copy — видео не перекодируется, время — секунды.
    """
    if not os.path.exists(path):
        return
    ff = _ffmpeg_exe()
    out = (path[:-4] if path.endswith(".mp4") else path) + "_ln.mp4"
    af = (
        f"highpass=f={int(AUDIO_HIGHPASS_HZ)},"
        f"lowpass=f={int(AUDIO_LOWPASS_HZ)},"
        f"acompressor=threshold={float(AUDIO_COMP_THRESHOLD_DB):.1f}dB:"
        f"ratio={float(AUDIO_COMP_RATIO):.2f}:attack=5:release=120,"
        f"loudnorm=I=-14:TP=-1.0:LRA=11"
    )
    try:
        p = subprocess.run(
            [ff, "-y", "-loglevel", "error", "-i", path,
             "-c:v", "copy",
             "-af", af,
             "-c:a", "aac", "-b:a", "256k", "-ar", "48000", "-ac", "2",
             "-movflags", "+faststart",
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
        print("Звук: cleanup + выровнен до -14 LUFS")
    else:
        print(f"loudnorm не удался ({p.stderr.decode('utf-8', 'ignore')[-300:]})")
        try: os.remove(out)
        except OSError: pass


def _moving_avg(a, win):
    """Скользящее среднее через cumsum — O(n), без петель на питоне."""
    win = max(1, int(win))
    if win <= 1 or len(a) <= win:
        return a.astype(np.float32, copy=False)
    c = np.cumsum(np.concatenate(([0.0], a.astype(np.float64))))
    out = (c[win:] - c[:-win]) / win
    left = win // 2
    right = len(a) - len(out) - left
    return np.pad(out, (left, max(0, right)), mode="edge").astype(np.float32)


def _get_voice_envelope(clips, total_dur, xf, fps=44100):
    """Envelope голоса по WAV-файлам сцен с учётом кроссфейдов.

    clips содержит только сцены, а total_dur — уже с хвостом петли,
    поэтому envelope в хвосте нулевой — там музыке глушиться незачем.
    """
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


def _prepare_music(music_path, voice_env, volume, tmp, duck=MUSIC_DUCK):
    """Приглушает музыку под голос и пишет готовый WAV. Возвращает (путь, громкость)."""
    if not os.path.exists(music_path):
        print(f"WARN: музыки нет ({music_path}) — работаю без фона")
        return None, 0.0
    if duck <= 0 or voice_env is None:
        return music_path, volume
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
        if n < rate:
            return music_path, volume
        m = raw[:n].copy()
        env = _moving_avg(voice_env[:n], 0.18 * rate)
        threshold = max(0.005, float(env.max()) * 0.07)
        active = _moving_avg((env > threshold).astype(np.float32), 0.25 * rate)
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
        print(f"Музыка: ducking применён ({n / rate:.1f} сек)")
        return out_path, 1.0
    except Exception as e:
        print(f"Приглушение музыки не удалось ({type(e).__name__}: {e}) — обычный фон")
        return music_path, volume


def _render_scene(clip, path):
    # Промежуточный рендер сцены: качество с запасом (crf 14), пресет быстрый.
    clip.write_videofile(
        path, fps=RENDER_FPS, codec="libx264", audio_codec="aac",
        audio_bitrate="192k", preset="veryfast", threads=os.cpu_count(),
        ffmpeg_params=["-crf", "14", "-pix_fmt", "yuv420p"],
        logger=None)


def _make_tail(tmp):
    """Хвост петли: зум первого кадра через zoompan — вместо moviepy-resize."""
    src = os.path.join(tmp, "loop_tail.png")
    fade = min(0.4, LOOP_TAIL / 2)
    frames = max(1, int(round(LOOP_TAIL * RENDER_FPS)))
    zmax = 1.0 + ZOOM_AMOUNT * 0.5
    big_w, big_h = VIEW_W * 2, VIEW_H * 2
    out = os.path.join(tmp, "tail.mp4")
    vf = (f"scale={big_w}:{big_h}:flags=lanczos,"
          f"zoompan=z='1+{zmax - 1:.5f}*on/{frames}':"
          f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
          f"d={frames}:s={VIEW_W}x{VIEW_H}:fps={RENDER_FPS}")
    _run_ffmpeg(["-y", "-loglevel", "error", "-i", src, "-vf", vf,
                 "-frames:v", str(frames),
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
                 "-pix_fmt", "yuv420p", out], what="хвост петли")
    return out, fade


def _make_bar(tmp):
    """Жёлтая полоска-прогресс: статичный PNG, сдвигается overlay-выражением."""
    p = os.path.join(tmp, "bar.png")
    Image.new("RGB", (VIEW_W, PROGRESS_HEIGHT), (255, 210, 0)).save(p)
    return p


def _build_audio_mix(ff, clips, starts, durs, tmp, total, out_wav,
                     music_path, music_vol, pop_path, pops, whoosh_path, whooshes):
    """Микс: голос сцен + музыка + pop + whoosh одним вызовом ffmpeg.

    Параметр ff оставлен для совместимости сигнатуры, но пути к ffmpeg
    сюда не встраиваются: _run_ffmpeg добавляет его сама.
    """
    args = ["-y", "-loglevel", "error"]
    fc, labels = [], []
    idx = 0

    for c, s, d in zip(clips, starts, durs):
        wav = getattr(c, "_wav_path", None)
        if not (wav and os.path.exists(wav)):
            continue
        args += ["-i", wav]
        x = f"aresample=44100,aformat=channel_layouts=stereo,atrim=0:{max(d, 0.05):.3f}"
        ms = int(round(s * 1000))
        if ms > 0:
            x += f",adelay={ms}:all=1"
        fc.append(f"[{idx}:a]{x}[v{idx}]")
        labels.append(f"[v{idx}]")
        idx += 1

    if music_path and os.path.exists(music_path):
        args += ["-i", music_path]
        fc.append(f"[{idx}:a]aresample=44100,aformat=channel_layouts=stereo,"
                  f"atrim=0:{total:.3f},volume={music_vol:.3f}[m{idx}]")
        labels.append(f"[m{idx}]")
        idx += 1

    def _fx(path, items, tag):
        nonlocal idx, args
        if not (path and os.path.exists(path) and items):
            return
        args += ["-i", path]
        fc.append(f"[{idx}:a]aresample=44100,aformat=channel_layouts=stereo,"
                  f"asplit={len(items)}" + "".join(f"[{tag}{k}]" for k in range(len(items))))
        for k, it in enumerate(items):
            st, vol = it if isinstance(it, tuple) else (it, 1.0)
            x = f"volume={max(0.0, float(vol)):.3f}"
            ms = int(round(st * 1000))
            if ms > 0:
                x += f",adelay={ms}:all=1"
            fc.append(f"[{tag}{k}]{x}[{tag}f{k}]")
            labels.append(f"[{tag}f{k}]")
        idx += 1

    _fx(pop_path, pops, "p")
    _fx(whoosh_path, whooshes, "w")

    if not labels:
        _run_ffmpeg(["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
                     "-t", f"{total:.3f}", "-c:a", "pcm_s16le", out_wav],
                    what="тихая дорожка")
        return

    n_in = len(labels)
    head = "".join(labels)
    tail_f = (f"afade=t=out:st={max(0.0, total - 0.5):.3f}:d=0.5,"
              f"atrim=0:{total:.3f},asetpts=N/SR/TB[fa]")
    # normalize=0 отключает деление громкости на число входов (ffmpeg >= 4.4).
    # Старые сборки — запасной вариант: обычный amix + компенсация громкости.
    attempts = [
        f"{head}amix=inputs={n_in}:normalize=0:duration=longest[mix];[mix]{tail_f}",
        f"{head}amix=inputs={n_in}:duration=longest[mix];[mix]volume={n_in},{tail_f}",
    ]
    last_err = None
    for expr in attempts:
        try:
            _run_ffmpeg(args + ["-filter_complex", expr, "-map", "[fa]",
                                "-ar", "44100", "-ac", "2",
                                "-c:a", "pcm_s16le", out_wav],
                        what="микс звука")
            return
        except RuntimeError as e:
            last_err = e
    raise last_err


def _build_video(ff, scene_files, tail_file, dur_last, tmp, starts, total,
                 audio_wav, out_path):
    args = ["-y", "-loglevel", "error"]
    for p in scene_files:
        args += ["-i", p]
    ti = len(scene_files)
    if tail_file:
        args += ["-i", tail_file]
    ai = ti + (1 if tail_file else 0)
    args += ["-i", audio_wav]
    bi = ai + 1
    args += ["-i", _make_bar(tmp)]

    fc = []
    prev = "0:v"
    for k in range(1, len(scene_files)):
        fc.append(f"{prev}[{k}:v]xfade=transition=fade:duration={XF:.3f}:"
                  f"offset={starts[k]:.3f}[x{k}]")
        prev = f"[x{k}]"
    if tail_file:
        fade = min(0.4, LOOP_TAIL / 2)
        off = starts[-1] + dur_last - fade
        fc.append(f"{prev}[{ti}:v]xfade=transition=fade:duration={fade:.3f}:"
                  f"offset={off:.3f}[xt]")
        prev = "[xt]"
    y = VIEW_H - PROGRESS_HEIGHT - PROGRESS_MARGIN
    # Полоса выезжает слева: x = W*t/total - W (от -W при t=0 до 0 при t=total).
    fc.append(f"{prev}[{bi}:v]overlay=x='{VIEW_W}*t/{total:.3f}-{VIEW_W}'"
              f":y={y}:eof_action=repeat[vb]")

    args += ["-filter_complex", ";".join(fc),
             "-map", "[vb]", "-map", f"{ai}:a",
             "-c:v", "libx264", "-preset", RENDER_PRESET,
             "-crf", str(RENDER_CRF),
             "-tune", "animation",
             "-pix_fmt", "yuv420p",
             "-profile:v", "high",
             "-level", "4.1",
             "-maxrate", str(RENDER_MAXRATE),
             "-bufsize", str(RENDER_BUFSIZE),
             "-color_primaries", "bt709",
             "-color_trc", "bt709",
             "-colorspace", "bt709",
             "-movflags", "+faststart",
             "-t", f"{total:.3f}",
             "-c:a", "aac", "-b:a", "256k", "-ar", "44100", "-ac", "2",
             out_path]
    _run_ffmpeg(args, what="финальная сборка")


def assemble_and_render(clips, tmp, out_path):
    if not clips:
        raise RuntimeError("assemble_and_render: пустой список клипов")
    ff = _ffmpeg_exe()
    t0 = time.time()

    durs = [float(c.duration) for c in clips]
    starts = [0.0]
    for d in durs[:-1]:
        starts.append(starts[-1] + d - XF)
    base_total = starts[-1] + durs[-1]

    print(f"Рендер сцен: {len(clips)} шт")
    scene_files = []
    for i, c in enumerate(clips):
        p = os.path.join(tmp, f"scene_{i}.mp4")
        try:
            _render_scene(c, p)
            scene_files.append(p)
            print(f"  сцена {i + 1}/{len(clips)} готова ({c.duration:.1f} с)")
        except Exception:
            for q in scene_files:
                try: os.remove(q)
                except OSError: pass
            raise

    tail_file = None
    fade = 0.0
    if LOOP_TAIL > 0:
        first_img = os.path.join(tmp, "img0.png")
        if os.path.exists(first_img):
            try:
                with Image.open(first_img) as im:
                    pil0 = im.convert("RGB")
                if pil0.size != (VIEW_W, VIEW_H):
                    pil0 = _cover_crop(pil0, VIEW_W, VIEW_H)
                pil0.save(os.path.join(tmp, "loop_tail.png"))
                tail_file, fade = _make_tail(tmp)
                print(f"Петля финала: кроссфейд в первый кадр (+{LOOP_TAIL:.1f} с)")
            except Exception as e:
                print(f"Хвост петли не добавился ({str(e)[:80]})")
    total = base_total + LOOP_TAIL - fade if tail_file else base_total

    if MAX_TOTAL_SEC > 0 and total > MAX_TOTAL_SEC:
        print(f"Хронометраж {total:.1f} с > лимита {MAX_TOTAL_SEC:.0f} — "
              f"жёстко обрезаю хвост (хвост петли уходит первым)")
        total = MAX_TOTAL_SEC

    # Звук: музыка + ducking по envelope голоса.
    music_path = os.path.join(tmp, "music.wav")
    make_music(total + 0.5, music_path)
    voice_env = _get_voice_envelope(clips, total, XF)
    music_src, music_vol = _prepare_music(music_path, voice_env, MUSIC_VOLUME, tmp)

    pop_path = os.path.join(tmp, "pop.wav")
    whoosh_path = os.path.join(tmp, "whoosh.wav")
    pops = [(s, POP_VOLUME) for s in starts]
    whooshes = [max(0.0, s - 0.15) for s in starts[1:]]
    if tail_file:
        whooshes.append(max(0.0, base_total - fade - 0.15))
        pops.append((max(0.0, base_total - fade), POP_VOLUME * 0.7))
    if POP_VOLUME > 0 and not os.path.exists(pop_path):
        try: make_pop(pop_path)
        except Exception as e: print(f"pop не сгенерировался ({e})")
    if WHOOSH_VOLUME > 0 and whooshes and not os.path.exists(whoosh_path):
        try: make_whoosh(whoosh_path)
        except Exception as e: print(f"whoosh не сгенерировался ({e})")

    mix_wav = os.path.join(tmp, "final_mix.wav")
    _build_audio_mix(ff, clips, starts, durs, tmp, total, mix_wav,
                     music_src, music_vol, pop_path, pops, whoosh_path, whooshes)

    print(f"Итоговая длительность: {total:.1f} с (цель 38-50)")
    tmp_out = out_path + ".tmp.mp4"
    try:
        _build_video(ff, scene_files, tail_file, durs[-1], tmp, starts,
                     total, mix_wav, tmp_out)
        normalize_audio(tmp_out)
        os.replace(tmp_out, out_path)
    except Exception:
        try:
            if os.path.exists(tmp_out): os.remove(tmp_out)
        except OSError: pass
        raise
    try:
        size_mib = os.path.getsize(out_path) // 1024 // 1024
    except OSError:
        size_mib = -1
    print(f"Файл готов: {out_path} ({size_mib} MiB), сборка {time.time() - t0:.1f} c")
