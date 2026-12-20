"""State-файл: защита от дублей публикаций, учёт топиков, лог провалов."""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from gs_env import env_int
from gs_redact import redact

STATE_PATH = Path(os.getenv("STATE_PATH", "state.json"))
TOPIC_COOLDOWN_DAYS = env_int("TOPIC_COOLDOWN_DAYS", 7)


def _empty() -> dict:
    return {"published": [], "topics_used": {}, "failed": []}


def _load() -> dict:
    if not STATE_PATH.exists():
        return _empty()
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("state.json не объект")
        return data
    except Exception as e:
        # Раньше битый state молча превращался в пустой: терялись
        # published/cooldown, и следующий прогон мог опубликовать дубль.
        # Сохраняем повреждённый файл для разбора и громко пишем в лог.
        backup = STATE_PATH.with_name(STATE_PATH.name + ".corrupt")
        try:
            if STATE_PATH.exists():
                os.replace(STATE_PATH, backup)
            print(f"state: файл повреждён ({type(e).__name__}: {redact(str(e))[:80]}) — "
                  f"сохранён как {backup.name}, состояние начинается заново")
        except OSError:
            print(f"state: файл повреждён ({type(e).__name__}) — "
                  f"не удалось сохранить копию")
        return _empty()


def _save(state: dict) -> None:
    """Атомарная запись: tmp + rename. Иначе убийство процесса посреди
    write_text оставляет обрезанный state.json, _load тихо возвращает
    пустое состояние, и следующий прогон повторно публикует тот же ролик.

    Ошибка записи КРИТИЧНА: раньше OSError проглатывался, и прогон
    продолжался, считая state сохранённым (потеря защиты от дублей).
    Теперь после очистки tmp исключение пробрасывается вызывающему.
    """
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    tmp = STATE_PATH.with_name(STATE_PATH.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, STATE_PATH)
    except OSError as e:
        print(f"state: не удалось сохранить ({type(e).__name__}: {redact(str(e))[:80]})")
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _publications(state: dict) -> dict:
    pubs = state.get("publications")
    return pubs if isinstance(pubs, dict) else {}


def is_published(run_id: str, platform: str | None = None) -> bool:
    """Опубликован ли прогон.

    platform=None — любая подтверждённая публикация (как раньше).
    platform задан — подтверждена ли публикация именно на этой платформе.
    Старый формат state.json (только список published) читается как
    «опубликовано на всех платформах»: лучше пропустить дубль, чем
    повторить публикацию.
    """
    if platform:
        return is_platform_published(run_id, platform)
    state = _load()
    if run_id in state.get("published", []):
        return True
    run = _publications(state).get(run_id)
    if isinstance(run, dict):
        return any(
            isinstance(rec, dict) and rec.get("status") == "ok"
            for rec in run.values()
        )
    return False


def is_platform_published(run_id: str, platform: str) -> bool:
    """Подтверждена ли публикация run_id на платформе (youtube/vk/vk_clip/telegram)."""
    platform = (platform or "").strip().lower()
    if not platform:
        return False
    state = _load()
    run = _publications(state).get(run_id)
    if isinstance(run, dict):
        rec = run.get(platform)
        return isinstance(rec, dict) and rec.get("status") == "ok"
    # Старый формат без publications: run_id в published = все платформы ok.
    return run_id in state.get("published", [])


def published_platforms(run_id: str) -> set:
    """Множество платформ с подтверждённой публикацией (status == ok)."""
    state = _load()
    run = _publications(state).get(run_id)
    if isinstance(run, dict):
        return {
            p for p, rec in run.items()
            if isinstance(rec, dict) and rec.get("status") == "ok"
        }
    if run_id in state.get("published", []):
        return {"*"}  # legacy: все платформы
    return set()


PUBLICATION_STATUSES = ("ok", "manual", "ambiguous", "failed", "skipped")


