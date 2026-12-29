# -*- coding: utf-8 -*-
"""Тесты USE_KAGGLE (трёхзначная логика) и абсолютного дедлайна пайплайна."""
import contextlib
import io
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tests._stubs import install_moviepy_stub  # noqa: E402
install_moviepy_stub()

from shorts_bot import pipeline as generate_short  # noqa: E402
from shorts_bot.media import gs_api  # noqa: E402
from shorts_bot.hf import gs_hf_animate  # noqa: E402
from shorts_bot.hf import gs_hf_image  # noqa: E402
from shorts_bot.media import gs_kaggle  # noqa: E402
from shorts_bot.content import gs_llm  # noqa: E402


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


# =====================================================================
# A) USE_KAGGLE: off / on / unset
# =====================================================================

class TestUseKagglePolicy(unittest.TestCase):
    _BASE_ENV = {
        "KAGGLE_USERNAME": "user",
        "KAGGLE_KEY": "kag-key-secret-123456",
    }

    def _run_batch(self, env, hf_side_effect, kaggle_return=None,
                   t_pipeline=0.0, deadline_ts=None):
        items = [("img0.png", "prompt")]
        hf = mock.Mock(side_effect=hf_side_effect)
        kg = mock.Mock(return_value=kaggle_return)
        full_env = dict(self._BASE_ENV)
        full_env.update(env)
        with mock.patch.dict(os.environ, full_env, clear=True), \
                mock.patch.object(generate_short, "hf_animate_scenes_batch", hf), \
                mock.patch.object(generate_short, "kaggle_animate_scenes_batch", kg), \
                mock.patch.object(generate_short, "_upscale_anim",
                                  side_effect=lambda paths: paths), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            gen_short_env = (os.getenv("USE_HF_ANIM", "on") or "on").lower() == "on"
            self.assertIsNotNone(gen_short_env)
            res, tp = generate_short._animate_batch(
                items, "tmp", t_pipeline, deadline_ts=deadline_ts)
        return {"hf": hf, "kg": kg, "res": res, "tp": tp, "out": out.getvalue()}

    def test_off_with_secrets_hf_failure_never_calls_kaggle(self):
        r = self._run_batch({"USE_KAGGLE": "off"},
                            hf_side_effect=RuntimeError("hf down"),
                            kaggle_return=["k.mp4"])
        self.assertEqual(r["hf"].call_count, 1)
        self.assertEqual(r["kg"].call_count, 0)
        self.assertIsNone(r["res"])

    def test_off_with_hf_empty_never_calls_kaggle(self):
        r = self._run_batch({"USE_KAGGLE": "off"},
                            hf_side_effect=None, kaggle_return=["k.mp4"])
        # hf Mock с side_effect=None возвращает MagicMock (не список) — any
        # от MagicMock-итерации даст False/ошибку; используем явный возврат.
        self.assertEqual(r["kg"].call_count, 0)

    def test_off_variants_disable_kaggle(self):
        for val in ("0", "false", "FALSE", "no", "No", " off "):
            r = self._run_batch({"USE_KAGGLE": val},
                                hf_side_effect=RuntimeError("hf down"),
                                kaggle_return=["k.mp4"])
            self.assertEqual(r["kg"].call_count, 0, f"USE_KAGGLE={val!r}")

    def test_unset_with_secrets_hf_failure_falls_back_to_kaggle(self):
        r = self._run_batch({}, hf_side_effect=RuntimeError("hf down"),
                            kaggle_return=["k.mp4"])
        self.assertEqual(r["hf"].call_count, 1)
        self.assertEqual(r["kg"].call_count, 1)
        self.assertEqual(r["res"], ["k.mp4"])

    def test_unset_without_secrets_no_kaggle(self):
        env = {"KAGGLE_USERNAME": "", "KAGGLE_KEY": ""}
        r = self._run_batch(env, hf_side_effect=RuntimeError("hf down"),
                            kaggle_return=["k.mp4"])
        self.assertEqual(r["kg"].call_count, 0)

    def test_on_with_secrets_falls_back_to_kaggle(self):
        r = self._run_batch({"USE_KAGGLE": "on"},
                            hf_side_effect=RuntimeError("hf down"),
                            kaggle_return=["k.mp4"])
        self.assertEqual(r["kg"].call_count, 1)
        self.assertEqual(r["res"], ["k.mp4"])

    def test_on_variants_enable_kaggle(self):
        for val in ("1", "true", "YES", "On"):
            r = self._run_batch({"USE_KAGGLE": val},
                                hf_side_effect=RuntimeError("hf down"),
                                kaggle_return=["k.mp4"])
            self.assertEqual(r["kg"].call_count, 1, f"USE_KAGGLE={val!r}")

    def test_on_without_secrets_no_kaggle(self):
        env = {"USE_KAGGLE": "on", "KAGGLE_USERNAME": "", "KAGGLE_KEY": ""}
        r = self._run_batch(env, hf_side_effect=RuntimeError("hf down"),
                            kaggle_return=["k.mp4"])
        self.assertEqual(r["kg"].call_count, 0)

    def test_off_with_successful_hf_hf_still_works(self):
        hf = mock.Mock(return_value=["a0.mp4"])
        kg = mock.Mock(return_value=["k.mp4"])
        env = dict(self._BASE_ENV, USE_KAGGLE="off")
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(generate_short, "hf_animate_scenes_batch", hf), \
                mock.patch.object(generate_short, "kaggle_animate_scenes_batch", kg), \
                mock.patch.object(generate_short, "_upscale_anim",
                                  side_effect=lambda paths: paths), \
                contextlib.redirect_stdout(io.StringIO()):
            res, _ = generate_short._animate_batch([("i.svg", "p")], "tmp", 0.0)
        self.assertEqual(res, ["a0.mp4"])
        self.assertEqual(hf.call_count, 1)
        self.assertEqual(kg.call_count, 0)

    def test_use_hf_off_on_with_secrets_runs_kaggle_only(self):
        r = self._run_batch({"USE_HF_ANIM": "off", "USE_KAGGLE": "on"},
                            hf_side_effect=AssertionError("HF must not run"),
                            kaggle_return=["k.mp4"])
        self.assertEqual(r["hf"].call_count, 0)
        self.assertEqual(r["kg"].call_count, 1)
        self.assertEqual(r["res"], ["k.mp4"])

    def test_use_hf_off_off_and_unset_runs_nothing(self):
        for val in ("off", "0", "false", "no"):
            r = self._run_batch({"USE_HF_ANIM": "off", "USE_KAGGLE": val},
                                hf_side_effect=AssertionError("HF must not run"),
                                kaggle_return=["k.mp4"])
            self.assertEqual(r["hf"].call_count, 0, val)
            self.assertEqual(r["kg"].call_count, 0, val)
            self.assertIn("Оживление отключено", r["out"])

    def test_mode_label(self):
        for val, expected in (("off", "off"), ("0", "off"), ("no", "off"),
                              ("on", "on"), ("1", "on"), (None, "auto"),
                              ("", "auto"), ("auto", "auto")):
            env = {} if val is None else {"USE_KAGGLE": val}
            with mock.patch.dict(os.environ, env, clear=False):
                if val is None:
                    os.environ.pop("USE_KAGGLE", None)
                self.assertEqual(generate_short._kaggle_mode_label(), expected)


