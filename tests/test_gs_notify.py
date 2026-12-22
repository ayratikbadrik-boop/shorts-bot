# -*- coding: utf-8 -*-
import contextlib
import importlib
import io
import os
import unittest
from unittest.mock import MagicMock, patch

import requests

from shorts_bot.publish import gs_notify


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
             patch.object(gs_notify, "TG_STATUS_CHAT_ID", "1"), \
             patch("shorts_bot.publish.gs_notify.requests.post", return_value=fake):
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
             patch.object(gs_notify, "TG_STATUS_CHAT_ID", "1"), \
             patch("shorts_bot.publish.gs_notify.requests.post", side_effect=boom):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                gs_notify._send("hello")
            out = buf.getvalue()
            self.assertNotIn("123:ABC", out)
            self.assertIn("RequestException", out)

    def test_disabled_skips(self):
        with patch.object(gs_notify, "NOTIFY_ENABLED", False), \
             patch("shorts_bot.publish.gs_notify.requests.post") as mock_post:
            gs_notify._send("hello")
            mock_post.assert_not_called()


class TestNotifyBuilders(unittest.TestCase):
    def test_failure_escapes(self):
        with patch.object(gs_notify, "_send") as mock_send:
            gs_notify.notify_failure("run1", "render", "<script>alert(1)</script>")
            text = mock_send.call_args[0][0]
            self.assertNotIn("<script>", text)
            self.assertIn("&lt;script&gt;", text)



class TestStatusesDefaultOff(unittest.TestCase):
    """Статусы выключены по умолчанию и идут только в TG_STATUS_CHAT_ID."""

    def _reload(self, env):
        with patch.dict(os.environ, {}, clear=False):
            for k in ("TG_NOTIFY_STATUSES", "TG_STATUS_CHAT_ID", "TG_CHAT_ID"):
                os.environ.pop(k, None)
            for k, v in env.items():
                os.environ[k] = v
            return importlib.reload(gs_notify)

    def tearDown(self):
        importlib.reload(gs_notify)

    def test_default_off(self):
        mod = self._reload({})
        self.assertFalse(mod.NOTIFY_ENABLED)

    def test_default_off_does_not_send(self):
        mod = self._reload({"TG_STATUS_CHAT_ID": "42"})
        self.assertFalse(mod.NOTIFY_ENABLED)
        with patch.object(mod, "TG_TOKEN", "123:ABC"), \
             patch.object(mod.requests, "post") as mock_post:
            mod.notify_success("r1", "Тема")
            mod.notify_failure("r1", "render", "boom")
        mock_post.assert_not_called()

    def test_env_on_sends_only_to_status_chat(self):
        mod = self._reload({"TG_NOTIFY_STATUSES": "on", "TG_STATUS_CHAT_ID": "42"})
        self.assertTrue(mod.NOTIFY_ENABLED)
        self.assertEqual(mod.TG_STATUS_CHAT_ID, "42")
        resp = MagicMock(status_code=200)
        with patch.object(mod, "TG_TOKEN", "123:ABC"), \
             patch.object(mod.requests, "post", return_value=resp) as mock_post:
            mod.notify_success("r1", "Тема", url="https://youtu.be/x")
            mod.notify_failure("r1", "render", "boom")
        self.assertEqual(mock_post.call_count, 2)
        for c in mock_post.call_args_list:
            self.assertEqual(c.kwargs["json"]["chat_id"], "42")

    def test_env_on_without_status_chat_never_uses_channel(self):
        # TG_CHAT_ID (канал публикаций) не используется для статусов.
        mod = self._reload({"TG_NOTIFY_STATUSES": "on", "TG_CHAT_ID": "999"})
        self.assertTrue(mod.NOTIFY_ENABLED)
        self.assertEqual(mod.TG_STATUS_CHAT_ID, "")
        with patch.object(mod, "TG_TOKEN", "123:ABC"), \
             patch.object(mod.requests, "post") as mock_post:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                mod.notify_failure("r1", "render", "boom")
        mock_post.assert_not_called()
        self.assertIn("[notify]", buf.getvalue())

    def test_env_on_without_credentials_skips(self):
        mod = self._reload({"TG_NOTIFY_STATUSES": "on"})
        with patch.object(mod, "TG_TOKEN", ""), \
             patch.object(mod, "TG_STATUS_CHAT_ID", ""), \
             patch.object(mod.requests, "post") as mock_post:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                mod.notify_failure("r1", "render", "boom")
        mock_post.assert_not_called()
        self.assertIn("[notify]", buf.getvalue())

    def test_env_off_disables(self):
        mod = self._reload({"TG_NOTIFY_STATUSES": "off", "TG_STATUS_CHAT_ID": "42"})
        self.assertFalse(mod.NOTIFY_ENABLED)
        with patch.object(mod, "TG_TOKEN", "123:ABC"), \
             patch.object(mod.requests, "post") as mock_post:
            mod.notify_success("r1", "Тема")
            mod.notify_manual("r1", "Тема", manual=["VK"])
            mod.notify_failure("r1", "render", "boom")
        mock_post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
