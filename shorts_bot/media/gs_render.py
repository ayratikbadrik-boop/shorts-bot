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

import os
import shutil
import subprocess
import time
from typing import Any

from PIL import Image
from shorts_bot.media.gs_compose import fast_compose_enabled, render_scene_fast
from shorts_bot.media.gs_imaging import cover_crop
from shorts_bot.infra.gs_config import (AUDIO_COMP_RATIO, AUDIO_COMP_THRESHOLD_DB, AUDIO_HIGHPASS_HZ,
                       AUDIO_LOWPASS_HZ, LOOP_TAIL, MAX_TOTAL_SEC, MUSIC_DUCK,
                       MUSIC_VOLUME, POP_VOLUME, PROGRESS_HEIGHT, PROGRESS_MARGIN,
                       RENDER_BUFSIZE, RENDER_CRF, RENDER_FPS, RENDER_MAXRATE,
                       VIEW_H, VIEW_W, WHOOSH_VOLUME, XF, ZOOM_AMOUNT)
from shorts_bot.media.gs_sound import make_music, make_pop, make_whoosh
from shorts_bot.infra.gs_settings import get_raw

_PRESETS = {"ultrafast", "superfast", "veryfast", "faster", "fast",
            "medium", "slow", "slower", "veryslow"}

# Fade in/out на голосовых дорожках в миксе. Без них на стыке сцен
# слышен резкий «тык» — последний сэмпл одного WAV-а обрывается,
# первый сэмпл следующего начинается с ненулевой амплитуды.
# 0.02 с на входе — не съедает начало фразы, но убирает щелчок.
# 0.08 с на выходе — убирает «обрыв» последнего слова, не «съедая» его.
VOICE_FADE_IN = 0.02
VOICE_FADE_OUT = 0.08
# Общий fade-in на самом старте микса. Музыка уже имеет свой fade-in
# 2 с (make_music), но голос и эффекты стартуют резко — этот fade
# сглаживает первый кадр.
MIX_FADE_IN = 0.10


def _ffmpeg_exe():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def _probe_audio_dur(path):
    """Длительность аудиофайла. Сначала ffprobe (в разы быстрее),
    потом fallback на парсинг stderr ffmpeg -i (если ffprobe нет)."""
    # OPT: ffprobe читает только заголовок контейнера — миллисекунды
    # против секунд у ffmpeg -i с полным парсингом потоков.
    try:
        p = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, timeout=10,
        )
        if p.returncode == 0 and p.stdout.strip():
            return float(p.stdout.strip())
    except Exception:
        pass
    import re
    try:
        r = subprocess.run([_ffmpeg_exe(), "-i", path], capture_output=True, timeout=30)
        m = re.search(rb"Duration:\s*(\d+):(\d+):([\d.]+)", r.stderr)
        if m:
            return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    except Exception:
        pass
    return None


RENDER_PRESET = (get_raw("RENDER_PRESET") or "veryfast").strip().lower()
if RENDER_PRESET not in _PRESETS:
    print(f"RENDER_PRESET={RENDER_PRESET!r} неизвестен — использую veryfast")
    RENDER_PRESET = "veryfast"


