# -*- coding: utf-8 -*-
"""Тесты отдельного блока HF ZeroGPU Space для картинок (gs_hf_image)."""
import base64
import io
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tests._stubs import install_moviepy_stub  # noqa: E402
install_moviepy_stub()

from shorts_bot.media import gs_api  # noqa: E402
from shorts_bot.hf import gs_hf_image as hi  # noqa: E402


def _png_bytes(w=64, h=64, color=(10, 20, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


def _jpg_bytes(w=64, h=64, color=(10, 20, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG")
    return buf.getvalue()


class _ImgResp:
    def __init__(self, data):
        self._data = data
        self._sent = False

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n=-1):
        if self._sent:
            return b""
        self._sent = True
        return self._data


class TestEnv(unittest.TestCase):
    def test_disabled_by_default(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("USE_HF_IMAGE", None)
            self.assertFalse(hi.hf_image_enabled())
            with self.assertRaises(hi.HFImageSkipped):
                hi.generate("кот")

    def test_enabled_values(self):
        for v in ("on", "ON", "1", "true", "yes"):
            with mock.patch.dict(os.environ, {"USE_HF_IMAGE": v}):
                self.assertTrue(hi.hf_image_enabled(), v)
        for v in ("off", "0", "false", "no", ""):
            with mock.patch.dict(os.environ, {"USE_HF_IMAGE": v}):
                self.assertFalse(hi.hf_image_enabled(), v)


class TestSpaces(unittest.TestCase):
    def test_default(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HF_IMAGE_SPACE", None)
            self.assertEqual(hi._spaces_list(),
                             ["black-forest-labs/FLUX.1-schnell"])

    def test_list_and_invalid_items(self):
        env = {"HF_IMAGE_SPACE": "owner/name, bad item ,Second/Other-Space"}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(hi._spaces_list(),
                             ["owner/name", "Second/Other-Space"])

    def test_off_values(self):
        for v in ("off", "none", "0", "false", "no", ""):
            with mock.patch.dict(os.environ, {"HF_IMAGE_SPACE": v}):
                self.assertEqual(hi._spaces_list(), [], v)

    def test_only_invalid_raises(self):
        with mock.patch.dict(os.environ, {"HF_IMAGE_SPACE": "bad, a/b/c"}):
            with self.assertRaises(hi.HFImageSkipped):
                hi._spaces_list()


class TestSecurity(unittest.TestCase):
    def test_download_url_allowlist(self):
        self.assertTrue(hi._is_allowed_download_url(
            "https://black-forest-labs-flux-1-schnell.hf.space/x.png"))
        self.assertTrue(hi._is_allowed_download_url(
            "https://huggingface.co/x/img.png"))
        self.assertFalse(hi._is_allowed_download_url("http://x.hf.space/a.png"))
        self.assertFalse(hi._is_allowed_download_url(
            "https://x.hf.space.evil.com/a.png"))
        self.assertFalse(hi._is_allowed_download_url("file:///etc/passwd"))

    def test_token_only_sent_to_trusted_space_host(self):
        png = _png_bytes()
        trusted = hi._trusted_download_hosts(["owner/name"])
        seen = []

        class _Opener:
            def open(self, req, timeout=0):
                seen.append(req.get_header("Authorization"))
                return _ImgResp(png)

        opener = _Opener()
        with mock.patch.object(hi, "_SAFE_OPENER", opener):
            hi._download_image_bytes(
                "https://owner-name.hf.space/a.png", "SECRET", trusted)
            hi._download_image_bytes(
                "https://huggingface.co/a.png", "SECRET", trusted)
        self.assertEqual(seen[0], "Bearer SECRET")
        self.assertIsNone(seen[1])

    def test_ref_rejects_foreign_host_and_local_path(self):
        png = _png_bytes()
        trusted = hi._trusted_download_hosts(["owner/name"])
        with self.assertRaises(RuntimeError):
            hi._image_ref_to_bytes(
                "https://evil.example/a.png", "https://owner-name.hf.space",
                "SECRET", trusted)
        with self.assertRaises(RuntimeError):
            hi._image_ref_to_bytes(
                "/tmp/gradio/abc/image.png", "https://owner-name.hf.space",
                "SECRET", trusted)
        with mock.patch.object(hi, "_download_image_bytes",
                               return_value=png) as dl:
            out = hi._image_ref_to_bytes(
                {"path": "/tmp/gradio/abc/image.png",
                 "url": "https://owner-name.hf.space/gradio_api/file=/tmp/gradio/abc/image.png"},
                "https://owner-name.hf.space", "SECRET", trusted)
        self.assertEqual(out, png)
        dl.assert_called_once()


class TestPayload(unittest.TestCase):
    _NAMED = {"/infer": {"parameters": [
        {"parameter_name": "prompt", "parameter_default": None},
        {"parameter_name": "seed", "parameter_default": 0},
        {"parameter_name": "randomize_seed", "parameter_default": True},
        {"parameter_name": "width", "parameter_default": 1024},
        {"parameter_name": "height", "parameter_default": 1024},
        {"parameter_name": "num_inference_steps", "parameter_default": 4},
    ]}}

    def _payload(self, env=None, prompt="кот"):
        with mock.patch.dict(os.environ, env or {}, clear=True):
            ep = hi._choose_endpoint(self._NAMED)
            self.assertEqual(ep, "/infer")
            schema = hi._parse_schema(self._NAMED, ep)
            return hi._build_payload(schema, prompt)

    def test_default_payload_order(self):
        self.assertEqual(self._payload(),
                         ["кот", 0, True, 768, 1344, 4])

    def test_env_overrides_and_clamp(self):
        out = self._payload({
            "HF_IMG_W": "513", "HF_IMG_H": "1300",
            "HF_IMAGE_STEPS": "8", "HF_IMAGE_SEED": "42",
            "HF_IMAGE_RANDOMIZE_SEED": "off",
        })
        self.assertEqual(out[0], "кот")
        self.assertEqual(out[1], 42)
        self.assertFalse(out[2])
        self.assertEqual(out[3], 512)
        self.assertEqual(out[4], 1280)
        self.assertEqual(out[5], 8)

    def test_custom_endpoint_choice(self):
        named = {"/generate_video": {"parameters": [
            {"parameter_name": "prompt", "parameter_default": None}]},
            "/generate_image": {"parameters": [
                {"parameter_name": "prompt", "parameter_default": None}]}}
        self.assertEqual(hi._choose_endpoint(named), "/generate_image")

    def test_missing_prompt_raises(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(RuntimeError):
                hi._build_payload(
                    [{"name": "width", "default": 1024}], "кот")


class TestImageRefs(unittest.TestCase):
    def test_normalize_converts_jpeg_to_png(self):
        out = hi._normalize_image(_jpg_bytes())
        self.assertTrue(out.startswith(b"\x89PNG"))
        with Image.open(io.BytesIO(out)) as im:
            self.assertEqual(im.size, (64, 64))

    def test_normalize_rejects_garbage_and_small(self):
        with self.assertRaises(RuntimeError):
            hi._normalize_image(b"<html>not an image</html>")
        with self.assertRaises(RuntimeError):
            hi._normalize_image(_png_bytes(10, 10))

    def test_data_uri(self):
        raw = _jpg_bytes()
        uri = "data:image/jpeg;base64," + base64.b64encode(raw).decode()
        out = hi._decode_data_uri(uri)
        self.assertEqual(out, hi._normalize_image(raw))
        with self.assertRaises(RuntimeError):
            hi._decode_data_uri("data:image/png,notbase64")

    def test_extract_ref(self):
        self.assertEqual(hi._extract_image_ref(["ref", 7]), "ref")
        self.assertEqual(hi._extract_image_ref({"images": ["ref"]}), "ref")
        self.assertEqual(hi._extract_image_ref(
            {"path": "/tmp/gradio/a.png", "url": "https://x/a.png"})["path"],
            "/tmp/gradio/a.png")
        with self.assertRaises(RuntimeError):
            hi._extract_image_ref({"foo": "bar"})


class TestGenerate(unittest.TestCase):
    def setUp(self):
        hi.reset_hf_image_state()
        self.png = _png_bytes(64, 96)
        self.env = {
            "USE_HF_IMAGE": "on",
            "HF_IMAGE_SPACE": "owner/name",
            "HF_TOKEN": "SECRET",
            "HF_IMAGE_RETRY": "0",
            "HF_IMAGE_RETRY_DELAY": "0",
        }

    def tearDown(self):
        hi.reset_hf_image_state()

    def _client(self, generate):
        client = mock.MagicMock()
        client.generate = generate
        return client

    def test_disabled_does_not_create_client(self):
        env = dict(self.env, USE_HF_IMAGE="off")
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(hi, "HFImageClient") as cls:
            with self.assertRaises(hi.HFImageSkipped):
                hi.generate("кот")
        cls.assert_not_called()

    def test_missing_token_skipped(self):
        env = dict(self.env, HF_TOKEN="")
        with mock.patch.dict(os.environ, env, clear=False):
            with self.assertRaises(hi.HFImageSkipped):
                hi.generate("кот", token="")

    def test_success_and_close(self):
        client = self._client(mock.MagicMock(return_value=self.png))
        with mock.patch.dict(os.environ, self.env, clear=False), \
                mock.patch.object(hi, "HFImageClient", return_value=client) as cls:
            out = hi.generate("кот")
        self.assertEqual(out, self.png)
        cls.assert_called_once()
        self.assertEqual(cls.call_args.args, ("owner/name", "SECRET"))
        self.assertIn("deadline_ts", cls.call_args.kwargs)
        client.generate.assert_called_once()
        self.assertEqual(client.generate.call_args.args[0], "кот")
        self.assertIn("deadline_ts", client.generate.call_args.kwargs)
        client.close.assert_called_once()

    def test_retry_then_success(self):
        env = dict(self.env, HF_IMAGE_RETRY="1")
        gen = mock.MagicMock(side_effect=[RuntimeError("503"), self.png])
        client = self._client(gen)
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(hi, "HFImageClient", return_value=client):
            out = hi.generate("кот")
        self.assertEqual(out, self.png)
        self.assertEqual(gen.call_count, 2)

    def test_quota_exhausted_sticks(self):
        gen = mock.MagicMock(side_effect=hi.HFImageQuotaExhausted("quota"))
        client = self._client(gen)
        with mock.patch.dict(os.environ, self.env, clear=False), \
                mock.patch.object(hi, "HFImageClient", return_value=client) as cls:
            with self.assertRaises(hi.HFImageQuotaExhausted):
                hi.generate("кот")
            with self.assertRaises(hi.HFImageQuotaExhausted):
                hi.generate("пёс")
        self.assertEqual(cls.call_count, 1)
        self.assertEqual(gen.call_count, 1)

    def test_dead_space_after_streak(self):
        gen = mock.MagicMock(side_effect=RuntimeError("space down"))
        client = self._client(gen)
        with mock.patch.dict(os.environ, self.env, clear=False), \
                mock.patch.object(hi, "HFImageClient", return_value=client):
            for _ in range(2):
                with self.assertRaises(RuntimeError):
                    hi.generate("кот")
            with self.assertRaises(RuntimeError):
                hi.generate("кот")
        self.assertEqual(gen.call_count, 2)

    def test_falls_through_to_next_space(self):
        env = dict(self.env, HF_IMAGE_SPACE="bad-owner/broken,owner/good")
        bad = self._client(mock.MagicMock(side_effect=RuntimeError("down")))
        good = self._client(mock.MagicMock(return_value=self.png))

        def make(space, token, deadline_ts=None):
            return bad if space == "bad-owner/broken" else good

        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(hi, "HFImageClient", side_effect=make):
            out = hi.generate("кот")
        self.assertEqual(out, self.png)
        self.assertEqual(bad.generate.call_count, 1)
        self.assertEqual(good.generate.call_count, 1)


class TestFluxSafeIntegration(unittest.TestCase):
    def test_space_primary_when_enabled(self):
        space_png = _png_bytes(64, 96)
        with mock.patch.object(gs_api, "hf_image_enabled", return_value=True), \
                mock.patch.object(gs_api, "HF_TOKEN", "hf_test_secret"), \
                mock.patch.object(gs_api, "_translate_prompt_en",
                                  return_value="english prompt") as translate, \
                mock.patch.object(gs_api, "_hf_space_image",
                                  return_value=space_png) as space, \
                mock.patch.object(gs_api, "_hf_image") as hf, \
                mock.patch.object(gs_api, "_yandex_flux") as ya:
            out = gs_api._flux_safe("кот", "master", "style", label="обложка")
        self.assertEqual(out, space_png)
        space.assert_called_once()
        self.assertEqual(space.call_args.args[0], "english prompt")
        translate.assert_called_once()
        self.assertIn("кот", translate.call_args.args[0])
        hf.assert_not_called()
        ya.assert_not_called()

    def test_translation_failure_skips_space_and_uses_standard_path(self):
        with mock.patch.object(gs_api, "hf_image_enabled", return_value=True), \
                mock.patch.object(gs_api, "HF_TOKEN", "hf_test_secret"), \
                mock.patch.object(gs_api, "_translate_prompt_en",
                                  return_value=""), \
                mock.patch.object(gs_api, "_hf_space_image") as space, \
                mock.patch.object(gs_api, "GEN_BACKEND", "yandex"), \
                mock.patch.object(gs_api, "_yandex_flux",
                                  return_value=b"art") as ya:
            out = gs_api._flux_safe("кот", label="кадр 1")
        self.assertEqual(out, b"art")
        space.assert_not_called()
        ya.assert_called_once()

    def test_translation_not_called_when_space_disabled(self):
        with mock.patch.object(gs_api, "hf_image_enabled", return_value=False), \
                mock.patch.object(gs_api, "_translate_prompt_en") as translate, \
                mock.patch.object(gs_api, "GEN_BACKEND", "yandex"), \
                mock.patch.object(gs_api, "_yandex_flux",
                                  return_value=b"art"):
            out = gs_api._flux_safe("кот")
        self.assertEqual(out, b"art")
        translate.assert_not_called()

    def test_translation_uses_original_prompt_not_art_sanitized(self):
        with mock.patch.object(gs_api, "hf_image_enabled", return_value=True), \
                mock.patch.object(gs_api, "HF_TOKEN", "hf_test_secret"), \
                mock.patch.object(gs_api, "_translate_prompt_en",
                                  return_value="english prompt") as translate, \
                mock.patch.object(gs_api, "_hf_space_image",
                                  return_value=b"img"):
            out = gs_api._flux_safe(
                "ученик в классе", "учитель в школе", "стиль", label="кадр 1")
        self.assertEqual(out, b"img")
        sent = translate.call_args.args[0]
        self.assertIn("классе", sent)
        self.assertIn("школе", sent)
        self.assertNotIn("комнате", sent)
        self.assertNotIn("здании", sent)

    def test_translate_prompt_en_returns_clean_english(self):
        with mock.patch.object(
            gs_api, "gpt",
            return_value='Translation: "A cat in a sunny room, 3D cartoon style"\n',
        ) as gpt_mock:
            out = gs_api._translate_prompt_en("кот в комнате, 3D-мультяшный стиль")
        self.assertEqual(out, "A cat in a sunny room, 3D cartoon style")
        args, kwargs = gpt_mock.call_args
        self.assertIn("FLUX.1", args[0])
        self.assertIn("кот в комнате", args[1])
        self.assertEqual(kwargs["temperature"], 0.1)

    def test_translate_prompt_en_rejects_russian_or_empty(self):
        with mock.patch.object(gs_api, "gpt", return_value="Кот в комнате"):
            self.assertEqual(gs_api._translate_prompt_en("кот"), "")
        with mock.patch.object(gs_api, "gpt", return_value="  "):
            self.assertEqual(gs_api._translate_prompt_en("кот"), "")

    def test_translate_prompt_en_handles_gpt_error(self):
        with mock.patch.object(gs_api, "gpt", side_effect=RuntimeError("down")):
            self.assertEqual(gs_api._translate_prompt_en("кот"), "")

    def test_space_failure_falls_back_to_existing_flow(self):
        with mock.patch.object(gs_api, "hf_image_enabled", return_value=True), \
                mock.patch.object(gs_api, "HF_TOKEN", "hf_test_secret"), \
                mock.patch.object(gs_api, "_translate_prompt_en",
                                  return_value="english prompt"), \
                mock.patch.object(gs_api, "_hf_space_image",
                                  side_effect=RuntimeError("timeout")), \
                mock.patch.object(gs_api, "GEN_BACKEND", "hf"), \
                mock.patch.object(gs_api, "_hf_image",
                                  return_value=b"fallback") as hf:
            out = gs_api._flux_safe("кот", label="кадр 1")
        self.assertEqual(out, b"fallback")
        hf.assert_called_once()

    def test_space_skipped_falls_back_to_existing_flow(self):
        with mock.patch.object(gs_api, "hf_image_enabled", return_value=True), \
                mock.patch.object(gs_api, "HF_TOKEN", "hf_test_secret"), \
                mock.patch.object(gs_api, "_translate_prompt_en",
                                  return_value="english prompt"), \
                mock.patch.object(gs_api, "_hf_space_image",
                                  side_effect=hi.HFImageSkipped("no token")), \
                mock.patch.object(gs_api, "GEN_BACKEND", "hf"), \
                mock.patch.object(gs_api, "_hf_image",
                                  return_value=b"fallback") as hf:
            out = gs_api._flux_safe("кот")
        self.assertEqual(out, b"fallback")
        hf.assert_called_once()

    def test_cover_make_thumbnail_uses_space(self):
        from shorts_bot.media import gs_thumbnail
        png = _png_bytes(768, 1344)
        fake_im = Image.new("RGB", (768, 1344), (10, 20, 30))
        fake_cm = mock.MagicMock()
        fake_cm.__enter__.return_value = fake_im
        tmp = str(_ROOT / "tests")
        # Без записи на диск: проверяем только, что обложка идёт через Space.
        with mock.patch("builtins.open", mock.mock_open()), \
                mock.patch.object(gs_thumbnail.Image, "open",
                                  return_value=fake_cm), \
                mock.patch.object(gs_thumbnail.Image.Image, "save"), \
                mock.patch.object(gs_thumbnail.os.path, "getsize",
                                  return_value=1024), \
                mock.patch.object(gs_api, "hf_image_enabled", return_value=True), \
                mock.patch.object(gs_api, "HF_TOKEN", "hf_test_secret"), \
                mock.patch.object(gs_api, "_translate_prompt_en",
                                  return_value="english prompt"), \
                mock.patch.object(gs_api, "_hf_space_image",
                                  return_value=png) as space, \
                mock.patch.object(gs_thumbnail, "THUMB_ON", True), \
                mock.patch.object(gs_thumbnail, "THUMB_TEXT", False):
            path = gs_thumbnail.make_thumbnail(
                "тема", "герой", "master", "style", tmp,
                fallback_image=None)
        self.assertEqual(path, os.path.join(tmp, "thumb_base.jpg"))
        space.assert_called_once()
        self.assertEqual(space.call_args.args[0], "english prompt")


class _FakeHttpResponse:
    def __init__(self, json_data=None, text="", status_code=200):
        self._json = json_data
        self.text = text
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        if isinstance(self._json, Exception):
            raise self._json
        return self._json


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


class _FakeHTTP:
    def __init__(self, info, lines):
        self.info = info
        self.lines = lines
        self.posts = []

    def get(self, url):
        return _FakeHttpResponse(self.info)

    def post(self, url, json=None, timeout=None):
        self.posts.append((url, json))
        return _FakeHttpResponse({"event_id": "ev1"})

    def stream(self, method, url, timeout=None):
        self.stream_url = url
        return _FakeStream(self.lines)

    def close(self):
        return None


class TestClientSSE(unittest.TestCase):
    _INFO = {"named_endpoints": {"/infer": {"parameters": [
        {"parameter_name": "prompt", "parameter_default": None},
        {"parameter_name": "seed", "parameter_default": 0},
        {"parameter_name": "randomize_seed", "parameter_default": True},
        {"parameter_name": "width", "parameter_default": 1024},
        {"parameter_name": "height", "parameter_default": 1024},
        {"parameter_name": "num_inference_steps", "parameter_default": 4},
    ]}}}

    def _run(self, lines):
        import time
        png = _png_bytes(64, 96)
        fake = _FakeHTTP(self._INFO, lines)
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(hi.httpx, "Client", return_value=fake), \
                mock.patch.object(hi, "_download_image_bytes",
                                  return_value=png) as dl:
            client = hi.HFImageClient("owner/name", "SECRET")
            out = client.generate("кот", deadline_ts=time.time() + 10)
        return out, png, fake, dl

    def test_complete_webp_url_from_space(self):
        import json
        ref = {"path": "/tmp/gradio/a/image.webp",
               "url": "https://owner-name.hf.space/gradio_api/file=/tmp/gradio/a/image.webp"}
        lines = [
            "event: generating", "data: null", "",
            "event: generating", "data: " + json.dumps({"progress": 0.5}), "",
            "event: complete",
            "data: " + json.dumps([ref, 123]),
            "",
        ]
        out, png, fake, dl = self._run(lines)
        self.assertEqual(out, png)
        self.assertEqual(len(fake.posts), 1)
        url, body = fake.posts[0]
        self.assertTrue(url.endswith("/gradio_api/call/infer"))
        self.assertEqual(len(body["data"]), 6)
        self.assertEqual(body["data"][0], "кот")
        self.assertEqual(fake.stream_url,
                         "https://owner-name.hf.space/gradio_api/call/infer/ev1")
        args = dl.call_args.args
        self.assertEqual(args[0], ref["url"])
        self.assertEqual(args[2], {"owner-name.hf.space"})

    def test_quota_error_event_raises(self):
        lines = [
            "event: error",
            'data: {"error": "You have exceeded your GPU quota"}',
            "",
        ]
        with self.assertRaises(hi.HFImageQuotaExhausted):
            self._run(lines)


class TestWorkflowSchedule(unittest.TestCase):
    def test_six_runs_and_image_block_disabled(self):
        yml = (_ROOT / ".github" / "workflows" / "shorts.yml").read_text(
            encoding="utf-8")
        crons = re.findall(r'-\s*cron:\s*"([^"]+)"', yml)
        self.assertEqual(crons, [
            "1 6 * * *", "1 9 * * *", "1 12 * * *", "1 15 * * *",
            "1 17 * * *", "1 18 * * *",
        ])
        self.assertIn("USE_HF_IMAGE: ${{ vars.USE_HF_IMAGE || 'off' }}", yml)
        self.assertIn("EN_YOUTUBE: ${{ vars.EN_YOUTUBE || 'off' }}", yml)
        self.assertIn("YT_MADE_FOR_KIDS: ${{ vars.YT_MADE_FOR_KIDS || 'off' }}", yml)
        self.assertIn("HF_IMAGE_SPACE: ${{ vars.HF_IMAGE_SPACE || "
                      "'black-forest-labs/FLUX.1-schnell' }}", yml)
        self.assertIn("python -m shorts_bot.hf.gs_hf_image --self-test", yml)

    def test_env_example_disabled_by_default(self):
        env = (_ROOT / ".env.example").read_text(encoding="utf-8")
        self.assertIn("USE_HF_IMAGE=off", env)
        self.assertIn("EN_YOUTUBE=off", env)
        self.assertIn("YT_MADE_FOR_KIDS=off", env)
        self.assertIn("HF_IMAGE_SPACE=black-forest-labs/FLUX.1-schnell", env)


if __name__ == "__main__":
    unittest.main()
