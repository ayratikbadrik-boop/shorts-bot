# -*- coding: utf-8 -*-
"""Тесты проверки конфигурации (gs_config_check) и CLI (gs_cli, --check-config).

Покрытие:
* дефолты/валидный env — ни ошибок, ни предупреждений;
* каждый тип ошибки (площадки, GEN_BACKEND, VK_MODE, числа);
* предупреждения (TTS_BACKEND, булевы флаги, дубли площадок, EN_YOUTUBE);
* отчёт --check-config: коды возврата 0/1, секреты не печатаются;
* разбор аргументов и --help (на русском, с примерами);
* шлюз в generate_short.main: код 2 до создания прогона, предупреждения в лог;
* реальный запуск CLI в подпроцессе (--help, --check-config, ошибка конфигурации).
"""
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tests._stubs import install_moviepy_stub  # noqa: E402

install_moviepy_stub()

from shorts_bot import pipeline as generate_short  # noqa: E402
from shorts_bot import gs_cli  # noqa: E402
from shorts_bot.infra import gs_config_check  # noqa: E402
from shorts_bot.infra.gs_config_check import check_config, format_report  # noqa: E402


def _yt_ready_env(**extra):
    """Окружение, в котором английская версия на YouTube полностью настроена."""
    env = {
        "YT_REFRESH_TOKEN": "refresh-token-value",
        "YT_CLIENT_ID": "client-id-value",
        "YT_CLIENT_SECRET": "client-secret-value",
        "YT_UPLOAD": "on",
    }
    env.update(extra)
    return env