def _run_ffmpeg(args, timeout=900, what="ffmpeg"):
    ff = _ffmpeg_exe()
    try:
        p = subprocess.run([ff] + list(args), capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{what}: таймаут {timeout} с") from None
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
        try:
            os.remove(out)
        except OSError:
            pass
        return
    except Exception as e:
        print(f"loudnorm не удался ({str(e)[:80]})")
        try:
            os.remove(out)
        except OSError:
            pass
        return
    if p.returncode == 0 and os.path.exists(out):
        shutil.move(out, path)
        print("Звук: cleanup + выровнен до -14 LUFS")
    else:
        print(f"loudnorm не удался ({p.stderr.decode('utf-8', 'ignore')[-300:]})")
        try:
            os.remove(out)
        except OSError:
            pass


def _render_scene(clip, path):
    # OPT: промежуточный crf 16 вместо 14. Финал всё равно пережимает в
    # RENDER_CRF, а crf 14 раздувает размер и замедляет декод на сборке
    # без выигрыша в итоговом качестве (визуально неотличимо после
    # финального перекодирования).
    #
    # audio=False — принципиально. Звук промежуточных scene_i.mp4 НИКТО
    # не использует: в _build_video аудио приходит только из микса, а
    # голос собирается в _build_audio_mix_sidechain из _wav_path клипов.
    #
    # OPT: быстрый композит (RENDER_FAST, по умолчанию включён) — база идёт
    # в ffmpeg напрямую, Python отдаёт только RGBA-оверлеи. Прежний путь
    # moviepy (~95% времени сцены — покадровый blit) остаётся запасным:
    # при RENDER_FAST=0, для нестандартных клипов (анимация) и при сбое.
    try:
        rendered = False
        if fast_compose_enabled():
            try:
                rendered = render_scene_fast(
                    clip, path, RENDER_FPS, ffmpeg_exe=_ffmpeg_exe(),
                    threads=os.cpu_count())
            except Exception as e:
                print(f"Сцена {os.path.basename(path)}: быстрый композит не удался "
                      f"({type(e).__name__}: {str(e)[:160]}) — рендерю прежним путём")
                rendered = False
        if not rendered:
            clip.write_videofile(
                path, fps=RENDER_FPS, codec="libx264",
                audio=False, preset="veryfast", threads=os.cpu_count(),
                ffmpeg_params=["-crf", "16", "-pix_fmt", "yuv420p"],
                logger=None)
    finally:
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
    обрывает микс по концу ПЕРВОГО входа. Поэтому КАЖДЫЙ вход amix
    дотягивается apad до полной длины ролика.

    ВАЖНО: fc содержит producer-фильтры для всех меток, которые потом
    потребляет amix.

    Совместимость со старым ffmpeg (imageio 4.2.x):
    - adelay=ms|ms вместо adelay=ms:all=1 (all появился в 4.3);
    - amix:dropout_transition=100000 + volume=N вместо normalize=0 (4.4).
    """
    args = ["-y", "-loglevel", "error"]
    full_samples = int(total * 44100)
    voice_inputs: list[tuple[int, Any, Any]] = []
    for c, s, d in zip(clips, starts, durs, strict=False):
        wav = getattr(c, "_wav_path", None)
        if not (wav and os.path.exists(wav)):
            continue
        args += ["-i", wav]
        voice_inputs.append((len(voice_inputs), s, d))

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
        dur_c = max(dur, 0.05)
        # FIX: fade in/out на каждой голосовой дорожке.
        # Без afade=out на стыке сцен слышен резкий обрыв: atrim режет
        # WAV ровно на dur, последний сэмпл ненулевой → «тык».
        # Без afade=in следующая сцена начинается с ненулевого сэмпла
        # сразу после тишины — тоже «тык».
        # fade_out_start = dur_c - VOICE_FADE_OUT, но не меньше 0.
        fade_out_start = max(0.0, dur_c - VOICE_FADE_OUT)
        fc.append(
            f"[{in_idx}:a]aresample=44100,aformat=channel_layouts=stereo,"
            f"atrim=0:{dur_c:.3f},asetpts=PTS-STARTPTS,"
            f"afade=t=in:st=0:d={VOICE_FADE_IN:.3f},"
            f"afade=t=out:st={fade_out_start:.3f}:d={VOICE_FADE_OUT:.3f},"
            f"adelay={delay}|{delay},"
            f"apad=whole_len={full_samples}[{label}]"
        )
        voice_labels.append(f"[{label}]")

    n_voice = len(voice_labels)
    if n_voice == 1:
        fc.append(f"{voice_labels[0]}anull[vm]")
    else:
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
        ratio = max(1, int(round(duck_amount * 9))) if duck_amount > 0 else 8
        if duck_amount > 0:
            fc.append("[vm]asplit=2[voice][voice_raw]")
            fc.append(f"[voice_raw]apad=whole_len={full_samples}[voice_key]")
            fc.append(
                f"[music][voice_key]sidechaincompress="
                f"threshold=0.03:ratio={ratio}:attack=20:release=400[music_ducked]"
            )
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
                x += f",adelay={ms}|{ms}"
            x += f",apad=whole_len={full_samples}"
            fc.append(f"[{tag}{k}]{x}[{tag}f{k}]")
            labels.append(f"[{tag}f{k}]")
        idx += 1

    _fx(pop_path, pops, "p")
    _fx(whoosh_path, whooshes, "w")

    # FIX: общий fade-in на старте микса (0.1 с) + fade-out на конце (0.5 с).
    # Раньше tail_f содержал только fade-out; первый кадр ролика стартовал
    # с полной амплитуды голоса. Теперь вход тоже сглажен.
    tail_f = (f"afade=t=in:st=0:d={MIX_FADE_IN:.3f},"
              f"afade=t=out:st={max(0.0, total - 0.5):.3f}:d=0.5,"
              f"atrim=0:{total:.3f},asetpts=N/SR/TB[fa]")

    prefix = ";".join(fc) + ";" if fc else ""

    if not labels:
        _run_ffmpeg(args + ["-filter_complex", f"{prefix}[vm]{tail_f}",
                            "-map", "[fa]", "-ar", "44100", "-ac", "2",
                            "-c:a", "pcm_s16le", out_wav],
                    what="микс звука (только голос)")
        return

    n_in = len(labels)
    head = "".join(labels)
    expr = (f"{prefix}{head}"
            f"amix=inputs={n_in}:duration=longest:dropout_transition=100000[mix];"
            f"[mix]volume={n_in},{tail_f}")
    _run_ffmpeg(args + ["-filter_complex", expr, "-map", "[fa]",
                        "-ar", "44100", "-ac", "2",
                        "-c:a", "pcm_s16le", out_wav],
                what="микс звука (sidechain)")


def _build_video(scene_files, tail_file, tail_fade, dur_last, dur0, tmp, starts,
                 total, audio_wav, out_path, xf=XF):
    """Финальная сборка.

    Кроссфейды БЕЗ xfade (его нет в ffmpeg 4.2.x imageio-сборки):
    входящая сцена сдвигается по времени (setpts), её альфа-канал плавно
    проявляется fade-ом (alpha=1), overlay кладёт её поверх предыдущего
    потока.

    FIX: xf теперь параметр (раньше брался из глобального XF напрямую —
    при крошечной сцене это давало перекрытие больше сцены и невалидный
    filter_complex). Вызывающий код валидирует xf < min(dur)/2.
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
    stop_pad = max(0.0, total - dur0 + 0.5)
    fc.append(f"[0:v]tpad=stop_mode=clone:stop_duration={stop_pad:.3f}[b0]")
    prev = "[b0]"
    for k in range(1, len(scene_files)):
        fc.append(f"[{k}:v]setpts=PTS+{starts[k]:.3f}/TB,"
                  f"tpad=stop_mode=clone:stop_duration=0.3,"
                  f"format=yuva420p,"
                  f"fade=t=in:st={starts[k]:.3f}:d={xf:.3f}:alpha=1[kf{k}]")
        fc.append(f"{prev}[kf{k}]overlay=0:0:eof_action=pass[x{k}]")
        prev = f"[x{k}]"
    if tail_file:
        off = starts[-1] + dur_last - tail_fade
        fc.append(f"[{ti}:v]setpts=PTS+{off:.3f}/TB,"
                  f"format=yuva420p,"
                  f"fade=t=in:st={off:.3f}:d={tail_fade:.3f}:alpha=1[kft]")
        fc.append(f"{prev}[kft]overlay=0:0:eof_action=pass[xt]")
        prev = "[xt]"
    y = VIEW_H - PROGRESS_HEIGHT - PROGRESS_MARGIN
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


def _timeline_xf(durs):
    """Эффективный кроссфейд: не больше половины самой короткой сцены."""
    xf_eff = XF
    if len(durs) >= 2:
        min_d = min(durs)
        if min_d > 0 and xf_eff > min_d * 0.5:
            xf_eff = max(0.1, min_d * 0.4)
    return xf_eff


def base_timeline_seconds(durs):
    """Базовая длительность ролика из сцен до хвоста-петли.

    Используется и при рендере, и при подгонке сценария под MAX_TOTAL_SEC,
    чтобы проверка и финальная сборка считали одинаково.
    """
    ds = [max(0.0, float(d)) for d in durs]
    if not ds:
        return 0.0
    return sum(ds) - _timeline_xf(ds) * (len(ds) - 1)


def assemble_and_render(clips, tmp, out_path):
    if not clips:
        raise RuntimeError("assemble_and_render: пустой список клипов")
    t0 = time.time()
    # Профилирование: длительность каждого шага сборки в секундах.
    # На логику и результат не влияет, только печать в лог.
    timings: dict[str, float] = {}

    durs = [float(c.duration) for c in clips]
    # FIX: раньше XF не валидировался. Если TTS/рендер дал сцену короче
    # кроссфейда, starts[i+1] < starts[i] → видео «прыгает назад»,
    # filter_complex некорректен, ffmpeg падает с непонятной ошибкой.
    # Правило: кроссфейд < половины самой короткой сцены.
    xf_eff = _timeline_xf(durs)
    if len(durs) >= 2 and xf_eff != XF:
        min_d = min(durs)
        print(f"XF={XF:.2f} > половины min(dur)={min_d:.2f} — уменьшаю XF до {xf_eff:.2f}")

    starts = [0.0]
    for d in durs[:-1]:
        starts.append(starts[-1] + d - xf_eff)
    base_total = base_timeline_seconds(durs)

    # Ранний fail-fast: если сцены не влезают в лимит даже без хвоста-петли,
    # не тратим время на ffmpeg-рендер — падаем сразу (тот же случай, что
    # проверяется ниже после сборки хвоста).
    if MAX_TOTAL_SEC > 0 and base_total > MAX_TOTAL_SEC:
        raise RuntimeError(
            f"Хронометраж {base_total:.1f} с > лимита {MAX_TOTAL_SEC:.0f} с: "
            f"голос и CTA не влезают без обрезки. Сократите сценарий — "
            f"публиковать обрезанный ролик нельзя"
        )

    print(f"Рендер сцен: {len(clips)} шт")
    scene_files = []
    _t = time.time()
    for i, c in enumerate(clips):
        p = os.path.join(tmp, f"scene_{i}.mp4")
        try:
            _render_scene(c, p)
            scene_files.append(p)
            print(f"  сцена {i + 1}/{len(clips)} готова ({c.duration:.1f} с)")
        except Exception:
            for q in scene_files:
                try:
                    os.remove(q)
                except OSError:
                    pass
            raise
    timings["сцены"] = time.time() - _t

    _t = time.time()
    tail_file = None
    tail_fade = 0.0
    if LOOP_TAIL > 0:
        first_img = os.path.join(tmp, "img0.png")
        if os.path.exists(first_img):
            try:
                with Image.open(first_img) as im:
                    pil0 = im.convert("RGB")
                if pil0.size != (VIEW_W, VIEW_H):
                    pil0 = cover_crop(pil0, VIEW_W, VIEW_H)
                pil0.save(os.path.join(tmp, "loop_tail.png"))
                tail_file, tail_fade = _make_tail(tmp)
                print(f"Петля финала: кроссфейд в первый кадр (+{LOOP_TAIL:.1f} с)")
            except Exception as e:
                print(f"Хвост петли не добавился ({str(e)[:80]})")
    timings["хвост"] = time.time() - _t
    total = base_total + LOOP_TAIL - tail_fade if tail_file else base_total

    if MAX_TOTAL_SEC > 0 and total > MAX_TOTAL_SEC:
        if MAX_TOTAL_SEC >= base_total:
            print(f"Хронометраж {total:.1f} с > лимита {MAX_TOTAL_SEC:.0f} — "
                  f"отрезаю хвост петли")
            total = MAX_TOTAL_SEC
        else:
            # Раньше здесь молча обрезалась последняя сцена вместе с CTA и
            # голосом. Обрезка голоса — брак: лучше остановить прогон, чем
            # опубликовать ролик с оборванной речью.
            raise RuntimeError(
                f"Хронометраж {total:.1f} с > лимита {MAX_TOTAL_SEC:.0f} с "
                f"(сцены {base_total:.1f} с): голос и CTA не влезают без "
                f"обрезки. Сократите сценарий — публиковать обрезанный "
                f"ролик нельзя"
            )

    music_path = os.path.join(tmp, "music.wav")
    _t = time.time()
    make_music(total + 0.5, music_path)
    timings["музыка"] = time.time() - _t

    _t = time.time()
    pop_path = os.path.join(tmp, "pop.wav")
    whoosh_path = os.path.join(tmp, "whoosh.wav")
    pops = [(s, POP_VOLUME) for s in starts]
    whooshes = [max(0.0, s - 0.15) for s in starts[1:]]
    if tail_file:
        whooshes.append(max(0.0, base_total - tail_fade - 0.15))
        pops.append((max(0.0, base_total - tail_fade), POP_VOLUME * 0.7))
    if POP_VOLUME > 0 and not os.path.exists(pop_path):
        try:
            make_pop(pop_path)
        except Exception as e:
            print(f"pop не сгенерировался ({e})")
    if WHOOSH_VOLUME > 0 and whooshes and not os.path.exists(whoosh_path):
        try:
            make_whoosh(whoosh_path)
        except Exception as e:
            print(f"whoosh не сгенерировался ({e})")
    timings["эффекты"] = time.time() - _t

    _t = time.time()
    mix_wav = os.path.join(tmp, "final_mix.wav")
    _build_audio_mix_sidechain(
        clips, starts, durs, tmp, total, mix_wav,
        music_path, MUSIC_VOLUME, pop_path, pops, whoosh_path, whooshes,
        duck_amount=MUSIC_DUCK,
    )
    mix_dur = _probe_audio_dur(mix_wav)
    timings["микс"] = time.time() - _t
    print(f"Микс собран: длительность {mix_dur} с (ожидалось {total:.1f} с)")

    print(f"Итоговая длительность: {total:.1f} с (цель 38-50)")
    tmp_out = out_path + ".tmp.mp4"
    _t = time.time()
    try:
        _build_video(scene_files, tail_file, tail_fade, durs[-1], durs[0], tmp,
                     starts, total, mix_wav, tmp_out, xf=xf_eff)
        timings["видео"] = time.time() - _t
        _t = time.time()
        normalize_audio(tmp_out)
        timings["нормализация"] = time.time() - _t
        os.replace(tmp_out, out_path)
    except Exception:
        try:
            if os.path.exists(tmp_out):
                os.remove(tmp_out)
        except OSError:
            pass
        raise
    try:
        size_mib = os.path.getsize(out_path) // 1024 // 1024
    except OSError:
        size_mib = -1
    elapsed = time.time() - t0
    profile = ", ".join(f"{k} {v:.1f} с" for k, v in timings.items())
    print(f"[profile] сборка: {profile}, итого {elapsed:.1f} с")
    print(f"Файл готов: {out_path} ({size_mib} MiB), сборка {elapsed:.1f} c")
