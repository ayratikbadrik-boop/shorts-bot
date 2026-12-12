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
                       AUDIO_LOWPASS_HZ, LOOP_TAIL, MAX_TOTAL_SEC, MUSIC_DUCK,
                       MUSIC_VOLUME, POP_VOLUME, PROGRESS_HEIGHT, PROGRESS_MARGIN,
                       RENDER_BUFSIZE, RENDER_CRF, RENDER_FPS, RENDER_MAXRATE,
                       VIEW_H, VIEW_W, WHOOSH_VOLUME, XF, ZOOM_AMOUNT)
from gs_sound import make_music, make_pop, make_whoosh

_PRESETS = {"ultrafast", "superfast", "veryfast", "faster", "fast",
            "medium", "slow", "slower", "veryslow"}


def _ffmpeg_exe():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def _probe_audio_dur(path):
    """Длительность аудиофайла из вывода ffmpeg -i (ffprobe может отсутствовать)."""
    import re
    try:
        r = subprocess.run([_ffmpeg_exe(), "-i", path], capture_output=True, timeout=30)
        m = re.search(rb"Duration:\s*(\d+):(\d+):([\d.]+)", r.stderr)
        if m:
            return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    except Exception:
        pass
    return None


# Раньше дефолт был "slow": на 2 ядрах CI это давало 16+ минут рендера.
# veryfast при том же CRF почти не теряет в качестве, но в разы быстрее.
# Переменная RENDER_PRESET в окружении по-прежнему перекрывает этот дефолт.
RENDER_PRESET = (os.getenv("RENDER_PRESET") or "veryfast").strip().lower()
if RENDER_PRESET not in _PRESETS:
    print(f"RENDER_PRESET={RENDER_PRESET!r} неизвестен — использую veryfast")
    RENDER_PRESET = "veryfast"

# MAX_TOTAL_SEC теперь живёт в gs_config.py (единственный источник правды),
# читается оттуда через импорт выше. Там же клампинг: 0 = не обрезать,
# 1..9 → 10, >58 → 58 (лимит Shorts). Локальный _env_float и повторный
# разбор env отсюда убраны, чтобы не было двух источников правды.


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
    # os.path.splitext безопаснее, чем path[:-4]: работает и для .mp4,
    # и для неожиданных расширений (функция выглядит публичной).
    stem, _ = os.path.splitext(path)
    out = stem + "_ln.mp4"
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
    #
    # audio=False — принципиально. Звук промежуточных scene_i.mp4 НИКТО не
    # использует: в _build_video аудио приходит только из микса (mix_wav),
    # а голос собирается в _build_audio_mix_sidechain из _wav_path клипов.
    # Зато запись аудио moviepy была источником краша с анимированной сценой:
    # когда длительность composite-клипа (задаётся видео с Kaggle, 121 кадр /
    # 30 fps = 4.033 с) хоть на волосок больше длительности голосового wav,
    # ffmpeg-ридер аудио доходит до конца файла, закрывает процесс, а следующий
    # chunk-чтение падает с AttributeError: 'NoneType' object has no attribute
    # 'stdout'. Отключение звука убирает весь этот путь — и заодно ускоряет
    # рендер сцен.
    try:
        clip.write_videofile(
            path, fps=RENDER_FPS, codec="libx264",
            audio=False, preset="veryfast", threads=os.cpu_count(),
            ffmpeg_params=["-crf", "14", "-pix_fmt", "yuv420p"],
            logger=None)
    finally:
        # Освобождаем ресурсы явно. CompositeVideoClip.close() в moviepy 1.x
        # не закрывает VideoFileClip-слои (base-клип Ken Burns, anim-клип),
        # а на длинных прогонах это копит открытые ffmpeg-читатели.
        # Список слоёв захватываем ДО close — на случай, если close() занулит
        # clip.clips в будущих версиях moviepy.
        layers = list(getattr(clip, "clips", None) or [])
        try:
            clip.close()
        except Exception:
            pass
        for layer in layers:
            try:
                layer.close()
            except Exception:
                pass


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