class TestCheckConfigValid(unittest.TestCase):
    def test_empty_env_is_valid(self):
        self.assertEqual(check_config({}), ([], []))

    def test_missing_env_uses_os_environ(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(check_config(), ([], []))

    def test_env_example_values_are_valid(self):
        env = {
            "PLATFORMS": "vk,telegram,youtube",
            "GEN_BACKEND": "hf",
            "TTS_BACKEND": "yandex",
            "TTS_FALLBACK": "on",
            "EN_YOUTUBE": "off",
            "YT_UPLOAD": "on",
            "YT_MADE_FOR_KIDS": "off",
            "VK_MODE": "wall",
            "TG_NOTIFY_STATUSES": "off",
            "HF_ANIM_DEADLINE_SEC": "300",
            "ANIM_UPSCALE": "on",
            "USE_HF_IMAGE": "off",
            "USE_KAGGLE": "off",
            "ANSWER_TEASE": "on",
            "MAX_TOTAL_SEC": "58",
            "RENDER_FPS": "30",
            "STAGE_RETRIES": "1",
            "STAGE_RETRY_BACKOFF_SEC": "5",
            "STAGE_TIMEOUT_SEC": "0",
            "THUMBNAIL": "on",
            "THUMB_TEXT": "on",
            "TTS_CACHE": "1",
            "KEEP_VIDEO": "off",
            "KEEP_TMP": "off",
            "QA_ENABLED": "on",
        }
        self.assertEqual(check_config(env), ([], []))

    def test_quoted_and_lowercase_values_are_valid(self):
        env = {
            "PLATFORMS": " VK , Telegram , YouTube ",
            "GEN_BACKEND": " HF ",
            "TTS_BACKEND": "Yandex",
            "VK_MODE": " Clip ",
            "STAGE_RETRIES": "2",
            "STAGE_RETRY_BACKOFF_SEC": "1.5",
            "STAGE_TIMEOUT_SEC": "0",
            "STAGE_TIMEOUT_SCRIPT": "120",
            "STAGE_TIMEOUT_IMAGES": "60.5",
            "HF_ANIM_PARALLEL": "4",
            "HF_ANIM_DEADLINE_SEC": "300",
            "EN_YOUTUBE": "off",
            "YT_UPLOAD": "yes",
        }
        self.assertEqual(check_config(env), ([], []))

    def test_alternative_backends_and_vk_manual(self):
        env = {
            "PLATFORMS": "youtube",
            "GEN_BACKEND": "yandex",
            "TTS_BACKEND": "silero",
            "VK_MODE": "manual",
            "EN_YOUTUBE": "on",
            "YT_REFRESH_TOKEN": "r",
            "YT_CLIENT_ID": "c",
            "YT_CLIENT_SECRET": "s",
        }
        self.assertEqual(check_config(env), ([], []))

    def test_check_config_does_not_modify_env(self):
        env = {"PLATFORMS": "vk,vk", "STAGE_RETRIES": "abc", "YANDEX_API_KEY": "x"}
        snapshot = dict(env)
        check_config(env)
        self.assertEqual(env, snapshot)


class TestPlatforms(unittest.TestCase):
    def test_each_supported_platform_is_valid(self):
        for value in ("vk", "telegram", "youtube", "vk,telegram,youtube", "youtube,vk"):
            with self.subTest(value=value):
                self.assertEqual(check_config({"PLATFORMS": value}), ([], []))

    def test_unknown_platform_is_error(self):
        errors, warnings = check_config({"PLATFORMS": "vk,tiktok"})
        self.assertEqual(len(errors), 1)
        self.assertIn("PLATFORMS", errors[0])
        self.assertIn("tiktok", errors[0])
        self.assertIn("v", errors[0])
        self.assertEqual(warnings, [])

    def test_garbage_platform_is_error(self):
        errors, _ = check_config({"PLATFORMS": " VK , rutube "})
        self.assertEqual(len(errors), 1)
        self.assertIn("rutube", errors[0])

    def test_only_empty_items_is_error(self):
        for value in (" , ,", "   ", ",,,"):
            with self.subTest(value=value):
                errors, _ = check_config({"PLATFORMS": value})
                self.assertEqual(len(errors), 1)
                self.assertIn("PLATFORMS", errors[0])
                self.assertIn("ни одной площадки", errors[0])

    def test_quoted_platform_is_unknown(self):
        # Код не снимает кавычки со всего списка: '""' — это элемент "«""»",
        # а не пустой список, поэтому это ошибка, а не дефолт.
        errors, _ = check_config({"PLATFORMS": '""'})
        self.assertEqual(len(errors), 1)
        self.assertIn("PLATFORMS", errors[0])

    def test_duplicates_are_warning(self):
        errors, warnings = check_config({"PLATFORMS": "vk,vk,telegram"})
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("дважды", warnings[0])
        self.assertIn("vk", warnings[0])

    def test_empty_items_are_warning(self):
        errors, warnings = check_config({"PLATFORMS": "vk,,telegram,"})
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("пустые элементы", warnings[0])

    def test_vk_clip_is_service_warning(self):
        errors, warnings = check_config({"PLATFORMS": "vk,vk_clip"})
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("vk_clip", warnings[0])
        self.assertIn("служебная", warnings[0])


class TestBackendsAndVkMode(unittest.TestCase):
    def test_gen_backend_values(self):
        for value in ("hf", "yandex", "HF", " Yandex "):
            with self.subTest(value=value):
                self.assertEqual(check_config({"GEN_BACKEND": value}), ([], []))

    def test_gen_backend_garbage_is_error(self):
        for value in ("openai", "gpt", "hffff"):
            with self.subTest(value=value):
                errors, warnings = check_config({"GEN_BACKEND": value})
                self.assertEqual(len(errors), 1)
                self.assertIn("GEN_BACKEND", errors[0])
                self.assertIn("hf или yandex", errors[0])

    def test_gen_backend_in_quotes_is_error(self):
        # Код читает GEN_BACKEND без снятия кавычек — '"yandex"' молча стал бы hf.
        errors, _ = check_config({"GEN_BACKEND": '"yandex"'})
        self.assertEqual(len(errors), 1)
        self.assertIn("GEN_BACKEND", errors[0])

    def test_tts_backend_unknown_is_warning_not_error(self):
        errors, warnings = check_config({"TTS_BACKEND": "elevenlabs"})
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("TTS_BACKEND", warnings[0])
        self.assertIn("yandex", warnings[0])

    def test_tts_backend_known_and_case_insensitive(self):
        for value in ("yandex", "silero", " SILERO ", '"yandex"'):
            with self.subTest(value=value):
                self.assertEqual(check_config({"TTS_BACKEND": value}), ([], []))

    def test_vk_mode_values(self):
        for value in ("wall", "clip", "manual", " WALL ", "Clip"):
            with self.subTest(value=value):
                self.assertEqual(check_config({"VK_MODE": value}), ([], []))

    def test_vk_mode_garbage_is_error(self):
        for value in ("stories", "reels", "wallclip"):
            with self.subTest(value=value):
                errors, _ = check_config({"VK_MODE": value})
                self.assertEqual(len(errors), 1)
                self.assertIn("VK_MODE", errors[0])
                self.assertIn("wall, clip или manual", errors[0])

    def test_vk_mode_in_quotes_is_error(self):
        errors, _ = check_config({"VK_MODE": '"clip"'})
        self.assertEqual(len(errors), 1)
        self.assertIn("VK_MODE", errors[0])


# (переменная, значение) — каждый случай обязан дать ошибку с именем переменной.
_ERROR_CASES = [
    ("PLATFORMS", "tiktok"),
    ("PLATFORMS", ",,"),
    ("GEN_BACKEND", "openai"),
    ("VK_MODE", "stories"),
    ("MAX_TOTAL_SEC", "0"),
    ("MAX_TOTAL_SEC", "-5"),
    ("MAX_TOTAL_SEC", "abc"),
    ("MAX_TOTAL_SEC", "58.5"),
    ("STAGE_RETRIES", "-1"),
    ("STAGE_RETRIES", "много"),
    ("STAGE_RETRIES", "1.5"),
    ("STAGE_RETRY_BACKOFF_SEC", "-1"),
    ("STAGE_RETRY_BACKOFF_SEC", "abc"),
    ("STAGE_RETRY_BACKOFF_SEC", "nan"),
    ("STAGE_TIMEOUT_SEC", "-5"),
    ("STAGE_TIMEOUT_SEC", "abc"),
    ("STAGE_TIMEOUT_SEC", "inf"),
    ("STAGE_TIMEOUT_SCRIPT", "-1"),
    ("STAGE_TIMEOUT_IMAGES", "abc"),
    ("STAGE_TIMEOUT_TTS", "nan"),
    ("HF_ANIM_PARALLEL", "0"),
    ("HF_ANIM_PARALLEL", "5"),
    ("HF_ANIM_PARALLEL", "-1"),
    ("HF_ANIM_PARALLEL", "abc"),
    ("HF_ANIM_DEADLINE_SEC", "0"),
    ("HF_ANIM_DEADLINE_SEC", "-10"),
    ("HF_ANIM_DEADLINE_SEC", "abc"),
    ("HF_ANIM_DEADLINE_SEC", "inf"),
]


class TestNumberErrors(unittest.TestCase):
    def test_each_invalid_value_is_error(self):
        for name, value in _ERROR_CASES:
            with self.subTest(name=name, value=value):
                errors, _warnings = check_config({name: value})
                self.assertTrue(errors, f"{name}={value!r}: ожидалась ошибка")
                self.assertTrue(any(name in e for e in errors), errors)

    def test_max_total_sec_boundaries(self):
        for value in ("10", "58", "60"):
            with self.subTest(value=value):
                self.assertEqual(check_config({"MAX_TOTAL_SEC": value}), ([], []))
        for value in ("1", "9", "61", "999"):
            with self.subTest(value=value):
                errors, warnings = check_config({"MAX_TOTAL_SEC": value})
                self.assertEqual(errors, [])
                self.assertEqual(len(warnings), 1)
                self.assertIn("MAX_TOTAL_SEC", warnings[0])

    def test_stage_retries_zero_and_positive_ok(self):
        for value in ("0", "1", "5"):
            with self.subTest(value=value):
                self.assertEqual(check_config({"STAGE_RETRIES": value}), ([], []))

    def test_backoff_and_timeout_zero_and_float_ok(self):
        env = {
            "STAGE_RETRY_BACKOFF_SEC": "0",
            "STAGE_TIMEOUT_SEC": "0",
            "STAGE_TIMEOUT_PUBLISH": "0",
            "HF_ANIM_DEADLINE_SEC": "0.5",
            "HF_ANIM_PARALLEL": "1",
            "MAX_TOTAL_SEC": "10",
        }
        self.assertEqual(check_config(env), ([], []))

    def test_hf_anim_parallel_range(self):
        for value in ("1", "2", "3", "4"):
            with self.subTest(value=value):
                self.assertEqual(check_config({"HF_ANIM_PARALLEL": value}), ([], []))
        for value in ("0", "5", "-1", "2.5", "два"):
            with self.subTest(value=value):
                errors, _ = check_config({"HF_ANIM_PARALLEL": value})
                self.assertTrue(errors)
                self.assertIn("HF_ANIM_PARALLEL", errors[0])

    def test_empty_numeric_values_use_defaults(self):
        env = {
            "MAX_TOTAL_SEC": "",
            "STAGE_RETRIES": "",
            "STAGE_RETRY_BACKOFF_SEC": "",
            "STAGE_TIMEOUT_SEC": "",
            "HF_ANIM_PARALLEL": "",
            "HF_ANIM_DEADLINE_SEC": "",
        }
        self.assertEqual(check_config(env), ([], []))

    def test_stage_timeout_error_names_specific_variable(self):
        errors, _ = check_config({"STAGE_TIMEOUT_RENDER_EN": "abc"})
        self.assertEqual(len(errors), 1)
        self.assertIn("STAGE_TIMEOUT_RENDER_EN", errors[0])


class TestBoolFlags(unittest.TestCase):
    VALID_LITERALS = ("1", "on", "yes", "true", "0", "off", "no", "false", "ON", " False ")

    def test_all_flags_accept_standard_literals(self):
        for name in gs_config_check.BOOL_FLAGS:
            for literal in self.VALID_LITERALS:
                with self.subTest(name=name, literal=literal):
                    env = {"PLATFORMS": "vk,telegram,youtube", name: literal}
                    if name != "EN_YOUTUBE":
                        env.update(_yt_ready_env(**{name: literal}))
                    elif literal.strip().lower() in gs_config_check.TRUE_VALUES:
                        env = _yt_ready_env(**{name: literal})
                    self.assertEqual(check_config(env), ([], []))

    def test_each_flag_warns_on_garbage(self):
        for name in gs_config_check.BOOL_FLAGS:
            with self.subTest(name=name):
                env = {"PLATFORMS": "vk,telegram,youtube", name: "sometimes"}
                if name == "EN_YOUTUBE":
                    env = _yt_ready_env(**{name: "sometimes"})
                errors, warnings = check_config(env)
                self.assertEqual(errors, [])
                self.assertTrue(warnings, f"{name}: ожидалось предупреждение")
                self.assertTrue(any("не булев флаг" in w and name in w for w in warnings), warnings)

    def test_bool_warning_mentions_allowed_values(self):
        _errors, warnings = check_config({"QA_ENABLED": "2"})
        self.assertEqual(len(warnings), 1)
        self.assertIn("QA_ENABLED", warnings[0])
        self.assertIn("0/1", warnings[0])
        self.assertIn("2", warnings[0])


class TestEnYoutube(unittest.TestCase):
    def test_disabled_is_silent(self):
        self.assertEqual(check_config({"EN_YOUTUBE": "off"}), ([], []))
        self.assertEqual(check_config({"EN_YOUTUBE": "0"}), ([], []))

    def test_enabled_without_youtube_platform_warns(self):
        env = _yt_ready_env(PLATFORMS="vk,telegram", EN_YOUTUBE="on")
        errors, warnings = check_config(env)
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("EN_YOUTUBE", warnings[0])
        self.assertIn("youtube", warnings[0])
        self.assertIn("PLATFORMS", warnings[0])

    def test_enabled_with_yt_upload_off_warns(self):
        env = _yt_ready_env(EN_YOUTUBE="on", YT_UPLOAD="off")
        errors, warnings = check_config(env)
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("EN_YOUTUBE", warnings[0])
        self.assertIn("YT_UPLOAD", warnings[0])

    def test_enabled_without_credentials_warns_about_missing_names(self):
        errors, warnings = check_config({"EN_YOUTUBE": "on"})
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 1)
        for name in ("YT_REFRESH_TOKEN", "YT_CLIENT_ID", "YT_CLIENT_SECRET"):
            self.assertIn(name, warnings[0])

    def test_enabled_with_partial_credentials_lists_only_missing(self):
        env = {"EN_YOUTUBE": "on", "YT_REFRESH_TOKEN": "r", "YT_CLIENT_ID": "c"}
        _errors, warnings = check_config(env)
        self.assertEqual(len(warnings), 1)
        self.assertIn("YT_CLIENT_SECRET", warnings[0])
        self.assertNotIn("YT_REFRESH_TOKEN", warnings[0])
        self.assertNotIn("YT_CLIENT_ID", warnings[0])

    def test_enabled_fully_configured_is_silent(self):
        env = _yt_ready_env(EN_YOUTUBE="on")
        self.assertEqual(check_config(env), ([], []))

    def test_garbage_value_behaves_as_enabled(self):
        # get_flag: всё, что не из false-списка, считается включённым.
        errors, warnings = check_config({"EN_YOUTUBE": "да"})
        self.assertEqual(errors, [])
        self.assertTrue(any("не булев флаг" in w for w in warnings))
        self.assertTrue(any(w.startswith("EN_YOUTUBE: английская версия") for w in warnings))


