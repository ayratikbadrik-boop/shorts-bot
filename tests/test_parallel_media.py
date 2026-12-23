# -*- coding: utf-8 -*-
"""Параллельная генерация медиа: IMAGES_PARALLEL и TTS_PARALLEL.

Только моки: сеть, реальные генерации, ffmpeg и torch не используются.
Проверяются:
  A. Флаги IMAGES_PARALLEL/TTS_PARALLEL: дефолт 1, невалидные → 1,
     >4 → 4, последовательный режим не создаёт ThreadPoolExecutor.
  B. Последовательные изображения: прежние аргументы _prepare_image,
     CTA-reuse, items_ru, учёт кэша по probe, дедлайн сброшен.
  C. Параллельные изображения: реальная параллельность (Barrier/Event),
     лимит воркеров и max_workers, порядок items_ru, форма аргументов,
     дедлайн в воркерах, проброс ошибок (в т.ч. минимальный индекс),
     StageTimeout до старта, исчерпание бюджета, CTA-reuse после пула,
     учёт кэша только в главном потоке.
  D. Последовательный TTS: порядок и аргументы _tts.tts, record_tts_speed
     один раз, пустое аудио, превышение MAX_TOTAL_SEC.
  E. Параллельный TTS: реальная параллельность, порядок durs, record один
     раз из главного потока, ошибка сцены без record, лимит воркеров,
     проверка MAX_TOTAL_SEC после пула, мусорный флаг.
  F. Потокобезопасность: gs_cache, gs_tts (get_silero, _tts_silero,
     record_tts_speed, _tts_cached), gs_hf_image, gs_clips._prepare_image.
"""
import io
import json
import os
import re
import sys
import threading
import time
import types
import wave
from concurrent.futures import ThreadPoolExecutor as RealTPE

import numpy as np
import pytest
from PIL import Image

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tests._stubs import install_moviepy_stub  # noqa: E402

install_moviepy_stub()

from shorts_bot import pipeline as generate_short  # noqa: E402
from shorts_bot.media import gs_api  # noqa: E402
from shorts_bot.media import gs_clips  # noqa: E402
from shorts_bot.infra import gs_cache  # noqa: E402
from shorts_bot.infra import gs_stage_policy as stage_policy  # noqa: E402
from shorts_bot.content import gs_tts  # noqa: E402
from shorts_bot.hf import gs_hf_image  # noqa: E402


# ──────────────────────────── общие хелперы ────────────────────────────

class _Clock:
    """Управляемые часы: time.time() возвращает clock.now."""

    def __init__(self, now):
        self.now = float(now)

    def time(self):
        return self.now

    def sleep(self, _sec):
        return None


def _fake_time(clock):
    return types.SimpleNamespace(time=clock.time, sleep=clock.sleep)


def _png_bytes(size=(64, 64), color=(10, 20, 30)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def _write_wav(path, seconds=0.1, rate=8000):
    n = int(seconds * rate)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * n)


def _state(tmp_path, scenes, **kw):
    base = dict(topic="Тема", run_id="run", scenes=list(scenes),
                tmp_ru=str(tmp_path), master="m", style="s",
                t_pipeline=1000.0, budget_sec=120)
    base.update(kw)
    return generate_short._RunState(**base)


def _scenes(n, cta=False):
    arr = [{"text": f"сцена {i}", "prompt": f"p{i}"} for i in range(n)]
    if cta:
        arr[-1] = {"text": "подписывайся на канал", "prompt": f"p{n - 1}"}
    return arr


def _cta_scenes(n):
    """n обычных сцен + последняя CTA-сцена (подписывайся…)."""
    arr = _scenes(n)
    arr.append({"text": "подписывайся на канал", "prompt": "cta"})
    return arr


def _alive_threads(prefix):
    return [t for t in threading.enumerate()
            if t.is_alive() and t.name.startswith(prefix)]


def _max_workers_of(created):
    if "max_workers" in created["kwargs"]:
        return created["kwargs"]["max_workers"]
    args = created["args"]
    return args[0] if args else None


class _BoomExecutor:
    """Любая попытка создать пул в последовательном режиме — провал теста."""

    def __init__(self, *a, **k):
        raise AssertionError(
            "ThreadPoolExecutor не должен создаваться в последовательном режиме")


class _RecordingExecutor(RealTPE):
    def __init__(self, *a, **k):
        self.created = _RECORDING["created"]
        self.created["args"] = a
        self.created["kwargs"] = k
        super().__init__(*a, **k)


_RECORDING = {"created": {}}


def _patch_recording_executor(monkeypatch):
    _RECORDING["created"] = {}
    monkeypatch.setattr(generate_short, "ThreadPoolExecutor",
                        _RecordingExecutor)
    return _RECORDING["created"]


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    """Чистое окружение и глобальное состояние до и после каждого теста."""
    monkeypatch.delenv("IMAGES_PARALLEL", raising=False)
    monkeypatch.delenv("TTS_PARALLEL", raising=False)
    # Часы pipeline по умолчанию: t_pipeline=1000.0 => _pipeline_left(st)=120 с.
    monkeypatch.setattr(generate_short, "time", _fake_time(_Clock(1000.0)))
    gs_api.set_pipeline_deadline(None)
    gs_cache.reset_cache_stats()
    gs_hf_image.reset_hf_image_state()
    yield
    gs_api.set_pipeline_deadline(None)
    gs_cache.reset_cache_stats()
    gs_hf_image.reset_hf_image_state()


# ═══════════════════════════════════════════════════════════════════════
# A. Флаги окружения
# ═══════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("raw,expected", [
    (None, 1), ("", 1), ("1", 1), ("0", 1), ("-3", 1), ("abc", 1),
    ("off", 1), ("2", 2), ("3", 3), ("4", 4), ("5", 4), ("100", 4),
])
def test_images_parallel_flag(monkeypatch, raw, expected):
    if raw is not None:
        monkeypatch.setenv("IMAGES_PARALLEL", raw)
    assert generate_short._images_parallel() == expected


@pytest.mark.parametrize("raw,expected", [
    (None, 1), ("", 1), ("1", 1), ("0", 1), ("-3", 1), ("abc", 1),
    ("off", 1), ("2", 2), ("3", 3), ("4", 4), ("5", 4), ("100", 4),
])
def test_tts_parallel_flag(monkeypatch, raw, expected):
    if raw is not None:
        monkeypatch.setenv("TTS_PARALLEL", raw)
    assert generate_short._tts_parallel() == expected


# ═══════════════════════════════════════════════════════════════════════
# B. Изображения: последовательный режим
# ═══════════════════════════════════════════════════════════════════════

_SEQ_FLAGS = [None, "", "1", "0", "-3", "abc", "off"]


