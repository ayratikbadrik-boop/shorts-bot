# -*- coding: utf-8 -*-
"""Тесты устойчивости HF (блок 2, п.3): M1–M4, общий GradioTransport,
общий переводчик RU→EN, SSE complete-событие (R1). Без сети."""
import io
import os
import sys
import time
import types
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tests._stubs import install_moviepy_stub  # noqa: E402
install_moviepy_stub()

from shorts_bot.media import gs_api  # noqa: E402
from shorts_bot.hf import gs_hf_animate  # noqa: E402
from shorts_bot.hf import gs_hf_image as hi  # noqa: E402
from shorts_bot.infra import gs_http  # noqa: E402
from shorts_bot.content import gs_llm  # noqa: E402


def _resp(payload):
    r = mock.Mock()
    r.status_code = 200
    r.text = ""
    r.json.return_value = payload
    r.raise_for_status.return_value = None
    return r


class _FakeStream:
    def __init__(self, lines):
        self._lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def raise_for_status(self):
        return None

    def iter_lines(self):
        yield from self._lines


class _FakeClient:
    def __init__(self, info=None, lines=None):
        self.info = info or {"named_endpoints": {}}
        self.lines = lines or []
        self.gets = []
        self.posts = []
        self.streams = []

    def get(self, url, timeout=None):
        self.gets.append((url, timeout))
        return _resp(self.info)

    def post(self, url, json=None, timeout=None):
        self.posts.append((url, json, timeout))
        return _resp({"event_id": "ev1"})

    def stream(self, method, url, timeout=None):
        self.streams.append((method, url, timeout))
        return _FakeStream(self.lines)

    def close(self):
        return None


class TestGradioTransport(unittest.TestCase):
    def test_fetch_info_past_deadline_no_request(self):
        fake = _FakeClient()
        with mock.patch.object(gs_http.httpx, "Client", return_value=fake):
            tr = gs_http.GradioTransport("owner/name", "tok",
                                         deadline_ts=1.0)
            with self.assertRaises(RuntimeError) as cm:
                tr.fetch_info()
        self.assertIn("дедлайн", str(cm.exception))
        self.assertEqual(fake.gets, [])

    def test_fetch_info_with_deadline_caps_timeout(self):
        fake = _FakeClient(info={"named_endpoints": {"/x": {}}})
        with mock.patch.object(gs_http.httpx, "Client", return_value=fake):
            tr = gs_http.GradioTransport("owner/name", "tok")
            info = tr.fetch_info(time.time() + 30)
        self.assertEqual(info, {"named_endpoints": {"/x": {}}})
        self.assertEqual(len(fake.gets), 1)
        self.assertIsNotNone(fake.gets[0][1])

    def test_fetch_info_no_deadline_calls_get_without_timeout(self):
        fake = _FakeClient(info={"named_endpoints": {}})
        with mock.patch.object(gs_http.httpx, "Client", return_value=fake):
            tr = gs_http.GradioTransport("owner/name", "tok")
            tr.fetch_info()
        self.assertEqual(fake.gets, [(tr.base_url + "/gradio_api/info", None)])

    def test_stream_events_past_deadline_raises(self):
        with mock.patch.object(gs_http.httpx, "Client", return_value=_FakeClient()):
            tr = gs_http.GradioTransport("owner/name", "tok")
            with self.assertRaises(RuntimeError):
                list(tr.stream_events("https://x/1", time.time() - 1))

    def test_stream_events_parses_event_and_data(self):
        lines = ["event: generating", "", "data: null", "",
                 "event: complete", "id: 1",
                 "data: [\"u\", 1]", ""]
        fake = _FakeClient(lines=lines)
        with mock.patch.object(gs_http.httpx, "Client", return_value=fake):
            tr = gs_http.GradioTransport("owner/name", "tok")
            ev = list(tr.stream_events("https://x/1", time.time() + 60))
        self.assertIn(("generating", "null"), ev)
        self.assertIn(("complete", "[\"u\", 1]"), ev)

    def test_stream_events_deadline_exceeded_mid_stream(self):
        clock = [1000.0]
        lines = ["event: a", "data: 1", "", "data: 2"]

        class Fake2(_FakeClient):
            def stream(self, method, url, timeout=None):
                class S(_FakeStream):
                    def iter_lines(self):
                        for ln in self._lines:
                            clock[0] += 100.0
                            yield ln
                return S(lines)

        fake = Fake2()
        fake_time = types.SimpleNamespace(time=lambda: clock[0])
        with mock.patch.object(gs_http.httpx, "Client", return_value=fake), \
                mock.patch.object(gs_http, "time", fake_time):
            tr = gs_http.GradioTransport("owner/name", "tok")
            with self.assertRaises(RuntimeError) as cm:
                list(tr.stream_events("https://x/1", 1050.0))
        self.assertIn("дедлайн", str(cm.exception))

    def test_space_base_url(self):
        self.assertEqual(gs_http.space_base_url("owner/name"),
                         "https://owner-name.hf.space")