class TestFormatReport(unittest.TestCase):
    SECRET_VALUES = {name: f"SUPER_SECRET_{name}_1234567890" for name in gs_config_check.SECRET_KEYS}

    def test_valid_report_structure(self):
        report = format_report({})
        self.assertIn("Проверка конфигурации shorts-bot", report)
        self.assertIn("Ошибки (0):", report)
        self.assertIn("Предупреждения (0):", report)
        self.assertIn("Итог: ошибок и предупреждений нет", report)
        self.assertIn("PLATFORMS", report)
        self.assertIn("(не задано; по умолчанию: vk,telegram,youtube)", report)

    def test_report_lists_errors_and_warnings(self):
        env = {"PLATFORMS": "vk,tiktok", "TTS_BACKEND": "bogus"}
        report = format_report(env)
        self.assertIn("Ошибки (1):", report)
        self.assertIn("Предупреждения (1):", report)
        self.assertIn("tiktok", report)
        self.assertIn("TTS_BACKEND", report)
        self.assertIn("Итог: ошибок 1, предупреждений 1", report)

    def test_report_shows_filled_values(self):
        env = {"PLATFORMS": "youtube", "GEN_BACKEND": "yandex", "VK_MODE": "manual", "STAGE_RETRIES": "3"}
        report = format_report(env)
        self.assertRegex(report, r"PLATFORMS\s+= youtube")
        self.assertRegex(report, r"GEN_BACKEND\s+= yandex")
        self.assertRegex(report, r"VK_MODE\s+= manual")
        self.assertRegex(report, r"STAGE_RETRIES\s+= 3")

    def test_report_never_prints_secret_values(self):
        env = dict(self.SECRET_VALUES)
        env["PLATFORMS"] = "vk,tiktok"  # ошибка, чтобы отчёт точно был содержательным
        report = format_report(env)
        for name, value in self.SECRET_VALUES.items():
            self.assertNotIn(value, report, f"значение секрета {name} попало в отчёт")
        for name in gs_config_check.SECRET_KEYS:
            self.assertRegex(report, rf"{name}\s*: задан")
        self.assertIn("значения не выводятся", report)

    def test_report_marks_missing_secrets(self):
        report = format_report({})
        for name in gs_config_check.SECRET_KEYS:
            self.assertRegex(report, rf"{name}\s*: не задан")

    def test_report_access_keys_status(self):
        report = format_report({"YANDEX_FOLDER_ID": "folder-123", "YT_CLIENT_ID": "cid"})
        self.assertRegex(report, r"YANDEX_FOLDER_ID\s*: задан")
        self.assertRegex(report, r"YT_CLIENT_ID\s*: задан")
        self.assertRegex(report, r"VK_GROUP_ID\s*: не задан")
        self.assertRegex(report, r"KAGGLE_USERNAME\s*: не задан")
        # Несекретные идентификаторы тоже показываются только фактом наличия.
        self.assertNotIn("folder-123", report)

    def test_report_with_precomputed_lists(self):
        report = format_report({}, errors=["E1"], warnings=["W1"])
        self.assertIn("Ошибки (1):", report)
        self.assertIn("  - E1", report)
        self.assertIn("  - W1", report)
        self.assertIn("Итог: ошибок 1, предупреждений 1", report)

    def test_warnings_only_summary(self):
        report = format_report({"TTS_BACKEND": "bogus"})
        self.assertIn("Предупреждения (1):", report)
        self.assertIn("Итог: ошибок нет, предупреждений 1", report)

    def test_report_for_real_os_environ(self):
        with mock.patch.dict(os.environ, {"GEN_BACKEND": "bogus"}, clear=True):
            report = format_report()
        self.assertIn("GEN_BACKEND", report)
        self.assertIn("Ошибки (1):", report)


