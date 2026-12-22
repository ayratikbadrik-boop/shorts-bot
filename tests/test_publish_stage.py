# -*- coding: utf-8 -*-
"""--stage publish (ROADMAP Фаза 1): манифест прогона и publish-only.

Покрывает:
- манифест runs/<run_id>/manifest.json пишется в _stage_publish, обложки
  из tmp_ru/tmp_en сохраняются в runs/<run_id>/ постоянно;
- publish-only не вызывает тяжёлые стадии (сценарий/кадры/рендер/озвучка);
- выбор самого свежего run-id (по mtime manifest.json);
- понятные ошибки без манифеста / несуществующий --run-id / нет runs/;
- --dry-run: план и ни одного вызова публикаторов;
- идемпотентность: ok-площадки пропускаются, failed повторяются;
- youtube_en и yt_made_for_kids берутся из манифеста, а не из env;
- run_summary.json в publish-only: stage="publish", status ok/partial/failed.

Без сети: публикаторы замоканы, state/runs/summary уведены во временную папку.
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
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
from shorts_bot.infra import gs_manifest  # noqa: E402
from shorts_bot.publish import gs_publish  # noqa: E402
from shorts_bot.infra import gs_state  # noqa: E402


def _touch(path, data=b"data"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)


def _manifest(run_id="run1", *, youtube=None, targets=None, **overrides):
    yt = {
        "ready": True, "video": "short_ru.mp4", "title": "RU заголовок",
        "description": "RU описание", "tags": "#ru", "lang": "ru",
        "thumb_ru": "thumb_ru.jpg", "thumb_en": None,
    }
    yt.update(youtube or {})
    tg = {
        "platforms": ["youtube"], "effective": ["youtube"],
        "en_youtube": False, "yt_upload": True, "yt_ready": True,
        "vk_mode": "wall",
    }
    tg.update(targets or {})
    base = {
        "schema_version": 1,
        "run_id": run_id,
        "created_at": "2026-12-20T10:00:00+00:00",
        "topic": "Тема",
        "title_ru": "RU заголовок",
        "title_en": None,
        "description_ru": "RU описание",
        "description_en": None,
        "tags_ru": "#ru",
        "tags_en": None,
        "lang": yt["lang"],
        "videos": {"ru": "short_ru.mp4", "en": None},
        "thumbs": {"ru": "thumb_ru.jpg", "en": None},
        "youtube": yt,
        "targets": tg,
        "yt_made_for_kids": False,
    }
    base.update(overrides)
    return base


def _en_manifest(run_id="run_en", *, targets=None):
    yt = {
        "ready": True, "video": "short_en.mp4", "title": "EN title",
        "description": "EN desc", "tags": "#en", "lang": "en",
        "thumb_ru": "thumb_ru.jpg", "thumb_en": "thumb_en.jpg",
    }
    tg = {
        "platforms": ["youtube"], "effective": ["youtube_en"],
        "en_youtube": True, "yt_upload": True, "yt_ready": True,
        "vk_mode": "wall",
    }
    tg.update(targets or {})
    return _manifest(
        run_id, youtube=yt, targets=tg, title_en="EN title",
        description_en="EN desc", tags_en="#en", lang="en",
        videos={"ru": "short_ru.mp4", "en": "short_en.mp4"},
        thumbs={"ru": "thumb_ru.jpg", "en": "thumb_en.jpg"},
    )


class _ManifestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gs-publish-stage-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.runs_dir = os.path.join(self.tmp, "runs")
        os.makedirs(self.runs_dir, exist_ok=True)
        self.summary_path = os.path.join(self.tmp, "run_summary.json")
        self.state_path = os.path.join(self.tmp, "state.json")
        for pt in (
            mock.patch.object(gs_cache, "RUNS_DIR", Path(self.runs_dir)),
            mock.patch.object(gs_state, "STATE_PATH", Path(self.state_path)),
            mock.patch.dict(os.environ, {"RUN_SUMMARY_PATH": self.summary_path}),
        ):
            pt.start()
            self.addCleanup(pt.stop)
        self.upload_youtube = mock.Mock(return_value="ok")
        self.publish_vk = mock.Mock(return_value="ok")
        self.publish_vk_clip = mock.Mock(return_value="ok")
        self.send_tg = mock.Mock(return_value="ok")
        self.notify_success = mock.Mock()
        self.notify_failure = mock.Mock()
        self.notify_manual = mock.Mock()
        self._apply({
            "upload_youtube": self.upload_youtube,
            "publish_vk": self.publish_vk,
            "publish_vk_clip": self.publish_vk_clip,
            "send_tg": self.send_tg,
            "notify_success": self.notify_success,
            "notify_failure": self.notify_failure,
            "notify_manual": self.notify_manual,
            "log": mock.MagicMock(),
            "gs_progress": mock.MagicMock(TOTAL_STEPS=9),
            "_setup_logging": mock.Mock(),
            "COMMUNITY_TOKEN": "community-token",
            "USER_TOKEN": "user-token",
            "TG": "bot-token",
            "TG_CHAT": "chat-id",
            "VK_MODE": "wall",
            # Валидация конфигурации — отдельно (tests/test_config_check.py).
            "check_config": mock.Mock(return_value=([], [])),
        })

    def _apply(self, mapping):
        for name, value in mapping.items():
            pt = mock.patch.object(generate_short, name, value)
            pt.start()
            self.addCleanup(pt.stop)

    def _heavy_mocks(self):
        """Тяжёлые стадии: любой вызов в publish-only — провал теста."""
        names = (
            "_check_secrets", "_write_script", "_stage_images",
            "_stage_animate", "_stage_clips", "_stage_render_ru",
            "_stage_english", "_stage_thumbnails", "_stage_qa", "_choose_topic",
            "read_used_topics", "holiday_seed", "make_scenes",
            "make_video_prompt",
        )
        mocks = {}
        for name in names:
            m = mock.Mock(side_effect=AssertionError(
                f"тяжёлая стадия {name} не должна вызываться в publish-only"))
            pt = mock.patch.object(generate_short, name, m)
            pt.start()
            self.addCleanup(pt.stop)
            mocks[name] = m
        return mocks

    def _write_run(self, run_id="run1", manifest=None, files=None):
        rd = os.path.join(self.runs_dir, run_id)
        os.makedirs(rd, exist_ok=True)
        if files is None:
            files = ("short_ru.mp4", "thumb_ru.jpg", "thumb_en.jpg")
        for name in files:
            _touch(os.path.join(rd, name), name.encode("utf-8"))
        if manifest is None:
            manifest = _manifest(run_id)
        gs_manifest.write_manifest(rd, manifest)
        return rd

    def _run_main(self, **kwargs):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = generate_short.main(
                dry_run=kwargs.get("dry_run", False), stage="publish",
                run_id=kwargs.get("run_id"), run_dir_path=kwargs.get("run_dir_path"),
            )
        return rc, out.getvalue(), err.getvalue()

    def _summary(self):
        with open(self.summary_path, encoding="utf-8") as fh:
            return json.load(fh)

    def _platforms(self, summary):
        return {p["platform"]: p for p in summary.get("platforms", [])}


class TestManifestWrittenByStagePublish(_ManifestBase):
    def _state(self, rd, tmp_ru, tmp_en):
        return generate_short._RunState(
            topic="Тема", run_id="run1", title_ru="RU title",
            desc="RU desc", tags_ru="#ru", youtube_ready=True,
            yt_video="short_en.mp4", yt_title="EN title",
            yt_desc="EN desc", yt_tags="#en", yt_lang="en",
            thumb_ru=os.path.join(tmp_ru, "thumb_ru.jpg"),
            thumb_en=os.path.join(tmp_en, "thumb_en.jpg"),
            stage="all",
        )

    def test_manifest_created_and_thumbs_persisted(self):
        rd = os.path.join(self.runs_dir, "run1")
        os.makedirs(rd)
        for name in ("short_ru.mp4", "short_en.mp4"):
            _touch(os.path.join(rd, name), b"video")
        tmp_ru = os.path.join(self.tmp, "tmp_ru")
        tmp_en = os.path.join(self.tmp, "tmp_en")
        src_ru = os.path.join(tmp_ru, "thumb_ru.jpg")
        src_en = os.path.join(tmp_en, "thumb_en.jpg")
        _touch(src_ru, b"ru-thumb")
        _touch(src_en, b"en-thumb")
        plan = generate_short._PlatformPlan(
            yt_env=True, yt_ready=True,
            platforms={"youtube", "vk", "telegram"}, en_wanted=True)
        st = self._state(rd, tmp_ru, tmp_en)
        with contextlib.redirect_stdout(io.StringIO()):
            generate_short._stage_publish(st, plan)

        mpath = os.path.join(rd, "manifest.json")
        self.assertTrue(os.path.isfile(mpath), "манифест должен быть создан")
        with open(mpath, encoding="utf-8") as fh:
            raw = fh.read()
        self.assertTrue(raw.endswith("\n"))
        self.assertIn('\n  "schema_version": 1,', raw)
        self.assertIn('"title_ru": "RU title"', raw)  # UTF-8, не \u-escape
        data = json.loads(raw)
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["run_id"], "run1")
        self.assertEqual(data["topic"], "Тема")
        self.assertEqual(data["title_ru"], "RU title")
        self.assertEqual(data["title_en"], "EN title")
        self.assertEqual(data["description_ru"], "RU desc")
        self.assertEqual(data["description_en"], "EN desc")
        self.assertEqual(data["tags_ru"], "#ru")
        self.assertEqual(data["tags_en"], "#en")
        self.assertEqual(data["lang"], "en")
        self.assertEqual(data["videos"], {"ru": "short_ru.mp4", "en": "short_en.mp4"})
        self.assertEqual(data["thumbs"], {"ru": "thumb_ru.jpg", "en": "thumb_en.jpg"})
        self.assertEqual(data["youtube"], {
            "ready": True, "video": "short_en.mp4", "title": "EN title",
            "description": "EN desc", "tags": "#en", "lang": "en",
            "thumb_ru": "thumb_ru.jpg", "thumb_en": "thumb_en.jpg",
        })
        tg = data["targets"]
        self.assertEqual(tg["platforms"], ["telegram", "vk", "youtube"])
        self.assertEqual(tg["effective"], ["telegram", "vk", "youtube_en"])
        self.assertTrue(tg["en_youtube"])
        self.assertTrue(tg["yt_upload"])
        self.assertTrue(tg["yt_ready"])
        self.assertEqual(tg["vk_mode"], "wall")
        self.assertFalse(data["yt_made_for_kids"])
        self.assertTrue(data["created_at"])

        # обложки сохранены в run dir и не исчезнут вместе с tmp_*
        shutil.rmtree(tmp_ru)
        shutil.rmtree(tmp_en)
        for name, payload in (("thumb_ru.jpg", b"ru-thumb"),
                              ("thumb_en.jpg", b"en-thumb")):
            p = os.path.join(rd, name)
            self.assertTrue(os.path.isfile(p), name)
            with open(p, "rb") as fh:
                self.assertEqual(fh.read(), payload)
        leftovers = [f for f in os.listdir(rd)
                     if f.endswith(".tmp") or f.startswith(".manifest.")]
        self.assertEqual(leftovers, [])

        # публикация прошла как раньше
        self.upload_youtube.assert_called_once_with(
            "short_en.mp4", "EN title", "EN desc", "#en", "en", src_en)
        self.publish_vk.assert_called_once_with("short_ru.mp4", "RU title", "RU desc")
        self.send_tg.assert_called_once_with("short_ru.mp4", "RU desc")

    def test_dry_run_does_not_write_manifest(self):
        rd = os.path.join(self.runs_dir, "run1")
        os.makedirs(rd)
        st = generate_short._RunState(
            topic="Тема", run_id="run1", title_ru="Заголовок",
            desc="Описание", dry_run=True, stage="all")
        plan = generate_short._PlatformPlan(yt_env=True, yt_ready=True,
                                            platforms={"vk"})
        with contextlib.redirect_stdout(io.StringIO()):
            generate_short._stage_publish(st, plan)
        self.assertFalse(os.path.exists(os.path.join(rd, "manifest.json")))
        self.assertEqual(os.listdir(rd), [])
        self.publish_vk.assert_not_called()

    def test_manifest_write_failure_does_not_break_publish(self):
        rd = os.path.join(self.runs_dir, "run1")
        os.makedirs(rd)
        st = generate_short._RunState(
            topic="Тема", run_id="run1", title_ru="Заголовок",
            desc="Описание", stage="all")
        plan = generate_short._PlatformPlan(
            yt_env=True, yt_ready=True, platforms={"vk"})
        with mock.patch.object(gs_manifest, "write_manifest",
                               side_effect=OSError("disk full")):
            with contextlib.redirect_stdout(io.StringIO()):
                generate_short._stage_publish(st, plan)
        self.publish_vk.assert_called_once()
        self.assertEqual(st.publication_results.get("vk"), "ok")


class TestPublishOnlyCLI(_ManifestBase):
    def test_publish_only_does_not_call_heavy_stages(self):
        heavy = self._heavy_mocks()
        rd = self._write_run("run1")
        rc, out, err = self._run_main(run_id="run1")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("[publish] run_id=run1", out)
        for m in heavy.values():
            m.assert_not_called()
        self.upload_youtube.assert_called_once_with(
            os.path.join(rd, "short_ru.mp4"), "RU заголовок", "RU описание",
            "#ru", "ru", os.path.join(rd, "thumb_ru.jpg"))
        self.publish_vk.assert_not_called()
        s = self._summary()
        self.assertEqual(s["run_id"], "run1")
        self.assertEqual(s["stage"], "publish")
        self.assertEqual(s["status"], "ok")
        self.assertEqual(s["exit_code"], 0)

    def test_youtube_en_from_manifest_not_env(self):
        rd = self._write_run("run_en", _en_manifest("run_en"),
                             files=("short_ru.mp4", "short_en.mp4",
                                    "thumb_ru.jpg", "thumb_en.jpg"))
        with mock.patch.object(generate_short, "EN_YOUTUBE", False):
            rc, out, err = self._run_main(run_id="run_en")
        self.assertEqual(rc, 0, out + err)
        self.upload_youtube.assert_called_once_with(
            os.path.join(rd, "short_en.mp4"), "EN title", "EN desc", "#en",
            "en", os.path.join(rd, "thumb_en.jpg"))
        s = self._summary()
        self.assertEqual(self._platforms(s)["youtube_en"]["status"], "ok")
        self.assertEqual(s["status"], "ok")

    def test_yt_made_for_kids_applied_from_manifest_and_restored(self):
        self._write_run("ki", _manifest("ki", yt_made_for_kids=True))
        seen = []
        self.upload_youtube.side_effect = lambda *a, **k: (seen.append(
            gs_publish.YT_MADE_FOR_KIDS) or "ok")
        with mock.patch.object(gs_publish, "YT_MADE_FOR_KIDS", False):
            rc, out, err = self._run_main(run_id="ki")
            self.assertEqual(rc, 0, out + err)
            self.assertEqual(seen, [True])
            self.assertIs(gs_publish.YT_MADE_FOR_KIDS, False)

    def test_latest_run_selected_when_run_id_omitted(self):
        rd_a = self._write_run("runA", _manifest(
            "runA", youtube={"title": "Заголовок A"}))
        rd_b = self._write_run("runB", _manifest(
            "runB", youtube={"title": "Заголовок B"}))
        old = 1_600_000_000
        new = 1_700_000_000
        os.utime(os.path.join(rd_a, "manifest.json"), (old, old))
        os.utime(os.path.join(rd_b, "manifest.json"), (new, new))
        rc, out, err = self._run_main()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("[publish] выбран самый свежий прогон: run_id=runB", out)
        self.upload_youtube.assert_called_once()
        self.assertEqual(self.upload_youtube.call_args[0][1], "Заголовок B")
        self.assertEqual(self._summary()["run_id"], "runB")

    def test_explicit_run_id_selects_older_run(self):
        rd_a = self._write_run("runA", _manifest(
            "runA", youtube={"title": "Заголовок A"}))
        rd_b = self._write_run("runB", _manifest(
            "runB", youtube={"title": "Заголовок B"}))
        os.utime(os.path.join(rd_a, "manifest.json"), (100, 100))
        os.utime(os.path.join(rd_b, "manifest.json"), (200, 200))
        rc, out, err = self._run_main(run_id="runA")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.upload_youtube.call_args[0][0],
                         os.path.join(rd_a, "short_ru.mp4"))
        self.assertEqual(self._summary()["run_id"], "runA")

    def test_run_dir_option_overrides_run_id(self):
        rd_a = self._write_run("runA")
        rd_alt = os.path.join(self.tmp, "custom-run")
        os.makedirs(rd_alt)
        _touch(os.path.join(rd_alt, "short_ru.mp4"), b"v")
        gs_manifest.write_manifest(rd_alt, _manifest("custom-latest",
                                                     youtube={"title": "Из run-dir"}))
        rc, out, err = self._run_main(run_dir_path=rd_alt)
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.upload_youtube.call_args[0][1], "Из run-dir")
        s = self._summary()
        self.assertEqual(s["run_id"], "custom-latest")
        self.assertTrue(os.path.isdir(rd_a))

    def test_error_when_run_id_missing(self):
        self._write_run("run1")
        rc, out, err = self._run_main(run_id="nope")
        self.assertEqual(rc, 1)
        self.assertIn("Ошибка:", err)
        self.assertIn("прогон не найден", err)
        self.assertNotIn("Traceback", err)
        self.assertNotIn("Traceback", out)
        for m in (self.upload_youtube, self.publish_vk, self.send_tg,
                  self.publish_vk_clip):
            m.assert_not_called()
        s = self._summary()
        self.assertEqual(s["status"], "failed")
        self.assertEqual(s["stage"], "publish")

    def test_error_when_manifest_missing(self):
        rd = os.path.join(self.runs_dir, "old")
        os.makedirs(rd)
        _touch(os.path.join(rd, "short_ru.mp4"), b"v")
        rc, out, err = self._run_main(run_id="old")
        self.assertEqual(rc, 1)
        self.assertIn("нет manifest.json", err)
        self.assertIn("publish-only невозможен", err)
        self.assertNotIn("Traceback", err)
        self.upload_youtube.assert_not_called()
        self.assertEqual(self._summary()["status"], "failed")

    def test_error_when_no_runs_dir(self):
        shutil.rmtree(self.runs_dir)
        rc, out, err = self._run_main()
        self.assertEqual(rc, 1)
        self.assertIn("нет папки прогонов", err)
        self.assertNotIn("Traceback", err)
        self.upload_youtube.assert_not_called()

    def test_error_when_no_run_has_manifest(self):
        rd = os.path.join(self.runs_dir, "old")
        os.makedirs(rd)
        rc, out, err = self._run_main()
        self.assertEqual(rc, 1)
        self.assertIn("нет прогонов с manifest.json", err)
        self.assertNotIn("Traceback", err)
        self.upload_youtube.assert_not_called()

    def test_error_on_invalid_run_id(self):
        rc, out, err = self._run_main(run_id="../escape")
        self.assertEqual(rc, 1)
        self.assertIn("некорректный run_id", err)
        self.assertNotIn("Traceback", err)
        self.upload_youtube.assert_not_called()

    def test_dry_run_plan_and_no_publisher_calls(self):
        rd = self._write_run("run1", _manifest(
            "run1", targets={"platforms": ["youtube", "vk", "telegram"],
                             "effective": ["youtube", "vk", "telegram"]}))
        gs_state.record_publication("run1", "youtube", "ok", topic="Тема",
                                    lang="ru")
        with open(os.path.join(rd, "manifest.json"), "rb") as fh:
            before = fh.read()
        rc, out, err = self._run_main(run_id="run1", dry_run=True)
        self.assertEqual(rc, 0, out + err)
        for m in (self.upload_youtube, self.publish_vk, self.send_tg,
                  self.publish_vk_clip):
            m.assert_not_called()
        self.assertIn("[dry-run] план публикации run run1 «Тема»:", out)
        self.assertIn("[dry-run] YouTube (youtube): пропущу — уже опубликован", out)
        self.assertIn("[dry-run] VK: опубликую", out)
        self.assertIn("[dry-run] Telegram: опубликую", out)
        self.assertIn("[dry-run / stage] публикация пропущена", out)
        with open(os.path.join(rd, "manifest.json"), "rb") as fh:
            self.assertEqual(fh.read(), before)  # манифест не тронут
        s = self._summary()
        self.assertEqual(s["stage"], "publish")
        self.assertEqual(s["status"], "ok")
        self.assertEqual(s["exit_code"], 0)
        self.notify_failure.assert_not_called()

    def test_idempotent_skips_published_and_retries_failed(self):
        self._write_run("run1", _manifest(
            "run1", targets={"platforms": ["youtube", "vk", "telegram"],
                             "effective": ["youtube", "vk", "telegram"]}))
        gs_state.record_publication("run1", "youtube", "ok", topic="Тема",
                                    lang="ru")
        gs_state.record_publication("run1", "telegram", "ok", topic="Тема")
        gs_state.record_publication("run1", "vk", "failed", topic="Тема")
        rc, out, err = self._run_main(run_id="run1")
        self.assertEqual(rc, 0, out + err)
        self.upload_youtube.assert_not_called()
        self.send_tg.assert_not_called()
        self.publish_vk.assert_called_once()
        self.assertIn("уже опубликован", out)
        self.assertIn("[skip] YouTube", out)
        self.assertIn("[skip] Telegram", out)
        s = self._summary()
        plats = self._platforms(s)
        self.assertEqual(plats["youtube"]["status"], "ok")
        self.assertEqual(plats["telegram"]["status"], "ok")
        self.assertEqual(plats["vk"]["status"], "ok")
        self.assertEqual(s["status"], "ok")
        self.assertFalse(s["failures"])

    def test_failed_platform_retried_partial_status(self):
        rd = self._write_run("run1", _manifest(
            "run1", targets={"platforms": ["youtube", "vk"],
                             "effective": ["youtube", "vk"]}))
        gs_state.record_publication("run1", "youtube", "ok", topic="Тема",
                                    lang="ru")
        gs_state.record_publication("run1", "vk", "failed", topic="Тема")
        self.publish_vk.side_effect = RuntimeError("boom")
        rc, out, err = self._run_main(run_id="run1")
        self.assertEqual(rc, 0, out + err)
        self.upload_youtube.assert_not_called()
        self.publish_vk.assert_called_once_with(
            os.path.join(rd, "short_ru.mp4"), "RU заголовок", "RU описание")
        s = self._summary()
        self.assertEqual(s["run_id"], "run1")
        self.assertEqual(s["stage"], "publish")
        self.assertEqual(s["status"], "partial")
        self.assertEqual(s["exit_code"], 0)
        plats = self._platforms(s)
        self.assertEqual(plats["vk"]["status"], "failed")
        self.assertEqual(plats["vk"].get("error"), "boom")
        self.assertTrue(any("VK: boom" in f for f in s["failures"]))

    def test_nothing_published_gives_failed_status(self):
        self._write_run("run1", _manifest(
            "run1", youtube={"ready": False},
            targets={"platforms": ["vk"], "effective": ["vk"]}))
        self.publish_vk.side_effect = RuntimeError("down")
        rc, out, err = self._run_main(run_id="run1")
        self.assertEqual(rc, 1, out + err)
        self.notify_failure.assert_called_once()
        s = self._summary()
        self.assertEqual(s["status"], "failed")
        self.assertEqual(s["stage"], "publish")
        self.assertEqual(self._platforms(s)["vk"]["status"], "failed")

    def test_roundtrip_normal_publish_then_publish_only(self):
        # 1) обычный прогон: youtube ok, vk упал, telegram ok → манифест + state
        rd = os.path.join(self.runs_dir, "run1")
        os.makedirs(rd)
        _touch(os.path.join(rd, "short_ru.mp4"), b"video")
        tmp_ru = os.path.join(self.tmp, "tmp_ru")
        src_thumb = os.path.join(tmp_ru, "thumb_ru.jpg")
        _touch(src_thumb, b"thumb")
        st = generate_short._RunState(
            topic="Тема", run_id="run1", title_ru="RU title",
            desc="RU desc", tags_ru="#ru", youtube_ready=True,
            yt_video="short_ru.mp4", yt_title="RU title",
            yt_desc="RU desc", yt_tags="#ru", yt_lang="ru",
            thumb_ru=src_thumb, stage="all")
        plan = generate_short._PlatformPlan(
            yt_env=True, yt_ready=True,
            platforms={"youtube", "vk", "telegram"})
        self.publish_vk.side_effect = RuntimeError("vk boom")
        with contextlib.redirect_stdout(io.StringIO()):
            generate_short._stage_publish(st, plan)
        self.assertTrue(os.path.isfile(os.path.join(rd, "manifest.json")))
        self.assertTrue(os.path.isfile(os.path.join(rd, "thumb_ru.jpg")))
        self.assertIn("vk boom", self.publish_vk.side_effect.args[0])

        # 2) publish-only повтор: ok-площадки пропущены, vk дозапущен
        self.upload_youtube.reset_mock()
        self.send_tg.reset_mock()
        self.publish_vk.reset_mock()
        self.publish_vk.side_effect = None
        heavy = self._heavy_mocks()
        rc, out, err = self._run_main(run_id="run1")
        self.assertEqual(rc, 0, out + err)
        for m in heavy.values():
            m.assert_not_called()
        self.upload_youtube.assert_not_called()
        self.send_tg.assert_not_called()
        self.publish_vk.assert_called_once_with(
            os.path.join(rd, "short_ru.mp4"), "RU title", "RU desc")
        self.assertIn("[skip] YouTube", out)
        self.assertIn("[skip] Telegram", out)
        s = self._summary()
        self.assertEqual(s["run_id"], "run1")
        self.assertEqual(s["stage"], "publish")
        self.assertEqual(s["status"], "ok")
        plats = self._platforms(s)
        self.assertEqual(plats["vk"]["status"], "ok")

        # 3) третий запуск: всё уже опубликовано → ничего не публикуем
        self.publish_vk.reset_mock()
        rc, out, err = self._run_main(run_id="run1")
        self.assertEqual(rc, 0, out + err)
        self.publish_vk.assert_not_called()
        self.upload_youtube.assert_not_called()
        self.send_tg.assert_not_called()
        s = self._summary()
        self.assertEqual(s["status"], "ok")
        plats = self._platforms(s)
        self.assertEqual(plats["youtube"]["status"], "ok")
        self.assertEqual(plats["telegram"]["status"], "ok")
        self.assertEqual(plats["vk"]["status"], "ok")


if __name__ == "__main__":
    unittest.main()
