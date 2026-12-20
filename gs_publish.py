# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)
#
# v12: publish_vk_clip переписан — «лестница» из трёх токенов для
# shortVideo.create (веб-токен → ключ сообщества → основной VK ID-токен),
# edit/publish идут тем же токеном, который создал клип. wallpost при
# VK_MODE=wall теперь 0 — пост на стене делает publish_vk, иначе клип
# плодил ДУБЛЬ поста. При отказе всех трёх — полуручной режим, ролик
# не теряется.
# v11.1: фикс «перекрестия» при мёртвом refresh-токене — провал refresh
# запоминается в _refresh_cache, повторные запросы VK в том же прогоне
# не выполняются. В нормальном прогоне поведение прежнее.
# v11: обмен основного VK ID-токена на веб-токен через login.vk.com
# (shortVideo.* принимает только веб-токен), загрузка файла POST с
# полем 'file', в publish добавлен license_agree=1.

import json, mimetypes, os, re, time
import requests
from gs_config import COMMUNITY_TOKEN, GROUP, TG, TG_CHAT, USER_TOKEN, V, YT_MADE_FOR_KIDS
from gs_env import env_int
from gs_redact import redact

# Способ публикации в VK:
# "wall"   — пост на стене (по умолчанию);
# "clip"   — Клипы; если VK откажет — автоматический переход в полуручной режим;
# "manual" — сразу полуручной режим: бот грузит видео в раздел Видео группы,
#            пост на стене публикует человек.
VK_MODE = (os.environ.get("VK_MODE") or "wall").strip().lower()


def _env_int(name, default):
    # FIX: убраны кавычки/пробелы — как в gs_config._clean_env.
    # Раньше VK_PROCESSING_POLLS='"24"' парсился как дефолт с ложным WARN.
    return env_int(
        name, default,
        on_invalid=lambda raw: print(f"{name}={raw!r} не int — использую {default}"),
    )


class VkApiError(RuntimeError):
    def __init__(self, method, code, msg):
        self.method = method
        self.code = code
        self.msg = msg
        super().__init__(f"VK {method} error {code}: {msg}")


class VkAmbiguous(RuntimeError):
    pass


class PublishSkipped(RuntimeError):
    pass


# Кэш на один запуск процесса: refresh-токен VK ID одноразовый, и два
# refresh подряд (RU и EN публикации) убивают сессию целиком.
# failed — флаг «refresh в этом прогоне уже отклонён»: после него
# повторные запросы VK с тем же мёртвым токеном не выполняются.
_access_cache = {"token": None}
_refresh_cache = {"token": None, "failed": False}


