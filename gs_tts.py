# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)

import hashlib, json, os, re, shutil, subprocess, time, wave
import numpy as np
from gs_config import (ANSWER_TEASE, DIALOGUE_PAUSE, FOLDER, SILERO_SPEAKER,
                       SILERO_SPEAKER2, SILERO_SPEAKER2_EN, SILERO_SPEAKER_EN, SLOWDOWN,
                       TEASE_PAUSE, TTS_BACKEND, TTS_FALLBACK, YA_API_KEY,
                       YANDEX_VOICE_EN, YANDEX_VOICE_EN2, YANDEX_VOICE_RU,
                       YANDEX_VOICE_RU2, _clean_env)
from gs_utils import dialogue_lines
from gs_redact import redact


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
        print(f"Замедление речи не удалось ({redact(str(e))[:60]})")


_SILERO_DEFAULT_REPO = "snakers4/silero-models"
# Пин коммита: torch.hub.load без ревизии исполняет код из master
# (supply-chain RCE). Дефолтный repo закреплён на известном SHA;
# пользовательский SILERO_REPO обязан прийти с SHA коммита.
_SILERO_PINNED_SHA = "e382298387332f2bf461fe6eadfde99104611b0c"
_SILERO_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_SILERO_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")


def _resolve_silero_load_spec(repo_raw, sha_raw=""):
    """Вернуть (load_spec, error) для torch.hub.load.

    Формат: ``owner/name:40hexSHA``. Дефолтный repo всегда пинится
    известным SHA; для пользовательского repo SHA обязателен — либо в
    самом SILERO_REPO через ``:SHA``, либо отдельным SILERO_SHA.
    """
    repo = (repo_raw or "").strip().strip('"').strip("'").strip()
    if not repo:
        repo = _SILERO_DEFAULT_REPO
    embedded_sha = ""
    if ":" in repo:
        repo, _, embedded_sha = repo.partition(":")
        repo = repo.strip()
        embedded_sha = embedded_sha.strip()
    separate_sha = (sha_raw or "").strip().strip('"').strip("'").strip()
    if embedded_sha and separate_sha and embedded_sha.lower() != separate_sha.lower():
        return "", ("SILERO_REPO и SILERO_SHA задают разные SHA — "
                    "оставьте один вариант")
    sha = (embedded_sha or separate_sha).lower()
    if not _SILERO_REPO_RE.match(repo):
        return "", (f"SILERO_REPO={repo!r}: ожидается owner/name "
                    f"(или owner/name:<40 hex SHA>)")
    if repo != _SILERO_DEFAULT_REPO:
        # Runtime-allowlist: prefetch-шаг в workflow тоже разрешает только
        # snakers4/silero-models. Иначе переменная Actions могла бы подсунуть
        # произвольный torch.hub-репозиторий в job со всеми секретами.
        return "", (f"SILERO_REPO={repo!r}: разрешён только "
                    f"{_SILERO_DEFAULT_REPO} (пин {_SILERO_PINNED_SHA})")
    if repo == _SILERO_DEFAULT_REPO:
        if sha and sha != _SILERO_PINNED_SHA:
            return "", (f"SILERO_REPO={_SILERO_DEFAULT_REPO} запинен на "
                        f"{_SILERO_PINNED_SHA}; другой SHA не принимается")
        return f"{repo}:{_SILERO_PINNED_SHA}", ""
    if not _SILERO_SHA_RE.match(sha):
        return "", ("Для SILERO_REPO нужен закреплённый SHA коммита: "
                    "SILERO_REPO=owner/name:<40 hex SHA> или "
                    "SILERO_SHA=<40 hex SHA>; загрузка без пина запрещена")
    return f"{repo}:{sha}", ""


_SILERO_LOAD_SPEC, _SILERO_CONFIG_ERROR = _resolve_silero_load_spec(
    _clean_env("SILERO_REPO"), _clean_env("SILERO_SHA"))

_SILERO_FATAL_MARKERS = ("Repository Not Found", "404", "Cannot find",
                          "not a valid", "Repo id must be")


