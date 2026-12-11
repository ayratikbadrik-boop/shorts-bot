# -*- coding: utf-8 -*-
# Часть проекта generate_short (разбивка из одного файла)

import json, mimetypes, os, time
import requests
from gs_config import COMMUNITY_TOKEN, GROUP, TG, TG_CHAT, USER_TOKEN, V, YT_MADE_FOR_KIDS

# Способ публикации в VK:
# "wall"   — пост на стене (по умолчанию);
# "clip"   — Клипы; если VK откажет — автоматический переход в полуручной режим;
# "manual" — сразу полуручной режим: бот грузит видео и присылает в Telegram
#            ссылку и текст, пост публикует человек.
VK_MODE = (os.environ.get("VK_MODE") or "wall").strip().lower()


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
_access_cache = {"token": None}
_refresh_cache = {"token": None}


def upload_youtube(path, title, desc, tags_str="", lang="ru", thumb_path=None):
    if not os.path.exists(path):
        raise PublishSkipped(f"YouTube: файл {path} отсутствует")
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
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
    resp = yt.videos().insert(part="snippet,status",
        body={"snippet": {"title": title[:95], "description": desc[:4900], "tags": tags,
                          "categoryId": "27", "defaultLanguage": lang_code,
                          "defaultAudioLanguage": lang_code},
              "status": {"privacyStatus": "public",
                          "selfDeclaredMadeForKids": YT_MADE_FOR_KIDS}},
        media_body=MediaFileUpload(path, chunksize=8 * 1024 * 1024, resumable=True)).execute(num_retries=5)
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
            print(f"YouTube: обложка не установилась ({str(e)[:140]})")


def vk_api(method, token, **p):
    p.update({"access_token": token})
    if not p.get("v"):
        p["v"] = V or "5.199"
    r = requests.post(f"https://api.vk.com/method/{method}", data=p, timeout=60)
    r.raise_for_status()
    try:
        j = r.json()
    except ValueError:
        raise RuntimeError(f"VK {method}: ответ не JSON: {r.text[:200]}") from None
    if "error" in j:
        err = j["error"]
        if isinstance(err, dict):
            raise VkApiError(method, err.get("error_code", "?"),
                             str(err.get("error_msg", ""))[:200])
        raise RuntimeError(f"VK {method}: {str(err)[:200]}")
    return j["response"]


def vk_refresh_user_token():
    """Обновляет пользовательский токен VK ID по refresh-токену.

    VK ID: refresh-токен одноразовый — каждый обмен выдаёт НОВЫЙ refresh,
    а старый немедленно инвалидируется. Поэтому:
    1) access кэшируется на весь процесс (RU и EN публикуются с одним токеном);
    2) новый refresh записывается в файл VK_NEW_REFRESH_FILE — отдельный
       шаг workflow обновляет секрет VK_USER_REFRESH через GitHub API.
    Печатать refresh в лог нельзя: лог публичного репозитория открыт.
    """
    if _access_cache["token"]:
        return _access_cache["token"]
    rt = _refresh_cache["token"] or (os.environ.get("VK_USER_REFRESH") or "").strip()
    if not rt:
        print("VK: VK_USER_REFRESH не задан — используем VK_USER_TOKEN как есть")
        return None
    try:
        r = requests.post("https://id.vk.com/oauth2/auth", data={
            "grant_type": "refresh_token",
            "client_id": "54959094",
            "refresh_token": rt,
        }, timeout=30)
        r.raise_for_status()
        j = r.json()
    except (requests.RequestException, ValueError) as e:
        print(f"VK: refresh токена не удался ({str(e)[:120]}) — используем VK_USER_TOKEN как есть")
        return None
    if j.get("error"):
        print(f"VK: refresh токена отклонён: {str(j.get('error_description') or j)[:200]}")
        return None
    new_access = j.get("access_token")
    if not new_access:
        print(f"VK: в ответе refresh нет access_token: {str(j)[:200]}")
        return None
    print("VK: токен VK ID обновлён по refresh_token")
    _access_cache["token"] = new_access
    new_rt = j.get("refresh_token")
    if new_rt and new_rt != rt:
        _refresh_cache["token"] = new_rt
        out = os.environ.get("VK_NEW_REFRESH_FILE") or "vk_new_refresh.txt"
        try:
            with open(out, "w", encoding="utf-8") as f:
                f.write(new_rt)
            print("!!! ВНИМАНИЕ: VK выдал НОВЫЙ refresh_token — старый больше НЕ работает. "
                  f"Новый записан в файл {out}: шаг 'Rotate VK refresh token' обновит "
                  "секрет VK_USER_REFRESH. Если этот шаг не сработает — следующий "
                  "запуск потребует повторной авторизации VK ID.")
        except OSError as e:
            print(f"!!! НОВЫЙ refresh_token записать не удалось ({str(e)[:80]}). "
                  "Старый уже недействителен — следующий запуск потребует повторной авторизации.")
    return new_access


