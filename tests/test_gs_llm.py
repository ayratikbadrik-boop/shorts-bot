# -*- coding: utf-8 -*-
"""Unit-тесты gs_llm: парсинг ответов, HF/Yandex-ветки, fallback. Без сети."""
import copy
import io
import os
import subprocess
import sys
import unittest
from unittest import mock

import requests

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from shorts_bot.content import gs_llm  # noqa: E402


class _Resp:
    def __init__(self, status_code=200, json_data=None, text="", json_exc=None):
        self.status_code = status_code
        self.text = text
        self._json_data = json_data
        self._json_exc = json_exc

    def json(self):
        if self._json_exc is not None:
            raise self._json_exc
        return self._json_data


def _openai(content, finish="stop"):
    return {"choices": [{"message": {"content": content},
                         "finish_reason": finish}]}


def _yandex(text, status="FINAL"):
    return {"result": {"alternatives": [{"message": {"text": text},
                                          "status": status}]}}


class TestConstants(unittest.TestCase):
    def test_constants_preserved(self):
        self.assertEqual(gs_llm._NO_THINK_TAG, "\n")
        self.assertEqual(gs_llm._THINK_DISABLED, {"type": "disabled"})
        self.assertEqual(
            gs_llm.HF_ROUTER_URL,
            "https://router.huggingface.co/v1/chat/completions",
        )
        self.assertEqual(
            gs_llm._GPT_URL_FALLBACKS,
            ["https://llm.api.cloud.yandex.net/foundationModels/v1/completion"],
        )
        self.assertTrue(gs_llm._NO_THINK_SYSTEM.startswith(" Отвечай сразу и по делу"))

    def test_private_parse_alias(self):
        self.assertIs(gs_llm._parse_gpt_response, gs_llm.parse_gpt_response)


class TestParseGptResponse(unittest.TestCase):
    def test_openai_style(self):
        r = _Resp(200, json_data=_openai("ответ"))
        self.assertEqual(gs_llm.parse_gpt_response(r), "ответ")

    def test_yandex_native(self):
        r = _Resp(200, json_data=_yandex("яндекс-ответ"))
        self.assertEqual(gs_llm.parse_gpt_response(r), "яндекс-ответ")

    def test_yandex_truncated_strict_raises(self):
        r = _Resp(200, json_data=_yandex("abc", status="TRUNCATED"))
        with self.assertRaises(ValueError) as cm:
            gs_llm.parse_gpt_response(r, strict_truncation=True)
        self.assertEqual(
            str(cm.exception),
            "ответ обрезан по лимиту токенов (finish_reason=length, 3 симв.)",
        )

    def test_empty_content_null(self):
        r = _Resp(200, json_data=_openai(None))
        with self.assertRaises(ValueError) as cm:
            gs_llm.parse_gpt_response(r)
        self.assertEqual(str(cm.exception), "пришёл пустой ответ (content=null)")

    def test_empty_content_string(self):
        r = _Resp(200, json_data=_openai("   "))
        with self.assertRaises(ValueError) as cm:
            gs_llm.parse_gpt_response(r)
        self.assertEqual(str(cm.exception), "пришёл пустой ответ")

    def test_content_bad_type(self):
        r = _Resp(200, json_data=_openai(123))
        with self.assertRaises(ValueError) as cm:
            gs_llm.parse_gpt_response(r)
        self.assertEqual(str(cm.exception), "неожиданный тип content: int")

    def test_invalid_json(self):
        r = _Resp(200, json_exc=ValueError("bad json"))
        with self.assertRaises(ValueError) as cm:
            gs_llm.parse_gpt_response(r)
        self.assertEqual(str(cm.exception), "HTTP 200, но невалидный ответ API")

    def test_unknown_shape(self):
        for data in ({"foo": 1}, [], None, "string"):
            with self.subTest(data=data):
                with self.assertRaises(ValueError) as cm:
                    gs_llm.parse_gpt_response(_Resp(200, json_data=data))
                self.assertEqual(str(cm.exception), "HTTP 200, но невалидный ответ API")

    def test_broken_openai_shape(self):
        for data in (
            {"choices": []},
            {"choices": [{}]},
            {"choices": [{"message": {}}]},
            {"choices": "nope"},
        ):
            with self.subTest(data=data):
                with self.assertRaises(ValueError) as cm:
                    gs_llm.parse_gpt_response(_Resp(200, json_data=data))
                self.assertEqual(str(cm.exception), "HTTP 200, но невалидный ответ API")

    def test_broken_yandex_shape(self):
        for data in (
            {"result": {}},
            {"result": {"alternatives": []}},
            {"result": {"alternatives": [{}]}},
            {"result": {"alternatives": [{"message": {}}]}},
        ):
            with self.subTest(data=data):
                with self.assertRaises(ValueError) as cm:
                    gs_llm.parse_gpt_response(_Resp(200, json_data=data))
                self.assertEqual(str(cm.exception), "HTTP 200, но невалидный ответ API")

    def test_openai_truncated_non_strict_prints_and_returns(self):
        r = _Resp(200, json_data=_openai("abc", finish="length"))
        with mock.patch("builtins.print") as pm:
            out = gs_llm.parse_gpt_response(r)
        self.assertEqual(out, "abc")
        printed = " ".join(str(a) for a in pm.call_args.args)
        self.assertIn(
            "ВНИМАНИЕ: ответ обрезан по лимиту токенов (finish_reason=length, 3 симв.)",
            printed,
        )

    def test_openai_truncated_strict_raises(self):
        r = _Resp(200, json_data=_openai("abc", finish="length"))
        with self.assertRaises(ValueError) as cm:
            gs_llm.parse_gpt_response(r, strict_truncation=True)
        self.assertEqual(
            str(cm.exception),
            "ответ обрезан по лимиту токенов (finish_reason=length, 3 симв.)",
        )

    def test_yandex_truncated_non_strict_prints_and_returns(self):
        r = _Resp(200, json_data=_yandex("abc", status="TRUNCATED"))
        with mock.patch("builtins.print") as pm:
            out = gs_llm.parse_gpt_response(r)
        self.assertEqual(out, "abc")
        self.assertTrue(pm.called)