def get_silero(lang):
    if _SILERO_CONFIG_ERROR:
        raise RuntimeError(_SILERO_CONFIG_ERROR)
    import torch
    # OPT: единая директория torch.hub — веса Silero (~1 ГБ) переживают
    # перезапуски процесса. Без явного set_dir torch кэширует в
    # ~/.cache/torch по умолчанию, что на CI теряется между джобами.
    try:
        torch.hub.set_dir(os.getenv("TORCH_HOME") or
                          os.path.join(os.path.expanduser("~"), ".cache", "torch"))
    except Exception:
        pass
    if lang not in _silero_models:
        last_err = None
        for attempt in range(1, 4):
            print(f"Загружаю модель Silero ({lang}) из {_SILERO_LOAD_SPEC} (попытка {attempt}/3)...")
            try:
                model, _ = torch.hub.load(_SILERO_LOAD_SPEC, "silero_tts", language=lang,
                                          speaker="v4_ru" if lang == "ru" else "v3_en",
                                          trust_repo=True)
                last_err = None
                break
            except Exception as e:
                msg = f"{type(e).__name__}: {e}"
                last_err = msg
                if any(m in msg for m in _SILERO_FATAL_MARKERS):
                    raise RuntimeError(
                        f"Silero {lang}: {_SILERO_LOAD_SPEC} недоступен или неверен. "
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


# ---------- TTS-кэш (OPT) ----------
# Ключ — backend + lang + голоса + все влияющие настройки (SLOWDOWN,
# паузы, ANSWER_TEASE, ревизия модели Silero) + текст. Хранит wav +
# timing.json. Раньше ключ игнорировал настройки и отдавал wav от
# другой модели/скорости при смене конфигурации.
# Цель: не платить Яндексу повторно при перезапуске после падения на
# поздней стадии (публикация VK упала, YouTube ещё нет, и т.п.).
# Отключается через TTS_CACHE=0 (для отладки).

def _tts_cache_enabled():
    return (os.getenv("TTS_CACHE") or "1").strip().lower() not in ("0", "off", "no", "false")


def _tts_cache_dir():
    d = os.getenv("TTS_CACHE_DIR") or os.path.join("cache", "tts")
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        return None
    return d


def _tts_cache_key(backend, lang, text):
    if backend == "yandex":
        voices = _yandex_voices(lang)
        model = ""
    else:
        voices = ([SILERO_SPEAKER, SILERO_SPEAKER2] if lang == "ru"
                  else [SILERO_SPEAKER_EN, SILERO_SPEAKER2_EN])
        model = _SILERO_LOAD_SPEC or ""
    key = "|".join([
        backend,
        lang,
        "|".join(str(v) for v in voices),
        f"slow={SLOWDOWN!r}",
        f"pause={DIALOGUE_PAUSE!r}",
        f"tease={TEASE_PAUSE!r}",
        f"answer_tease={int(bool(ANSWER_TEASE))}",
        model,
        text,
    ])
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def _tts_synthesize(backend, text, path, timing_path, lang):
    """Синтез выбранным бэкендом + общее замедление речи.

    slow_wav вызывается здесь, а не в _tts_silero: раньше SLOWDOWN
    работал только у Silero, а при TTS_BACKEND=yandex (дефолт)
    игнорировался. Замедляем ровно один раз — после синтеза, до записи
    в кэш; при хите кэша wav уже замедленный.
    """
    if backend == "yandex":
        raw = _tts_yandex(text, path, timing_path, lang)
    else:
        raw = _tts_silero(text, path, timing_path, lang)
    slow_wav(path)
    return raw


def _tts_cached(backend, text, path, timing_path, lang):
    """Синтез с кэшем. Хит → копирует wav + timing и возвращает raw из json."""
    if not _tts_cache_enabled():
        return _tts_synthesize(backend, text, path, timing_path, lang)
    cdir = _tts_cache_dir()
    if not cdir:
        return _tts_synthesize(backend, text, path, timing_path, lang)
    key = _tts_cache_key(backend, lang, text)
    cached_wav = os.path.join(cdir, f"{key}.wav")
    cached_timing = os.path.join(cdir, f"{key}.json")
    if os.path.exists(cached_wav) and os.path.exists(cached_timing):
        try:
            shutil.copy(cached_wav, path)
            if timing_path:
                shutil.copy(cached_timing, timing_path)
            with open(cached_timing, encoding="utf-8") as f:
                data = json.load(f)
            print(f"TTS: кэш {backend}/{key} — синтез пропущен")
            return data.get("raw") or []
        except Exception as e:
            print(f"TTS: кэш битый ({e}) — синтезирую заново")
    raw = _tts_synthesize(backend, text, path, timing_path, lang)
    try:
        shutil.copy(path, cached_wav)
        if timing_path and os.path.exists(timing_path):
            shutil.copy(timing_path, cached_timing)
    except Exception as e:
        print(f"TTS: не удалось положить в кэш ({e})")
    return raw


# ---------- Silero (fallback) ----------

def _tts_silero(text, path, timing_path=None, lang="ru"):
    import torch
    model = get_silero(lang)
    # FIX: пустые строки в dialogue_lines ломают apply_tts (пустой текст).
    lines = [line for _, line in dialogue_lines(text)]
    lines = [line for line in lines if line and line.strip()] or [text]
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
    _write_timing(timing_path, raw, DIALOGUE_PAUSE, lines, tease_after,
                  TEASE_PAUSE if tease_after else 0.0, path)
    return raw


# ---------- Yandex SpeechKit (основной для РФ) ----------

def _yandex_voices(lang):
    if lang == "en":
        return [YANDEX_VOICE_EN or "john", YANDEX_VOICE_EN2 or "john"]
    return [YANDEX_VOICE_RU or "filipp", YANDEX_VOICE_RU2 or "alena"]


def _yandex_synthesize(api_key, folder_id, text, voice, lang="ru", sample_rate=48000):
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
        raise RuntimeError(f"SpeechKit HTTP {r.status_code}: {redact(r.text[:300])}")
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
    # FIX: пустые реплики после dialogue_lines → SpeechKit 400 "empty text"
    # и падение всего прогона. Фильтруем; если всё пусто — синтезируем
    # исходный текст одной репликой.
    raw_lines = [line for _, line in dialogue_lines(text)]
    lines = [line for line in raw_lines if line and line.strip()] or [text]
    sample_rate = 48000

    # OPT: параллельный синтез реплик. SpeechKit отвечает ~1 с на реплику,
    # 3 реплики последовательно = ~3 с, параллельно = ~1 с. max_workers
    # ограничен, чтобы не упираться в rate-limit v1 API.
    from concurrent.futures import ThreadPoolExecutor

    def _synth(idx):
        voice = voices[idx % len(voices)]
        print(f"SpeechKit: реплика {idx + 1} голосом {voice} ({lang})")
        for attempt in range(2):
            try:
                return idx, _yandex_synthesize(
                    api_key, folder_id, lines[idx], voice, lang, sample_rate), None
            except Exception as e:
                if attempt == 1:
                    return idx, None, e
                print(f"SpeechKit: попытка {attempt + 1} не удалась "
                      f"({redact(str(e))[:80]}), retry через 1 с...")
                time.sleep(1)
        return idx, None, RuntimeError("SpeechKit: unreachable")

    max_workers = max(1, min(4, len(lines)))
    results = [None] * len(lines)
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        for idx, part, err in ex.map(_synth, range(len(lines))):
            results[idx] = (part, err)

    total = None
    raw = []
    tease_after = 0
    for idx in range(len(lines)):
        part, err = results[idx]
        if err is not None:
            raise err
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
    _write_timing(timing_path, raw, DIALOGUE_PAUSE, lines, tease_after,
                  TEASE_PAUSE if tease_after else 0.0, path)
    return raw


# ---------- dispatch ----------

def _backend_order():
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
    """Синтез с деградацией и кэшем.

    Основной бэкенд → резервный. Кэш на уровне сцены: повторный прогон
    с тем же текстом/голосом/языком не платит Яндексy второй раз.
    """
    order = _backend_order()
    last_err = None
    for idx, backend in enumerate(order):
        try:
            return _tts_cached(backend, text, path, timing_path, lang)
        except Exception as e:
            last_err = e
            if idx + 1 >= len(order):
                break
            print(f"TTS: {backend} не сработал ({type(e).__name__}: "
                  f"{redact(str(e))[:100]}) — переключаюсь на {order[idx + 1]}")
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
        print(f"Обрезка тишины не удалась ({redact(str(e))[:60]})")


# ---------- самопроверка (python gs_tts.py --self-test) ----------

def _self_test_silero_spec(verbose=True):
    """Локальная проверка валидации SILERO_REPO/SILERO_SHA (без сети)."""
    sha_a = "a" * 40
    sha_b = "b" * 40
    cases = [
        # (SILERO_REPO, SILERO_SHA, ожидается ошибка, ожидаемый spec)
        ("", "", False, f"{_SILERO_DEFAULT_REPO}:{_SILERO_PINNED_SHA}"),
        (_SILERO_DEFAULT_REPO, "", False,
         f"{_SILERO_DEFAULT_REPO}:{_SILERO_PINNED_SHA}"),
        (f"{_SILERO_DEFAULT_REPO}:{_SILERO_PINNED_SHA}", "", False,
         f"{_SILERO_DEFAULT_REPO}:{_SILERO_PINNED_SHA}"),
        (f"{_SILERO_DEFAULT_REPO}:{sha_a}", "", True, ""),
        (_SILERO_DEFAULT_REPO, sha_a, True, ""),
        ("owner/name", "", True, ""),
        (f"owner/name:{sha_a}", "", True, ""),
        ("owner/name", sha_a, True, ""),
        ("owner/name", "abc123", True, ""),
        (f"owner/name:{sha_a}", sha_b, True, ""),
        ("owner/name:nothex", "", True, ""),
        ("not-a-repo", sha_a, True, ""),
        ("owner/name:g" * 1, "", True, ""),
        (f"owner/name:{'g' * 40}", "", True, ""),
        (f"owner/name:{sha_a[:39]}", "", True, ""),
        ("owner/name", "", True, ""),
    ]
    failures = []
    for repo_raw, sha_raw, expect_err, expect_spec in cases:
        spec, err = _resolve_silero_load_spec(repo_raw, sha_raw)
        if bool(err) != expect_err or (not expect_err and spec != expect_spec):
            failures.append((repo_raw, sha_raw, expect_err, expect_spec, err, spec))
    if verbose:
        print(f"gs_tts silero spec self-test: "
              f"{len(cases) - len(failures)}/{len(cases)} OK")
        for f in failures:
            print(f"  FAIL: {f}")
    return not failures


if __name__ == "__main__":
    import sys
    if "--self-test" in sys.argv:
        raise SystemExit(0 if _self_test_silero_spec() else 1)