@pytest.mark.parametrize("raw", _SEQ_FLAGS)
def test_images_sequential_never_creates_pool(monkeypatch, tmp_path, raw):
    if raw is not None:
        monkeypatch.setenv("IMAGES_PARALLEL", raw)
    scenes = _scenes(2)
    st = _state(tmp_path, scenes)
    monkeypatch.setattr(generate_short, "ThreadPoolExecutor", _BoomExecutor)
    calls = []

    def prep(scene, i, tmp, style, master, reuse, **kwargs):
        calls.append((i, threading.current_thread() is threading.main_thread()))
        return os.path.join(tmp, f"img{i}.png")

    monkeypatch.setattr(generate_short, "_prepare_image", prep)
    generate_short._stage_images(st)
    assert calls == [(0, True), (1, True)]
    assert [img for img, _ in st.items_ru] == [
        os.path.join(str(tmp_path), "img0.png"),
        os.path.join(str(tmp_path), "img1.png"),
    ]
    assert [p for _, p in st.items_ru] == ["p0, m, s", "p1, m, s"]
    assert gs_api.get_pipeline_deadline() is None


def test_images_single_scene_parallel_flag_no_pool(monkeypatch, tmp_path):
    """IMAGES_PARALLEL>1, но сцен одна — прежний путь без пула."""
    monkeypatch.setenv("IMAGES_PARALLEL", "4")
    st = _state(tmp_path, _scenes(1))
    monkeypatch.setattr(generate_short, "ThreadPoolExecutor", _BoomExecutor)
    seen = []

    def prep(scene, i, tmp, style, master, reuse, **kwargs):
        seen.append((i, threading.current_thread() is threading.main_thread()))
        return "img0.png"

    monkeypatch.setattr(generate_short, "_prepare_image", prep)
    generate_short._stage_images(st)
    assert seen == [(0, True)]
    assert st.items_ru == [("img0.png", "p0, m, s")]


def test_images_sequential_call_shape_cta_reuse_and_cache_stats(
        monkeypatch, tmp_path):
    scenes = _cta_scenes(2)  # p0, p1, cta
    assert generate_short._is_cta(scenes[-1])
    st = _state(tmp_path, scenes, master="master", style="style")
    calls = []
    probes = []

    def prep(scene, i, tmp, style, master, reuse, **kwargs):
        calls.append(dict(scene=scene, i=i, tmp=tmp, style=style,
                          master=master, reuse=reuse, kwargs=dict(kwargs),
                          thread=threading.current_thread(),
                          main=threading.current_thread() is threading.main_thread(),
                          global_deadline=gs_api.get_pipeline_deadline()))
        return os.path.join(tmp, f"img{i}.png")

    probe_results = [True, False, None]

    def fake_probe(scene, i, st_, reuse):
        probes.append((i, reuse, threading.current_thread() is threading.main_thread()))
        return probe_results[i]

    monkeypatch.setattr(generate_short, "_prepare_image", prep)
    monkeypatch.setattr(generate_short, "_probe_image_cache", fake_probe)
    hits, misses = [], []
    orig_hit, orig_miss = gs_cache.record_cache_hit, gs_cache.record_cache_miss
    monkeypatch.setattr(gs_cache, "record_cache_hit",
                        lambda kind: (hits.append((kind, threading.current_thread() is threading.main_thread())), orig_hit(kind)))
    monkeypatch.setattr(gs_cache, "record_cache_miss",
                        lambda kind: (misses.append((kind, threading.current_thread() is threading.main_thread())), orig_miss(kind)))
    generate_short._stage_images(st)

    assert [c["i"] for c in calls] == [0, 1, 2]
    assert [c["scene"] for c in calls] == scenes
    assert all(c["main"] for c in calls)
    assert [c["tmp"] for c in calls] == [str(tmp_path)] * 3
    assert [c["style"] for c in calls] == ["style"] * 3
    assert [c["master"] for c in calls] == ["master"] * 3
    assert [c["reuse"] for c in calls] == [
        None, None, os.path.join(str(tmp_path), "img1.png")]
    assert all(c["kwargs"] == {"deadline_ts": 1120.0} for c in calls)
    assert all(c["global_deadline"] == 1120.0 for c in calls)
    assert probes == [(0, None, True), (1, None, True),
                      (2, os.path.join(str(tmp_path), "img1.png"), True)]
    assert hits == [("images", True)]
    assert misses == [("images", True)]
    assert gs_cache.get_cache_stats()["images"] == {"hits": 1, "misses": 1}
    assert st.items_ru == [
        (os.path.join(str(tmp_path), "img0.png"), "p0, master, style"),
        (os.path.join(str(tmp_path), "img1.png"), "p1, master, style"),
        (os.path.join(str(tmp_path), "img2.png"), "cta, master, style"),
    ]
    assert gs_api.get_pipeline_deadline() is None


def test_images_sequential_function_without_deadline_kwarg(
        monkeypatch, tmp_path):
    """Реальная _prepare_image без deadline_ts вызывается с 6 позиционными."""
    scenes = _scenes(2)
    st = _state(tmp_path, scenes)
    monkeypatch.setattr(generate_short, "ThreadPoolExecutor", _BoomExecutor)
    seen = []

    def prep(scene, i, tmp, style, master, reuse):
        seen.append((scene, i, tmp, style, master, reuse,
                     gs_api.get_pipeline_deadline(),
                     threading.current_thread() is threading.main_thread()))
        return f"img{i}.png"

    monkeypatch.setattr(generate_short, "_prepare_image", prep)
    generate_short._stage_images(st)
    assert seen == [
        (scenes[0], 0, str(tmp_path), "s", "m", None, 1120.0, True),
        (scenes[1], 1, str(tmp_path), "s", "m", None, 1120.0, True),
    ]
    assert [p for _, p in st.items_ru] == ["p0, m, s", "p1, m, s"]


def test_images_sequential_budget_exhausted_stops_loop(monkeypatch, tmp_path):
    clock = _Clock(1000.0)
    monkeypatch.setattr(generate_short, "time", _fake_time(clock))
    st = _state(tmp_path, _scenes(4))
    called = []

    def prep(scene, i, tmp, style, master, reuse, **kwargs):
        called.append(i)
        clock.now = 1120.0 - 4.0  # остаток 4 < _MIN_PIPELINE_LEFT (5)
        return f"img{i}.png"

    monkeypatch.setattr(generate_short, "_prepare_image", prep)
    generate_short._stage_images(st)
    assert called == [0]
    assert st.items_ru == [("img0.png", "p0, m, s")]
    assert gs_api.get_pipeline_deadline() is None


# ═══════════════════════════════════════════════════════════════════════
# C. Изображения: параллельный режим
# ═══════════════════════════════════════════════════════════════════════