class TestRunConfigCheck(unittest.TestCase):
    def test_valid_env_returns_0_and_prints_report(self):
        buf = io.StringIO()
        rc = gs_cli.run_config_check({}, stream=buf)
        self.assertEqual(rc, 0)
        text = buf.getvalue()
        self.assertIn("Проверка конфигурации shorts-bot", text)
        self.assertIn("Итог: ошибок и предупреждений нет", text)

    def test_error_env_returns_1_and_prints_report(self):
        buf = io.StringIO()
        rc = gs_cli.run_config_check({"PLATFORMS": "vk,rutube"}, stream=buf)
        self.assertEqual(rc, 1)
        text = buf.getvalue()
        self.assertIn("Ошибки (1):", text)
        self.assertIn("rutube", text)
        self.assertIn("Итог: ошибок 1", text)

    def test_warning_only_env_returns_0(self):
        buf = io.StringIO()
        rc = gs_cli.run_config_check({"TTS_BACKEND": "elevenlabs"}, stream=buf)
        self.assertEqual(rc, 0)
        self.assertIn("Предупреждения (1):", buf.getvalue())

    def test_defaults_to_stdout_and_os_environ(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"GEN_BACKEND": "bogus"}, clear=True), \
                contextlib.redirect_stdout(out):
            rc = gs_cli.run_config_check()
        self.assertEqual(rc, 1)
        self.assertIn("GEN_BACKEND", out.getvalue())

    def test_secret_values_not_in_stream(self):
        env = {name: f"TOP_SECRET_{name}_987654321" for name in gs_config_check.SECRET_KEYS}
        buf = io.StringIO()
        gs_cli.run_config_check(env, stream=buf)
        text = buf.getvalue()
        for value in env.values():
            self.assertNotIn(value, text)


