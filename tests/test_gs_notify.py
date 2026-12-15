# -*- coding: utf-8 -*-
import contextlib
import io
import unittest
from unittest.mock import MagicMock, patch

import requests

import gs_notify


class TestEsc(unittest.TestCase):
    def test_escapes_html(self):
        self.assertEqual(gs_notify._esc("<b>"), "&lt;b&gt;")
        self.assertEqual(gs_notify._esc("a & b"), "a &amp; b")

    def test_non_str(self):
        self.assertEqual(gs_notify._esc(1), "1")


class TestFlag(unittest.TestCase):
    def test_flag(self):
        with patch.dict("os.environ", {}, clear=False):
            import os
            os.environ.pop("T_NF", None)
            self.assertFalse(gs_notify._flag("T_NF", "off"))
        with patch.dict("os.environ", {"T_NF": "on"}):
            self.assertTrue(gs_notify._flag("T_NF", "off"))


class TestSend(unittest.TestCase):
    def test_masks_token_on_http_error(self):
        fake = MagicMock()
        fake.status_code = 400
        fake.text = "bad 123:ABC token in body"
        with patch.object(gs_notify, "NOTIFY_ENABLED", True), \
             patch.object(gs_notify, "TG_TOKEN", "123:ABC"), \
             patch.object(gs_notify, "TG_CHAT_ID", "1"), \
             patch("gs_notify.requests.post", return_value=fake):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                gs_notify._send("hello")
            out = buf.getvalue()
            self.assertNotIn("123:ABC", out)
            self.assertIn("***", out)

    def test_masks_token_on_exception(self):
        def boom(*a, **k):
            raise requests.RequestException("https://api.telegram.org/bot123:ABC/sendMessage")
        with patch.object(gs_notify, "NOTIFY_ENABLED", True), \
             patch.object(gs_notify, "TG_TOKEN", "123:ABC"), \
             patch.object(gs_notify, "TG_CHAT_ID", "1"), \
             patch("gs_notify.requests.post", side_effect=boom):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                gs_notify._send("hello")
            out = buf.getvalue()
            self.assertNotIn("123:ABC", out)
            self.assertIn("RequestException", out)

    def test_disabled_skips(self):
        with patch.object(gs_notify, "NOTIFY_ENABLED", False), \
             patch("gs_notify.requests.post") as mock_post:
            gs_notify._send("hello")
            mock_post.assert_not_called()


class TestNotifyBuilders(unittest.TestCase):
    def test_failure_escapes(self):
        with patch.object(gs_notify, "_send") as mock_send:
            gs_notify.notify_failure("run1", "render", "<script>alert(1)</script>")
            text = mock_send.call_args[0][0]
            self.assertNotIn("<script>", text)
            self.assertIn("&lt;script&gt;", text)


if __name__ == "__main__":
    unittest.main()