class _HfGptBase(unittest.TestCase):
    def setUp(self):
        self.time_mock = mock.Mock()
        self.print_mock = mock.Mock()
        self._patches = [
            mock.patch.object(gs_llm, "HF_TOKEN", "hf_test_token"),
            mock.patch.object(gs_llm, "HF_TEXT_MODEL", "test/text-model"),
            mock.patch.object(gs_llm, "time", self.time_mock),
            mock.patch("builtins.print", self.print_mock),
        ]
        for p in self._patches:
            p.start()
        self.addCleanup(self._stop_patches)

    def _stop_patches(self):
        for p in reversed(self._patches):
            p.stop()

    def _printed(self):
        return "\n".join(
            "".join(str(a) for a in c.args) for c in self.print_mock.call_args_list
        )

    def _sleeps(self):
        return [c.args[0] for c in self.time_mock.sleep.call_args_list]

    @staticmethod
    def _fake_post(responses):
        seen = []
        queue = list(responses)

        def fake_post(url, headers=None, json=None, timeout=None):
            seen.append({
                "url": url,
                "headers": dict(headers or {}),
                "json": copy.deepcopy(json),
                "timeout": timeout,
            })
            item = queue.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item

        return seen, fake_post


class TestHfGpt(_HfGptBase):
    def test_missing_token(self):
        with mock.patch.object(gs_llm, "HF_TOKEN", ""):
            with mock.patch.object(gs_llm.requests, "post") as post:
                with self.assertRaises(RuntimeError) as cm:
                    gs_llm._hf_gpt("sys", "user", 100, 0.5, False)
        self.assertEqual(str(cm.exception), "HF_TOKEN не задан")
        post.assert_not_called()

    def test_success_payload_shape(self):
        seen, fake_post = self._fake_post([_Resp(200, json_data=_openai("ответ"))])
        with mock.patch.object(gs_llm.requests, "post", side_effect=fake_post):
            out = gs_llm._hf_gpt("sys", "user", 100, 0.5, False)
        self.assertEqual(out, "ответ")
        self.assertEqual(len(seen), 1)
        p = seen[0]
        self.assertEqual(p["url"], gs_llm.HF_ROUTER_URL)
        self.assertEqual(p["timeout"], 120)
        self.assertEqual(p["headers"], {
            "Authorization": "Bearer hf_test_token",
            "Content-Type": "application/json",
        })
        self.assertEqual(p["json"], {
            "model": "test/text-model",
            "temperature": 0.5,
            "max_tokens": 400,
            "messages": [
                {"role": "system", "content": "sys" + gs_llm._NO_THINK_SYSTEM},
                {"role": "user", "content": "user" + gs_llm._NO_THINK_TAG},
            ],
            "stream": False,
            "thinking": {"type": "disabled"},
        })
        self.assertEqual(self._sleeps(), [])

    def test_400_thinking_retry_without_thinking(self):
        seen, fake_post = self._fake_post([
            _Resp(400, text="unknown field: thinking"),
            _Resp(200, json_data=_openai("ok")),
        ])
        with mock.patch.object(gs_llm.requests, "post", side_effect=fake_post):
            out = gs_llm._hf_gpt("sys", "user", 100, 0.5, False)
        self.assertEqual(out, "ok")
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0]["json"]["thinking"], {"type": "disabled"})
        self.assertNotIn("thinking", seen[1]["json"])
        self.assertEqual(seen[0]["json"]["max_tokens"], 400)
        self.assertEqual(seen[1]["json"]["max_tokens"], 400)
        self.assertIn("400 — бэкенд не принял thinking, повтор без него", self._printed())
        self.assertEqual(self._sleeps(), [])

    def test_second_400_without_thinking_raises(self):
        seen, fake_post = self._fake_post([
            _Resp(400, text="thinking bad"),
            _Resp(400, text="still bad"),
        ])
        with mock.patch.object(gs_llm.requests, "post", side_effect=fake_post):
            with self.assertRaises(RuntimeError) as cm:
                gs_llm._hf_gpt("sys", "user", 100, 0.5, False)
        self.assertEqual(str(cm.exception), "HF GPT: HTTP 400: still bad")
        self.assertEqual(len(seen), 2)
        self.assertNotIn("thinking", seen[1]["json"])
        self.assertEqual(self._sleeps(), [])

    def test_429_then_success(self):
        seen, fake_post = self._fake_post([
            _Resp(429, text="rate"),
            _Resp(200, json_data=_openai("ok")),
        ])
        with mock.patch.object(gs_llm.requests, "post", side_effect=fake_post):
            out = gs_llm._hf_gpt("sys", "user", 100, 0.5, False)
        self.assertEqual(out, "ok")
        self.assertEqual(len(seen), 2)
        self.assertEqual(self._sleeps(), [10])
        self.assertIn("429 (лимит роутера)", self._printed())

    def test_429_three_times_exhausts(self):
        seen, fake_post = self._fake_post([
            _Resp(429, text="rate1"),
            _Resp(429, text="rate2"),
            _Resp(429, text="rate3"),
        ])
        with mock.patch.object(gs_llm.requests, "post", side_effect=fake_post):
            with self.assertRaises(RuntimeError) as cm:
                gs_llm._hf_gpt("sys", "user", 100, 0.5, False)
        self.assertEqual(str(cm.exception), "HF GPT: HTTP 429 после 3 попыток: rate3")
        self.assertEqual(len(seen), 3)
        self.assertEqual(self._sleeps(), [10, 10])

    def test_500_twice_then_success(self):
        seen, fake_post = self._fake_post([
            _Resp(500, text="e1"),
            _Resp(500, text="e2"),
            _Resp(200, json_data=_openai("ok")),
        ])
        with mock.patch.object(gs_llm.requests, "post", side_effect=fake_post):
            out = gs_llm._hf_gpt("sys", "user", 100, 0.5, False)
        self.assertEqual(out, "ok")
        self.assertEqual(len(seen), 3)
        self.assertEqual(self._sleeps(), [5, 5])

    def test_500_three_times_raises(self):
        seen, fake_post = self._fake_post([
            _Resp(500, text="err"),
            _Resp(500, text="err"),
            _Resp(500, text="err"),
        ])
        with mock.patch.object(gs_llm.requests, "post", side_effect=fake_post):
            with self.assertRaises(RuntimeError) as cm:
                gs_llm._hf_gpt("sys", "user", 100, 0.5, False)
        self.assertEqual(str(cm.exception), "HF GPT: HTTP 500: err")
        self.assertEqual(len(seen), 3)
        self.assertEqual(self._sleeps(), [5, 5])

    def test_network_error_twice_then_success(self):
        seen, fake_post = self._fake_post([
            requests.ConnectionError("boom"),
            _Resp(200, json_data=_openai("ok")),
        ])
        with mock.patch.object(gs_llm.requests, "post", side_effect=fake_post):
            out = gs_llm._hf_gpt("sys", "user", 100, 0.5, False)
        self.assertEqual(out, "ok")
        self.assertEqual(len(seen), 2)
        self.assertEqual(self._sleeps(), [5])
        self.assertIn("сеть (ConnectionError)", self._printed())

    def test_network_error_three_times_raises_original(self):
        seen, fake_post = self._fake_post([
            requests.ConnectionError("boom1"),
            requests.ConnectionError("boom2"),
            requests.ConnectionError("boom3"),
        ])
        with mock.patch.object(gs_llm.requests, "post", side_effect=fake_post):
            with self.assertRaises(requests.ConnectionError) as cm:
                gs_llm._hf_gpt("sys", "user", 100, 0.5, False)
        self.assertIn("boom3", str(cm.exception))
        self.assertEqual(len(seen), 3)
        self.assertEqual(self._sleeps(), [5, 5])

    def test_empty_content_doubles_budget_and_retries(self):
        seen, fake_post = self._fake_post([
            _Resp(200, json_data=_openai(None)),
            _Resp(200, json_data=_openai("ok")),
        ])
        with mock.patch.object(gs_llm.requests, "post", side_effect=fake_post):
            out = gs_llm._hf_gpt("sys", "user", 100, 0.5, False)
        self.assertEqual(out, "ok")
        self.assertEqual([s["json"]["max_tokens"] for s in seen], [400, 800])
        self.assertEqual(self._sleeps(), [2])
        printed = self._printed()
        self.assertIn("content=null", printed)
        self.assertIn("max_tokens=800", printed)
        self.assertIn("попытка 2/3", printed)

    def test_strict_truncation_doubles_budget_and_retries(self):
        seen, fake_post = self._fake_post([
            _Resp(200, json_data=_openai("abc", finish="length")),
            _Resp(200, json_data=_openai("abcdef")),
        ])
        with mock.patch.object(gs_llm.requests, "post", side_effect=fake_post):
            out = gs_llm._hf_gpt("sys", "user", 100, 0.5, True)
        self.assertEqual(out, "abcdef")
        self.assertEqual([s["json"]["max_tokens"] for s in seen], [400, 800])
        self.assertEqual(self._sleeps(), [2])
        self.assertIn("ответ обрезан по лимиту токенов", self._printed())

    def test_non_strict_truncation_returns_without_retry(self):
        seen, fake_post = self._fake_post([
            _Resp(200, json_data=_openai("abc", finish="length")),
        ])
        with mock.patch.object(gs_llm.requests, "post", side_effect=fake_post):
            out = gs_llm._hf_gpt("sys", "user", 100, 0.5, False)
        self.assertEqual(out, "abc")
        self.assertEqual(len(seen), 1)
        self.assertEqual(self._sleeps(), [])
        self.assertIn("ВНИМАНИЕ", self._printed())

    def test_empty_three_times_raises_value_error(self):
        seen, fake_post = self._fake_post([
            _Resp(200, json_data=_openai(None)),
            _Resp(200, json_data=_openai(None)),
            _Resp(200, json_data=_openai(None)),
        ])
        with mock.patch.object(gs_llm.requests, "post", side_effect=fake_post):
            with self.assertRaises(ValueError) as cm:
                gs_llm._hf_gpt("sys", "user", 100, 0.5, False)
        self.assertEqual(str(cm.exception), "пришёл пустой ответ (content=null)")
        self.assertEqual([s["json"]["max_tokens"] for s in seen], [400, 800, 1600])
        self.assertEqual(self._sleeps(), [2, 2])

    def test_500_error_text_redacts_bearer(self):
        seen, fake_post = self._fake_post([
            _Resp(500, text="Authorization: Bearer super_secret_token_12345"),
        ] * 3)
        with mock.patch.object(gs_llm.requests, "post", side_effect=fake_post):
            with self.assertRaises(RuntimeError) as cm:
                gs_llm._hf_gpt("sys", "user", 100, 0.5, False)
        msg = str(cm.exception)
        self.assertNotIn("super_secret_token_12345", msg)
        self.assertIn("Bearer ***", msg)

    def test_403_error_text_redacts_bearer(self):
        seen, fake_post = self._fake_post([
            _Resp(403, text="Authorization: Bearer super_secret_token_12345"),
        ])
        with mock.patch.object(gs_llm.requests, "post", side_effect=fake_post):
            with self.assertRaises(RuntimeError) as cm:
                gs_llm._hf_gpt("sys", "user", 100, 0.5, False)
        msg = str(cm.exception)
        self.assertNotIn("super_secret_token_12345", msg)
        self.assertIn("Bearer ***", msg)
        self.assertEqual(len(seen), 1)