def _tg_message(text):
    """Короткое сообщение в Telegram (для уведомлений). Не мешает основному
    потоку: ошибка отправки не роняет публикацию."""
    if not (TG and TG_CHAT):
        print(f"TG: Telegram не настроен — сообщение не отправлено:\n{text[:500]}")
        return
    try:
        requests.post(f"https://api.telegram.org/bot{TG}/sendMessage",
                      data={"chat_id": TG_CHAT, "text": text[:3900]},
                      timeout=30).raise_for_status()
        print("TG: уведомление отправлено")
    except Exception as e:
        print(f"TG: уведомление не отправлено ({str(e)[:100]})")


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
        """Определяет токен, который VK реально принимает для метода:
        сначала ключ сообщества, при error 5 (токен не принят) —
        пользовательский токен VK ID. Другие ошибки (сеть, права)
        не считаем проблемой токена."""
        for tok in (COMMUNITY_TOKEN, user_token):
            if not tok:
                continue
            try:
                vk_api(test_method, tok, **test_p)
                return tok
            except VkApiError as e:
                if str(e.code) == "5":
                    continue
                break
            except requests.RequestException:
                break
        return COMMUNITY_TOKEN

    wall_token = _pick_token("wall.get", owner_id=f"-{GROUP}", count=1)
    video_token = _pick_token("video.get", owner_id=f"-{GROUP}", count=1)
    print(f"VK: стена — {'ключ сообщества' if wall_token == COMMUNITY_TOKEN else 'пользовательский токен'}, "
          f"видео — {'ключ сообщества' if video_token == COMMUNITY_TOKEN else 'пользовательский токен'}")

    def _save(wallpost):
        """video.save: ключ сообщества права video не имеет в принципе,
        поэтому загружаем пользовательским токеном в секцию видео группы.
        privacy_view=0 — видео открыто для всех."""
        p = dict(group_id=GROUP, name=title[:120], description=desc[:9000],
                 privacy_view="0", privacy_comment="0")
        if wallpost:
            p["wallpost"] = 1
        last = None
        for tok, label in ((COMMUNITY_TOKEN, "ключ сообщества"),
                           (user_token, "пользовательский токен")):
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
        nonlocal upload_started
        upload_started = True
        with open(path, "rb") as f:
            r = requests.post(save["upload_url"], files={"video_file": f}, timeout=900)
        r.raise_for_status()
        try:
            j = r.json()
        except ValueError:
            raise VkAmbiguous("VK: загрузка вернула не JSON")
        if isinstance(j, dict) and j.get("error"):
            raise VkAmbiguous(f"VK: загрузка не удалась: {str(j)[:300]}")
        video_id = save.get("video_id") or (j.get("video_id") if isinstance(j, dict) else None)
        if not video_id:
            raise VkAmbiguous(f"VK: нет video_id: {str(j)[:300]}")
        print(f"VK: видео загружено (video_id={video_id})")
        return video_id

    def _wait_processed(vid, max_polls=24, interval=10, verbose=False):
        """Ждёт окончания обработки видео. Свежезагруженное видео не готово
        к публикации: wall.post по такому вложению падает error 10
        'Internal server error'. До 24 * 10 = 240 секунд."""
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
                        try:
                            dump = json.dumps(item, ensure_ascii=False, default=str)
                            print(f"VK: видео (полная карточка): {dump[:900]}")
                        except Exception:
                            pass
                    print(f"VK: видео на проверке #{poll + 1}/{max_polls}: "
                          f"processing={item.get('processing')} "
                          f"title={str(item.get('title') or '')[:60]}")
                    if not int(item.get("processing") or 0):
                        return True
            except VkApiError as e:
                print(f"VK: проверка #{poll + 1}/{max_polls} — VkApiError {e.code}: {e.msg[:80]}")
            except requests.RequestException as e:
                print(f"VK: проверка #{poll + 1}/{max_polls} — сеть: {str(e)[:80]}")
            if poll + 1 < max_polls:
                time.sleep(interval)
        print(f"VK: обработка не завершилась за {max_polls * interval} с")
        return False

    try:
        save = _save(True)
        _upload(save)
        if save.get("post_id"):
            print(f"VK: пост на стене создан (post_id={save['post_id']})")
        else:
            print("VK: wallpost=1 принят — пост VK создаст автоматически")
        return
    except VkAmbiguous:
        raise
    except (RuntimeError, requests.RequestException) as e:
        if isinstance(e, requests.RequestException) and upload_started:
            raise VkAmbiguous("VK: сеть во время загрузки — статус неизвестен")
        print(f"VK: wallpost=1 не удался ({str(e)[:120]}) — перехожу к ручной публикации")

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
    time.sleep(15)

    attachment = f"video-{GROUP}_{video_id}"

    def _post_variants():
        """Кому VK разрешает постить вложение. Профильный токен VK ID
        wall.post не даёт (error 1051) — варианты с ним оставлены только
        на крайний случай."""
        variants = [("ключ сообщества", wall_token, 1)]
        if user_token:
            variants.append(("пользовательский токен от группы", user_token, 1))
            variants.append(("пользовательский токен от себя", user_token, 0))
        return variants

    def _post_once(tok, from_group, attach=None):
        p = dict(owner_id=f"-{GROUP}", message=desc[:3900])
        if attach:
            p["attachments"] = attach
        if from_group:
            p["from_group"] = 1
        resp = vk_api("wall.post", tok, **p)
        pid = resp.get("post_id")
        if not pid:
            raise RuntimeError(f"VK: wall.post не вернул post_id: {str(resp)[:200]}")
        print("VK: видео опубликовано на стене группы")
        return pid

    last_err = None
    pid = None
    debug_no_attach = False
    for attempt in range(3):
        if attempt:
            if isinstance(last_err, VkApiError) and str(last_err.code) == "10":
                # видео могло «дозревать» — перепроверяем обработку и ждём
                time.sleep(30)
                _wait_processed(video_id, max_polls=6, interval=10, verbose=True)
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
                    print(f"VK: wall.post [{label}] — {str(e)[:120]}")
                    last_err = e
                except requests.RequestException as e:
                    print(f"VK: wall.post [{label}] — сеть: {str(e)[:80]}")
                    last_err = e
            if pid:
                break
        except Exception as e:
            if _denied15(e):
                raise RuntimeError(
                    "VK: ни один токен не имеет права на пост (error 15). "
                    "Выдайте ключу сообщества право на стену") from None
            last_err = e
            print(f"VK: wall.post попытка {attempt + 1}/3 — {str(e)[:120]}")
    if pid is None:
        # Одноразовая диагностика: пост БЕЗ вложения изолирует виновника.
        # Включается переменной репозитория VK_DEBUG_NO_ATTACH=1 (Variables).
        if (os.environ.get("VK_DEBUG_NO_ATTACH") or "").strip().lower() in ("1", "true", "yes"):
            print("VK: VK_DEBUG_NO_ATTACH включён — пробую пост без вложения")
            try:
                pid = _post_once(COMMUNITY_TOKEN, 1, attach=None)
                debug_no_attach = True
                print("VK: пост без вложения ПРОШЁЛ — виновник найден: вложение видео")
            except Exception as e:
                print(f"VK: пост без вложения тоже не прошёл ({str(e)[:120]})")
        if pid is None:
            raise RuntimeError(f"VK: wall.post не удался после 3 попыток ({str(last_err)[:150]})")

    time.sleep(3)
    if debug_no_attach:
        print("VK: диагностика — пост без вложения оставлен как есть")
        return
    try:
        check = vk_api("wall.getById", wall_token, posts=f"-{GROUP}_{pid}")
        items = check.get("items") if isinstance(check, dict) else (check or [])
        atts = (items[0].get("attachments") if items else None) or []
        if any((a.get("type") == "video") for a in atts):
            return
        print("VK: пост без плеера — ждём обработку и перепощиваем")
        vk_api("wall.delete", wall_token, owner_id=f"-{GROUP}", post_id=pid)
    except Exception as e:
        print(f"VK: проверка поста ({str(e)[:100]}) — считаем успех")
        return
    if _wait_processed(video_id, max_polls=12, interval=5):
        try:
            _post_once(COMMUNITY_TOKEN, 1, attachment)
        except Exception as e:
            print(f"VK: перепост не удался ({str(e)[:120]}) — видео в разделе Видео")
    else:
        print("VK: обработка не завершилась — видео останется в разделе Видео")


