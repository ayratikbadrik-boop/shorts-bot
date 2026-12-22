"""Telegram-нотификации: успех/провал прогона.

Статусные уведомления (успех, провал, ручное завершение, неясный статус)
ВЫКЛЮЧЕНЫ по умолчанию и НИКОГДА не идут в канал публикаций (TG_CHAT_ID):
они отправляются только в отдельный админ-чат TG_STATUS_CHAT_ID.

Как включить статусы в отдельном админ-чате:
  1. В Settings → Secrets добавь TG_STATUS_CHAT_ID = <id админ-чата>.
  2. В Settings → Variables задай TG_NOTIFY_STATUSES = on.

Если TG_STATUS_CHAT_ID не задан, статусные уведомления не отправляются
даже при TG_NOTIFY_STATUSES=on — в канал публикаций они не попадут.
Видео по-прежнему отправляется через send_tg() из gs_publish.py — это
отдельная функция, флаг TG_NOTIFY_STATUSES её НЕ затрагивает.
"""
import html
import requests
from shorts_bot.infra.gs_redact import redact
from shorts_bot.infra.gs_settings import get_flag, get_secret, get_str

_clean_env = get_str

TG_TOKEN = get_secret("TG_BOT_TOKEN")
# Статусы идут ТОЛЬКО в отдельный админ-чат; TG_CHAT_ID (канал публикаций)
# для статусных уведомлений не используется.
TG_STATUS_CHAT_ID = get_secret("TG_STATUS_CHAT_ID")


def _flag(name: str, default: str = "off") -> bool:
    # Разбор — через gs_settings.get_flag; неизвестное непустое значение
    # по-прежнему считается включённым (прежнее поведение).
    return get_flag(name, default)


# Главный выключатель статусных уведомлений.
# "off" (по умолчанию) — notify_success/notify_failure/notify_manual ничего не шлют.
# "on" — шлют в TG_STATUS_CHAT_ID, если он задан (канал публикаций не используется).
NOTIFY_ENABLED = _flag("TG_NOTIFY_STATUSES", "off")


def _esc(value) -> str:
    # parse_mode=HTML — любые <,>,& в теме/ошибке ломают запрос 400,
    # и _send молча глотает исключение → уведомление теряется.
    # html.escape + str() гарантируют валидный текст.
    return html.escape(redact(value), quote=False)


def _send(text: str) -> None:
    if not NOTIFY_ENABLED:
        # Статусные уведомления отключены — не шлём ничего.
        # Это НЕ влияет на отправку видео (send_tg в gs_publish.py).
        return
    if not TG_TOKEN or not TG_STATUS_CHAT_ID:
        print("[notify] статусные уведомления пропущены: не заданы TG_BOT_TOKEN/TG_STATUS_CHAT_ID "
              "(канал публикаций TG_CHAT_ID не используется)")
        return
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={
                "chat_id": TG_STATUS_CHAT_ID,
                "text": text[:4000],
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        if r.status_code != 200:
            body = redact(r.text[:200])
            if TG_TOKEN:
                body = body.replace(TG_TOKEN, "***")
            print(f"[notify] HTTP {r.status_code}: {body}")
    except Exception as e:
        # Не логируем str(e): requests кладёт в текст исключения полный URL
        # с TG_TOKEN. Достаточно типа ошибки.
        print(f"[notify] не удалось отправить: {type(e).__name__}")


def notify_success(run_id: str, topic: str, url: str = "", manual=None,
                   ambiguous=None) -> None:
    link = ""
    if url and url.startswith(("http://", "https://")):
        link = f'\n<a href="{html.escape(url, quote=True)}">смотреть</a>'
    manual_line = ""
    if manual:
        manual_line = f"\n⚠️ Вручную завершить: {_esc(', '.join(manual))}"
    if ambiguous:
        manual_line += f"\n⚠️ Статус не подтверждён: {_esc(', '.join(ambiguous))}"
    _send(
        f"✅ <b>Опубликовано</b>\n"
        f"run: <code>{_esc(run_id)}</code>\n"
        f"топик: {_esc(topic)}{manual_line}{link}",
    )


def notify_manual(run_id: str, topic: str, manual=None, ambiguous=None,
                  url: str = "") -> None:
    """Уведомление о публикациях, которые надо завершить/проверить вручную.

    Шлётся только при TG_NOTIFY_STATUSES=on и заданном TG_STATUS_CHAT_ID
    (отдельный админ-чат; канал публикаций TG_CHAT_ID не используется).
    """
    lines = [
        "⚠️ <b>Требуется ручное завершение</b>",
        f"run: <code>{_esc(run_id)}</code>",
        f"топик: {_esc(topic)}",
    ]
    if manual:
        lines.append(f"Завершить вручную: {_esc(', '.join(manual))}")
    if ambiguous:
        lines.append(f"Статус не подтверждён: {_esc(', '.join(ambiguous))}")
    if url and url.startswith(("http://", "https://")):
        lines.append(f'<a href="{html.escape(url, quote=True)}">смотреть</a>')
    _send("\n".join(lines))


def notify_failure(run_id: str, stage: str, error: str) -> None:
    _send(
        f"❌ <b>Упало</b>\n"
        f"run: <code>{_esc(run_id)}</code>\n"
        f"стадия: {_esc(stage)}\n"
        f"<pre>{_esc(str(error))[:1500]}</pre>"
    )
