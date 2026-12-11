# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)

import json, os, shutil, subprocess, time, wave
import numpy as np
from gs_config import (ANSWER_TEASE, DIALOGUE_PAUSE, SILERO_SPEAKER, SILERO_SPEAKER2,
                       SILERO_SPEAKER2_EN, SILERO_SPEAKER_EN, SLOWDOWN, TEASE_PAUSE,
                       TTS_BACKEND, _clean_env)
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


_SILERO_REPO = _clean_env("SILERO_REPO") or "snakers4/silero-models"

# Явный маркер «репозиторий/модель не найдены» — повторять бессмысленно.
_SILERO_FATAL_MARKERS = ("Repository Not Found", "404", "Cannot find",
                          "not a valid", "Repo id must be")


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
                msg = f"{type(e).__name__}: {e}"
                last_err = msg
                if any(m in msg for m in _SILERO_FATAL_MARKERS):
                    raise RuntimeError(
                        f"Silero {lang}: {_SILERO_REPO} недоступен или неверен. "
                        f"Проверьте vars.SILERO_REPO. Причина: {msg}") from None
                if attempt < 3:
                    time.sleep(5)
        if last_err is not None:
            raise RuntimeError(
                f"Silero {lang} не загрузилась после 3 попыток. Причина: {last_err}") from None
        try:
            model.to(torch.device("cpu"))
        except Exception:
            pass
        _silero_models[lang] = model
        print("Silero готова")
    return _silero_models[lang]


_silero_models = {}


def _wav_duration(path):
    try:
        with wave.open(path, "rb") as w:
            rate = w.getframerate()
            return w.getnframes() / float(rate) if rate else 0.0
    except Exception:
        return 0.0


def _write_timing(timing_path, raw, pause, lines, tease_after, tease_dur, wav_path):
    """Единая запись timing-файла для Silero и ElevenLabs."""
    if not timing_path:
        return
    try:
        real_dur = _wav_duration(wav_path)
        with open(timing_path, "w", encoding="utf-8") as f:
            json.dump({"raw": raw, "pause": pause, "lines": lines,
                       "tease_after": tease_after,
                       "tease_dur": tease_dur,
                       "real_dur": real_dur}, f, ensure_ascii=False)
    except Exception as e:
        print(f"Тайминги субтитров не сохранились ({e})")


# ---------- Silero (по умолчанию) ----------

def _tts_silero(text, path, timing_path=None, lang="ru"):
    import torch
    model = get_silero(lang)
    lines = [line for _, line in dialogue_lines(text)] or [text]
    voices = ([SILERO_SPEAKER, SILERO_SPEAKER2] if lang == "ru"
              else [SILERO_SPEAKER_EN, SILERO_SPEAKER2_EN])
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
    _write_timing(timing_path, raw, DIALOGUE_PAUSE, lines, tease_after,
                  TEASE_PAUSE if tease_after else 0.0, path)
    return raw


# ---------- ElevenLabs (opt-in) ----------

# Дефолтные voice_id (Rachel / Adam / Sarah / Antoni). Замените через env,
# если хотите другие голоса — их ID в кабинете elevenlabs.io.
_DEFAULT_ELEVEN_VOICES = {
    "ru":  ("EXAVITQu4vr4xnSDxMaL", "ErXwobaYiN019PkySvjV"),
    "en":  ("21m00Tcm4TlvDq8ikWAM", "pNInz6obpgDQGcFmaJgB"),
}


def _elevenlabs_voices(lang):
    lang = "en" if lang == "en" else "ru"
    suffix = "_EN" if lang == "en" else "_RU"
    d1, d2 = _DEFAULT_ELEVEN_VOICES[lang]
    return [
        _clean_env(f"ELEVENLABS_VOICE{suffix}") or d1,
        _clean_env(f"ELEVENLABS_VOICE{suffix}2") or d2,
    ]


def _elevenlabs_call(api_key, voice_id, text, sample_rate=44100):
    """Один запрос к ElevenLabs. Возвращает int16-PCM без WAV-заголовка."""
    import requests
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
    headers = {
        "xi-api-key": api_key,
        "Content-Type": "application/json",
        "Accept": "audio/pcm",
    }
    body = {
        "text": text,
        "model_id": "eleven_multilingual_v2",
        "voice_settings": {
            "stability": 0.5,
            "similarity_boost": 0.75,
            "style": 0.15,
            "use_speaker_boost": True,
        },
    }
    params = {"output_format": f"pcm_{sample_rate}"}
    r = requests.post(url, json=body, headers=headers, params=params, timeout=120)
    if r.status_code != 200:
        raise RuntimeError(f"ElevenLabs HTTP {r.status_code}: {r.text[:200]}")
    pcm = np.frombuffer(r.content, dtype=np.int16)
    if len(pcm) < 100:
        raise RuntimeError(f"ElevenLabs вернул пустой/слишком короткий звук ({len(pcm)} сэмплов)")
    return pcm


def _tts_elevenlabs(text, path, timing_path=None, lang="ru"):
    import requests  # noqa: F401  — проверка наличия зависимости
    api_key = _clean_env("ELEVENLABS_API_KEY")
    if not api_key:
        raise RuntimeError(
            "TTS_BACKEND=elevenlabs, но ELEVENLABS_API_KEY пуст. "
            "Задайте секрет или верните TTS_BACKEND=silero.")
    voices = _elevenlabs_voices(lang)
    lines = [line for _, line in dialogue_lines(text)] or [text]
    sample_rate = 44100
    total = None
    raw = []
    tease_after = 0
    for idx, line in enumerate(lines):
        voice_id = voices[idx % len(voices)] or voices[0]
        print(f"ElevenLabs: реплика {idx + 1} голосом {voice_id[:8]}... ({lang})")
        # 1 retry только на ошибки — если упало после обработки, не платим дважды
        part = None
        for attempt in range(2):
            try:
                part = _elevenlabs_call(api_key, voice_id, line, sample_rate)
                break
            except Exception as e:
                if attempt == 1:
                    raise
                print(f"ElevenLabs: попытка {attempt + 1} не удалась "
                      f"({str(e)[:80]}), retry через 1 с...")
                time.sleep(1)
        raw.append(len(part) / sample_rate)
        pause = np.zeros(int(DIALOGUE_PAUSE * sample_rate), dtype=np.int16)
        if total is None:
            total = part
        elif idx == 1 and ANSWER_TEASE and len(lines) >= 2:
            tease_after = 1
            tease = np.zeros(int(TEASE_PAUSE * sample_rate), dtype=np.int16)
            total = np.concatenate([total, pause, tease, part])
        else:
            total = np.concatenate([total, pause, part])
    if total is None:
        raise RuntimeError("ElevenLabs: не удалось синтезировать ни одной реплики")
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(total.tobytes())
    # slow_wav не нужен: у ElevenLabs естественный темп.
    _write_timing(timing_path, raw, DIALOGUE_PAUSE, lines, tease_after,
                  TEASE_PAUSE if tease_after else 0.0, path)
    return raw


# ---------- dispatch ----------

def tts(text, path, timing_path=None, lang="ru"):
    if TTS_BACKEND == "elevenlabs":
        return _tts_elevenlabs(text, path, timing_path, lang)
    return _tts_silero(text, path, timing_path, lang)


# ---------- общие утилиты (без изменений) ----------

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