def _build_audio_mix_sidechain(clips, starts, durs, tmp, total, out_wav,
                               music_path, music_vol, pop_path, pops,
                               whoosh_path, whooshes, duck_amount=MUSIC_DUCK):
    """Микс с нативным sidechain ducking.

    ГОЛОС + ПАДДИНГ: в ffmpeg 4.2.x amix не отрабатывает duration=longest и
    обрывает микс по концу ПЕРВОГО входа (стаб: «Микс собран: длительность
    10.6 с (ожидалось 50.0)»). Поэтому КАЖДЫЙ вход amix дотягивается apad
    до полной длины ролика — длина микса перестаёт зависеть от того, как
    сборка трактует duration. Вся остальная логика (asplit, sidechain,
    компенсация volume=N) не изменилась.

    Голосовые дорожки сцен собираются в единый voice-поток. Одна ветка
    голоса идёт в микс, вторая (растянутая apad на всю длину ролика) —
    sidechain-ключом: где есть голос, музыка приглушается.

    ВАЖНО: fc содержит producer-фильтры для всех меток, которые потом
    потребляет amix ([voice], [music_ducked2], [pf0], [wf0] и т.д.).

    Совместимость со старым ffmpeg (в CI стоит 4.2.x imageio-сборка):
    - adelay=ms|ms вместо adelay=ms:all=1 (all появился в 4.3);
    - amix=inputs=N:dropout_transition=100000 + volume=N вместо
      amix:normalize=0 (normalize появился в 4.4). Семантически эквивалентно:
      dropout_transition отключает перенормировку громкости посреди потока,
      amix делит каждый вход на N, volume=N возвращает исходный уровень.
      Компенсация стоит ДО asplit, иначе ключ sidechain окажется в N раз
      тише микса, и компрессор будет срабатывать слабее.
    """
    args = ["-y", "-loglevel", "error"]
    full_samples = int(total * 44100)
    voice_inputs = []
    for c, s, d in zip(clips, starts, durs):
        wav = getattr(c, "_wav_path", None)
        if not (wav and os.path.exists(wav)):
            continue
        args += ["-i", wav]
        voice_inputs.append((len(voice_inputs), s, d))

    # Диагностика обрыва озвучки: сколько сцен реально вошло в микс.
    # Если здесь меньше, чем len(clips), — виновник найден: у части сцен
    # не было _wav_path (TTS упал, плейсхолдер) или файл не сохранился.
    print(f"Аудио-микс: голосовых сцен {len(voice_inputs)} из {len(clips)}")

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
            f"adelay={delay}|{delay},"
            f"apad=whole_len={full_samples}[{label}]"
        )
        voice_labels.append(f"[{label}]")

    # Сборный голосовой поток.
    n_voice = len(voice_labels)
    if n_voice == 1:
        fc.append(f"{voice_labels[0]}anull[vm]")
    else:
        # normalize=0 есть не во всех сборках ffmpeg (появился в 4.4).
        # Компенсация volume=N с огромным dropout_transition даёт тот же
        # результат на любой версии. Компенсация идёт ДО asplit — и микс,
        # и ключ sidechain получают полноценный голос.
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
            f"atrim=0:{total:.3f},volume={music_vol:.3f},"
            f"apad=whole_len={full_samples}[music]"
        )
        # ratio = 0.55 → 5 (заметное приглушение, близкое к прежнему поведению)
        ratio = max(1, int(round(duck_amount * 9))) if duck_amount > 0 else 8
        if duck_amount > 0:
            # Один label нельзя потреблять дважды — поэтому asplit.
            # apad дотягивает ключ до конца ролика, иначе sidechaincompress
            # завершится по концу голоса и музыкальный хвост отрежется.
            fc.append("[vm]asplit=2[voice][voice_raw]")
            fc.append(f"[voice_raw]apad=whole_len={full_samples}[voice_key]")
            fc.append(
                f"[music][voice_key]sidechaincompress="
                f"threshold=0.03:ratio={ratio}:attack=20:release=400[music_ducked]"
            )
            # Страховка: вывод sidechaincompress дотягиваем до полной длины.
            fc.append(f"[music_ducked]apad=whole_len={full_samples}[music_ducked2]")
            labels.append("[voice]")
            labels.append("[music_ducked2]")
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
                # 'ms|ms' вместо 'ms:all=1' — all у adelay появился в 4.3.
                x += f",adelay={ms}|{ms}"
            x += f",apad=whole_len={full_samples}"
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
    # полный уровень. Тот же результат, что и у normalize=0, на любой версии.
    expr = (f"{prefix}{head}"
            f"amix=inputs={n_in}:duration=longest:dropout_transition=100000[mix];"
            f"[mix]volume={n_in},{tail_f}")
    _run_ffmpeg(args + ["-filter_complex", expr, "-map", "[fa]",
                        "-ar", "44100", "-ac", "2",
                        "-c:a", "pcm_s16le", out_wav],
                what="микс звука (sidechain)")