def test_images_parallel_real_parallelism_barrier(monkeypatch, tmp_path):
    monkeypatch.setenv("IMAGES_PARALLEL", "2")
    scenes = _scenes(2)
    st = _state(tmp_path, scenes)
    bar = threading.Barrier(2, timeout=3)
    names = []
    lock = threading.Lock()

    def prep(scene, i, tmp, style, master, reuse, **kwargs):
        with lock:
            names.append(threading.current_thread().name)
        bar.wait()  # без настоящей параллельности — BrokenBarrierError
        return os.path.join(tmp, f"img{i}.png")

    monkeypatch.setattr(generate_short, "_prepare_image", prep)
    generate_short._stage_images(st)
    assert len(names) == 2
    assert all(n.startswith("images") for n in names)
    assert st.items_ru == [
        (os.path.join(str(tmp_path), "img0.png"), "p0, m, s"),
        (os.path.join(str(tmp_path), "img1.png"), "p1, m, s"),
    ]
    assert gs_api.get_pipeline_deadline() is None
    assert _alive_threads("images") == []


@pytest.mark.parametrize("workers,scenes_n", [("2", 4), ("3", 5), ("4", 6)])
def test_images_parallel_worker_limit_and_pool_params(
        monkeypatch, tmp_path, workers, scenes_n):
    monkeypatch.setenv("IMAGES_PARALLEL", workers)
    st = _state(tmp_path, _scenes(scenes_n))
    w = int(workers)
    lock = threading.Lock()
    stats = {"active": 0, "max_active": 0}
    bar = threading.Barrier(w, timeout=3)
    entered = []

    def prep(scene, i, tmp, style, master, reuse, **kwargs):
        with lock:
            stats["active"] += 1
            stats["max_active"] = max(stats["max_active"], stats["active"])
            entered.append(i)
            first_wave = len(entered) <= w
        try:
            if first_wave:
                # барьер держит всю первую волну: она обязана бежать вместе
                bar.wait()
            return f"img{i}.png"
        finally:
            with lock:
                stats["active"] -= 1

    created = _patch_recording_executor(monkeypatch)
    monkeypatch.setattr(generate_short, "_prepare_image", prep)
    generate_short._stage_images(st)
    assert stats["max_active"] == w
    assert stats["active"] == 0
    assert created, "ThreadPoolExecutor должен создаваться"
    assert _max_workers_of(created) == w
    assert created["kwargs"].get("thread_name_prefix") == "images"
    assert [img for img, _ in st.items_ru] == [
        f"img{i}.png" for i in range(scenes_n)]


def test_images_parallel_results_keep_scene_order(monkeypatch, tmp_path):
    monkeypatch.setenv("IMAGES_PARALLEL", "3")
    st = _state(tmp_path, _scenes(3))
    done_last = threading.Event()
    finished = []
    lock = threading.Lock()

    def prep(scene, i, tmp, style, master, reuse, **kwargs):
        if i == 0:
            # сцена 0 завершается позже всех остальных
            assert done_last.wait(timeout=3), "сцена 2 так и не завершилась"
        if i == 2:
            done_last.set()
        with lock:
            finished.append(i)
        return f"img{i}.png"

    monkeypatch.setattr(generate_short, "_prepare_image", prep)
    generate_short._stage_images(st)
    assert finished.index(0) > finished.index(2), finished
    assert st.items_ru == [
        ("img0.png", "p0, m, s"),
        ("img1.png", "p1, m, s"),
        ("img2.png", "p2, m, s"),
    ]


@pytest.mark.parametrize("workers,scenes_n", [("2", 2), ("3", 3), ("4", 4)])
def test_images_parallel_call_shape_and_deadline(
        monkeypatch, tmp_path, workers, scenes_n):
    monkeypatch.setenv("IMAGES_PARALLEL", workers)
    scenes = _scenes(scenes_n)
    st = _state(tmp_path, scenes, master="master", style="style")
    calls = []
    lock = threading.Lock()

    def prep(scene, i, tmp, style, master, reuse, **kwargs):
        with lock:
            calls.append(dict(scene=scene, i=i, tmp=tmp, style=style,
                              master=master, reuse=reuse, kwargs=dict(kwargs),
                              main=threading.current_thread() is threading.main_thread(),
                              global_deadline=gs_api.get_pipeline_deadline()))
        return f"img{i}.png"

    monkeypatch.setattr(generate_short, "_prepare_image", prep)
    generate_short._stage_images(st)
    assert len(calls) == scenes_n
    for c in calls:
        i = c["i"]
        assert c["scene"] is scenes[i]
        assert c["tmp"] == str(tmp_path)
        assert c["style"] == "style"
        assert c["master"] == "master"
        assert c["reuse"] is None
        assert c["kwargs"] == {"deadline_ts": 1120.0}
        assert c["main"] is False
        assert c["global_deadline"] == 1120.0
    assert gs_api.get_pipeline_deadline() is None


def test_images_parallel_function_without_deadline_kwarg(
        monkeypatch, tmp_path):
    monkeypatch.setenv("IMAGES_PARALLEL", "2")
    scenes = _scenes(2)
    st = _state(tmp_path, scenes)
    seen = []
    lock = threading.Lock()

    def prep(scene, i, tmp, style, master, reuse):
        with lock:
            seen.append((i, scene, tmp, style, master, reuse,
                         gs_api.get_pipeline_deadline()))
        return f"img{i}.png"

    monkeypatch.setattr(generate_short, "_prepare_image", prep)
    generate_short._stage_images(st)
    assert sorted(seen, key=lambda x: x[0]) == [
        (0, scenes[0], str(tmp_path), "s", "m", None, 1120.0),
        (1, scenes[1], str(tmp_path), "s", "m", None, 1120.0),
    ]


def test_images_parallel_worker_error_propagates_same_object(
        monkeypatch, tmp_path):
    monkeypatch.setenv("IMAGES_PARALLEL", "2")
    st = _state(tmp_path, _scenes(3))
    boom = RuntimeError("бум в сцене 1")
    names = []
    calls = []
    lock = threading.Lock()
    failed1 = threading.Event()

    def prep(scene, i, tmp, style, master, reuse, **kwargs):
        with lock:
            names.append(threading.current_thread().name)
            calls.append(i)
        if i == 1:
            failed1.set()
            raise boom
        # сцена 0 дорабатывает после ошибки сцены 1 и завершается заведомо
        # позже неё, чтобы главный поток успел увидеть ошибку
        assert failed1.wait(timeout=3), "сцена 1 не упала"
        time.sleep(0.05)
        return f"img{i}.png"

    monkeypatch.setattr(generate_short, "_prepare_image", prep)
    with pytest.raises(RuntimeError) as ei:
        generate_short._stage_images(st)
    assert ei.value is boom
    assert str(ei.value) == "бум в сцене 1"
    assert names and all(n.startswith("images") for n in names)
    assert _alive_threads("images") == []
    assert gs_api.get_pipeline_deadline() is None
    # стадия не заполняет items_ru при ошибке воркера
    assert st.items_ru == []
    # после ошибки сцены 1 новая сцена 2 не запускалась
    assert sorted(calls) == [0, 1]


