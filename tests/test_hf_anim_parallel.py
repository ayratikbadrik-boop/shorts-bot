# -*- coding: utf-8 -*-
"""Параллельное оживление сцен HF: тесты без сети и без реальных генераций.

Проверяем hf_animate_scenes_batch с ThreadPoolExecutor: реальную
параллельность (Event/Barrier), порядок результатов, лимит воркеров
HF_ANIM_PARALLEL (дефолт 2, максимум 4, 1 — последовательно в текущем
потоке), остановку новых сцен по HFQuotaExhausted (уже запущенные
дожидаются, их результаты сохраняются, ретраи остановленной сцены не
продолжаются), изоляцию исключений, обратимую dead/fail_streak/last_ok,
клиент на поток/Space, кэш готовых клипов, потокобезопасность LRU-кэша
переводов промтов, дедлайн пайплайна (deadline_ts) и сохранение поведения
_animate_batch при выключенном оживлении.
"""
import os
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tests._stubs import install_moviepy_stub  # noqa: E402

install_moviepy_stub()

from shorts_bot import pipeline as generate_short  # noqa: E402
from shorts_bot.hf import gs_hf_animate  # noqa: E402

_VIDEO_REF = {"url": "https://example.invalid/v.mp4"}
_MP4_BYTES = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048


def _idx(img_path):
    """Индекс сцены из имени нашего временного файла img{i}.png."""
    name = os.path.basename(img_path)
    return int(name[len("img"):-len(".png")])


class _Clock:
    """Управляемые часы для gs_hf_animate.time (как в test_budget_and_kaggle)."""

    def __init__(self, now):
        self.now = float(now)

    def time(self):
        return self.now

    def sleep(self, _sec):
        return None


def _fake_time(clock):
    return types.SimpleNamespace(time=clock.time, sleep=clock.sleep)


class _Base(unittest.TestCase):
    """Общая обвязка: временный каталог, входные PNG, моки HF-сети."""

    ENV = {
        "HF_I2V_SPACE": "owner/space",
        "HF_TOKEN": "SECRET",
        "HF_FORCE_REANIMATE": "on",
        "HF_ANIM_DEADLINE_SEC": "60",
    }

    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.out_dir = os.path.join(self.td, "out")
        self.main_ident = threading.get_ident()
        self.created_clients = []

    def tearDown(self):
        shutil.rmtree(self.td, ignore_errors=True)

    def _make_items(self, n):
        items = []
        for i in range(n):
            path = os.path.join(self.td, f"img{i}.png")
            with open(path, "wb") as f:
                f.write(b"png")
            items.append((path, f"prompt {i}"))
        return items

    def _out(self, i):
        return os.path.join(self.out_dir, f"scene{i}_anim.mp4")

    def _run(self, items, retry, *, save=None, env=None, make_client=None,
             deadline_ts=None, clock=None):
        """Запустить hf_animate_scenes_batch с моками сетевых вызовов HF."""
        env_full = dict(self.ENV)
        env_full.update(env or {})
        if save is None:
            def save(ref, dst, token, deadline_ts=None):
                return dst
        created = self.created_clients
        created_lock = threading.Lock()

        def _make_client(space, tok, **kw):
            if make_client is not None:
                c = make_client(space, tok)
            else:
                c = mock.Mock()
            c.space = space
            c.close = mock.Mock()
            with created_lock:
                created.append(c)
            return c

        patches = [
            mock.patch.object(gs_hf_animate, "GradioHttpClient", new=_make_client),
            mock.patch.object(gs_hf_animate, "_scene_with_retry", new=retry),
            mock.patch.object(gs_hf_animate, "_save_video_ref", new=save),
        ]
        if clock is not None:
            patches.append(mock.patch.object(gs_hf_animate, "time", _fake_time(clock)))
        with mock.patch.dict(os.environ, env_full, clear=False):
            if "HF_ANIM_PARALLEL" not in (env or {}):
                os.environ.pop("HF_ANIM_PARALLEL", None)
            for pt in patches:
                pt.start()
            try:
                return gs_hf_animate.hf_animate_scenes_batch(
                    items, self.out_dir, deadline_ts=deadline_ts)
            finally:
                for pt in reversed(patches):
                    pt.stop()


class TestParallelEnv(unittest.TestCase):
    """HF_ANIM_PARALLEL: дефолт 2, 1 — последовательно, максимум 4."""

    def _val(self, raw):
        env = {} if raw is None else {"HF_ANIM_PARALLEL": raw}
        with mock.patch.dict(os.environ, env, clear=False):
            if raw is None:
                os.environ.pop("HF_ANIM_PARALLEL", None)
            return gs_hf_animate._hf_anim_parallel()

    def test_default_is_two(self):
        self.assertEqual(self._val(None), 2)

    def test_explicit_values(self):
        for raw, expected in (("1", 1), ("2", 2), ("3", 3), ("4", 4)):
            with self.subTest(raw=raw):
                self.assertEqual(self._val(raw), expected)

    def test_capped_at_four(self):
        self.assertEqual(self._val("5"), 4)
        self.assertEqual(self._val("100"), 4)

    def test_nonpositive_clamped_to_one(self):
        self.assertEqual(self._val("0"), 1)
        self.assertEqual(self._val("-3"), 1)

    def test_invalid_falls_back_to_default(self):
        self.assertEqual(self._val("abc"), 2)

    def test_blank_falls_back_to_default(self):
        self.assertEqual(self._val("   "), 2)