class TestCliParser(unittest.TestCase):
    def test_defaults(self):
        args = gs_cli.build_parser().parse_args([])
        self.assertFalse(args.dry_run)
        self.assertEqual(args.stage, "all")
        self.assertIsNone(args.run_id)
        self.assertIsNone(args.run_dir)
        self.assertFalse(args.check_config)

    def test_existing_flags_preserved(self):
        args = gs_cli.build_parser().parse_args(
            ["--dry-run", "--stage", "script", "--run-id", "r1", "--run-dir", "runs/r1"])
        self.assertTrue(args.dry_run)
        self.assertEqual(args.stage, "script")
        self.assertEqual(args.run_id, "r1")
        self.assertEqual(args.run_dir, "runs/r1")

    def test_stage_choices(self):
        parser = gs_cli.build_parser()
        for value in ("all", "script", "publish"):
            self.assertEqual(parser.parse_args(["--stage", value]).stage, value)
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                parser.parse_args(["--stage", "bogus"])
        self.assertEqual(ctx.exception.code, 2)

    def test_check_config_flag(self):
        args = gs_cli.build_parser().parse_args(["--check-config"])
        self.assertTrue(args.check_config)
        self.assertEqual(args.stage, "all")
        self.assertFalse(args.dry_run)

    def test_help_is_russian_with_examples(self):
        # argparse переносит длинные help-строки по колонкам — сравниваем по словам.
        text = " ".join(gs_cli.build_parser().format_help().split())
        self.assertIn("Генератор коротких вертикальных роликов", text)
        self.assertIn("Примеры:", text)
        for flag in ("--dry-run", "--stage", "--run-id", "--run-dir", "--check-config"):
            self.assertIn(flag, text)
        self.assertIn("python generate_short.py --dry-run", text)
        self.assertIn("python generate_short.py --check-config", text)
        self.assertIn("0 — ошибок нет, 1 — есть ошибки", text)
        # Прежние формулировки --stage сохранены (их проверяет test_generate_short_stages).
        self.assertIn("all — полный прогон (по умолчанию)", text)
        self.assertIn("script — останов после сценария", text)
        self.assertIn("publish — только публикация из runs/<run_id>/manifest.json", text)

    def test_generate_short_reexports_parser(self):
        args = generate_short._build_parser().parse_args(["--check-config", "--dry-run"])
        self.assertTrue(args.check_config)
        self.assertTrue(args.dry_run)

    def test_cli_main_dispatches_to_runner(self):
        runner = mock.Mock(return_value=0)
        rc = gs_cli.main(
            ["--dry-run", "--stage", "script", "--run-id", "r1", "--run-dir", "runs/r1"],
            runner=runner)
        self.assertEqual(rc, 0)
        runner.assert_called_once_with(
            dry_run=True, stage="script", run_id="r1", run_dir_path="runs/r1")

    def test_cli_main_defaults_dispatched(self):
        runner = mock.Mock(return_value=0)
        self.assertEqual(gs_cli.main([], runner=runner), 0)
        runner.assert_called_once_with(
            dry_run=False, stage="all", run_id=None, run_dir_path=None)

    def test_cli_main_returns_runner_code(self):
        runner = mock.Mock(return_value=7)
        self.assertEqual(gs_cli.main(["--stage", "publish", "--run-id", "x"], runner=runner), 7)

    def test_cli_main_check_config_does_not_start_runner(self):
        runner = mock.Mock(return_value=0)
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"VK_MODE": "stories"}, clear=True), \
                contextlib.redirect_stdout(buf):
            rc = gs_cli.main(["--check-config"], runner=runner)
        self.assertEqual(rc, 1)
        runner.assert_not_called()
        self.assertIn("VK_MODE", buf.getvalue())