# =====================================================================
# B) Абсолютный дедлайн: gs_api
# =====================================================================

class TestFluxSafeDeadline(unittest.TestCase):
    def tearDown(self):
        gs_api.set_pipeline_deadline(None)

    def test_past_deadline_no_network_calls(self):
        clock = _Clock(1000.0)
        with mock.patch.object(gs_api, "time", _fake_time(clock)), \
                mock.patch.object(gs_api, "hf_image_enabled", return_value=True), \
                mock.patch.object(gs_api, "_translate_prompt_en") as tr, \
                mock.patch.object(gs_api, "_hf_space_image") as space, \
                mock.patch.object(gs_api, "_hf_image") as hf, \
                mock.patch.object(gs_api, "_yandex_flux") as ya, \
                contextlib.redirect_stdout(io.StringIO()):
            out = gs_api._flux_safe("кот", "m", "s", label="кадр",
                                    deadline_ts=999.0)
        self.assertIsNone(out)
        tr.assert_not_called()
        space.assert_not_called()
        hf.assert_not_called()
        ya.assert_not_called()

    def test_soon_deadline_below_margin_no_network_calls(self):
        clock = _Clock(1000.0)
        with mock.patch.object(gs_api, "time", _fake_time(clock)), \
                mock.patch.object(gs_api, "hf_image_enabled", return_value=True), \
                mock.patch.object(gs_api, "_translate_prompt_en") as tr, \
                mock.patch.object(gs_api, "_hf_space_image") as space, \
                mock.patch.object(gs_api, "_hf_image") as hf, \
                mock.patch.object(gs_api, "_yandex_flux") as ya, \
                contextlib.redirect_stdout(io.StringIO()):
            out = gs_api._flux_safe("кот", deadline_ts=1004.0)
        self.assertIsNone(out)
        tr.assert_not_called()
        space.assert_not_called()
        hf.assert_not_called()
        ya.assert_not_called()

    def test_hf_space_failure_near_deadline_stops_fallbacks(self):
        clock = _Clock(1000.0)
        deadline = 1020.0

        def space_fail(*a, **kw):
            clock.now = 1015.0  # остаток 5 с < 8 с
            raise RuntimeError("space timeout")

        with mock.patch.object(gs_api, "time", _fake_time(clock)), \
                mock.patch.object(gs_api, "hf_image_enabled", return_value=True), \
                mock.patch.object(gs_api, "HF_TOKEN", "hf_test_secret"), \
                mock.patch.object(gs_api, "_translate_prompt_en",
                                  return_value="cat") as tr, \
                mock.patch.object(gs_api, "_hf_space_image",
                                  side_effect=space_fail) as space, \
                mock.patch.object(gs_api, "_hf_image") as hf, \
                mock.patch.object(gs_api, "_yandex_flux") as ya, \
                contextlib.redirect_stdout(io.StringIO()):
            out = gs_api._flux_safe("кот", label="кадр", deadline_ts=deadline)
        self.assertIsNone(out)
        self.assertEqual(space.call_count, 1)
        self.assertEqual(tr.call_count, 1)
        self.assertEqual(hf.call_count, 0)
        self.assertEqual(ya.call_count, 0)
        self.assertEqual(space.call_args.kwargs.get("deadline_ts"), deadline)

    def test_hf_image_failure_past_deadline_no_yandex(self):
        clock = _Clock(1000.0)
        deadline = 1100.0

        def hf_fail(*a, **kw):
            clock.now = 1200.0
            raise RuntimeError("hf down")

        with mock.patch.object(gs_api, "time", _fake_time(clock)), \
                mock.patch.object(gs_api, "hf_image_enabled", return_value=False), \
                mock.patch.object(gs_api, "GEN_BACKEND", "hf"), \
                mock.patch.object(gs_api, "_hf_image",
                                  side_effect=hf_fail) as hf, \
                mock.patch.object(gs_api, "_yandex_flux") as ya, \
                contextlib.redirect_stdout(io.StringIO()):
            out = gs_api._flux_safe("кот", deadline_ts=deadline)
        self.assertIsNone(out)
        self.assertEqual(hf.call_count, 1)
        self.assertEqual(hf.call_args.kwargs.get("deadline_ts"), deadline)
        self.assertEqual(ya.call_count, 0)

    def test_yandex_gets_deadline_kwarg(self):
        clock = _Clock(1000.0)
        with mock.patch.object(gs_api, "time", _fake_time(clock)), \
                mock.patch.object(gs_api, "hf_image_enabled", return_value=False), \
                mock.patch.object(gs_api, "GEN_BACKEND", "yandex"), \
                mock.patch.object(gs_api, "_yandex_flux",
                                  return_value=b"art") as ya, \
                contextlib.redirect_stdout(io.StringIO()):
            out = gs_api._flux_safe("кот", deadline_ts=1100.0)
        self.assertEqual(out, b"art")
        self.assertEqual(ya.call_args.kwargs.get("deadline_ts"), 1100.0)

    def test_art_cascade_total_budget_not_exceeded(self):
        clock = _Clock(1000.0)
        seen = []

        def ya_fail(p, m, s, **kw):
            seen.append(kw.get("deadline_ts"))
            clock.now += 60.0
            raise RuntimeError("yandex 500")

        with mock.patch.object(gs_api, "time", _fake_time(clock)), \
                mock.patch.object(gs_api, "GEN_BACKEND", "yandex"), \
                mock.patch.object(gs_api, "HF_TOKEN", ""), \
                mock.patch.dict(os.environ, {"ART_TOTAL_BUDGET_SEC": "100"}), \
                mock.patch.object(gs_api, "_yandex_flux",
                                  side_effect=ya_fail) as ya, \
                mock.patch.object(gs_api, "_hf_image") as hf, \
                contextlib.redirect_stdout(io.StringIO()):
            out = gs_api._flux_safe("кот", "m", "s", label="кадр",
                                    deadline_ts=5000.0)
        self.assertIsNone(out)
        # бюджет каскада 100 с: после двух вариантов по 60 с третий не стартует
        self.assertEqual(ya.call_count, 2)
        self.assertEqual(seen, [1100.0, 1100.0])
        hf.assert_not_called()

    def test_art_cascade_default_budget_is_hard_deadline(self):
        clock = _Clock(1000.0)
        seen = []

        def ya_fail(p, m, s, **kw):
            seen.append(kw.get("deadline_ts"))
            clock.now += 210.0
            raise RuntimeError("yandex 500")

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ART_TOTAL_BUDGET_SEC", None)
            with mock.patch.object(gs_api, "time", _fake_time(clock)), \
                    mock.patch.object(gs_api, "GEN_BACKEND", "yandex"), \
                    mock.patch.object(gs_api, "HF_TOKEN", ""), \
                    mock.patch.object(gs_api, "_yandex_flux",
                                      side_effect=ya_fail) as ya, \
                    mock.patch.object(gs_api, "_hf_image") as hf, \
                    contextlib.redirect_stdout(io.StringIO()):
                out = gs_api._flux_safe("кот")
        self.assertIsNone(out)
        # дефолтный бюджет = HARD_DEADLINE_SEC = 420 с: 2×210 = 420 —
        # после второго отказа ART-бюджет исчерпан, третий вариант не стартует
        self.assertEqual(ya.call_count, 2)
        self.assertEqual(seen, [1420.0, 1420.0])
        hf.assert_not_called()

    def test_module_pipeline_deadline_used_when_kwarg_absent(self):
        clock = _Clock(2000.0)
        gs_api.set_pipeline_deadline(1900.0)
        with mock.patch.object(gs_api, "time", _fake_time(clock)), \
                mock.patch.object(gs_api, "hf_image_enabled", return_value=False), \
                mock.patch.object(gs_api, "_hf_image") as hf, \
                mock.patch.object(gs_api, "_yandex_flux") as ya, \
                contextlib.redirect_stdout(io.StringIO()):
            out = gs_api._flux_safe("кот")
        self.assertIsNone(out)
        hf.assert_not_called()
        ya.assert_not_called()


