"""Кэш артефактов прогона по стадиям — не платим дважды за одно и то же."""
import json
import os
from pathlib import Path

RUNS_DIR = Path(os.getenv("RUNS_DIR", "runs"))


def _run_dir_path(run_id: str) -> Path:
    """Только путь, без создания папки.

    FIX: раньше _meta_path вызывал run_dir(), который делал mkdir —
    значит любой get_meta/stage_done создавал пустую runs/<run_id>/
    с побочным эффектом на чтение. Теперь чтение чистое: папка
    появляется только в run_dir() при реальной записи.
    """
    return RUNS_DIR / run_id


def run_dir(run_id: str) -> Path:
    d = _run_dir_path(run_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _meta_path(run_id: str) -> Path:
    return _run_dir_path(run_id) / "meta.json"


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
    """Атомарная запись meta.json (tmp + os.replace).

    FIX: Path.write_text не атомарна. Убийство процесса (timeout CI,
    OOM, SIGKILL) посреди записи оставляло обрезанный meta.json,
    get_meta() тихо возвращал {"stages_done": []}, и стадия переделывалась
    на следующем прогоне. Потеря работы, не публикации (защита от дублей
    в gs_state.mark_published), но всё равно неприятная. Теперь как
    gs_state._save: пишем в .tmp, fsync, replace.
    """
    meta = get_meta(run_id)
    if stage not in meta.setdefault("stages_done", []):
        meta["stages_done"].append(stage)
    p = _meta_path(run_id)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        print(f"cache: не удалось создать {p.parent} ({e})")
        return
    tmp = p.with_name(p.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    except OSError as e:
        print(f"cache: не удалось сохранить meta ({type(e).__name__}: {str(e)[:80]})")
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
