# -*- coding: utf-8 -*-
import os
import unittest
from unittest.mock import MagicMock, patch

import gs_publish


class TestEnvInt(unittest.TestCase):
    def test_missing(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("T_PUB_INT", None)
            self.assertEqual(gs_publish._env_int("T_PUB_INT", 5), 5)

    def test_valid(self):
        with patch.dict(os.environ, {"T_PUB_INT": "24"}):
            self.assertEqual(gs_publish._env_int("T_PUB_INT", 5), 24)

    def test_quoted(self):
        with patch.dict(os.environ, {"T_PUB_INT": '"24"'}):
            self.assertEqual(gs_publish._env_int("T_PUB_INT", 5), 24)

    def test_invalid_falls_back(self):
        with patch.dict(os.environ, {"T_PUB_INT": "abc"}):
            self.assertEqual(gs_publish._env_int("T_PUB_INT", 5), 5)


class TestErrors(unittest.TestCase):
    def test_vk_api_error(self):
        e = gs_publish.VkApiError("wall.post", 5, "bad token")
        self.assertEqual(e.method, "wall.post")
        self.assertEqual(e.code, 5)
        self.assertIn("VK wall.post error 5", str(e))

    def test_ambiguous_and_skipped(self):
        self.assertTrue(issubclass(gs_publish.VkAmbiguous, RuntimeError))
        self.assertTrue(issubclass(gs_publish.PublishSkipped, RuntimeError))


class TestVkWebToken(unittest.TestCase):
    def test_returns_token(self):
        fake = MagicMock()
        fake.raise_for_status.return_value = None
        fake.json.return_value = {"access_token": "abc123"}
        fake.text = ""
        with patch("gs_publish.requests.post", return_value=fake):
            self.assertEqual(gs_publish._vk_web_token("tok"), "abc123")

    def test_no_token_returns_none(self):
        fake = MagicMock()
        fake.raise_for_status.return_value = None
        fake.json.side_effect = ValueError("not json")
        fake.text = ""
        with patch("gs_publish.requests.post", return_value=fake):
            self.assertIsNone(gs_publish._vk_web_token("tok"))


if __name__ == "__main__":
    unittest.main()
