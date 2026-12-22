# -*- coding: utf-8 -*-
import importlib
import os
import sys
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tests._stubs import install_moviepy_stub  # noqa: E402
install_moviepy_stub()

import generate_short  # noqa: E402


_MOVED = {
    "gs_logging": [
        "_setup_logging", "_RedactingFormatter",
    ],
    "gs_animate_batch": [
        "_MIN_PIPELINE_LEFT", "_kaggle_policy", "_kaggle_mode_label",
        "_accepts_deadline", "_upscale_anim", "_animate_batch",
    ],
    "gs_topic_choice": [
        "_topics_similar", "_BANNED_STARTS", "_is_template_topic",
        "_choose_topic",
    ],
    "gs_run_summary": [
        "_PLATFORM_BY_NAME", "_utc_iso", "_video_duration_sec",
        "_platform_summary", "_summary_status", "_early_exit_summary",
        "_build_run_summary", "_write_run_summary", "_report_result",
    ],
    "gs_publish_stage": [
        "MANIFEST_VIDEO_RU", "MANIFEST_VIDEO_EN", "_persist_thumb",
        "_build_manifest", "_write_run_manifest", "_planned_publish_keys",
        "_print_publish_plan", "_rel_in_run_dir", "_plan_from_manifest",
        "_state_from_manifest",
    ],
    "gs_duration_fit": [
        "_FIT_MIN_WORDS", "_FIT_MARGIN_SEC", "_FIT_MAX_ROUNDS",
        "_fit_clips_duration",
    ],
}


_PACKAGE = {
    "gs_logging": "shorts_bot.infra",
    "gs_animate_batch": "shorts_bot.media",
    "gs_topic_choice": "shorts_bot.content",
    "gs_run_summary": "shorts_bot.infra",
    "gs_publish_stage": "shorts_bot.publish",
    "gs_duration_fit": "shorts_bot.media",
}


class TestGsRefactor(unittest.TestCase):
    def test_reexports_identity(self):
        for mod_name, names in _MOVED.items():
            mod = importlib.import_module(f"{_PACKAGE[mod_name]}.{mod_name}")
            for name in names:
                self.assertTrue(
                    hasattr(generate_short, name),
                    f"{name} отсутствует в generate_short",
                )
                self.assertIs(
                    getattr(generate_short, name),
                    getattr(mod, name),
                    f"generate_short.{name} не тот же объект, что {mod.__name__}.{name}",
                )

    def test_generate_short_has_no_direct_env_reads(self):
        path = os.path.join(_ROOT, "generate_short.py")
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("os.getenv", src)
        self.assertNotIn("os.environ.get", src)

    def test_patched_globals_stay_on_generate_short(self):
        for name in (
            "time", "subprocess", "log", "tempfile", "run_dir", "gs_progress",
            "notify_manual", "notify_failure", "make_clip", "_fit_scene_text",
            "hf_animate_scenes_batch", "kaggle_animate_scenes_batch",
            "HFAnimSkipped", "KaggleSkipped", "MAX_TOTAL_SEC",
        ):
            self.assertTrue(hasattr(generate_short, name), name)


if __name__ == "__main__":
    unittest.main()