class TestImageClientInitDeadline(unittest.TestCase):
    def test_init_past_deadline_no_get(self):
        fake = _FakeClient()
        with mock.patch.object(gs_http.httpx, "Client", return_value=fake):
            with self.assertRaises(RuntimeError) as cm:
                hi.HFImageClient("owner/name", "tok", deadline_ts=1.0)
        self.assertIn("дедлайн", str(cm.exception))
        self.assertEqual(fake.gets, [])

    def test_generate_passes_deadline_to_constructor(self):
        hi.reset_hf_image_state()
        env = {"USE_HF_IMAGE": "on", "HF_IMAGE_SPACE": "owner/name",
               "HF_TOKEN": "SECRET", "HF_IMAGE_RETRY": "0"}
        client = mock.MagicMock()
        client.generate.return_value = b"\x89PNG\r\n\x1a\n" + b"0" * 60
        try:
            with mock.patch.dict(os.environ, env, clear=False), \
                    mock.patch.object(hi, "HFImageClient",
                                      return_value=client) as cls:
                hi.generate("кот", deadline_ts=time.time() + 30)
            self.assertIn("deadline_ts", cls.call_args.kwargs)
            self.assertLessEqual(cls.call_args.kwargs["deadline_ts"],
                                 time.time() + 30.5)
        finally:
            hi.reset_hf_image_state()


class TestInitFailStreak(unittest.TestCase):
    def setUp(self):
        hi.reset_hf_image_state()
        self.env = {"USE_HF_IMAGE": "on", "HF_IMAGE_SPACE": "owner/name",
                    "HF_TOKEN": "SECRET", "HF_IMAGE_RETRY": "0",
                    "HF_IMAGE_RETRY_DELAY": "0"}

    def tearDown(self):
        hi.reset_hf_image_state()

    def test_one_init_failure_does_not_kill_space(self):
        client = mock.MagicMock()
        client.generate.return_value = b"\x89PNG\r\n\x1a\n" + b"0" * 60
        with mock.patch.dict(os.environ, self.env, clear=False), \
                mock.patch.object(hi, "HFImageClient",
                                  side_effect=[RuntimeError("boom"), client]) as cls:
            with self.assertRaises(RuntimeError):
                hi.generate("кот")
            self.assertNotIn("owner/name", hi._dead_spaces)
            out = hi.generate("кот")
        self.assertTrue(out.startswith(b"\x89PNG"))
        self.assertEqual(cls.call_count, 2)

    def test_two_init_failures_mark_space_dead(self):
        with mock.patch.dict(os.environ, self.env, clear=False), \
                mock.patch.object(hi, "HFImageClient",
                                  side_effect=RuntimeError("boom")) as cls:
            for _ in range(2):
                with self.assertRaises(RuntimeError):
                    hi.generate("кот")
            self.assertIn("owner/name", hi._dead_spaces)
            with self.assertRaises(RuntimeError):
                hi.generate("кот")
        self.assertEqual(cls.call_count, 2)


