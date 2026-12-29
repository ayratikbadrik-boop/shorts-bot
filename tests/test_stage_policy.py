# -*- coding: utf-8 -*-
"""Тесты политики ретраев и таймаутов на стадию (gs_stage_policy + _run_stage)."""
import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tests._stubs import install_moviepy_stub  # noqa: E402
install_moviepy_stub()

from shorts_bot import pipeline as generate_short  # noqa: E402
from shorts_bot.infra import gs_stage_policy as policy  # noqa: E402
from shorts_bot.infra.gs_errors import ImageFrameFailed  # noqa: E402


@contextlib.contextmanager
def _stage_env(**env):
    """Чистое окружение политики: убираем все STAGE_*, затем ставим env."""
    with mock.patch.dict(os.environ, {}, clear=False):
        for key in list(os.environ):
            if key.startswith("STAGE_"):
                os.environ.pop(key, None)
        for key, value in env.items():
            os.environ[key] = str(value)
        yield


class TestPolicySettings(unittest.TestCase):
    def test_defaults(self):
        with _stage_env():
            self.assertEqual(policy.retries_for("images"), 1)
            self.assertEqual(policy.retries_for("script"), 1)
            self.assertEqual(policy.retries_for("publish"), 0)
            self.assertEqual(policy.backoff_for(1), 5.0)
            self.assertEqual(policy.backoff_for(2), 10.0)
            self.assertEqual(policy.timeout_for("images"), 0.0)
            self.assertEqual(policy.timeout_for("render_ru"), 0.0)

    def test_retries_env_values(self):
        with _stage_env(STAGE_RETRIES="3"):
            self.assertEqual(policy.retries_for("images"), 3)
            self.assertEqual(policy.retries_for("animate"), 3)
        with _stage_env(STAGE_RETRIES="0"):
            self.assertEqual(policy.retries_for("images"), 0)
        with _stage_env(STAGE_RETRIES="-2"):
            self.assertEqual(policy.retries_for("images"), 0)
        with _stage_env(STAGE_RETRIES="abc"):
            self.assertEqual(policy.retries_for("images"), 1)

    def test_publish_forced_zero_retries(self):
        with _stage_env(STAGE_RETRIES="5"):
            self.assertEqual(policy.retries_for("publish"), 0)
            self.assertEqual(policy.retries_for("PUBLISH"), 0)

    def test_backoff_grows_and_caps(self):
        with _stage_env():
            self.assertEqual(policy.backoff_for(3), 20.0)
            self.assertEqual(policy.backoff_for(4), 40.0)
            self.assertEqual(policy.backoff_for(5), 60.0)  # 80 -> cap 60
            self.assertEqual(policy.backoff_for(10), 60.0)
        with _stage_env(STAGE_RETRY_BACKOFF_SEC="1.5"):
            self.assertEqual(policy.backoff_for(1), 1.5)
            self.assertEqual(policy.backoff_for(2), 3.0)
            self.assertEqual(policy.backoff_for(3), 6.0)
        with _stage_env(STAGE_RETRY_BACKOFF_SEC="0"):
            self.assertEqual(policy.backoff_for(1), 0.0)

    def test_timeout_off_by_default(self):
        with _stage_env():
            for name in policy.STAGES:
                self.assertEqual(policy.timeout_for(name), 0.0)

    def test_timeout_specific_overrides_common(self):
        with _stage_env(STAGE_TIMEOUT_SEC="600"):
            self.assertEqual(policy.timeout_for("images"), 600.0)
            self.assertEqual(policy.timeout_for("animate"), 600.0)
        with _stage_env(STAGE_TIMEOUT_SEC="600", STAGE_TIMEOUT_IMAGES="120"):
            self.assertEqual(policy.timeout_for("images"), 120.0)
            self.assertEqual(policy.timeout_for("animate"), 600.0)
        # 0 у конкретной стадии = не задано -> берётся общий
        with _stage_env(STAGE_TIMEOUT_SEC="300", STAGE_TIMEOUT_IMAGES="0"):
            self.assertEqual(policy.timeout_for("images"), 300.0)

    def test_timeout_per_stage_env_names(self):
        names = ("script", "images", "animate", "tts",
                 "render_ru", "render_en", "publish")
        for idx, name in enumerate(names, start=1):
            with _stage_env(**{f"STAGE_TIMEOUT_{name.upper()}": str(idx)}):
                self.assertEqual(policy.timeout_for(name), float(idx))
                self.assertEqual(policy.timeout_for(name.upper()), float(idx))

    def test_settings_read_at_call_time(self):
        with _stage_env():
            self.assertEqual(policy.retries_for("images"), 1)
            os.environ["STAGE_RETRIES"] = "4"
            self.assertEqual(policy.retries_for("images"), 4)
            os.environ["STAGE_RETRIES"] = "2"
            self.assertEqual(policy.retries_for("images"), 2)
            os.environ["STAGE_TIMEOUT_SEC"] = "45"
            self.assertEqual(policy.timeout_for("images"), 45.0)
            os.environ["STAGE_TIMEOUT_IMAGES"] = "10"
            self.assertEqual(policy.timeout_for("images"), 10.0)

    def test_timeout_message_text(self):
        self.assertEqual(
            policy.timeout_message("images", 600),
            "стадия images превысила таймаут 600 с",
        )
        self.assertEqual(
            policy.timeout_message("render_en", 2.5),
            "стадия render_en превысила таймаут 2.5 с",
        )


