# -*- coding: utf-8 -*-
# gs_render.py — сборка ролика: поэтапный рендер сцен + ffmpeg-сборка.
# Сцены (Ken Burns, субтитры, оверлеи) рендерятся по одной в scene_i.mp4,
# а склейка с кроссфейдами, хвост-петля, прогресс-бар и микс звука — ffmpeg.
#
# Ducking музыки переведён на нативный sidechaincompress FFmpeg:
# голосовая дорожка собирается как ключ, музыка приглушается динамически.
# Один label нельзя потреблять дважды, поэтому голос разделяется asplit:
# одна ветка идёт в микс, вторая (с apad до длины ролика) — ключом
# sidechaincompress. Без apad компрессор завершится по концу голоса
# и музыкальный хвост отрежется.

import os, shutil, subprocess, time
from PIL import Image
from gs_clips import _cover_crop
from gs_config import (AUDIO_COMP_RATIO, AUDIO_COMP_THRESHOLD_DB, AUDIO_HIGHPASS_HZ,
                       AUDIO_LOWPASS_HZ, LOOP_TAIL, MUSIC_DUCK, MUSIC_VOLUME, POP_VOLUME,
                       PROGRESS_HEIGHT, PROGRESS_MARGIN, RENDER_BUFSIZE, RENDER_CRF,
                       RENDER_FPS, RENDER_MAXRATE, VIEW_H, VIEW_W, WHOOSH_VOLUME,
                       XF, ZOOM_AMOUNT)
from gs_sound import make_music, make_pop, make_whoosh

_PRESETS = {"ultrafast", "superfast", "veryfast", "faster", "fast",
            "medium", "slow", "slower", "veryslow"}