class TestPrecheckBeforeTranslate(unittest.TestCase):
    def tearDown(self):
        hi.reset_hf_image_state()

    def _run_flux(self, token, extra_env=None):
        import contextlib
        env = {"HF_IMAGE_SPACE": "owner/name"}
        env.update(extra_env or {})
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(gs_api, "hf_image_enabled", return_value=True), \
                mock.patch.object(gs_api, "HF_TOKEN", token), \
                mock.patch.object(gs_api, "GEN_BACKEND", "yandex"), \
                mock.patch.object(gs_api, "_translate_prompt_en") as tr, \
                mock.patch.object(gs_api, "_hf_space_image") as space, \
                mock.patch.object(gs_api, "_hf_image") as hf, \
                mock.patch.object(gs_api, "_yandex_flux",
                                  return_value=b"art") as ya, \
                contextlib.redirect_stdout(io.StringIO()):
            out = gs_api._flux_safe("кот", deadline_ts=time.time() + 100)
        return out, tr, space, hf, ya

    def test_no_token_skips_translation(self):
        out, tr, space, hf, ya = self._run_flux("")
        self.assertEqual(out, b"art")
        tr.assert_not_called()
        space.assert_not_called()

    def test_quota_exhausted_skips_translation(self):
        hi._quota_exhausted = True
        out, tr, space, hf, ya = self._run_flux("SECRET")
        tr.assert_not_called()
        space.assert_not_called()

    def test_all_spaces_dead_skips_translation(self):
        hi._dead_spaces.add("owner/name")
        out, tr, space, hf, ya = self._run_flux("SECRET")
        tr.assert_not_called()
        space.assert_not_called()

    def test_skip_reason_variants(self):
        self.assertIn("HF_TOKEN", hi.hf_space_skip_reason(""))
        self.assertEqual(hi.hf_space_skip_reason("SECRET"), "")
        hi._quota_exhausted = True
        self.assertIn("квота", hi.hf_space_skip_reason("SECRET"))


class TestSharedTranslator(unittest.TestCase):
    def test_image_translation_args_and_cleanup(self):
        gpt = mock.Mock(return_value='Translation: "A cat in a sunny room"\n')
        out = gs_llm.translate_prompt_en("кот в комнате", kind="image",
                                         deadline_ts=1234.0, gpt_func=gpt)
        self.assertEqual(out, "A cat in a sunny room")
        system, user = gpt.call_args.args
        self.assertIn("FLUX.1", system)
        self.assertIn("кот в комнате", user)
        self.assertEqual(gpt.call_args.kwargs["max_tokens"], 600)
        self.assertEqual(gpt.call_args.kwargs["temperature"], 0.1)
        self.assertEqual(gpt.call_args.kwargs["deadline_ts"], 1234.0)

    def test_video_translation_args(self):
        gpt = mock.Mock(return_value="A cat walks in a sunny room")
        out = gs_llm.translate_prompt_en("кот идёт", kind="video",
                                         gpt_func=gpt)
        self.assertEqual(out, "A cat walks in a sunny room")
        system, user = gpt.call_args.args
        self.assertIn("video", system.lower())
        self.assertIn("кот идёт", user)
        self.assertEqual(gpt.call_args.kwargs["max_tokens"], 300)
        self.assertEqual(gpt.call_args.kwargs["temperature"], 0.2)
        self.assertNotIn("deadline_ts", gpt.call_args.kwargs)

    def test_translation_error_returns_empty(self):
        gpt = mock.Mock(side_effect=RuntimeError("boom"))
        with mock.patch("sys.stdout", new=io.StringIO()):
            out = gs_llm.translate_prompt_en("кот", gpt_func=gpt)
        self.assertEqual(out, "")

    def test_clean_en_prompt_rejects_russian_and_short(self):
        self.assertEqual(gs_llm.clean_en_prompt("Кот в комнате"), "")
        self.assertEqual(gs_llm.clean_en_prompt("cat"), "")
        self.assertEqual(gs_llm.clean_en_prompt("  "), "")
        self.assertEqual(gs_llm.clean_en_prompt("A cat in a sunny room"),
                         "A cat in a sunny room")

    def test_clean_en_prompt_strips_intro_and_meta(self):
        cases = [
            ("Sure, here is the translation: A cat runs in the park.",
             "A cat runs in the park."),
            ("A cat runs in the park. Translation note: blah",
             "A cat runs in the park."),
            ("Here is the translation of the prompt: A cat runs.",
             "A cat runs."),
            ("This is the English prompt: A cat runs quickly.",
             "A cat runs quickly."),
            ("Okay, translation: A cat runs in the park.",
             "A cat runs in the park."),
            ("Certainly! English: A cat runs in the park.",
             "A cat runs in the park."),
        ]
        for raw, want in cases:
            self.assertEqual(gs_llm.clean_en_prompt(raw), want, raw)

    def test_translate_prompt_en_cleanup_via_gpt_mock(self):
        cases = [
            ("Sure, here is the translation: A cat runs in the park.",
             "A cat runs in the park."),
            ("A cat runs in the park. Translation note: blah",
             "A cat runs in the park."),
            ("Here is the translation of the prompt: A cat runs.",
             "A cat runs."),
            ('Translation: "A cat runs in the park."',
             "A cat runs in the park."),
            ("Кот в комнате", ""),
        ]
        for raw, want in cases:
            gpt = mock.Mock(return_value=raw)
            with mock.patch("sys.stdout", new=io.StringIO()):
                out = gs_llm.translate_prompt_en("кот", gpt_func=gpt)
            self.assertEqual(out, want, raw)

    def test_api_wrapper_uses_shared_translator(self):
        with mock.patch.object(gs_api, "gpt",
                               return_value="A cat in a sunny room") as g:
            out = gs_api._translate_prompt_en("кот в комнате")
        self.assertEqual(out, "A cat in a sunny room")
        self.assertEqual(g.call_count, 1)

    def test_animate_en_prompt_delegates_and_caches(self):
        gs_hf_animate._PROMPT_EN_CACHE.clear()
        try:
            with mock.patch.object(gs_hf_animate, "translate_prompt_en",
                                   return_value="A cat dances") as tr, \
                    mock.patch.object(gs_hf_animate, "gpt", mock.Mock()):
                a = gs_hf_animate._en_prompt("кот танцует")
                b = gs_hf_animate._en_prompt("кот танцует")
            self.assertEqual(tr.call_count, 1)
            self.assertIn(gs_hf_animate._MOTION_TAIL, a)
            self.assertEqual(a, b)
        finally:
            gs_hf_animate._PROMPT_EN_CACHE.clear()