def record_publication(run_id: str, platform: str, status: str,
                       topic: str = "", url: str = "") -> None:
    """Записать результат публикации на платформе.

    Идемпотентно: повторная запись не плодит дублей; подтверждённый ok
    никогда не понижается до manual/ambiguous/failed/skipped.
    """
    platform = (platform or "").strip().lower()
    if not platform:
        raise ValueError("record_publication: пустая платформа")
    status = (status or "").strip().lower()
    if status not in PUBLICATION_STATUSES:
        raise ValueError(f"record_publication: неизвестный статус {status!r}")
    state = _load()
    pubs = state.setdefault("publications", {})
    run = pubs.setdefault(run_id, {})
    prev = run.get(platform)
    if isinstance(prev, dict) and prev.get("status") == "ok" and status != "ok":
        return
    ts = datetime.now(timezone.utc).isoformat()
    rec = {"status": status, "ts": ts}
    if topic:
        rec["topic"] = topic
    if url:
        rec["url"] = url
    elif isinstance(prev, dict) and prev.get("url"):
        rec["url"] = prev["url"]
    run[platform] = rec
    if status == "ok":
        published = state.setdefault("published", [])
        if run_id not in published:
            published.append(run_id)
        if topic:
            state.setdefault("topics_used", {})[topic] = ts
    _save(state)


def mark_published(run_id: str, topic: str, url: str = "",
                   platform: str | None = None) -> None:
    """Старый API (run_id + тема) + платформенная запись при platform.

    platform=None сохраняет прежнее поведение (список published) для
    совместимости; platform=... пишет запись в publications[run_id][platform].
    """
    if platform:
        record_publication(run_id, platform, "ok", topic=topic, url=url)
        return
    state = _load()
    published = state.setdefault("published", [])
    # Идемпотентность: если уже помечен (например, повторный вызов после
    # частичного сбоя) — не добавляем дубль.
    if run_id in published:
        return
    published.append(run_id)
    # FIX: utcnow() deprecated с 3.12 и станет ошибкой позже.
    # Пишем tz-aware UTC; старые naive-записи корректно читаются ниже.
    state.setdefault("topics_used", {})[topic] = datetime.now(timezone.utc).isoformat()
    _save(state)


# ---------- единый журнал тем (state.json: topics_used) ----------

def used_topics() -> list:
    """Темы из единственного источника истины (state.json.topics_used),
    в порядке добавления (старые → новые)."""
    topics = _load().get("topics_used")
    if not isinstance(topics, dict):
        return []
    return [str(t).strip() for t in topics.keys() if str(t).strip()]


def has_used_topic(topic: str) -> bool:
    key = (topic or "").strip().lower()
    return bool(key) and key in {
        str(t).strip().lower() for t in used_topics()
    }


def add_used_topic(topic: str, ts: str | None = None) -> bool:
    """Добавить тему в topics_used. True — новая запись, False — уже была."""
    topic = (topic or "").strip()
    if not topic:
        return False
    state = _load()
    topics = state.setdefault("topics_used", {})
    low = {str(k).strip().lower() for k in topics.keys()}
    if topic.lower() in low:
        return False
    topics[topic] = ts or datetime.now(timezone.utc).isoformat()
    _save(state)
    return True


def import_used_topics(topics: list, ts: str | None = None) -> int:
    """Миграция: добавить темы из старого used_topics.txt в state.json."""
    state = _load()
    existing = state.setdefault("topics_used", {})
    low = {str(k).strip().lower() for k in existing.keys()}
    added = 0
    stamp = ts or datetime.now(timezone.utc).isoformat()
    for raw in topics:
        topic = str(raw or "").strip()
        if not topic or topic.lower() in low:
            continue
        existing[topic] = stamp
        low.add(topic.lower())
        added += 1
    if added:
        _save(state)
    return added


def topic_on_cooldown(topic: str) -> bool:
    last = _load().get("topics_used", {}).get(topic)
    if not last:
        return False
    try:
        last_dt = datetime.fromisoformat(last)
    except Exception:
        return False
    # FIX: в старых state.json хранится naive-UTC. Приводим к tz-aware,
    # иначе вычитание aware - naive падает TypeError на Python 3.11+.
    if last_dt.tzinfo is None:
        last_dt = last_dt.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - last_dt < timedelta(days=TOPIC_COOLDOWN_DAYS)


def mark_failed(run_id: str, stage: str, error: str) -> None:
    state = _load()
    state.setdefault("failed", []).append({
        "run_id": run_id,
        "stage": stage,
        "error": redact(str(error))[:2000],
        "ts": datetime.now(timezone.utc).isoformat(),
    })
    state["failed"] = state["failed"][-200:]
    _save(state)
