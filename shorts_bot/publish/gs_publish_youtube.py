# -*- coding: utf-8 -*-
# YouTube-публикатор, вынесен из gs_publish.py (волна 3 рефакторинга).
# Настройки/исключения/redact читаются из gs_publish лениво внутри функции,
# чтобы patch.object(gs_publish, ...) в тестах продолжал действовать.

import mimetypes
import os

from shorts_bot.infra.gs_settings import get_secret


def upload_youtube(path, title, desc, tags_str="", lang="ru", thumb_path=None):
    from shorts_bot.publish import gs_publish

    if not os.path.exists(path):
        raise gs_publish.PublishSkipped(f"YouTube: файл {path} отсутствует")
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload
    rt = get_secret("YT_REFRESH_TOKEN")
    cid = get_secret("YT_CLIENT_ID")
    csec = get_secret("YT_CLIENT_SECRET")
    if not (rt and cid and csec):
        raise gs_publish.PublishSkipped(
            "YouTube: не заданы YT_REFRESH_TOKEN / YT_CLIENT_ID / YT_CLIENT_SECRET")
    creds = Credentials(None, refresh_token=rt, client_id=cid, client_secret=csec,
                        token_uri="https://oauth2.googleapis.com/token")
    yt = build("youtube", "v3", credentials=creds)
    is_en = lang == "en"
    base = (["facts for kids", "kids learning", "education", "shorts"]
            if is_en else ["детям", "познавательное", "факты", "для детей"])
    tags = list(base)
    for t in (tags_str or "").split():
        t = t.lstrip("#").lower()
        if t and t not in tags:
            tags.append(t)
    MAX_TAGS_LEN = 500
    total = 0
    truncated = []
    for t in tags:
        add = len(t) + 1
        if total + add > MAX_TAGS_LEN:
            print(f"YouTube: теги обрезаны до лимита {MAX_TAGS_LEN} символов")
            break
        truncated.append(t)
        total += add
    tags = truncated
    lang_code = "en" if is_en else "ru"
    # num_retries=0 на videos.insert: это неидемпотентный POST. Если клиент
    # повторит после потерянного 200, YouTube создаст ДУБЛЬ видео. Один явный
    # фейл лучше тихого дубля — следующий прогон опубликует снова.
    #
    # FIX: uploadLimitExceeded / quotaExceeded — это НЕ ошибка кода, а
    # лимит YouTube (~10 видео/сутки для неверифицированных каналов, или
    # исчерпанная дневная квота API). Раньше это падало с HttpError 400,
    # попадало в failures и давало «частичный успех» в логе. Теперь
    # превращаем в PublishSkipped — _try_publish в shorts_bot/pipeline.py
    # трактует его как «пропущено, не ошибка». Ролик всё равно выйдет
    # в VK/Telegram, а job останется зелёным.
    try:
        resp = yt.videos().insert(part="snippet,status",
            body={"snippet": {"title": title[:95], "description": desc[:4900], "tags": tags,
                              "categoryId": "27", "defaultLanguage": lang_code,
                              "defaultAudioLanguage": lang_code},
                  "status": {"privacyStatus": "public",
                              "selfDeclaredMadeForKids": gs_publish.YT_MADE_FOR_KIDS}},
            media_body=MediaFileUpload(path, chunksize=8 * 1024 * 1024,
                                       resumable=True)).execute(num_retries=0)
    except HttpError as e:
        # HttpError 400 от videos.insert может быть по разным причинам.
        # Лимит загрузок/квоты определяем по reason в теле ответа или
        # по тексту ошибки. Если это не лимит — пробрасываем дальше.
        err_str = str(e)
        reasons = []
        try:
            for d in (getattr(e, "error_details", None) or []):
                r = (d.get("reason") if isinstance(d, dict) else None)
                if r:
                    reasons.append(r)
        except Exception:
            pass
        if any(r in ("uploadLimitExceeded", "quotaExceeded") for r in reasons) \
                or "uploadLimitExceeded" in err_str \
                or "exceeded the number of videos" in err_str \
                or "quotaExceeded" in err_str \
                or "exceeded your quota" in err_str.lower():
            raise gs_publish.PublishSkipped(
                "YouTube: дневной лимит загрузок/квоты исчерпан — "
                "пропускаю (ролик выйдет в VK/Telegram). "
                "Лимит YouTube: ~10 видео/сутки для неверифицированных каналов. "
                "Уменьшите число cron-запусков в workflow или верифицируйте канал."
            ) from None
        raise
    vid = (resp or {}).get("id")
    if not vid:
        raise RuntimeError("YouTube: в ответе нет id видео")
    print(f"YouTube: https://youtu.be/{vid}")
    if thumb_path and os.path.exists(thumb_path):
        try:
            mime, _ = mimetypes.guess_type(thumb_path)
            if mime not in ("image/jpeg", "image/png"):
                mime = "image/jpeg"
            yt.thumbnails().set(videoId=vid,
                media_body=MediaFileUpload(thumb_path, mimetype=mime)).execute(num_retries=3)
            print("YouTube: обложка установлена")
        except Exception as e:
            print(f"YouTube: обложка не установилась ({gs_publish.redact(str(e))[:140]})")
