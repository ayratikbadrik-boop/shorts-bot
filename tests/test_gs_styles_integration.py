# -*- coding: utf-8 -*-
"""Интеграционные тесты волны 6: gs_styles в связке с gs_state, gs_script,
generate_short и gs_run_summary (state -> выбор стиля -> промт -> run_summary)."""
import contextlib
import io
import json
import os
import sys
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tests._stubs import install_moviepy_stub  # noqa: E402

install_moviepy_stub()

from shorts_bot import pipeline as generate_short  # noqa: E402
from shorts_bot.infra import gs_run_summary  # noqa: E402
from shorts_bot.content import gs_script  # noqa: E402
from shorts_bot.infra import gs_state  # noqa: E402
from shorts_bot.content import gs_styles  # noqa: E402

# Ответ «LLM» для make_video_prompt: все четыре блока на месте.
_FAKE_GPT_REPLY = (
    "СЮЖЕТ: Любознательный котёнок изучает ночное небо и находит созвездия.\n"
    "МАСТЕР: рыжий котёнок с зелёными глазами в синем шарфе на крыше под звёздами\n"
    "СТИЛЬ: яркий мультяшный\n"
    "ПЕРСОНАЖ: котёнок Рыжик"
)


def _style_by_id(style_id):
    """Запись стиля из библиотеки (без запуска выбора)."""
    return next(s for s in gs_styles.load_styles() if s["id"] == style_id)


class _BaseStylesTest(unittest.TestCase):
    """Сброс запомненного выбора стиля до и после каждого теста."""

    def setUp(self):
        gs_styles.reset_last_choice()
        self.addCleanup(gs_styles.reset_last_choice)