class _GptRoutingBase(unittest.TestCase):
    def setUp(self):
        self.print_mock = mock.Mock()
        self._patches = [
            mock.patch.object(gs_llm, "HF_TOKEN", "hf_test_token"),
            mock.patch("builtins.print", self.print_mock),
        ]
        for p in self._patches:
            p.start()
        self.addCleanup(self._stop_patches)

    def _stop_patches(self):
        for p in reversed(self._patches):
            p.stop()

    def _printed(self):
        return "\n".join(
            "".join(str(a) for a in c.args) for c in self.print_mock.call_args_list
        )


class TestGptRouting(_GptRoutingBase):
    def test_hf_primary_success(self):
        with mock.patch.object(gs_llm, "GEN_BACKEND", "hf"), \
             mock.patch.object(gs_llm, "_hf_gpt", return_value="hf-answer") as hf, \
             mock.patch.object(gs_llm, "_yandex_gpt", return_value="yx") as yx:
            out = gs_llm.gpt("sys", "prompt", 300, 0.2, strict_truncation=True)
        self.assertEqual(out, "hf-answer")
        hf.assert_called_once_with("sys", "prompt", 300, 0.2, True)
        yx.assert_not_called()

    def test_hf_failure_falls_back_to_yandex(self):
        with mock.patch.object(gs_llm, "GEN_BACKEND", "hf"), \
             mock.patch.object(gs_llm, "_hf_gpt", side_effect=RuntimeError("hf down")) as hf, \
             mock.patch.object(gs_llm, "_yandex_gpt", return_value="yx-answer") as yx:
            out = gs_llm.gpt("sys", "prompt")
        self.assertEqual(out, "yx-answer")
        hf.assert_called_once_with("sys", "prompt", 1400, 0.7, False)
        yx.assert_called_once_with("sys", "prompt", 1400, 0.7, strict_truncation=False)
        self.assertIn("GPT: HF не ответил (RuntimeError: hf down) — откат на YandexGPT",
                      self._printed())

    def test_hf_failure_passes_strict_truncation_to_yandex(self):
        with mock.patch.object(gs_llm, "GEN_BACKEND", "hf"), \
             mock.patch.object(gs_llm, "_hf_gpt", side_effect=RuntimeError("fail")) as hf, \
             mock.patch.object(gs_llm, "_yandex_gpt", return_value="yx") as yx:
            out = gs_llm.gpt("s", "p", 500, 0.3, strict_truncation=True)
        self.assertEqual(out, "yx")
        hf.assert_called_once_with("s", "p", 500, 0.3, True)
        yx.assert_called_once_with("s", "p", 500, 0.3, strict_truncation=True)

    def test_yandex_backend_primary(self):
        with mock.patch.object(gs_llm, "GEN_BACKEND", "yandex"), \
             mock.patch.object(gs_llm, "_yandex_gpt", return_value="yx-answer") as yx, \
             mock.patch.object(gs_llm, "_hf_gpt", return_value="hf") as hf:
            out = gs_llm.gpt("sys", "prompt")
        self.assertEqual(out, "yx-answer")
        yx.assert_called_once_with("sys", "prompt", 1400, 0.7, strict_truncation=False)
        hf.assert_not_called()

    def test_yandex_backend_failure_uses_hf_last_chance(self):
        with mock.patch.object(gs_llm, "GEN_BACKEND", "yandex"), \
             mock.patch.object(gs_llm, "_yandex_gpt", side_effect=RuntimeError("yx down")) as yx, \
             mock.patch.object(gs_llm, "_hf_gpt", return_value="hf-answer") as hf:
            out = gs_llm.gpt("sys", "prompt", 200, 0.1)
        self.assertEqual(out, "hf-answer")
        yx.assert_called_once_with("sys", "prompt", 200, 0.1, strict_truncation=False)
        hf.assert_called_once_with("sys", "prompt", 200, 0.1, False)
        printed = self._printed()
        self.assertIn("GPT: YandexGPT не ответил (RuntimeError: yx down) — последний шанс: HF",
                      printed)

    def test_yandex_backend_failure_without_hf_token_reraises(self):
        with mock.patch.object(gs_llm, "GEN_BACKEND", "yandex"), \
             mock.patch.object(gs_llm, "HF_TOKEN", ""), \
             mock.patch.object(gs_llm, "_yandex_gpt", side_effect=RuntimeError("yx down")), \
             mock.patch.object(gs_llm, "_hf_gpt", return_value="hf") as hf:
            with self.assertRaises(RuntimeError) as cm:
                gs_llm.gpt("sys", "prompt")
        self.assertEqual(str(cm.exception), "yx down")
        hf.assert_not_called()
        self.assertNotIn("последний шанс", self._printed())

    def test_hf_branch_redacts_secret_in_message(self):
        secret = "hf_super_secret_value_123"
        with mock.patch.dict(os.environ, {"HF_TOKEN": secret}):
            with mock.patch.object(gs_llm, "HF_TOKEN", secret), \
                 mock.patch.object(gs_llm, "GEN_BACKEND", "hf"), \
                 mock.patch.object(gs_llm, "_hf_gpt",
                                   side_effect=RuntimeError(f"bad {secret}")), \
                 mock.patch.object(gs_llm, "_yandex_gpt", return_value="yx-ok"):
                out = gs_llm.gpt("sys", "prompt")
        self.assertEqual(out, "yx-ok")
        printed = self._printed()
        self.assertNotIn(secret, printed)
        self.assertIn("***", printed)

    def test_yandex_branch_redacts_secret_in_message(self):
        secret = "hf_super_secret_value_123"
        with mock.patch.dict(os.environ, {"HF_TOKEN": secret}):
            with mock.patch.object(gs_llm, "HF_TOKEN", secret), \
                 mock.patch.object(gs_llm, "GEN_BACKEND", "yandex"), \
                 mock.patch.object(gs_llm, "_yandex_gpt",
                                   side_effect=RuntimeError(f"bad {secret}")), \
                 mock.patch.object(gs_llm, "_hf_gpt", return_value="hf-ok"):
                out = gs_llm.gpt("sys", "prompt")
        self.assertEqual(out, "hf-ok")
        printed = self._printed()
        self.assertNotIn(secret, printed)
        self.assertIn("***", printed)


