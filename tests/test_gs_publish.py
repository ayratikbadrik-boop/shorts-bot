# -*- coding: utf-8 -*-
import contextlib
import os
import shutil
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch

import requests

from shorts_bot.publish import gs_publish


class FakeHttpError(Exception):
    def __init__(self, status, content="", error_details=None):
        self.status_code = status
        self.resp = {"status": status}
        self.content = (content or "").encode("utf-8")
        self.error_details = error_details or []
        super().__init__(
            "HttpError %s when requesting https://www.googleapis.com/upload/youtube/v3/videos "
            "returned \"%s\"" % (status, content or ""))


def _install_google(yt):
    google = types.ModuleType("google")
    google.__path__ = []
    oauth2 = types.ModuleType("google.oauth2")
    oauth2.__path__ = []
    creds_mod = types.ModuleType("google.oauth2.credentials")
    creds_mod.Credentials = MagicMock(name="Credentials")
    oauth2.credentials = creds_mod
    google.oauth2 = oauth2

    gac = types.ModuleType("googleapiclient")
    gac.__path__ = []
    discovery = types.ModuleType("googleapiclient.discovery")
    discovery.build = MagicMock(return_value=yt, name="build")
    errors = types.ModuleType("googleapiclient.errors")
    errors.HttpError = FakeHttpError
    http = types.ModuleType("googleapiclient.http")
    mfu = MagicMock(name="MediaFileUpload")
    http.MediaFileUpload = mfu
    gac.discovery = discovery
    gac.errors = errors
    gac.http = http

    mods = {
        "google": google,
        "google.oauth2": oauth2,
        "google.oauth2.credentials": creds_mod,
        "googleapiclient": gac,
        "googleapiclient.discovery": discovery,
        "googleapiclient.errors": errors,
        "googleapiclient.http": http,
    }
    return mods, discovery, mfu, creds_mod