def test_images_parallel_multiple_errors_pick_min_index(
        monkeypatch, tmp_path):
    monkeypatch.setenv("IMAGES_PARALLEL", "2")
    st = _state(tmp_path, _scenes(2))
    err0 = RuntimeError("упала сцена 0")
    err1 = RuntimeError("упала сцена 1")
    failed1 = threading.Event()

    def prep(scene, i, tmp, style, master, reuse, **kwargs):
        if i == 1:
            failed1.set()
            raise err1
        assert failed1.wait(timeout=3)
        raise err0

    monkeypatch.setattr(generate_short, "_prepare_image", prep)
    with pytest.raises(RuntimeError) as ei:
        generate_short._stage_images(st)
    assert ei.value is err0
    assert _alive_threads("images") == []
    assert gs_api.get_pipeline_deadline() is None


def test_images_worker_stage_timeout_before_prepare(monkeypatch, tmp_path):
    """Воркер _images_prepare_one первым шагом проверяет StageTimeout."""
    clock = _Clock(1000.0)
    monkeypatch.setattr(generate_short, "time", _fake_time(clock))
    st = _state(tmp_path, _scenes(1))
    st.stage_deadline_ts = 999.0  # уже истёк
    called = []
    monkeypatch.setattr(generate_short, "_prepare_image",
                        lambda *a, **k: called.append((a, k)) or "img0.png")
    with pytest.raises(stage_policy.StageTimeout):
        generate_short._images_prepare_one(0, st.scenes[0], st, 1120.0)
    assert called == []


def test_images_parallel_stage_timeout_expired_before_start(
        monkeypatch, tmp_path):
    monkeypatch.setenv("IMAGES_PARALLEL", "2")
    clock = _Clock(1000.0)
    monkeypatch.setattr(generate_short, "time", _fake_time(clock))
    st = _state(tmp_path, _scenes(3))
    st.stage_deadline_ts = 999.0
    called = []
    monkeypatch.setattr(generate_short, "_prepare_image",
                        lambda *a, **k: called.append((a, k)) or "img0.png")
    with pytest.raises(stage_policy.StageTimeout):
        generate_short._stage_images(st)
    assert called == []
    assert st.items_ru == []
    assert gs_api.get_pipeline_deadline() is None
    assert _alive_threads("images") == []


def test_images_parallel_budget_exhausted_mid_run(monkeypatch, tmp_path):
    monkeypatch.setenv("IMAGES_PARALLEL", "2")
    clock = _Clock(1000.0)
    monkeypatch.setattr(generate_short, "time", _fake_time(clock))
    st = _state(tmp_path, _scenes(4))  # deadline = 1120
    lock = threading.Lock()
    called = []
    # обе первые сцены обязаны быть запущены до сдвига часов, иначе гонка:
    # быстрый воркер 0 сдвинет время раньше, чем главный подаст сцену 1.
    bar = threading.Barrier(2, timeout=3)

    def prep(scene, i, tmp, style, master, reuse, **kwargs):
        with lock:
            called.append(i)
        bar.wait()
        with lock:
            clock.now = 1120.0 - 4.0  # остаток 4 < _MIN_PIPELINE_LEFT (5)
        return f"img{i}.png"

    monkeypatch.setattr(generate_short, "_prepare_image", prep)
    generate_short._stage_images(st)
    assert sorted(called) == [0, 1], "сцены 2,3 не должны запускаться"
    assert st.items_ru == [
        ("img0.png", "p0, m, s"),
        ("img1.png", "p1, m, s"),
    ]
    assert gs_api.get_pipeline_deadline() is None
    assert _alive_threads("images") == []


def test_images_parallel_budget_exhausted_before_start(monkeypatch, tmp_path):
    monkeypatch.setenv("IMAGES_PARALLEL", "3")
    clock = _Clock(5000.0)
    monkeypatch.setattr(generate_short, "time", _fake_time(clock))
    st = _state(tmp_path, _scenes(3))
    called = []
    monkeypatch.setattr(generate_short, "_prepare_image",
                        lambda *a, **k: called.append((a, k)) or "img0.png")
    generate_short._stage_images(st)
    assert called == []
    assert st.items_ru == []
    assert gs_api.get_pipeline_deadline() is None
    assert _alive_threads("images") == []


def test_images_parallel_skipped_earlier_scene_drops_later_result(
        monkeypatch, tmp_path):
    """Сцена 0 пропущена по бюджету, сцена 1 успела завершиться.

    items_ru обязан остаться префиксом сцен: результат сцены с большим
    индексом отбрасывается, дыр в items_ru нет.
    """
    monkeypatch.setenv("IMAGES_PARALLEL", "2")
    st = _state(tmp_path, _scenes(2))
    calls = []
    lock = threading.Lock()

    def fake_prepare(i, s, state, deadline, reuse=None):
        with lock:
            calls.append(i)
        if i == 0:
            return None  # бюджет исчерпан к началу воркера сцены 0
        return i, f"img{i}.png", f"p{i}, m, s", None

    monkeypatch.setattr(generate_short, "_images_prepare_one", fake_prepare)
    generate_short._stage_images(st)
    assert sorted(calls) == [0, 1]
    assert st.items_ru == []
    assert gs_api.get_pipeline_deadline() is None
    assert _alive_threads("images") == []


def test_images_parallel_cta_reuse_after_pool_in_main_thread(
        monkeypatch, tmp_path):
    monkeypatch.setenv("IMAGES_PARALLEL", "3")
    scenes = _cta_scenes(2)  # p0, p1, cta
    assert generate_short._is_cta(scenes[-1])
    st = _state(tmp_path, scenes)
    lock = threading.Lock()
    active = set()
    info = {}
    cta_entered = threading.Event()

    def prep(scene, i, tmp, style, master, reuse, **kwargs):
        with lock:
            active.add(i)
        try:
            if i == 2:
                cta_entered.set()
                info["cta_main"] = threading.current_thread() is threading.main_thread()
                info["cta_reuse"] = reuse
                info["cta_prev_exists"] = bool(reuse) and os.path.exists(reuse)
                info["cta_overlap"] = sorted(active - {2})
            elif i == 1:
                # корректная реализация: CTA в пул не попадает, сцена 1
                # дождётся таймаута и завершится; ошибочная — CTA войдёт
                # параллельно и увидит active = {0, 1}.
                cta_entered.wait(timeout=0.2)
            out = os.path.join(tmp, f"img{i}.png")
            with open(out, "wb") as f:
                f.write(_png_bytes())
            return out
        finally:
            with lock:
                active.discard(i)

    monkeypatch.setattr(generate_short, "_prepare_image", prep)
    generate_short._stage_images(st)
    assert info["cta_main"] is True
    assert info["cta_reuse"] == os.path.join(str(tmp_path), "img1.png")
    assert info["cta_prev_exists"] is True
    assert info["cta_overlap"] == []
    assert [img for img, _ in st.items_ru] == [
        os.path.join(str(tmp_path), f"img{i}.png") for i in range(3)]
    assert [p for _, p in st.items_ru] == [
        "p0, m, s", "p1, m, s", "cta, m, s"]
    assert gs_api.get_pipeline_deadline() is None
    assert _alive_threads("images") == []


