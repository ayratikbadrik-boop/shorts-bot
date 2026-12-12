"""Telegram-нотификации: успех/провал прогона."""
import os
import requests

TG_TOKEN = os.getenv("TG_BOT_TOKEN", "")
TG_CHAT_ID = os.getenv("TG_CHAT_ID", "")


def _send(text: str) -> None:
    if not TG_TOKEN or not TG_CHAT_ID:
        print("[notify] TG_BOT_TOKEN/TG_CHAT_ID не заданы — пропускаю")
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={
                "chat_id": TG_CHAT_ID,
                "text": text[:4000],
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
    except Exception as e:
        print(f"[notify] не удалось отправить: {e}")


def notify_success(run_id: str, topic: str, url: str = "") -> None:
    link = f'\n<a href="{url}">смотреть</a>' if url else ""
    _send(f"✅ <b>Опубликовано</b>\nrun: <code>{run_id}</code>\nтопик: {topic}{link}")


def notify_failure(run_id: str, stage: str, error: str) -> None:
    _send(
        f"❌ <b>Упало</b>\nrun: <code>{run_id}</code>\n"
        f"стадия: {stage}\n<pre>{str(error)[:1500]}</pre>"
    )