class TestIsRetryable(unittest.TestCase):
    def test_temporary_errors_are_retryable(self):
        for exc in (OSError("net"), TimeoutError("slow"),
                    ConnectionResetError("reset"), RuntimeError("glitch")):
            self.assertTrue(policy.is_retryable(exc, "images"), repr(exc))

    def test_programming_errors_not_retryable(self):
        for exc in (ValueError("bad"), TypeError("bad"), KeyError("k"),
                    AttributeError("a"), IndexError("i"), AssertionError("x"),
                    NameError("n"), ImportError("m")):
            self.assertFalse(policy.is_retryable(exc, "images"), repr(exc))

    def test_keyboard_interrupt_and_system_exit_not_retryable(self):
        self.assertFalse(policy.is_retryable(KeyboardInterrupt(), "images"))
        self.assertFalse(policy.is_retryable(SystemExit(1), "images"))

    def test_stage_timeout_not_retryable(self):
        self.assertFalse(policy.is_retryable(policy.StageTimeout("t"), "images"))

    def test_image_frame_failed_not_retryable(self):
        exc = ImageFrameFailed(
            "Кадр 4: не удалось сгенерировать изображение (ART/HF) — "
            "публиковать заглушку нельзя")
        self.assertFalse(policy.is_retryable(exc, "images"))
        # страховка по текстовому маркеру (например, если ошибку завернули
        # в обычный RuntimeError)
        self.assertFalse(policy.is_retryable(
            RuntimeError("не удалось сгенерировать изображение"), "images"))
        # обычный RuntimeError по-прежнему повторяется
        self.assertTrue(policy.is_retryable(RuntimeError("glitch"), "images"))

    def test_budget_errors_not_retryable(self):
        self.assertFalse(policy.is_retryable(
            RuntimeError("бюджет пайплайна (1800 с) исчерпан — финальный рендер не запускаю"),
            "render_ru"))
        self.assertFalse(policy.is_retryable(
            RuntimeError("HF image: дедлайн пайплайна истёк — провайдеры не запускались"),
            "images"))
        self.assertFalse(policy.is_retryable(
            RuntimeError("SSE-поток превысил дедлайн"), "animate"))
        try:
            from shorts_bot.hf.gs_gradio_client import HFQuotaExhausted
        except Exception:  # pragma: no cover
            HFQuotaExhausted = None
        if HFQuotaExhausted is not None:
            self.assertFalse(policy.is_retryable(HFQuotaExhausted("quota"), "animate"))

    def test_skip_and_publish_exceptions_not_retryable(self):
        from shorts_bot.publish.gs_publish import PublishSkipped, VkAmbiguous
        from shorts_bot.hf.gs_hf_image import HFImageSkipped
        from shorts_bot.hf.gs_hf_animate import HFAnimSkipped
        from shorts_bot.media.gs_kaggle import KaggleSkipped
        for exc in (PublishSkipped("x"), VkAmbiguous("x"), HFImageSkipped("x"),
                    HFAnimSkipped("x"), KaggleSkipped("x")):
            self.assertFalse(policy.is_retryable(exc, "images"), repr(exc))

    def test_script_retries_only_network_errors(self):
        self.assertTrue(policy.is_retryable(OSError("conn"), "script"))
        self.assertTrue(policy.is_retryable(TimeoutError("t"), "script"))
        self.assertFalse(policy.is_retryable(RuntimeError("yandex 500"), "script"))
        self.assertFalse(policy.is_retryable(ValueError("bad"), "script"))

    def test_publish_never_retryable(self):
        self.assertFalse(policy.is_retryable(OSError("net"), "publish"))
        self.assertFalse(policy.is_retryable(RuntimeError("net"), "publish"))

    def test_non_exception_and_httpx(self):
        self.assertFalse(policy.is_retryable("boom", "images"))
        try:
            import httpx
        except Exception:  # pragma: no cover
            return
        self.assertTrue(policy.is_retryable(httpx.ConnectError("boom"), "images"))


