"""Кэш артефактов прогона по стадиям — не платим дважды за одно и то же."""
import json
import os
from pathlib import Path

RUNS_DIR = Path(os.getenv("RUNS_DIR", "runs"))


def run_dir(run_id: str) -> Path:
    d = RUNS_DIR / run_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def _meta_path(run_id: str) -> Path:
    return run_dir(run_id) / "meta.json"


def get_meta(run_id: str) -> dict:
    p = _meta_path(run_id)
    if not p.exists():
        return {"stages_done": []}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {"stages_done": []}


def stage_done(run_id: str, stage: str) -> bool:
    return stage in get_meta(run_id).get("stages_done", [])


def mark_stage(run_id: str, stage: str) -> None:
    meta = get_meta(run_id)
    if stage not in meta.setdefault("stages_done", []):
        meta["stages_done"].append(stage)
    _meta_path(run_id).write_text(
        json.dumps(meta, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
