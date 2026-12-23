# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import wave
from typing import Any

import numpy as np
from shorts_bot.infra.gs_config import (ANSWER_TEASE, DIALOGUE_PAUSE, FOLDER, SILERO_SPEAKER,
                       SILERO_SPEAKER2, SILERO_SPEAKER2_EN, SILERO_SPEAKER_EN, SLOWDOWN,
                       TEASE_PAUSE, TTS_BACKEND, TTS_FALLBACK, YA_API_KEY,
                       YANDEX_VOICE_EN, YANDEX_VOICE_EN2, YANDEX_VOICE_RU,
                       YANDEX_VOICE_RU2, _clean_env)
from shorts_bot.media.gs_utils import dialogue_lines
from shorts_bot.infra.gs_redact import redact
from shorts_bot.infra.gs_settings import get_bool, get_raw, get_str
from shorts_bot.infra.gs_cache import record_cache_hit, record_cache_miss
from shorts_bot.infra.gs_settings import get_float

# При TTS_PARALLEL>1 сцены синтезируются в нескольких потоках. Модель
# Silero и её загрузка не потокобезопасны — весь локальный синтез идёт под
# этим RLock (get_silero вызывает себя повторно внутри синтеза). Сетевой
# Yandex-путь лок не берёт и параллелится.
_SILERO_LOCK = threading.RLock()
# Запись оценки скорости речи (read-modify-write json) — под замком.
_TTS_SPEED_LOCK = threading.Lock()
# Файловый кэш TTS: один ключ (backend/lang/текст) — один синтез; разные
# сцены с разным текстом синтезируются параллельно под своими локами.
_TTS_CACHE_GUARD = threading.Lock()
_TTS_CACHE_LOCKS: dict[str, threading.RLock] = {}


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
    model = _silero_models.get(lang)
    if model is not None:
        return model
    # При TTS_PARALLEL>1 несколько сцен (потоков) могут одновременно
    # дойти до первой загрузки: лок гарантирует один torch.hub.load, а
    # остальные потоки ждут и получают уже готовую модель.
    with _SILERO_LOCK:
        model = _silero_models.get(lang)
        if model is not None:
            return model
        import torch
        # OPT: единая директория torch.hub — веса Silero (~1 ГБ) переживают
        # перезапуски процесса. Без явного set_dir torch кэширует в
        # ~/.cache/torch по умолчанию, что на CI теряется между джобами.
        try:
            torch.hub.set_dir(get_raw("TORCH_HOME") or
                              os.path.join(os.path.expanduser("~"), ".cache", "torch"))
        except Exception:
            pass
        loaded: Any = None
        last_err = None
        for attempt in range(1, 4):
            print(f"Загружаю модель Silero ({lang}) из {_SILERO_LOAD_SPEC} (попытка {attempt}/3)...")
            try:
                loaded, _ = torch.hub.load(_SILERO_LOAD_SPEC, "silero_tts", language=lang,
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
        if last_err is not None or loaded is None:
            raise RuntimeError(
                f"Silero {lang} не загрузилась после 3 попыток. Причина: {last_err}") from None
        try:
            loaded.to(torch.device("cpu"))
        except Exception:
            pass
        _silero_models[lang] = loaded
        print("Silero готова")
        return loaded


_silero_models: dict[str, Any] = {}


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
    return get_bool("TTS_CACHE", True)


def _tts_cache_dir():
    d = get_str("TTS_CACHE_DIR") or os.path.join("cache", "tts")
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


def _tts_cache_validate(wav_path, json_path):
    """Проверка согласованной пары wav+json из кэша.

    Хит принимаем только если wav читается как WAV (RIFF/WAVE-заголовок,
    ненулевые число кадров/частота/каналы), json парсится как dict с
    ключом raw, а сохранённые в _cache размер и длительность совпадают
    с фактическим файлом (защита от обрезанной записи/подмены).
    """
    try:
        if not os.path.isfile(wav_path) or not os.path.isfile(json_path):
            return False
        size = os.path.getsize(wav_path)
        if size <= 44:
            return False
        with wave.open(wav_path, "rb") as w:
            frames = w.getnframes()
            rate = w.getframerate()
            channels = w.getnchannels()
            sampwidth = w.getsampwidth()
        if frames <= 0 or rate <= 0 or channels <= 0 or sampwidth <= 0:
            return False
        dur = frames / float(rate)
        if dur <= 0:
            return False
        with open(json_path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or "raw" not in data:
            return False
        meta = data.get("_cache")
        if isinstance(meta, dict):
            if meta.get("wav_size") is not None and int(meta["wav_size"]) != size:
                return False
            if meta.get("wav_dur") is not None and abs(float(meta["wav_dur"]) - dur) > 0.05:
                return False
        return True
    except Exception:
        return False


def _tts_cache_store(cdir, cached_wav, cached_timing, path, timing_path, raw):
    """Атомарно положить пару wav+json в кэш.

    Пишем во временные файлы в том же каталоге, проверяем пару валидатором
    и только потом os.replace. При любом сбое временные файлы удаляются,
    а старые cached_wav/cached_timing не затрагиваются — битой пары
    (например, новый wav + старый json) после падения не остаётся.
    """
    tmp_wav = None
    tmp_json = None
    try:
        fd, tmp_wav = tempfile.mkstemp(prefix=".tts-", suffix=".wav.tmp", dir=cdir)
        os.close(fd)
        shutil.copyfile(path, tmp_wav)
        size = os.path.getsize(tmp_wav)
        if size <= 44:
            raise ValueError("пустой wav")
        if timing_path and os.path.exists(timing_path):
            with open(timing_path, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                data = {}
        else:
            data = {}
        if "raw" not in data:
            data["raw"] = raw if raw is not None else []
        try:
            with wave.open(tmp_wav, "rb") as w:
                rate = w.getframerate() or 1
                dur = w.getnframes() / float(rate)
        except Exception:
            dur = 0.0
        data["_cache"] = {"wav_size": size, "wav_dur": round(dur, 4), "version": 1}
        fd, tmp_json = tempfile.mkstemp(prefix=".tts-", suffix=".json.tmp", dir=cdir)
        os.close(fd)
        with open(tmp_json, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        if not _tts_cache_validate(tmp_wav, tmp_json):
            raise ValueError("запись не прошла проверку")
        os.replace(tmp_wav, cached_wav)
        tmp_wav = None
        os.replace(tmp_json, cached_timing)
        tmp_json = None
    except Exception as e:
        print(f"TTS: не удалось положить в кэш ({redact(str(e))[:80]})")
        # Если успели заменить только один файл пары — не оставляем
        # рассогласованную пару: валидатор её отвергнет, удаляем.
        try:
            if not _tts_cache_validate(cached_wav, cached_timing):
                for stale in (cached_wav, cached_timing):
                    if os.path.exists(stale):
                        os.unlink(stale)
        except OSError:
            pass
    finally:
        for t in (tmp_wav, tmp_json):
            if t:
                try:
                    os.unlink(t)
                except OSError:
                    pass


def _tts_key_lock(key):
    """Отдельный RLock на ключ кэша TTS (разные ключи не блокируют друг друга)."""
    with _TTS_CACHE_GUARD:
        lock = _TTS_CACHE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _TTS_CACHE_LOCKS[key] = lock
        return lock


def _tts_cached(backend, text, path, timing_path, lang):
    """Синтез с кэшем.

    Хит → валидируем пару (WAV-заголовок, размер, длительность, json),
    копируем wav + timing и возвращаем raw из json. Повреждённая пара
    отбрасывается и синтез выполняется заново; запись в кэш атомарная.
    Один ключ (backend/lang/текст) — один синтез: при TTS_PARALLEL>1
    одинаковые реплики в разных сценах не синтезируются дважды.
    """
    if not _tts_cache_enabled():
        return _tts_synthesize(backend, text, path, timing_path, lang)
    cdir = _tts_cache_dir()
    if not cdir:
        return _tts_synthesize(backend, text, path, timing_path, lang)
    key = _tts_cache_key(backend, lang, text)
    with _tts_key_lock(key):
        return _tts_cached_locked(backend, text, path, timing_path, lang, cdir, key)


def _tts_cached_locked(backend, text, path, timing_path, lang, cdir, key):
    cached_wav = os.path.join(cdir, f"{key}.wav")
    cached_timing = os.path.join(cdir, f"{key}.json")
    if os.path.exists(cached_wav) or os.path.exists(cached_timing):
        if _tts_cache_validate(cached_wav, cached_timing):
            try:
                shutil.copyfile(cached_wav, path)
                if timing_path:
                    shutil.copyfile(cached_timing, timing_path)
                with open(cached_timing, encoding="utf-8") as f:
                    data = json.load(f)
                print(f"TTS: кэш {backend}/{key} — синтез пропущен")
                record_cache_hit("tts")
                return data.get("raw") or []
            except Exception as e:
                print(f"TTS: кэш битый ({redact(str(e))[:60]}) — синтезирую заново")
        else:
            print(f"TTS: кэш {backend}/{key} повреждён — синтезирую заново")
            for stale in (cached_wav, cached_timing):
                try:
                    if os.path.exists(stale):
                        os.unlink(stale)
                except OSError:
                    pass
    record_cache_miss("tts")
    raw = _tts_synthesize(backend, text, path, timing_path, lang)
    _tts_cache_store(cdir, cached_wav, cached_timing, path, timing_path, raw)
    return raw


# ---------- Фактическая скорость речи (адаптивный бюджет слов) ----------
# Скорость измеряется по факту: число слов сцены / длительность полученного
# аудио. Сглаженная оценка (EMA) хранится в tts_speed.json рядом с TTS-кэшем
# (CI-кэш восстанавливает каталог TTS_CACHE_DIR между запусками), так что
# следующие прогоны считают бюджет слов = целевая длительность × скорость.
# Отдельные env: TTS_SPEED_DEFAULT (1.8), TTS_SPEED_MIN (1.4),
# TTS_SPEED_MAX (2.4), TTS_SPEED_FILE (путь к файлу оценки).

TTS_SPEED_DEFAULT = 1.8
TTS_SPEED_MIN = 1.4
TTS_SPEED_MAX = 2.4
TTS_SPEED_EMA_ALPHA = 0.3
TTS_SPEED_FILE = "tts_speed.json"
TTS_SPEED_MIN_WORDS = 3
TTS_SPEED_MIN_AUDIO_SEC = 1.0


def _tts_speed_bounds():
    lo = get_float("TTS_SPEED_MIN", TTS_SPEED_MIN)
    hi = get_float("TTS_SPEED_MAX", TTS_SPEED_MAX)
    if hi < lo:
        lo, hi = hi, lo
    return lo, hi


def _clamp_tts_speed(value):
    lo, hi = _tts_speed_bounds()
    try:
        value = float(value)
    except (TypeError, ValueError):
        return get_float("TTS_SPEED_DEFAULT", TTS_SPEED_DEFAULT)
    if not (value > 0) or value != value:
        return get_float("TTS_SPEED_DEFAULT", TTS_SPEED_DEFAULT)
    return max(lo, min(hi, value))


def _tts_speed_path(create=False):
    override = get_str("TTS_SPEED_FILE")
    if override:
        if create:
            d = os.path.dirname(override)
            if d:
                try:
                    os.makedirs(d, exist_ok=True)
                except OSError:
                    return None
        return override
    cdir = get_str("TTS_CACHE_DIR") or os.path.join("cache", "tts")
    if create:
        try:
            os.makedirs(cdir, exist_ok=True)
        except OSError:
            return None
    return os.path.join(cdir, TTS_SPEED_FILE)


def _read_tts_speed_data(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("langs"), dict):
            return data
    except Exception:
        pass
    return {"version": 1, "langs": {}}


def tts_words_per_sec(lang="ru"):
    """Сглаженная скорость TTS (слов/с); дефолт, если замеров ещё нет."""
    default = get_float("TTS_SPEED_DEFAULT", TTS_SPEED_DEFAULT)
    path = _tts_speed_path()
    if not path or not os.path.exists(path):
        return default
    data = _read_tts_speed_data(path)
    entry = data["langs"].get(lang) or {}
    wps = entry.get("words_per_sec") if isinstance(entry, dict) else None
    if wps is None:
        return default
    return _clamp_tts_speed(wps)


def record_tts_speed(words, audio_sec, lang="ru"):
    """Обновить сглаженную оценку скорости по факту озвучки.

    words — слов в озвученном тексте, audio_sec — длительность аудио (с).
    Слишком короткие/пустые замеры игнорируются (возврат None).
    Read-modify-write файла скорости идёт под _TTS_SPEED_LOCK, чтобы
    параллельные вызовы не затирали samples/words_per_sec друг друга.
    """
    try:
        words = float(words)
        audio_sec = float(audio_sec)
    except (TypeError, ValueError):
        return None
    if words < TTS_SPEED_MIN_WORDS or audio_sec < TTS_SPEED_MIN_AUDIO_SEC:
        return None
    sample = _clamp_tts_speed(words / audio_sec)
    with _TTS_SPEED_LOCK:
        return _record_tts_speed_locked(sample, lang)


def _record_tts_speed_locked(sample, lang):
    path = _tts_speed_path(create=True)
    if not path:
        return None
    data = _read_tts_speed_data(path) if os.path.exists(path) else {"version": 1, "langs": {}}
    entry = data["langs"].get(lang)
    if not isinstance(entry, dict):
        entry = {}
    prev = entry.get("words_per_sec")
    try:
        samples = int(entry.get("samples") or 0)
    except (TypeError, ValueError):
        samples = 0
    if prev is None:
        new = sample
    else:
        pv = _clamp_tts_speed(prev)
        new = (1.0 - TTS_SPEED_EMA_ALPHA) * pv + TTS_SPEED_EMA_ALPHA * sample
    new = round(_clamp_tts_speed(new), 4)
    data.setdefault("langs", {})[lang] = {
        "words_per_sec": new,
        "samples": samples + 1,
        "updated_at": int(time.time()),
    }
    data["version"] = 1
    try:
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".tts_speed.", suffix=".tmp", dir=d or ".")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except Exception as e:
        print(f"TTS: не удалось сохранить скорость речи ({redact(str(e))[:60]})")
    return new


# ---------- Silero (fallback) ----------

def _tts_silero(text, path, timing_path=None, lang="ru"):
    # Модель Silero и её внутреннее состояние не потокобезопасны: при
    # TTS_PARALLEL>1 локальный синтез сериализуется под _SILERO_LOCK.
    # Yandex-путь лок не берёт и идёт параллельно.
    with _SILERO_LOCK:
        return _tts_silero_locked(text, path, timing_path, lang)


def _tts_silero_locked(text, path, timing_path=None, lang="ru"):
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
    assert audio is not None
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
    results: list[Any] = [None] * len(lines)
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