class TestRunStageHelper(unittest.TestCase):
    def _state(self):
        return generate_short._RunState(topic="Тема", run_id="run1")

    def test_normal_path_single_call_no_sleep(self):
        st = self._state()
        fn = mock.Mock(return_value="ok")
        with _stage_env(), mock.patch.object(generate_short.time, "sleep") as sl:
            res = generate_short._run_stage(st, "images", fn)
        self.assertEqual(res, "ok")
        fn.assert_called_once_with()
        sl.assert_not_called()
        self.assertEqual(st.stage_retries, {})
        self.assertIsNone(st.stage_deadline_ts)

    def test_image_frame_failed_single_call_no_sleep(self):
        st = self._state()
        fn = mock.Mock(side_effect=ImageFrameFailed(
            "Кадр 4: не удалось сгенерировать изображение (ART/HF) — "
            "публиковать заглушку нельзя"))
        with _stage_env(STAGE_RETRIES="2", STAGE_RETRY_BACKOFF_SEC="5"), \
             mock.patch.object(generate_short.time, "sleep") as sl:
            with self.assertRaises(ImageFrameFailed):
                generate_short._run_stage(st, "images", fn)
        fn.assert_called_once_with()
        sl.assert_not_called()
        self.assertEqual(st.stage_retries, {})

    def test_retry_then_success_backoff_5_and_10(self):
        st = self._state()
        fn = mock.Mock(side_effect=[OSError("flaky1"), OSError("flaky2"), "ok"])
        err = io.StringIO()
        with _stage_env(STAGE_RETRIES="2", STAGE_RETRY_BACKOFF_SEC="5"), \
                mock.patch.object(generate_short.time, "sleep") as sl, \
                contextlib.redirect_stderr(err):
            res = generate_short._run_stage(st, "images", fn)
        self.assertEqual(res, "ok")
        self.assertEqual(fn.call_count, 3)
        self.assertEqual(sl.call_args_list, [mock.call(5.0), mock.call(10.0)])
        self.assertEqual(st.stage_retries, {"images": 2})
        text = err.getvalue()
        self.assertIn("[stage] images: ошибка (OSError: flaky1)", text)
        self.assertIn("повтор 1/2 через 5.0 с", text)
        self.assertIn("повтор 2/2 через 10.0 с", text)

    def test_exhaustion_reraises_original_and_counts_retry(self):
        st = self._state()
        fn = mock.Mock(side_effect=OSError("net down"))
        with _stage_env(STAGE_RETRIES="1", STAGE_RETRY_BACKOFF_SEC="5"), \
                mock.patch.object(generate_short.time, "sleep") as sl, \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(OSError) as ctx:
                generate_short._run_stage(st, "images", fn)
        self.assertEqual(str(ctx.exception), "net down")
        self.assertEqual(fn.call_count, 2)
        sl.assert_called_once_with(5.0)
        self.assertEqual(st.stage_retries, {"images": 1})
        self.assertIsNone(st.stage_deadline_ts)

    def test_default_retries_is_one(self):
        st = self._state()
        fn = mock.Mock(side_effect=RuntimeError("boom"))
        with _stage_env(), mock.patch.object(generate_short.time, "sleep") as sl, \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(RuntimeError):
                generate_short._run_stage(st, "render_ru", fn)
        self.assertEqual(fn.call_count, 2)
        sl.assert_called_once_with(5.0)
        self.assertEqual(st.stage_retries, {"render_ru": 1})

    def test_retries_zero_env(self):
        st = self._state()
        fn = mock.Mock(side_effect=OSError("down"))
        with _stage_env(STAGE_RETRIES="0"), \
                mock.patch.object(generate_short.time, "sleep") as sl:
            with self.assertRaises(OSError):
                generate_short._run_stage(st, "images", fn)
        fn.assert_called_once_with()
        sl.assert_not_called()
        self.assertEqual(st.stage_retries, {})

    def test_value_error_not_retried(self):
        st = self._state()
        fn = mock.Mock(side_effect=ValueError("bad"))
        with _stage_env(), mock.patch.object(generate_short.time, "sleep") as sl:
            with self.assertRaises(ValueError):
                generate_short._run_stage(st, "images", fn)
        fn.assert_called_once_with()
        sl.assert_not_called()

    def test_keyboard_interrupt_not_retried(self):
        st = self._state()
        fn = mock.Mock(side_effect=KeyboardInterrupt())
        with _stage_env(), mock.patch.object(generate_short.time, "sleep") as sl:
            with self.assertRaises(KeyboardInterrupt):
                generate_short._run_stage(st, "images", fn)
        fn.assert_called_once_with()
        sl.assert_not_called()

    def test_budget_error_not_retried(self):
        st = self._state()
        fn = mock.Mock(side_effect=RuntimeError("бюджет пайплайна (1800 с) исчерпан"))
        with _stage_env(), mock.patch.object(generate_short.time, "sleep") as sl:
            with self.assertRaises(RuntimeError):
                generate_short._run_stage(st, "render_ru", fn)
        fn.assert_called_once_with()
        sl.assert_not_called()

    def test_publish_not_retried(self):
        st = self._state()
        fn = mock.Mock(side_effect=OSError("net"))
        with _stage_env(STAGE_RETRIES="2"), \
                mock.patch.object(generate_short.time, "sleep") as sl:
            with self.assertRaises(OSError):
                generate_short._run_stage(st, "publish", fn)
        fn.assert_called_once_with()
        sl.assert_not_called()

    def test_script_network_retried_runtime_not(self):
        st = self._state()
        fn = mock.Mock(side_effect=[OSError("conn reset"), "script-ok"])
        with _stage_env(STAGE_RETRIES="1", STAGE_RETRY_BACKOFF_SEC="5"), \
                mock.patch.object(generate_short.time, "sleep") as sl, \
                contextlib.redirect_stderr(io.StringIO()):
            res = generate_short._run_stage(st, "script", fn)
        self.assertEqual(res, "script-ok")
        self.assertEqual(fn.call_count, 2)
        sl.assert_called_once_with(5.0)
        self.assertEqual(st.stage_retries, {"script": 1})

        st2 = self._state()
        fn2 = mock.Mock(side_effect=RuntimeError("yandex 500"))
        with _stage_env(STAGE_RETRIES="1"), \
                mock.patch.object(generate_short.time, "sleep") as sl2:
            with self.assertRaises(RuntimeError):
                generate_short._run_stage(st2, "script", fn2)
        fn2.assert_called_once_with()
        sl2.assert_not_called()

    def test_deadline_check_raises_clear_text(self):
        st = self._state()
        st.stage_policy_name = "images"
        st.stage_timeout_sec = 600.0
        st.stage_deadline_ts = time.time() - 1.0
        with self.assertRaises(policy.StageTimeout) as ctx:
            generate_short._check_stage_deadline(st)
        self.assertEqual(str(ctx.exception),
                         "стадия images превысила таймаут 600 с")
        # вне _run_stage (deadline None) — no-op
        st.stage_deadline_ts = None
        generate_short._check_stage_deadline(st)

    def test_timeout_post_check_raises_stage_timeout(self):
        st = self._state()
        fn = mock.Mock(return_value="ok")
        # time.time: расчёт дедлайна 1000 -> pre-check 1000 -> post-check 1601
        with _stage_env(STAGE_TIMEOUT_IMAGES="600", STAGE_RETRIES="3"), \
                mock.patch.object(generate_short.time, "time",
                                  side_effect=[1000.0, 1000.0, 1601.0]), \
                mock.patch.object(generate_short.time, "sleep") as sl:
            with self.assertRaises(policy.StageTimeout) as ctx:
                generate_short._run_stage(st, "images", fn)
        self.assertEqual(str(ctx.exception),
                         "стадия images превысила таймаут 600 с")
        fn.assert_called_once_with()
        sl.assert_not_called()
        self.assertEqual(st.stage_retries, {})
        self.assertIsNone(st.stage_deadline_ts)

    def test_timeout_cooperative_inside_stage(self):
        st = self._state()
        fn = mock.Mock(side_effect=lambda: generate_short._check_stage_deadline(st))
        with _stage_env(STAGE_TIMEOUT_IMAGES="10"), \
                mock.patch.object(generate_short.time, "time",
                                  side_effect=[1000.0, 1000.0, 1011.0]), \
                mock.patch.object(generate_short.time, "sleep") as sl:
            with self.assertRaises(policy.StageTimeout) as ctx:
                generate_short._run_stage(st, "images", fn)
        self.assertEqual(str(ctx.exception),
                         "стадия images превысила таймаут 10 с")
        fn.assert_called_once_with()
        sl.assert_not_called()

    def test_nested_run_stage_restores_deadline(self):
        st = self._state()
        st.stage_policy_name = "outer"
        st.stage_timeout_sec = 99.0
        st.stage_deadline_ts = 12345.0
        with _stage_env(STAGE_TIMEOUT_RENDER_EN="30"), \
                mock.patch.object(generate_short.time, "time", return_value=1000.0):
            generate_short._run_stage(st, "render_en", lambda: "ok")
        self.assertEqual(st.stage_policy_name, "outer")
        self.assertEqual(st.stage_timeout_sec, 99.0)
        self.assertEqual(st.stage_deadline_ts, 12345.0)