def test_images_parallel_cta_not_called_when_previous_fails(
        monkeypatch, tmp_path):
    monkeypatch.setenv("IMAGES_PARALLEL", "2")
    scenes = _cta_scenes(2)
    assert generate_short._is_cta(scenes[-1])
    st = _state(tmp_path, scenes)
    called = []
    lock = threading.Lock()
    boom = RuntimeError("сцена 1 упала")

    def prep(scene, i, tmp, style, master, reuse, **kwargs):
        with lock:
            called.append(i)
        if i == 1:
            raise boom
        out = os.path.join(tmp, f"img{i}.png")
        with open(out, "wb") as f:
            f.write(_png_bytes())
        return out

    monkeypatch.setattr(generate_short, "_prepare_image", prep)
    with pytest.raises(RuntimeError) as ei:
        generate_short._stage_images(st)
    assert ei.value is boom
    assert 2 not in called, "CTA не должна вызываться после ошибки предыдущей сцены"
    assert _alive_threads("images") == []
    assert gs_api.get_pipeline_deadline() is None


def test_images_parallel_cache_stats_only_main_thread(monkeypatch, tmp_path):
    monkeypatch.setenv("IMAGES_PARALLEL", "2")
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    monkeypatch.setattr(gs_clips, "IMAGE_CACHE_DIR", str(cache_dir))
    scenes = [
        {"text": "a", "prompt": "кот"},
        {"text": "b", "prompt": "пёс"},
        {"text": "c", "prompt": "лес"},
    ]
    st = _state(tmp_path, scenes)
    master_s = gs_clips._sanitize_prompt(st.master)
    for idx in (0, 2):  # две сцены попадают в кэш, одна — мимо
        prompt_s = gs_clips._sanitize_prompt(scenes[idx]["prompt"])
        key = gs_cache.image_cache_key(prompt_s, master_s, st.style)
        (cache_dir / f"{key}.png").write_bytes(_png_bytes())

    def prep(scene, i, tmp, style, master, reuse, **kwargs):
        return f"img{i}.png"

    monkeypatch.setattr(generate_short, "_prepare_image", prep)
    calls = []
    orig_hit, orig_miss = gs_cache.record_cache_hit, gs_cache.record_cache_miss

    def hit(kind):
        calls.append(("hit", kind, threading.current_thread() is threading.main_thread()))
        return orig_hit(kind)

    def miss(kind):
        calls.append(("miss", kind, threading.current_thread() is threading.main_thread()))
        return orig_miss(kind)

    monkeypatch.setattr(gs_cache, "record_cache_hit", hit)
    monkeypatch.setattr(gs_cache, "record_cache_miss", miss)
    generate_short._stage_images(st)
    stats = gs_cache.get_cache_stats()
    assert stats["images"] == {"hits": 2, "misses": 1}
    assert [c[0] for c in calls].count("hit") == 2
    assert [c[0] for c in calls].count("miss") == 1
    assert all(c[1] == "images" for c in calls)
    assert all(c[2] is True for c in calls), "record_cache_* — только главный поток"
    assert [img for img, _ in st.items_ru] == ["img0.png", "img1.png", "img2.png"]


# ═══════════════════════════════════════════════════════════════════════
# D. TTS: последовательный режим
# ═══════════════════════════════════════════════════════════════════════

def _patch_tts_simple(monkeypatch, durations_by_index=None, on_tts=None):
    """Моки TTS-модуля без сети. durations_by_index: {i: raw_dur} или число."""
    calls = []
    conv = []
    trim = []
    rec = []
    lock = threading.Lock()

    def fake_tts(text, path, timing_path=None, lang="ru"):
        with lock:
            calls.append((text, path, timing_path, lang,
                          threading.current_thread().name,
                          threading.current_thread() is threading.main_thread()))
        if on_tts is not None:
            # вне lock: иначе Barrier в on_tts не даст второму потоку войти
            on_tts(text, path)

    def fake_conv(p):
        with lock:
            conv.append(p)
        return p

    def fake_trim(p):
        with lock:
            trim.append(p)

    def fake_dur(p):
        idx = int(os.path.basename(p)[2:-4])
        if isinstance(durations_by_index, dict):
            return durations_by_index.get(idx, 0.0)
        if durations_by_index is None:
            return 5.0
        return durations_by_index

    def fake_record(words, audio_sec, lang="ru"):
        with lock:
            rec.append((words, audio_sec, lang,
                        threading.current_thread() is threading.main_thread()))
        return 1.8

    monkeypatch.setattr(gs_tts, "tts", fake_tts)
    monkeypatch.setattr(gs_tts, "mp3_to_wav", fake_conv)
    monkeypatch.setattr(gs_tts, "trim_wav_edges", fake_trim)
    monkeypatch.setattr(gs_tts, "_wav_duration", fake_dur)
    monkeypatch.setattr(gs_tts, "record_tts_speed", fake_record)
    monkeypatch.setattr(generate_short, "base_timeline_seconds", lambda d: sum(d))
    monkeypatch.setattr(generate_short, "MAX_TOTAL_SEC", 58.0)
    return dict(calls=calls, conv=conv, trim=trim, rec=rec)


def _expected_dur(raw):
    return max(gs_clips.MIN_SCENE_DUR, raw + gs_clips.SCENE_TAIL_SEC)


@pytest.mark.parametrize("raw", _SEQ_FLAGS)
def test_tts_sequential_flags_order_args_and_no_pool(
        monkeypatch, tmp_path, raw):
    if raw is not None:
        monkeypatch.setenv("TTS_PARALLEL", raw)
    st = _state(tmp_path, [{"text": " раз два три "}, {"text": "четыре пять"}])
    monkeypatch.setattr(generate_short, "ThreadPoolExecutor", _BoomExecutor)
    m = _patch_tts_simple(monkeypatch, durations_by_index=None)  # 5.0 на сцену
    durs = generate_short._stage_tts(st)
    tmp = str(tmp_path)
    assert [c[:4] for c in m["calls"]] == [
        ("раз два три", os.path.join(tmp, "vo1.wav"),
         os.path.join(tmp, "cap_t1.json"), "ru"),
        ("четыре пять", os.path.join(tmp, "vo2.wav"),
         os.path.join(tmp, "cap_t2.json"), "ru"),
    ]
    assert all(c[5] is True for c in m["calls"]), "последовательно — в главном потоке"
    assert m["conv"] == [os.path.join(tmp, "vo1.wav"), os.path.join(tmp, "vo2.wav")]
    assert m["trim"] == [os.path.join(tmp, "vo1.wav"), os.path.join(tmp, "vo2.wav")]
    assert m["rec"] == [(5, 10.0, "ru", True)]
    assert durs == [_expected_dur(5.0), _expected_dur(5.0)]


