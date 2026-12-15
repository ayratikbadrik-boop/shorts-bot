"""State-файл: защита от дублей публикаций, учёт топиков, лог провалов."""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from gs_redact import redact

STATE_PATH = Path(os.getenv("STATE_PATH", "state.json"))
TOPIC_COOLDOWN_DAYS = int(os.getenv("TOPIC_COOLDOWN_DAYS", "7"))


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
    """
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


def is_published(run_id: str) -> bool:
    return run_id in _load().get("published", [])


def mark_published(run_id: str, topic: str, url: str = "") -> None:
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