class TestParallelExecution(_Base):
    def _measure_max_active(self, n_items, parallel):
        items = self._make_items(n_items)
        lock = threading.Lock()
        state = {"active": 0, "max": 0}
        if parallel is None or parallel == "abc":
            expected = 2  # дефолт для отсутствующего/нечислового значения
        else:
            expected = min(int(parallel), 4)
        reached = threading.Event()

        def retry(client, img_path, prompt, deadline, token, stop_event=None):
            with lock:
                state["active"] += 1
                state["max"] = max(state["max"], state["active"])
                if state["active"] >= expected:
                    reached.set()
            # Без реальной параллельности Event не взведётся и будет таймаут.
            reached.wait(timeout=2.0)
            with lock:
                state["active"] -= 1
            return dict(_VIDEO_REF)

        env = {} if parallel is None else {"HF_ANIM_PARALLEL": str(parallel)}
        out = self._run(items, retry, env=env)
        self.assertEqual(len(out), n_items)
        self.assertTrue(all(out))
        return state["max"], reached.is_set()

    def test_scenes_really_run_in_parallel(self):
        max_active, reached = self._measure_max_active(4, 2)
        self.assertTrue(reached)
        self.assertEqual(max_active, 2)

    def test_default_workers_is_two(self):
        max_active, reached = self._measure_max_active(4, None)
        self.assertTrue(reached)
        self.assertEqual(max_active, 2)

    def test_env_workers_three(self):
        max_active, reached = self._measure_max_active(5, 3)
        self.assertTrue(reached)
        self.assertEqual(max_active, 3)

    def test_workers_capped_at_four(self):
        max_active, reached = self._measure_max_active(8, 10)
        self.assertTrue(reached)
        self.assertEqual(max_active, 4)

    def test_garbage_env_in_batch_falls_back_to_two(self):
        max_active, reached = self._measure_max_active(4, "abc")
        self.assertTrue(reached)
        self.assertEqual(max_active, 2)

    def test_result_order_matches_input_order(self):
        items = self._make_items(4)
        lock = threading.Lock()
        completed = []
        others_done = threading.Event()

        def retry(client, img_path, prompt, deadline, token, stop_event=None):
            idx = _idx(img_path)
            if idx == 0:
                # Сцена 0 завершается последней — результат всё равно
                # должен встать на своё место (out[0]).
                others_done.wait(timeout=3.0)
            else:
                with lock:
                    completed.append(idx)
                    if len(completed) == 3:
                        others_done.set()
            return dict(_VIDEO_REF)

        out = self._run(items, retry, env={"HF_ANIM_PARALLEL": "4"})
        self.assertTrue(others_done.is_set())
        self.assertEqual(sorted(completed), [1, 2, 3])
        self.assertEqual(out, [self._out(i) for i in range(4)])

    def test_single_worker_is_sequential_in_main_thread(self):
        items = self._make_items(3)
        lock = threading.Lock()
        active = 0
        max_active = 0
        order = []
        threads = set()

        def retry(client, img_path, prompt, deadline, token, stop_event=None):
            nonlocal active, max_active
            idx = _idx(img_path)
            with lock:
                active += 1
                max_active = max(max_active, active)
                order.append(idx)
                threads.add(threading.get_ident())
            time.sleep(0.01)
            with lock:
                active -= 1
            return dict(_VIDEO_REF)

        out = self._run(items, retry, env={"HF_ANIM_PARALLEL": "1"})
        self.assertEqual(order, [0, 1, 2])
        self.assertEqual(max_active, 1)
        self.assertEqual(threads, {self.main_ident})
        self.assertEqual(out, [self._out(i) for i in range(3)])

    def test_single_scene_runs_in_main_thread_even_with_workers(self):
        items = self._make_items(1)
        threads = set()

        def retry(client, img_path, prompt, deadline, token, stop_event=None):
            threads.add(threading.get_ident())
            return dict(_VIDEO_REF)

        out = self._run(items, retry, env={"HF_ANIM_PARALLEL": "4"})
        self.assertEqual(threads, {self.main_ident})
        self.assertEqual(out, [self._out(0)])

    def test_each_worker_has_own_client_and_clients_are_closed(self):
        items = self._make_items(3)
        lock = threading.Lock()
        seen = {}  # thread ident -> {id(client)}
        both = threading.Event()  # ждём, пока в retry войдут оба воркера

        def retry(client, img_path, prompt, deadline, token, stop_event=None):
            tid = threading.get_ident()
            with lock:
                seen.setdefault(tid, set()).add(id(client))
                if len(seen) >= 2:
                    both.set()
            both.wait(timeout=3.0)
            return dict(_VIDEO_REF)

        out = self._run(items, retry, env={"HF_ANIM_PARALLEL": "2"})
        self.assertTrue(both.is_set())
        self.assertEqual(out, [self._out(i) for i in range(3)])
        self.assertEqual(len(seen), 2)  # два воркера
        for ids in seen.values():
            self.assertEqual(len(ids), 1)  # в одном потоке клиент переиспользуется
        all_ids = set().union(*seen.values())
        self.assertEqual(len(all_ids), 2)  # у разных потоков разные клиенты
        self.assertEqual(len(self.created_clients), 2)
        self.assertTrue(all(c.close.called for c in self.created_clients))


