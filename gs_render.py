# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)

import os, shutil, subprocess, time, wave
import numpy as np
from PIL import Image
from moviepy.editor import (AudioClip, AudioFileClip, CompositeAudioClip,
                            CompositeVideoClip, ImageClip, concatenate_videoclips)
from gs_clips import _cover_crop, make_progress_bar
from gs_config import (AUDIO_COMP_RATIO, AUDIO_COMP_THRESHOLD_DB, AUDIO_HIGHPASS_HZ,
                       AUDIO_LOWPASS_HZ, LOOP_TAIL, MUSIC_DUCK, MUSIC_VOLUME, POP_VOLUME,
                       RENDER_BUFSIZE, RENDER_CRF, RENDER_FPS, RENDER_MAXRATE, RENDER_PRESET,
                       VIEW_H, VIEW_W, WHOOSH_VOLUME, XF, ZOOM_AMOUNT)
from gs_sound import make_music, make_pop, make_whoosh


def _silent_audio(duration=60.0):
    # Явный массив на канал, а не lambda t: 0 — moviepy 1.0.3 ждёт
    # массив (n_channels,) на кадр, скаляр ломает CompositeAudioClip.
    return AudioClip(lambda t: np.zeros(2, dtype=np.float32),
                     duration=duration, fps=44100).set_start(0)


def _ffmpeg_exe():
    # imageio-ffmpeg идёт с moviepy, но если по какой-то причине его нет —
    # падаем на системный ffmpeg (в CI страхует шаг "Ensure ffmpeg").
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def normalize_audio(path):
    """Финальная обработка звука: cleanup → loudnorm в -14 LUFS.

    Порядок фильтров ВАЖЕН:
      1) highpass — срезает низкочастотный гул от TTS (Silero/ElevenLabs)
      2) lowpass — срезает «шип» выше 12 кГц
      3) acompressor — выравнивает громкость между репликами диалога
      4) loudnorm — финальная нормализация по EBU R128 до -14 LUFS
    Компрессор идёт ДО loudnorm: иначе loudnorm «съест» динамику.

    ВАЖНО: -c:v copy — видео не перекодируется, только аудио. Поэтому
    потеря качества нулевая, а время — секунды. -movflags +faststart
    обязателен: без него теряется moov-atom в начале, и видео грузится
    в плеере медленно.

    -loglevel error — обязателен: без него ffmpeg льёт прогресс в stderr,
    а capture_output=True держит pipe фиксированного размера. На длинных
    роликах pipe переполняется и subprocess.run уходит в TimeoutExpired.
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
    """Скользящее среднее через cumsum — O(n), без петель на питоне.

    Используется дважды: для envelope голоса (сглаживание 0.18 с) и для
    маски активной речи (0.25 с). На 45-секундном ролике это ~2 млн
    сэмплов — цикл на питоне был бы в сотни раз медленнее.
    """
    win = max(1, int(win))
    if win <= 1 or len(a) <= win:
        return a.astype(np.float32, copy=False)
    c = np.cumsum(np.concatenate(([0.0], a.astype(np.float64))))
    out = (c[win:] - c[:-win]) / win
    left = win // 2
    right = len(a) - len(out) - left
    return np.pad(out, (left, max(0, right)), mode="edge").astype(np.float32)


def _get_voice_envelope(clips, total_dur, xf, fps=44100):
    """Собирает envelope голоса по WAV-файлам сцен с учётом кроссфейдов.

    Зачем: чтобы приглушать музыку (ducking) только там, где реально
    звучит голос. Без envelope музыка либо глушится всю дорогу, либо
    не глушится нигде.

    Тонкость: clips содержит только сцены (6 шт), а total_dur — уже
    с хвостом петли. Хвост не входит в clips, поэтому envelope там
    нулевой — и это правильно: в хвосте музыке глушиться незачем.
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
    # Плавное затухание envelope после последнего ненулевого сэмпла:
    # иначе музыка резко «выпрыгнет» на полную громкость сразу после
    # последнего слова, что звучит как рывок.
    last_nz = np.nonzero(env)[0]
    if len(last_nz):
        j = int(last_nz[-1])
        k = min(n, j + int(1.5 * fps))
        if k > j:
            env[j:k] = np.maximum(env[j:k],
                                  np.linspace(env[j], 0.0, k - j, dtype=np.float32))
    return env