class _StopAfterSecrets(Exception):
    """Сигнал тесту: main дошёл до проверки секретов (валидация не остановила)."""


class TestMainConfigGateway(unittest.TestCase):
    def _patch_main(self, stack, log=None):
        """Патчи логгера/прогресса; возвращает MagicMock прогресса."""
        stack.enter_context(mock.patch.object(generate_short, "_setup_logging", mock.Mock()))
        stack.enter_context(mock.patch.object(generate_short, "log", log or mock.MagicMock()))
        progress = mock.MagicMock(TOTAL_STEPS=9)
        stack.enter_context(mock.patch.object(generate_short, "gs_progress", progress))
        return progress

    def test_main_with_config_errors_returns_2_and_does_nothing(self):
        log = mock.MagicMock()
        secrets = mock.Mock()
        topic = mock.Mock(return_value="Тема")
        run_dir_mock = mock.Mock()
        out, err = io.StringIO(), io.StringIO()
        env = {"PLATFORMS": "tiktok", "GEN_BACKEND": "openai"}
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
            progress = self._patch_main(stack, log)
            stack.enter_context(mock.patch.object(generate_short, "_check_secrets", secrets))
            stack.enter_context(mock.patch.object(generate_short, "_choose_topic", topic))
            stack.enter_context(mock.patch.object(generate_short, "run_dir", run_dir_mock))
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(contextlib.redirect_stderr(err))
            rc = generate_short.main()
        self.assertEqual(rc, 2)
        secrets.assert_not_called()
        topic.assert_not_called()
        run_dir_mock.assert_not_called()
        progress.banner.assert_not_called()
        self.assertEqual(out.getvalue(), "")
        text = err.getvalue()
        self.assertIn("Конфигурация: PLATFORMS", text)
        self.assertIn("Конфигурация: GEN_BACKEND", text)
        self.assertIn("--check-config", text)
        self.assertTrue(any(c.args and c.args[0] == "Конфигурация: %s" for c in log.error.call_args_list))

    def test_main_logs_warnings_and_continues(self):
        log = mock.MagicMock()
        secrets = mock.Mock(side_effect=_StopAfterSecrets)
        env = {"TTS_BACKEND": "elevenlabs", "PLATFORMS": "vk"}
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
            progress = self._patch_main(stack, log)
            stack.enter_context(mock.patch.object(generate_short, "_check_secrets", secrets))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            with self.assertRaises(_StopAfterSecrets):
                generate_short.main()
        secrets.assert_called_once()
        progress.banner.assert_called_once()
        logged = [c.args for c in log.warning.call_args_list]
        self.assertTrue(
            any(a and a[0] == "Конфигурация: %s" and "TTS_BACKEND" in str(a[1]) for a in logged),
            logged)
        log.error.assert_not_called()

    def test_main_stage_publish_also_validates_config(self):
        log = mock.MagicMock()
        resolve = mock.Mock()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, {"VK_MODE": "stories"}, clear=True))
            progress = self._patch_main(stack, log)
            stack.enter_context(mock.patch.object(generate_short.gs_manifest, "resolve_run", resolve))
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(contextlib.redirect_stderr(err))
            rc = generate_short.main(stage="publish", run_id="r1")
        self.assertEqual(rc, 2)
        resolve.assert_not_called()
        progress.banner.assert_not_called()
        self.assertIn("VK_MODE", err.getvalue())
        self.assertEqual(out.getvalue(), "")

    def test_main_error_output_has_no_secret_values(self):
        secret = "SUPER_SECRET_TOKEN_123456789"
        env = {"PLATFORMS": "tiktok", "TG_BOT_TOKEN": secret, "YANDEX_API_KEY": "ANOTHER_SECRET_987654321"}
        log = mock.MagicMock()
        err = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
            self._patch_main(stack, log)
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            stack.enter_context(contextlib.redirect_stderr(err))
            rc = generate_short.main()
        self.assertEqual(rc, 2)
        self.assertNotIn(secret, err.getvalue())
        self.assertNotIn("ANOTHER_SECRET_987654321", err.getvalue())
        logged = "".join(str(c) for c in log.error.call_args_list)
        self.assertNotIn(secret, logged)

    def test_validate_config_or_exit_none_when_valid(self):
        log = mock.MagicMock()
        with mock.patch.object(generate_short, "log", log), \
                mock.patch.object(generate_short, "check_config", mock.Mock(return_value=([], []))):
            self.assertIsNone(generate_short._validate_config_or_exit())
        log.warning.assert_not_called()
        log.error.assert_not_called()

    def test_validate_config_or_exit_logs_warnings_only(self):
        log = mock.MagicMock()
        warning = "TTS_BACKEND: неизвестный движок «x» — будет использован yandex"
        with mock.patch.object(generate_short, "log", log), \
                mock.patch.object(generate_short, "check_config", mock.Mock(return_value=([], [warning]))):
            self.assertIsNone(generate_short._validate_config_or_exit())
        log.warning.assert_called_once_with("Конфигурация: %s", warning)
        log.error.assert_not_called()