class TestHfImageDeadline(unittest.TestCase):
    def test_past_deadline_raises_without_provider_calls(self):
        cls = mock.Mock()
        with mock.patch.object(gs_api, "HF_TOKEN", "hf_test_token_secret"), \
                mock.patch.dict(sys.modules, {
                    "huggingface_hub": types.SimpleNamespace(
                        InferenceClient=cls)}), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError) as cm:
                gs_api._hf_image("cat", deadline_ts=1.0)
        cls.assert_not_called()
        self.assertIn("дедлайн", str(cm.exception))

    def test_expiring_deadline_breaks_after_first_provider(self):
        clock = _Clock(1000.0)
        inst = mock.Mock()

        def fail(*a, **kw):
            clock.now = 1050.0
            raise RuntimeError("provider down")

        inst.text_to_image.side_effect = fail
        cls = mock.Mock(return_value=inst)
        with mock.patch.object(gs_api, "time", _fake_time(clock)), \
                mock.patch.object(gs_api, "HF_TOKEN", "hf_test_token_secret"), \
                mock.patch.dict(sys.modules, {
                    "huggingface_hub": types.SimpleNamespace(
                        InferenceClient=cls)}), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError):
                gs_api._hf_image("cat", deadline_ts=1030.0)
        self.assertEqual(cls.call_count, 1)
        timeout = cls.call_args.kwargs.get("timeout")
        self.assertGreaterEqual(timeout, 15.0)
        self.assertLessEqual(timeout, 30.0)

    def test_no_deadline_uses_total_cap(self):
        # M4: без deadline пайплайна откат всё равно ограничен общим
        # пределом HF_IMAGE_TOTAL_TIMEOUT_SEC (по умолчанию 120 с).
        clock = _Clock(1000.0)
        inst = mock.Mock()
        inst.text_to_image.side_effect = RuntimeError("down")
        cls = mock.Mock(return_value=inst)
        with mock.patch.object(gs_api, "time", _fake_time(clock)), \
                mock.patch.object(gs_api, "HF_TOKEN", "hf_test_token_secret"), \
                mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.dict(sys.modules, {
                    "huggingface_hub": types.SimpleNamespace(
                        InferenceClient=cls)}), \
                contextlib.redirect_stdout(io.StringIO()):
            os.environ.pop("HF_IMAGE_TOTAL_TIMEOUT_SEC", None)
            with self.assertRaises(RuntimeError):
                gs_api._hf_image("cat")
        self.assertEqual(cls.call_count, len(gs_api.HF_IMG_PROVIDERS))
        self.assertLessEqual(
            cls.call_args.kwargs.get("timeout"),
            gs_api._HF_IMAGE_TOTAL_TIMEOUT_SEC)

    def test_total_timeout_env_override_allows_180s(self):
        clock = _Clock(1000.0)
        inst = mock.Mock()
        inst.text_to_image.side_effect = RuntimeError("down")
        cls = mock.Mock(return_value=inst)
        env = {"HF_IMAGE_TOTAL_TIMEOUT_SEC": "600"}
        with mock.patch.object(gs_api, "time", _fake_time(clock)), \
                mock.patch.object(gs_api, "HF_TOKEN", "hf_test_token_secret"), \
                mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.dict(sys.modules, {
                    "huggingface_hub": types.SimpleNamespace(
                        InferenceClient=cls)}), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError):
                gs_api._hf_image("cat")
        self.assertEqual(cls.call_count, len(gs_api.HF_IMG_PROVIDERS))
        self.assertEqual(cls.call_args.kwargs.get("timeout"), 180)

    def test_total_timeout_stops_providers_early(self):
        # M4: провайдеры не перебираются дольше общего предела отката.
        clock = _Clock(1000.0)
        inst = mock.Mock()

        def fail(*a, **kw):
            clock.now += 50.0
            raise RuntimeError("down")

        inst.text_to_image.side_effect = fail
        cls = mock.Mock(return_value=inst)
        env = {"HF_IMAGE_TOTAL_TIMEOUT_SEC": "120"}
        with mock.patch.object(gs_api, "time", _fake_time(clock)), \
                mock.patch.object(gs_api, "HF_TOKEN", "hf_test_token_secret"), \
                mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.dict(sys.modules, {
                    "huggingface_hub": types.SimpleNamespace(
                        InferenceClient=cls)}), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError):
                gs_api._hf_image("cat")
        # 1000→1050→1100→1150: после третьего остаток 20 с ≥ 15 —
        # четвёртый ещё запускается; при пороге 15 с лишнего не будет.
        self.assertLessEqual(cls.call_count, len(gs_api.HF_IMG_PROVIDERS))
        self.assertGreaterEqual(cls.call_count, 2)

