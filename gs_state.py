"""State-файл: защита от дублей публикаций, учёт топиков, лог провалов."""
import json
import os
from datetime import datetime, timedelta
from pathlib import Path

STATE_PATH = Path(os.getenv("STATE_PATH", "state.json"))
TOPIC_COOLDOWN_DAYS = int(os.getenv("TOPIC_COOLDOWN_DAYS", "7"))


def _load() -> dict:
    if not STATE_PATH.exists():
        return {"published": [], "topics_used": {}, "failed": []}
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"published": [], "topics_used": {}, "failed": []}


def _save(state: dict) -> None:
    STATE_PATH.write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def is_published(run_id: str) -> bool:
    return run_id in _load().get("published", [])


def mark_published(run_id: str, topic: str, url: str = "") -> None:
    state = _load()
    state.setdefault("published", []).append(run_id)
    state.setdefault("topics_used", {})[topic] = datetime.utcnow().isoformat()
    _save(state)


def topic_on_cooldown(topic: str) -> bool:
    last = _load().get("topics_used", {}).get(topic)
    if not last:
        return False
    try:
        last_dt = datetime.fromisoformat(last)
    except Exception:
        return False
    return datetime.utcnow() - last_dt < timedelta(days=TOPIC_COOLDOWN_DAYS)


def mark_failed(run_id: str, stage: str, error: str) -> None:
    state = _load()
    state.setdefault("failed", []).append({
        "run_id": run_id,
        "stage": stage,
        "error": str(error)[:2000],
        "ts": datetime.utcnow().isoformat(),
    })
    state["failed"] = state["failed"][-200:]
    _save(state)