_BOOT = "\n".join([
    "import os, runpy, sys",
    "root = sys.argv[1]",
    "args = sys.argv[2:]",
    "sys.path.insert(0, root)",
    "from tests._stubs import install_moviepy_stub",
    "install_moviepy_stub()",
    "sys.argv = ['generate_short.py'] + args",
    "runpy.run_path(os.path.join(root, 'generate_short.py'), run_name='__main__')",
])

_CHECKED_KEYS = frozenset(
    gs_config_check.BOOL_FLAGS + (
        "PLATFORMS", "GEN_BACKEND", "TTS_BACKEND", "VK_MODE",
        "MAX_TOTAL_SEC", "STAGE_RETRIES", "STAGE_RETRY_BACKOFF_SEC", "STAGE_TIMEOUT_SEC",
        "HF_ANIM_PARALLEL", "HF_ANIM_DEADLINE_SEC",
        "IMAGES_PARALLEL", "TTS_PARALLEL",
        "YT_REFRESH_TOKEN", "YT_CLIENT_ID", "YT_CLIENT_SECRET",
    )
)


def _isolated_env(overrides=None):
    """Окружение процесса без проверяемых переменных (чистые дефолты) + overrides."""
    env = dict(os.environ)
    for key in list(env):
        if key in _CHECKED_KEYS or key.startswith("STAGE_TIMEOUT_"):
            env.pop(key, None)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if overrides:
        env.update(overrides)
    return env


