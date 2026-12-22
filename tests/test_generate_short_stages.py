# -*- coding: utf-8 -*-
import contextlib
import io
import json
import os
import shutil
import tempfile
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tests._stubs import install_moviepy_stub  # noqa: E402
install_moviepy_stub()

from shorts_bot import pipeline as generate_short  # noqa: E402


class _FakeClip:
    def __init__(self):
        self.closed = 0

    def close(self):
        self.closed += 1


@contextlib.contextmanager
def _patch_generate_short(attrs):
    with contextlib.ExitStack() as stack:
        patched = {}
        for name, value in attrs.items():
            if "." in name:
                obj_name, attr = name.split(".", 1)
                target = getattr(generate_short, obj_name)
            else:
                target = generate_short
                attr = name
            patched[name] = stack.enter_context(
                mock.patch.object(target, attr, value)
            )
        yield patched


@contextlib.contextmanager
def _publish_patches(**overrides):
    defaults = {
        "publish_vk": mock.Mock(return_value="ok"),
        "publish_vk_clip": mock.Mock(return_value="ok"),
        "upload_youtube": mock.Mock(return_value="ok"),
        "send_tg": mock.Mock(return_value="ok"),
        "mark_published": mock.Mock(),
        "notify_success": mock.Mock(),
        "is_platform_published": mock.Mock(return_value=False),
        "is_published": mock.Mock(return_value=False),
        "record_publication": mock.Mock(),
        "log": mock.MagicMock(),
        "COMMUNITY_TOKEN": "community-token",
        "USER_TOKEN": "user-token",
        "TG": "bot-token",
        "TG_CHAT": "chat-id",
        "VK_MODE": "wall",
    }
    defaults.update(overrides)
    # Манифест прогона (runs/<run_id>/manifest.json) пишется в _stage_publish:
    # уводим runs/ во временную папку, чтобы тесты не сорили в репозитории.
    runs_tmp = tempfile.mkdtemp(prefix="gs-stage-runs-")
    try:
        with _patch_generate_short(defaults) as patched:
            with _patch_generate_short(
                {"gs_cache.RUNS_DIR": Path(runs_tmp)}
            ) as patched_runs:
                patched.update(patched_runs)
                yield patched
    finally:
        shutil.rmtree(runs_tmp, ignore_errors=True)


class TestCheckSecrets(unittest.TestCase):
    def test_empty_secrets_raise(self):
        with _patch_generate_short({
            "YA_API_KEY": "",
            "FOLDER": "",
            "log": mock.MagicMock(),
        }) as p:
            with self.assertRaises(RuntimeError) as ctx:
                generate_short._check_secrets()
        self.assertEqual(
            str(ctx.exception),
            "не заданы секреты: YANDEX_API_KEY, YANDEX_FOLDER_ID",
        )
        p["log"].error.assert_called_once()

    def test_only_missing_secret_is_reported(self):
        with _patch_generate_short({
            "YA_API_KEY": "key",
            "FOLDER": "",
            "log": mock.MagicMock(),
        }):
            with self.assertRaises(RuntimeError) as ctx:
                generate_short._check_secrets()
        self.assertEqual(str(ctx.exception), "не заданы секреты: YANDEX_FOLDER_ID")

    def test_present_secrets_do_not_raise(self):
        with _patch_generate_short({
            "YA_API_KEY": "key",
            "FOLDER": "folder",
        }):
            generate_short._check_secrets()


class TestEarlyExitCode(unittest.TestCase):
    def test_empty_scenes_exit_1_without_other_checks(self):
        with _patch_generate_short({
            "log": mock.MagicMock(),
            "is_published": mock.Mock(),
            "topic_on_cooldown": mock.Mock(),
        }) as p:
            code = generate_short._early_exit_code("run", "Тема", [], "all")
        self.assertEqual(code, 1)
        p["is_published"].assert_not_called()
        p["topic_on_cooldown"].assert_not_called()
        p["log"].error.assert_called_once_with(
            "сценарий пуст — нечего рендерить"
        )

    def test_already_published_exit_0(self):
        with _patch_generate_short({
            "is_published": mock.Mock(return_value=True),
            "topic_on_cooldown": mock.Mock(),
        }) as p, contextlib.redirect_stdout(io.StringIO()) as out:
            code = generate_short._early_exit_code(
                "run1", "Тема", [{"text": "a"}], "all"
            )
        self.assertEqual(code, 0)
        p["topic_on_cooldown"].assert_not_called()
        self.assertIn("[skip] run run1 уже опубликован", out.getvalue())

    def test_cooldown_exit_0(self):
        with _patch_generate_short({
            "is_published": mock.Mock(return_value=False),
            "topic_on_cooldown": mock.Mock(return_value=True),
        }), contextlib.redirect_stdout(io.StringIO()) as out:
            code = generate_short._early_exit_code(
                "run2", "Тема", [{"text": "a"}], "all"
            )
        self.assertEqual(code, 0)
        self.assertIn("[skip] тема «Тема» была недавно", out.getvalue())

    def test_script_stage_exit_0_with_banner(self):
        with _patch_generate_short({
            "is_published": mock.Mock(return_value=False),
            "topic_on_cooldown": mock.Mock(return_value=False),
            "gs_progress": mock.MagicMock(),
        }) as p, contextlib.redirect_stdout(io.StringIO()) as out:
            code = generate_short._early_exit_code(
                "run3", "Тема", [{"text": "a"}, {"text": "b"}], "script"
            )
        self.assertEqual(code, 0)
        self.assertIn("[stage=script] сценарий готов, выхожу", out.getvalue())
        p["gs_progress"].banner.assert_called_once_with(
            [
                "СЦЕНАРИЙ ГОТОВ",
                "Тема: Тема",
                "Сцен: 2",
                "stage=script — рендер и публикация пропущены",
            ],
            emoji="📝",
        )

    def test_render_stage_continues(self):
        with _patch_generate_short({
            "is_published": mock.Mock(return_value=False),
            "topic_on_cooldown": mock.Mock(return_value=False),
        }):
            code = generate_short._early_exit_code(
                "run4", "Тема", [{"text": "a"}], "all"
            )
        self.assertIsNone(code)


    def test_partial_platforms_resume_without_cooldown_skip(self):
        plan = generate_short._PlatformPlan(
            yt_env=True, yt_ready=True, platforms={"vk", "telegram"})
        is_pub = mock.Mock(side_effect=lambda run_id, plat: plat == "vk")
        with _patch_generate_short({
            "is_published": mock.Mock(return_value=True),
            "is_platform_published": is_pub,
            "topic_on_cooldown": mock.Mock(return_value=True),
            "COMMUNITY_TOKEN": "c", "USER_TOKEN": "u",
            "TG": "t", "TG_CHAT": "ch", "VK_MODE": "wall",
        }) as p, contextlib.redirect_stdout(io.StringIO()) as out:
            code = generate_short._early_exit_code(
                "runP", "Тема", [{"text": "a"}], "all", plan)
        self.assertIsNone(code)
        p["topic_on_cooldown"].assert_not_called()
        self.assertIn("[resume]", out.getvalue())
        self.assertIn("telegram", out.getvalue())

    def test_all_effective_platforms_published_skips(self):
        plan = generate_short._PlatformPlan(platforms={"telegram"})
        with _patch_generate_short({
            "is_published": mock.Mock(return_value=True),
            "is_platform_published": mock.Mock(return_value=True),
            "topic_on_cooldown": mock.Mock(),
            "TG": "t", "TG_CHAT": "ch",
        }) as p, contextlib.redirect_stdout(io.StringIO()) as out:
            code = generate_short._early_exit_code(
                "runP", "Тема", [{"text": "a"}], "all", plan)
        self.assertEqual(code, 0)
        p["topic_on_cooldown"].assert_not_called()
        self.assertIn("уже опубликован на всех платформах", out.getvalue())

    def test_unconfigured_platform_not_counted_as_pending(self):
        plan = generate_short._PlatformPlan(
            yt_env=False, yt_ready=False, platforms={"youtube", "vk"})
        with _patch_generate_short({
            "is_published": mock.Mock(return_value=True),
            "is_platform_published": mock.Mock(return_value=True),
            "topic_on_cooldown": mock.Mock(),
            "COMMUNITY_TOKEN": "", "USER_TOKEN": "", "TG": "", "TG_CHAT": "",
        }), contextlib.redirect_stdout(io.StringIO()):
            code = generate_short._early_exit_code(
                "runP", "Тема", [{"text": "a"}], "all", plan)
        # эффективных платформ нет → работает legacy-проверка is_published
        self.assertEqual(code, 0)


