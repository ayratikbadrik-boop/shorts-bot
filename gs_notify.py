"""Telegram-нотификации: успех/провал прогона."""
import html
import os
import requests

TG_TOKEN = os.getenv("TG_BOT_TOKEN", "")
TG_CHAT_ID = os.getenv("TG_CHAT_ID", "")


def _esc(value) -> str:
    # FIX: parse_mode=HTML — любые <,>,& в теме/ошибке ломают запрос 400,
    # и _send молча глотает исключение → уведомление теряется.
    # html.escape + str() гарантируют валидный текст.
    return html.escape(str(value), quote=False)


def _send(text: str) -> None:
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
            # FIX: раньше любой не-200 (в т.ч. 400 из-за кривого HTML)
            # проходил молча — теперь хотя бы видно в логе.
            print(f"[notify] HTTP {r.status_code}: {r.text[:200]}")
    except Exception as e:
        print(f"[notify] не удалось отправить: {e}")


def notify_success(run_id: str, topic: str, url: str = "") -> None:
    # FIX: url тоже экранируем и проверяем на схему — вредоносный url с
    # кавычками ломал href, а javascript: открыл бы XSS в клиенте TG.
    link = ""
    if url and url.startswith(("http://", "https://")):
        link = f'\n<a href="{html.escape(url, quote=True)}">смотреть</a>'
    _send(
        f"✅ <b>Опубликовано</b>\n"
        f"run: <code>{_esc(run_id)}</code>\n"
        f"топик: {_esc(topic)}{link}"
    )


def notify_failure(run_id: str, stage: str, error: str) -> None:
    _send(
        f"❌ <b>Упало</b>\n"
        f"run: <code>{_esc(run_id)}</code>\n"
        f"стадия: {_esc(stage)}\n"
        f"<pre>{_esc(str(error))[:1500]}</pre>"
    )