def upload_youtube(path, title, desc, tags_str="", lang="ru", thumb_path=None):
    if not os.path.exists(path):
        raise PublishSkipped(f"YouTube: файл {path} отсутствует")
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload
    rt = (os.environ.get("YT_REFRESH_TOKEN") or "").strip()
    cid = (os.environ.get("YT_CLIENT_ID") or "").strip()
    csec = (os.environ.get("YT_CLIENT_SECRET") or "").strip()
    if not (rt and cid and csec):
        raise PublishSkipped(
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
    # превращаем в PublishSkipped — _try_publish в generate_short.py
    # трактует его как «пропущено, не ошибка». Ролик всё равно выйдет
    # в VK/Telegram, а job останется зелёным.
    try:
        resp = yt.videos().insert(part="snippet,status",
            body={"snippet": {"title": title[:95], "description": desc[:4900], "tags": tags,
                              "categoryId": "27", "defaultLanguage": lang_code,
                              "defaultAudioLanguage": lang_code},
                  "status": {"privacyStatus": "public",
                              "selfDeclaredMadeForKids": YT_MADE_FOR_KIDS}},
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
            raise PublishSkipped(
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
            print(f"YouTube: обложка не установилась ({redact(str(e))[:140]})")


def vk_api(method, token, **p):
    p.update({"access_token": token})
    if not p.get("v"):
        p["v"] = V or "5.199"
    r = requests.post(f"https://api.vk.com/method/{method}", data=p, timeout=60)
    # Сначала парсим JSON: VK отвечает 200 на API-ошибки с телом
    # {"error": {...}}. raise_for_status до парсинга маскировал бы
    # error_code на 5xx, где тело часто содержит реальную причину.
    try:
        j = r.json()
    except ValueError:
        r.raise_for_status()
        raise RuntimeError(f"VK {method}: ответ не JSON: {redact(r.text[:200])}") from None
    if "error" in j:
        err = j["error"]
        if isinstance(err, dict):
            raise VkApiError(method, err.get("error_code", "?"),
                             str(err.get("error_msg", ""))[:200])
        raise RuntimeError(f"VK {method}: {redact(str(err))[:200]}")
    if r.status_code >= 500:
        # 5xx без VK-ошибки — это LB/прокси, не наш метод
        r.raise_for_status()
    return j["response"]


def vk_refresh_user_token():
    """Обновляет пользовательский токен VK ID по refresh-токену.

    VK ID: refresh-токен одноразовый — каждый обмен выдаёт НОВЫЙ refresh,
    а старый немедленно инвалидируется. Поэтому:
    1) access кэшируется на весь процесс (RU и EN публикуются с одним токеном);
    2) новый refresh записывается в файл VK_NEW_REFRESH_FILE — отдельный
       шаг workflow обновляет секрет VK_USER_REFRESH через GitHub API.
    Печатать refresh в лог нельзя: лог публичного репозитория открыт.

    client_id: VK_CLIENT_ID (по умолчанию 54959094 — исторический ID
    приложения; если заведёте новое, задайте через env, код трогать
    не придётся).

    Файл пишется с правами 0600: refresh одноразовый, утечка = захват
    VK ID-сессии, а на локальной/shared-машине umask по умолчанию даёт 0644.

    FIX (v11.1): провал refresh запоминается в _refresh_cache["failed"].
    Если refresh в этом прогоне уже отклонён VK — повторные вызовы этой
    функции (например, из publish_vk_clip) не дёргают VK второй раз с
    тем же мёртвым токеном: тот же запрос даст тот же отказ, а VK видит
    лишние попытки входа («перекрестие» из двух «отклонён» в логе).
    """
    if _access_cache["token"]:
        return _access_cache["token"]
    if _refresh_cache.get("failed"):
        # Refresh в этом прогоне уже провалился — повторный запрос с тем
        # же мёртвым токеном даст тот же отказ, а VK видит лишнюю попытку.
        return None
    rt = _refresh_cache["token"] or (os.environ.get("VK_USER_REFRESH") or "").strip()
    if not rt:
        print("VK: VK_USER_REFRESH не задан — используем VK_USER_TOKEN как есть")
        return None
    client_id = (os.environ.get("VK_CLIENT_ID") or "54959094").strip()
    try:
        r = requests.post("https://id.vk.com/oauth2/auth", data={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": rt,
        }, timeout=30)
        r.raise_for_status()
        j = r.json()
    except (requests.RequestException, ValueError) as e:
        print(f"VK: refresh токена не удался ({type(e).__name__}) — используем VK_USER_TOKEN как есть")
        return None
    if j.get("error"):
        print(f"VK: refresh токена отклонён: {str(j.get('error_description'))[:200]}")
        # Запоминаем провал: второй вызов в этом прогоне повторять запрос
        # с тем же отвергнутым токеном не должен.
        _refresh_cache["failed"] = True
        return None
    new_access = j.get("access_token")
    if not new_access:
        print(f"VK: в ответе refresh нет access_token; ключи ответа: {sorted(j.keys())}")
        return None
    print("VK: токен VK ID обновлён по refresh_token")
    _access_cache["token"] = new_access
    new_rt = j.get("refresh_token")
    if new_rt and new_rt != rt:
        _refresh_cache["token"] = new_rt
        out = os.environ.get("VK_NEW_REFRESH_FILE") or "vk_new_refresh.txt"
        try:
            # 0600: файл содержит одноразовый refresh, права должны быть
            # такими же строгими, как у ssh-ключа.
            fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, new_rt.encode("utf-8"))
            finally:
                os.close(fd)
            print("!!! ВНИМАНИЕ: VK выдал НОВЫЙ refresh_token — старый больше НЕ работает. "
                  f"Новый записан в файл {out}: шаг 'Rotate VK refresh token' обновит "
                  "секрет VK_USER_REFRESH. Если этот шаг не сработает — следующий "
                  "запуск потребует повторной авторизации VK ID.")
        except OSError as e:
            print(f"!!! НОВЫЙ refresh_token записать не удалось ({redact(str(e))[:80]}). "
                  "Старый уже недействителен — следующий запуск потребует повторной авторизации.")
    return new_access


def publish_vk(path, title, desc):
    if VK_MODE == "clip":
        return publish_vk_clip(path, title, desc)
    if VK_MODE == "manual":
        return publish_vk_manual(path, title, desc)
    if not COMMUNITY_TOKEN:
        raise RuntimeError("VK: не задан VK_COMMUNITY_TOKEN")
    if not GROUP:
        raise RuntimeError("VK: не задан VK_GROUP_ID")
    user_token = vk_refresh_user_token() or USER_TOKEN
    upload_started = False

    def _denied15(e):
        return isinstance(e, VkApiError) and str(e.code) == "15"

    def _pick_token(test_method, **test_p):
        """Определяет токен, который VK реально принимает для метода.

        - error 5 (токен не принят) — пробуем другой токен;
        - error 15 (нет прав) — тоже пробуем другой: ключ сообщества
          может не иметь video, а пользовательский токен — иметь;
        - прочие ошибки (сеть, права на объект) — оставляем COMMUNITY_TOKEN
          и не дёргаем второй токен.

        FIX: если оба токена провалили пробу — печатаем предупреждение.
        Возврат COMMUNITY_TOKEN оставлен для совместимости с вызывающим
        кодом; сам вызов ниже упадёт с понятной VkApiError.
        """
        for tok in (COMMUNITY_TOKEN, user_token):
            if not tok:
                continue
            try:
                vk_api(test_method, tok, **test_p)
                return tok
            except VkApiError as e:
                # 5 — токен не принят, 15 — нет прав, 27 — метод недоступен
                # с авторизацией сообщества. Все три не фатальны: пробуем
                # следующий токен.
                if str(e.code) in ("5", "15", "27", "1051"):
                    continue
                break
            except requests.RequestException:
                break
        print(f"VK: {test_method} — ни один токен не принят пробой, "
              "падаю на COMMUNITY_TOKEN (см. ошибку ниже)")
        return COMMUNITY_TOKEN

    wall_token = _pick_token("wall.get", owner_id=f"-{GROUP}", count=1)
    video_token = _pick_token("video.get", owner_id=f"-{GROUP}", count=1)
    print(f"VK: чтение стены — {'ключ сообщества' if wall_token == COMMUNITY_TOKEN else 'пользовательский токен'}, "
          f"видео — {'ключ сообщества' if video_token == COMMUNITY_TOKEN else 'пользовательский токен'}")

    def _fetch_post(pid):
        """wall.getById с перебором токенов.

        Возвращает items (пустой список, если пост не найден ни одним
        токеном). Если метод не подтвердился из-за ошибки/сети — поднимает
        VkAmbiguous: вызывающий код не должен выдавать это за успех.
        """
        tokens = []
        for tok in (wall_token, user_token, COMMUNITY_TOKEN):
            if tok and tok not in tokens:
                tokens.append(tok)
        last_err = None
        any_ok = False
        for tok in tokens:
            try:
                check = vk_api("wall.getById", tok, posts=f"-{GROUP}_{pid}")
            except VkApiError as e:
                last_err = e
                print(f"VK: wall.getById — error {e.code}: {e.msg[:80]}")
                if str(e.code) in ("5", "15", "27", "1051"):
                    continue
                break
            except requests.RequestException as e:
                last_err = e
                print(f"VK: wall.getById — сеть ({type(e).__name__})")
                break
            except RuntimeError as e:
                last_err = e
                print(f"VK: wall.getById — ошибка ({type(e).__name__})")
                break
            any_ok = True
            items = check.get("items") if isinstance(check, dict) else (check or [])
            if items:
                return items
            # Пустой ответ одним токеном — пробуем остальные: другой токен
            # может видеть пост, который этот не видит.

        # wall.getById может быть недоступен для типа профиля (error 1051).
        # Тогда проверяем пост через wall.get: он уже проверен выше
        # _pick_token("wall.get", ...) и видит ту же стену.
        wall_ok = False
        for tok in tokens:
            try:
                w = vk_api("wall.get", tok, owner_id=f"-{GROUP}", count=100)
            except VkApiError as e:
                last_err = e
                print(f"VK: wall.get — error {e.code}: {e.msg[:80]}")
                if str(e.code) in ("5", "15", "27"):
                    continue
                break
            except requests.RequestException as e:
                last_err = e
                print(f"VK: wall.get — сеть ({type(e).__name__})")
                break
            except RuntimeError as e:
                last_err = e
                print(f"VK: wall.get — ошибка ({type(e).__name__})")
                break
            wall_ok = True
            wall_items = w.get("items") if isinstance(w, dict) else (w or [])
            found = [it for it in wall_items if str(it.get("id")) == str(pid)]
            if found:
                print(f"VK: wall.getById не подтвердил, но wall.get нашёл пост {pid}")
                return found
        if any_ok or wall_ok:
            return []
        raise VkAmbiguous(
            f"VK: wall.getById не подтвердил пост {pid} "
            f"({str(last_err)[:150] if last_err else 'нет ответа'})")

    def _save(wallpost):
        """video.save: ключ сообщества права video не имеет в принципе,
        поэтому загружаем пользовательским токеном в секцию видео группы.
        privacy_view=0 — видео открыто для всех.

        FIX: user_token пробуется ПЕРВЫМ — раньше порядок был обратным,
        и каждый прогон тратил один video.save на гарантированную
        error 15 от community-ключа.
        """
        p = dict(group_id=GROUP, name=title[:120], description=desc[:9000],
                 privacy_view="0", privacy_comment="0")
        if wallpost:
            p["wallpost"] = 1
        last = None
        for tok, label in ((user_token, "пользовательский токен"),
                           (COMMUNITY_TOKEN, "ключ сообщества")):
            if not tok:
                continue
            try:
                s = vk_api("video.save", tok, **p)
                if not s.get("upload_url"):
                    last = RuntimeError(f"VK: video.save не вернул upload_url: {str(s)[:200]}")
                    continue
                s["_tok"] = tok
                print(f"VK: video.save принят ({label}), owner_id={s.get('owner_id')}, "
                      f"video_id={s.get('video_id')}")
                return s
            except VkApiError as e:
                print(f"VK: video.save [{label}] — error {e.code}: {e.msg[:100]}")
                last = e
        raise last or RuntimeError("VK: video.save не удался ни одним токеном")

    def _upload(save):
        """Загрузка файла. FIX: HTTP 4xx — это НЕ «неизвестный статус»,
        а конкретный отказ сервера (битый файл, формат, размер). Раньше
        raise_for_status ловился вызывающим как RequestException и
        превращался в VkAmbiguous → публикация считалась успешной, хотя
        видео на стене не было. Теперь 4xx → RuntimeError (реальный фейл),
        5xx и сетевые обрывы → VkAmbiguous (статус неизвестен).
        """
        nonlocal upload_started
        upload_started = True
        try:
            with open(path, "rb") as f:
                r = requests.post(save["upload_url"], files={"video_file": f}, timeout=900)
        except requests.RequestException as e:
            raise VkAmbiguous(
                f"VK: сеть во время загрузки ({type(e).__name__}) — статус неизвестен")
        if r.status_code >= 500:
            raise VkAmbiguous(f"VK: загрузка {r.status_code} — статус неизвестен")
        try:
            r.raise_for_status()
        except requests.HTTPError as e:
            raise RuntimeError(
                f"VK: загрузка отклонена {r.status_code}: {redact(r.text[:300])}") from e
        try:
            j = r.json()
        except ValueError:
            raise VkAmbiguous("VK: загрузка вернула не JSON")
        if isinstance(j, dict) and j.get("error"):
            raise VkAmbiguous(f"VK: загрузка не удалась: {redact(str(j))[:300]}")
        video_id = save.get("video_id") or (j.get("video_id") if isinstance(j, dict) else None)
        if not video_id:
            raise VkAmbiguous(f"VK: нет video_id: {redact(str(j))[:300]}")
        print(f"VK: видео загружено (video_id={video_id})")
        return video_id

    def _wait_processed(vid, max_polls=None, interval=None):
        """Ждёт окончания обработки видео. Свежезагруженное видео не готово
        к публикации: wall.post по такому вложению падает error 10
        'Internal server error'.

        max_polls и interval можно переопределить через env
        VK_PROCESSING_POLLS / VK_POLL_INTERVAL_SEC — на случай,
        если VK начнёт тормозить сильнее обычного.
        """
        if max_polls is None:
            max_polls = _env_int("VK_PROCESSING_POLLS", 24)
        if interval is None:
            interval = _env_int("VK_POLL_INTERVAL_SEC", 10)
        for poll in range(max_polls):
            try:
                v = vk_api("video.get", video_token, owner_id=f"-{GROUP}",
                           videos=f"-{GROUP}_{vid}", count=1)
                items = (v or {}).get("items") or []
                if items:
                    item = items[0]
                    # Полная карточка видео на первом опросе: privacy, status,
                    # can_* — по ней видно, в каком состоянии VK считает ролик.
                    if poll == 0:
                        fields = ("id", "owner_id", "title", "processing",
                                  "privacy", "duration")
                        card = {k: item.get(k) for k in fields if k in item}
                        print(f"VK: видео (карточка): "
                              f"{json.dumps(card, ensure_ascii=False, default=str)[:500]}")
                    print(f"VK: видео на проверке #{poll + 1}/{max_polls}: "
                          f"processing={item.get('processing')} "
                          f"title={str(item.get('title') or '')[:60]}")
                    if not int(item.get("processing") or 0):
                        return True
            except VkApiError as e:
                print(f"VK: проверка #{poll + 1}/{max_polls} — VkApiError {e.code}: {e.msg[:80]}")
            except requests.RequestException as e:
                print(f"VK: проверка #{poll + 1}/{max_polls} — сеть: {redact(str(e))[:80]}")
            if poll + 1 < max_polls:
                time.sleep(interval)
        print(f"VK: обработка не завершилась за {max_polls * interval} с")
        return False

    try:
        save = _save(True)
        _upload(save)
        pid = save.get("post_id")
        if pid:
            print(f"VK: пост на стене создан (post_id={pid})")
            # VK иногда возвращает post_id из wallpost=1, но пост не доходит
            # до стены (перегрузка, обработка видео, несовпадение owner_id).
            # Дешёвая проверка wall.getById ловит «OK, а поста нет» —
            # без неё main считал бы публикацию успешной при пустой стене.
            # В manual-режиме этой проверки нет by design: там пост публикует
            # человек, и проверять нечего.
            time.sleep(5)
            items = _fetch_post(pid)
            if not items:
                raise VkAmbiguous(
                    f"VK: post_id={pid} есть в ответе video.save, "
                    f"но wall.getById его не нашёл")
            print("VK: пост подтверждён через wall.getById")
            return
        else:
            # post_id не вернулся — подтвердить пост нечем. Раньше это
            # считалось успехом, но «ВСЁ ОПУБЛИКОВАНО» при пустой стене
            # хуже, чем честный неясный статус: state не помечается,
            # повтор не блокируется.
            raise VkAmbiguous(
                "VK: wallpost=1 принят, но post_id не вернулся — "
                "пост не подтверждён")
    except VkAmbiguous:
        raise
    except (RuntimeError, requests.RequestException) as e:
        if isinstance(e, requests.RequestException) and upload_started:
            raise VkAmbiguous("VK: сеть во время загрузки — статус неизвестен")
        print(f"VK: wallpost=1 не удался ({redact(str(e))[:120]}) — перехожу к ручной публикации")

    try:
        upload_started = False
        save = _save(False)
        video_id = _upload(save)
        save_token = save.get("_tok") or COMMUNITY_TOKEN
    except VkAmbiguous:
        raise
    except RuntimeError as e:
        if _denied15(e):
            raise RuntimeError(
                "VK: video.save не удался ни одним токеном (error 15) — "
                "проверьте, что пользовательский токен имеет право video") from None
        raise
    except requests.RequestException as e:
        if upload_started:
            raise VkAmbiguous("VK: сеть во время загрузки — статус неизвестен")
        raise

    # Ждём обработки ПЕРЕД постом — именно её не хватало в прошлый раз.
    _wait_processed(video_id)
    # После окончания обработки VK нужно немного времени, чтобы видео стало
    # доступно для вложений — иначе wall.post может вернуть error 10.
    time.sleep(_env_int("VK_PROCESSING_GRACE_SEC", 15))

    attachment = f"video-{GROUP}_{video_id}"

    def _post_variants():
        """Кому VK разрешает постить вложение. Профильный токен VK ID
        wall.post не даёт (error 1051) — варианты с ним оставлены только
        на крайний случай."""
        variants = []
        seen = set()

        def add(label, tok, from_group):
            if not tok or (tok, from_group) in seen:
                return
            seen.add((tok, from_group))
            variants.append((label, tok, from_group))

        # Ключ сообщества пробуем первым и явно: wall_token мог быть
        # выбран для чтения через VK ID и не подходит для wall.post (1051).
        add("ключ сообщества", COMMUNITY_TOKEN, 1)
        if user_token:
            add("пользовательский токен от группы", user_token, 1)
            add("пользовательский токен от себя", user_token, 0)
        return variants

    def _delete_post(pid):
        """Удаляет пост с перебором доступных токенов."""
        errors = []
        tried = set()
        for label, tok in (("ключ сообщества", COMMUNITY_TOKEN),
                           ("пользовательский токен (чтение стены)", wall_token),
                           ("пользовательский токен", user_token)):
            if not tok or tok in tried:
                continue
            tried.add(tok)
            try:
                vk_api("wall.delete", tok, owner_id=f"-{GROUP}", post_id=pid)
                return
            except Exception as e:
                errors.append(f"{label}: {redact(str(e))[:120]}")
        raise VkAmbiguous(
            f"VK: пост без видео не удалось удалить: {'; '.join(errors)[:300]}")

    def _post_once(tok, from_group, attach=None):
        p = dict(owner_id=f"-{GROUP}", message=desc[:3900])
        if attach:
            p["attachments"] = attach
        if from_group:
            p["from_group"] = 1
        resp = vk_api("wall.post", tok, **p)
        pid = resp.get("post_id")
        if not pid:
            raise RuntimeError(
                f"VK: wall.post не вернул post_id: {redact(str(resp))[:200]}"
            )
        print("VK: видео опубликовано на стене группы")
        return pid

    last_err = None
    pid = None
    if (os.environ.get("VK_DEBUG_NO_ATTACH") or "").strip().lower() in (
            "1", "true", "yes"):
        # Флаг остался в GitHub Variables, но публиковать пост без видео —
        # значит терять ролик и засчитывать его как успешный. Игнорируем.
        print("VK: VK_DEBUG_NO_ATTACH игнорируется — пост без вложения не публикуется")
    for attempt in range(3):
        if attempt:
            if isinstance(last_err, VkApiError) and str(last_err.code) == "10":
                # видео могло «дозревать» — перепроверяем обработку и ждём
                time.sleep(_env_int("VK_RETRY_ON_ERROR10_SEC", 30))
                _wait_processed(video_id, max_polls=6, interval=10)
            else:
                time.sleep(3)
        try:
            for label, tok, fg in _post_variants():
                if not tok:
                    continue
                try:
                    pid = _post_once(tok, fg, attachment)
                    break
                except VkApiError as e:
                    if _denied15(e):
                        raise
                    print(f"VK: wall.post [{label}] — {redact(str(e))[:120]}")
                    last_err = e
                except requests.RequestException as e:
                    print(f"VK: wall.post [{label}] — сеть: {redact(str(e))[:80]}")
                    last_err = e
            if pid:
                break
        except Exception as e:
            if _denied15(e):
                raise RuntimeError(
                    "VK: ни один токен не имеет права на пост (error 15). "
                    "Выдайте ключу сообщества право на стену") from None
            last_err = e
            print(f"VK: wall.post попытка {attempt + 1}/3 — {redact(str(e))[:120]}")
    if pid is None:
        raise RuntimeError(f"VK: wall.post не удался после 3 попыток ({str(last_err)[:150]})")

    time.sleep(3)
    items = _fetch_post(pid)
    if not items:
        raise VkAmbiguous(
            f"VK: wall.post вернул post_id={pid}, но wall.getById пост не нашёл")
    atts = (items[0].get("attachments") if items else None) or []
    if any((a.get("type") == "video") for a in atts):
        return
    print("VK: пост без плеера — ждём обработку и перепощиваем")
    try:
        _delete_post(pid)
    except VkAmbiguous as e:
        print(f"VK: {e}")
        raise
    if not _wait_processed(video_id, max_polls=12, interval=5):
        print("VK: обработка не завершилась — видео останется в разделе Видео")
        return "manual"
    try:
        new_pid = _post_once(COMMUNITY_TOKEN, 1, attachment)
    except Exception as e:
        print(f"VK: перепост не удался ({redact(str(e))[:120]}) — видео в разделе Видео")
        return "manual"
    time.sleep(3)
    items = _fetch_post(new_pid)
    atts = (items[0].get("attachments") if items else None) or []
    if any((a.get("type") == "video") for a in atts):
        print(f"VK: пост подтверждён после перепоста (post_id={new_pid})")
        return
    print("VK: после перепоста видео в посте не найдено")
    return "manual"


def publish_vk_manual(path, title, desc):
    """Полуручной режим: бот грузит видео в раздел Видео группы (это
    работает даже с VK ID-токеном), а пост на стене публикует человек —
    видео в группе появится свежим, сверху списка."""
    if not GROUP:
        raise RuntimeError("VK manual: не задан VK_GROUP_ID")
    if not (COMMUNITY_TOKEN or USER_TOKEN):
        raise RuntimeError("VK manual: не задан ни один токен")
    user_token = vk_refresh_user_token() or USER_TOKEN
    upload_started = False

    p = dict(group_id=GROUP, name=title[:120], description=desc[:9000],
             privacy_view="0", privacy_comment="0")
    save = None
    last = None
    for tok, label in ((user_token, "пользовательский токен"),
                       (COMMUNITY_TOKEN, "ключ сообщества")):
        if not tok:
            continue
        try:
            save = vk_api("video.save", tok, **p)
            if save.get("upload_url"):
                print(f"VK manual: video.save принят ({label}), "
                      f"owner_id={save.get('owner_id')}, video_id={save.get('video_id')}")
                break
        except VkApiError as e:
            print(f"VK manual: video.save [{label}] — error {e.code}: {e.msg[:100]}")
            last = e
            save = None
    if not save or not save.get("upload_url"):
        raise last or RuntimeError("VK manual: video.save не удался")
    vid = save.get("video_id")

    try:
        upload_started = True
        with open(path, "rb") as f:
            r = requests.post(save["upload_url"], files={"video_file": f}, timeout=900)
        r.raise_for_status()
        try:
            j = r.json()
        except ValueError:
            j = {}
        vid = ((j.get("video_id") if isinstance(j, dict) else None) or vid)
        if not vid:
            raise VkAmbiguous(
                f"VK manual: загрузка прошла, но video_id не найден: "
                f"{redact(str(j))[:200]}"
            )
        print(f"VK manual: видео загружено (video_id={vid}) — https://vk.com/video-{GROUP}_{vid}")
    except VkAmbiguous:
        raise
    except requests.RequestException:
        if upload_started:
            raise VkAmbiguous("VK manual: сеть во время загрузки — статус неизвестен") from None
        raise

    print("VK manual: видео в разделе Видео группы — пост опубликуйте вручную")
    return "manual"


def _vk_web_token(user_token):
    """Обмен основного VK ID-токена на «веб-токен» VK.

    shortVideo.* методы принимают только веб-токен (как в vk.com),
    основной токен VK ID на shortVideo.create отвечает error 5.
    Обмен — один POST на login.vk.com, refresh-механизм не затрагивается:
    vk_refresh_user_token остаётся как есть.
    """
    try:
        r = requests.post("https://login.vk.com/?act=web_token", data={
            "version": "1",
            "app_id": "6287487",          # внутренний web-id vk.com
            "access_token": user_token,
        }, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0 Safari/537.36",
            "Origin": "https://vk.com",
        }, timeout=30)
        r.raise_for_status()
        try:
            tok = r.json().get("access_token") or ""
        except ValueError:
            m = re.search(r'"access_token":"(.*?)","expires', r.text)
            tok = m.group(1) if m else ""
        if tok:
            print("VK clip: веб-токен получен")
        else:
            print(f"VK clip: веб-токен не получен: {redact(r.text[:150])}")
        return tok or None
    except requests.RequestException as e:
        print(f"VK clip: обмен на веб-токен упал ({type(e).__name__}: {redact(str(e))[:100]})")
        return None


def publish_vk_clip(path, title, desc, manual_fallback=True):
    """Клипы через shortVideo.*: create → POST upload (поле 'file') →
    edit → publish (license_agree обязателен). При любом отказе —
    полуручной режим, ролик не теряется.

    v12: shortVideo.create пробуется тремя способами по порядку:
      1) веб-токен после обмена основного VK ID-токена (исторический путь);
      2) ключ сообщества НАПРЯМУЮ — у него есть право video, и по
         наблюдениям автоматизаций 2026 года shortVideo.create его
         принимает (это не проверялось в наших прогонах — за один
         дешёвый вызов выясним);
      3) основной VK ID-токен напрямую.
    Каждый способ — один вызов shortVideo.create; отказ переходит к
    следующему, после всех — полуручной режим. edit/publish идут тем
    же токеном, который создал клип — смешивать нельзя.
    """
    if not GROUP:
        raise RuntimeError("VK clip: не задан VK_GROUP_ID")
    user_token = vk_refresh_user_token() or USER_TOKEN
    size = int(os.path.getsize(path))

    def _try_create(tok, label):
        try:
            # client_id=6287487 — внутренний web-id vk.com; в рабочих
            # рецептах shortVideo.create он передаётся явно.
            s = vk_api("shortVideo.create", tok, group_id=GROUP,
                       file_size=size, description=desc[:9000], wallpost=0,
                       v="5.231", client_id=6287487)
        except VkApiError as e:
            print(f"VK clip: shortVideo.create [{label}] — error {e.code}: {e.msg[:100]}")
            return None
        except (requests.RequestException, RuntimeError) as e:
            # Сеть/неясный ответ: shortVideo.create — неидемпотентный POST,
            # клип мог быть создан. Пробовать другой токен или грузить
            # вручную нельзя — это создало бы дубль. Статус неизвестен.
            raise VkAmbiguous(
                f"VK clip: shortVideo.create [{label}] — сеть/неясный ответ "
                f"({type(e).__name__}) — статус неизвестен") from None
        if not isinstance(s, dict) or not s.get("upload_url"):
            print(f"VK clip: shortVideo.create [{label}] — нет upload_url: {str(s)[:150]}")
            return None
        print(f"VK clip: shortVideo.create принят ({label})")
        return s

    web_token = _vk_web_token(user_token) if user_token else None
    candidates = []
    if web_token:
        candidates.append(("веб-токен", web_token))
    if COMMUNITY_TOKEN:
        candidates.append(("ключ сообщества", COMMUNITY_TOKEN))
    if user_token:
        candidates.append(("основной VK ID-токен", user_token))

    s = None
    used = None
    for label, tok in candidates:
        s = _try_create(tok, label)
        if s:
            used = tok
            break
    if not s:
        print("VK clip: ни один способ не принят — перехожу в полуручной режим")
        if not manual_fallback:
            # Видео уже загружено в рамках поста на стене (publish_vk).
            # Повторный video.save создал бы вторую копию ролика в группе.
            # Это НЕ подтверждённая публикация клипа и НЕ ручной режим —
            # отдельная загрузка просто не нужна. PublishSkipped в
            # _try_publish даст "skipped" и не засчитает тему как
            # опубликованную (важно, если пост на стене был ambiguous/manual).
            print("VK clip: ролик уже загружен для поста на стене — "
                  "вторую копию не загружаю; отдельная загрузка не требуется")
            raise PublishSkipped(
                "VK clip: ролик уже на стене — отдельная загрузка не требуется")
        return publish_vk_manual(path, title, desc)

    upload_url = s["upload_url"]
    owner_id = s.get("owner_id")
    video_id = s.get("video_id")

    upload_started = False
    try:
        upload_started = True
        # ВАЖНО: POST с files={'file': f}. PUT/data VK не принимает —
        # сервер в таком случае молча не принимает файл.
        with open(path, "rb") as f:
            r = requests.post(upload_url, files={"file": f}, timeout=900)
        r.raise_for_status()
        try:
            j = r.json()
        except ValueError:
            j = {}
        video_id = ((j.get("video_id") if isinstance(j, dict) else None) or video_id)
        if not video_id:
            raise VkAmbiguous(
                f"VK clip: загрузка прошла, но video_id не найден: "
                f"{redact(str(j))[:200]}"
            )
        print("VK clip: файл загружен")
    except VkAmbiguous:
        raise
    except (requests.RequestException, RuntimeError) as e:
        if isinstance(e, requests.RequestException) and upload_started:
            raise VkAmbiguous("VK clip: сеть во время загрузки — статус неизвестен") from None
        raise

    time.sleep(8)  # дать VK обработать файл, иначе edit/publish ответят 3001

    def _retry(fn, attempts=3, delay=5):
        last = None
        for i in range(attempts):
            try:
                return fn()
            except Exception as e:
                last = e
                print(f"VK clip: попытка {i + 1}/{attempts} — {redact(str(e))[:100]}")
                if i + 1 < attempts:
                    time.sleep(delay)
        raise last

    def _finish_failed(stage, e):
        """edit/publish после загрузки: повторно грузить нельзя (дубль).

        VkApiError — определённый отказ: видео уже в группе, публикацию
        завершает человек (manual). Сеть/иной сбой — статус неизвестен
        (ambiguous), тоже без повторной загрузки.
        """
        if isinstance(e, VkApiError):
            print(f"VK clip: shortVideo.{stage} отклонён ({redact(str(e))[:120]}) — "
                  "видео загружено, публикацию завершите вручную")
            return "manual"
        raise VkAmbiguous(
            f"VK clip: shortVideo.{stage} — сеть/неясный статус "
            f"({type(e).__name__}) — видео загружено, статус не подтверждён")

    try:
        _retry(lambda: vk_api("shortVideo.edit", used,
                              owner_id=owner_id, video_id=video_id,
                              title=title[:120], description=desc[:9000],
                              privacy_view="all", privacy_comment="all",
                              publish_date=0, v="5.231"))
    except Exception as e:
        return _finish_failed("edit", e)

    # Пост на стене из клипа нужен только если VK_MODE=clip — тогда
    # отдельного поста publish_vk не будет. При VK_MODE=wall пост на
    # стене уже делает publish_vk, и wallpost=1 даёт ДУБЛЬ поста.
    clip_wallpost = 0 if VK_MODE == "wall" else 1
    try:
        _retry(lambda: vk_api("shortVideo.publish", used,
                              owner_id=owner_id, video_id=video_id,
                              license_agree=1, publish_date=0,
                              wallpost=clip_wallpost, ref="clips_viewer", v="5.231"))
    except Exception as e:
        return _finish_failed("publish", e)
    if clip_wallpost:
        print(f"VK clip: клип опубликован в Клипах, пост на стене: "
              f"https://vk.com/wall-{GROUP}_{video_id}")
    else:
        print("VK clip: клип опубликован в Клипах (пост на стене сделает publish_vk)")


def send_tg(path, caption):
    if not (TG and TG_CHAT):
        raise RuntimeError("Telegram: не заданы TG_BOT_TOKEN или TG_CHAT_ID")
    size_mb = os.path.getsize(path) / 1024 / 1024
    if size_mb > 50:
        raise PublishSkipped(f"Telegram: файл {size_mb:.1f} МБ > 50 МБ")
    r = None
    for attempt in range(4):
        try:
            with open(path, "rb") as f:
                r = requests.post(f"https://api.telegram.org/bot{TG}/sendVideo",
                                  data={"chat_id": TG_CHAT, "caption": caption[:1000]},
                                  files={"video": f}, timeout=900)
            if r.status_code == 429:
                try:
                    wait = int((r.json().get("parameters") or {}).get("retry_after", 5))
                except (ValueError, TypeError):
                    wait = 5
                print(f"Telegram: 429, ждём {min(wait, 30)} с...")
                time.sleep(min(wait, 30))
                continue
            if r.status_code >= 500:
                # 5xx — перегрузка TG, ретраим с паузой. Один и тот же
                # файл повторно не проблема: TG отвечает 5xx до приёма.
                if attempt == 3:
                    break
                print(f"Telegram: HTTP {r.status_code} ({attempt + 1}/4), ждём 5 с...")
                time.sleep(5)
                continue
            break
        except requests.RequestException as e:
            if attempt == 3:
                raise RuntimeError(f"Telegram: сеть — {type(e).__name__}") from None
            print(f"Telegram: сеть моргнула ({attempt + 1}/4), ждём 5 с...")
            time.sleep(5)
    if r is None:
        raise RuntimeError("Telegram: запрос не выполнился")
    if r.status_code != 200:
        try:
            desc = (r.json().get("description") or "")[:300]
        except ValueError:
            desc = ""
        raise RuntimeError(f"Telegram: HTTP {r.status_code}" + (f" — {desc}" if desc else "")) from None
    try:
        j = r.json()
    except ValueError:
        raise RuntimeError("Telegram: ответ не JSON")
    res = j.get("result") or {}
    if not j.get("ok") or not (res.get("video") or res.get("document")):
        raise RuntimeError(f"Telegram: {redact(str(j))[:300]}")