class TestLlmDeadline(unittest.TestCase):
    def test_gpt_past_deadline_raises_without_calls(self):
        with mock.patch.object(gs_llm, "GEN_BACKEND", "hf"), \
                mock.patch.object(gs_llm, "_hf_gpt") as hf, \
                mock.patch.object(gs_llm, "_yandex_gpt") as yx, \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError) as cm:
                gs_llm.gpt("s", "p", deadline_ts=1.0)
        self.assertIn("дедлайн", str(cm.exception))
        hf.assert_not_called()
        yx.assert_not_called()

    def test_gpt_no_fallback_after_deadline_expired(self):
        clock = _Clock(1000.0)

        def hf_fail(*a, **kw):
            clock.now = 1050.0
            raise RuntimeError("hf down")

        with mock.patch.object(gs_llm, "time", _fake_time(clock)), \
                mock.patch.object(gs_llm, "GEN_BACKEND", "hf"), \
                mock.patch.object(gs_llm, "_hf_gpt", side_effect=hf_fail) as hf, \
                mock.patch.object(gs_llm, "_yandex_gpt") as yx, \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError):
                gs_llm.gpt("s", "p", deadline_ts=1020.0)
        self.assertEqual(hf.call_count, 1)
        yx.assert_not_called()
        self.assertEqual(hf.call_args.kwargs.get("deadline_ts"), 1020.0)

    def test_yandex_primary_no_hf_fallback_after_deadline(self):
        clock = _Clock(1000.0)

        def yx_fail(*a, **kw):
            clock.now = 1050.0
            raise RuntimeError("yx down")

        with mock.patch.object(gs_llm, "time", _fake_time(clock)), \
                mock.patch.object(gs_llm, "GEN_BACKEND", "yandex"), \
                mock.patch.object(gs_llm, "HF_TOKEN", "hf_test_token_secret"), \
                mock.patch.object(gs_llm, "_yandex_gpt",
                                  side_effect=yx_fail) as yx, \
                mock.patch.object(gs_llm, "_hf_gpt") as hf, \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError):
                gs_llm.gpt("s", "p", deadline_ts=1020.0)
        self.assertEqual(yx.call_count, 1)
        hf.assert_not_called()

    def test_hf_gpt_past_deadline_no_post(self):
        clock = _Clock(1000.0)
        with contextlib.ExitStack() as st:
            st.enter_context(mock.patch.object(gs_llm, "HF_TOKEN",
                                               "hf_test_token"))
            st.enter_context(mock.patch.object(gs_llm, "time",
                                               _fake_time(clock)))
            post = st.enter_context(mock.patch.object(gs_llm.requests, "post"))
            st.enter_context(contextlib.redirect_stdout(io.StringIO()))
            with self.assertRaises(RuntimeError) as cm:
                gs_llm._hf_gpt("s", "u", 100, 0.5, False, deadline_ts=999.0)
        post.assert_not_called()
        self.assertIn("дедлайн", str(cm.exception))

    def test_hf_gpt_clamps_timeout_and_stops_retry_at_deadline(self):
        clock = _Clock(1000.0)
        import requests

        def fake_post(url, headers=None, json=None, timeout=None):
            clock.now = 1050.0
            raise requests.RequestException("net down")

        fake = types.SimpleNamespace(time=clock.time,
                                     sleep=mock.Mock())
        with contextlib.ExitStack() as st:
            st.enter_context(mock.patch.object(gs_llm, "HF_TOKEN",
                                               "hf_test_token"))
            st.enter_context(mock.patch.object(gs_llm, "time", fake))
            post = st.enter_context(mock.patch.object(
                gs_llm.requests, "post", side_effect=fake_post))
            st.enter_context(contextlib.redirect_stdout(io.StringIO()))
            with self.assertRaises(RuntimeError) as cm:
                gs_llm._hf_gpt("s", "u", 100, 0.5, False, deadline_ts=1020.0)
        self.assertEqual(post.call_count, 1)
        self.assertLessEqual(post.call_args.kwargs.get("timeout"), 20.0)
        self.assertGreaterEqual(post.call_args.kwargs.get("timeout"), 1.0)
        self.assertIn("дедлайн", str(cm.exception))
        fake.sleep.assert_not_called()


