# -*- coding: utf-8 -*-
"""Unit-тесты gs_http: ретраи, fallback, дедлайн, preflight. Без сети."""
import os
import sys
import types
import unittest
from unittest import mock

import requests

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from shorts_bot.infra import gs_http  # noqa: E402


class _FakeClock:
    def __init__(self, start=1000.0):
        self.now = start
        self.sleeps = []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class _Resp:
    def __init__(self, status_code=200, text="", headers=None, json_data=None,
                 json_exc=None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}
        self._json_data = json_data
        self._json_exc = json_exc

    def json(self):
        if self._json_exc is not None:
            raise self._json_exc
        return self._json_data


def _openai_parser(r):
    return r.json()["choices"][0]["message"]["content"]


def _ok_resp(content="ok"):
    return _Resp(
        200,
        json_data={"choices": [{"message": {"content": content},
                                "finish_reason": "stop"}]},
    )


class TestConstants(unittest.TestCase):
    def test_hard_deadline(self):
        self.assertEqual(gs_http.HARD_DEADLINE_SEC, 420)


class TestRetryAfterSeconds(unittest.TestCase):
    def test_none_returns_default(self):
        self.assertEqual(gs_http.retry_after_seconds(None), 3)
        self.assertEqual(gs_http.retry_after_seconds(None, default=7.5), 7.5)

    def test_no_header_returns_default(self):
        self.assertEqual(gs_http.retry_after_seconds(_Resp(429)), 3)

    def test_digit_header(self):
        r = _Resp(429, headers={"Retry-After": "7"})
        self.assertEqual(gs_http.retry_after_seconds(r), 7)

    def test_zero_header(self):
        r = _Resp(429, headers={"Retry-After": "0"})
        self.assertEqual(gs_http.retry_after_seconds(r), 0)

    def test_cap(self):
        r = _Resp(429, headers={"Retry-After": "100"})
        self.assertEqual(gs_http.retry_after_seconds(r), 30)
        self.assertEqual(gs_http.retry_after_seconds(r, cap=10), 10)

    def test_non_digit_header_returns_default(self):
        for value in ("abc", "-1", "", "1.5", " 5"):
            with self.subTest(value=value):
                r = _Resp(429, headers={"Retry-After": value})
                self.assertEqual(gs_http.retry_after_seconds(r, default=4.0), 4.0)


class TestIsConnectionError(unittest.TestCase):
    def test_markers(self):
        markers = (
            "Network is unreachable",
            "Failed to establish a new connection",
            "Name or service not known",
            "nodename nor servname provided",
            "Connection refused",
            "Connection timed out",
        )
        for marker in markers:
            with self.subTest(marker=marker):
                exc = requests.ConnectionError(marker)
                self.assertTrue(gs_http.is_connection_error(exc))

    def test_connection_error_other_message(self):
        self.assertFalse(gs_http.is_connection_error(requests.ConnectionError("reset by peer")))

    def test_non_connection_errors(self):
        self.assertFalse(gs_http.is_connection_error(requests.Timeout("connection refused")))
        self.assertFalse(gs_http.is_connection_error(ValueError("connection refused")))
        self.assertFalse(gs_http.is_connection_error(RuntimeError("network is unreachable")))


class TestCheckCredentials(unittest.TestCase):
    def test_missing_folder(self):
        with mock.patch.object(gs_http, "FOLDER", ""), \
             mock.patch.object(gs_http, "HEADERS", {"Authorization": "Api-Key x"}):
            with self.assertRaises(RuntimeError) as cm:
                gs_http.check_yandex_credentials()
        self.assertEqual(
            str(cm.exception),
            "YANDEX_FOLDER_ID не задан — запросы к Yandex Cloud API не имеют смысла",
        )

    def test_missing_api_key(self):
        with mock.patch.object(gs_http, "FOLDER", "folder"), \
             mock.patch.object(gs_http, "HEADERS", {"Authorization": "Bearer x"}):
            with self.assertRaises(RuntimeError) as cm:
                gs_http.check_yandex_credentials()
        self.assertEqual(
            str(cm.exception),
            "YANDEX_API_KEY не задан — в HEADERS нет 'Authorization: Api-Key ...'",
        )

    def test_ok(self):
        with mock.patch.object(gs_http, "FOLDER", "folder"), \
             mock.patch.object(gs_http, "HEADERS", {"Authorization": "Api-Key abc"}):
            self.assertIsNone(gs_http.check_yandex_credentials())


