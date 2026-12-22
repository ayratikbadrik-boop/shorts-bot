# -*- coding: utf-8 -*-
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from shorts_bot.infra import gs_cache

class TestImageCacheKey(unittest.TestCase):
    def key(self, **env):
        with patch.dict(os.environ, env, clear=True):
            return gs_cache.image_cache_key("prompt", "master", "style")

    def test_deterministic_and_hex16(self):
        k = self.key()
        self.assertEqual(k, self.key())
        self.assertEqual(len(k), 16)
        int(k, 16)

    def test_prompt_master_style_in_key(self):
        with patch.dict(os.environ, {}, clear=True):
            base = gs_cache.image_cache_key("p1", "m1", "s1")
            self.assertNotEqual(base, gs_cache.image_cache_key("p2", "m1", "s1"))
            self.assertNotEqual(base, gs_cache.image_cache_key("p1", "m2", "s1"))
            self.assertNotEqual(base, gs_cache.image_cache_key("p1", "m1", "s2"))

    def test_backend_switch_changes_key(self):
        self.assertNotEqual(self.key(), self.key(USE_HF_IMAGE="on"))
        self.assertNotEqual(self.key(GEN_BACKEND="hf"),
                            self.key(GEN_BACKEND="yandex"))
        self.assertNotEqual(self.key(USE_HF_IMAGE="0"),
                            self.key(USE_HF_IMAGE="1"))

    def test_model_and_params_change_key(self):
        base = self.key()
        variants = [
            {"HF_IMAGE_MODEL": "other/model"},
            {"HF_IMAGE_SPACE": "owner/space"},
            {"HF_IMG_W": "1024"},
            {"HF_IMG_H": "1024"},
            {"HF_IMAGE_STEPS": "8"},
            {"HF_IMAGE_GUIDANCE_SCALE": "3.5"},
            {"HF_IMAGE_SEED": "42"},
            {"HF_IMAGE_RANDOMIZE_SEED": "0"},
        ]
        for env in variants:
            with self.subTest(env=env):
                self.assertNotEqual(base, self.key(**env))

    def test_defaults_normalized_with_same_values(self):
        self.assertEqual(
            self.key(HF_IMG_W="768", HF_IMG_H="1344"),
            self.key(HF_IMG_W=" 768 ", HF_IMG_H=" 1344 "),
        )


class TestMetaCache(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.runs = Path(self._tmp.name) / "runs"
        self._patch = patch.object(gs_cache, "RUNS_DIR", self.runs)
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.addCleanup(self._tmp.cleanup)

    def _run_dir(self, run_id="r1"):
        return self.runs / run_id

    def _write_meta(self, run_id, text):
        d = self._run_dir(run_id)
        d.mkdir(parents=True, exist_ok=True)
        (d / "meta.json").write_text(text, encoding="utf-8")

    def test_get_meta_missing_file(self):
        self.assertEqual(gs_cache.get_meta("r1"), {"stages_done": []})

    def test_get_meta_broken_json(self):
        self._write_meta("r1", "{это не json")
        self.assertEqual(gs_cache.get_meta("r1"), {"stages_done": []})

    def test_mark_stage_and_stage_done(self):
        self.assertFalse(gs_cache.stage_done("r1", "images"))
        gs_cache.mark_stage("r1", "images")
        self.assertTrue(gs_cache.stage_done("r1", "images"))
        self.assertFalse(gs_cache.stage_done("r1", "video"))
        self.assertEqual(gs_cache.get_meta("r1"), {"stages_done": ["images"]})
        self.assertTrue((self._run_dir("r1") / "meta.json").exists())

    def test_mark_stage_idempotent(self):
        gs_cache.mark_stage("r1", "images")
        gs_cache.mark_stage("r1", "images")
        gs_cache.mark_stage("r1", "images")
        self.assertEqual(gs_cache.get_meta("r1")["stages_done"], ["images"])

    def test_mark_stage_keeps_other_keys(self):
        import json
        self._write_meta("r1", json.dumps({
            "stages_done": ["old"],
            "custom": {"x": 1},
            "note": "keep me",
        }))
        gs_cache.mark_stage("r1", "new")
        meta = gs_cache.get_meta("r1")
        self.assertEqual(meta["stages_done"], ["old", "new"])
        self.assertEqual(meta["custom"], {"x": 1})
        self.assertEqual(meta["note"], "keep me")

    def test_read_does_not_create_run_dir(self):
        self.assertEqual(gs_cache.get_meta("ghost"), {"stages_done": []})
        self.assertFalse(gs_cache.stage_done("ghost", "images"))
        self.assertFalse(self._run_dir("ghost").exists())

    def test_mkdir_oserror_not_fatal(self):
        with patch.object(Path, "mkdir", side_effect=PermissionError("denied")):
            gs_cache.mark_stage("r1", "images")  # не должно бросить
        self.assertFalse((self._run_dir("r1") / "meta.json").exists())

    def test_os_replace_error_cleans_tmp(self):
        with patch("shorts_bot.infra.gs_cache.os.replace", side_effect=OSError("replace failed")):
            gs_cache.mark_stage("r1", "images")  # не должно бросить
        d = self._run_dir("r1")
        self.assertFalse((d / "meta.json.tmp").exists())
        self.assertFalse((d / "meta.json").exists())

    def test_os_replace_error_keeps_existing_meta(self):
        self._write_meta("r1", '{"stages_done": ["old"]}')
        with patch("shorts_bot.infra.gs_cache.os.replace", side_effect=OSError("replace failed")):
            gs_cache.mark_stage("r1", "new")
        self.assertEqual(gs_cache.get_meta("r1"), {"stages_done": ["old"]})
        self.assertFalse((self._run_dir("r1") / "meta.json.tmp").exists())

if __name__ == "__main__":
    unittest.main()