# =====================================================================
# B) gs_hf_image / gs_hf_animate / gs_kaggle
# =====================================================================

class TestHfSpaceImageDeadline(unittest.TestCase):
    _ENV = {
        "USE_HF_IMAGE": "on",
        "HF_IMAGE_SPACE": "owner/name",
        "HF_TOKEN": "SECRET",
        "HF_IMAGE_RETRY": "0",
        "HF_IMAGE_RETRY_DELAY": "0",
    }

    def setUp(self):
        gs_hf_image.reset_hf_image_state()

    def tearDown(self):
        gs_hf_image.reset_hf_image_state()

    def test_generate_past_deadline_no_client(self):
        with mock.patch.dict(os.environ, self._ENV, clear=False), \
                mock.patch.object(gs_hf_image, "HFImageClient") as cls:
            with self.assertRaises(RuntimeError) as cm:
                gs_hf_image.generate("кот", deadline_ts=1.0)
        cls.assert_not_called()
        self.assertIn("дедлайн", str(cm.exception))

    def test_download_past_deadline_no_open(self):
        with mock.patch.object(gs_hf_image, "_SAFE_OPENER") as opener:
            with self.assertRaises(RuntimeError) as cm:
                gs_hf_image._download_image_bytes(
                    "https://owner-name.hf.space/x.png", "SECRET",
                    {"owner-name.hf.space"}, deadline_ts=1.0)
        opener.open.assert_not_called()
        self.assertIn("дедлайн", str(cm.exception))