def publish_vk_manual(path, title, desc):
    """Полуручной режим: бот грузит видео в раздел Видео группы (это
    работает даже с VK ID-токеном), а пост на стене публикует человек —
    ссылку на видео и готовый текст бот присылает в Telegram."""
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
            raise VkAmbiguous(f"VK manual: загрузка прошла, но video_id не найден: {str(j)[:200]}")
        print(f"VK manual: видео загружено (video_id={vid})")
    except VkAmbiguous:
        raise
    except requests.RequestException:
        if upload_started:
            raise VkAmbiguous("VK manual: сеть во время загрузки — статус неизвестен") from None
        raise

    link = f"https://vk.com/video-{GROUP}_{vid}"
    _tg_message(
        "🎬 Видео готово к публикации в VK\n"
        f"{link}\n\n"
        "Как опубликовать:\n"
        "1. Откройте группу → «Написать запись»\n"
        "2. Скрепка → «Видео» → выберите это видео\n"
        "3. Скопируйте текст ниже в поле записи:\n\n"
        f"{title[:100]}\n\n{desc[:2800]}")
    print("VK manual: ссылка и текст отправлены в Telegram")


def publish_vk_clip(path, title, desc):
    if not GROUP:
        raise RuntimeError("VK clip: не задан VK_GROUP_ID")
    user_token = vk_refresh_user_token() or USER_TOKEN
    if not user_token:
        raise PublishSkipped("VK clip: не задан VK_USER_TOKEN")
    upload_started = False

    try:
        # file_size — обязательный параметр метода (размер файла в байтах);
        # v=5.199 — минимальная версия, на которой метод отвечает.
        s = vk_api("shortVideo.create", user_token, owner_id=f"-{GROUP}",
                   file_size=int(os.path.getsize(path)), v="5.199")
    except VkApiError as e:
        # Метод недоступен этому токену/приложению (error 3, 1051 и т. п.)
        # — переходим в полуручной режим: загрузка видео + уведомление в TG.
        print(f"VK clip: shortVideo.create недоступен (error {e.code}: {e.msg[:100]}) "
              "— перехожу в полуручной режим")
        return publish_vk_manual(path, title, desc)
    if not isinstance(s, dict) or not s.get("upload_url"):
        raise RuntimeError(f"VK clip: shortVideo.create не вернул upload_url: {str(s)[:200]}")
    upload_url = s["upload_url"]
    video_id = s.get("video_id")

    try:
        upload_started = True
        with open(path, "rb") as f:
            r = requests.put(upload_url, data=f, timeout=900)
        r.raise_for_status()
        try:
            j = r.json()
        except ValueError:
            j = {}
        video_id = ((j.get("video_id") if isinstance(j, dict) else None) or video_id)
        if not video_id:
            raise VkAmbiguous(f"VK clip: загрузка прошла, но video_id не найден: {str(j)[:200]}")
        print("VK clip: видео загружено")
    except VkAmbiguous:
        raise
    except (requests.RequestException, RuntimeError) as e:
        if isinstance(e, requests.RequestException) and upload_started:
            raise VkAmbiguous("VK clip: сеть во время загрузки — статус неизвестен") from None
        raise

    def _retry(fn, attempts=3, delay=3):
        last = None
        for i in range(attempts):
            try:
                return fn()
            except Exception as e:
                last = e
                print(f"VK clip: попытка {i + 1}/{attempts} — {str(e)[:100]}")
                if i + 1 < attempts:
                    time.sleep(delay)
        raise last

    _retry(lambda: vk_api("shortVideo.edit", user_token, owner_id=f"-{GROUP}",
                          video_id=video_id, title=title[:120], v="5.199"))
    _retry(lambda: vk_api("shortVideo.publish", user_token, owner_id=f"-{GROUP}",
                          video_id=video_id, v="5.199"))
    print("VK clip: клип опубликован в Клипах сообщества")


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
        raise RuntimeError(f"Telegram: {str(j)[:300]}")