class _FakeTransport:
    def __init__(self, events):
        self.events = events

    def submit(self, endpoint, data, deadline_ts=None):
        return _resp({"event_id": "ev1"})

    def stream_events(self, url, deadline_ts, read_timeout=None):
        yield from self.events


class TestAnimateSSEComplete(unittest.TestCase):
    def _client(self, events):
        c = object.__new__(gs_hf_animate.GradioHttpClient)
        c.base_url = "https://owner-space.hf.space"
        c.token = "tok"
        c.timeout = 120.0
        c.endpoint = "/generate"
        c._schema = []
        c.transport = _FakeTransport(events)
        return c

    def test_generating_list_event_does_not_return_early(self):
        events = [("generating", "[1, 2]"),
                  ("complete", '["video.mp4", "prompt"]')]
        c = self._client(events)
        out = c.call_generate(time.time() + 60)
        self.assertEqual(out, "video.mp4")

    def test_only_generating_events_raises(self):
        events = [("generating", "[1, 2]"), ("heartbeat", "[3]")]
        c = self._client(events)
        with self.assertRaises(RuntimeError) as cm:
            c.call_generate(time.time() + 60)
        self.assertIn("без результата", str(cm.exception))

    def test_error_event_raises_quota(self):
        events = [("error", '{"error": "You have exceeded your GPU quota"}')]
        c = self._client(events)
        with self.assertRaises(gs_hf_animate.HFQuotaExhausted):
            c.call_generate(time.time() + 60)


class TestDownloadDeadlineRetry(unittest.TestCase):
    URL = "https://demo.hf.space/video.mp4"

    def _run_download(self, deadline_ts, dst):
        with mock.patch.object(gs_hf_animate, "_is_allowed_download_url",
                               return_value=True), \
                mock.patch.object(gs_hf_animate, "_trusted_download_hosts",
                                  return_value=set()), \
                mock.patch.object(gs_hf_animate._SAFE_OPENER, "open",
                                  side_effect=OSError("boom")), \
                mock.patch.object(gs_hf_animate.time, "sleep") as sl:
            out = gs_hf_animate._download_video(
                self.URL, dst, "tok", retries=2, deadline_ts=deadline_ts)
        return out, sl

    def test_no_sleep_when_deadline_within_retry_delay(self):
        out, sl = self._run_download(time.time() + 1.0,
                                      os.path.join(_ROOT, "_tmp_dl.mp4"))
        self.assertIsNone(out)
        sl.assert_not_called()

    def test_save_video_ref_forwards_deadline(self):
        dst = os.path.join(_ROOT, "_tmp_dl2.mp4")
        with mock.patch.object(gs_hf_animate, "_is_allowed_download_url",
                               return_value=True), \
                mock.patch.object(gs_hf_animate, "_trusted_download_hosts",
                                  return_value=set()), \
                mock.patch.object(gs_hf_animate._SAFE_OPENER, "open",
                                  side_effect=OSError("boom")), \
                mock.patch.object(gs_hf_animate.time, "sleep") as sl:
            out = gs_hf_animate._save_video_ref(
                {"url": self.URL}, dst, "tok",
                deadline_ts=time.time() + 1.0)
        self.assertIsNone(out)
        sl.assert_not_called()

    def test_no_deadline_keeps_retry_sleep(self):
        out, sl = self._run_download(None, os.path.join(_ROOT, "_tmp_dl3.mp4"))
        self.assertIsNone(out)
        self.assertEqual(sl.call_count, 2)