class TestAnimateDeadlines(unittest.TestCase):
    def test_animate_batch_past_deadline_calls_nothing(self):
        hf = mock.Mock(return_value=["a.mp4"])
        kg = mock.Mock(return_value=["k.mp4"])
        env = {"USE_HF_ANIM": "on", "USE_KAGGLE": "on",
               "KAGGLE_USERNAME": "u", "KAGGLE_KEY": "kag-key-secret"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(generate_short, "hf_animate_scenes_batch", hf), \
                mock.patch.object(generate_short, "kaggle_animate_scenes_batch", kg), \
                mock.patch.object(generate_short, "_upscale_anim",
                                  side_effect=lambda p: p), \
                contextlib.redirect_stdout(io.StringIO()):
            res, tp = generate_short._animate_batch(
                [("i.png", "p")], "tmp", 10.0, deadline_ts=1.0)
        hf.assert_not_called()
        kg.assert_not_called()
        self.assertIsNone(res)
        self.assertEqual(tp, 10.0)

    def test_animate_batch_soon_deadline_calls_nothing(self):
        import time as _t
        hf = mock.Mock(return_value=["a.mp4"])
        kg = mock.Mock(return_value=["k.mp4"])
        env = {"USE_HF_ANIM": "on", "USE_KAGGLE": "on",
               "KAGGLE_USERNAME": "u", "KAGGLE_KEY": "kag-key-secret"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(generate_short, "hf_animate_scenes_batch", hf), \
                mock.patch.object(generate_short, "kaggle_animate_scenes_batch", kg), \
                mock.patch.object(generate_short, "_upscale_anim",
                                  side_effect=lambda p: p), \
                contextlib.redirect_stdout(io.StringIO()):
            res, _ = generate_short._animate_batch(
                [("i.png", "p")], "tmp", 0.0, deadline_ts=_t.time() + 2.0)
        hf.assert_not_called()
        kg.assert_not_called()
        self.assertIsNone(res)

    def test_animate_batch_hf_time_does_not_extend_deadline(self):
        clock = _Clock(1000.0)

        def hf_fail(*a, **kw):
            clock.now = 1060.0
            raise RuntimeError("hf down")

        hf = mock.Mock(side_effect=hf_fail)
        kg = mock.Mock(return_value=["k.mp4"])
        env = {"USE_HF_ANIM": "on", "USE_KAGGLE": "on",
               "KAGGLE_USERNAME": "u", "KAGGLE_KEY": "kag-key-secret"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(generate_short, "time", _fake_time(clock)), \
                mock.patch.object(generate_short, "hf_animate_scenes_batch", hf), \
                mock.patch.object(generate_short, "kaggle_animate_scenes_batch", kg), \
                mock.patch.object(generate_short, "_upscale_anim",
                                  side_effect=lambda p: p), \
                contextlib.redirect_stdout(io.StringIO()):
            res, tp = generate_short._animate_batch(
                [("i.png", "p")], "tmp", 0.0, deadline_ts=1050.0)
        self.assertEqual(hf.call_count, 1)
        kg.assert_not_called()
        self.assertIsNone(res)
        # С абсолютным дедлайном t_pipeline не растёт: дедлайн остаётся
        # привязан к старту пайплайна, остаток до него не увеличился.
        self.assertEqual(tp, 0.0)
        self.assertEqual(1050.0 - tp, 1050.0)

    def test_animate_batch_success_hf_time_does_not_grow_t_pipeline(self):
        clock = _Clock(1000.0)

        def hf_ok(*a, **kw):
            clock.now = 1040.0
            return ["a0.mp4"]

        hf = mock.Mock(side_effect=hf_ok)
        kg = mock.Mock(return_value=["k.mp4"])
        env = {"USE_HF_ANIM": "on", "USE_KAGGLE": "on",
               "KAGGLE_USERNAME": "u", "KAGGLE_KEY": "kag-key-secret"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(generate_short, "time", _fake_time(clock)), \
                mock.patch.object(generate_short, "hf_animate_scenes_batch", hf), \
                mock.patch.object(generate_short, "kaggle_animate_scenes_batch", kg), \
                mock.patch.object(generate_short, "_upscale_anim",
                                  side_effect=lambda p: p), \
                contextlib.redirect_stdout(io.StringIO()):
            res, tp = generate_short._animate_batch(
                [("i.png", "p")], "tmp", 0.0, deadline_ts=1100.0)
        self.assertEqual(res, ["a0.mp4"])
        self.assertEqual(tp, 0.0)
        self.assertEqual(1100.0 - tp, 1100.0)

    def test_animate_batch_kaggle_time_does_not_grow_t_pipeline(self):
        clock = _Clock(1000.0)

        def kg_ok(*a, **kw):
            clock.now = 1030.0
            return ["k.mp4"]

        hf = mock.Mock(side_effect=RuntimeError("hf down"))
        kg = mock.Mock(side_effect=kg_ok)
        env = {"USE_HF_ANIM": "on", "USE_KAGGLE": "on",
               "KAGGLE_USERNAME": "u", "KAGGLE_KEY": "kag-key-secret"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(generate_short, "time", _fake_time(clock)), \
                mock.patch.object(generate_short, "hf_animate_scenes_batch", hf), \
                mock.patch.object(generate_short, "kaggle_animate_scenes_batch", kg), \
                mock.patch.object(generate_short, "_upscale_anim",
                                  side_effect=lambda p: p), \
                contextlib.redirect_stdout(io.StringIO()):
            res, tp = generate_short._animate_batch(
                [("i.png", "p")], "tmp", 0.0, deadline_ts=1100.0)
        self.assertEqual(res, ["k.mp4"])
        self.assertEqual(kg.call_count, 1)
        self.assertEqual(tp, 0.0)
        self.assertEqual(1100.0 - tp, 1100.0)

    def test_animate_batch_without_deadline_keeps_legacy_budget_reset(self):
        clock = _Clock(1000.0)

        def hf_fail(*a, **kw):
            clock.now = 1025.0
            raise RuntimeError("hf down")

        hf = mock.Mock(side_effect=hf_fail)
        kg = mock.Mock(return_value=["k.mp4"])
        env = {"USE_HF_ANIM": "on", "USE_KAGGLE": "on",
               "KAGGLE_USERNAME": "u", "KAGGLE_KEY": "kag-key-secret"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(generate_short, "time", _fake_time(clock)), \
                mock.patch.object(generate_short, "hf_animate_scenes_batch", hf), \
                mock.patch.object(generate_short, "kaggle_animate_scenes_batch", kg), \
                mock.patch.object(generate_short, "_upscale_anim",
                                  side_effect=lambda p: p), \
                contextlib.redirect_stdout(io.StringIO()):
            res, tp = generate_short._animate_batch(
                [("i.png", "p")], "tmp", 0.0)
        self.assertEqual(res, ["k.mp4"])
        self.assertIsNotNone(tp)
        self.assertGreaterEqual(tp, 1025.0)

    def test_animate_batch_passes_deadline_to_fallback_kaggle(self):
        clock = _Clock(1000.0)
        hf = mock.Mock(side_effect=RuntimeError("hf down"))
        kg = mock.Mock(return_value=["k.mp4"])
        env = {"USE_HF_ANIM": "on", "USE_KAGGLE": "on",
               "KAGGLE_USERNAME": "u", "KAGGLE_KEY": "kag-key-secret"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(generate_short, "time", _fake_time(clock)), \
                mock.patch.object(generate_short, "hf_animate_scenes_batch", hf), \
                mock.patch.object(generate_short, "kaggle_animate_scenes_batch", kg), \
                mock.patch.object(generate_short, "_upscale_anim",
                                  side_effect=lambda p: p), \
                contextlib.redirect_stdout(io.StringIO()):
            res, tp = generate_short._animate_batch(
                [("i.png", "p")], "tmp", 0.0, deadline_ts=1100.0)
        self.assertEqual(res, ["k.mp4"])
        self.assertEqual(kg.call_count, 1)
        self.assertEqual(kg.call_args.kwargs.get("deadline_ts"), 1100.0)
        self.assertEqual(hf.call_args.kwargs.get("deadline_ts"), 1100.0)
        self.assertEqual(tp, 0.0)

    def test_hf_animate_batch_past_deadline_skipped(self):
        with mock.patch.object(gs_hf_animate, "GradioHttpClient") as cls:
            with self.assertRaises(gs_hf_animate.HFAnimSkipped) as cm:
                gs_hf_animate.hf_animate_scenes_batch(
                    [("missing.png", "p")], "tmp", deadline_ts=1.0)
        cls.assert_not_called()
        self.assertIn("дедлайн", str(cm.exception))

    def test_hf_animate_batch_clamps_scene_deadline(self):
        clock = _Clock(1000.0)
        client = mock.Mock()
        env = {"HF_I2V_SPACE": "owner/space", "HF_TOKEN": "SECRET",
               "HF_ANIM_DEADLINE_SEC": "600"}
        import shutil as _shutil
        td = tempfile.mkdtemp()
        try:
            with mock.patch.dict(os.environ, env, clear=False), \
                    mock.patch.object(gs_hf_animate, "time", _fake_time(clock)), \
                    mock.patch.object(gs_hf_animate, "GradioHttpClient",
                                      return_value=client) as cls, \
                    mock.patch.object(gs_hf_animate, "_scene_with_retry",
                                      return_value=None) as retry:
                out = gs_hf_animate.hf_animate_scenes_batch(
                    [(__file__, "p")], td, deadline_ts=1016.0)
        finally:
            _shutil.rmtree(td, ignore_errors=True)
        self.assertEqual(out, [None])
        self.assertEqual(cls.call_count, 1)
        self.assertEqual(retry.call_count, 1)
        scene_deadline = retry.call_args.args[3]
        self.assertLessEqual(scene_deadline, 1016.0)
        self.assertGreater(scene_deadline, 1000.0)

    def test_kaggle_past_deadline_skipped(self):
        with mock.patch.object(gs_kaggle, "_api") as api, \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(gs_kaggle.KaggleSkipped) as cm:
                gs_kaggle.animate_scenes_batch(
                    [("i.png", "p")], "tmp", deadline_ts=1.0)
        api.assert_not_called()
        self.assertIn("дедлайн", str(cm.exception))

    def test_kaggle_soon_deadline_skipped(self):
        import time as _t
        with mock.patch.object(gs_kaggle, "_api") as api, \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(gs_kaggle.KaggleSkipped) as cm:
                gs_kaggle.animate_scenes_batch(
                    [("i.png", "p")], "tmp", deadline_ts=_t.time() + 30.0)
        api.assert_not_called()
        self.assertIn("дедлайн", str(cm.exception))


# =====================================================================
# B) generate_short: стадии
# =====================================================================

class TestStageDeadlines(unittest.TestCase):
    @staticmethod
    def _state(**kw):
        base = dict(topic="Тема", run_id="run", scenes=[{"text": "a"}],
                    tmp_ru="tmp", master="m", style="s", char="c",
                    t_pipeline=1000.0, budget_sec=120, clips=[])
        base.update(kw)
        return generate_short._RunState(**base)

    def test_stage_images_expired_no_prepare(self):
        clock = _Clock(5000.0)
        st = self._state(scenes=[{"text": "a", "prompt": "p"}])
        with mock.patch.object(generate_short, "time", _fake_time(clock)), \
                mock.patch.object(generate_short, "_prepare_image") as prep, \
                mock.patch.object(generate_short, "log", mock.MagicMock()), \
                contextlib.redirect_stdout(io.StringIO()):
            generate_short._stage_images(st)
        prep.assert_not_called()
        self.assertEqual(st.items_ru, [])
        self.assertIsNone(gs_api.get_pipeline_deadline())

    def test_stage_images_passes_deadline_and_resets_global(self):
        clock = _Clock(1000.0)
        st = self._state(scenes=[{"text": "a", "prompt": "p"}])
        with mock.patch.object(generate_short, "time", _fake_time(clock)), \
                mock.patch.object(generate_short, "_prepare_image",
                                  return_value="img0.png") as prep, \
                mock.patch.object(generate_short, "log", mock.MagicMock()), \
                contextlib.redirect_stdout(io.StringIO()):
            generate_short._stage_images(st)
        self.assertEqual(prep.call_count, 1)
        self.assertEqual(prep.call_args.kwargs.get("deadline_ts"), 1120.0)
        self.assertEqual(st.items_ru, [("img0.png", "p, m, s")])
        self.assertIsNone(gs_api.get_pipeline_deadline())

    def test_stage_clips_expired_no_make_clip(self):
        clock = _Clock(5000.0)
        st = self._state(scenes=[{"text": "a"}])
        with mock.patch.object(generate_short, "time", _fake_time(clock)), \
                mock.patch.object(generate_short, "make_clip") as mk, \
                mock.patch.object(generate_short, "build_anim_clip") as ba, \
                mock.patch.object(generate_short, "log", mock.MagicMock()), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError) as cm:
                generate_short._stage_clips(st)
        mk.assert_not_called()
        ba.assert_not_called()
        self.assertIn("бюджет пайплайна исчерпан", str(cm.exception))
        self.assertIsNone(gs_api.get_pipeline_deadline())

    def test_stage_render_expired_raises_and_skips_render(self):
        clock = _Clock(5000.0)
        st = self._state(scenes=[{"text": "a"}], clips=[mock.Mock()])
        with mock.patch.object(generate_short, "time", _fake_time(clock)), \
                mock.patch.object(generate_short, "run_dir",
                                  return_value=Path("/fake/runs")), \
                mock.patch.object(generate_short, "stage_done",
                                  return_value=False), \
                mock.patch.object(generate_short, "assemble_and_render") as ar, \
                mock.patch.object(generate_short, "shutil") as shutil_m, \
                mock.patch.object(generate_short, "mark_stage") as mark, \
                mock.patch.object(generate_short, "make_thumbnail") as thumb, \
                mock.patch.object(generate_short, "make_title",
                                  return_value="T"), \
                mock.patch.object(generate_short, "make_hashtags",
                                  return_value="#t"), \
                mock.patch.object(generate_short, "log", mock.MagicMock()), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError) as cm:
                generate_short._stage_render_ru(st)
        ar.assert_not_called()
        shutil_m.copyfile.assert_not_called()
        mark.assert_not_called()
        thumb.assert_not_called()
        self.assertIn("рендер", str(cm.exception))

    def test_stage_render_expires_during_render_skips_thumbnail(self):
        clock = _Clock(1000.0)

        def slow_render(*a, **kw):
            clock.now = 1200.0

        st = self._state(scenes=[{"text": "a"}], clips=[mock.Mock()])
        with mock.patch.object(generate_short, "time", _fake_time(clock)), \
                mock.patch.object(generate_short, "run_dir",
                                  return_value=Path("/fake/runs")), \
                mock.patch.object(generate_short, "stage_done",
                                  return_value=False), \
                mock.patch.object(generate_short, "assemble_and_render",
                                  side_effect=slow_render) as ar, \
                mock.patch.object(generate_short, "shutil"), \
                mock.patch.object(generate_short, "mark_stage") as mark, \
                mock.patch.object(generate_short, "THUMB_ON", True), \
                mock.patch.object(generate_short, "make_thumbnail") as thumb, \
                mock.patch.object(generate_short, "make_title",
                                  return_value="T"), \
                mock.patch.object(generate_short, "make_hashtags",
                                  return_value="#t"), \
                mock.patch.object(generate_short, "CHANNELS", "C"), \
                mock.patch.object(generate_short, "DONATE", ""), \
                mock.patch.object(generate_short, "PARTNERS", ""), \
                mock.patch.object(generate_short, "log", mock.MagicMock()), \
                contextlib.redirect_stdout(io.StringIO()):
            generate_short._stage_render_ru(st)
        self.assertEqual(ar.call_count, 1)
        thumb.assert_not_called()
        self.assertIsNone(st.thumb_base)
        self.assertEqual(st.title_ru, "T")
        self.assertEqual(st.tags_ru, "#t")
        mark.assert_called_once_with("run", "render_ru")

    def test_stage_render_cover_gets_global_deadline(self):
        clock = _Clock(1000.0)
        st = self._state(scenes=[{"text": "a"}], clips=[mock.Mock()])

        def fake_thumb(*a, **kw):
            return "thumb.jpg"

        with mock.patch.object(generate_short, "time", _fake_time(clock)), \
                mock.patch.object(generate_short, "run_dir",
                                  return_value=Path("/fake/runs")), \
                mock.patch.object(generate_short, "stage_done",
                                  return_value=False), \
                mock.patch.object(generate_short, "assemble_and_render") as ar, \
                mock.patch.object(generate_short, "shutil"), \
                mock.patch.object(generate_short, "mark_stage"), \
                mock.patch.object(generate_short, "THUMB_ON", True), \
                mock.patch.object(generate_short, "make_thumbnail",
                                  side_effect=fake_thumb) as thumb, \
                mock.patch.object(generate_short, "make_title",
                                  return_value="T"), \
                mock.patch.object(generate_short, "make_hashtags",
                                  return_value="#t"), \
                mock.patch.object(generate_short, "CHANNELS", "C"), \
                mock.patch.object(generate_short, "DONATE", ""), \
                mock.patch.object(generate_short, "PARTNERS", ""), \
                mock.patch.object(generate_short, "log", mock.MagicMock()), \
                contextlib.redirect_stdout(io.StringIO()):
            generate_short._stage_render_ru(st)
        self.assertEqual(ar.call_count, 1)
        self.assertEqual(thumb.call_count, 1)
        self.assertEqual(st.thumb_base, "thumb.jpg")
        self.assertIsNone(gs_api.get_pipeline_deadline())


class TestCleanPrintRedactsAll(unittest.TestCase):
    def test_non_string_args_are_redacted(self):
        import builtins

        class _Leaky:
            def __str__(self):
                return "token hf_" + "A" * 30

        orig_print = builtins.print
        fake = mock.Mock()
        builtins.print = fake
        try:
            with mock.patch("logging.basicConfig"), \
                    mock.patch("logging.FileHandler"), \
                    mock.patch("logging.StreamHandler"):
                generate_short._setup_logging()
            clean = builtins.print
            clean(_Leaky(), 12345)
        finally:
            builtins.print = orig_print
        self.assertEqual(fake.call_count, 1)
        args = fake.call_args.args
        self.assertEqual(args[1], "12345")
        self.assertIn("hf_***", args[0])
        self.assertNotIn("A" * 30, args[0])


class TestUseHfAnimBoolFlag(unittest.TestCase):
    """USE_HF_ANIM читается через gs_env.env_bool: 1/on/yes/true → HF, off/0/no/false → нет."""

    def _run_batch(self, env, hf_side_effect=None, kaggle_return=None):
        items = [("img0.png", "prompt")]
        hf = mock.Mock(side_effect=hf_side_effect)
        kg = mock.Mock(return_value=kaggle_return)
        full_env = {
            "KAGGLE_USERNAME": "user",
            "KAGGLE_KEY": "kag-key-secret-123456",
        }
        full_env.update(env)
        with mock.patch.dict(os.environ, full_env, clear=True), \
                mock.patch.object(generate_short, "hf_animate_scenes_batch", hf), \
                mock.patch.object(generate_short, "kaggle_animate_scenes_batch", kg), \
                mock.patch.object(generate_short, "_upscale_anim",
                                  side_effect=lambda paths: paths), \
                contextlib.redirect_stdout(io.StringIO()):
            res, _tp = generate_short._animate_batch(items, "tmp", 0.0)
        return {"hf": hf, "kg": kg, "res": res}

    def test_true_variants_call_hf_branch(self):
        for val in ("1", "true", "TRUE", "True", "on", "ON", "yes", " true "):
            r = self._run_batch({"USE_HF_ANIM": val},
                                hf_side_effect=["hf.mp4"])
            self.assertEqual(r["hf"].call_count, 1, f"USE_HF_ANIM={val!r}")
            self.assertEqual(r["kg"].call_count, 0, f"USE_HF_ANIM={val!r}")

    def test_off_variants_skip_hf(self):
        for val in ("off", "0", "false", "FALSE", "no", " off "):
            r = self._run_batch({"USE_HF_ANIM": val},
                                hf_side_effect=["hf.mp4"])
            self.assertEqual(r["hf"].call_count, 0, f"USE_HF_ANIM={val!r}")
            self.assertEqual(r["kg"].call_count, 0, f"USE_HF_ANIM={val!r}")
            self.assertIsNone(r["res"])

    def test_invalid_value_falls_back_to_default_true(self):
        r = self._run_batch({"USE_HF_ANIM": "maybe"},
                            hf_side_effect=["hf.mp4"])
        self.assertEqual(r["hf"].call_count, 1)
        self.assertEqual(r["kg"].call_count, 0)

    def test_unset_defaults_to_hf(self):
        r = self._run_batch({}, hf_side_effect=["hf.mp4"])
        self.assertEqual(r["hf"].call_count, 1)


class TestAnimUpscaleBoolFlag(unittest.TestCase):
    """ANIM_UPSCALE через env_bool: true/1 включают апскейл (раньше только off-список)."""

    def _run(self, env_val, path):
        env = {} if env_val is None else {"ANIM_UPSCALE": env_val}
        res_run = types.SimpleNamespace(returncode=1, stderr="")
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(generate_short.subprocess, "run",
                                  return_value=res_run) as run, \
                contextlib.redirect_stdout(io.StringIO()):
            res = generate_short._upscale_anim([path])
        return res, run

    def test_off_returns_paths_without_subprocess(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "clip.mp4")
            Path(path).write_bytes(b"x")
            res, run = self._run("off", path)
            self.assertEqual(res, [path])
            self.assertEqual(run.call_count, 0)

    def test_true_variants_enable_upscale_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "clip.mp4")
            Path(path).write_bytes(b"x")
            for val in ("true", "1", "on", "yes"):
                res, run = self._run(val, path)
                self.assertEqual(res, [path], f"ANIM_UPSCALE={val!r}")
                self.assertGreaterEqual(run.call_count, 1, f"ANIM_UPSCALE={val!r}")


if __name__ == "__main__":
    unittest.main()
