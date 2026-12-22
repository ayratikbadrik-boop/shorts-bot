# -*- coding: utf-8 -*-
"""Тесты рефакторинга HF-модулей (общие хелперы и вынесенный Gradio-клиент)."""
import ast
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from shorts_bot.hf import gs_gradio_client  # noqa: E402
from shorts_bot.hf import gs_hf_animate as anim  # noqa: E402
from shorts_bot.hf import gs_hf_common as common  # noqa: E402
from shorts_bot.hf import gs_hf_image as hi  # noqa: E402


class TestRefactorStructure(unittest.TestCase):
    def test_gradio_client_reexport(self):
        self.assertIs(anim.GradioHttpClient,
                      gs_gradio_client.GradioHttpClient)
        self.assertIs(anim.HFQuotaExhausted,
                      gs_gradio_client.HFQuotaExhausted)

    def test_common_reexports(self):
        for name in ("_space_base_url", "_is_allowed_download_url",
                     "_is_quota_error", "_SafeRedirectHandler"):
            self.assertIs(getattr(anim, name), getattr(common, name), name)
            self.assertIs(getattr(hi, name), getattr(common, name), name)
        for name in ("_ALLOWED_DOWNLOAD_HOSTS", "_ALLOWED_DOWNLOAD_SUFFIXES",
                     "_QUOTA_MARKERS"):
            self.assertEqual(getattr(anim, name), getattr(common, name), name)
            self.assertEqual(getattr(hi, name), getattr(common, name), name)

    def test_common_is_leaf(self):
        src = Path(common.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src)
        mods = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module.startswith("shorts_bot."):
                    # Пакетная форма: from shorts_bot.infra import gs_settings
                    # или from shorts_bot.infra.gs_settings import ...
                    parts = node.module.split(".")
                    if len(parts) >= 3:
                        mods.add(parts[2])
                    else:
                        mods.update(a.name for a in node.names)
                else:
                    mods.add(node.module.split(".")[0])
        # gs_settings — новый leaf-слой настроек (только stdlib, без gs_*).
        self.assertEqual(mods - set(sys.stdlib_module_names) - {"gs_settings"}, set())


class TestPatchSemantics(unittest.TestCase):
    def test_animate_trusted_hosts_uses_patched_spaces_list(self):
        with mock.patch.object(anim, "_spaces_list",
                               return_value=["owner/Patch-Space"]):
            hosts = anim._trusted_download_hosts()
        self.assertEqual(hosts, {"owner-patch-space.hf.space"})

    def test_animate_spaces_list_env(self):
        with mock.patch.dict(os.environ, {"HF_I2V_SPACE": "a/b, bad ,c/d"}):
            self.assertEqual(anim._spaces_list(), ["a/b", "c/d"])
        with mock.patch.dict(os.environ, {"HF_I2V_SPACE": "off"}):
            self.assertEqual(anim._spaces_list(), [])
        with mock.patch.dict(os.environ, {"HF_I2V_SPACE": "bad"}):
            with self.assertRaises(anim.HFAnimSkipped):
                anim._spaces_list()

    def test_image_spaces_list_env(self):
        with mock.patch.dict(os.environ,
                             {"HF_IMAGE_SPACE": '"owner/name", bad ,X/Y'}):
            self.assertEqual(hi._spaces_list(), ["owner/name", "X/Y"])
        with mock.patch.dict(os.environ, {"HF_IMAGE_SPACE": "none"}):
            self.assertEqual(hi._spaces_list(), [])
        with mock.patch.dict(os.environ, {"HF_IMAGE_SPACE": "bad"}):
            with self.assertRaises(hi.HFImageSkipped):
                hi._spaces_list()

    def test_mask(self):
        self.assertEqual(anim._mask("token abc", "abc"), "token ***")
        self.assertEqual(hi._mask("token abc", "abc"), "token ***")


if __name__ == "__main__":
    unittest.main()