class TestQuotaAndErrors(_Base):
    def test_quota_stops_new_scenes_and_keeps_running_results(self):
        items = self._make_items(5)
        lock = threading.Lock()
        started = []
        two = threading.Event()
        quota = threading.Event()

        def retry(client, img_path, prompt, deadline, token, stop_event=None):
            idx = _idx(img_path)
            with lock:
                started.append(idx)
                if len(started) >= 2:
                    two.set()
            if idx == 0:
                # Источник квоты: ждём, пока вторая сцена реально стартует.
                two.wait(timeout=30.0)
                quota.set()
                raise gs_hf_animate.HFQuotaExhausted("quota ZeroGPU")
            if idx == 1:
                # Уже запущенная сцена дожидается результата и сохраняет его,
                # хотя квота уже исчерпана.
                two.wait(timeout=30.0)
                quota.wait(timeout=30.0)
                return dict(_VIDEO_REF)
            return dict(_VIDEO_REF)

        out = self._run(items, retry, env={"HF_ANIM_PARALLEL": "2"})
        self.assertEqual(sorted(started), [0, 1])  # сцены 2..4 не начинались
        self.assertIsNone(out[0])
        self.assertEqual(out[1], self._out(1))
        self.assertEqual(out[2:], [None, None, None])
        self.assertTrue(quota.is_set())

    def test_quota_with_two_spaces_skips_other_space(self):
        items = self._make_items(5)
        lock = threading.Lock()
        calls = []
        two = threading.Event()
        quota = threading.Event()

        def retry(client, img_path, prompt, deadline, token, stop_event=None):
            idx = _idx(img_path)
            with lock:
                calls.append((idx, client.space))
                if idx >= 1 and len(calls) >= 3:
                    two.set()
            if idx == 0:
                # Разведка: первый Space жив — last_ok=owner/a.
                return dict(_VIDEO_REF)
            if idx == 1:
                two.wait(timeout=30.0)
                quota.set()
                raise gs_hf_animate.HFQuotaExhausted("quota ZeroGPU")
            if idx == 2:
                two.wait(timeout=30.0)
                quota.wait(timeout=30.0)
                return dict(_VIDEO_REF)
            return dict(_VIDEO_REF)

        out = self._run(items, retry, env={
            "HF_ANIM_PARALLEL": "2",
            "HF_I2V_SPACE": "owner/a,owner/b",
        })
        self.assertEqual(sorted(calls), [(0, "owner/a"), (1, "owner/a"), (2, "owner/a")])
        self.assertEqual(out[0], self._out(0))
        self.assertIsNone(out[1])
        self.assertEqual(out[2], self._out(2))
        self.assertEqual(out[3:], [None, None])

    def test_quota_during_client_creation_blocks_new_scene(self):
        """Квота, поставленная пока другой поток поднимал клиент, не даёт
        этому потоку запустить новую GPU-задачу (повторная проверка после
        _get_client)."""
        items = self._make_items(3)
        lock = threading.Lock()
        calls = []
        state = {"clients": 0, "first_client_thread": None}
        second_in_factory = threading.Event()
        quota = threading.Event()
        # Большой запас: на загруженном CI-раннере поток пула может
        # проснуться позже, чем за прежние 3 с, и тогда оба воркера
        # проходили проверку квоты до её установки (ложное падение).
        wait_sec = 30.0

        def make_client(space, tok):
            with lock:
                state["clients"] += 1
                n = state["clients"]
                if n == 1:
                    state["first_client_thread"] = threading.get_ident()
            if n == 2:
                # Второй воркер «завис» в конструкторе клиента (fetch_info).
                second_in_factory.set()
                quota.wait(timeout=wait_sec)
            return mock.Mock()

        def retry(client, img_path, prompt, deadline, token, stop_event=None):
            idx = _idx(img_path)
            with lock:
                calls.append((idx, threading.get_ident()))
            # Первый воркер: дождаться, пока второй войдёт в конструктор,
            # затем зафиксировать квоту.
            second_in_factory.wait(timeout=wait_sec)
            # Сначала фиксируем квоту (quota_hit — тот же объект, что stop_event),
            # и только потом отпускаем второй поток: иначе гонка — он успевал
            # выйти из конструктора и пройти проверку квоты до _note_quota.
            if stop_event is not None:
                stop_event.set()
            quota.set()
            raise gs_hf_animate.HFQuotaExhausted("quota ZeroGPU")

        out = self._run(items, retry, env={"HF_ANIM_PARALLEL": "2"},
                        make_client=make_client)
        # Какой из потоков пула первым возьмёт сцену 0, недетерминировано,
        # поэтому проверяем поток, а не номер сцены: в retry попал ровно один
        # воркер — тот, что первым поднял клиент; «зависавший» в конструкторе
        # воркер после выхода из него новую GPU-задачу не запускает.
        self.assertEqual([tid for _, tid in calls],
                         [state["first_client_thread"]])
        self.assertEqual(out, [None, None, None])

    def test_sequential_mode_quota(self):
        items = self._make_items(3)
        calls = []

        def retry(client, img_path, prompt, deadline, token, stop_event=None):
            idx = _idx(img_path)
            calls.append(idx)
            if idx == 1:
                raise gs_hf_animate.HFQuotaExhausted("quota ZeroGPU")
            return dict(_VIDEO_REF)

        out = self._run(items, retry, env={"HF_ANIM_PARALLEL": "1"})
        self.assertEqual(calls, [0, 1])
        self.assertEqual(out[0], self._out(0))
        self.assertIsNone(out[1])
        self.assertIsNone(out[2])

    def test_stopped_scene_does_not_retry_after_quota(self):
        """_scene_with_retry не начинает новых попыток при взведённом
        stop_event (реальная функция с фейковым клиентом)."""
        items = self._make_items(1)
        stop = threading.Event()
        stop.set()
        uploads = []

        class FakeClient:
            def upload_file(self, img_path):
                uploads.append(img_path)
                return {"path": "x"}

            def call_generate(self, **kw):
                raise AssertionError("не должно быть вызова GPU после квоты")

        with mock.patch.object(gs_hf_animate, "_en_prompt", new=lambda p: p):
            res = gs_hf_animate._scene_with_retry(
                FakeClient(), items[0][0], "prompt", time.time() + 60,
                "SECRET", stop_event=stop)
        self.assertIsNone(res)
        self.assertEqual(uploads, [])

    def test_pipeline_deadline_stops_new_scenes(self):
        items = self._make_items(5)
        clock = _Clock(1000.0)
        lock = threading.Lock()
        started = []
        two = threading.Event()

        def retry(client, img_path, prompt, deadline, token, stop_event=None):
            idx = _idx(img_path)
            with lock:
                started.append((idx, deadline))
                if len(started) >= 2:
                    two.set()
            two.wait(timeout=3.0)
            # Обе первые сцены уже в работе — дедлайн пайплайна истёк.
            clock.now = 1100.0
            return {"url": "https://example.invalid/v.mp4"}

        out = self._run(items, retry, env={"HF_ANIM_PARALLEL": "2"},
                        deadline_ts=1010.0, clock=clock)
        self.assertEqual(sorted(i for i, _ in started), [0, 1])
        self.assertEqual(out[0], self._out(0))
        self.assertEqual(out[1], self._out(1))
        self.assertEqual(out[2:], [None, None, None])
        for _, scene_deadline in started:
            self.assertLessEqual(scene_deadline, 1010.0)
            self.assertGreater(scene_deadline, 1000.0)

    def test_scene_exception_isolated(self):
        items = self._make_items(3)
        lock = threading.Lock()
        called = []

        def retry(client, img_path, prompt, deadline, token, stop_event=None):
            idx = _idx(img_path)
            with lock:
                called.append(idx)
            if idx == 1:
                raise RuntimeError("boom в сцене 1")
            return dict(_VIDEO_REF)

        with self.assertLogs(gs_hf_animate.log, level="ERROR") as cm:
            out = self._run(items, retry, env={"HF_ANIM_PARALLEL": "2"})
        self.assertEqual(sorted(called), [0, 1, 2])
        self.assertEqual(out[0], self._out(0))
        self.assertIsNone(out[1])
        self.assertEqual(out[2], self._out(2))
        self.assertTrue(any("boom в сцене 1" in m for m in cm.output))
        self.assertTrue(any("сцена 1" in m for m in cm.output))

    def test_save_exception_isolated(self):
        items = self._make_items(3)

        def retry(client, img_path, prompt, deadline, token, stop_event=None):
            return dict(_VIDEO_REF)

        def save(ref, dst, token, deadline_ts=None):
            if os.path.basename(dst).startswith("scene1_"):
                raise OSError("диск переполнен")
            return dst

        with self.assertLogs(gs_hf_animate.log, level="ERROR") as cm:
            out = self._run(items, retry, save=save, env={"HF_ANIM_PARALLEL": "2"})
        self.assertEqual(out[0], self._out(0))
        self.assertIsNone(out[1])
        self.assertEqual(out[2], self._out(2))
        self.assertTrue(any("диск переполнен" in m for m in cm.output))

    def test_retry_wait_is_interrupted_by_stop_event(self):
        """Пауза между ретраями прерывается, как только квота исчерпана
        другой сценой: не спим HF_RETRY_DELAY до конца."""
        items = self._make_items(1)
        stop = threading.Event()
        timer = threading.Timer(0.1, stop.set)
        timer.start()
        client = mock.Mock()
        client.upload_file.return_value = {"path": "x"}
        client.call_generate.side_effect = RuntimeError("временный сбой")
        env = {"HF_RETRY": "3", "HF_RETRY_DELAY": "5"}
        t0 = time.time()
        try:
            with mock.patch.dict(os.environ, env, clear=False), \
                    mock.patch.object(gs_hf_animate, "_en_prompt",
                                      new=lambda p: p):
                res = gs_hf_animate._scene_with_retry(
                    client, items[0][0], "prompt", time.time() + 60,
                    "SECRET", stop_event=stop)
        finally:
            timer.cancel()
        self.assertIsNone(res)
        self.assertLess(time.time() - t0, 2.0)
        self.assertEqual(client.call_generate.call_count, 1)