def test_tts_single_scene_parallel_flag_no_pool(monkeypatch, tmp_path):
    monkeypatch.setenv("TTS_PARALLEL", "4")
    st = _state(tmp_path, [{"text": "раз два три"}])
    monkeypatch.setattr(generate_short, "ThreadPoolExecutor", _BoomExecutor)
    m = _patch_tts_simple(monkeypatch, durations_by_index=None)
    durs = generate_short._stage_tts(st)
    assert len(m["calls"]) == 1 and m["calls"][0][5] is True
    assert m["rec"] == [(3, 5.0, "ru", True)]
    assert durs == [_expected_dur(5.0)]


def test_tts_scene_returns_raw_dur_and_words(monkeypatch, tmp_path):
    m = _patch_tts_simple(monkeypatch, durations_by_index=None)
    res = generate_short._tts_scene(1, {"text": " раз два три "}, str(tmp_path))
    assert res == (5.0, 3)
    assert m["rec"] == []  # воркер не трогает record_tts_speed
    assert m["calls"] == [("раз два три", os.path.join(str(tmp_path), "vo1.wav"),
                           os.path.join(str(tmp_path), "cap_t1.json"), "ru",
                           threading.current_thread().name, True)]


@pytest.mark.parametrize("bad_idx", [1, 2])
def test_tts_sequential_empty_audio_fails_without_record(
        monkeypatch, tmp_path, bad_idx):
    monkeypatch.setenv("TTS_PARALLEL", "1")
    st = _state(tmp_path, [{"text": "раз два три"}, {"text": "четыре пять"}])
    durations = {1: 5.0, 2: 5.0}
    durations[bad_idx] = 0.0
    m = _patch_tts_simple(monkeypatch, durations_by_index=durations)
    with pytest.raises(RuntimeError, match=re.escape(
            f"TTS: сцена {bad_idx} — пустое аудио (0 с), озвучка не удалась")):
        generate_short._stage_tts(st)
    assert m["rec"] == []


def test_tts_sequential_over_limit_after_record(monkeypatch, tmp_path):
    monkeypatch.setenv("TTS_PARALLEL", "1")
    st = _state(tmp_path, [{"text": "раз два три"}, {"text": "четыре пять"}])
    m = _patch_tts_simple(monkeypatch, durations_by_index=30.0)
    with pytest.raises(RuntimeError, match="Хронометраж:") as ei:
        generate_short._stage_tts(st)
    assert len(m["rec"]) == 1
    assert m["rec"][0][:3] == (5, 60.0, "ru")
    assert m["rec"][0][3] is True
    assert stage_policy.is_retryable(ei.value, "tts") is False


# ═══════════════════════════════════════════════════════════════════════
# E. TTS: параллельный режим
# ═══════════════════════════════════════════════════════════════════════

def test_tts_parallel_real_parallelism(monkeypatch, tmp_path):
    monkeypatch.setenv("TTS_PARALLEL", "2")
    st = _state(tmp_path, [{"text": "раз два"}, {"text": "три четыре"}])
    bar = threading.Barrier(2, timeout=3)

    def on_tts(text, path):
        bar.wait()  # без настоящей параллельности — BrokenBarrierError

    m = _patch_tts_simple(monkeypatch, durations_by_index=None, on_tts=on_tts)
    durs = generate_short._stage_tts(st)
    assert len(m["calls"]) == 2
    assert all(not c[5] for c in m["calls"]), "TTS-сцены должны идти в потоках пула"
    assert all(c[4].startswith("tts") for c in m["calls"])
    assert sorted(c[0] for c in m["calls"]) == ["раз два", "три четыре"]
    assert m["rec"] == [(4, 10.0, "ru", True)]
    assert durs == [_expected_dur(5.0), _expected_dur(5.0)]
    assert _alive_threads("tts") == []


def test_tts_parallel_max_workers_and_limit(monkeypatch, tmp_path):
    monkeypatch.setenv("TTS_PARALLEL", "3")
    st = _state(tmp_path, [{"text": f"сцена номер {i}"} for i in range(4)])
    lock = threading.Lock()
    stats = {"active": 0, "max_active": 0}
    bar = threading.Barrier(3, timeout=3)
    entered = []

    def fake_tts(text, path, timing_path=None, lang="ru"):
        with lock:
            stats["active"] += 1
            stats["max_active"] = max(stats["max_active"], stats["active"])
            entered.append(text)
            first_wave = len(entered) <= 3
        try:
            if first_wave:
                bar.wait()
        finally:
            with lock:
                stats["active"] -= 1

    created = _patch_recording_executor(monkeypatch)
    m = _patch_tts_simple(monkeypatch, durations_by_index=None)
    monkeypatch.setattr(gs_tts, "tts", fake_tts)
    durs = generate_short._stage_tts(st)
    assert stats["max_active"] == 3
    assert stats["active"] == 0
    assert created, "ThreadPoolExecutor должен создаваться"
    assert _max_workers_of(created) == 3
    assert created["kwargs"].get("thread_name_prefix") == "tts"
    assert len(entered) == 4
    assert len(durs) == 4
    assert m["rec"] == [(12, 20.0, "ru", True)]


def test_tts_parallel_durs_keep_scene_order(monkeypatch, tmp_path):
    monkeypatch.setenv("TTS_PARALLEL", "3")
    st = _state(tmp_path, [
        {"text": "один два три"},
        {"text": "четыре пять"},
        {"text": "шесть семь восемь"},
    ])
    done_last = threading.Event()

    def fake_tts(text, path, timing_path=None, lang="ru"):
        idx = int(os.path.basename(path)[2:-4])
        if idx == 1:
            # первая сцена озвучивается дольше остальных
            assert done_last.wait(timeout=3), "сцена 3 так и не завершилась"
        if idx == 3:
            done_last.set()

    durations = {1: 5.0, 2: 2.0, 3: 3.0}
    m = _patch_tts_simple(monkeypatch, durations_by_index=durations)
    monkeypatch.setattr(gs_tts, "tts", fake_tts)
    durs = generate_short._stage_tts(st)
    assert durs == [_expected_dur(durations[i]) for i in (1, 2, 3)]
    assert m["rec"] == [(8, 10.0, "ru", True)]
    assert _alive_threads("tts") == []


def test_tts_parallel_scene_error_propagates_without_record(
        monkeypatch, tmp_path):
    monkeypatch.setenv("TTS_PARALLEL", "2")
    st = _state(tmp_path, [{"text": "раз два"}, {"text": "три четыре"},
                           {"text": "пять шесть"}])
    calls = []
    lock = threading.Lock()
    failed2 = threading.Event()

    def fake_tts(text, path, timing_path=None, lang="ru"):
        with lock:
            calls.append(os.path.basename(path))
        if os.path.basename(path) == "vo2.wav":
            failed2.set()
            raise RuntimeError("нет сети")
        # сцена 1 дорабатывает после ошибки сцены 2 и завершается заведомо
        # позже неё, чтобы главный поток успел увидеть ошибку
        assert failed2.wait(timeout=3), "сцена 2 не упала"
        time.sleep(0.05)

    m = _patch_tts_simple(monkeypatch, durations_by_index=None)
    monkeypatch.setattr(gs_tts, "tts", fake_tts)
    with pytest.raises(RuntimeError, match="нет сети") as ei:
        generate_short._stage_tts(st)
    assert str(ei.value) == "нет сети"
    assert m["rec"] == []
    assert _alive_threads("tts") == []
    # после ошибки сцены 2 новая сцена 3 не запускалась
    assert sorted(calls) == ["vo1.wav", "vo2.wav"]