def _duck_music_wav(music_path, voice_env, volume, tmp, fps=44100, duck=MUSIC_DUCK, duration=None):
    """Приглушает музыку под голос и пишет готовый WAV.

    duration — на случай, если музыки нет: _silent_audio получит
    правильную длину итога, а не дефолтные 60 с. Без этого
    CompositeAudioClip растягивался бы по максимальной длине.
    """
    if not os.path.exists(music_path):
        print(f"WARN: музыки нет ({music_path}) — работаю без фона")
        return _silent_audio(duration or 60.0)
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
            # Меньше секунды данных — ducking бессмысленен, играем как есть.
            return AudioFileClip(music_path).volumex(volume).set_start(0)
        m = raw[:n].copy()
        # envelope сглаживаем, чтобы gain не «дрожал» на согласных.
        env = _moving_avg(voice_env[:n], 0.18 * fps)
        # Порог тишины: ниже — считаем, что голоса нет.
        threshold = max(0.005, float(env.max()) * 0.07)
        # Маска «голос активен» тоже сглажена — плавные нарастания/затухания.
        active = _moving_avg((env > threshold).astype(np.float32), 0.25 * fps)
        # gain от 1.0 (тишина) до (1 - duck) (голос). Ниже 0.40 не опускаем —
        # иначе музыка совсем пропадает, и ролик звучит «голо».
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
        return _silent_audio(duration or 60.0)