class TestSpacesState(_Base):
    def test_spaces_dead_after_streak_stop_new_scenes(self):
        # Сцена-разведка 0 роняет оба Space (серии по 1). В пуле сцены 1 и 2
        # одновременно стартуют на a и падают — a мёртв (серия 2). После этого
        # каждая из них пытается уйти на b; кто-то из них успевает упасть и на
        # b (серия 2 → b мёртв), кто-то может не успеть. Сцена 3 не начинается
        # вовсе: к моменту освобождения воркера оба Space уже мертвы.
        items = self._make_items(4)
        lock = threading.Lock()
        calls = []
        two = threading.Event()

        def retry(client, img_path, prompt, deadline, token, stop_event=None):
            idx = _idx(img_path)
            with lock:
                calls.append((idx, client.space))
                if idx in (1, 2) and sum(1 for i, _ in calls if i in (1, 2)) >= 2:
                    two.set()
            if idx in (1, 2):
                two.wait(timeout=3.0)
            return None

        out = self._run(items, retry, env={
            "HF_ANIM_PARALLEL": "2",
            "HF_I2V_SPACE": "owner/a,owner/b",
        })
        self.assertTrue(two.is_set())
        self.assertEqual(
            {c for c in calls if c[0] == 0},
            {(0, "owner/a"), (0, "owner/b")},
        )
        self.assertEqual(
            {c for c in calls if c[0] in (1, 2) and c[1] == "owner/a"},
            {(1, "owner/a"), (2, "owner/a")},
        )
        on_b = {c for c in calls if c[0] in (1, 2) and c[1] == "owner/b"}
        self.assertTrue(on_b, "после неудачи на a сцена должна пробовать b")
        self.assertTrue(on_b <= {(1, "owner/b"), (2, "owner/b")})
        self.assertNotIn(3, {i for i, _ in calls})
        self.assertEqual(out, [None, None, None, None])

    def test_sequential_dead_streak_skips_dead_spaces(self):
        items = self._make_items(4)
        calls = []

        def retry(client, img_path, prompt, deadline, token, stop_event=None):
            calls.append((_idx(img_path), client.space))
            return None

        out = self._run(items, retry, env={
            "HF_ANIM_PARALLEL": "1",
            "HF_I2V_SPACE": "owner/a,owner/b",
        })
        self.assertEqual(
            calls,
            [(0, "owner/a"), (0, "owner/b"), (1, "owner/a"), (1, "owner/b")],
        )
        self.assertEqual(out, [None, None, None, None])

    def test_success_resets_fail_streak(self):
        items = self._make_items(3)
        lock = threading.Lock()
        called = []

        def retry(client, img_path, prompt, deadline, token, stop_event=None):
            idx = _idx(img_path)
            with lock:
                called.append(idx)
            if idx == 0:
                return None
            return dict(_VIDEO_REF)

        out = self._run(items, retry, env={"HF_ANIM_PARALLEL": "2"})
        self.assertEqual(sorted(called), [0, 1, 2])
        self.assertIsNone(out[0])
        self.assertEqual(out[1], self._out(1))
        self.assertEqual(out[2], self._out(2))

    def test_last_ok_preferred_in_parallel_pool(self):
        items = self._make_items(4)
        lock = threading.Lock()
        attempted = []

        def retry(client, img_path, prompt, deadline, token, stop_event=None):
            idx = _idx(img_path)
            with lock:
                attempted.append((idx, client.space))
            if client.space == "owner/a":
                return None
            return dict(_VIDEO_REF)

        out = self._run(items, retry, env={
            "HF_ANIM_PARALLEL": "2",
            "HF_I2V_SPACE": "owner/a,owner/b",
        })
        # Разведка: сцена 0 — a (неудача) → b (успех, last_ok). Остальные идут
        # на b первым, a больше не пробуется.
        self.assertEqual(len(attempted), 5)
        self.assertEqual(attempted[0], (0, "owner/a"))
        self.assertEqual(attempted[1], (0, "owner/b"))
        self.assertEqual(sorted(attempted[2:]), [(1, "owner/b"), (2, "owner/b"), (3, "owner/b")])
        self.assertEqual(out, [self._out(i) for i in range(4)])

    def test_single_client_constructor_error_does_not_kill_space(self):
        """Разовый сбой конструктора клиента у одного потока — не приговор
        Space: сцена повторяет попытку, остальные сцены оживляются."""
        items = self._make_items(3)
        lock = threading.Lock()
        state = {"calls": 0}
        scene1_started = threading.Event()

        def make_client(space, tok):
            with lock:
                state["calls"] += 1
                n = state["calls"]
            if n == 2:
                raise RuntimeError("fetch_info: read timeout")
            return mock.Mock()

        def retry(client, img_path, prompt, deadline, token, stop_event=None):
            if _idx(img_path) == 0:
                # Держим первый воркер, пока второй поток не дойдёт до сцены 1:
                # иначе оба потока мог бы занять один воркер и второй вызов
                # конструктора (со сбоем) не случился бы.
                scene1_started.wait(timeout=3.0)
            elif _idx(img_path) == 1:
                scene1_started.set()
            return dict(_VIDEO_REF)

        out = self._run(items, retry, env={"HF_ANIM_PARALLEL": "2"},
                        make_client=make_client)
        self.assertTrue(scene1_started.is_set())
        self.assertEqual(out, [self._out(i) for i in range(3)])
        # 1 успешный клиент + 1 сорванный конструктор + 1 успешный повтор.
        self.assertEqual(state["calls"], 3)
        self.assertTrue(all(c.close.called for c in self.created_clients))
        self.assertEqual(len(self.created_clients), 2)

    def test_constructor_error_in_one_thread_does_not_loop_forever(self):
        """Конструктор клиента падает только у одного потока, пока другой
        успешно оживляет сцены: сцена не зацикливается на Space, а завершается
        None; Space после двух отказов помечается мёртвым (epoch-фильтр к
        отказу конструктора не применяется)."""
        items = self._make_items(4)
        lock = threading.Lock()
        state = {"good": None, "calls": 0, "fails": 0, "good_scene": None}
        bad_done = threading.Event()
        results = {}
        # Большой запас на загруженном CI-раннере: потоки пула могут
        # стартовать с задержкой, и прежние 3/5 с давали ложные падения.
        wait_sec = 30.0

        def make_client(space, tok):
            tid = threading.get_ident()
            with lock:
                state["calls"] += 1
                if state["good"] is None:
                    state["good"] = tid
                    return mock.Mock()
                if tid == state["good"]:
                    return mock.Mock()
                state["fails"] += 1
                if state["fails"] >= 2:
                    bad_done.set()
            raise RuntimeError("fetch_info: read timeout")

        def retry(client, img_path, prompt, deadline, token, stop_event=None):
            idx = _idx(img_path)
            if threading.get_ident() == state["good"]:
                # Какой из потоков пула первым создаст клиент, недетерминировано:
                # им может оказаться воркер любой сцены. Поэтому «хороший»
                # поток вычисляем по thread id, а не по номеру сцены, и держим
                # именно его, пока плохой поток дважды не упадёт на своей
                # сцене в конструкторе клиента.
                with lock:
                    if state["good_scene"] is None:
                        state["good_scene"] = idx
                bad_done.wait(timeout=wait_sec)
            return dict(_VIDEO_REF)

        def runner():
            results["out"] = self._run(
                items, retry, env={"HF_ANIM_PARALLEL": "2"},
                make_client=make_client)

        th = threading.Thread(target=runner, daemon=True)
        th.start()
        th.join(timeout=2 * wait_sec)
        self.assertFalse(th.is_alive(), "батч завис на сбое конструктора")
        out = results["out"]
        self.assertTrue(bad_done.is_set())
        # «Хороший» поток (создавший первый живой клиент) успел оживить сцену,
        # которую держал в retry. Номер этой сцены зависит от планировщика:
        # сцену 0 мог взять и «плохой» поток — тогда None у неё, а не у сцены 1.
        good_scene = state["good_scene"]
        self.assertIsNotNone(good_scene)
        self.assertEqual(out[good_scene], self._out(good_scene))
        # Сцена, на которой второй поток дважды не смог поднять клиент,
        # завершилась None (без цикла). Остальные сцены либо успел забрать
        # «хороший» поток со своим живым клиентом (тогда успех), либо Space
        # уже помечен мёртвым (тогда None).
        others = [out[i] for i in range(len(items)) if i != good_scene]
        self.assertIn(None, others)
        for i in range(len(items)):
            if i != good_scene:
                self.assertIn(out[i], (None, self._out(i)))
        # Главное: попытки конечны и ограничены. На одну сцену — не больше
        # двух отказов конструктора (client_fails), плюс один успешный
        # конструктор «хорошего» потока; успех мог снять dead-метку,
        # и тогда следующие сцены второго потока снова пробуют по разу.
        self.assertLessEqual(state["calls"], 1 + 2 * len(items))
        self.assertLessEqual(state["fails"], 2 * len(items))
        self.assertGreaterEqual(state["fails"], 2)
        self.assertEqual(len(results["out"]), len(items))
        self.assertTrue(all(c.close.called for c in self.created_clients))

    def test_success_clears_dead_mark_for_later_scenes(self):
        """Space, помеченный мёртвым после двух неудач, возвращается в строй
        успехом уже запущенной параллельной сцены; следующая сцена снова
        идёт на него (dead обратим)."""
        items = self._make_items(5)
        lock = threading.Lock()
        calls = []
        all_three = threading.Event()
        done4 = threading.Event()
        state = {"pool_calls": 0}

        def retry(client, img_path, prompt, deadline, token, stop_event=None):
            idx = _idx(img_path)
            with lock:
                calls.append((idx, client.space))
            if idx == 0:
                # Разведка: a не отвечает, b оживляет сцену → last_ok=b.
                if client.space == "owner/a":
                    return None
                return dict(_VIDEO_REF)
            if idx in (1, 2):
                if client.space == "owner/b":
                    with lock:
                        state["pool_calls"] += 1
                        if state["pool_calls"] >= 3:
                            all_three.set()
                    all_three.wait(timeout=3.0)
                    return None  # две неудачи на b → b «мёртв»
                # Ушли на a; держим воркеры, пока сцена 4 не стартует на b.
                done4.wait(timeout=3.0)
                return None
            if idx == 3:
                with lock:
                    state["pool_calls"] += 1
                    if state["pool_calls"] >= 3:
                        all_three.set()
                all_three.wait(timeout=3.0)
                return dict(_VIDEO_REF)  # успех снимает dead с b
            # idx == 4: должен пойти на b (last_ok) и оживить сцену.
            done4.set()
            return dict(_VIDEO_REF)

        out = self._run(items, retry, env={
            "HF_ANIM_PARALLEL": "3",
            "HF_I2V_SPACE": "owner/a,owner/b",
        })
        self.assertTrue(all_three.is_set())
        self.assertEqual(out[0], self._out(0))
        self.assertIsNone(out[1])
        self.assertIsNone(out[2])
        self.assertEqual(out[3], self._out(3))
        self.assertEqual(out[4], self._out(4))
        self.assertIn((4, "owner/b"), calls)
        self.assertNotIn((4, "owner/a"), calls)
        # Хотя бы одна из сцен 1/2 после неудачи на b пробовала запасной a
        # (вторая могла завершиться, когда a уже успел стать мёртвым после
        # двух неудач подряд — это допустимый исход гонки).
        self.assertTrue(any(idx in (1, 2) and sp == "owner/a" for idx, sp in calls))
        self.assertTrue(all(c.close.called for c in self.created_clients))