class TestCooperativeStageChecks(unittest.TestCase):
    def test_images_stage_timeout_before_first_frame(self):
        st = generate_short._RunState(
            scenes=[{"text": "a"}, {"text": "b"}], tmp_ru=tempfile.gettempdir())
        st.stage_policy_name = "images"
        st.stage_timeout_sec = 5.0
        st.stage_deadline_ts = time.time() - 1.0
        with self.assertRaises(policy.StageTimeout) as ctx:
            generate_short._stage_images(st)
        self.assertEqual(str(ctx.exception),
                         "стадия images превысила таймаут 5 с")

    def test_clips_stage_timeout_before_first_scene(self):
        st = generate_short._RunState(
            scenes=[{"text": "a"}], tmp_ru=tempfile.gettempdir())
        st.stage_policy_name = "clips"
        st.stage_timeout_sec = 7.0
        st.stage_deadline_ts = time.time() - 1.0
        with self.assertRaises(policy.StageTimeout) as ctx:
            generate_short._stage_clips(st)
        self.assertEqual(str(ctx.exception),
                         "стадия clips превысила таймаут 7 с")

    def test_publish_stage_timeout_between_platforms(self):
        st = generate_short._RunState(topic="Тема", run_id="run1", stage="publish")
        st.stage_policy_name = "publish"
        st.stage_timeout_sec = 30.0
        st.stage_deadline_ts = time.time() - 1.0
        plan = generate_short._PlatformPlan(platforms={"youtube", "vk"})
        with mock.patch.object(generate_short, "is_platform_published",
                               return_value=False):
            with self.assertRaises(policy.StageTimeout) as ctx:
                generate_short._stage_publish(st, plan)
        self.assertEqual(str(ctx.exception),
                         "стадия publish превысила таймаут 30 с")