class TestPipelineBudget(unittest.TestCase):
    def test_default_minimum_and_garbage(self):
        cases = [
            (None, 1800),
            ("", 1800),
            ("abc", 1800),
            ("5", 120),
            ("0", 120),
            ("120", 120),
            ("900", 900),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {}, clear=False):
                if raw is None:
                    os.environ.pop("PIPELINE_BUDGET_SEC", None)
                else:
                    os.environ["PIPELINE_BUDGET_SEC"] = raw
                self.assertEqual(generate_short._pipeline_budget_sec(), expected)


class TestTryPublish(unittest.TestCase):
    def setUp(self):
        self.st = generate_short._RunState(topic="Тема", run_id="run")
        self.log_patch = mock.patch.object(
            generate_short, "log", mock.MagicMock()
        )
        self.log = self.log_patch.start()
        self.addCleanup(self.log_patch.stop)

    def test_ok_passes_args_and_kwargs(self):
        fn = mock.Mock(return_value="ok")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            status = generate_short._try_publish(
                self.st, "VK", fn, "arg", flag=True
            )
        self.assertEqual(status, "ok")
        fn.assert_called_once_with("arg", flag=True)
        self.assertEqual(self.st.failures, [])
        self.assertEqual(self.st.manual_publications, [])
        self.assertEqual(self.st.ambiguous_publications, [])
        self.assertIn("VK: OK", out.getvalue())

    def test_non_manual_return_is_ok(self):
        with contextlib.redirect_stdout(io.StringIO()):
            status = generate_short._try_publish(
                self.st, "VK", lambda: None
            )
        self.assertEqual(status, "ok")

    def test_manual(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            status = generate_short._try_publish(
                self.st, "VK", mock.Mock(return_value="manual")
            )
        self.assertEqual(status, "manual")
        self.assertEqual(self.st.manual_publications, ["VK"])
        self.assertEqual(self.st.failures, [])
        self.assertIn("ВРУЧНУЮ", out.getvalue())

    def test_ambiguous(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            status = generate_short._try_publish(
                self.st, "VK",
                mock.Mock(side_effect=generate_short.VkAmbiguous("таймаут")),
            )
        self.assertEqual(status, "ambiguous")
        self.assertEqual(self.st.ambiguous_publications, ["VK"])
        self.assertEqual(self.st.manual_publications, [])
        self.assertEqual(self.st.failures, [])
        self.assertIn("НЕЯСНО", out.getvalue())

    def test_skipped(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            status = generate_short._try_publish(
                self.st, "Telegram",
                mock.Mock(side_effect=generate_short.PublishSkipped("нет токена")),
            )
        self.assertEqual(status, "skipped")
        self.assertEqual(self.st.failures, [])
        self.assertEqual(self.st.manual_publications, [])
        self.assertEqual(self.st.ambiguous_publications, [])
        self.assertIn("Telegram: пропущено — нет токена", out.getvalue())

    def test_failed(self):
        with contextlib.redirect_stdout(io.StringIO()):
            status = generate_short._try_publish(
                self.st, "VK", mock.Mock(side_effect=RuntimeError("boom"))
            )
        self.assertEqual(status, "failed")
        self.assertEqual(self.st.failures, ["VK: boom"])
        self.assertEqual(self.st.manual_publications, [])
        self.assertEqual(self.st.ambiguous_publications, [])
        self.log.exception.assert_called_once_with("%s: ОШИБКА", "VK")


class TestRuYoutubeTarget(unittest.TestCase):
    def _state(self):
        return generate_short._RunState(
            topic="Тема", run_id="run",
            title_ru="Русский заголовок",
            desc="Русское описание",
            tags_ru="#ru #тема",
        )

    def test_sets_ru_target_when_youtube_ready(self):
        st = self._state()
        plan = generate_short._PlatformPlan(
            yt_env=True, yt_ready=True, platforms={"youtube", "vk"}
        )
        self.assertFalse(st.youtube_ready)
        generate_short._set_ru_youtube_target(st, plan)
        self.assertTrue(st.youtube_ready)
        self.assertEqual(st.yt_video, "short_ru.mp4")
        self.assertEqual(st.yt_title, "Русский заголовок")
        self.assertEqual(st.yt_desc, "Русское описание")
        self.assertEqual(st.yt_tags, "#ru #тема")
        self.assertEqual(st.yt_lang, "ru")

    def test_not_set_without_youtube(self):
        cases = [
            dict(yt_env=False, yt_ready=True, platforms={"youtube"}),
            dict(yt_env=True, yt_ready=False, platforms={"youtube"}),
            dict(yt_env=True, yt_ready=True, platforms={"vk", "telegram"}),
        ]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                st = self._state()
                plan = generate_short._PlatformPlan(**kwargs)
                generate_short._set_ru_youtube_target(st, plan)
                self.assertFalse(st.youtube_ready)
                self.assertEqual(st.yt_lang, "ru")

    def test_ru_thumbnail_not_built_when_en_disabled(self):
        st = self._state()
        st.tmp_ru = "/tmp/ru"
        st.tmp_en = "/tmp/en"
        st.thumb_base = "/tmp/thumb.png"
        st.youtube_ready = True
        st.yt_lang = "ru"
        with _patch_generate_short({
            "_add_thumb_caption": mock.Mock(return_value="thumb_ru.png"),
        }) as p:
            generate_short._stage_thumbnails(st)
        p["_add_thumb_caption"].assert_called_once_with(
            "/tmp/thumb.png", "/tmp/ru", "Русский заголовок", "ru"
        )
        self.assertEqual(st.thumb_ru, "thumb_ru.png")
        self.assertIsNone(st.thumb_en)


class TestStagePublish(unittest.TestCase):
    def _state(self, **overrides):
        values = dict(
            topic="Тема",
            run_id="run42",
            title_ru="Заголовок",
            desc="Описание",
        )
        values.update(overrides)
        return generate_short._RunState(**values)

    def test_dry_run_and_stage_script_do_not_publish(self):
        for dry_run, stage in ((True, "all"), (False, "script")):
            with self.subTest(dry_run=dry_run, stage=stage):
                st = self._state(
                    dry_run=dry_run,
                    stage=stage,
                    youtube_ready=True,
                    tmp_en="/tmp/en",
                    thumb_en="thumb_en.png",
                )
                plan = generate_short._PlatformPlan(
                    yt_env=True,
                    yt_ready=True,
                    platforms={"youtube", "vk", "vk_clip", "telegram"},
                    en_wanted=True,
                )
                with _publish_patches() as p, \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    generate_short._stage_publish(st, plan)
                for name in ("upload_youtube", "publish_vk",
                             "publish_vk_clip", "send_tg"):
                    p[name].assert_not_called()
                p["mark_published"].assert_not_called()
                p["notify_success"].assert_not_called()
                self.assertFalse(st.published_any)
                self.assertFalse(st.vk_video_uploaded)
                self.assertIn(
                    "[dry-run / stage] публикация пропущена", out.getvalue()
                )

    def test_all_platforms_ok_sets_published_any(self):
        st = self._state(
            youtube_ready=True,
            yt_video="short_en.mp4",
            yt_title="EN title",
            yt_desc="EN desc",
            yt_tags="#en",
            yt_lang="en",
            thumb_en="thumb_en.png",
        )
        plan = generate_short._PlatformPlan(
            yt_env=True,
            yt_ready=True,
            platforms={"youtube", "vk", "vk_clip", "telegram"},
            en_wanted=True,
        )
        with _publish_patches() as p, contextlib.redirect_stdout(io.StringIO()):
            generate_short._stage_publish(st, plan)
        p["upload_youtube"].assert_called_once_with(
            "short_en.mp4", "EN title", "EN desc", "#en", "en", "thumb_en.png"
        )
        p["publish_vk"].assert_called_once_with(
            "short_ru.mp4", "Заголовок", "Описание"
        )
        p["publish_vk_clip"].assert_called_once_with(
            "short_ru.mp4", "Заголовок", "Описание", manual_fallback=False
        )
        p["send_tg"].assert_called_once_with(
            "short_ru.mp4", "Описание"
        )
        self.assertTrue(st.published_any)
        self.assertTrue(st.vk_video_uploaded)
        self.assertEqual(st.failures, [])
        self.assertEqual(st.manual_publications, [])
        self.assertEqual(st.ambiguous_publications, [])
        p["mark_published"].assert_called_once_with("run42", "Тема")
        p["notify_success"].assert_called_once_with(
            "run42", "Тема", manual=None, ambiguous=None
        )

    def test_ru_youtube_publishes_ru_version_and_ru_thumb(self):
        st = self._state(
            youtube_ready=True,
            yt_video="short_ru.mp4",
            yt_title="Русский заголовок",
            yt_desc="Русское описание",
            yt_tags="#ru",
            yt_lang="ru",
            thumb_ru="thumb_ru.png",
            thumb_en="thumb_en.png",
        )
        plan = generate_short._PlatformPlan(platforms={"youtube"})
        with _publish_patches() as p, contextlib.redirect_stdout(io.StringIO()):
            generate_short._stage_publish(st, plan)
        p["upload_youtube"].assert_called_once_with(
            "short_ru.mp4", "Русский заголовок", "Русское описание",
            "#ru", "ru", "thumb_ru.png",
        )
        self.assertTrue(st.published_any)

    def test_vk_clip_duplicate_when_vk_mode_clip(self):
        st = self._state()
        plan = generate_short._PlatformPlan(platforms={"vk", "vk_clip"})
        with _publish_patches(VK_MODE="clip") as p, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            generate_short._stage_publish(st, plan)
        p["publish_vk"].assert_called_once_with(
            "short_ru.mp4", "Заголовок", "Описание"
        )
        p["publish_vk_clip"].assert_not_called()
        self.assertIn("VK Clip: пропущен — VK_MODE=clip", out.getvalue())
        self.assertTrue(st.published_any)
        self.assertTrue(st.vk_video_uploaded)
        p["mark_published"].assert_called_once_with("run42", "Тема")
        p["notify_success"].assert_called_once()

    def test_clip_manual_fallback_true_when_vk_not_attempted(self):
        st = self._state()
        plan = generate_short._PlatformPlan(platforms={"vk_clip"})
        with _publish_patches() as p, contextlib.redirect_stdout(io.StringIO()):
            generate_short._stage_publish(st, plan)
        p["publish_vk"].assert_not_called()
        p["publish_vk_clip"].assert_called_once_with(
            "short_ru.mp4", "Заголовок", "Описание", manual_fallback=True
        )
        self.assertFalse(st.vk_video_uploaded)
        self.assertTrue(st.published_any)
        p["mark_published"].assert_called_once_with("run42", "Тема")

    def test_clip_manual_fallback_true_when_vk_failed(self):
        st = self._state()
        plan = generate_short._PlatformPlan(platforms={"vk", "vk_clip"})
        vk = mock.Mock(side_effect=RuntimeError("vk down"))
        with _publish_patches(publish_vk=vk) as p, \
                contextlib.redirect_stdout(io.StringIO()):
            generate_short._stage_publish(st, plan)
        p["publish_vk_clip"].assert_called_once_with(
            "short_ru.mp4", "Заголовок", "Описание", manual_fallback=True
        )
        self.assertEqual(st.failures, ["VK: vk down"])
        self.assertFalse(st.vk_video_uploaded)
        self.assertTrue(st.published_any)

    def test_clip_manual_fallback_false_when_vk_uploaded(self):
        st = self._state()
        plan = generate_short._PlatformPlan(platforms={"vk", "vk_clip"})
        vk = mock.Mock(return_value="manual")
        with _publish_patches(publish_vk=vk) as p, \
                contextlib.redirect_stdout(io.StringIO()):
            generate_short._stage_publish(st, plan)
        p["publish_vk_clip"].assert_called_once_with(
            "short_ru.mp4", "Заголовок", "Описание", manual_fallback=False
        )
        self.assertTrue(st.vk_video_uploaded)
        self.assertEqual(st.manual_publications, ["VK"])
        self.assertTrue(st.published_any)
        p["notify_success"].assert_called_once_with(
            "run42", "Тема", manual=["VK"], ambiguous=None
        )

    def test_only_unconfirmed_publications_do_not_mark_published(self):
        st = self._state(
            youtube_ready=True,
            yt_video="short_en.mp4",
            yt_title="EN title",
            yt_desc="EN desc",
            yt_tags="#en",
        )
        plan = generate_short._PlatformPlan(
            platforms={"youtube", "vk", "vk_clip", "telegram"}
        )
        yt = mock.Mock(side_effect=generate_short.PublishSkipped("no quota"))
        vk = mock.Mock(return_value="manual")
        clip = mock.Mock(side_effect=generate_short.VkAmbiguous("timeout"))
        tg = mock.Mock(side_effect=RuntimeError("tg down"))
        with _publish_patches(
                upload_youtube=yt, publish_vk=vk,
                publish_vk_clip=clip, send_tg=tg) as p, \
                contextlib.redirect_stdout(io.StringIO()):
            generate_short._stage_publish(st, plan)
        self.assertFalse(st.published_any)
        self.assertTrue(st.vk_video_uploaded)
        self.assertEqual(st.manual_publications, ["VK"])
        self.assertEqual(st.ambiguous_publications, ["VK Clip"])
        self.assertEqual(st.failures, ["Telegram: tg down"])
        p["mark_published"].assert_not_called()
        p["notify_success"].assert_not_called()


    def test_partial_success_skips_already_published_platform(self):
        st = self._state(
            youtube_ready=True, yt_video="v.mp4", yt_title="T",
            yt_desc="D", yt_tags="#t", yt_lang="ru", thumb_ru="thumb.png")
        plan = generate_short._PlatformPlan(
            yt_env=True, yt_ready=True,
            platforms={"youtube", "vk", "telegram"})
        is_pub = mock.Mock(side_effect=lambda run_id, plat: plat == "vk")
        with _publish_patches(
                is_platform_published=is_pub) as p, \
                contextlib.redirect_stdout(io.StringIO()):
            generate_short._stage_publish(st, plan)
        p["publish_vk"].assert_not_called()
        p["upload_youtube"].assert_called_once()
        p["send_tg"].assert_called_once()
        recorded = {
            c.args[1]: c.args[2]
            for c in p["record_publication"].call_args_list
        }
        self.assertEqual(recorded, {"youtube": "ok", "telegram": "ok"})
        p["mark_published"].assert_called_once_with("run42", "Тема")
        self.assertTrue(st.published_any)

    def test_failed_platform_recorded_as_failed(self):
        st = self._state()
        plan = generate_short._PlatformPlan(platforms={"telegram"})
        with _publish_patches(
                send_tg=mock.Mock(side_effect=RuntimeError("boom"))) as p, \
                contextlib.redirect_stdout(io.StringIO()):
            generate_short._stage_publish(st, plan)
        recorded = {
            c.args[1]: c.args[2]
            for c in p["record_publication"].call_args_list
        }
        self.assertEqual(recorded.get("telegram"), "failed")
        self.assertFalse(st.published_any)
        p["mark_published"].assert_not_called()

    def test_record_publication_error_is_critical(self):
        st = self._state()
        plan = generate_short._PlatformPlan(platforms={"telegram"})
        with _publish_patches(
                record_publication=mock.Mock(
                    side_effect=OSError("disk full"))) as p, \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(OSError):
                generate_short._stage_publish(st, plan)
        p["mark_published"].assert_not_called()


class TestStageEnglish(unittest.TestCase):
    def test_make_scenes_en_exception_is_swallowed(self):
        st = generate_short._RunState(
            topic="Тема", run_id="run", scenes=[{"text": "a"}],
            title_ru="Русский заголовок", desc="Русское описание",
            tags_ru="#ru",
            t_pipeline=0.0, budget_sec=1800,
        )
        plan = generate_short._PlatformPlan(
            platforms={"youtube"}, yt_env=True, yt_ready=True,
            en_wanted=True,
        )
        generate_short._set_ru_youtube_target(st, plan)
        with _patch_generate_short({
            "make_scenes_en": mock.Mock(side_effect=RuntimeError("boom")),
            "log": mock.MagicMock(),
            "tempfile": mock.MagicMock(),
        }) as p, contextlib.redirect_stdout(io.StringIO()) as out:
            generate_short._stage_english(st, plan)
        # EN не собралась — YouTube остаётся на русской версии.
        self.assertTrue(st.youtube_ready)
        self.assertEqual(st.yt_video, "short_ru.mp4")
        self.assertEqual(st.yt_title, "Русский заголовок")
        self.assertEqual(st.yt_desc, "Русское описание")
        self.assertEqual(st.yt_tags, "#ru")
        self.assertEqual(st.yt_lang, "ru")
        self.assertIsNone(st.tmp_en)
        p["tempfile"].mkdtemp.assert_not_called()
        p["log"].exception.assert_called_once_with(
            "EN-версия не собралась — YouTube получит русскую версию"
        )
        self.assertIn("(RuntimeError: boom)", out.getvalue())
        self.assertIn("публикую русскую версию", out.getvalue())

    def test_budget_abort_closes_partial_en_clips(self):
        clip = _FakeClip()
        scenes_en = [{"text": "One"}, {"text": "Two"}]
        st = generate_short._RunState(
            topic="Тема", run_id="run",
            scenes=[{"text": "a"}, {"text": "b"}],
            tmp_ru="/fake/ru", t_pipeline=1000.0, budget_sec=120,
            current_stage="render_ru",
        )
        plan = generate_short._PlatformPlan(
            platforms={"youtube"}, en_wanted=True
        )
        with _patch_generate_short({
            "make_scenes_en": mock.Mock(return_value=scenes_en),
            "time.time": mock.Mock(side_effect=[1000.0, 1000.0, 5000.0]),
            "tempfile": mock.MagicMock(),
            "make_clip": mock.Mock(return_value=clip),
            "log": mock.MagicMock(),
        }) as p, contextlib.redirect_stdout(io.StringIO()) as out:
            p["tempfile"].mkdtemp.return_value = "/fake/tmp_en"
            generate_short._stage_english(st, plan)
        self.assertEqual(st.tmp_en, "/fake/tmp_en")
        self.assertEqual(st.clips_en, [])
        self.assertEqual(clip.closed, 1)
        self.assertFalse(st.youtube_ready)
        self.assertEqual(st.current_stage, "render_ru")
        p["make_clip"].assert_called_once()
        self.assertIn(
            "EN-версия: прервана по бюджету на сцене 2", out.getvalue()
        )

    def test_success_renders_en_and_builds_metadata(self):
        st = generate_short._RunState(
            topic="Тема", run_id="run",
            scenes=[{"text": "a"}], tmp_ru="/fake/ru",
            t_pipeline=1000.0, budget_sec=1800,
        )
        plan = generate_short._PlatformPlan(
            platforms={"youtube"}, en_wanted=True
        )
        en_clip = _FakeClip()
        en_out = str(Path("/fake/runs") / "short_en.mp4")
        with _patch_generate_short({
            "make_scenes_en": mock.Mock(return_value=[{"text": "One"}]),
            # 3-й вызов — _enter_stage(st, "render_en") перед рендером.
            "time.time": mock.Mock(side_effect=[1000.0, 1000.0, 1000.0]),
            "tempfile": mock.MagicMock(),
            "make_clip": mock.Mock(return_value=en_clip),
            "run_dir": mock.Mock(return_value=Path("/fake/runs")),
            "stage_done": mock.Mock(return_value=False),
            "assemble_and_render": mock.Mock(),
            "shutil.copyfile": mock.Mock(),
            "mark_stage": mock.Mock(),
            "make_title_en": mock.Mock(return_value="EN title"),
            "make_hashtags": mock.Mock(return_value="#en"),
            "CHANNELS_EN": "CHEN",
            "DONATE": "DON",
            "PARTNERS": "PAR",
            "log": mock.MagicMock(),
        }) as p, contextlib.redirect_stdout(io.StringIO()):
            p["tempfile"].mkdtemp.return_value = "/fake/tmp_en"
            generate_short._stage_english(st, plan)
        self.assertTrue(st.youtube_ready)
        self.assertEqual(st.current_stage, "render_en")
        self.assertEqual(st.tmp_en, "/fake/tmp_en")
        self.assertEqual(st.clips_en, [en_clip])
        self.assertEqual(st.yt_video, "short_en.mp4")
        self.assertEqual(st.yt_lang, "en")
        self.assertEqual(st.yt_title, "EN title")
        self.assertEqual(st.yt_tags, "#en")
        self.assertEqual(
            st.yt_desc,
            "EN title\n\nSubscribe for more amazing facts!\n\nCHEN"
            "\n\nSupport: DON\n\nPAR\n\n#en",
        )
        p["assemble_and_render"].assert_called_once_with(
            [en_clip], "/fake/tmp_en", "short_en.mp4"
        )
        p["shutil.copyfile"].assert_called_once_with(
            "short_en.mp4", en_out
        )
        p["mark_stage"].assert_called_once_with("run", "render_en")


class TestReportResult(unittest.TestCase):
    def setUp(self):
        self.log_patch = mock.patch.object(
            generate_short, "log", mock.MagicMock()
        )
        self.log = self.log_patch.start()
        self.addCleanup(self.log_patch.stop)

    def _report(self, st, notify_failure_side_effect=None,
                notify_manual_side_effect=None):
        with _patch_generate_short({
            "gs_progress": mock.MagicMock(),
            "notify_failure": mock.Mock(
                side_effect=notify_failure_side_effect
            ),
            "notify_manual": mock.Mock(
                side_effect=notify_manual_side_effect
            ),
        }) as p:
            rc = generate_short._report_result(st)
        return rc, p["gs_progress"], p["notify_failure"], p["notify_manual"]

    def test_crashed(self):
        st = generate_short._RunState(
            topic="Тема", run_id="run", crashed=True,
            current_stage="clips", failures=["X: boom"],
        )
        rc, progress, nf, nm = self._report(st)
        self.assertEqual(rc, 1)
        nf.assert_not_called()
        nm.assert_not_called()
        details = progress.banner.call_args.args[0]
        self.assertEqual(details[0], "ПУБЛИКАЦИЙ НЕТ")
        self.assertEqual(progress.banner.call_args.kwargs["emoji"], "❌")
        self.log.error.assert_called_once()

    def test_not_published_notifies_failure_and_manual(self):
        st = generate_short._RunState(
            topic="Тема", run_id="run", current_stage="publish",
            failures=["Telegram: boom"], manual_publications=["VK"],
            ambiguous_publications=["VK Clip"],
        )
        rc, progress, nf, nm = self._report(st)
        self.assertEqual(rc, 1)
        nf.assert_called_once_with(
            "run", "publish",
            "нет успешных публикаций (failures=['Telegram: boom'])",
        )
        nm.assert_called_once_with(
            "run", "Тема", manual=["VK"], ambiguous=["VK Clip"]
        )
        details = progress.banner.call_args.args[0]
        self.assertEqual(
            details[0],
            "ПУБЛИКАЦИЙ НЕТ — НУЖНО ЗАВЕРШИТЬ И ПРОВЕРИТЬ ВРУЧНУЮ",
        )
        self.assertIn("Завершить вручную: VK", details)
        self.assertIn("Статус не подтверждён: VK Clip", details)
        self.assertEqual(progress.banner.call_args.kwargs["emoji"], "❌")

    def test_not_published_titles_manual_only_and_ambiguous_only(self):
        for field, expected in (
            ("manual_publications", "ПУБЛИКАЦИЙ НЕТ — НУЖНО ЗАВЕРШИТЬ ВРУЧНУЮ"),
            ("ambiguous_publications", "ПУБЛИКАЦИЙ НЕТ — СТАТУС НЕ ПОДТВЕРЖДЁН"),
        ):
            with self.subTest(field=field):
                st = generate_short._RunState(topic="Тема", run_id="run")
                setattr(st, field, ["VK"])
                rc, progress, nf, nm = self._report(st)
                self.assertEqual(rc, 1)
                self.assertEqual(
                    progress.banner.call_args.args[0][0], expected
                )
                nf.assert_called_once()
                nm.assert_called_once()

    def test_published_with_failures(self):
        st = generate_short._RunState(
            topic="Тема", run_id="run", published_any=True,
            failures=["Telegram: down"],
        )
        rc, progress, nf, nm = self._report(st)
        self.assertEqual(rc, 0)
        nf.assert_not_called()
        nm.assert_not_called()
        self.assertEqual(
            progress.banner.call_args.args[0][0], "ГОТОВО, НО С ОШИБКАМИ"
        )
        self.assertEqual(progress.banner.call_args.kwargs["emoji"], "⚠️")
        self.log.warning.assert_called_once()

    def test_published_manual_only(self):
        st = generate_short._RunState(
            topic="Тема", run_id="run", published_any=True,
            manual_publications=["VK"],
        )
        rc, progress, nf, nm = self._report(st)
        self.assertEqual(rc, 0)
        nf.assert_not_called()
        nm.assert_not_called()
        self.assertEqual(
            progress.banner.call_args.args[0][0],
            "ОПУБЛИКОВАНО, НО НУЖНО ВРУЧНУЮ",
        )
        self.assertEqual(progress.banner.call_args.kwargs["emoji"], "📝")

    def test_published_ambiguous_only(self):
        st = generate_short._RunState(
            topic="Тема", run_id="run", published_any=True,
            ambiguous_publications=["VK Clip"],
        )
        rc, progress, nf, nm = self._report(st)
        self.assertEqual(rc, 0)
        nf.assert_not_called()
        nm.assert_not_called()
        self.assertEqual(
            progress.banner.call_args.args[0][0],
            "ОПУБЛИКОВАНО, НО ЕСТЬ НЕЯСНЫЕ ПУБЛИКАЦИИ",
        )
        self.assertEqual(progress.banner.call_args.kwargs["emoji"], "⚠️")

    def test_published_ok(self):
        st = generate_short._RunState(
            topic="Тема", run_id="run", published_any=True,
        )
        rc, progress, nf, nm = self._report(st)
        self.assertEqual(rc, 0)
        nf.assert_not_called()
        nm.assert_not_called()
        self.assertEqual(
            progress.banner.call_args.args[0][0], "ВСЁ ОПУБЛИКОВАНО"
        )
        self.assertEqual(progress.banner.call_args.kwargs["emoji"], "🎉")
        self.log.info.assert_called_once_with("всё опубликовано")

    def test_notify_exceptions_are_logged(self):
        st = generate_short._RunState(
            topic="Тема", run_id="run", manual_publications=["VK"],
            ambiguous_publications=["VK Clip"],
        )
        rc, progress, nf, nm = self._report(
            st,
            notify_failure_side_effect=RuntimeError("nf"),
            notify_manual_side_effect=RuntimeError("nm"),
        )
        self.assertEqual(rc, 1)
        self.assertEqual(self.log.exception.call_count, 2)


class TestMainIntegration(unittest.TestCase):
    def _base_patches(self, **overrides):
        defaults = {
            "_setup_logging": mock.Mock(),
            "log": mock.MagicMock(),
            "gs_progress": mock.MagicMock(TOTAL_STEPS=9),
            "_check_secrets": mock.Mock(),
            "read_used_topics": mock.Mock(return_value=[]),
            "holiday_seed": mock.Mock(return_value=None),
            "_choose_topic": mock.Mock(return_value="Тема"),
            "make_video_prompt": mock.Mock(
                return_value=("story", "master", "style", "char")
            ),
            "make_scenes": mock.Mock(return_value=[{"text": "Кадр"}]),
            "is_published": mock.Mock(return_value=False),
            "is_platform_published": mock.Mock(return_value=False),
            "record_publication": mock.Mock(),
            "topic_on_cooldown": mock.Mock(return_value=False),
            "tempfile": mock.MagicMock(),
            "mark_failed": mock.Mock(),
            "notify_failure": mock.Mock(),
            "_write_run_summary": mock.Mock(),
            # Валидация конфигурации проверяется отдельно (tests/test_config_check.py),
            # здесь она всегда успешна и не зависит от окружения машины.
            "check_config": mock.Mock(return_value=([], [])),
        }
        defaults.update(overrides)
        return _patch_generate_short(defaults)

    def test_stage_script_returns_before_temp_or_render(self):
        with self._base_patches() as p, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            rc = generate_short.main(stage="script")
        self.assertEqual(rc, 0)
        p["_setup_logging"].assert_called_once()
        p["_check_secrets"].assert_called_once()
        p["make_video_prompt"].assert_called_once_with("Тема", None, None)
        p["make_scenes"].assert_called_once_with(
            "Тема", "story", "style", "char", None, None
        )
        p["is_published"].assert_called_once()
        p["topic_on_cooldown"].assert_called_once()
        p["tempfile"].mkdtemp.assert_not_called()
        p["mark_failed"].assert_not_called()
        p["notify_failure"].assert_not_called()
        self.assertIn("[stage=script] сценарий готов, выхожу", out.getvalue())
        p["gs_progress"].banner.assert_any_call(
            [
                "СЦЕНАРИЙ ГОТОВ",
                "Тема: Тема",
                "Сцен: 1",
                "stage=script — рендер и публикация пропущены",
            ],
            emoji="📝",
        )

    def test_script_stage_exception_marks_failed_script(self):
        with self._base_patches(
                make_scenes=mock.Mock(side_effect=RuntimeError("boom"))
        ) as p, contextlib.redirect_stdout(io.StringIO()) as out:
            rc = generate_short.main()
        self.assertEqual(rc, 1)
        p["mark_failed"].assert_called_once()
        run_id, failed_stage, message = p["mark_failed"].call_args.args
        self.assertEqual(failed_stage, "script")
        self.assertEqual(message, "boom")
        p["notify_failure"].assert_called_once_with(run_id, "script", "boom")
        p["is_published"].assert_not_called()
        p["topic_on_cooldown"].assert_not_called()
        p["tempfile"].mkdtemp.assert_not_called()
        p["log"].exception.assert_called_once_with("этап сценария упал")
        self.assertIn(
            "КРИТИЧНО: этап сценария упал — RuntimeError: boom",
            out.getvalue(),
        )

    def test_empty_scenes_does_not_mark_failed(self):
        with self._base_patches(
                make_scenes=mock.Mock(return_value=[])
        ) as p, contextlib.redirect_stdout(io.StringIO()):
            rc = generate_short.main()
        self.assertEqual(rc, 1)
        p["mark_failed"].assert_not_called()
        p["notify_failure"].assert_not_called()
        p["is_published"].assert_not_called()
        p["topic_on_cooldown"].assert_not_called()
        p["tempfile"].mkdtemp.assert_not_called()
        p["log"].error.assert_called_with("сценарий пуст — нечего рендерить")

    def test_pipeline_failure_cleans_up_and_reports(self):
        stage_images = mock.Mock(side_effect=RuntimeError("img fail"))
        with self._base_patches(
            tempfile=mock.MagicMock(),
            **{
                "_pipeline_budget_sec": mock.Mock(return_value=1800),
                "time.time": mock.Mock(return_value=100.0),
                "time.sleep": mock.Mock(),
                "_stage_tts": mock.Mock(),
                "_stage_images": stage_images,
                "_stage_animate": mock.Mock(),
                "_stage_clips": mock.Mock(),
                "_stage_render_ru": mock.Mock(),
                "_cleanup_output_videos": mock.Mock(),
                "shutil.rmtree": mock.Mock(),
                "KEEP_TMP": False,
                "notify_manual": mock.Mock(),
                "save_used_topic": mock.Mock(),
            }
        ) as p, contextlib.redirect_stdout(io.StringIO()):
            p["tempfile"].mkdtemp.return_value = "/fake/tmp_ru"
            rc = generate_short.main()
        self.assertEqual(rc, 1)
        # STAGE_RETRIES по умолчанию = 1: RuntimeError("img fail") ретраибелен,
        # поэтому стадия вызывается дважды (первая попытка + один повтор).
        self.assertEqual(stage_images.call_count, 2)
        p["time.sleep"].assert_called_once_with(5.0)
        st = stage_images.call_args.args[0]
        self.assertEqual(st.topic, "Тема")
        self.assertEqual(st.scenes, [{"text": "Кадр"}])
        self.assertEqual(st.current_stage, "images")
        self.assertEqual(st.tmp_ru, "/fake/tmp_ru")
        self.assertEqual(st.budget_sec, 1800)
        self.assertEqual(st.t_pipeline, 100.0)
        p["mark_failed"].assert_called_once_with(
            st.run_id, "images", "img fail"
        )
        p["notify_failure"].assert_called_once_with(
            st.run_id, "images", "img fail"
        )
        p["notify_manual"].assert_not_called()
        p["_stage_animate"].assert_not_called()
        p["_stage_clips"].assert_not_called()
        p["_stage_render_ru"].assert_not_called()
        p["_cleanup_output_videos"].assert_called_once_with(keep=True)
        p["shutil.rmtree"].assert_called_once_with(
            "/fake/tmp_ru", ignore_errors=True
        )
        p["save_used_topic"].assert_not_called()
        p["log"].exception.assert_called_once_with("пайплайн упал")
        self.assertEqual(p["gs_progress"].banner.call_count, 2)
        self.assertEqual(
            p["gs_progress"].banner.call_args.kwargs["emoji"], "❌"
        )
        details = p["gs_progress"].banner.call_args.args[0]
        self.assertEqual(details[0], "ПУБЛИКАЦИЙ НЕТ")

    def test_success_closes_clips_cleans_tmp_and_saves_topic(self):
        clip_ru = _FakeClip()
        clip_en = _FakeClip()
        holder = {}

        def fake_images(st):
            holder["st"] = st
            st.items_ru = []

        def fake_clips(st):
            st.clips = [clip_ru]

        def fake_english(st, plan):
            st.tmp_en = "/fake/tmp_en"
            st.clips_en = [clip_en]
            st.youtube_ready = True
            st.yt_video = "short_en.mp4"
            st.yt_title = "EN title"
            st.yt_desc = "EN desc"
            st.yt_tags = "#en"
            st.yt_lang = "en"

        def fake_publish(st, plan):
            st.published_any = True
            holder["publish_plan"] = plan

        plan = generate_short._PlatformPlan(
            yt_env=True,
            yt_ready=True,
            platforms={"youtube", "vk"},
            en_wanted=True,
        )
        with self._base_patches(
            tempfile=mock.MagicMock(),
            **{
                "_pipeline_budget_sec": mock.Mock(return_value=1800),
                "_stage_tts": mock.Mock(),
                "_stage_images": mock.Mock(side_effect=fake_images),
                "_stage_animate": mock.Mock(),
                "_stage_clips": mock.Mock(side_effect=fake_clips),
                "_stage_render_ru": mock.Mock(),
                "_plan_platforms": mock.Mock(return_value=plan),
                "_stage_english": mock.Mock(side_effect=fake_english),
                "_stage_thumbnails": mock.Mock(),
                "_stage_qa": mock.Mock(),
                "_stage_publish": mock.Mock(side_effect=fake_publish),
                "_cleanup_output_videos": mock.Mock(),
                "shutil.rmtree": mock.Mock(),
                "KEEP_TMP": False,
                "notify_manual": mock.Mock(),
                "save_used_topic": mock.Mock(),
            }
        ) as p, contextlib.redirect_stdout(io.StringIO()):
            p["tempfile"].mkdtemp.return_value = "/fake/tmp_ru"
            rc = generate_short.main()
        self.assertEqual(rc, 0)
        st = holder["st"]
        self.assertIs(holder["publish_plan"], plan)
        p["_stage_images"].assert_called_once_with(st)
        p["_stage_animate"].assert_called_once_with(st)
        p["_stage_clips"].assert_called_once_with(st)
        p["_stage_render_ru"].assert_called_once_with(st)
        p["_plan_platforms"].assert_called_once_with()
        p["_stage_english"].assert_called_once_with(st, plan)
        p["_stage_thumbnails"].assert_called_once_with(st)
        p["_stage_publish"].assert_called_once_with(st, plan)
        p["mark_failed"].assert_not_called()
        p["notify_failure"].assert_not_called()
        p["notify_manual"].assert_not_called()
        self.assertEqual(clip_ru.closed, 1)
        self.assertEqual(clip_en.closed, 1)
        p["_cleanup_output_videos"].assert_called_once_with(keep=False)
        p["shutil.rmtree"].assert_has_calls([
            mock.call("/fake/tmp_ru", ignore_errors=True),
            mock.call("/fake/tmp_en", ignore_errors=True),
        ])
        p["save_used_topic"].assert_called_once_with("Тема")
        p["gs_progress"].ok.assert_any_call(
            8, "Собираю английское видео (для YouTube)"
        )
        p["gs_progress"].ok.assert_any_call(9, "Публикую")
        self.assertEqual(p["gs_progress"].banner.call_count, 2)
        p["gs_progress"].banner.assert_called_with(
            [
                "ВСЁ ОПУБЛИКОВАНО",
                "Тема: Тема",
                f"run_id: {st.run_id}",
                "Ролик вышел во все платформы",
            ],
            emoji="🎉",
        )


    def _fake_tempfile(self):
        # mkstemp настоящий (нужен атомарной записи сводки), mkdtemp — мок.
        fake_tf = mock.MagicMock()
        fake_tf.mkstemp = tempfile.mkstemp
        return fake_tf

    def test_script_stage_writes_run_summary(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "run_summary.json")
            with self._base_patches(
                    tempfile=self._fake_tempfile(),
                    _write_run_summary=generate_short._write_run_summary
            ), contextlib.redirect_stdout(io.StringIO()), \
                    mock.patch.dict(os.environ, {"RUN_SUMMARY_PATH": path}):
                rc = generate_short.main(stage="script")
                self.assertEqual(sorted(os.listdir(td)), ["run_summary.json"])
            self.assertEqual(rc, 0)
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["topic"], "Тема")
        self.assertEqual(data["stage"], "script")
        self.assertEqual(data["exit_code"], 0)
        self.assertTrue(data["run_id"])
        self.assertTrue(data["timestamp"].endswith("+00:00"))
        self.assertEqual(data["platforms"], [])
        self.assertEqual(data["publication_results"], {})
        self.assertIsNone(data["error"])
        self.assertIsNone(data["video_duration_sec"])

    def test_script_failure_writes_failed_summary(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "run_summary.json")
            with self._base_patches(
                    make_scenes=mock.Mock(side_effect=RuntimeError("boom")),
                    tempfile=self._fake_tempfile(),
                    _write_run_summary=generate_short._write_run_summary,
            ), contextlib.redirect_stdout(io.StringIO()), \
                    mock.patch.dict(os.environ, {"RUN_SUMMARY_PATH": path}):
                rc = generate_short.main()
            self.assertEqual(rc, 1)
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        self.assertEqual(data["status"], "failed")
        self.assertEqual(data["stage"], "script")
        self.assertEqual(data["exit_code"], 1)
        self.assertEqual(data["error"], "boom")

    def test_summary_write_error_does_not_crash(self):
        with tempfile.TemporaryDirectory() as td:
            blocker = os.path.join(td, "blocker")
            with open(blocker, "w", encoding="utf-8") as fh:
                fh.write("x")
            path = os.path.join(blocker, "run_summary.json")
            with mock.patch.dict(os.environ, {"RUN_SUMMARY_PATH": path}):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    generate_short._write_run_summary({"run_id": "r1"})
        self.assertIn("[summary] не удалось записать", buf.getvalue())
        self.assertIn("run_summary.json", buf.getvalue())

    def test_partial_failure_summary_lists_platforms(self):
        clip_ru = _FakeClip()
        clip_ru.duration = 12.5
        clip_en = _FakeClip()
        holder = {}

        def fake_images(st):
            holder["st"] = st
            st.items_ru = []

        def fake_clips(st):
            st.clips = [clip_ru]

        def fake_english(st, plan):
            st.tmp_en = "/fake/tmp_en"
            st.clips_en = [clip_en]
            st.youtube_ready = True

        def fake_publish(st, plan):
            st.published_any = True
            st.publication_results = {
                "youtube": "ok", "vk": "failed", "telegram": "manual",
            }
            st.failures = ["VK: HTTP 500"]
            st.manual_publications = ["Telegram"]

        plan = generate_short._PlatformPlan(
            yt_env=True,
            yt_ready=True,
            platforms={"youtube", "vk"},
            en_wanted=True,
        )
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "summary.json")
            with self._base_patches(
                tempfile=self._fake_tempfile(),
                _write_run_summary=generate_short._write_run_summary,
                **{
                    "_pipeline_budget_sec": mock.Mock(return_value=1800),
                    "_stage_tts": mock.Mock(),
                    "_stage_images": mock.Mock(side_effect=fake_images),
                    "_stage_animate": mock.Mock(),
                    "_stage_clips": mock.Mock(side_effect=fake_clips),
                    "_stage_render_ru": mock.Mock(),
                    "_plan_platforms": mock.Mock(return_value=plan),
                    "_stage_english": mock.Mock(side_effect=fake_english),
                    "_stage_thumbnails": mock.Mock(),
                "_stage_qa": mock.Mock(),
                    "_stage_publish": mock.Mock(side_effect=fake_publish),
                    "_cleanup_output_videos": mock.Mock(),
                    "shutil.rmtree": mock.Mock(),
                    "KEEP_TMP": False,
                    "notify_manual": mock.Mock(),
                    "save_used_topic": mock.Mock(),
                }
            ) as p, contextlib.redirect_stdout(io.StringIO()), \
                    mock.patch.dict(os.environ, {"RUN_SUMMARY_PATH": path}):
                p["tempfile"].mkdtemp.return_value = "/fake/tmp_ru"
                rc = generate_short.main()
                self.assertEqual(sorted(os.listdir(td)), ["summary.json"])
            self.assertEqual(rc, 0)
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        st = holder["st"]
        self.assertEqual(data["status"], "partial")
        self.assertEqual(data["run_id"], st.run_id)
        self.assertEqual(data["exit_code"], 0)
        self.assertEqual(data["topic"], "Тема")
        self.assertEqual(data["publication_results"], {
            "youtube": "ok", "vk": "failed", "telegram": "manual",
        })
        self.assertEqual(data["video_duration_sec"], 12.5)
        self.assertEqual(data["manual"], ["Telegram"])
        self.assertEqual(data["failures"], ["VK: HTTP 500"])
        self.assertIsNone(data["error"])
        by_platform = {e["platform"]: e for e in data["platforms"]}
        self.assertEqual(by_platform["youtube"]["status"], "ok")
        self.assertIsNone(by_platform["youtube"]["url"])
        self.assertEqual(by_platform["vk"]["status"], "failed")
        self.assertEqual(by_platform["vk"]["error"], "HTTP 500")
        self.assertEqual(by_platform["telegram"]["status"], "manual")
        self.assertTrue(by_platform["telegram"]["manual"])
        self.assertIn("render_ru", data["stage_durations_sec"])
        self.assertIn("publish", data["stage_durations_sec"])
        self.assertGreaterEqual(data["duration_sec"], 0)

    def test_tts_over_budget_fails_before_images(self):
        tts_err = RuntimeError(
            "Хронометраж: озвучка 61.0 с > лимита 58 с (MAX_TOTAL_SEC) — "
            "бюджет времени исчерпан; прогон остановлен до генерации "
            "изображений и анимации, без перегенерации сценария")
        stage_tts = mock.Mock(side_effect=tts_err)
        with self._base_patches(
            tempfile=mock.MagicMock(),
            **{
                "_pipeline_budget_sec": mock.Mock(return_value=1800),
                "time.time": mock.Mock(return_value=100.0),
                "time.sleep": mock.Mock(),
                "_stage_tts": stage_tts,
                "_stage_images": mock.Mock(),
                "_stage_animate": mock.Mock(),
                "_stage_clips": mock.Mock(),
                "_stage_render_ru": mock.Mock(),
                "_cleanup_output_videos": mock.Mock(),
                "shutil.rmtree": mock.Mock(),
                "KEEP_TMP": False,
                "notify_manual": mock.Mock(),
                "save_used_topic": mock.Mock(),
            }
        ) as p, contextlib.redirect_stdout(io.StringIO()) as out:
            p["tempfile"].mkdtemp.return_value = "/fake/tmp_ru"
            rc = generate_short.main()
        self.assertEqual(rc, 1)
        # бюджетный fail не ретраится и не доходит до картинок/анимации
        self.assertEqual(stage_tts.call_count, 1)
        p["time.sleep"].assert_not_called()
        p["_stage_images"].assert_not_called()
        p["_stage_animate"].assert_not_called()
        p["_stage_clips"].assert_not_called()
        p["_stage_render_ru"].assert_not_called()
        st = stage_tts.call_args.args[0]
        self.assertEqual(st.current_stage, "tts")
        p["mark_failed"].assert_called_once_with(
            st.run_id, "tts", str(tts_err))
        p["notify_failure"].assert_called_once_with(
            st.run_id, "tts", str(tts_err))
        p["save_used_topic"].assert_not_called()
        p["_write_run_summary"].assert_called_once()
        summary = p["_write_run_summary"].call_args.args[0]
        self.assertEqual(summary["stage"], "tts")
        self.assertEqual(summary["status"], "failed")
        self.assertIn("timings", summary)
        self.assertIn("script", summary["timings"])
        self.assertIn("tts", summary["timings"])
        self.assertIn("cache", summary)
        self.assertIn("tts", summary["cache"])
        self.assertEqual(summary["cache"]["hits"], 0)
        self.assertIn("КРИТИЧНО: пайплайн упал", out.getvalue())


class TestCliStagePublish(unittest.TestCase):
    def test_stage_publish_parses(self):
        args = generate_short._build_parser().parse_args(["--stage", "publish"])
        self.assertEqual(args.stage, "publish")
        self.assertFalse(args.dry_run)

    def test_stage_defaults_to_all(self):
        args = generate_short._build_parser().parse_args([])
        self.assertEqual(args.stage, "all")

    def test_stage_help_explains_publish_is_manifest_only(self):
        # publish больше не «полный прогон + публикация»: это publish-only
        # из runs/<run_id>/manifest.json (ROADMAP Фаза 1).
        help_text = generate_short._build_parser().format_help()
        flat = " ".join(help_text.split())
        self.assertIn("all — полный прогон (по умолчанию)", flat)
        self.assertIn("script — останов после сценария", flat)
        self.assertIn(
            "publish — только публикация из runs/<run_id>/manifest.json без "
            "генерации и рендера (--run-id <id>, иначе самый свежий прогон)",
            flat,
        )

    def test_early_exit_publish_behaves_like_all(self):
        with _patch_generate_short({
            "is_published": mock.Mock(return_value=False),
            "topic_on_cooldown": mock.Mock(return_value=False),
        }):
            code_publish = generate_short._early_exit_code(
                "runP", "Тема", [{"text": "a"}], "publish"
            )
            code_all = generate_short._early_exit_code(
                "runA", "Тема", [{"text": "a"}], "all"
            )
        self.assertIsNone(code_publish)
        self.assertIsNone(code_all)

    def test_early_exit_publish_empty_scenes_still_exit_1(self):
        code = generate_short._early_exit_code(
            "runE", "Тема", [], "publish"
        )
        self.assertEqual(code, 1)


class TestPlanPlatforms(unittest.TestCase):
    _KEYS = (
        "YT_UPLOAD", "YT_REFRESH_TOKEN", "YT_CLIENT_ID", "YT_CLIENT_SECRET",
        "PLATFORMS",
    )

    def _plan(self, env, en_youtube=True):
        full = {
            "YT_REFRESH_TOKEN": "tok",
            "YT_CLIENT_ID": "cid",
            "YT_CLIENT_SECRET": "sec",
        }
        full.update(env)
        with mock.patch.dict(os.environ, full, clear=True), \
                mock.patch.object(generate_short, "EN_YOUTUBE", en_youtube):
            return generate_short._plan_platforms()

    def test_yt_upload_true_variants_enable_youtube(self):
        for val in ("true", "1", "on", "YES"):
            plan = self._plan({"YT_UPLOAD": val})
            self.assertTrue(plan.yt_env, f"YT_UPLOAD={val!r}")
            self.assertTrue(plan.yt_ready)
            self.assertIn("youtube", plan.platforms)
            self.assertTrue(plan.en_wanted, f"YT_UPLOAD={val!r}")

    def test_yt_upload_off_disables_youtube(self):
        for val in ("off", "0", "false", "no"):
            plan = self._plan({"YT_UPLOAD": val})
            self.assertFalse(plan.yt_env, f"YT_UPLOAD={val!r}")
            self.assertFalse(plan.en_wanted, f"YT_UPLOAD={val!r}")

    def test_yt_upload_unset_defaults_on(self):
        plan = self._plan({})
        self.assertTrue(plan.yt_env)
        self.assertTrue(plan.en_wanted)

    def test_platforms_without_youtube_excludes_it(self):
        plan = self._plan({"YT_UPLOAD": "true", "PLATFORMS": "vk,telegram"})
        self.assertTrue(plan.yt_env)
        self.assertNotIn("youtube", plan.platforms)
        self.assertFalse(plan.en_wanted)

    def test_missing_secrets_not_ready(self):
        plan = self._plan({
            "YT_UPLOAD": "true",
            "YT_REFRESH_TOKEN": "",
            "YT_CLIENT_ID": "",
            "YT_CLIENT_SECRET": "",
        })
        self.assertTrue(plan.yt_env)
        self.assertFalse(plan.yt_ready)
        self.assertFalse(plan.en_wanted)


class TestStateCooldownEnvInt(unittest.TestCase):
    def _import_value(self, raw):
        env = dict(os.environ)
        if raw is None:
            env.pop("TOPIC_COOLDOWN_DAYS", None)
        else:
            env["TOPIC_COOLDOWN_DAYS"] = raw
        r = subprocess.run(
            [sys.executable, "-X", "utf8", "-c",
             "from shorts_bot.infra import gs_state; print(gs_state.TOPIC_COOLDOWN_DAYS)"],
            cwd=_ROOT, env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60,
        )
        self.assertEqual(r.returncode, 0, r.stderr[-500:])
        return r.stdout.strip().splitlines()[-1]

    def test_broken_value_does_not_crash_import_defaults_to_7(self):
        self.assertEqual(self._import_value("garbage"), "7")

    def test_valid_value_is_used(self):
        self.assertEqual(self._import_value("3"), "3")

    def test_unset_defaults_to_7(self):
        self.assertEqual(self._import_value(None), "7")

class TestStageTts(unittest.TestCase):
    """_stage_tts: фактический хронометраж до картинок, ранний fail."""

    def _st(self, td):
        from types import SimpleNamespace
        return SimpleNamespace(
            scenes=[{"text": "раз два три"}, {"text": "четыре пять"}],
            tmp_ru=td,
        )

    def test_ok_records_speed_and_returns_durs(self):
        from shorts_bot.media import gs_clips
        with tempfile.TemporaryDirectory() as td:
            st = self._st(td)
            with mock.patch("shorts_bot.content.gs_tts.tts") as m_tts, \
                    mock.patch("shorts_bot.content.gs_tts.mp3_to_wav",
                               side_effect=lambda x: x) as m_conv, \
                    mock.patch("shorts_bot.content.gs_tts.trim_wav_edges") as m_trim, \
                    mock.patch("shorts_bot.content.gs_tts._wav_duration", return_value=5.0), \
                    mock.patch("shorts_bot.content.gs_tts.record_tts_speed",
                               return_value=1.8) as m_rec, \
                    mock.patch.object(generate_short,
                                      "base_timeline_seconds",
                                      side_effect=lambda d: sum(d)), \
                    mock.patch.object(generate_short, "MAX_TOTAL_SEC", 58.0), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                durs = generate_short._stage_tts(st)
            self.assertEqual(m_tts.call_count, 2)
            self.assertEqual(
                m_tts.call_args_list[0].args,
                ("раз два три", os.path.join(td, "vo1.wav"),
                 os.path.join(td, "cap_t1.json")))
            self.assertEqual(m_tts.call_args_list[0].kwargs, {"lang": "ru"})
            self.assertEqual(m_conv.call_count, 2)
            self.assertEqual(m_trim.call_count, 2)
            # 3 + 2 слова, 10 с аудио
            m_rec.assert_called_once_with(5, 10.0, "ru")
            tail = gs_clips.SCENE_TAIL_SEC
            expected = max(gs_clips.MIN_SCENE_DUR, 5.0 + tail)
            self.assertEqual(durs, [expected, expected])
            self.assertIn("скорость речи", out.getvalue())
            self.assertIn("Хронометраж (TTS)", out.getvalue())

    def test_over_limit_fails_with_budget_message(self):
        from shorts_bot.infra import gs_stage_policy
        with tempfile.TemporaryDirectory() as td:
            st = self._st(td)
            with mock.patch("shorts_bot.content.gs_tts.tts"), \
                    mock.patch("shorts_bot.content.gs_tts.mp3_to_wav", side_effect=lambda x: x), \
                    mock.patch("shorts_bot.content.gs_tts.trim_wav_edges"), \
                    mock.patch("shorts_bot.content.gs_tts._wav_duration", return_value=15.0), \
                    mock.patch("shorts_bot.content.gs_tts.record_tts_speed",
                               return_value=1.5) as m_rec, \
                    mock.patch.object(generate_short,
                                      "base_timeline_seconds",
                                      side_effect=lambda d: sum(d)), \
                    mock.patch.object(generate_short, "MAX_TOTAL_SEC", 20.0), \
                    contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(RuntimeError) as cm:
                    generate_short._stage_tts(st)
        msg = str(cm.exception)
        self.assertIn("Хронометраж", msg)
        self.assertIn("MAX_TOTAL_SEC", msg)
        self.assertIn("бюджет", msg)
        self.assertIn("без перегенерации", msg)
        self.assertIn("изображений", msg)
        # скорость по факту всё равно записана
        m_rec.assert_called_once()
        # бюджетный fail не ретраится
        self.assertFalse(gs_stage_policy.is_retryable(
            cm.exception, "tts"))
        self.assertIn("tts", gs_stage_policy.STAGES)

    def test_zero_audio_raises(self):
        with tempfile.TemporaryDirectory() as td:
            st = self._st(td)
            with mock.patch("shorts_bot.content.gs_tts.tts"), \
                    mock.patch("shorts_bot.content.gs_tts.mp3_to_wav", side_effect=lambda x: x), \
                    mock.patch("shorts_bot.content.gs_tts.trim_wav_edges"), \
                    mock.patch("shorts_bot.content.gs_tts._wav_duration", return_value=0.0), \
                    mock.patch("shorts_bot.content.gs_tts.record_tts_speed") as m_rec:
                with self.assertRaises(RuntimeError) as cm:
                    generate_short._stage_tts(st)
        self.assertIn("пустое аудио", str(cm.exception))
        self.assertIn("сцена 1", str(cm.exception))
        m_rec.assert_not_called()


class TestImageCacheProbe(unittest.TestCase):
    """_probe_image_cache: предсказание хита кэша картинок без побочных эффектов."""

    def test_reports_miss_then_hit(self):
        from shorts_bot.infra import gs_cache
        with tempfile.TemporaryDirectory() as td:
            cache_dir = os.path.join(td, "cache")
            os.makedirs(cache_dir)
            tmp_ru = os.path.join(td, "tmp")
            os.makedirs(tmp_ru)
            from types import SimpleNamespace
            st = SimpleNamespace(tmp_ru=tmp_ru, master="master prompt",
                                 style="style")
            scene = {"prompt": "a cat"}
            key = gs_cache.image_cache_key(
                "a cat", "master prompt", "style")
            with mock.patch("shorts_bot.media.gs_clips.IMAGE_CACHE_DIR", cache_dir), \
                    mock.patch("shorts_bot.media.gs_clips._sanitize_prompt",
                               side_effect=lambda x: x), \
                    mock.patch("shorts_bot.media.gs_clips._prepare_image") as m_prep:
                # промах: ключа ещё нет
                self.assertIs(
                    generate_short._probe_image_cache(scene, 0, st, None),
                    False)
                # после появления файла в кэше — хит
                with open(os.path.join(cache_dir, f"{key}.png"), "wb") as f:
                    f.write(b"png")
                self.assertIs(
                    generate_short._probe_image_cache(scene, 0, st, None),
                    True)
                # готовый кадр в tmp — кэш не спрашивается
                with open(os.path.join(tmp_ru, "img0.png"), "wb") as f:
                    f.write(b"png")
                self.assertIsNone(
                    generate_short._probe_image_cache(scene, 0, st, None))
                # probe ничего не генерирует и не создаёт каталогов
                m_prep.assert_not_called()
            # кэш выключен — None
            with mock.patch("shorts_bot.media.gs_clips.IMAGE_CACHE_DIR", ""):
                self.assertIsNone(generate_short._probe_image_cache(
                    scene, 0, st, None))
            # сцена без prompt — ключ по master (как в _prepare_image)
            os.remove(os.path.join(tmp_ru, "img0.png"))
            key2 = gs_cache.image_cache_key(
                "master prompt", "master prompt", "style")
            with open(os.path.join(cache_dir, f"{key2}.png"), "wb") as f:
                f.write(b"png")
            with mock.patch("shorts_bot.media.gs_clips.IMAGE_CACHE_DIR", cache_dir), \
                    mock.patch("shorts_bot.media.gs_clips._sanitize_prompt",
                               side_effect=lambda x: x):
                self.assertIs(generate_short._probe_image_cache(
                    {"text": "без промта"}, 1, st, None), True)


if __name__ == "__main__":
    unittest.main()