class TestCacheAndCompatibility(_Base):
    def _write_valid_clip(self, i):
        os.makedirs(self.out_dir, exist_ok=True)
        with open(self._out(i), "wb") as f:
            f.write(_MP4_BYTES)

    def test_empty_items_returns_empty_list(self):
        env = {"HF_I2V_SPACE": "off", "HF_TOKEN": ""}
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertEqual(
                gs_hf_animate.hf_animate_scenes_batch([], self.out_dir), [])

    def test_second_batch_in_same_process_creates_fresh_clients(self):
        """Повторный вызов батча в том же процессе не переиспользует закрытые
        клиенты прошлого вызова."""
        items = self._make_items(2)
        seen = []

        def retry(client, img_path, prompt, deadline, token, stop_event=None):
            seen.append(client)
            return dict(_VIDEO_REF)

        env = {"HF_ANIM_PARALLEL": "2"}
        out1 = self._run(items, retry, env=env)
        first = list(self.created_clients)
        self.assertTrue(first and all(c.close.called for c in first))
        out2 = self._run(items, retry, env=env)
        expected = [self._out(i) for i in range(2)]
        self.assertEqual(out1, expected)
        self.assertEqual(out2, expected)
        second = self.created_clients[len(first):]
        self.assertTrue(second)
        self.assertTrue(all(c.close.called for c in second))
        # Клиенты второго вызова — новые объекты, а не закрытые из первого.
        self.assertTrue({id(c) for c in second}.isdisjoint({id(c) for c in first}))
        self.assertTrue({id(c) for c in seen[len(seen) - len(second):]}
                        .issubset({id(c) for c in second}))

    def test_missing_token_raises_skipped(self):
        items = self._make_items(1)
        env = {"HF_I2V_SPACE": "owner/space", "HF_TOKEN": ""}
        with mock.patch.dict(os.environ, env, clear=False):
            with self.assertRaises(gs_hf_animate.HFAnimSkipped):
                gs_hf_animate.hf_animate_scenes_batch(items, self.out_dir)

    def test_disabled_space_raises_skipped(self):
        items = self._make_items(1)
        env = {"HF_I2V_SPACE": "off", "HF_TOKEN": "SECRET"}
        with mock.patch.dict(os.environ, env, clear=False):
            with self.assertRaises(gs_hf_animate.HFAnimSkipped):
                gs_hf_animate.hf_animate_scenes_batch(items, self.out_dir)

    def test_valid_cached_clip_not_regenerated(self):
        items = self._make_items(4)
        self._write_valid_clip(1)
        self._write_valid_clip(3)
        lock = threading.Lock()
        called = []
        second_started = threading.Event()

        def retry(client, img_path, prompt, deadline, token, stop_event=None):
            idx = _idx(img_path)
            with lock:
                called.append(idx)
            if idx == 0:
                # Держим первый воркер: сцену 2 должен взять второй поток,
                # иначе мгновенный retry может оставить обе сцены в одном
                # потоке и клиент будет один.
                second_started.wait(timeout=3.0)
            elif idx == 2:
                second_started.set()
            return dict(_VIDEO_REF)

        out = self._run(items, retry, env={
            "HF_ANIM_PARALLEL": "2",
            "HF_FORCE_REANIMATE": "off",
        })
        self.assertTrue(second_started.is_set())
        self.assertEqual(sorted(called), [0, 2])
        self.assertEqual(out, [self._out(i) for i in range(4)])
        self.assertEqual(len(self.created_clients), 2)

    def test_broken_cached_clip_is_regenerated(self):
        items = self._make_items(2)
        os.makedirs(self.out_dir, exist_ok=True)
        with open(self._out(0), "wb") as f:
            f.write(b"not an mp4")  # меньше 1024 байт и без ftyp
        called = []

        def retry(client, img_path, prompt, deadline, token, stop_event=None):
            called.append(_idx(img_path))
            return dict(_VIDEO_REF)

        out = self._run(items, retry, env={
            "HF_ANIM_PARALLEL": "2",
            "HF_FORCE_REANIMATE": "off",
        })
        self.assertEqual(sorted(called), [0, 1])
        self.assertEqual(out, [self._out(i) for i in range(2)])

    def test_force_reanimate_ignores_cached_clip(self):
        items = self._make_items(2)
        self._write_valid_clip(0)
        called = []

        def retry(client, img_path, prompt, deadline, token, stop_event=None):
            called.append(_idx(img_path))
            return dict(_VIDEO_REF)

        out = self._run(items, retry, env={
            "HF_ANIM_PARALLEL": "2",
            "HF_FORCE_REANIMATE": "on",
        })
        self.assertEqual(sorted(called), [0, 1])
        self.assertEqual(out, [self._out(i) for i in range(2)])

    def test_quota_does_not_discard_cached_clip(self):
        items = self._make_items(4)
        self._write_valid_clip(0)
        self._write_valid_clip(2)
        called = []
        quota = threading.Event()
        lock = threading.Lock()

        def retry(client, img_path, prompt, deadline, token, stop_event=None):
            idx = _idx(img_path)
            with lock:
                called.append(idx)
                if len(called) >= 2:
                    quota.set()
            if idx == 1:
                quota.wait(timeout=3.0)
                raise gs_hf_animate.HFQuotaExhausted("quota ZeroGPU")
            quota.wait(timeout=3.0)
            return dict(_VIDEO_REF)

        out = self._run(items, retry, env={
            "HF_ANIM_PARALLEL": "2",
            "HF_FORCE_REANIMATE": "off",
        })
        self.assertEqual(sorted(called), [1, 3])
        self.assertEqual(out[0], self._out(0))
        self.assertEqual(out[2], self._out(2))
        self.assertTrue(out[0] and os.path.exists(out[0]))
        # Одна из генерируемых сцен (1 или 3) подняла квоту, вторая могла
        # успеть или не успеть — кэш от квоты не зависит.
        self.assertIsNone(out[1])