class _ChoiceBase(_BaseStylesTest):
    """То же плюс изоляция от боевого state.json при выборе стиля."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(gs_state, "last_prompt_style", return_value="")
        patcher.start()
        self.addCleanup(patcher.stop)


class TestStatePromptStyle(_BaseStylesTest):
    """last_prompt_style / set_last_prompt_style в gs_state."""

    def setUp(self):
        super().setUp()
        # Приём из tests/test_gs_state.py: state-файл рядом с тестом,
        # внутри workspace; при запрете записи окружением — пропуск.
        test_dir = os.path.dirname(os.path.abspath(__file__))
        probe_path = os.path.join(test_dir, f".write-probe-{os.getpid()}")
        try:
            with open(probe_path, "w", encoding="utf-8") as fh:
                fh.write("1")
            os.remove(probe_path)
        except OSError as exc:
            self.skipTest(f"запись в tests/ запрещена окружением: {exc}")
        self.state_path = Path(test_dir) / (
            f".state-styles-test-{os.getpid()}-{uuid.uuid4().hex}.json")
        patcher = mock.patch.object(gs_state, "STATE_PATH", self.state_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._cleanup_state_files)

    def _cleanup_state_files(self):
        for suffix in ("", ".corrupt", ".tmp", ".lock"):
            try:
                self.state_path.with_name(self.state_path.name + suffix).unlink(
                    missing_ok=True)
            except OSError:
                pass

    def test_empty_state_returns_empty_string(self):
        self.assertEqual(gs_state.last_prompt_style(), "")

    def test_set_then_get_roundtrip_and_persist(self):
        gs_state.set_last_prompt_style("pixar-3d")
        self.assertEqual(gs_state.last_prompt_style(), "pixar-3d")
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(data["last_prompt_style"], "pixar-3d")
        # Базовая структура состояния не изменилась и не потеряна.
        self.assertEqual(data["published"], [])
        self.assertEqual(data["topics_used"], {})
        self.assertEqual(data["failed"], [])

    def test_set_overwrites_previous_value(self):
        gs_state.set_last_prompt_style("pixar-3d")
        gs_state.set_last_prompt_style("flat-2d")
        self.assertEqual(gs_state.last_prompt_style(), "flat-2d")

    def test_set_keeps_other_state_keys(self):
        gs_state.mark_published("run1", "Тема")
        gs_state.set_last_prompt_style("flat-2d")
        self.assertTrue(gs_state.is_published("run1"))
        self.assertEqual(gs_state.last_prompt_style(), "flat-2d")
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(data["published"], ["run1"])
        self.assertEqual(data["last_prompt_style"], "flat-2d")

    def test_empty_string_ignored(self):
        # В пустом состоянии пустая строка не создаёт файл и не пишет ключ.
        gs_state.set_last_prompt_style("")
        self.assertEqual(gs_state.last_prompt_style(), "")
        self.assertFalse(self.state_path.exists())
        # И не затирает ранее сохранённый стиль.
        gs_state.set_last_prompt_style("pixar-3d")
        gs_state.set_last_prompt_style("")
        self.assertEqual(gs_state.last_prompt_style(), "pixar-3d")
        gs_state.set_last_prompt_style("   ")
        self.assertEqual(gs_state.last_prompt_style(), "pixar-3d")

    def test_non_string_value_in_state_file_is_ignored(self):
        for bad in (123, None, ["pixar-3d"], {"id": "pixar-3d"}):
            with self.subTest(value=bad):
                self.state_path.write_text(
                    json.dumps({"published": [], "topics_used": {},
                                "failed": [], "last_prompt_style": bad}),
                    encoding="utf-8")
                self.assertEqual(gs_state.last_prompt_style(), "")

    def test_last_saved_style_is_passed_to_script_and_avoided_in_auto(self):
        # Полная связка: state.json -> gs_script.make_video_prompt ->
        # gs_styles.choose_style(режим auto, last_id исключается из пула).
        gs_state.set_last_prompt_style("flat-2d")
        with mock.patch.dict(os.environ, {"PROMPT_STYLE": "auto"}), \
                mock.patch.object(gs_script, "gpt", return_value=_FAKE_GPT_REPLY), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            res = gs_script.make_video_prompt("неизвестная тема")
        self.assertEqual(len(res), 4)
        choice = gs_styles.last_choice()
        self.assertIsNotNone(choice)
        self.assertEqual(choice["mode"], "auto")
        self.assertNotEqual(choice["id"], "flat-2d")
        self.assertIn(f"Стиль: {choice['title']} ({choice['id']}), режим auto",
                      out.getvalue())


class TestRunSummaryStyle(_BaseStylesTest):
    """Поле style в run_summary.json."""

    def _build(self, st):
        with mock.patch.object(gs_run_summary, "_platform_summary", return_value=[]):
            return gs_run_summary._build_run_summary(st, status="ok", exit_code=0)

    def test_build_summary_includes_style_info(self):
        style_info = {"id": "flat-2d", "title": "Флэт-дизайн", "mode": "auto"}
        st = generate_short._RunState(topic="Тема", run_id="r1",
                                      style_info=dict(style_info))
        summary = self._build(st)
        self.assertEqual(summary["style"], style_info)
        self.assertEqual(summary["run_id"], "r1")
        self.assertEqual(summary["status"], "ok")

    def test_build_summary_default_style_is_empty_dict(self):
        st = generate_short._RunState(topic="Тема", run_id="r1")
        summary = self._build(st)
        self.assertEqual(summary["style"], {})

    def test_build_summary_legacy_state_without_style_info(self):
        # Объект без атрибута style_info не должен ломать сборку сводки.
        st = SimpleNamespace(
            run_id="r2", topic="Тема", started_at="", started_mono=0.0,
            current_stage="script", stage_started=0.0, stage_timings={},
            stage_retries={}, video_duration_sec=10.0, clips=[],
            publication_results={}, manual_publications=[],
            ambiguous_publications=[], failures=[], error=None,
            timings={}, stage_perf_started=0.0,
        )
        summary = self._build(st)
        self.assertEqual(summary["style"], {})

    def test_early_exit_summary_includes_style(self):
        style = {"id": "flat-2d", "title": "Флэт-дизайн", "mode": "auto"}
        summary = gs_run_summary._early_exit_summary(
            "r1", "Тема", status="ok", exit_code=0, stage="script",
            started_at="", started_mono=time.time() - 0.05, style=style)
        self.assertEqual(summary["style"], style)
        self.assertEqual(summary["stage"], "script")
        self.assertEqual(summary["status"], "ok")

    def test_early_exit_summary_without_style_is_empty_dict(self):
        summary = gs_run_summary._early_exit_summary(
            "r1", "Тема", status="failed", exit_code=1, stage="script",
            started_at="", started_mono=time.time() - 0.05, error="boom")
        self.assertEqual(summary["style"], {})


class TestMakeVideoPromptStyles(_ChoiceBase):
    """gs_script.make_video_prompt: стиль попадает в промт и в результат."""

    def setUp(self):
        super().setUp()
        self.prompts = []

    def _fake_gpt(self, system, prompt):
        self.prompts.append(prompt)
        return _FAKE_GPT_REPLY

    def test_env_style_flows_into_prompt_and_result(self):
        lib = _style_by_id("pixar-3d")
        with mock.patch.dict(os.environ, {"PROMPT_STYLE": "pixar-3d"}), \
                mock.patch.object(gs_script, "gpt", side_effect=self._fake_gpt), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            res = gs_script.make_video_prompt("Космос и далёкие планеты")
        self.assertEqual(len(res), 4)
        story, master, style, char = res
        # visual выбранного стиля попал в промт к LLM...
        self.assertTrue(self.prompts)
        self.assertIn(lib["visual"], self.prompts[0])
        # ...и в итоговый style (вместе с модельным блоком СТИЛЬ).
        self.assertTrue(style.startswith(lib["visual"]))
        self.assertIn("яркий мультяшный", style)
        # Остальные элементы 4-кортежа разобраны как раньше.
        self.assertEqual(story, "Любознательный котёнок изучает ночное небо и находит созвездия.")
        self.assertEqual(master, "рыжий котёнок с зелёными глазами в синем шарфе на крыше под звёздами")
        self.assertEqual(char, "котёнок Рыжик")
        self.assertIn(f"Стиль: {lib['title']} (pixar-3d), режим pixar-3d", out.getvalue())
        self.assertEqual(gs_styles.last_choice(), {
            "id": "pixar-3d", "title": lib["title"], "mode": "pixar-3d"})

    def test_patched_choose_style_flows_into_prompt_and_result(self):
        custom = {"id": "custom-test", "title": "Кастомный стиль",
                  "visual": "акварельный туман и мягкие линии", "niches": []}
        with mock.patch.object(gs_styles, "choose_style",
                               return_value=dict(custom)) as choose_mock, \
                mock.patch.object(gs_script, "gpt", side_effect=self._fake_gpt), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            res = gs_script.make_video_prompt("Тестовая тема")
        self.assertEqual(len(res), 4)
        choose_mock.assert_called_once_with("Тестовая тема", last_id=None)
        self.assertIn(custom["visual"], self.prompts[0])
        self.assertTrue(res[2].startswith(custom["visual"]))
        self.assertIn("Стиль: Кастомный стиль (custom-test), режим auto", out.getvalue())

    def test_saved_last_style_is_passed_as_last_id(self):
        custom = {"id": "custom-test", "title": "Кастомный стиль",
                  "visual": "акварельный туман", "niches": []}
        with mock.patch.object(gs_state, "last_prompt_style",
                               return_value="flat-2d"), \
                mock.patch.object(gs_styles, "choose_style",
                                  return_value=dict(custom)) as choose_mock, \
                mock.patch.object(gs_script, "gpt", side_effect=self._fake_gpt), \
                contextlib.redirect_stdout(io.StringIO()):
            gs_script.make_video_prompt("Тема")
        choose_mock.assert_called_once_with("Тема", last_id="flat-2d")

    def test_unknown_env_style_falls_back_to_auto(self):
        with mock.patch.dict(os.environ, {"PROMPT_STYLE": "no-such-style-xyz"}), \
                mock.patch.object(gs_script, "gpt", side_effect=self._fake_gpt), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            res = gs_script.make_video_prompt("Тема про космос")
        self.assertEqual(len(res), 4)
        text = out.getvalue()
        self.assertIn("[gs_styles] ВНИМАНИЕ", text)
        self.assertIn("no-such-style-xyz", text)
        self.assertIn("режим auto", text)
        choice = gs_styles.last_choice()
        self.assertEqual(choice["mode"], "auto")
        self.assertIn(choice["id"], [s["id"] for s in gs_styles.load_styles()])


@contextlib.contextmanager
def _patch_generate_short(attrs):
    """Контекстный менеджер из tests/test_generate_short_stages.py."""
    with contextlib.ExitStack() as stack:
        patched = {}
        for name, value in attrs.items():
            patched[name] = stack.enter_context(
                mock.patch.object(generate_short, name, value))
        yield patched


class TestWriteScriptAndMain(_BaseStylesTest):
    """generate_short: _write_script, _RunState.style_info и main(stage=script)."""

    def _main_patches(self, **overrides):
        defaults = {
            "_setup_logging": mock.Mock(),
            "log": mock.MagicMock(),
            "gs_progress": mock.MagicMock(TOTAL_STEPS=9),
            "_check_secrets": mock.Mock(),
            "read_used_topics": mock.Mock(return_value=[]),
            "holiday_seed": mock.Mock(return_value=None),
            "_choose_topic": mock.Mock(return_value="Тема"),
            "make_video_prompt": mock.Mock(
                return_value=("story", "master", "style", "char")),
            "make_scenes": mock.Mock(return_value=[{"text": "Кадр"}]),
            "is_published": mock.Mock(return_value=False),
            "is_platform_published": mock.Mock(return_value=False),
            "record_publication": mock.Mock(),
            "topic_on_cooldown": mock.Mock(return_value=False),
            "tempfile": mock.MagicMock(),
            "mark_failed": mock.Mock(),
            "notify_failure": mock.Mock(),
            "_write_run_summary": mock.Mock(),
            # Не трогаем боевой state.json из теста main().
            "set_last_prompt_style": mock.Mock(),
            # Валидация конфигурации — отдельно (tests/test_config_check.py).
            "check_config": mock.Mock(return_value=([], [])),
        }
        defaults.update(overrides)
        return _patch_generate_short(defaults)

    def test_run_state_has_style_info_dict(self):
        st1 = generate_short._RunState()
        st2 = generate_short._RunState()
        self.assertIsInstance(st1.style_info, dict)
        self.assertEqual(st1.style_info, {})
        st1.style_info["id"] = "flat-2d"
        self.assertEqual(st2.style_info, {})

    def test_write_script_calls_reset_and_keeps_contract(self):
        with mock.patch.object(gs_styles, "reset_last_choice") as reset_mock, \
                mock.patch.object(generate_short, "make_video_prompt",
                                  return_value=("story", "master", "style", "char")) as mvp, \
                mock.patch.object(generate_short, "make_scenes",
                                  return_value=[{"text": "Кадр"}]) as ms, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            scenes, story, master, style, char = generate_short._write_script("Тема", None)
        reset_mock.assert_called_once_with()
        mvp.assert_called_once_with("Тема", None, None)
        ms.assert_called_once_with("Тема", "story", "style", "char", None, None)
        self.assertEqual(scenes, [{"text": "Кадр"}])
        self.assertEqual((story, master, style, char),
                         ("story", "master", "style", "char"))
        self.assertIn("Сценарий готов: 1 сцен", out.getvalue())

    def test_write_script_resets_choice_before_prompt(self):
        gs_styles.choose_style("Тема", mode="flat-2d")
        self.assertIsNotNone(gs_styles.last_choice())
        seen = {}

        def fake_prompt(topic, wiki=None, holiday=None):
            seen["choice"] = gs_styles.last_choice()
            return ("story", "master", "style", "char")

        with mock.patch.object(generate_short, "make_video_prompt",
                               side_effect=fake_prompt), \
                mock.patch.object(generate_short, "make_scenes",
                                  return_value=[{"text": "Кадр"}]), \
                contextlib.redirect_stdout(io.StringIO()):
            generate_short._write_script("Тема", None)
        self.assertIsNone(seen["choice"])
        self.assertIsNone(gs_styles.last_choice())

    def test_main_script_stage_records_style_from_last_choice(self):
        lib = _style_by_id("pixar-3d")

        def fake_make_video_prompt(topic, wiki=None, holiday=None):
            # Как реальный gs_script.make_video_prompt: выбирает стиль.
            gs_styles.choose_style(topic)
            return ("Сюжет", "Мастер", "стиль кадров", "Герой")

        with self._main_patches(
                make_video_prompt=mock.Mock(side_effect=fake_make_video_prompt)) as p, \
                mock.patch.dict(os.environ, {"PROMPT_STYLE": "pixar-3d"}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            rc = generate_short.main(stage="script")
        self.assertEqual(rc, 0)
        p["make_video_prompt"].assert_called_once_with("Тема", None, None)
        p["set_last_prompt_style"].assert_called_once_with("pixar-3d")
        p["_write_run_summary"].assert_called_once()
        summary = p["_write_run_summary"].call_args.args[0]
        self.assertEqual(summary["style"], {
            "id": "pixar-3d", "title": lib["title"], "mode": "pixar-3d"})
        self.assertEqual(summary["stage"], "script")
        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["exit_code"], 0)
        self.assertIn("[stage=script] сценарий готов, выхожу", out.getvalue())

    def test_main_script_stage_with_patched_prompt_gives_empty_style(self):
        with self._main_patches() as p, \
                contextlib.redirect_stdout(io.StringIO()):
            rc = generate_short.main(stage="script")
        self.assertEqual(rc, 0)
        p["make_video_prompt"].assert_called_once_with("Тема", None, None)
        p["set_last_prompt_style"].assert_not_called()
        p["_write_run_summary"].assert_called_once()
        summary = p["_write_run_summary"].call_args.args[0]
        self.assertEqual(summary["style"], {})
        self.assertEqual(summary["stage"], "script")


if __name__ == "__main__":
    unittest.main()
