# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)

import json, os, shutil, subprocess, time, wave
import numpy as np
from gs_config import (ANSWER_TEASE, DIALOGUE_PAUSE, FOLDER, SILERO_SPEAKER,
                       SILERO_SPEAKER2, SILERO_SPEAKER2_EN, SILERO_SPEAKER_EN, SLOWDOWN,
                       TEASE_PAUSE, TTS_BACKEND, TTS_FALLBACK, YA_API_KEY,
                       YANDEX_VOICE_EN, YANDEX_VOICE_EN2, YANDEX_VOICE_RU,
                       YANDEX_VOICE_RU2, _clean_env)
from gs_utils import dialogue_lines


def slow_wav(path):
    if SLOWDOWN >= 0.999:
        return
    try:
        import imageio_ffmpeg
        ff = imageio_ffmpeg.get_ffmpeg_exe()
        out = path[:-4] + "_slow.wav"
        p = subprocess.run([ff, "-y", "-i", path, "-filter:a", f"atempo={SLOWDOWN}", out],
                           capture_output=True)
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
    """Единая запись timing-файла для Silero и Yandex SpeechKit."""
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


# ---------- Silero (fallback) ----------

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


# ---------- Yandex SpeechKit (основной для РФ) ----------

# Дефолтные голоса SpeechKit (можно переопределить через env):
#   RU: filipp (M) / alena (Ж)  — живые, хорошо ставят ударения
#   EN: john  (M)               — единственный en-US голос в v1
# Список всех голосов: https://yandex.cloud/ru/docs/speechkit/tts/voices
def _yandex_voices(lang):
    if lang == "en":
        return [YANDEX_VOICE_EN or "john", YANDEX_VOICE_EN2 or "john"]
    return [YANDEX_VOICE_RU or "filipp", YANDEX_VOICE_RU2 or "alena"]


def _yandex_synthesize(api_key, folder_id, text, voice, lang="ru", sample_rate=48000):
    """Один запрос к SpeechKit TTS API v1. Возвращает int16-PCM (LPCM)."""
    import requests
    url = "https://tts.api.cloud.yandex.net/speech/v1/tts:synthesize"
    headers = {"Authorization": f"Api-Key {api_key}"}
    data = {
        "text": text,
        "lang": "en-US" if lang == "en" else "ru-RU",
        "voice": voice,
        "format": "lpcm",
        "sampleRateHertz": str(sample_rate),
        "speed": "1.0",
        "folderId": folder_id,
    }
    r = requests.post(url, headers=headers, data=data, timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f"SpeechKit HTTP {r.status_code}: {r.text[:300]}")
    pcm = np.frombuffer(r.content, dtype=np.int16)
    if len(pcm) < 100:
        raise RuntimeError(f"SpeechKit вернул пустой/слишком короткий звук "
                           f"({len(pcm)} сэмплов)")
    return pcm


def _tts_yandex(text, path, timing_path=None, lang="ru"):
    api_key = _clean_env("YANDEX_API_KEY") or YA_API_KEY
    folder_id = _clean_env("YANDEX_FOLDER_ID") or FOLDER
    if not api_key:
        raise RuntimeError(
            "TTS_BACKEND=yandex, но YANDEX_API_KEY пуст. "
            "Задайте секрет или верните TTS_BACKEND=silero.")
    if not folder_id:
        raise RuntimeError(
            "TTS_BACKEND=yandex, но YANDEX_FOLDER_ID пуст. "
            "Укажите каталог Yandex Cloud.")
    voices = _yandex_voices(lang)
    lines = [line for _, line in dialogue_lines(text)] or [text]
    sample_rate = 48000
    total = None
    raw = []
    tease_after = 0
    for idx, line in enumerate(lines):
        voice = voices[idx % len(voices)]
        print(f"SpeechKit: реплика {idx + 1} голосом {voice} ({lang})")
        # 1 retry на сетевые ошибки — если упало после списания, не платим дважды.
        part = None
        for attempt in range(2):
            try:
                part = _yandex_synthesize(api_key, folder_id, line, voice, lang, sample_rate)
                break
            except Exception as e:
                if attempt == 1:
                    raise
                print(f"SpeechKit: попытка {attempt + 1} не удалась "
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
        raise RuntimeError("SpeechKit: не удалось синтезировать ни одной реплики")
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(total.tobytes())
    # slow_wav не нужен: SpeechKit уже выдаёт естественный темп.
    _write_timing(timing_path, raw, DIALOGUE_PAUSE, lines, tease_after,
                  TEASE_PAUSE if tease_after else 0.0, path)
    return raw


# ---------- dispatch ----------

def _backend_order():
    """Основной бэкенд + резервный (если TTS_FALLBACK включён)."""
    primary = TTS_BACKEND if TTS_BACKEND in ("yandex", "silero") else "yandex"
    if primary != TTS_BACKEND:
        print(f"TTS_BACKEND={TTS_BACKEND!r} неизвестен — использую yandex")
    order = [primary]
    if TTS_FALLBACK:
        for backend in ("yandex", "silero"):
            if backend not in order:
                order.append(backend)
    return order


def tts(text, path, timing_path=None, lang="ru"):
    """Синтез с деградацией: основной бэкенд, затем резервный.

    Раньше сбой SpeechKit (квота, 5xx, просроченный ключ) оставлял сцену
    без звука: _prepare_audio подставлял 2.5 с тишины, и такой ролик уходил
    в публикацию. Теперь при TTS_FALLBACK=on (по умолчанию) включается
    второй бэкенд, а ошибка поднимается только если не сработали оба.
    """
    order = _backend_order()
    last_err = None
    for idx, backend in enumerate(order):
        try:
            if backend == "yandex":
                return _tts_yandex(text, path, timing_path, lang)
            return _tts_silero(text, path, timing_path, lang)
        except Exception as e:
            last_err = e
            if idx + 1 >= len(order):
                break
            print(f"TTS: {backend} не сработал ({type(e).__name__}: "
                  f"{str(e)[:100]}) — переключаюсь на {order[idx + 1]}")
            # Частичный результат мог остаться от упавшего бэкенда:
            # следующий пишет файл целиком, но старый timing/audio не должен
            # пережить неудачную попытку.
            for p in (path, timing_path):
                if p and os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
    raise last_err if last_err else RuntimeError("TTS: нет доступных бэкендов")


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
