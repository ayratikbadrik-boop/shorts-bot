# -*- coding: utf-8 -*-
"""Идемпотентность публикации: частичный сбой → повторный запуск без дублей."""
import contextlib
import io
import json
import os
import sys
import tempfile
import uuid
import unittest
from pathlib import Path
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tests._stubs import install_moviepy_stub  # noqa: E402
install_moviepy_stub()

from shorts_bot import pipeline as generate_short  # noqa: E402
from shorts_bot.infra import gs_cache  # noqa: E402
from shorts_bot.infra import gs_state  # noqa: E402


class _PublishBase(unittest.TestCase):
    def setUp(self):
        test_dir = os.path.dirname(os.path.abspath(__file__))
        probe_path = os.path.join(test_dir, f".write-probe-{os.getpid()}")
        try:
            with open(probe_path, "w", encoding="utf-8") as fh:
                fh.write("1")
            os.remove(probe_path)
        except OSError as exc:
            self.skipTest(f"запись в tests/ запрещена окружением: {exc}")
        self.state_path = Path(test_dir) / (
            f".state-test-{os.getpid()}-{uuid.uuid4().hex}.json")
        patcher = mock.patch.object(gs_state, "STATE_PATH", self.state_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for suffix in ("", ".corrupt", ".tmp", ".lock"):
            try:
                self.state_path.with_name(self.state_path.name + suffix).unlink(
                    missing_ok=True)
            except OSError:
                pass

    def _state(self, **overrides):
        values = dict(
            topic="Тема",
            run_id="run42",
            title_ru="Заголовок",
            desc="Описание",
        )
        values.update(overrides)
        return generate_short._RunState(**values)

    def _plan(self, **overrides):
        values = dict(
            yt_env=True,
            yt_ready=True,
            platforms={"youtube", "vk", "vk_clip", "telegram"},
            en_wanted=False,
        )
        values.update(overrides)
        return generate_short._PlatformPlan(**values)

    def _ru_state(self, **overrides):
        values = dict(
            youtube_ready=True,
            yt_video="short_ru.mp4",
            yt_title="RU title",
            yt_desc="RU desc",
            yt_tags="#ru",
            yt_lang="ru",
            thumb_ru="thumb_ru.png",
        )
        values.update(overrides)
        return self._state(**values)

    def _en_state(self, **overrides):
        values = dict(
            youtube_ready=True,
            yt_video="short_en.mp4",
            yt_title="EN title",
            yt_desc="EN desc",
            yt_tags="#en",
            yt_lang="en",
            thumb_ru="thumb_ru.png",
            thumb_en="thumb_en.png",
        )
        values.update(overrides)
        return self._state(**values)

    @contextlib.contextmanager
    def _publish_env(self, **overrides):
        defaults = {
            "publish_vk": mock.Mock(return_value="ok"),
            "publish_vk_clip": mock.Mock(return_value="ok"),
            "upload_youtube": mock.Mock(return_value="ok"),
            "send_tg": mock.Mock(return_value="ok"),
            "notify_success": mock.Mock(),
            "log": mock.MagicMock(),
            "COMMUNITY_TOKEN": "community-token",
            "USER_TOKEN": "user-token",
            "TG": "bot-token",
            "TG_CHAT": "chat-id",
            "VK_MODE": "wall",
        }
        defaults.update(overrides)
        with contextlib.ExitStack() as stack:
            patched = {}
            # _stage_publish пишет runs/<run_id>/manifest.json — уводим runs/
            # во временную папку, чтобы тесты не сорили в репозитории.
            runs_tmp = stack.enter_context(tempfile.TemporaryDirectory())
            stack.enter_context(
                mock.patch.object(gs_cache, "RUNS_DIR", Path(runs_tmp)))
            for name, value in defaults.items():
                patched[name] = stack.enter_context(
                    mock.patch.object(generate_short, name, value))
            with contextlib.redirect_stdout(io.StringIO()):
                yield patched

    def _run_publish(self, st, plan, **mocks):
        with self._publish_env(**mocks) as p:
            generate_short._stage_publish(st, plan)
        return p


class TestPublishIdempotency(_PublishBase):
    def test_partial_failure_then_rerun_no_duplicates(self):
        plan = self._plan()
        st1 = self._ru_state()
        self._run_publish(
            st1, plan,
            publish_vk=mock.Mock(side_effect=RuntimeError("vk down")),
            send_tg=mock.Mock(side_effect=RuntimeError("tg down")),
        )
        self.assertTrue(st1.published_any)
        self.assertEqual(st1.failures, ["VK: vk down", "Telegram: tg down"])
        self.assertEqual(gs_state.published_platforms("run42"), {"youtube", "vk_clip"})
        self.assertFalse(gs_state.is_platform_published("run42", "vk"))
        self.assertFalse(gs_state.is_platform_published("run42", "telegram"))

        st2 = self._ru_state()
        p2 = self._run_publish(st2, plan)
        # уже опубликованное не повторяется
        p2["upload_youtube"].assert_not_called()
        p2["publish_vk_clip"].assert_not_called()
        # упавшее дошло
        self.assertEqual(p2["publish_vk"].call_count, 1)
        self.assertEqual(p2["send_tg"].call_count, 1)
        self.assertEqual(st2.failures, [])
        self.assertTrue(st2.published_any)
        self.assertEqual(
            gs_state.published_platforms("run42"),
            {"youtube", "vk", "vk_clip", "telegram"},
        )
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(data["published"].count("run42"), 1)

        # третий запуск: всё уже опубликовано — ничего не вызываем
        st3 = self._ru_state()
        p3 = self._run_publish(st3, plan)
        for name in ("upload_youtube", "publish_vk", "publish_vk_clip", "send_tg"):
            p3[name].assert_not_called()
        self.assertFalse(st3.published_any)

    def test_partial_failure_does_not_block_early_exit_after_resume(self):
        plan = self._plan()
        gs_state.record_publication(
            "run42", "youtube", "ok", topic="Тема", lang="ru")
        with contextlib.ExitStack() as stack:
            for name, value in (("COMMUNITY_TOKEN", "community-token"),
                                ("USER_TOKEN", "user-token"),
                                ("TG", "bot-token"), ("TG_CHAT", "chat-id")):
                stack.enter_context(
                    mock.patch.object(generate_short, name, value))
            stack.enter_context(
                mock.patch.object(generate_short, "is_published", return_value=True))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            code = generate_short._early_exit_code(
                "run42", "Тема", ["сцена"], "all", plan)
        # youtube ok, но vk/vk_clip/telegram ещё нет → не выходим
        self.assertIsNone(code)

    def test_crash_mid_publication_keeps_earlier_success(self):
        plan = self._plan(platforms={"youtube", "telegram"})
        real_record = gs_state.record_publication

        def flaky(run_id, platform, status, **kwargs):
            if platform == "telegram":
                raise OSError("disk full")
            return real_record(run_id, platform, status, **kwargs)

        st1 = self._ru_state()
        with self.assertRaises(OSError):
            self._run_publish(st1, plan,
                              record_publication=mock.Mock(side_effect=flaky))
        # youtube записан сразу, до падения на telegram
        self.assertEqual(gs_state.published_platforms("run42"), {"youtube"})
        self.assertFalse(gs_state.is_platform_published("run42", "telegram"))

        st2 = self._ru_state()
        p2 = self._run_publish(st2, plan)
        p2["upload_youtube"].assert_not_called()
        self.assertEqual(p2["send_tg"].call_count, 1)
        self.assertEqual(
            gs_state.published_platforms("run42"), {"youtube", "telegram"})

    def test_failed_youtube_is_retried(self):
        plan = self._plan(platforms={"youtube"})
        st1 = self._ru_state()
        self._run_publish(
            st1, plan,
            upload_youtube=mock.Mock(side_effect=RuntimeError("yt down")))
        self.assertEqual(gs_state.published_platforms("run42"), set())
        self.assertFalse(gs_state.is_published("run42"))

        st2 = self._ru_state()
        p2 = self._run_publish(st2, plan)
        self.assertEqual(p2["upload_youtube"].call_count, 1)
        self.assertTrue(st2.published_any)
        self.assertEqual(gs_state.published_platforms("run42"), {"youtube"})


class TestYoutubeEnIdempotency(_PublishBase):
    def test_en_published_once_then_skipped(self):
        plan = self._plan(platforms={"youtube"}, en_wanted=True)
        st1 = self._en_state()
        p1 = self._run_publish(st1, plan)
        self.assertEqual(p1["upload_youtube"].call_count, 1)
        self.assertEqual(
            gs_state.published_platforms("run42"), {"youtube_en"})
        self.assertTrue(gs_state.is_platform_published("run42", "youtube"))
        self.assertTrue(gs_state.is_platform_published("run42", "youtube_en"))
        rec = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(
            rec["publications"]["run42"]["youtube_en"]["lang"], "en")

        st2 = self._en_state()
        p2 = self._run_publish(st2, plan)
        p2["upload_youtube"].assert_not_called()

    def test_ru_fallback_then_en_retried_without_ru_duplicate(self):
        plan = self._plan(platforms={"youtube"}, en_wanted=True)
        # EN-ролик не собрался → ушла RU-версия
        st1 = self._ru_state()
        self._run_publish(st1, plan)
        self.assertEqual(gs_state.published_platforms("run42"), {"youtube"})
        self.assertFalse(gs_state.is_platform_published("run42", "youtube_en"))

        # повторный запуск: EN собралась → дозапускаем именно EN
        st2 = self._en_state()
        p2 = self._run_publish(st2, plan)
        self.assertEqual(p2["upload_youtube"].call_count, 1)
        args = p2["upload_youtube"].call_args.args
        self.assertEqual(args[0], "short_en.mp4")
        self.assertEqual(args[4], "en")
        self.assertEqual(
            gs_state.published_platforms("run42"), {"youtube", "youtube_en"})

        # третий запуск — оба учтены, дублей нет
        st3 = self._en_state()
        p3 = self._run_publish(st3, plan)
        p3["upload_youtube"].assert_not_called()

    def test_legacy_youtube_ok_without_lang_blocks_en_duplicate(self):
        self.state_path.write_text(json.dumps({
            "published": ["run42"],
            "topics_used": {},
            "failed": [],
            "publications": {
                "run42": {"youtube": {"status": "ok", "ts": "2026-01-01T00:00:00+00:00"}}
            },
        }, ensure_ascii=False), encoding="utf-8")
        plan = self._plan(platforms={"youtube"}, en_wanted=True)
        st = self._en_state()
        p = self._run_publish(st, plan)
        p["upload_youtube"].assert_not_called()

    def test_effective_platforms_uses_youtube_en_for_en_plan(self):
        plan_en = self._plan(platforms={"youtube"}, en_wanted=True)
        self.assertEqual(generate_short._effective_platforms(plan_en), {"youtube_en"})
        plan_ru = self._plan(platforms={"youtube"}, en_wanted=False)
        self.assertEqual(generate_short._effective_platforms(plan_ru), {"youtube"})

    def test_early_exit_waits_for_en_when_only_ru_published(self):
        plan = self._plan(platforms={"youtube"}, en_wanted=True)
        gs_state.record_publication(
            "run42", "youtube", "ok", topic="Тема", lang="ru")
        with mock.patch.object(generate_short, "is_published", return_value=True), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(generate_short._early_exit_code(
                "run42", "Тема", ["сцена"], "all", plan))
        gs_state.record_publication(
            "run42", "youtube_en", "ok", topic="Тема", lang="en")
        with mock.patch.object(generate_short, "is_published", return_value=True), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(generate_short._early_exit_code(
                "run42", "Тема", ["сцена"], "all", plan), 0)


if __name__ == "__main__":
    unittest.main()