def assemble_and_render(clips, tmp, out_path):
    if not clips:
        raise RuntimeError("assemble_and_render: пустой список клипов")
    resources = []
    t_render_start = time.time()

    def _track(c):
        # Регистрирует клип в resources: всё, что создали, закроется в finally.
        # Это критично для moviepy 1.0.3: AudioFileClip/VideoFileClip держат
        # открытыми дескрипторы, и на CI они утекают, если их не закрыть.
        if c is not None:
            resources.append(c)
        return c

    try:
        # 1. Склейка сцен с кроссфейдами.
        if XF > 0:
            faded = [c.crossfadein(XF) for c in clips[1:]]
            final = _track(concatenate_videoclips([clips[0]] + faded, method="compose", padding=-XF))
        else:
            final = _track(concatenate_videoclips(clips, method="compose"))

        # 2. Звуковые эффекты — собираем ДО хвоста петли, чтобы добавить
        #    в те же списки эффект на переходе в хвост (см. блок 3).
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

        # 3. Хвост петли: кроссфейд последней сцены в первый кадр.
        #    Делается ПОСЛЕ эффектов, но эффекты на переход дописываем
        #    в уже готовые списки pops/whooshes — до сборки parts.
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
                    base_dur = final.duration
                    tail = tail.crossfadein(fade).set_position("center")
                    final = _track(concatenate_videoclips([final, tail], method="compose", padding=-fade))
                    # Вуш: стартует за 0.15 с до кроссфейда — так его пик
                    # совпадает с моментом перехода, а не запаздывает.
                    if WHOOSH_VOLUME > 0:
                        try:
                            whoosh_path = os.path.join(tmp, "whoosh.wav")
                            if not os.path.exists(whoosh_path):
                                make_whoosh(whoosh_path)
                            whooshes.append(_track(AudioFileClip(whoosh_path)
                                                   .volumex(WHOOSH_VOLUME)
                                                   .set_start(max(0.0, base_dur - fade - 0.15))))
                        except Exception as e:
                            print(f"Ктош на петле не добавился ({str(e)[:60]})")
                    # Pop на переходе в хвост — симметрия с обычными сменами
                    # сцен. * 0.7: это не смена сцены, а «мягкий возврат»,
                    # полная громкость звучит навязчиво.
                    if POP_VOLUME > 0:
                        try:
                            pop_path = os.path.join(tmp, "pop.wav")
                            if os.path.exists(pop_path):
                                pops.append(_track(AudioFileClip(pop_path)
                                                   .volumex(POP_VOLUME * 0.7)
                                                   .set_start(max(0.0, base_dur - fade))))
                        except Exception as e:
                            print(f"Поп на петле не добавился ({str(e)[:60]})")
                    print(f"Петля финала: кроссфейд последней сцены в первый кадр (+{LOOP_TAIL:.1f} с)")
            except Exception as e:
                print(f"Хвост петли не добавился ({str(e)[:80]})")

        # 4. Музыка + ducking. duration=final.duration — чтобы
        #    _silent_audio получил правильную длину, если музыки нет.
        music_path = os.path.join(tmp, "music.wav")
        make_music(final.duration + 0.5, music_path)
        voice_env = _get_voice_envelope(clips, final.duration, XF)
        music = _track(_duck_music_wav(music_path, voice_env, MUSIC_VOLUME, tmp,
                                       duration=final.duration))

        # 5. Итоговый микс: голос сцен + музыка + pop + whoosh.
        parts = ([final.audio] if final.audio is not None else []) + [music] + pops + whooshes
        final = _track(final.set_audio(CompositeAudioClip(parts)))

        # 6. Fade-out всей аудиодорожки — убирает резкий обрыв на стыке
        #    последней сцены и хвоста петли. Делается ДО наложения
        #    прогресс-бара, чтобы fadeout применился именно к аудио.
        orig_audio = final.audio
        if orig_audio is not None:
            orig_audio = _track(orig_audio.audio_fadeout(0.5))
            final = _track(final.set_audio(orig_audio))
        else:
            print("WARN: у итогового клипа нет аудио — музыка не сгенерировалась?")

        # 7. Прогресс-бар поверх финала. CompositeVideoClip в moviepy 1.0.3
        #    не всегда сохраняет .audio — поэтому audio переустанавливаем
        #    ещё раз после композита.
        bar = make_progress_bar(final.duration)
        final = _track(CompositeVideoClip([final, bar], size=(VIEW_W, VIEW_H)))
        if orig_audio is not None:
            final = _track(final.set_audio(orig_audio))

        # 8. Рендер. -tune animation — меньше «звона» на резких контурах
        #    мультяшного стиля. audio_bitrate 256k — вытягивает музыку и
        #    голос после AAC-кодирования. faststart — для мгновенного
        #    старта в плеере Telegram/VK/YouTube.
        tmp_out = out_path + ".tmp.mp4"
        print(f"Итоговая длительность: {final.duration:.1f} с (цель 38-50)")
        try:
            final.write_videofile(
                tmp_out,
                fps=RENDER_FPS,
                codec="libx264",
                audio_codec="aac",
                audio_bitrate="256k",
                preset=str(RENDER_PRESET),
                threads=os.cpu_count(),
                ffmpeg_params=[
                    "-crf",     str(RENDER_CRF),
                    "-tune",    "animation",
                    "-pix_fmt", "yuv420p",
                    "-profile:v", "high",
                    "-level",   "4.1",
                    "-maxrate", str(RENDER_MAXRATE),
                    "-bufsize", str(RENDER_BUFSIZE),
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
        elapsed = time.time() - t_render_start
        print(f"Файл готов: {out_path} ({size_mib} MiB), рендер {elapsed:.1f} c")
    finally:
        # Закрываем ВСЁ, что зарегистрировали через _track(). На CI это
        # критично: moviepy не закрывает AudioFileClip/VideoFileClip сам,
        # и дескрипторы копятся между прогонами.
        for c in resources:
            try: c.close()
            except Exception: pass