class _PostTestBase(unittest.TestCase):
    def setUp(self):
        self.clock = _FakeClock()
        fake_time = types.SimpleNamespace(time=self.clock.time, sleep=self.clock.sleep)
        self.print_mock = mock.Mock()
        self._patches = [
            mock.patch.object(gs_http, "time", fake_time),
            mock.patch("builtins.print", self.print_mock),
        ]
        for p in self._patches:
            p.start()
        self.addCleanup(self._stop_patches)

    def _stop_patches(self):
        for p in reversed(self._patches):
            p.stop()

    def _call(self, post, **kwargs):
        kwargs.setdefault("label", "Test")
        kwargs.setdefault("parser", _openai_parser)
        kwargs.setdefault("preflight", None)
        with mock.patch.object(gs_http.requests, "post", post):
            return gs_http.post_with_retry("https://example.test/api", {"k": "v"}, **kwargs)

    def _printed(self):
        return "\n".join(
            "".join(str(a) for a in c.args) for c in self.print_mock.call_args_list
        )


class TestPostWithRetry(_PostTestBase):
    def test_success_200(self):
        post = mock.Mock(return_value=_ok_resp("answer"))
        preflight = mock.Mock()
        out = self._call(post, preflight=preflight)
        self.assertEqual(out, "answer")
        self.assertEqual(post.call_count, 1)
        preflight.assert_called_once_with()
        args, kwargs = post.call_args
        self.assertEqual(args, ("https://example.test/api",))
        self.assertEqual(kwargs["json"], {"k": "v"})
        self.assertEqual(kwargs["headers"], gs_http.HEADERS)
        self.assertEqual(kwargs["timeout"], 120)
        self.assertEqual(self.clock.sleeps, [])
        self.assertTrue(self.print_mock.call_args_list[0].args[0].startswith("  Test: OK за "))

    def test_preflight_exception_blocks_request(self):
        post = mock.Mock(return_value=_ok_resp())
        with self.assertRaises(RuntimeError) as cm:
            self._call(post, preflight=mock.Mock(side_effect=RuntimeError("нет кредов")))
        self.assertEqual(str(cm.exception), "нет кредов")
        post.assert_not_called()

    def test_default_preflight_is_check_credentials(self):
        post = mock.Mock(return_value=_ok_resp())
        with mock.patch.object(gs_http, "FOLDER", ""), \
             mock.patch.object(gs_http, "HEADERS", {"Authorization": "Api-Key x"}):
            with mock.patch.object(gs_http.requests, "post", post):
                with self.assertRaises(RuntimeError) as cm:
                    gs_http.post_with_retry(
                        "https://example.test/api", {},
                        label="Test", parser=_openai_parser,
                    )
        self.assertEqual(
            str(cm.exception),
            "YANDEX_FOLDER_ID не задан — запросы к Yandex Cloud API не имеют смысла",
        )
        post.assert_not_called()

    def test_400_switches_to_fallback_url(self):
        responses = [_Resp(400, text="bad request"), _ok_resp("from-fallback")]
        post = mock.Mock(side_effect=responses)
        builder = mock.Mock(side_effect=lambda url: {"url": url})
        out = self._call(
            post,
            url_fallbacks=["https://fallback.test/api"],
            payload_builder=builder,
            max_attempts=3,
        )
        self.assertEqual(out, "from-fallback")
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[0].args[0], "https://example.test/api")
        self.assertEqual(post.call_args_list[0].kwargs["json"], {"url": "https://example.test/api"})
        self.assertEqual(post.call_args_list[1].args[0], "https://fallback.test/api")
        self.assertEqual(post.call_args_list[1].kwargs["json"], {"url": "https://fallback.test/api"})
        self.assertEqual(builder.call_count, 2)
        self.assertEqual(self.clock.sleeps, [])
        self.assertIn("переключаюсь на резервный эндпоинт https://fallback.test/api", self._printed())
        self.assertIn("HTTP 400: bad request", self._printed())

    def test_400_without_fallback_raises_after_single_attempt(self):
        post = mock.Mock(return_value=_Resp(400, text="bad"))
        with self.assertRaises(RuntimeError) as cm:
            self._call(post)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(self.clock.sleeps, [])
        self.assertIn("Test: попытки кончились", str(cm.exception))
        self.assertIn("Причина: HTTP 400: bad", str(cm.exception))

    def test_429_and_500_are_retried_then_success(self):
        responses = [
            _Resp(429, text="limit", headers={"Retry-After": "2"}),
            _Resp(500, text="err"),
            _ok_resp("finally"),
        ]
        post = mock.Mock(side_effect=responses)
        out = self._call(post)
        self.assertEqual(out, "finally")
        self.assertEqual(post.call_count, 3)
        self.assertEqual(self.clock.sleeps, [2, 3])
        printed = self._printed()
        self.assertIn("HTTP 429: limit", printed)
        self.assertIn("HTTP 500: err", printed)
        self.assertIn("ждём 2.0 c...", printed)
        self.assertIn("ждём 3.0 c...", printed)
        self.assertIn("попытка 1/3", printed)

    def test_retry_attempts_are_logged_with_reason(self):
        responses = [
            _Resp(429, text="limitSecretValue", headers={"Retry-After": "2"}),
            _ok_resp("finally"),
        ]
        post = mock.Mock(side_effect=responses)
        with self.assertLogs("shorts_bot.infra.gs_http", level="INFO") as cm:
            out = self._call(post)
        self.assertEqual(out, "finally")
        joined = "\n".join(cm.output)
        # каждая попытка: номер, длительность, HTTP-код/причина, пауза, дедлайн
        self.assertIn("Test: попытка 1/3 старт", joined)
        self.assertIn("HTTP=429", joined)
        self.assertIn("HTTP 429: limitSecretValue", joined)
        self.assertIn("deadline_sec=", joined)
        self.assertIn("Test: пауза 2.0 с перед попыткой 2/3", joined)
        self.assertIn("Test: попытка 2/3 OK (HTTP 200)", joined)

    def test_retry_after_capped_at_30(self):
        responses = [_Resp(429, headers={"Retry-After": "100"}), _ok_resp()]
        post = mock.Mock(side_effect=responses)
        out = self._call(post)
        self.assertEqual(out, "ok")
        self.assertEqual(self.clock.sleeps, [30])

    def test_retry_after_used_on_500(self):
        responses = [_Resp(500, text="err", headers={"Retry-After": "7"}), _ok_resp()]
        post = mock.Mock(side_effect=responses)
        out = self._call(post)
        self.assertEqual(out, "ok")
        self.assertEqual(self.clock.sleeps, [7])

    def test_deadline_exhausted(self):
        post = mock.Mock(return_value=_Resp(500, text="err"))
        with self.assertRaises(RuntimeError) as cm:
            self._call(post, deadline_sec=5)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(self.clock.sleeps, [3, 2])
        msg = str(cm.exception)
        self.assertIn("Test: общий дедлайн 5 с истёк за 5 с", msg)
        self.assertIn("Причина: HTTP 500: err", msg)

    def test_timeout_bounded_by_remaining_deadline(self):
        post = mock.Mock(return_value=_ok_resp())
        out = self._call(post, deadline_sec=50, timeout_per_attempt=120)
        self.assertEqual(out, "ok")
        self.assertEqual(post.call_args.kwargs["timeout"], 50)

    def test_timeout_not_above_per_attempt(self):
        post = mock.Mock(return_value=_ok_resp())
        out = self._call(post)
        self.assertEqual(out, "ok")
        self.assertEqual(post.call_args.kwargs["timeout"], 120)

    def test_parser_value_error_retried(self):
        responses = [
            _Resp(200, json_exc=ValueError("invalid json")),
            _ok_resp("good"),
        ]
        post = mock.Mock(side_effect=responses)
        out = self._call(post)
        self.assertEqual(out, "good")
        self.assertEqual(post.call_count, 2)
        self.assertEqual(self.clock.sleeps, [3])
        self.assertIn("invalid json", self._printed())

    def test_parser_runtime_error_propagates(self):
        post = mock.Mock(return_value=_Resp(200))

        def bad_parser(r):
            raise RuntimeError("parser boom")

        with self.assertRaises(RuntimeError) as cm:
            self._call(post, parser=bad_parser)
        self.assertEqual(str(cm.exception), "parser boom")
        self.assertEqual(post.call_count, 1)

    def test_primary_exhausts_and_falls_back(self):
        responses = [
            _Resp(500, text="e1"),
            _Resp(500, text="e2"),
            _Resp(500, text="e3"),
            _ok_resp("fallback-ok"),
        ]
        post = mock.Mock(side_effect=responses)
        out = self._call(post, url_fallbacks=["https://fb.test/api"])
        self.assertEqual(out, "fallback-ok")
        self.assertEqual(post.call_count, 4)
        self.assertEqual(post.call_args_list[3].args[0], "https://fb.test/api")
        self.assertEqual(self.clock.sleeps, [3, 3])

    def test_fallback_gets_single_attempt(self):
        responses = [
            _Resp(400, text="primary-no"),
            _Resp(500, text="fallback-err"),
        ]
        post = mock.Mock(side_effect=responses)
        with self.assertRaises(RuntimeError) as cm:
            self._call(post, url_fallbacks=["https://fb.test/api"])
        self.assertEqual(post.call_count, 2)
        self.assertEqual(self.clock.sleeps, [])
        self.assertIn("Причина: HTTP 500: fallback-err", str(cm.exception))

    def test_fallbacks_deduplicated_and_empties_skipped(self):
        responses = [_Resp(400, text="no"), _ok_resp("fb")]
        post = mock.Mock(side_effect=responses)
        out = self._call(
            post,
            url_fallbacks=[
                "https://example.test/api",
                "",
                None,
                "https://fb.test/api",
                "https://fb.test/api",
            ],
        )
        self.assertEqual(out, "fb")
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[1].args[0], "https://fb.test/api")

    def test_connection_error_on_primary_is_retried(self):
        post = mock.Mock(side_effect=[
            requests.ConnectionError("Connection refused"),
            _ok_resp("ok"),
        ])
        out = self._call(post)
        self.assertEqual(out, "ok")
        self.assertEqual(post.call_count, 2)
        self.assertEqual(self.clock.sleeps, [3])

    def test_connection_error_on_fallback_breaks(self):
        post = mock.Mock(side_effect=[
            _Resp(400, text="primary-no"),
            requests.ConnectionError("Connection refused"),
        ])
        with self.assertRaises(RuntimeError) as cm:
            self._call(post, url_fallbacks=["https://fb.test/api"])
        self.assertEqual(post.call_count, 2)
        self.assertEqual(self.clock.sleeps, [])
        self.assertIn("Причина: сеть: Connection refused", str(cm.exception))

    def test_generic_request_exception_retried(self):
        responses = [requests.ReadTimeout("read timed out"), _ok_resp("ok")]
        post = mock.Mock(side_effect=responses)
        out = self._call(post)
        self.assertEqual(out, "ok")
        self.assertEqual(post.call_count, 2)
        self.assertEqual(self.clock.sleeps, [3])

    def test_error_text_redacted(self):
        secret = "hf_super_secret_value_123"
        post = mock.Mock(return_value=_Resp(400, text=f"token {secret} leaked"))
        with mock.patch.dict(os.environ, {"HF_TOKEN": secret}):
            with self.assertRaises(RuntimeError) as cm:
                self._call(post)
        msg = str(cm.exception)
        self.assertNotIn(secret, msg)
        self.assertIn("token *** leaked", msg)

    def test_print_redacts_secret(self):
        secret = "hf_super_secret_value_123"
        post = mock.Mock(return_value=_Resp(500, text=f"token {secret} leaked"))
        with mock.patch.dict(os.environ, {"HF_TOKEN": secret}):
            with self.assertRaises(RuntimeError):
                self._call(post, max_attempts=1)
        printed = self._printed()
        self.assertNotIn(secret, printed)
        self.assertIn("***", printed)


if __name__ == "__main__":
    unittest.main()
