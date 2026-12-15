"""Telegram-нотификации: успех/провал прогона.

Статусные уведомления (успех/провал) ОТКЛЮЧЕНЫ по умолчанию:
они шли в тот же чат, куда публикуются видео (TG_CHAT_ID), и засоряли канал.
Видео по-прежнему отправляется через send_tg() из gs_publish.py — это
отдельная функция, её отключение здесь НЕ затрагивает.

Включить статусы обратно (например, в отдельный админ-чат):
  1. Заведи второй чат/канал для статусов, узнай его chat_id.
  2. В Settings → Secrets добавь TG_STATUS_CHAT_ID = <id>.
  3. В Settings → Variables добавь TG_NOTIFY_STATUSES = on.
  4. В workflow в шаг "Run generator" добавь:
       TG_STATUS_CHAT_ID: ${{ secrets.TG_STATUS_CHAT_ID }}
     (если не задан — статусы пойдут в TG_CHAT_ID, как раньше).
"""
import html
import os
import requests

TG_TOKEN = os.getenv("TG_BOT_TOKEN", "")
# Статусы шлём в TG_STATUS_CHAT_ID, если он задан; иначе — в TG_CHAT_ID.
# Но по умолчанию статусы вообще выключены (см. NOTIFY_ENABLED ниже).
TG_CHAT_ID = os.getenv("TG_STATUS_CHAT_ID") or os.getenv("TG_CHAT_ID", "")


def _flag(name: str, default: str = "off") -> bool:
    raw = (os.getenv(name) or default).strip().lower()
    return raw not in ("off", "0", "no", "false")


# Главный выключатель статусных уведомлений.
# "off" (по умолчанию) — notify_success/notify_failure ничего не шлют.
# "on" — шлют (в TG_STATUS_CHAT_ID или, если он не задан, в TG_CHAT_ID).
NOTIFY_ENABLED = _flag("TG_NOTIFY_STATUSES", "off")


def _esc(value) -> str:
    # parse_mode=HTML — любые <,>,& в теме/ошибке ломают запрос 400,
    # и _send молча глотает исключение → уведомление теряется.
    # html.escape + str() гарантируют валидный текст.
    return html.escape(str(value), quote=False)


def _send(text: str) -> None:
    if not NOTIFY_ENABLED:
        # Статусные уведомления отключены — не шлём ничего.
        # Это НЕ влияет на отправку видео (send_tg в gs_publish.py).
        return
    if not TG_TOKEN or not TG_CHAT_ID:
        print("[notify] TG_BOT_TOKEN/TG_CHAT_ID не заданы — пропускаю")
        return
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={
                "chat_id": TG_CHAT_ID,
                "text": text[:4000],
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        if r.status_code != 200:
            print(f"[notify] HTTP {r.status_code}: {r.text[:200]}")
    except Exception as e:
        print(f"[notify] не удалось отправить: {e}")


def notify_success(run_id: str, topic: str, url: str = "", manual=None) -> None:
    link = ""
    if url and url.startswith(("http://", "https://")):
        link = f'\n<a href="{html.escape(url, quote=True)}">смотреть</a>'
    manual_line = ""
    if manual:
        manual_line = f"\n⚠️ Вручную завершить: {_esc(', '.join(manual))}"
    _send(
        f"✅ <b>Опубликовано</b>\n"
        f"run: <code>{_esc(run_id)}</code>\n"
        f"топик: {_esc(topic)}{manual_line}{link}"
    )


def notify_failure(run_id: str, stage: str, error: str) -> None:
    _send(
        f"❌ <b>Упало</b>\n"
        f"run: <code>{_esc(run_id)}</code>\n"
        f"стадия: {_esc(stage)}\n"
        f"<pre>{_esc(str(error))[:1500]}</pre>"
    )