def _build_video(scene_files, tail_file, tail_fade, dur_last, dur0, tmp, starts,
                 total, audio_wav, out_path):
    """Финальная сборка.

    Кроссфейды БЕЗ xfade (его нет в ffmpeg 4.2.x imageio-сборки):
    входящая сцена сдвигается по времени (setpts), её альфа-канал плавно
    проявляется fade-ом (alpha=1), overlay кладёт её поверх предыдущего
    потока. До момента st сцена невидима (альфа 0), после своего конца
    eof_action=pass перестаёт мешать.

    ГЛАВНОЕ: overlay обрывается по EOF своего main-потока. Главным
    цепочки служит сцена 0 — без паддинга вся композиция закончилась бы
    на ~11-й секунде (длина первой сцены), при 60-секундном звуке.
    Поэтому сцену 0 дотягиваем клоном последнего кадра (tpad) до конца
    ролика. Каждую сцену-оверлей тоже клонируем на +0.3 с: закрывает
    расхождение фактической длительности файла и clip.duration (±1 кадр),
    иначе на стыке мог бы просветить замороженный фон на 1-2 кадра.

    Ссылка на вход в filter_complex обязана быть в скобках ([0:v]).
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
    # База-подложка: клон последнего кадра сцены 0 до конца ролика (+0.5 с
    # запаса, чтобы main гарантированно пережил -t и не оборвал график).
    stop_pad = max(0.0, total - dur0 + 0.5)
    fc.append(f"[0:v]tpad=stop_mode=clone:stop_duration={stop_pad:.3f}[b0]")
    prev = "[b0]"
    for k in range(1, len(scene_files)):
        fc.append(f"[{k}:v]setpts=PTS+{starts[k]:.3f}/TB,"
                  f"tpad=stop_mode=clone:stop_duration=0.3,"
                  f"format=yuva420p,"
                  f"fade=t=in:st={starts[k]:.3f}:d={XF:.3f}:alpha=1[kf{k}]")
        fc.append(f"{prev}[kf{k}]overlay=0:0:eof_action=pass[x{k}]")
        prev = f"[x{k}]"
    if tail_file:
        # tail_fade пришёл из _make_tail — не пересчитываем формулу второй раз.
        off = starts[-1] + dur_last - tail_fade
        fc.append(f"[{ti}:v]setpts=PTS+{off:.3f}/TB,"
                  f"format=yuva420p,"
                  f"fade=t=in:st={off:.3f}:d={tail_fade:.3f}:alpha=1[kft]")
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
    tail_fade = 0.0
    if LOOP_TAIL > 0:
        first_img = os.path.join(tmp, "img0.png")
        if os.path.exists(first_img):
            try:
                with Image.open(first_img) as im:
                    pil0 = im.convert("RGB")
                if pil0.size != (VIEW_W, VIEW_H):
                    pil0 = _cover_crop(pil0, VIEW_W, VIEW_H)
                pil0.save(os.path.join(tmp, "loop_tail.png"))
                tail_file, tail_fade = _make_tail(tmp)
                print(f"Петля финала: кроссфейд в первый кадр (+{LOOP_TAIL:.1f} с)")
            except Exception as e:
                print(f"Хвост петли не добавился ({str(e)[:80]})")
    total = base_total + LOOP_TAIL - tail_fade if tail_file else base_total

    if MAX_TOTAL_SEC > 0 and total > MAX_TOTAL_SEC:
        # Уточнённое сообщение: если лимит выше base_total — режется только
        # хвост петли; если ниже — режется конец последней сцены (жёсткая
        # обрезка). Раньше сообщение всегда говорило про хвост петли.
        if MAX_TOTAL_SEC >= base_total:
            print(f"Хронометраж {total:.1f} с > лимита {MAX_TOTAL_SEC:.0f} — "
                  f"отрезаю хвост петли")
        else:
            print(f"Хронометраж {total:.1f} с > лимита {MAX_TOTAL_SEC:.0f} — "
                  f"жёсткая обрезка (последняя сцена режется по "
                  f"{MAX_TOTAL_SEC:.0f}-й секунде)")
        total = MAX_TOTAL_SEC

    # Звук: музыка (ducking делает sidechaincompress в миксе).
    music_path = os.path.join(tmp, "music.wav")
    make_music(total + 0.5, music_path)

    pop_path = os.path.join(tmp, "pop.wav")
    whoosh_path = os.path.join(tmp, "whoosh.wav")
    pops = [(s, POP_VOLUME) for s in starts]
    whooshes = [max(0.0, s - 0.15) for s in starts[1:]]
    if tail_file:
        whooshes.append(max(0.0, base_total - tail_fade - 0.15))
        pops.append((max(0.0, base_total - tail_fade), POP_VOLUME * 0.7))
    if POP_VOLUME > 0 and not os.path.exists(pop_path):
        try: make_pop(pop_path)
        except Exception as e: print(f"pop не сгенерировался ({e})")
    if WHOOSH_VOLUME > 0 and whooshes and not os.path.exists(whoosh_path):
        try: make_whoosh(whoosh_path)
        except Exception as e: print(f"whoosh не сгенерировался ({e})")

    mix_wav = os.path.join(tmp, "final_mix.wav")
    _build_audio_mix_sidechain(
        clips, starts, durs, tmp, total, mix_wav,
        music_path, MUSIC_VOLUME, pop_path, pops, whoosh_path, whooshes,
        duck_amount=MUSIC_DUCK,
    )
    # Диагностика обрыва озвучки: длительность собранного микса.
    mix_dur = _probe_audio_dur(mix_wav)
    print(f"Микс собран: длительность {mix_dur} с (ожидалось {total:.1f} с)")

    print(f"Итоговая длительность: {total:.1f} с (цель 38-50)")
    tmp_out = out_path + ".tmp.mp4"
    try:
        _build_video(scene_files, tail_file, tail_fade, durs[-1], durs[0], tmp,
                     starts, total, mix_wav, tmp_out)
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