def test_tts_parallel_over_limit_after_pool(monkeypatch, tmp_path):
    monkeypatch.setenv("TTS_PARALLEL", "2")
    st = _state(tmp_path, [{"text": "раз два три"}, {"text": "четыре пять"}])
    m = _patch_tts_simple(monkeypatch, durations_by_index=30.0)
    with pytest.raises(RuntimeError, match="Хронометраж:") as ei:
        generate_short._stage_tts(st)
    assert len(m["calls"]) == 2, "пул должен отработать до проверки хронометража"
    assert len(m["rec"]) == 1
    assert m["rec"][0][:3] == (5, 60.0, "ru")
    assert m["rec"][0][3] is True
    assert stage_policy.is_retryable(ei.value, "tts") is False
    assert "MAX_TOTAL_SEC" in str(ei.value)
    assert _alive_threads("tts") == []


# ═══════════════════════════════════════════════════════════════════════
# F. Потокобезопасность
# ═══════════════════════════════════════════════════════════════════════

def test_cache_stats_thread_safe():
    gs_cache.reset_cache_stats()
    n_threads, per = 4, 500
    bar = threading.Barrier(n_threads + 1, timeout=5)
    errors = []

    def worker():
        try:
            bar.wait()
            for _ in range(per):
                gs_cache.record_cache_hit("images")
                gs_cache.record_cache_miss("images")
        except Exception as e:  # pragma: no cover - диагностика
            errors.append(e)

    threads = [threading.Thread(target=worker, name=f"stats-{i}")
               for i in range(n_threads)]
    for t in threads:
        t.start()
    bar.wait()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive()
    assert errors == []
    stats = gs_cache.get_cache_stats()
    assert stats["images"] == {"hits": n_threads * per, "misses": n_threads * per}
    assert stats["hits"] == n_threads * per
    assert stats["misses"] == n_threads * per


def test_get_silero_loads_once_under_lock(monkeypatch):
    fake_torch = types.ModuleType("torch")
    lock = threading.Lock()
    counts = {"load": 0, "active": 0, "max_active": 0}

    class _Model:
        def to(self, dev):
            return self

    model = _Model()

    def load(*a, **k):
        with lock:
            counts["load"] += 1
            counts["active"] += 1
            counts["max_active"] = max(counts["max_active"], counts["active"])
        time.sleep(0.05)  # окно гонки для реализации без лока
        with lock:
            counts["active"] -= 1
        return model, []

    fake_torch.hub = types.SimpleNamespace(
        set_dir=lambda *a, **k: None, load=load)
    fake_torch.device = lambda s: s
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setattr(gs_tts, "_SILERO_CONFIG_ERROR", None)
    monkeypatch.setattr(gs_tts, "_silero_models", {})

    bar = threading.Barrier(3, timeout=5)
    results = [None, None]
    errors = []

    def worker(idx):
        try:
            bar.wait()
            results[idx] = gs_tts.get_silero("ru")
        except Exception as e:  # pragma: no cover - диагностика
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,), name=f"silero-load-{i}")
               for i in range(2)]
    for t in threads:
        t.start()
    bar.wait()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive()
    assert errors == []
    assert counts["load"] == 1
    assert counts["max_active"] == 1
    assert results[0] is model and results[1] is model


class _FakeTensor:
    def __init__(self, arr):
        self._arr = np.asarray(arr, dtype=np.float32)
        self.device = "cpu"

    @property
    def shape(self):
        return self._arr.shape

    def cpu(self):
        return self

    def numpy(self):
        return self._arr


def _fake_torch_for_silero():
    fake_torch = types.ModuleType("torch")
    fake_torch.zeros = lambda n, device=None: _FakeTensor(
        np.zeros(int(n), dtype=np.float32))
    fake_torch.cat = lambda items: _FakeTensor(
        np.concatenate([t._arr for t in items]))
    fake_torch.device = lambda s: s
    return fake_torch


def test_tts_silero_serialized_under_lock(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "torch", _fake_torch_for_silero())
    lock = threading.Lock()
    stats = {"active": 0, "max_active": 0, "calls": 0}

    class _Model:
        sample_rate = 8000

        def apply_tts(self, text, speaker, sample_rate):
            with lock:
                stats["active"] += 1
                stats["calls"] += 1
                stats["max_active"] = max(stats["max_active"], stats["active"])
            try:
                time.sleep(0.05)  # окно гонки для реализации без лока
                return _FakeTensor(np.full(int(sample_rate * 0.05), 0.1,
                                           dtype=np.float32))
            finally:
                with lock:
                    stats["active"] -= 1

    model = _Model()
    monkeypatch.setattr(gs_tts, "_SILERO_CONFIG_ERROR", None)
    monkeypatch.setattr(gs_tts, "_silero_models", {"ru": model})
    bar = threading.Barrier(3, timeout=5)
    outs = [tmp_path / "a1.wav", tmp_path / "a2.wav"]
    tims = [tmp_path / "a1.json", tmp_path / "a2.json"]
    errors = []

    def worker(idx):
        try:
            bar.wait()
            gs_tts._tts_silero("привет мир", str(outs[idx]), str(tims[idx]),
                               lang="ru")
        except Exception as e:  # pragma: no cover - диагностика
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,), name=f"silero-tts-{i}")
               for i in range(2)]
    for t in threads:
        t.start()
    bar.wait()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive()
    assert errors == []
    assert stats["calls"] >= 1
    assert stats["max_active"] == 1, "Silero-синтез должен быть сериализован"
    for wav, tim in zip(outs, tims, strict=True):
        with wave.open(str(wav), "rb") as wf:
            assert wf.getnframes() > 0
        data = json.loads(tim.read_text(encoding="utf-8"))
        assert data.get("raw")


def test_record_tts_speed_thread_safe(monkeypatch, tmp_path):
    path = tmp_path / "speed.json"
    monkeypatch.setenv("TTS_SPEED_FILE", str(path))
    n_threads, per = 4, 10
    bar = threading.Barrier(n_threads + 1, timeout=5)
    errors = []

    def worker():
        try:
            bar.wait()
            for _ in range(per):
                gs_tts.record_tts_speed(10, 5.0, "ru")
        except Exception as e:  # pragma: no cover - диагностика
            errors.append(e)

    threads = [threading.Thread(target=worker, name=f"tts-speed-{i}")
               for i in range(n_threads)]
    for t in threads:
        t.start()
    bar.wait()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive()
    assert errors == []
    data = json.loads(path.read_text(encoding="utf-8"))
    entry = data["langs"]["ru"]
    assert entry["samples"] == n_threads * per
    assert entry["words_per_sec"] > 0