class TestEnvInt(unittest.TestCase):
    def test_missing(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("T_PUB_INT", None)
            self.assertEqual(gs_publish._env_int("T_PUB_INT", 5), 5)

    def test_valid(self):
        with patch.dict(os.environ, {"T_PUB_INT": "24"}):
            self.assertEqual(gs_publish._env_int("T_PUB_INT", 5), 24)

    def test_quoted(self):
        with patch.dict(os.environ, {"T_PUB_INT": '"24"'}):
            self.assertEqual(gs_publish._env_int("T_PUB_INT", 5), 24)

    def test_invalid_falls_back(self):
        with patch.dict(os.environ, {"T_PUB_INT": "abc"}):
            self.assertEqual(gs_publish._env_int("T_PUB_INT", 5), 5)

class TestErrors(unittest.TestCase):
    def test_vk_api_error(self):
        e = gs_publish.VkApiError("wall.post", 5, "bad token")
        self.assertEqual(e.method, "wall.post")
        self.assertEqual(e.code, 5)
        self.assertIn("VK wall.post error 5", str(e))

    def test_ambiguous_and_skipped(self):
        self.assertTrue(issubclass(gs_publish.VkAmbiguous, RuntimeError))
        self.assertTrue(issubclass(gs_publish.PublishSkipped, RuntimeError))

class TestVkWebToken(unittest.TestCase):
    def test_returns_token(self):
        fake = MagicMock()
        fake.raise_for_status.return_value = None
        fake.json.return_value = {"access_token": "abc123"}
        fake.text = ""
        with patch("shorts_bot.publish.gs_publish.requests.post", return_value=fake):
            self.assertEqual(gs_publish._vk_web_token("tok"), "abc123")

    def test_no_token_returns_none(self):
        fake = MagicMock()
        fake.raise_for_status.return_value = None
        fake.json.side_effect = ValueError("not json")
        fake.text = ""
        with patch("shorts_bot.publish.gs_publish.requests.post", return_value=fake):
            self.assertIsNone(gs_publish._vk_web_token("tok"))


class TestUploadYoutube(unittest.TestCase):
    ENV = {
        "YT_REFRESH_TOKEN": "rt",
        "YT_CLIENT_ID": "cid",
        "YT_CLIENT_SECRET": "csec",
    }

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gs_yt_")
        self.video = os.path.join(self.tmp, "v.mp4")
        with open(self.video, "wb") as f:
            f.write(b"video-bytes")
        self.thumb_png = os.path.join(self.tmp, "t.png")
        with open(self.thumb_png, "wb") as f:
            f.write(b"png")
        self.thumb_jpg = os.path.join(self.tmp, "t.jpg")
        with open(self.thumb_jpg, "wb") as f:
            f.write(b"jpg")
        self.thumb_bmp = os.path.join(self.tmp, "t.bmp")
        with open(self.thumb_bmp, "wb") as f:
            f.write(b"bmp")
        self.yt = MagicMock(name="yt")
        self.insert_exec = self.yt.videos.return_value.insert.return_value.execute
        self.insert_exec.return_value = {"id": "vid1"}
        self.thumb_exec = self.yt.thumbnails.return_value.set.return_value.execute
        self.mods, self.discovery, self.mfu, self.creds_mod = _install_google(self.yt)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _call(self, env=None, title="Заголовок", desc="Описание", tags_str="",
              lang="ru", thumb_path=None, path=None):
        envd = self.ENV if env is None else env
        with patch.dict(sys.modules, self.mods), \
                patch.dict(os.environ, envd, clear=True):
            return gs_publish.upload_youtube(
                path or self.video, title, desc, tags_str=tags_str,
                lang=lang, thumb_path=thumb_path)

    def _insert_kwargs(self):
        ins = self.yt.videos.return_value.insert
        ins.assert_called_once()
        args, kw = ins.call_args
        return args, kw

    # --- ранние отказы ---
    def test_missing_file_skipped(self):
        with patch.dict(sys.modules, self.mods):
            with self.assertRaises(gs_publish.PublishSkipped):
                gs_publish.upload_youtube(
                    os.path.join(self.tmp, "nope.mp4"), "T", "D")

    def test_missing_credentials_skipped(self):
        for env in ({}, {"YT_REFRESH_TOKEN": "rt"},
                    {"YT_REFRESH_TOKEN": "rt", "YT_CLIENT_ID": "cid"},
                    {"YT_CLIENT_ID": "cid", "YT_CLIENT_SECRET": "csec"}):
            with self.subTest(env=env):
                with self.assertRaises(gs_publish.PublishSkipped):
                    self._call(env=env)
        self.discovery.build.assert_not_called()

    # --- тело запроса ---
    def test_insert_body_ru(self):
        title = "Я" * 120
        desc = "Д" * 5000
        res = self._call(title=title, desc=desc, lang="ru")
        self.assertIsNone(res)
        args, kw = self._insert_kwargs()
        self.assertEqual(kw["part"], "snippet,status")
        body = kw["body"]
        sn = body["snippet"]
        st = body["status"]
        self.assertEqual(sn["title"], title[:95])
        self.assertEqual(sn["description"], desc[:4900])
        self.assertEqual(sn["categoryId"], "27")
        self.assertEqual(sn["defaultLanguage"], "ru")
        self.assertEqual(sn["defaultAudioLanguage"], "ru")
        self.assertEqual(sn["tags"], ["детям", "познавательное", "факты", "для детей"])
        self.assertEqual(st["privacyStatus"], "public")
        self.assertEqual(st["selfDeclaredMadeForKids"], gs_publish.YT_MADE_FOR_KIDS)
        self.mfu.assert_any_call(self.video, chunksize=8 * 1024 * 1024, resumable=True)
        self.assertEqual(kw["media_body"], self.mfu.return_value)
        self.insert_exec.assert_called_once_with(num_retries=0)
        self.creds_mod.Credentials.assert_called_once_with(
            None, refresh_token="rt", client_id="cid", client_secret="csec",
            token_uri="https://oauth2.googleapis.com/token")
        self.discovery.build.assert_called_once_with(
            "youtube", "v3", credentials=self.creds_mod.Credentials.return_value)

    def test_insert_body_en(self):
        self._call(lang="en")
        _, kw = self._insert_kwargs()
        sn = kw["body"]["snippet"]
        self.assertEqual(sn["defaultLanguage"], "en")
        self.assertEqual(sn["defaultAudioLanguage"], "en")
        self.assertEqual(sn["tags"],
                         ["facts for kids", "kids learning", "education", "shorts"])

    def test_made_for_kids_flag_from_module(self):
        with patch.object(gs_publish, "YT_MADE_FOR_KIDS", True):
            self._call(lang="en")
        _, kw = self._insert_kwargs()
        self.assertTrue(kw["body"]["status"]["selfDeclaredMadeForKids"])

    def test_tags_dedup_lstrip_hash_lower(self):
        self._call(lang="en", tags_str="  #Факт1  факт1 ##TAG2 tag2 #New_tag #shorts ")
        _, kw = self._insert_kwargs()
        self.assertEqual(
            kw["body"]["snippet"]["tags"],
            ["facts for kids", "kids learning", "education", "shorts",
             "факт1", "tag2", "new_tag"])

    def test_tags_limit_500(self):
        tags_str = " ".join("t%02d" % i + "x" * 48 for i in range(12))
        self._call(lang="en", tags_str=tags_str)
        _, kw = self._insert_kwargs()
        tags = kw["body"]["snippet"]["tags"]
        self.assertEqual(tags[:4], ["facts for kids", "kids learning", "education", "shorts"])
        self.assertLessEqual(sum(len(t) + 1 for t in tags), 500)
        self.assertLess(len(tags), 16)

    # --- HttpError: квота ---
    def test_quota_reason_upload_limit_skipped(self):
        self.insert_exec.side_effect = FakeHttpError(
            403, "some error", error_details=[{"reason": "uploadLimitExceeded"}])
        with self.assertRaises(gs_publish.PublishSkipped):
            self._call()

    def test_quota_reason_quota_exceeded_skipped(self):
        self.insert_exec.side_effect = FakeHttpError(
            403, "some error", error_details=[{"reason": "quotaExceeded"}])
        with self.assertRaises(gs_publish.PublishSkipped):
            self._call()

    def test_quota_text_number_of_videos_skipped(self):
        self.insert_exec.side_effect = FakeHttpError(
            403, "The user has exceeded the number of videos they may upload.")
        with self.assertRaises(gs_publish.PublishSkipped):
            self._call()

    def test_quota_text_exceeded_your_quota_no_reason_skipped(self):
        self.insert_exec.side_effect = FakeHttpError(
            403, "The request cannot be completed because you have exceeded your quota.")
        with self.assertRaises(gs_publish.PublishSkipped):
            self._call()

    def test_quota_text_exceeded_your_quota_case_insensitive(self):
        self.insert_exec.side_effect = FakeHttpError(
            403, "The request cannot be completed because you have EXCEEDED YOUR QUOTA.")
        with self.assertRaises(gs_publish.PublishSkipped):
            self._call()

    # --- HttpError: не квота — пробрасываем ---
    def test_forbidden_propagates(self):
        exc = FakeHttpError(403, "forbidden")
        self.insert_exec.side_effect = exc
        with self.assertRaises(FakeHttpError) as cm:
            self._call()
        self.assertIs(cm.exception, exc)

    def test_invalid_title_propagates(self):
        exc = FakeHttpError(400, "invalidTitle")
        self.insert_exec.side_effect = exc
        with self.assertRaises(FakeHttpError) as cm:
            self._call()
        self.assertIs(cm.exception, exc)

    def test_500_propagates(self):
        exc = FakeHttpError(500, "backend error")
        self.insert_exec.side_effect = exc
        with self.assertRaises(FakeHttpError) as cm:
            self._call()
        self.assertIs(cm.exception, exc)

    # --- пустой id ---
    def test_empty_id_raises_runtime_error(self):
        for resp in ({"id": ""}, {}, None):
            with self.subTest(resp=resp):
                self.insert_exec.return_value = resp
                with self.assertRaises(RuntimeError) as cm:
                    self._call()
                self.assertEqual(str(cm.exception), "YouTube: в ответе нет id видео")

    # --- обложка ---
    def test_thumbnail_png(self):
        res = self._call(thumb_path=self.thumb_png)
        self.assertIsNone(res)
        self.mfu.assert_any_call(self.thumb_png, mimetype="image/png")
        th = self.yt.thumbnails.return_value.set
        th.assert_called_once()
        _, kw = th.call_args
        self.assertEqual(kw.get("videoId"), "vid1")
        self.assertEqual(kw.get("media_body"), self.mfu.return_value)
        self.thumb_exec.assert_called_once_with(num_retries=3)

    def test_thumbnail_jpeg(self):
        self._call(thumb_path=self.thumb_jpg)
        self.mfu.assert_any_call(self.thumb_jpg, mimetype="image/jpeg")
        th = self.yt.thumbnails.return_value.set
        th.assert_called_once()
        self.assertEqual(th.call_args[1].get("videoId"), "vid1")

    def test_thumbnail_unknown_mime_falls_back_to_jpeg(self):
        self._call(thumb_path=self.thumb_bmp)
        self.mfu.assert_any_call(self.thumb_bmp, mimetype="image/jpeg")

    def test_thumbnail_failure_does_not_fail_publish(self):
        self.thumb_exec.side_effect = FakeHttpError(403, "no thumb")
        res = self._call(thumb_path=self.thumb_png)
        self.assertIsNone(res)
        self.insert_exec.assert_called_once()

    def test_thumbnail_missing_file_skipped(self):
        res = self._call(thumb_path=os.path.join(self.tmp, "nope.png"))
        self.assertIsNone(res)
        self.yt.thumbnails.return_value.set.assert_not_called()


class TestVkApi(unittest.TestCase):
    def _resp(self, json_data=None, json_exc=None, status=200, text=""):
        r = MagicMock()
        r.status_code = status
        r.text = text
        if json_exc is not None:
            r.json.side_effect = json_exc
        else:
            r.json.return_value = json_data
        r.raise_for_status.return_value = None
        return r

    def test_success(self):
        r = self._resp({"response": {"post_id": 5}})
        with patch("shorts_bot.publish.gs_publish.requests.post", return_value=r) as post:
            out = gs_publish.vk_api("wall.post", "tok", message="hi")
        self.assertEqual(out, {"post_id": 5})
        args, kw = post.call_args
        self.assertEqual(args[0], "https://api.vk.com/method/wall.post")
        self.assertEqual(kw["data"]["access_token"], "tok")
        self.assertEqual(kw["data"]["message"], "hi")
        self.assertEqual(kw["data"]["v"], gs_publish.V or "5.199")
        self.assertEqual(kw["timeout"], 60)

    def test_error_dict_raises_vk_api_error(self):
        r = self._resp({"error": {"error_code": 15, "error_msg": "Access denied"}})
        with patch("shorts_bot.publish.gs_publish.requests.post", return_value=r):
            with self.assertRaises(gs_publish.VkApiError) as cm:
                gs_publish.vk_api("wall.post", "tok")
        e = cm.exception
        self.assertEqual(e.method, "wall.post")
        self.assertEqual(e.code, 15)
        self.assertIn("Access denied", str(e))

    def test_error_not_dict(self):
        r = self._resp({"error": "some string"})
        with patch("shorts_bot.publish.gs_publish.requests.post", return_value=r):
            with self.assertRaises(RuntimeError) as cm:
                gs_publish.vk_api("wall.post", "tok")
        self.assertNotIsInstance(cm.exception, gs_publish.VkApiError)
        self.assertIn("VK wall.post:", str(cm.exception))

    def test_non_json_raises_runtime_error(self):
        r = self._resp(json_exc=ValueError("bad"), text="<html>oops</html>")
        with patch("shorts_bot.publish.gs_publish.requests.post", return_value=r):
            with self.assertRaises(RuntimeError) as cm:
                gs_publish.vk_api("wall.post", "tok")
        self.assertEqual(str(cm.exception), "VK wall.post: ответ не JSON: <html>oops</html>")

    def test_5xx_without_vk_error_calls_raise_for_status(self):
        r = self._resp({"response": {}}, status=500)
        r.raise_for_status.side_effect = requests.HTTPError("500 Server Error")
        with patch("shorts_bot.publish.gs_publish.requests.post", return_value=r):
            with self.assertRaises(requests.HTTPError):
                gs_publish.vk_api("wall.post", "tok")
        r.raise_for_status.assert_called_once()


class TestRefreshToken(unittest.TestCase):
    def setUp(self):
        self._reset_caches()
        self.tmp = tempfile.mkdtemp(prefix="gs_refr_")
        self.new_file = os.path.join(self.tmp, "new_refresh.txt")

    def tearDown(self):
        self._reset_caches()
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _reset_caches():
        gs_publish._access_cache["token"] = None
        gs_publish._refresh_cache["token"] = None
        gs_publish._refresh_cache["failed"] = False

    def _resp(self, json_data=None, json_exc=None):
        r = MagicMock()
        r.raise_for_status.return_value = None
        if json_exc is not None:
            r.json.side_effect = json_exc
        else:
            r.json.return_value = json_data
        return r

    def _env(self, **extra):
        env = {"VK_USER_REFRESH": "r1", "VK_NEW_REFRESH_FILE": self.new_file}
        env.update(extra)
        return patch.dict(os.environ, env, clear=True)

    def test_access_cache_returns_without_http(self):
        gs_publish._access_cache["token"] = "cached"
        with self._env(), patch("shorts_bot.publish.gs_publish.requests.post") as post:
            self.assertEqual(gs_publish.vk_refresh_user_token(), "cached")
        post.assert_not_called()

    def test_failed_flag_skips_http(self):
        gs_publish._refresh_cache["failed"] = True
        with self._env(), patch("shorts_bot.publish.gs_publish.requests.post") as post:
            self.assertIsNone(gs_publish.vk_refresh_user_token())
        post.assert_not_called()

    def test_no_refresh_env_returns_none(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch("shorts_bot.publish.gs_publish.requests.post") as post:
            self.assertIsNone(gs_publish.vk_refresh_user_token())
        post.assert_not_called()
        self.assertFalse(gs_publish._refresh_cache["failed"])

    def test_error_in_json_sets_failed_and_no_retry(self):
        r = self._resp({"error": "invalid_grant", "error_description": "expired"})
        with self._env(), patch("shorts_bot.publish.gs_publish.requests.post", return_value=r) as post:
            self.assertIsNone(gs_publish.vk_refresh_user_token())
            self.assertTrue(gs_publish._refresh_cache["failed"])
            self.assertIsNone(gs_publish.vk_refresh_user_token())
        self.assertEqual(post.call_count, 1)
        self.assertIsNone(gs_publish._access_cache["token"])

    def test_new_refresh_saved_cached_with_0600_open_mode(self):
        r = self._resp({"access_token": "a2", "refresh_token": "r2"})
        real_open = os.open
        with self._env(), \
                patch("shorts_bot.publish.gs_publish.requests.post", return_value=r) as post, \
                patch("shorts_bot.publish.gs_publish.os.open", wraps=real_open) as open_mock:
            self.assertEqual(gs_publish.vk_refresh_user_token(), "a2")
            self.assertEqual(gs_publish._access_cache["token"], "a2")
            self.assertEqual(gs_publish._refresh_cache["token"], "r2")
            self.assertEqual(open_mock.call_count, 1)
            open_args = open_mock.call_args[0]
            self.assertEqual(open_args[0], self.new_file)
            self.assertEqual(open_args[2], 0o600)
            # кэш access — второй вызов без HTTP
            self.assertEqual(gs_publish.vk_refresh_user_token(), "a2")
        self.assertEqual(post.call_count, 1)
        with open(self.new_file, encoding="utf-8") as f:
            self.assertEqual(f.read(), "r2")
        req = post.call_args
        self.assertEqual(req[1]["data"]["grant_type"], "refresh_token")
        self.assertEqual(req[1]["data"]["refresh_token"], "r1")
        self.assertEqual(req[0][0], "https://id.vk.com/oauth2/auth")

    @unittest.skipIf(os.name == "nt", "POSIX-права 0600 на Windows не применяются")
    def test_new_refresh_file_permissions_0600(self):
        r = self._resp({"access_token": "a2", "refresh_token": "r2"})
        with self._env(), patch("shorts_bot.publish.gs_publish.requests.post", return_value=r):
            gs_publish.vk_refresh_user_token()
        self.assertEqual(os.stat(self.new_file).st_mode & 0o777, 0o600)

    def test_write_oserror_not_fatal(self):
        r = self._resp({"access_token": "a2", "refresh_token": "r2"})
        with self._env(), \
                patch("shorts_bot.publish.gs_publish.requests.post", return_value=r), \
                patch("shorts_bot.publish.gs_publish.os.open", side_effect=OSError("disk full")):
            self.assertEqual(gs_publish.vk_refresh_user_token(), "a2")
        self.assertEqual(gs_publish._access_cache["token"], "a2")
        self.assertEqual(gs_publish._refresh_cache["token"], "r2")
        self.assertFalse(os.path.exists(self.new_file))

    def test_same_refresh_not_rewritten(self):
        r = self._resp({"access_token": "a2", "refresh_token": "r1"})
        with self._env(), patch("shorts_bot.publish.gs_publish.requests.post", return_value=r):
            self.assertEqual(gs_publish.vk_refresh_user_token(), "a2")
        self.assertIsNone(gs_publish._refresh_cache["token"])
        self.assertFalse(os.path.exists(self.new_file))

    def test_no_access_token_in_response(self):
        r = self._resp({"refresh_token": "r2"})
        with self._env(), \
                patch("shorts_bot.publish.gs_publish.requests.post", return_value=r), \
                patch("shorts_bot.publish.gs_publish.os.open") as open_mock:
            self.assertIsNone(gs_publish.vk_refresh_user_token())
        open_mock.assert_not_called()
        self.assertFalse(gs_publish._refresh_cache["failed"])
        self.assertFalse(os.path.exists(self.new_file))

    def test_network_error_does_not_set_failed(self):
        with self._env(), \
                patch("shorts_bot.publish.gs_publish.requests.post",
                      side_effect=requests.ConnectionError("boom")) as post:
            self.assertIsNone(gs_publish.vk_refresh_user_token())
            self.assertFalse(gs_publish._refresh_cache["failed"])
            self.assertIsNone(gs_publish._access_cache["token"])
        self.assertEqual(post.call_count, 1)

    def test_bad_json_does_not_set_failed(self):
        r = self._resp(json_exc=ValueError("not json"))
        with self._env(), patch("shorts_bot.publish.gs_publish.requests.post", return_value=r):
            self.assertIsNone(gs_publish.vk_refresh_user_token())
        self.assertFalse(gs_publish._refresh_cache["failed"])


class TestSendTg(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gs_tg_")
        self.video = os.path.join(self.tmp, "v.mp4")
        with open(self.video, "wb") as f:
            f.write(b"video-bytes")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _resp(self, status=200, json_data=None, json_exc=None):
        r = MagicMock()
        r.status_code = status
        if json_exc is not None:
            r.json.side_effect = json_exc
        else:
            r.json.return_value = json_data
        return r

    @contextlib.contextmanager
    def _env(self, tg="BOTTOKEN", chat="12345"):
        with patch.object(gs_publish, "TG", tg), \
                patch.object(gs_publish, "TG_CHAT", chat), \
                patch("shorts_bot.publish.gs_publish.time.sleep") as sleep_mock:
            yield sleep_mock

    def test_missing_config_raises(self):
        for tg, chat in (("", "12345"), ("BOTTOKEN", ""), ("", "")):
            with self.subTest(tg=tg, chat=chat), self._env(tg=tg, chat=chat):
                with self.assertRaises(RuntimeError):
                    gs_publish.send_tg(self.video, "cap")

    def test_file_over_50mb_skipped(self):
        big = 50 * 1024 * 1024 + 1
        with self._env(), \
                patch("shorts_bot.publish.gs_publish.os.path.getsize", return_value=big), \
                patch("shorts_bot.publish.gs_publish.requests.post") as post:
            with self.assertRaises(gs_publish.PublishSkipped):
                gs_publish.send_tg(self.video, "cap")
        post.assert_not_called()

    def test_success_200_ok(self):
        ok = self._resp(200, {"ok": True, "result": {"video": {"file_id": "f1"}}})
        with self._env() as sleep_mock, \
                patch("shorts_bot.publish.gs_publish.requests.post", return_value=ok) as post:
            res = gs_publish.send_tg(self.video, "мой капшен")
            self.assertIsNone(res)
        sleep_mock.assert_not_called()
        self.assertEqual(post.call_count, 1)
        args, kw = post.call_args
        self.assertEqual(args[0], "https://api.telegram.org/botBOTTOKEN/sendVideo")
        self.assertEqual(kw["data"], {"chat_id": "12345", "caption": "мой капшен"})
        self.assertIn("video", kw["files"])
        self.assertEqual(kw["timeout"], 900)

    def test_caption_truncated_to_1000(self):
        ok = self._resp(200, {"ok": True, "result": {"video": {"file_id": "f1"}}})
        caption = "к" * 1500
        with self._env(), patch("shorts_bot.publish.gs_publish.requests.post", return_value=ok) as post:
            gs_publish.send_tg(self.video, caption)
        self.assertEqual(len(post.call_args[1]["data"]["caption"]), 1000)

    def test_document_result_accepted(self):
        ok = self._resp(200, {"ok": True, "result": {"document": {"file_id": "d1"}}})
        with self._env(), patch("shorts_bot.publish.gs_publish.requests.post", return_value=ok):
            self.assertIsNone(gs_publish.send_tg(self.video, "cap"))

    def test_429_sleeps_retry_after_and_retries(self):
        r429 = self._resp(429, {"ok": False, "parameters": {"retry_after": 7}})
        ok = self._resp(200, {"ok": True, "result": {"video": {"file_id": "f1"}}})
        with self._env() as sleep_mock, \
                patch("shorts_bot.publish.gs_publish.requests.post", side_effect=[r429, ok]) as post:
            self.assertIsNone(gs_publish.send_tg(self.video, "cap"))
        sleep_mock.assert_called_once_with(7)
        self.assertEqual(post.call_count, 2)

    def test_429_retry_after_capped_at_30(self):
        r429 = self._resp(429, {"ok": False, "parameters": {"retry_after": 120}})
        ok = self._resp(200, {"ok": True, "result": {"video": {"file_id": "f1"}}})
        with self._env() as sleep_mock, \
                patch("shorts_bot.publish.gs_publish.requests.post", side_effect=[r429, ok]):
            self.assertIsNone(gs_publish.send_tg(self.video, "cap"))
        sleep_mock.assert_called_once_with(30)

    def test_429_bad_json_uses_default_wait(self):
        r429 = self._resp(429, json_exc=ValueError("not json"))
        ok = self._resp(200, {"ok": True, "result": {"video": {"file_id": "f1"}}})
        with self._env() as sleep_mock, \
                patch("shorts_bot.publish.gs_publish.requests.post", side_effect=[r429, ok]):
            self.assertIsNone(gs_publish.send_tg(self.video, "cap"))
        sleep_mock.assert_called_once_with(5)

    def test_5xx_then_200(self):
        r500 = self._resp(500, {"ok": False})
        ok = self._resp(200, {"ok": True, "result": {"video": {"file_id": "f1"}}})
        with self._env() as sleep_mock, \
                patch("shorts_bot.publish.gs_publish.requests.post", side_effect=[r500, ok]) as post:
            self.assertIsNone(gs_publish.send_tg(self.video, "cap"))
        sleep_mock.assert_called_once_with(5)
        self.assertEqual(post.call_count, 2)

    def test_5xx_four_times_raises(self):
        r500 = self._resp(500, {"ok": False})
        with self._env() as sleep_mock, \
                patch("shorts_bot.publish.gs_publish.requests.post", side_effect=[r500] * 4) as post:
            with self.assertRaises(RuntimeError) as cm:
                gs_publish.send_tg(self.video, "cap")
        self.assertIn("Telegram: HTTP 500", str(cm.exception))
        self.assertEqual(post.call_count, 4)
        self.assertEqual(sleep_mock.call_count, 3)

    def test_400_raises_with_description(self):
        r400 = self._resp(400, {"ok": False, "description": "Bad Request: chat not found"})
        with self._env(), patch("shorts_bot.publish.gs_publish.requests.post", return_value=r400):
            with self.assertRaises(RuntimeError) as cm:
                gs_publish.send_tg(self.video, "cap")
        msg = str(cm.exception)
        self.assertIn("Telegram: HTTP 400", msg)
        self.assertIn("Bad Request: chat not found", msg)

    def test_400_non_json_raises(self):
        r400 = self._resp(400, json_exc=ValueError("not json"))
        with self._env(), patch("shorts_bot.publish.gs_publish.requests.post", return_value=r400):
            with self.assertRaises(RuntimeError) as cm:
                gs_publish.send_tg(self.video, "cap")
        self.assertIn("Telegram: HTTP 400", str(cm.exception))

    def test_non_json_200_raises(self):
        r = self._resp(200, json_exc=ValueError("not json"))
        with self._env(), patch("shorts_bot.publish.gs_publish.requests.post", return_value=r):
            with self.assertRaises(RuntimeError) as cm:
                gs_publish.send_tg(self.video, "cap")
        self.assertEqual(str(cm.exception), "Telegram: ответ не JSON")

    def test_ok_false_raises(self):
        r = self._resp(200, {"ok": False, "result": {"video": {"file_id": "f1"}},
                             "description": "nope"})
        with self._env(), patch("shorts_bot.publish.gs_publish.requests.post", return_value=r):
            with self.assertRaises(RuntimeError) as cm:
                gs_publish.send_tg(self.video, "cap")
        self.assertIn("Telegram:", str(cm.exception))

    def test_ok_true_without_video_or_document_raises(self):
        r = self._resp(200, {"ok": True, "result": {}})
        with self._env(), patch("shorts_bot.publish.gs_publish.requests.post", return_value=r):
            with self.assertRaises(RuntimeError):
                gs_publish.send_tg(self.video, "cap")

    def test_network_error_four_times_raises(self):
        with self._env() as sleep_mock, \
                patch("shorts_bot.publish.gs_publish.requests.post",
                      side_effect=requests.ConnectionError("reset")) as post:
            with self.assertRaises(RuntimeError) as cm:
                gs_publish.send_tg(self.video, "cap")
        self.assertIn("Telegram: сеть", str(cm.exception))
        self.assertEqual(post.call_count, 4)
        self.assertEqual(sleep_mock.call_count, 3)

    def test_network_error_then_success(self):
        ok = self._resp(200, {"ok": True, "result": {"video": {"file_id": "f1"}}})
        with self._env() as sleep_mock, \
                patch("shorts_bot.publish.gs_publish.requests.post",
                      side_effect=[requests.ConnectionError("reset"), ok]) as post:
            self.assertIsNone(gs_publish.send_tg(self.video, "cap"))
        sleep_mock.assert_called_once_with(5)
        self.assertEqual(post.call_count, 2)


class TestPublishVkClip(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gs_clip_")
        self.video = os.path.join(self.tmp, "v.mp4")
        with open(self.video, "wb") as f:
            f.write(b"video-bytes")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _upload_resp(self, video_id=555):
        r = MagicMock()
        r.raise_for_status.return_value = None
        r.json.return_value = {"video_id": video_id}
        return r

    @contextlib.contextmanager
    def _patched(self, vk_api_fn, upload_resp=None, vk_mode="clip",
                 web_token="WT", refresh_ret="UT"):
        with patch.object(gs_publish, "VK_MODE", vk_mode), \
                patch.object(gs_publish, "GROUP", "777"), \
                patch.object(gs_publish, "USER_TOKEN", "UT"), \
                patch.object(gs_publish, "COMMUNITY_TOKEN", "CT"), \
                patch.object(gs_publish, "vk_refresh_user_token", return_value=refresh_ret), \
                patch.object(gs_publish, "_vk_web_token", return_value=web_token) as wt, \
                patch.object(gs_publish, "vk_api", side_effect=vk_api_fn) as vk, \
                patch.object(gs_publish, "publish_vk_manual") as manual, \
                patch("shorts_bot.publish.gs_publish.requests.post",
                      return_value=upload_resp or self._upload_resp()) as post, \
                patch("shorts_bot.publish.gs_publish.time.sleep") as sleep_mock:
            yield types.SimpleNamespace(
                wt=wt, vk=vk, manual=manual, post=post, sleep=sleep_mock)

    def _create_ok(self, method, tok, **p):
        if method == "shortVideo.create":
            return {"upload_url": "https://upload.vk/clip", "owner_id": -777,
                    "video_id": 1}
        if method in ("shortVideo.edit", "shortVideo.publish"):
            return {"ok": 1}
        raise AssertionError("unexpected method %s" % method)

    def _calls(self, vk, method):
        return [c for c in vk.call_args_list if c.args[0] == method]

    def test_no_group_raises(self):
        with self._patched(self._create_ok) as ns:
            with patch.object(gs_publish, "GROUP", ""):
                with self.assertRaises(RuntimeError):
                    gs_publish.publish_vk_clip(self.video, "T", "D")
        ns.vk.assert_not_called()

    def test_ladder_web_community_user(self):
        def vk(method, tok, **p):
            if method == "shortVideo.create":
                if tok in ("WT", "CT"):
                    raise gs_publish.VkApiError(method, 5, "bad token")
                return self._create_ok(method, tok, **p)
            return self._create_ok(method, tok, **p)

        with self._patched(vk) as ns:
            res = gs_publish.publish_vk_clip(self.video, "Заголовок", "Описание")
        self.assertIsNone(res)
        ns.wt.assert_called_once_with("UT")
        create_toks = [c.args[1] for c in self._calls(ns.vk, "shortVideo.create")]
        self.assertEqual(create_toks, ["WT", "CT", "UT"])
        # параметры create
        first = self._calls(ns.vk, "shortVideo.create")[0]
        kw = first.kwargs
        self.assertEqual(kw["group_id"], "777")
        self.assertEqual(kw["file_size"], 11)
        self.assertEqual(kw["description"], "Описание")
        self.assertEqual(kw["wallpost"], 0)
        self.assertEqual(kw["v"], "5.231")
        self.assertEqual(kw["client_id"], 6287487)
        # загрузка файла
        ns.post.assert_called_once()
        self.assertEqual(ns.post.call_args.args[0], "https://upload.vk/clip")
        self.assertIn("file", ns.post.call_args.kwargs["files"])
        # edit/publish тем же токеном, что создал клип
        edit = self._calls(ns.vk, "shortVideo.edit")
        self.assertEqual(len(edit), 1)
        self.assertEqual(edit[0].args[1], "UT")
        self.assertEqual(edit[0].kwargs["owner_id"], -777)
        self.assertEqual(edit[0].kwargs["video_id"], 555)
        self.assertEqual(edit[0].kwargs["title"], "Заголовок")
        self.assertEqual(edit[0].kwargs["description"], "Описание")
        pub = self._calls(ns.vk, "shortVideo.publish")
        self.assertEqual(len(pub), 1)
        self.assertEqual(pub[0].args[1], "UT")
        self.assertEqual(pub[0].kwargs["wallpost"], 1)
        self.assertEqual(pub[0].kwargs["license_agree"], 1)
        self.assertEqual(pub[0].kwargs["ref"], "clips_viewer")

    def test_ladder_stops_at_first_accepted(self):
        with self._patched(self._create_ok) as ns:
            res = gs_publish.publish_vk_clip(self.video, "T", "D")
        self.assertIsNone(res)
        create_toks = [c.args[1] for c in self._calls(ns.vk, "shortVideo.create")]
        self.assertEqual(create_toks, ["WT"])
        self.assertEqual(self._calls(ns.vk, "shortVideo.edit")[0].args[1], "WT")
        self.assertEqual(self._calls(ns.vk, "shortVideo.publish")[0].args[1], "WT")

    def test_ladder_without_web_token(self):
        with self._patched(self._create_ok, web_token=None) as ns:
            res = gs_publish.publish_vk_clip(self.video, "T", "D")
        self.assertIsNone(res)
        create_toks = [c.args[1] for c in self._calls(ns.vk, "shortVideo.create")]
        self.assertEqual(create_toks, ["CT"])

    def test_all_refused_manual_fallback_false_skipped(self):
        def vk(method, tok, **p):
            raise gs_publish.VkApiError(method, 5, "denied")

        with self._patched(vk) as ns:
            ns.manual.return_value = "manual"
            with self.assertRaises(gs_publish.PublishSkipped):
                gs_publish.publish_vk_clip(self.video, "T", "D", manual_fallback=False)
        ns.manual.assert_not_called()
        ns.post.assert_not_called()
        create_toks = [c.args[1] for c in self._calls(ns.vk, "shortVideo.create")]
        self.assertEqual(create_toks, ["WT", "CT", "UT"])

    def test_all_refused_manual_fallback_true_calls_manual(self):
        def vk(method, tok, **p):
            raise gs_publish.VkApiError(method, 5, "denied")

        with self._patched(vk) as ns:
            ns.manual.return_value = "manual"
            res = gs_publish.publish_vk_clip(self.video, "T", "D", manual_fallback=True)
        self.assertEqual(res, "manual")
        ns.manual.assert_called_once_with(self.video, "T", "D")
        ns.post.assert_not_called()

    def test_create_without_upload_url_treated_as_refused(self):
        def vk(method, tok, **p):
            if method == "shortVideo.create":
                if tok == "WT":
                    return {"owner_id": -777}
                return self._create_ok(method, tok, **p)
            return self._create_ok(method, tok, **p)

        with self._patched(vk) as ns:
            res = gs_publish.publish_vk_clip(self.video, "T", "D")
        self.assertIsNone(res)
        create_toks = [c.args[1] for c in self._calls(ns.vk, "shortVideo.create")]
        self.assertEqual(create_toks, ["WT", "CT"])

    def test_create_network_error_ambiguous(self):
        def vk(method, tok, **p):
            raise requests.ConnectionError("reset")

        with self._patched(vk) as ns:
            with self.assertRaises(gs_publish.VkAmbiguous):
                gs_publish.publish_vk_clip(self.video, "T", "D")
        ns.manual.assert_not_called()

    def test_edit_vkapi_error_returns_manual(self):
        def vk(method, tok, **p):
            if method == "shortVideo.edit":
                raise gs_publish.VkApiError(method, 3001, "not ready")
            return self._create_ok(method, tok, **p)

        with self._patched(vk) as ns:
            res = gs_publish.publish_vk_clip(self.video, "T", "D")
        self.assertEqual(res, "manual")
        self.assertEqual(len(self._calls(ns.vk, "shortVideo.edit")), 3)
        self.assertEqual(len(self._calls(ns.vk, "shortVideo.publish")), 0)
        # sleep(8) перед _retry + 2 паузы по 5 с между 3 попытками
        self.assertEqual([c.args[0] for c in ns.sleep.call_args_list], [8, 5, 5])
        ns.manual.assert_not_called()

    def test_publish_vkapi_error_returns_manual(self):
        def vk(method, tok, **p):
            if method == "shortVideo.publish":
                raise gs_publish.VkApiError(method, 3001, "not ready")
            return self._create_ok(method, tok, **p)

        with self._patched(vk) as ns:
            res = gs_publish.publish_vk_clip(self.video, "T", "D")
        self.assertEqual(res, "manual")
        self.assertEqual(len(self._calls(ns.vk, "shortVideo.edit")), 1)
        self.assertEqual(len(self._calls(ns.vk, "shortVideo.publish")), 3)

    def test_edit_network_error_ambiguous(self):
        def vk(method, tok, **p):
            if method == "shortVideo.edit":
                raise requests.ConnectionError("reset")
            return self._create_ok(method, tok, **p)

        with self._patched(vk):
            with self.assertRaises(gs_publish.VkAmbiguous):
                gs_publish.publish_vk_clip(self.video, "T", "D")

    def test_clip_wallpost_zero_in_wall_mode(self):
        with self._patched(self._create_ok, vk_mode="wall") as ns:
            gs_publish.publish_vk_clip(self.video, "T", "D")
        pub = self._calls(ns.vk, "shortVideo.publish")
        self.assertEqual(len(pub), 1)
        self.assertEqual(pub[0].kwargs["wallpost"], 0)

    def test_clip_wallpost_one_in_clip_mode(self):
        with self._patched(self._create_ok, vk_mode="clip") as ns:
            gs_publish.publish_vk_clip(self.video, "T", "D")
        pub = self._calls(ns.vk, "shortVideo.publish")
        self.assertEqual(pub[0].kwargs["wallpost"], 1)

    def test_clip_wallpost_one_in_manual_mode(self):
        with self._patched(self._create_ok, vk_mode="manual") as ns:
            gs_publish.publish_vk_clip(self.video, "T", "D")
        pub = self._calls(ns.vk, "shortVideo.publish")
        self.assertEqual(pub[0].kwargs["wallpost"], 1)


class TestPublishVk(unittest.TestCase):
    SAVE_BASE = {"upload_url": "https://upload.vk", "video_id": 55, "owner_id": -1}

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gs_vk_")
        self.video = os.path.join(self.tmp, "v.mp4")
        with open(self.video, "wb") as f:
            f.write(b"video-bytes")
        self._reset_caches()

    def tearDown(self):
        self._reset_caches()
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _reset_caches():
        gs_publish._access_cache["token"] = None
        gs_publish._refresh_cache["token"] = None
        gs_publish._refresh_cache["failed"] = False

    def _upload_ok(self, video_id=None):
        r = MagicMock()
        r.status_code = 200
        r.text = ""
        r.raise_for_status.return_value = None
        r.json.return_value = {"video_id": video_id} if video_id else {}
        return r

    def _vk_factory(self, log, save_fn=None, getbyid_fn=None, wallpost_fn=None):
        def vk(method, tok, **p):
            log.append((method, tok, p))
            if method in ("wall.get", "video.get") and "videos" not in p:
                return {"items": []}
            if method == "video.get":
                return {"items": [{"processing": 0}]}
            if method == "video.save":
                if save_fn is not None:
                    return save_fn(tok, p)
                d = dict(self.SAVE_BASE)
                d["post_id"] = "99"
                d["_tok"] = tok
                return d
            if method == "wall.getById":
                if getbyid_fn is not None:
                    return getbyid_fn(tok, p)
                return {"items": [{"id": p.get("posts", "").split("_")[-1],
                                   "attachments": [{"type": "video"}]}]}
            if method == "wall.post":
                if wallpost_fn is not None:
                    return wallpost_fn(tok, p)
                return {"post_id": 77}
            if method == "wall.delete":
                return {"response": 1}
            raise AssertionError("unexpected method %s" % method)
        return vk

    @contextlib.contextmanager
    def _patched(self, log, save_fn=None, getbyid_fn=None, wallpost_fn=None,
                 post_return=None, post_effect=None, vk_mode="wall",
                 community="CT", user="UT"):
        fn = self._vk_factory(log, save_fn=save_fn, getbyid_fn=getbyid_fn,
                              wallpost_fn=wallpost_fn)
        with patch.object(gs_publish, "VK_MODE", vk_mode), \
                patch.object(gs_publish, "GROUP", "1"), \
                patch.object(gs_publish, "COMMUNITY_TOKEN", community), \
                patch.object(gs_publish, "USER_TOKEN", user), \
                patch.object(gs_publish, "vk_refresh_user_token", return_value=None), \
                patch.object(gs_publish, "vk_api", side_effect=fn) as vk, \
                patch("shorts_bot.publish.gs_publish.requests.post",
                      return_value=post_return if post_effect is None else self._upload_ok(),
                      side_effect=post_effect) as post, \
                patch("shorts_bot.publish.gs_publish.time.sleep") as sleep_mock:
            yield types.SimpleNamespace(vk=vk, post=post, sleep=sleep_mock, log=log)

    def _calls(self, log, method):
        return [(tok, p) for (m, tok, p) in log if m == method]

    def test_missing_tokens_raise(self):
        log = []
        with self._patched(log, community=""):
            with self.assertRaises(RuntimeError) as cm:
                gs_publish.publish_vk(self.video, "T", "D")
        self.assertIn("VK_COMMUNITY_TOKEN", str(cm.exception))
        with self._patched(log):
            with patch.object(gs_publish, "GROUP", ""):
                with self.assertRaises(RuntimeError) as cm:
                    gs_publish.publish_vk(self.video, "T", "D")
        self.assertIn("VK_GROUP_ID", str(cm.exception))

    def test_mode_clip_and_manual_delegate(self):
        with patch.object(gs_publish, "VK_MODE", "clip"), \
                patch.object(gs_publish, "publish_vk_clip", return_value="clip-res") as clip:
            self.assertEqual(gs_publish.publish_vk(self.video, "T", "D"), "clip-res")
            clip.assert_called_once_with(self.video, "T", "D")
        with patch.object(gs_publish, "VK_MODE", "manual"), \
                patch.object(gs_publish, "publish_vk_manual", return_value="manual-res") as man:
            self.assertEqual(gs_publish.publish_vk(self.video, "T", "D"), "manual-res")
            man.assert_called_once_with(self.video, "T", "D")

    def test_success_with_post_id_confirmed(self):
        log = []
        with self._patched(log, post_return=self._upload_ok()) as ns:
            res = gs_publish.publish_vk(self.video, "Заголовок", "Описание")
        self.assertIsNone(res)
        saves = self._calls(log, "video.save")
        self.assertEqual(len(saves), 1)
        tok, p = saves[0]
        self.assertEqual(tok, "UT")  # user_token пробуется первым
        self.assertEqual(p["group_id"], "1")
        self.assertEqual(p["name"], "Заголовок")
        self.assertEqual(p["description"], "Описание")
        self.assertEqual(p["privacy_view"], "0")
        self.assertEqual(p["privacy_comment"], "0")
        self.assertEqual(p["wallpost"], 1)
        getbyid = self._calls(log, "wall.getById")
        self.assertEqual(len(getbyid), 1)
        self.assertEqual(getbyid[0][1]["posts"], "-1_99")
        self.assertEqual(len(self._calls(log, "wall.post")), 0)
        ns.sleep.assert_any_call(5)
        self.assertEqual(ns.post.call_count, 1)

    def test_no_post_id_ambiguous(self):
        log = []
        def save_fn(tok, p):
            return dict(self.SAVE_BASE, _tok=tok)

        with self._patched(log, save_fn=save_fn, post_return=self._upload_ok()):
            with self.assertRaises(gs_publish.VkAmbiguous) as cm:
                gs_publish.publish_vk(self.video, "T", "D")
        self.assertIn("post_id", str(cm.exception))
        self.assertEqual(len(self._calls(log, "wall.getById")), 0)

    def test_post_id_not_found_ambiguous(self):
        log = []
        with self._patched(log, getbyid_fn=lambda tok, p: {"items": []},
                           post_return=self._upload_ok()):
            with self.assertRaises(gs_publish.VkAmbiguous):
                gs_publish.publish_vk(self.video, "T", "D")

    def test_upload_4xx_raises_runtime_error(self):
        log = []
        r = MagicMock()
        r.status_code = 400
        r.text = "bad file"
        r.raise_for_status.side_effect = requests.HTTPError("400 Client Error")
        with self._patched(log, post_return=r):
            with self.assertRaises(RuntimeError) as cm:
                gs_publish.publish_vk(self.video, "T", "D")
        self.assertNotIsInstance(cm.exception, gs_publish.VkAmbiguous)
        self.assertIn("400", str(cm.exception))

    def test_upload_5xx_ambiguous(self):
        log = []
        r = MagicMock()
        r.status_code = 502
        r.text = "bad gateway"
        with self._patched(log, post_return=r) as ns:
            with self.assertRaises(gs_publish.VkAmbiguous):
                gs_publish.publish_vk(self.video, "T", "D")
        self.assertEqual(ns.post.call_count, 1)

    def test_upload_network_ambiguous(self):
        log = []
        with self._patched(log, post_effect=requests.ConnectionError("reset")) as ns:
            with self.assertRaises(gs_publish.VkAmbiguous):
                gs_publish.publish_vk(self.video, "T", "D")
        self.assertEqual(ns.post.call_count, 1)

    def test_wallpost_failure_falls_back_to_upload_and_wall_post(self):
        log = []
        def save_fn(tok, p):
            if p.get("wallpost"):
                raise gs_publish.VkApiError("video.save", 15, "denied")
            return dict(self.SAVE_BASE, _tok=tok)

        with self._patched(log, save_fn=save_fn, post_return=self._upload_ok()) as ns:
            res = gs_publish.publish_vk(self.video, "T", "Описание")
        self.assertIsNone(res)
        saves = self._calls(log, "video.save")
        self.assertEqual([bool(p.get("wallpost")) for _, p in saves],
                         [True, True, False])
        video_gets = [p for _, p in self._calls(log, "video.get") if "videos" in p]
        self.assertEqual(len(video_gets), 1)  # _wait_processed
        self.assertEqual(video_gets[0]["videos"], "-1_55")
        wp = self._calls(log, "wall.post")
        self.assertEqual(len(wp), 1)
        tok, p = wp[0]
        self.assertEqual(tok, "CT")
        self.assertEqual(p["owner_id"], "-1")
        self.assertEqual(p["message"], "Описание")
        self.assertEqual(p["attachments"], "video-1_55")
        self.assertEqual(p["from_group"], 1)
        getbyid = self._calls(log, "wall.getById")
        self.assertEqual(len(getbyid), 1)
        self.assertEqual(getbyid[0][1]["posts"], "-1_77")
        self.assertEqual(ns.post.call_count, 1)

    def test_wallpost_failure_and_manual_path_failure_raises(self):
        log = []
        def save_fn(tok, p):
            raise gs_publish.VkApiError("video.save", 15, "denied")

        with self._patched(log, save_fn=save_fn) as ns:
            with self.assertRaises(RuntimeError) as cm:
                gs_publish.publish_vk(self.video, "T", "D")
        self.assertNotIsInstance(cm.exception, gs_publish.VkAmbiguous)
        self.assertEqual(ns.post.call_count, 0)


if __name__ == "__main__":
    unittest.main()