class TestSpaceOrderAndPreference(unittest.TestCase):
    """Пункт 4 ROADMAP: детерминированный приоритет Space и память last_ok."""

    def setUp(self):
        hi.reset_hf_image_state()

    def tearDown(self):
        hi.reset_hf_image_state()

    def test_order_spaces_priority(self):
        from shorts_bot.hf.gs_hf_common import order_spaces
        spaces = ["owner/a", "", "owner/b", "owner/b", None, "owner/c"]
        self.assertEqual(order_spaces(spaces),
                         ["owner/a", "owner/b", "owner/c"])
        self.assertEqual(order_spaces(spaces, last_ok="owner/c"),
                         ["owner/c", "owner/a", "owner/b"])
        self.assertEqual(order_spaces(spaces, last_ok="owner/b",
                                      dead={"owner/c"}),
                         ["owner/b", "owner/a"])
        self.assertEqual(order_spaces(spaces, last_ok="owner/x",
                                      dead={"owner/a"}),
                         ["owner/b", "owner/c"])

    def test_image_prefers_last_successful_space(self):
        calls = []

        def make_client(space, tok, **kw):
            calls.append(space)
            c = mock.MagicMock()
            if space == "owner/a":
                c.generate.side_effect = RuntimeError("space a down")
            else:
                c.generate.return_value = b"PNGDATA"
            return c

        env = {"USE_HF_IMAGE": "on", "HF_IMAGE_SPACE": "owner/a,owner/b",
               "HF_TOKEN": "SECRET", "HF_IMAGE_RETRY": "0",
               "HF_IMAGE_RETRY_DELAY": "0"}
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(hi, "HFImageClient",
                                  side_effect=make_client):
            self.assertEqual(hi.generate("кот"), b"PNGDATA")
            self.assertEqual(hi.generate("кот"), b"PNGDATA")
        # 1-й вызов: a падает → b; 2-й вызов: сразу b (last_ok первым).
        self.assertEqual(calls, ["owner/a", "owner/b", "owner/b"])

    def test_animate_prefers_last_successful_space(self):
        import tempfile
        import shutil
        attempted = []

        def make_client(space, tok, **kw):
            c = mock.Mock()
            c.space = space
            return c

        def fake_retry(client, img_path, prompt, scene_deadline, token,
                       stop_event=None):
            attempted.append(client.space)
            if client.space == "owner/a":
                return None
            return {"url": "https://example.invalid/v.mp4"}

        def fake_save(ref, dst, token, deadline_ts=None):
            return dst

        env = {"HF_I2V_SPACE": "owner/a,owner/b", "HF_TOKEN": "SECRET",
               "HF_FORCE_REANIMATE": "on", "HF_ANIM_DEADLINE_SEC": "60"}
        td = tempfile.mkdtemp()
        try:
            img = os.path.join(td, "in.png")
            with open(img, "wb") as f:
                f.write(b"png")
            out_dir = os.path.join(td, "out")
            with mock.patch.dict(os.environ, env, clear=False), \
                    mock.patch.object(gs_hf_animate, "GradioHttpClient",
                                      side_effect=make_client), \
                    mock.patch.object(gs_hf_animate, "_scene_with_retry",
                                      side_effect=fake_retry), \
                    mock.patch.object(gs_hf_animate, "_save_video_ref",
                                      side_effect=fake_save):
                out = gs_hf_animate.hf_animate_scenes_batch(
                    [(img, "p1"), (img, "p2")], out_dir)
            self.assertEqual(len(out), 2)
            self.assertTrue(all(out))
            # сцена0: a падает → b; сцена1: b первым (last_ok).
            self.assertEqual(attempted, ["owner/a", "owner/b", "owner/b"])
        finally:
            shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
