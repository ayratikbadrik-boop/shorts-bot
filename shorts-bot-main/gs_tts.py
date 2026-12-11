# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)

import json, os, shutil, subprocess, time, wave
import numpy as np
from gs_config import ANSWER_TEASE, DIALOGUE_PAUSE, SILERO_SPEAKER, SILERO_SPEAKER2, SILERO_SPEAKER2_EN, SILERO_SPEAKER_EN, SLOWDOWN, TEASE_PAUSE, _clean_env
from gs_utils import dialogue_lines

def slow_wav(path):
    if SLOWDOWN >= 0.999:
        return
    try:
        import imageio_ffmpeg
        ff = imageio_ffmpeg.get_ffmpeg_exe()
        out = path[:-4] + "_slow.wav"
        p = subprocess.run([ff, "-y", "-i", path, "-filter:a", f"atempo={SLOWDOWN}", out], capture_output=True)
        if p.returncode == 0 and os.path.exists(out):
            shutil.move(out, path)
        else:
            print("Замедление речи не удалось")
    except Exception as e:
        print(f"Замедление речи не удалось ({str(e)[:60]})")


# P1-5: пин репозитория Silero через env (обновлять осознанно)
_SILERO_REPO = _clean_env("SILERO_REPO") or "snakers4/silero-models"


def get_silero(lang):
    import torch
    if lang not in _silero_models:
        last_err = None
        for attempt in range(1, 4):
            print(f"Загружаю модель Silero ({lang}) из {_SILERO_REPO} (попытка {attempt}/3)...")
            try:
                model, _ = torch.hub.load(_SILERO_REPO, "silero_tts", language=lang,
                                          speaker="v4_ru" if lang == "ru" else "v3_en",
                                          trust_repo=True)
                last_err = None
                break
            except Exception as e:
                last_err = f"{type(e).__name__}: {e}"
                if attempt < 3:
                    time.sleep(5)
        if last_err is not None:
            raise RuntimeError(
                f"Silero {lang} не загрузилась после 3 попыток. Причина: {last_err}") from None
        # P1-6: ниже torch.cat с torch.zeros(...) — держим один device
        try:
            model.to(torch.device("cpu"))
        except Exception:
            pass
        _silero_models[lang] = model
        print("Silero готова")
    return _silero_models[lang]


_silero_models = {}


def tts(text, path, timing_path=None, lang="ru"):
    import torch
    model = get_silero(lang)
    lines = [line for _, line in dialogue_lines(text)] or [text]
    voices = ([SILERO_SPEAKER, SILERO_SPEAKER2] if lang == "ru"
              else [SILERO_SPEAKER_EN, SILERO_SPEAKER2_EN])
    # P1-6: реальный sample_rate модели (а не хардкод 24000)
    sample_rate = int(getattr(model, "sample_rate", 24000))
    audio = None
    raw = []
    tease_after = 0
    for idx, line in enumerate(lines):
        speaker = voices[idx % len(voices)]
        print(f"Silero: реплика {idx + 1} голосом {speaker} ({lang})")
        part = model.apply_tts(text=line, speaker=speaker, sample_rate=sample_rate)
        dev = part.device
        pause = torch.zeros(int(DIALOGUE_PAUSE * sample_rate), device=dev)
        tease_pause = torch.zeros(int(TEASE_PAUSE * sample_rate), device=dev)
        raw.append(part.shape[0] / sample_rate)
        if audio is None:
            audio = part
        elif idx == 1 and ANSWER_TEASE and len(lines) >= 2:
            # пауза-тизер: дополнительная тишина перед репликой с фактом
            tease_after = 1
            audio = torch.cat([audio, pause, tease_pause, part])
        else:
            audio = torch.cat([audio, pause, part])
    audio_np = (audio.cpu().numpy() * 32767).astype(np.int16)
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(audio_np.tobytes())
    slow_wav(path)
    if timing_path:
        try:
            with open(timing_path, "w", encoding="utf-8") as f:
                json.dump({"raw": raw, "pause": DIALOGUE_PAUSE, "lines": lines,
                           "tease_after": tease_after,
                           "tease_dur": TEASE_PAUSE if tease_after else 0.0}, f, ensure_ascii=False)
        except Exception as e:
            print(f"Тайминги субтитров не сохранились ({e})")
    return raw


def mp3_to_wav(audio_path):
    import imageio_ffmpeg
    ff = imageio_ffmpeg.get_ffmpeg_exe()
    wav_path = audio_path[:-4] + "_padded.wav"
    proc = subprocess.run([ff, "-y", "-i", audio_path, "-ar", "44100", "-ac", "2",
                           "-af", "apad=pad_dur=0.12", wav_path], capture_output=True)
    if proc.returncode != 0 or not os.path.exists(wav_path):
        print("WAV-конвертация не удалась")
        return audio_path
    return wav_path


def trim_wav_edges(path, threshold=0.008, keep=0.06):
    try:
        with wave.open(path, "rb") as w:
            channels, sampwidth, rate, frames = (w.getnchannels(), w.getsampwidth(),
                                                 w.getframerate(), w.getnframes())
            raw = w.readframes(frames)
        if sampwidth != 2 or channels < 1 or not raw:
            return
        data = np.frombuffer(raw, dtype="<i2").reshape(-1, channels)
        amp = np.abs(data.astype(np.int32)).max(axis=1)
        voiced = np.where(amp > int(32767 * threshold))[0]
        if len(voiced) == 0:
            return
        pad = int(keep * rate)
        start = max(0, int(voiced[0]) - pad)
        end = min(len(data), int(voiced[-1]) + 1 + pad)
        if start == 0 and end == len(data):
            return
        out = path + ".trim.wav"
        with wave.open(out, "wb") as w:
            w.setnchannels(channels)
            w.setsampwidth(sampwidth)
            w.setframerate(rate)
            w.writeframes(data[start:end].astype("<i2").tobytes())
        os.replace(out, path)
    except Exception as e:
        print(f"Обрезка тишины не удалась ({str(e)[:60]})")