class TestPromptCacheThreadSafety(unittest.TestCase):
    def test_en_prompt_cache_survives_parallel_calls(self):
        """Параллельные промахи/записи/вытеснение LRU не ломают кэш."""
        tail = gs_hf_animate._MOTION_TAIL
        calls = []
        lock = threading.Lock()

        def fake_gpt(system, user, **kw):
            with lock:
                calls.append(user)
            # Последняя строка user — сам промт.
            return "gentle animation: " + user.rsplit("\n", 1)[-1]

        old_cache = gs_hf_animate._PROMPT_EN_CACHE
        old_max = gs_hf_animate._PROMPT_EN_CACHE_MAX
        gs_hf_animate._PROMPT_EN_CACHE = gs_hf_animate.OrderedDict()
        gs_hf_animate._PROMPT_EN_CACHE_MAX = 8
        errors = []

        def worker(tid):
            try:
                for n in range(25):
                    prompt = f"scene-{tid}-{n}"
                    res = gs_hf_animate._en_prompt(prompt)
                    assert res.startswith("gentle animation: "), res
                    assert res.endswith(tail), res
            except Exception as e:  # noqa: BLE001 - фиксируем любую ошибку потока
                errors.append(e)

        try:
            with mock.patch.object(gs_hf_animate, "gpt", new=fake_gpt):
                threads = [threading.Thread(target=worker, args=(t,)) for t in range(4)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=20.0)
                    self.assertFalse(t.is_alive())
                self.assertEqual(errors, [])
                self.assertLessEqual(len(gs_hf_animate._PROMPT_EN_CACHE), 8)
                self.assertEqual(len(calls), 100)  # все промты уникальны
        finally:
            gs_hf_animate._PROMPT_EN_CACHE = old_cache
            gs_hf_animate._PROMPT_EN_CACHE_MAX = old_max

    def test_same_prompt_translated_once_under_parallel_calls(self):
        """Одинаковый промт из нескольких потоков переводится один раз
        (double-checked locking), остальные ждут и берут готовый перевод."""
        tail = gs_hf_animate._MOTION_TAIL
        calls = []
        lock = threading.Lock()

        def slow_gpt(system, user, **kw):
            time.sleep(0.05)
            with lock:
                calls.append(user)
            return "gentle animation: one"

        old_cache = gs_hf_animate._PROMPT_EN_CACHE
        old_max = gs_hf_animate._PROMPT_EN_CACHE_MAX
        gs_hf_animate._PROMPT_EN_CACHE = gs_hf_animate.OrderedDict()
        gs_hf_animate._PROMPT_EN_CACHE_MAX = 8
        results = []
        errors = []

        def worker():
            try:
                results.append(gs_hf_animate._en_prompt("один и тот же промт"))
            except Exception as e:  # noqa: BLE001 - фиксируем любую ошибку потока
                errors.append(e)

        try:
            with mock.patch.object(gs_hf_animate, "gpt", new=slow_gpt):
                threads = [threading.Thread(target=worker) for _ in range(4)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=5.0)
                    self.assertFalse(t.is_alive())
        finally:
            gs_hf_animate._PROMPT_EN_CACHE = old_cache
            gs_hf_animate._PROMPT_EN_CACHE_MAX = old_max
        self.assertEqual(errors, [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(results), 4)
        for res in results:
            self.assertTrue(res.startswith("gentle animation: one"), res)
            self.assertTrue(res.endswith(tail), res)


class TestAnimateBatchIntegration(unittest.TestCase):
    """_animate_batch: выключенное оживление и отображение позиций."""

    def _items(self):
        return [("img0.png", "p0"), ("img1.png", "p1"), ("img2.png", "p2")]

    def test_animation_disabled_returns_static_behavior(self):
        env = {"USE_HF_ANIM": "off", "USE_KAGGLE": "off"}
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(generate_short, "hf_animate_scenes_batch") as hf:
            result = generate_short._animate_batch(self._items(), "tmp", 7.0)
        self.assertEqual(result, (None, 7.0))
        hf.assert_not_called()

    def test_empty_items_returns_static_behavior(self):
        with mock.patch.object(generate_short, "hf_animate_scenes_batch") as hf:
            self.assertEqual(
                generate_short._animate_batch([], "tmp", 5.0), (None, 5.0))
        hf.assert_not_called()

    def test_hf_result_keeps_positions_when_kaggle_disabled(self):
        env = {"USE_HF_ANIM": "on", "USE_KAGGLE": "off"}
        hf_result = [None, "/tmp/scene1_anim.mp4", None]
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(generate_short, "_upscale_anim",
                                  side_effect=lambda ps: ps), \
                mock.patch.object(generate_short, "hf_animate_scenes_batch",
                                  return_value=hf_result) as hf:
            result, _t = generate_short._animate_batch(self._items(), "tmp", 5.0)
        hf.assert_called_once_with(self._items(), "tmp")
        self.assertEqual(result, [None, "/tmp/scene1_anim.mp4", None])

    def test_hf_all_failed_with_kaggle_disabled_keeps_static(self):
        env = {"USE_HF_ANIM": "on", "USE_KAGGLE": "off"}
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(generate_short, "hf_animate_scenes_batch",
                                  return_value=[None, None, None]):
            result, _t = generate_short._animate_batch(self._items(), "tmp", 5.0)
        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