def test_tts_cached_same_key_synthesized_once(monkeypatch, tmp_path):
    cache_dir = tmp_path / "tts_cache"
    monkeypatch.setenv("TTS_CACHE", "1")
    monkeypatch.setenv("TTS_CACHE_DIR", str(cache_dir))
    gs_cache.reset_cache_stats()
    calls = []
    lock = threading.Lock()

    def fake_synth(backend, text, path, timing_path, lang):
        with lock:
            calls.append((backend, text, lang))
        time.sleep(0.05)  # окно гонки для реализации без per-key лока
        _write_wav(path, seconds=0.2, rate=8000)
        if timing_path:
            with open(timing_path, "w", encoding="utf-8") as f:
                json.dump({"raw": [0.2]}, f)
        return [0.2]

    monkeypatch.setattr(gs_tts, "_tts_synthesize", fake_synth)
    bar = threading.Barrier(3, timeout=5)
    results = {}
    errors = []
    text = "один и тот же текст сцены"

    def worker(slot):
        try:
            bar.wait()
            results[slot] = gs_tts._tts_cached(
                "silero", text,
                str(tmp_path / f"vo{slot}.wav"),
                str(tmp_path / f"cap_t{slot}.json"), "ru")
        except Exception as e:  # pragma: no cover - диагностика
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(slot,),
                                name=f"tts-cached-{slot}") for slot in (1, 2)]
    for t in threads:
        t.start()
    bar.wait()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive()
    assert errors == []
    assert len(calls) == 1, "одинаковый ключ кэша — один синтез"
    assert results[1] == [0.2] and results[2] == [0.2]
    for slot in (1, 2):
        with wave.open(str(tmp_path / f"vo{slot}.wav"), "rb") as wf:
            assert wf.getnframes() > 0
        data = json.loads((tmp_path / f"cap_t{slot}.json").read_text(encoding="utf-8"))
        assert data.get("raw") == [0.2]
    names = os.listdir(str(cache_dir))
    assert [n for n in names if n.endswith(".tmp")] == []
    assert len([n for n in names if n.endswith(".wav")]) == 1
    assert len([n for n in names if n.endswith(".json")]) == 1
    stats = gs_cache.get_cache_stats()
    assert stats["tts"] == {"hits": 1, "misses": 1}


def test_hf_image_dead_space_thread_safe(monkeypatch):
    monkeypatch.setenv("USE_HF_IMAGE", "on")
    monkeypatch.setenv("HF_IMAGE_SPACE", "owner/name")
    monkeypatch.setenv("HF_TOKEN", "SECRET")
    monkeypatch.setenv("HF_IMAGE_RETRY", "0")
    monkeypatch.setenv("HF_IMAGE_RETRY_DELAY", "0")
    gs_hf_image.reset_hf_image_state()
    lock = threading.Lock()
    counts = {"clients": 0, "generate": 0}
    bar = threading.Barrier(2, timeout=3)

    class _Client:
        def __init__(self, space, token, timeout=120.0, *, deadline_ts=None):
            with lock:
                counts["clients"] += 1
            self.space = space

        def generate(self, prompt, deadline_ts=None):
            with lock:
                counts["generate"] += 1
            bar.wait()  # обе ошибки одновременно
            raise RuntimeError("space down")

        def close(self):
            pass

    monkeypatch.setattr(gs_hf_image, "HFImageClient", _Client)
    errors = []

    def worker():
        try:
            gs_hf_image.generate("кот", token="SECRET")
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=worker, name=f"hfimg-{i}")
               for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive()
    try:
        assert counts["generate"] == 2
        assert len(errors) == 2
        assert all(isinstance(e, RuntimeError) for e in errors)
        assert "owner/name" in gs_hf_image._dead_spaces, (
            "две ошибки подряд на Space должны пометить его мёртвым")
        assert gs_hf_image._fail_streak.get("owner/name", 0) >= 2
    finally:
        gs_hf_image.reset_hf_image_state()


def test_hf_image_quota_exhausted_sets_flag(monkeypatch):
    monkeypatch.setenv("USE_HF_IMAGE", "on")
    monkeypatch.setenv("HF_IMAGE_SPACE", "owner/name")
    monkeypatch.setenv("HF_TOKEN", "SECRET")
    monkeypatch.setenv("HF_IMAGE_RETRY", "0")
    monkeypatch.setenv("HF_IMAGE_RETRY_DELAY", "0")
    gs_hf_image.reset_hf_image_state()

    class _Client:
        def __init__(self, space, token, timeout=120.0, *, deadline_ts=None):
            pass

        def generate(self, prompt, deadline_ts=None):
            raise gs_hf_image.HFImageQuotaExhausted("quota")

        def close(self):
            pass

    monkeypatch.setattr(gs_hf_image, "HFImageClient", _Client)
    try:
        with pytest.raises(gs_hf_image.HFImageQuotaExhausted):
            gs_hf_image.generate("кот", token="SECRET")
        assert gs_hf_image._quota_exhausted is True
    finally:
        gs_hf_image.reset_hf_image_state()


def test_prepare_image_parallel_same_prompt_atomic(monkeypatch, tmp_path):
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setattr(gs_clips, "PRE_CROP_W", 64)
    monkeypatch.setattr(gs_clips, "PRE_CROP_H", 64)
    monkeypatch.setattr(gs_clips, "IMAGE_CACHE_DIR", str(cache))
    bar = threading.Barrier(2, timeout=3)
    png = _png_bytes((64, 64), (1, 2, 3))
    calls = []
    lock = threading.Lock()

    def flux(img_prompt, master, style, label=None):
        with lock:
            calls.append(threading.current_thread().name)
        bar.wait()  # оба потока генерируют один и тот же промпт одновременно
        return png

    monkeypatch.setattr(gs_clips, "_flux_safe", flux)
    errors = []
    results = {}
    scene = {"prompt": "кот в лесу"}

    def worker(i):
        try:
            results[i] = gs_clips._prepare_image(
                scene, i, str(tmp), "стиль", "мастер", None)
        except Exception as e:  # pragma: no cover - диагностика
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,), name=f"imgprep-{i}")
               for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
        assert not t.is_alive()
    assert errors == []
    assert len(calls) == 2
    assert results[0] == os.path.join(str(tmp), "img0.png")
    assert results[1] == os.path.join(str(tmp), "img1.png")
    for i in range(2):
        with Image.open(results[i]) as im:
            assert im.size == (64, 64)
    assert set(os.listdir(str(tmp))) == {"img0.png", "img1.png"}
    key = gs_cache.image_cache_key(
        gs_clips._sanitize_prompt("кот в лесу"),
        gs_clips._sanitize_prompt("мастер"), "стиль")
    cache_path = os.path.join(str(cache), f"{key}.png")
    assert os.path.isfile(cache_path)
    with Image.open(cache_path) as im:
        assert im.size == (64, 64)
    assert set(os.listdir(str(cache))) == {f"{key}.png"}