class TestMainIntegration(unittest.TestCase):
    def _base_patches(self, overrides):
        fake_tf = mock.MagicMock()
        fake_tf.mkstemp = tempfile.mkstemp
        fake_tf.mkdtemp.return_value = "/fake/tmp_ru"
        defaults = {
            "gs_progress": mock.MagicMock(TOTAL_STEPS=9),
            "_setup_logging": mock.Mock(),
            "_check_secrets": mock.Mock(),
            "read_used_topics": mock.Mock(return_value=[]),
            "holiday_seed": mock.Mock(return_value=None),
            "_choose_topic": mock.Mock(return_value="Тема"),
            "make_video_prompt": mock.Mock(
                return_value=("story", "master", "style", "char")),
            "make_scenes": mock.Mock(return_value=[{"text": "Кадр"}]),
            "is_published": mock.Mock(return_value=False),
            "is_platform_published": mock.Mock(return_value=False),
            "record_publication": mock.Mock(),
            "topic_on_cooldown": mock.Mock(return_value=False),
            "mark_failed": mock.Mock(),
            "notify_failure": mock.Mock(),
            "notify_manual": mock.Mock(),
            "notify_success": mock.Mock(),
            "tempfile": fake_tf,
            "_pipeline_budget_sec": mock.Mock(return_value=1800),
            "_cleanup_output_videos": mock.Mock(),
            "shutil.rmtree": mock.Mock(),
            "KEEP_TMP": False,
            "save_used_topic": mock.Mock(),
            "log": mock.MagicMock(),
            # Валидация конфигурации — отдельно (tests/test_config_check.py).
            "check_config": mock.Mock(return_value=([], [])),
        }
        defaults.update(overrides)
        stack = contextlib.ExitStack()
        patched = {}
        for name, value in defaults.items():
            if "." in name:
                obj_name, attr = name.split(".", 1)
                target = getattr(generate_short, obj_name)
                patched[name] = stack.enter_context(
                    mock.patch.object(target, attr, value))
            else:
                patched[name] = stack.enter_context(
                    mock.patch.object(generate_short, name, value))
        return stack, patched

    def _run_main(self, overrides, env=None, stdout=None):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "run_summary.json")
            env_all = {"RUN_SUMMARY_PATH": path}
            if env:
                env_all.update(env)
            stack, p = self._base_patches(overrides)
            with stack, _stage_env(**env_all), \
                    contextlib.redirect_stdout(stdout or io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                rc = generate_short.main()
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        return rc, data, p

    def _ok_stages(self, **overrides):
        def _fake_publish(st, plan):
            st.published_any = True

        stages = {
            "_stage_tts": mock.Mock(),
            "_stage_qa": mock.Mock(),
            "_stage_images": mock.Mock(),
            "_stage_animate": mock.Mock(),
            "_stage_clips": mock.Mock(),
            "_stage_render_ru": mock.Mock(),
            "_stage_english": mock.Mock(),
            "_stage_thumbnails": mock.Mock(),
            "_stage_publish": mock.Mock(side_effect=_fake_publish),
        }
        stages.update(overrides)
        return stages

    def test_qa_failure_does_not_stop_publish(self):
        qa = mock.Mock(side_effect=RuntimeError("QA: тест"))
        stages = self._ok_stages(_stage_qa=qa)
        rc, data, p = self._run_main(stages)
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "ok")
        self.assertIsNone(data["error"])
        self.assertEqual(data["retries"], {})
        qa.assert_called_once()
        p["_stage_publish"].assert_called_once()

    def test_main_success_has_empty_retries(self):
        rc, data, p = self._run_main(self._ok_stages())
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["retries"], {})
        self.assertIsNone(data["error"])
        p["_stage_images"].assert_called_once()
        self.assertIn("render_ru", data["stage_durations_sec"])
        self.assertIn("render_en", data["stage_durations_sec"])

    def test_main_retry_then_success_records_retries(self):
        images = mock.Mock(side_effect=[OSError("flaky"), None])
        overrides = self._ok_stages(_stage_images=images)
        overrides["time.sleep"] = mock.Mock()
        rc, data, p = self._run_main(
            overrides,
            env={"STAGE_RETRIES": "1", "STAGE_RETRY_BACKOFF_SEC": "5"},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["retries"], {"images": 1})
        self.assertEqual(images.call_count, 2)
        p["time.sleep"].assert_called_once_with(5.0)

    def test_main_exhaustion_failed_summary(self):
        images = mock.Mock(side_effect=OSError("net down"))
        overrides = self._ok_stages(_stage_images=images)
        overrides["time.sleep"] = mock.Mock()
        rc, data, p = self._run_main(
            overrides,
            env={"STAGE_RETRIES": "1", "STAGE_RETRY_BACKOFF_SEC": "5"},
        )
        self.assertEqual(rc, 1)
        self.assertEqual(data["status"], "failed")
        self.assertEqual(data["error"], "net down")
        self.assertEqual(data["stage"], "images")
        self.assertEqual(data["retries"], {"images": 1})
        self.assertEqual(images.call_count, 2)
        p["time.sleep"].assert_called_once_with(5.0)
        p["mark_failed"].assert_called_once_with(
            data["run_id"], "images", "net down")

    def test_main_timeout_failed_summary(self):
        clock = {"t": 1000.0}

        def slow_images(st):
            clock["t"] += 100.0  # выходим за таймаут 50 с

        overrides = self._ok_stages(_stage_images=mock.Mock(side_effect=slow_images))
        overrides["_stage_animate"] = mock.Mock()
        with mock.patch.object(generate_short.time, "time",
                               side_effect=lambda: clock["t"]):
            rc, data, p = self._run_main(
                overrides, env={"STAGE_TIMEOUT_IMAGES": "50"})
        self.assertEqual(rc, 1)
        self.assertEqual(data["status"], "failed")
        self.assertEqual(data["error"],
                         "стадия images превысила таймаут 50 с")
        self.assertEqual(data["retries"], {})
        p["_stage_images"].assert_called_once()
        p["_stage_animate"].assert_not_called()

    def test_main_script_network_error_retried(self):
        # после ретрая сценарий успешен -> stage=script выход до tempfile
        make_scenes = mock.Mock(
            side_effect=[OSError("conn reset"), [{"text": "Кадр"}]])
        overrides = {
            "make_scenes": make_scenes,
            "time.sleep": mock.Mock(),
            "_early_exit_code": mock.Mock(return_value=0),
        }
        rc, data, p = self._run_main(
            overrides,
            env={"STAGE_RETRIES": "1", "STAGE_RETRY_BACKOFF_SEC": "5"},
        )
        # _early_exit_code замокан на 0 -> main выходит со _early_exit_summary
        self.assertEqual(rc, 0)
        self.assertEqual(make_scenes.call_count, 2)
        p["time.sleep"].assert_called_once_with(5.0)
        self.assertEqual(data["retries"], {"script": 1})

    def test_main_script_failure_summary_retries_empty(self):
        overrides = {"make_scenes": mock.Mock(side_effect=RuntimeError("boom"))}
        rc, data, p = self._run_main(overrides)
        self.assertEqual(rc, 1)
        self.assertEqual(data["status"], "failed")
        self.assertEqual(data["stage"], "script")
        self.assertEqual(data["error"], "boom")
        self.assertEqual(data["retries"], {})
        p["make_scenes"].assert_called_once()


if __name__ == "__main__":
    unittest.main()