class TestCliSubprocess(unittest.TestCase):
    """Реальный процесс python: коды выхода sys.exit и отсутствие созданных файлов."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gs-cli-")
        self.addCleanup(__import__("shutil").rmtree, self.tmp, ignore_errors=True)

    def _run(self, args, env_overrides=None):
        return subprocess.run(
            [sys.executable, "-X", "utf8", "-c", _BOOT, _ROOT, *args],
            cwd=self.tmp,
            env=_isolated_env(env_overrides),
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180,
        )

    def _run_direct(self, args, env_overrides=None):
        """Запуск generate_short.py как обычного скрипта — без stub moviepy."""
        return subprocess.run(
            [sys.executable, "-X", "utf8", os.path.join(_ROOT, "generate_short.py"), *args],
            cwd=self.tmp,
            env=_isolated_env(env_overrides),
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180,
        )

    def test_direct_help_exits_0_without_render_dependencies(self):
        r = self._run_direct(["--help"])
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        self.assertIn("Генератор коротких вертикальных роликов", r.stdout)
        self.assertIn("Примеры:", r.stdout)
        self.assertEqual(os.listdir(self.tmp), [])

    def test_direct_check_config_exits_0_without_render_dependencies(self):
        r = self._run_direct(["--check-config"])
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        self.assertIn("Проверка конфигурации", r.stdout)
        self.assertIn("Итог: ошибок и предупреждений нет", r.stdout)
        self.assertEqual(os.listdir(self.tmp), [])

    def test_direct_check_config_bad_value_exits_1(self):
        r = self._run_direct(["--check-config"], {"VK_MODE": "stories"})
        self.assertEqual(r.returncode, 1, r.stderr[-800:])
        self.assertIn("VK_MODE", r.stdout)
        self.assertIn("Ошибки (1):", r.stdout)
        self.assertEqual(os.listdir(self.tmp), [])

    def test_help_exits_0_and_prints_russian_help(self):
        r = self._run(["--help"])
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        out = r.stdout
        self.assertIn("Генератор коротких вертикальных роликов", out)
        self.assertIn("Примеры:", out)
        for flag in ("--dry-run", "--stage", "--run-id", "--run-dir", "--check-config"):
            self.assertIn(flag, out)
        self.assertIn("python generate_short.py --check-config", out)
        self.assertEqual(r.stderr.strip(), "")

    def test_check_config_valid_exits_0(self):
        r = self._run(["--check-config"])
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        self.assertIn("Итог: ошибок и предупреждений нет", r.stdout)
        self.assertEqual(os.listdir(self.tmp), [])

    def test_check_config_warning_only_exits_0(self):
        r = self._run(["--check-config"], {"TTS_BACKEND": "elevenlabs"})
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        self.assertIn("Предупреждения (1):", r.stdout)
        self.assertIn("Итог: ошибок нет, предупреждений 1", r.stdout)

    def test_check_config_error_exits_1_without_creating_files(self):
        r = self._run(["--check-config"], {"PLATFORMS": "vk,tiktok"})
        self.assertEqual(r.returncode, 1, r.stderr[-800:])
        self.assertIn("Ошибки (1):", r.stdout)
        self.assertIn("tiktok", r.stdout)
        self.assertIn("Итог: ошибок 1", r.stdout)
        self.assertEqual(os.listdir(self.tmp), [])

    def test_check_config_prints_secret_status_without_values(self):
        secret = "TOP_SECRET_VALUE_1234567890"
        r = self._run(
            ["--check-config"],
            {"YANDEX_API_KEY": secret, "TG_BOT_TOKEN": "123456:SUPERSECRETTOKEN"})
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        self.assertNotIn(secret, r.stdout)
        self.assertNotIn("SUPERSECRETTOKEN", r.stdout)
        self.assertRegex(r.stdout, r"YANDEX_API_KEY\s*: задан")
        self.assertRegex(r.stdout, r"TG_BOT_TOKEN\s*: задан")
        self.assertRegex(r.stdout, r"VK_COMMUNITY_TOKEN\s*: не задан")

    def test_main_with_config_error_exits_2_and_creates_no_run_dir(self):
        r = self._run([], {"GEN_BACKEND": "openai"})
        self.assertEqual(r.returncode, 2, r.stderr[-1200:])
        self.assertIn("Конфигурация: GEN_BACKEND", r.stderr)
        self.assertIn("--check-config", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "runs")), os.listdir(self.tmp))

    def test_publish_stage_with_config_error_exits_2(self):
        r = self._run(
            ["--stage", "publish", "--run-id", "20260101-000000-test"],
            {"PLATFORMS": "tiktok"})
        self.assertEqual(r.returncode, 2, r.stderr[-1200:])
        self.assertIn("Конфигурация: PLATFORMS", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "runs")))


if __name__ == "__main__":
    unittest.main()