class TestYandexGpt(unittest.TestCase):
    def _capture(self, *args, **kwargs):
        captured = {}

        def fake_post(url, payload, **kw):
            captured["url"] = url
            captured["payload"] = payload
            captured.update(kw)
            return "yx-result"

        with mock.patch.object(gs_llm, "FOLDER", "folder-1"), \
             mock.patch.object(gs_llm, "post_with_retry", side_effect=fake_post):
            out = gs_llm._yandex_gpt(*args, **kwargs)
        return out, captured

    def test_payloads_and_retry_args(self):
        out, captured = self._capture("sys", "user", 500, 0.4, strict_truncation=True)
        self.assertEqual(out, "yx-result")
        self.assertEqual(captured["url"], gs_llm.GPT_URL)
        self.assertEqual(captured["label"], "YandexGPT")
        self.assertEqual(captured["url_fallbacks"], gs_llm._GPT_URL_FALLBACKS)
        self.assertIs(captured["preflight"], gs_llm.check_yandex_credentials)
        self.assertEqual(captured["deadline_sec"], gs_llm.HARD_DEADLINE_SEC)
        builder = captured["payload_builder"]
        openai_payload = {
            "model": "gpt://folder-1/yandexgpt-5.1",
            "temperature": 0.4,
            "max_tokens": 500,
            "messages": [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "user"},
            ],
        }
        native_payload = {
            "modelUri": "gpt://folder-1/yandexgpt-5.1",
            "completionOptions": {
                "stream": False,
                "temperature": 0.4,
                "maxTokens": "500",
            },
            "messages": [
                {"role": "system", "text": "sys"},
                {"role": "user", "text": "user"},
            ],
        }
        self.assertEqual(captured["payload"], openai_payload)
        self.assertEqual(builder("https://ai.api.cloud.yandex.net/v1/chat/completions"),
                         openai_payload)
        self.assertEqual(builder("https://llm.api.cloud.yandex.net/foundationModels/v1/completion"),
                         native_payload)
        parser = captured["parser"]
        truncated = _Resp(200, json_data=_openai("abc", finish="length"))
        with self.assertRaises(ValueError):
            parser(truncated)
        self.assertEqual(parser(_Resp(200, json_data=_openai("ok"))), "ok")

    def test_defaults(self):
        out, captured = self._capture("sys", "user")
        self.assertEqual(out, "yx-result")
        payload = captured["payload"]
        self.assertEqual(payload["temperature"], 0.7)
        self.assertEqual(payload["max_tokens"], 1400)
        native = captured["payload_builder"]("https://x/foundationModels/v1/completion")
        self.assertEqual(native["completionOptions"]["temperature"], 0.7)
        self.assertEqual(native["completionOptions"]["maxTokens"], "1400")


