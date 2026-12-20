# -*- coding: utf-8 -*-
"""Параллельное оживление сцен HF (ROADMAP, Фаза 2 «Ускорение пайплайна»).

Проверяем hf_animate_scenes_batch с ThreadPoolExecutor:
реальную параллельность (Event/Barrier), порядок результатов,
лимит воркеров HF_ANIM_PARALLEL, последовательный режим =1,
остановку новых сцен по HFQuotaExhausted (уже запущенные дожидаются,
их результаты сохраняются), дедлайн пайплайна, изоляцию исключений,
общие dead/fail_streak/last_ok и клиент на поток/Space. Без сети.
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

import gs_hf_animate  # noqa: E402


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

    def _run(self, items, retry, *, save=None, env=None, deadline_ts=None,
             clock=None):
        """Запустить hf_animate_scenes_batch с моками сетевых вызовов HF."""
        env_full = dict(self.ENV)
        env_full.update(env or {})
        if save is None:
            def save(ref, dst, token, deadline_ts=None):
                return dst
        created = self.created_clients
        created_lock = threading.Lock()

        def make_client(space, tok, **kw):
            c = mock.Mock()
            c.space = space
            c.close = mock.Mock()
            with created_lock:
                created.append(c)
            return c

        patches = [
            mock.patch.object(gs_hf_animate, "GradioHttpClient", new=make_client),
            mock.patch.object(gs_hf_animate, "_scene_with_retry", new=retry),
            mock.patch.object(gs_hf_animate, "_save_video_ref", new=save),
        ]
        if clock is not None:
            patches.append(mock.patch.object(gs_hf_animate, "time", _fake_time(clock)))
        with mock.patch.dict(os.environ, env_full, clear=False):
            if "HF_ANIM_PARALLEL" not in env_full:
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


class TestParallelExecution(_Base):
    def _measure_max_active(self, n_items, parallel):
        items = self._make_items(n_items)
        lock = threading.Lock()
        state = {"active": 0, "max": 0}
        expected = min(int(parallel or 2), 4)
        reached = threading.Event()

        def retry(client, img_path, prompt, deadline, token):
            with lock:
                state["active"] += 1
                state["max"] = max(state["max"], state["active"])
                if state["active"] >= expected:
                    reached.set()
            # Без реальной параллельности Event не взведётся и будет таймаут.
            reached.wait(timeout=2.0)
            with lock:
                state["active"] -= 1
            return {"url": "https://example.invalid/v.mp4"}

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

    def test_result_order_matches_input_order(self):
        items = self._make_items(4)
        lock = threading.Lock()
        completed = []
        others_done = threading.Event()

        def retry(client, img_path, prompt, deadline, token):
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
            return {"url": "https://example.invalid/v.mp4"}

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

        def retry(client, img_path, prompt, deadline, token):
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
            return {"url": "https://example.invalid/v.mp4"}

        out = self._run(items, retry, env={"HF_ANIM_PARALLEL": "1"})
        self.assertEqual(order, [0, 1, 2])
        self.assertEqual(max_active, 1)
        self.assertEqual(threads, {self.main_ident})
        self.assertEqual(out, [self._out(i) for i in range(3)])

    def test_each_worker_has_own_client_and_clients_are_closed(self):
        items = self._make_items(3)
        lock = threading.Lock()
        seen = {}  # thread ident -> {id(client)}
        both = threading.Event()  # ждём, пока в retry войдут оба воркера

        def retry(client, img_path, prompt, deadline, token):
            tid = threading.get_ident()
            with lock:
                seen.setdefault(tid, set()).add(id(client))
                if len(seen) >= 2:
                    both.set()
            both.wait(timeout=3.0)
            return {"url": "https://example.invalid/v.mp4"}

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


class TestQuotaAndDeadline(_Base):
    def test_quota_stops_new_scenes_and_keeps_running_results(self):
        items = self._make_items(5)
        lock = threading.Lock()
        started = []
        two = threading.Event()
        quota = threading.Event()

        def retry(client, img_path, prompt, deadline, token):
            idx = _idx(img_path)
            with lock:
                started.append(idx)
                if len(started) >= 2:
                    two.set()
            if idx == 0:
                # Источник квоты: ждём, пока вторая сцена реально стартует.
                two.wait(timeout=3.0)
                quota.set()
                raise gs_hf_animate.HFQuotaExhausted("quota ZeroGPU")
            if idx == 1:
                # Уже запущенная сцена дожидается результата и сохраняет его,
                # хотя квота уже исчерпана.
                two.wait(timeout=3.0)
                quota.wait(timeout=3.0)
                return {"url": "https://example.invalid/v.mp4"}
            return {"url": "https://example.invalid/v.mp4"}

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

        def retry(client, img_path, prompt, deadline, token):
            idx = _idx(img_path)
            with lock:
                calls.append((idx, client.space))
                if idx >= 1 and len(calls) >= 3:
                    two.set()
            if idx == 0:
                # Разведка: первый Space жив — last_ok=owner/a.
                return {"url": "https://example.invalid/v.mp4"}
            if idx == 1:
                two.wait(timeout=3.0)
                quota.set()
                raise gs_hf_animate.HFQuotaExhausted("quota ZeroGPU")
            if idx == 2:
                two.wait(timeout=3.0)
                quota.wait(timeout=3.0)
                return {"url": "https://example.invalid/v.mp4"}
            return {"url": "https://example.invalid/v.mp4"}

        out = self._run(items, retry, env={
            "HF_ANIM_PARALLEL": "2",
            "HF_I2V_SPACE": "owner/a,owner/b",
        })
        self.assertEqual(sorted(calls), [(0, "owner/a"), (1, "owner/a"), (2, "owner/a")])
        self.assertEqual(out[0], self._out(0))
        self.assertIsNone(out[1])
        self.assertEqual(out[2], self._out(2))
        self.assertEqual(out[3:], [None, None])

    def test_pipeline_deadline_stops_new_scenes(self):
        items = self._make_items(5)
        clock = _Clock(1000.0)
        lock = threading.Lock()
        started = []
        two = threading.Event()

        def retry(client, img_path, prompt, deadline, token):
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

        def retry(client, img_path, prompt, deadline, token):
            idx = _idx(img_path)
            with lock:
                called.append(idx)
            if idx == 1:
                raise RuntimeError("boom в сцене 1")
            return {"url": "https://example.invalid/v.mp4"}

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

        def retry(client, img_path, prompt, deadline, token):
            return {"url": "https://example.invalid/v.mp4"}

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

        def retry(client, img_path, prompt, deadline, token):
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

        def retry(client, img_path, prompt, deadline, token):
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

        def retry(client, img_path, prompt, deadline, token):
            idx = _idx(img_path)
            with lock:
                called.append(idx)
            if idx == 0:
                return None
            return {"url": "https://example.invalid/v.mp4"}

        out = self._run(items, retry, env={"HF_ANIM_PARALLEL": "2"})
        self.assertEqual(sorted(called), [0, 1, 2])
        self.assertIsNone(out[0])
        self.assertEqual(out[1], self._out(1))
        self.assertEqual(out[2], self._out(2))

    def test_last_ok_preferred_in_parallel_pool(self):
        items = self._make_items(4)
        lock = threading.Lock()
        attempted = []

        def retry(client, img_path, prompt, deadline, token):
            idx = _idx(img_path)
            with lock:
                attempted.append((idx, client.space))
            if client.space == "owner/a":
                return None
            return {"url": "https://example.invalid/v.mp4"}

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


if __name__ == "__main__":
    unittest.main()