def _env_float(name, default):
    """Устойчивый парсинг float из env: битое значение — fallback, не краш импорта."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        print(f"{name}={raw!r} не число — использую {default}")
        return default


# Раньше дефолт был "slow": на 2 ядрах CI это давало 16+ минут рендера.
# veryfast при том же CRF почти не теряет в качестве, но в разы быстрее.
# Переменная RENDER_PRESET в окружении по-прежнему перекрывает этот дефолт.
RENDER_PRESET = (os.getenv("RENDER_PRESET") or "veryfast").strip().lower()
if RENDER_PRESET not in _PRESETS:
    print(f"RENDER_PRESET={RENDER_PRESET!r} неизвестен — использую veryfast")
    RENDER_PRESET = "veryfast"

# Жёсткий потолок итоговой длительности, сек. 0 = не обрезать.
# Включается переменной MAX_TOTAL_SEC=50 в окружении/workflow.
MAX_TOTAL_SEC = max(0.0, _env_float("MAX_TOTAL_SEC", 0.0))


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


def _render_scene(clip, path):
    # Промежуточный рендер сцены: качество с запасом (crf 14), пресет быстрый.
    # preset здесь зафиксирован на veryfast намеренно: сцена рендерится в
    # crf 14, а финальную сборку потом всё равно делает RENDER_PRESET.
    # Менять здесь пресет вслед за env не нужно — это замедлит все сцены
    # без выигрыша в качестве (финальная сборка всё равно пережмёт).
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


def _build_audio_mix_sidechain(ff, clips, starts, durs, tmp, total, out_wav,
                               music_path, music_vol, pop_path, pops,
                               whoosh_path, whooshes, duck_amount=MUSIC_DUCK):
    """Микс с нативным sidechain ducking.

    Голосовые дорожки сцен собираются в единый voice-поток. Одна ветка
    голоса идёт в микс, вторая (растянутая apad на всю длину ролика) —
    sidechain-ключом: где есть голос, музыка приглушается.

    ВАЖНО: fc содержит producer-фильтры для всех меток, которые потом
    потребляет amix ([voice], [music_ducked], [pf0], [wf0] и т.д.).
    Раньше эти producer'ы собирались в fc, но в filter_complex не попадали —
    ffmpeg падал с 'Invalid stream specifier: voice', потому что amix
    ссылался на поток, которого в том же графе нет.

    Совместимость со старым ffmpeg (в CI стоит 4.2.x imageio-сборка):
    - adelay=ms|ms вместо adelay=ms:all=1 (all появился в 4.3);
    - amix=inputs=N:dropout_transition=100000 + volume=N вместо
      amix:normalize=0 (normalize появился в 4.4). Семантически эквивалентно:
      dropout_transition отключает перенормировку громкости посреди потока,
      amix делит каждый вход на N, volume=N возвращает исходный уровень.
      Компенсация стоит ДО asplit, иначе ключ sidechain окажется в N раз
      тише микса, и компрессор будет срабатывать слабее.

    Никаких опций новее 4.0 в аудиографе не остаётся: adelay=ms|ms,
    amix с dropout_transition, asplit, apad=whole_len, sidechaincompress,
    aresample, aformat, atrim, afade, volume — всё из классического набора.
    """
    args = ["-y", "-loglevel", "error"]
    voice_inputs = []
    for c, s, d in zip(clips, starts, durs):
        wav = getattr(c, "_wav_path", None)
        if not (wav and os.path.exists(wav)):
            continue
        args += ["-i", wav]
        voice_inputs.append((len(voice_inputs), s, d))

    if not voice_inputs:
        _run_ffmpeg(["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
                     "-t", f"{total:.3f}", "-c:a", "pcm_s16le", out_wav],
                    what="тихая дорожка")
        return

    fc = []
    voice_labels = []
    for idx, (in_idx, start, dur) in enumerate(voice_inputs):
        label = f"v{idx}"
        delay = max(0, int(round(start * 1000)))
        fc.append(
            f"[{in_idx}:a]aresample=44100,aformat=channel_layouts=stereo,"
            f"atrim=0:{max(dur, 0.05):.3f},asetpts=PTS-STARTPTS,"
            f"adelay={delay}|{delay}[{label}]"
        )
        voice_labels.append(f"[{label}]")

    # Сборный голосовой поток.
    n_voice = len(voice_labels)
    if n_voice == 1:
        fc.append(f"{voice_labels[0]}anull[vm]")
    else:
        # normalize=0 есть не во всех сборках ffmpeg (появился в 4.4).
        # Компенсация volume=N с огромным dropout_transition даёт тот же
        # результат на любой версии: amix не перенормирует громкость
        # посреди потока, volume=N возвращает суммарный уровень.
        # Компенсация идёт ДО asplit — и микс, и ключ sidechain получают
        # полноценный голос; если скомпенсировать только микс, ducking
        # ослабнет, потому что ключ останется в N раз тише.
        fc.append(f"{''.join(voice_labels)}"
                  f"amix=inputs={n_voice}:duration=longest:"
                  f"dropout_transition=100000[vmx]")
        fc.append(f"[vmx]volume={n_voice}[vm]")

    labels = []
    idx = len(voice_inputs)

    if music_path and os.path.exists(music_path):
        args += ["-i", music_path]
        fc.append(
            f"[{idx}:a]aresample=44100,aformat=channel_layouts=stereo,"
            f"atrim=0:{total:.3f},volume={music_vol:.3f}[music]"
        )
        # ratio = 0.55 → 5 (заметное приглушение, близкое к прежнему поведению)
        ratio = max(1, int(round(duck_amount * 9))) if duck_amount > 0 else 8
        if duck_amount > 0:
            # Один label нельзя потреблять дважды — поэтому asplit.
            # apad дотягивает ключ до конца ролика, иначе sidechaincompress
            # завершится по концу голоса и музыкальный хвост отрежется.
            fc.append("[vm]asplit=2[voice][voice_raw]")
            fc.append(f"[voice_raw]apad=whole_len={int(total * 44100)}[voice_key]")
            fc.append(
                f"[music][voice_key]sidechaincompress="
                f"threshold=0.03:ratio={ratio}:attack=20:release=400[music_ducked]"
            )
            labels.append("[voice]")
            labels.append("[music_ducked]")
        else:
            labels.append("[vm]")
            labels.append("[music]")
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
                # 'ms|ms' вместо 'ms:all=1' — all у adelay появился в 4.3,
                # в CI бинарь старше. Два одинаковых числа через '|' дают
                # ту же задержку для обоих каналов стерео.
                x += f",adelay={ms}|{ms}"
            fc.append(f"[{tag}{k}]{x}[{tag}f{k}]")
            labels.append(f"[{tag}f{k}]")
        idx += 1

    _fx(pop_path, pops, "p")
    _fx(whoosh_path, whooshes, "w")

    tail_f = (f"afade=t=out:st={max(0.0, total - 0.5):.3f}:d=0.5,"
              f"atrim=0:{total:.3f},asetpts=N/SR/TB[fa]")

    prefix = ";".join(fc) + ";" if fc else ""

    # Если микшировать не с чем (нет музыки и эффектов) — гоним голос напрямую.
    if not labels:
        _run_ffmpeg(args + ["-filter_complex", f"{prefix}[vm]{tail_f}",
                            "-map", "[fa]", "-ar", "44100", "-ac", "2",
                            "-c:a", "pcm_s16le", out_wav],
                    what="микс звука (только голос)")
        return

    n_in = len(labels)
    head = "".join(labels)
    # amix без normalize делит громкость на число входов; dropout_transition
    # =100000 отключает перенормировку посреди ролика, volume=n_in возвращает
    # полный уровень. Тот же результат, что у normalize=0, но работает на
    # любой версии ffmpeg.
    expr = (f"{prefix}{head}"
            f"amix=inputs={n_in}:duration=longest:dropout_transition=100000[mix];"
            f"[mix]volume={n_in},{tail_f}")
    _run_ffmpeg(args + ["-filter_complex", expr, "-map", "[fa]",
                        "-ar", "44100", "-ac", "2",
                        "-c:a", "pcm_s16le", out_wav],
                what="микс звука (sidechain)")


def _build_video(ff, scene_files, tail_file, dur_last, tmp, starts, total,
                 audio_wav, out_path):
    """Финальная сборка.

    Кроссфейды БЕЗ xfade: фильтр появился в ffmpeg 4.3, а в CI стоит
    imageio-сборка 4.2.x — 'No such filter: xfade'. Вместо него — классический
    приём: входящая сцена сдвигается по времени (setpts), её альфа-канал
    плавно проявляется fade-ом (fade=t=in:st=...:d=...:alpha=1), а overlay
    кладёт её поверх предыдущего потока. До момента st сцена невидима
    (альфа 0, overlay пропускает нижний слой), после своего конца
    eof_action=pass перестаёт мешать. Результат визуально тот же кроссфейд,
    работает на любом ffmpeg.

    Ссылка на вход в filter_complex обязана быть в скобках ([0:v], а не 0:v) —
    иначе ffmpeg читает её как имя фильтра ('No such filter: 0:v').
    """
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
    prev = "[0:v]"
    for k in range(1, len(scene_files)):
        fc.append(f"[{k}:v]setpts=PTS+{starts[k]:.3f}/TB,"
                  f"format=yuva420p,"
                  f"fade=t=in:st={starts[k]:.3f}:d={XF:.3f}:alpha=1[kf{k}]")
        fc.append(f"{prev}[kf{k}]overlay=0:0:eof_action=pass[x{k}]")
        prev = f"[x{k}]"
    if tail_file:
        fade = min(0.4, LOOP_TAIL / 2)
        off = starts[-1] + dur_last - fade
        fc.append(f"[{ti}:v]setpts=PTS+{off:.3f}/TB,"
                  f"format=yuva420p,"
                  f"fade=t=in:st={off:.3f}:d={fade:.3f}:alpha=1[kft]")
        fc.append(f"{prev}[kft]overlay=0:0:eof_action=pass[xt]")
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

    # Звук: музыка (ducking делает sidechaincompress в миксе).
    music_path = os.path.join(tmp, "music.wav")
    make_music(total + 0.5, music_path)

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
    _build_audio_mix_sidechain(
        ff, clips, starts, durs, tmp, total, mix_wav,
        music_path, MUSIC_VOLUME, pop_path, pops, whoosh_path, whooshes,
        duck_amount=MUSIC_DUCK,
    )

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