class TestApiCompat(unittest.TestCase):
    def test_reexports(self):
        from shorts_bot.media import gs_api
        from shorts_bot.infra import gs_http
        self.assertIs(gs_api.gpt, gs_llm.gpt)
        self.assertEqual(gs_api.HF_TOKEN, gs_llm.HF_TOKEN)
        self.assertEqual(gs_api.GEN_BACKEND, gs_llm.GEN_BACKEND)
        self.assertEqual(gs_api.HARD_DEADLINE_SEC, gs_http.HARD_DEADLINE_SEC)
        self.assertIs(gs_api._check_credentials, gs_http.check_yandex_credentials)
        self.assertIs(gs_api.post_with_retry, gs_http.post_with_retry)
        for name in ("_flux_safe", "_hf_image", "_yandex_flux",
                     "_sanitize_for_art", "_compose_prompt"):
            self.assertTrue(callable(getattr(gs_api, name)), name)

    def test_yandex_flux_uses_post_with_retry(self):
        from shorts_bot.media import gs_api
        with mock.patch.object(gs_api, "post_with_retry", return_value=b"img") as post, \
             mock.patch.object(gs_api, "_compose_prompt", return_value="full prompt") as compose:
            out = gs_api._yandex_flux("scene", "master", "style")
        self.assertEqual(out, b"img")
        compose.assert_called_once_with("scene", "master", "style")
        args, kwargs = post.call_args
        self.assertEqual(args[0], gs_api.ART_URL)
        self.assertEqual(args[1], {
            "model": f"art://{gs_api.FOLDER}/aliceai-image-art-3.0",
            "prompt": "full prompt",
        })
        self.assertEqual(kwargs["label"], "Alice AI ART")
        self.assertTrue(callable(kwargs["parser"]))

    def test_flux_safe_failure_reason_is_logged(self):
        from shorts_bot.media import gs_api
        gs_api.set_pipeline_deadline(None)
        try:
            with mock.patch.object(gs_api, "GEN_BACKEND", "yandex"), \
                 mock.patch.object(gs_api, "HF_TOKEN", ""), \
                 mock.patch.object(gs_api, "_yandex_flux",
                                   side_effect=[RuntimeError("art 500 reason"),
                                                RuntimeError("art 500 reason"),
                                                RuntimeError("art 500 reason")]), \
                 mock.patch("sys.stdout", new_callable=io.StringIO), \
                 self.assertLogs("shorts_bot.media.gs_api", level="WARNING") as cm:
                out = gs_api._flux_safe("кот", "мастер", "стиль", label="кадр 4")
        finally:
            gs_api.set_pipeline_deadline(None)
        self.assertIsNone(out)
        joined = "\n".join(cm.output)
        self.assertIn("кадр 4: ART вариант 1/3 не удался", joined)
        self.assertIn("RuntimeError", joined)
        self.assertIn("art 500 reason", joined)
        self.assertIn("кадр 4: все провайдеры отказали", joined)

    def test_gs_api_imports_without_moviepy_or_torch(self):
        code = (
            "import sys\n"
            "from shorts_bot.media import gs_api\n"
            "assert 'moviepy' not in sys.modules, 'moviepy imported'\n"
            "assert 'torch' not in sys.modules, 'torch imported'\n"
            "print('IMPORT_OK')\n"
        )
        res = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", code],
            cwd=_ROOT, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("IMPORT_OK", res.stdout)


if __name__ == "__main__":
    unittest.main()
