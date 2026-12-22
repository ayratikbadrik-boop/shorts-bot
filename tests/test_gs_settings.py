# -*- coding: utf-8 -*-
"""Тесты единого слоя настроек gs_settings (leaf-модуль, без сети)."""

import os
import unittest
from unittest import mock

from shorts_bot.infra import gs_config
from shorts_bot.infra import gs_env
from shorts_bot.infra import gs_settings


class GsSettingsTest(unittest.TestCase):
    def test_get_str_default_and_cleaning(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(gs_settings.get_str("GS_SET_UNSET"), "")
            self.assertEqual(gs_settings.get_str("GS_SET_UNSET", "def"), "def")
        with mock.patch.dict(os.environ, {"GS_SET_STR": ' " hello " '}, clear=False):
            self.assertEqual(gs_settings.get_str("GS_SET_STR"), "hello")
        with mock.patch.dict(os.environ, {"GS_SET_STR": "   "}, clear=False):
            self.assertEqual(gs_settings.get_str("GS_SET_STR", "def"), "def")

    def test_get_str_reads_at_call_time(self):
        with mock.patch.dict(os.environ, {"GS_SET_LATE": "a"}, clear=False):
            self.assertEqual(gs_settings.get_str("GS_SET_LATE"), "a")
        with mock.patch.dict(os.environ, {"GS_SET_LATE": "b"}, clear=False):
            self.assertEqual(gs_settings.get_str("GS_SET_LATE"), "b")

    def test_get_raw_distinguishes_unset_and_empty(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(gs_settings.get_raw("GS_SET_RAW"))
        with mock.patch.dict(os.environ, {"GS_SET_RAW": ""}, clear=False):
            self.assertEqual(gs_settings.get_raw("GS_SET_RAW"), "")

    def test_get_secret(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(gs_settings.get_secret("GS_SET_SECRET"), "")
        with mock.patch.dict(os.environ, {"GS_SET_SECRET": "  token-123  "}, clear=False):
            self.assertEqual(gs_settings.get_secret("GS_SET_SECRET"), "token-123")
        with mock.patch.dict(os.environ, {"GS_SET_SECRET": "   "}, clear=False):
            self.assertEqual(gs_settings.get_secret("GS_SET_SECRET"), "")

    def test_get_int(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(gs_settings.get_int("GS_SET_INT", 7), 7)
        with mock.patch.dict(os.environ, {"GS_SET_INT": " 42 "}, clear=False):
            self.assertEqual(gs_settings.get_int("GS_SET_INT", 7), 42)
        with mock.patch.dict(os.environ, {"GS_SET_INT": '" -3 "'}, clear=False):
            self.assertEqual(gs_settings.get_int("GS_SET_INT", 7), -3)
        with mock.patch.dict(os.environ, {"GS_SET_INT": ""}, clear=False):
            self.assertEqual(gs_settings.get_int("GS_SET_INT", 7), 7)

    def test_get_int_invalid_raises_with_name_and_raw(self):
        with mock.patch.dict(os.environ, {"GS_SET_INT_BAD": "abc"}, clear=False):
            with self.assertRaises(ValueError) as ctx:
                gs_settings.get_int("GS_SET_INT_BAD", 7)
        self.assertIn("GS_SET_INT_BAD", str(ctx.exception))
        self.assertIn("abc", str(ctx.exception))

    def test_get_int_on_invalid_callback(self):
        seen = []
        with mock.patch.dict(os.environ, {"GS_SET_INT_BAD": "xx"}, clear=False):
            self.assertEqual(
                gs_settings.get_int("GS_SET_INT_BAD", 7, on_invalid=seen.append), 7)
        self.assertEqual(seen, ["xx"])

    def test_get_float(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(gs_settings.get_float("GS_SET_FLT", 1.5), 1.5)
        with mock.patch.dict(os.environ, {"GS_SET_FLT": " 2.5 "}, clear=False):
            self.assertEqual(gs_settings.get_float("GS_SET_FLT", 1.5), 2.5)
        with mock.patch.dict(os.environ, {"GS_SET_FLT": '"0.25"'}, clear=False):
            self.assertEqual(gs_settings.get_float("GS_SET_FLT", 1.5), 0.25)

    def test_get_float_invalid_raises_with_name_and_raw(self):
        with mock.patch.dict(os.environ, {"GS_SET_FLT_BAD": "not-a-number"}, clear=False):
            with self.assertRaises(ValueError) as ctx:
                gs_settings.get_float("GS_SET_FLT_BAD", 1.5)
        self.assertIn("GS_SET_FLT_BAD", str(ctx.exception))
        self.assertIn("not-a-number", str(ctx.exception))

    def test_get_float_on_invalid_callback(self):
        seen = []
        with mock.patch.dict(os.environ, {"GS_SET_FLT_BAD": "zz"}, clear=False):
            self.assertEqual(
                gs_settings.get_float("GS_SET_FLT_BAD", 1.5, on_invalid=seen.append), 1.5)
        self.assertEqual(seen, ["zz"])

    def test_get_bool(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIs(gs_settings.get_bool("GS_SET_BOOL", True), True)
            self.assertIs(gs_settings.get_bool("GS_SET_BOOL", False), False)
        for raw in ("1", "on", "yes", "true", " ON ", '"True"'):
            with mock.patch.dict(os.environ, {"GS_SET_BOOL": raw}, clear=False):
                self.assertIs(gs_settings.get_bool("GS_SET_BOOL", False), True, raw)
        for raw in ("0", "off", "no", "false", " OFF "):
            with mock.patch.dict(os.environ, {"GS_SET_BOOL": raw}, clear=False):
                self.assertIs(gs_settings.get_bool("GS_SET_BOOL", True), False, raw)

    def test_get_bool_unknown_uses_default_and_callback(self):
        seen = []
        with mock.patch.dict(os.environ, {"GS_SET_BOOL_BAD": "maybe"}, clear=False):
            self.assertIs(
                gs_settings.get_bool("GS_SET_BOOL_BAD", True, on_invalid=seen.append), True)
            self.assertIs(gs_settings.get_bool("GS_SET_BOOL_BAD", False), False)
        self.assertEqual(seen, ["maybe"])

    def test_get_flag(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIs(gs_settings.get_flag("GS_SET_FLAG"), True)
            self.assertIs(gs_settings.get_flag("GS_SET_FLAG", "off"), False)
        with mock.patch.dict(os.environ, {"GS_SET_FLAG": "off"}, clear=False):
            self.assertIs(gs_settings.get_flag("GS_SET_FLAG", "on"), False)
        with mock.patch.dict(os.environ, {"GS_SET_FLAG": '"off"'}, clear=False):
            self.assertIs(gs_settings.get_flag("GS_SET_FLAG", "on"), False)
        with mock.patch.dict(os.environ, {"GS_SET_FLAG": "anything"}, clear=False):
            self.assertIs(gs_settings.get_flag("GS_SET_FLAG", "off"), True)
        with mock.patch.dict(os.environ, {"GS_SET_FLAG": "on"}, clear=False):
            self.assertIs(gs_settings.get_flag("GS_SET_FLAG", "off"), True)


class GsEnvFacadeTest(unittest.TestCase):
    def test_facade_imports(self):
        from shorts_bot.infra.gs_env import clean_env, env_bool, env_float, env_int  # noqa: F401
        self.assertTrue(callable(clean_env) and callable(env_bool)
                        and callable(env_float) and callable(env_int))

    def test_facade_behavior(self):
        with mock.patch.dict(os.environ, {"GS_F_STR": ' "x" '}, clear=False):
            self.assertEqual(gs_env.clean_env("GS_F_STR"), "x")
        with mock.patch.dict(os.environ, {"GS_F_INT": "5"}, clear=False):
            self.assertEqual(gs_env.env_int("GS_F_INT", 1), 5)
        with mock.patch.dict(os.environ, {"GS_F_INT": "bad"}, clear=False):
            self.assertEqual(gs_env.env_int("GS_F_INT", 1), 1)
        with mock.patch.dict(os.environ, {"GS_F_FLT": "1.5"}, clear=False):
            self.assertAlmostEqual(gs_env.env_float("GS_F_FLT", 0.0), 1.5)
        with mock.patch.dict(os.environ, {"GS_F_FLT": "bad"}, clear=False):
            self.assertEqual(gs_env.env_float("GS_F_FLT", 0.25), 0.25)
        with mock.patch.dict(os.environ, {"GS_F_BOOL": " On "}, clear=False):
            self.assertIs(gs_env.env_bool("GS_F_BOOL", False), True)


class GsConfigPublicAttrsTest(unittest.TestCase):
    EXPECTED = [
        "YA_API_KEY", "FOLDER", "GPT_URL", "ART_URL", "HEADERS", "TTS_BACKEND",
        "TTS_FALLBACK", "YANDEX_VOICE_RU", "YANDEX_VOICE_RU2", "YANDEX_VOICE_EN",
        "YANDEX_VOICE_EN2", "SILERO_SPEAKER", "SILERO_SPEAKER2", "EN_YOUTUBE",
        "SILERO_SPEAKER_EN", "SILERO_SPEAKER2_EN", "SLOWDOWN", "DIALOGUE_PAUSE",
        "ANSWER_TEASE", "HOLIDAY_WINDOW", "TEASE_PAUSE", "TEASE_RU_LABEL",
        "TEASE_EN_LABEL", "LOOP_TAIL", "DONATE", "PARTNERS", "CHANNELS",
        "CHANNELS_EN", "GROUP", "COMMUNITY_TOKEN", "USER_TOKEN", "V", "TG",
        "TG_CHAT", "YT_MADE_FOR_KIDS", "HF_I2V_SPACE", "USE_KAGGLE", "KEEP_TMP",
        "KEEP_VIDEO", "MUSIC_VOLUME", "XF", "ZOOM_AMOUNT", "POP_VOLUME",
        "WHOOSH_VOLUME", "CAPTION_WORDS", "MAX_SCENE_DUR", "VIEW_W", "VIEW_H",
        "PRE_CROP_W", "PRE_CROP_H", "RENDER_FPS", "RENDER_CRF", "RENDER_MAXRATE",
        "RENDER_BUFSIZE", "MAX_TOTAL_SEC", "AUDIO_HIGHPASS_HZ", "AUDIO_LOWPASS_HZ",
        "AUDIO_COMP_THRESHOLD_DB", "AUDIO_COMP_RATIO", "IMAGE_CACHE_DIR",
        "HOOK_DUR", "HOOK_SIZE", "HOOK_Y", "CTA_DUR", "CTA_SIZE", "CTA_Y",
        "TEASE_Y", "TEASE_SIZE", "MUSIC_DUCK", "CAPTION_SIZE", "CAPTION_ACTIVE",
        "CAPTION_KEY", "CAPTION_IDLE", "CAPTION_BG", "CAPTION_POP", "CAPTION_Y",
        "CAPTION_MAX_W", "CTA_MAX_W", "TEASE_MAX_W", "LOGO_PATH",
        "WATERMARK_OPACITY", "WATERMARK_SIZE", "USED_TOPICS_FILE", "USED_MEMORY",
        "PROMPT_LIMIT", "PROGRESS_HEIGHT", "PROGRESS_MARGIN", "THUMB_W",
        "THUMB_H", "THUMB_MAX_BYTES", "THUMB_ON", "THUMB_TEXT", "THUMB_FONT",
        "WIKI_API", "WIKI_HEADERS", "STYLES",
    ]

    def test_public_attrs_preserved(self):
        missing = [name for name in self.EXPECTED if not hasattr(gs_config, name)]
        self.assertEqual(missing, [])
        self.assertEqual(len(self.EXPECTED), 96)

    def test_helpers_preserved(self):
        self.assertEqual(gs_config._safe_int("GS_CFG_MISSING", 7), 7)
        self.assertEqual(gs_config._safe_float("GS_CFG_MISSING", 0.5), 0.5)
        with mock.patch.dict(os.environ, {"GS_CFG_FLAG": "off"}, clear=False):
            self.assertIs(gs_config._flag("GS_CFG_FLAG", "on"), False)
        with mock.patch.dict(os.environ, {"GS_CFG_FLAG": "anything"}, clear=False):
            self.assertIs(gs_config._flag("GS_CFG_FLAG", "off"), True)


if __name__ == "__main__":
    unittest.main()
