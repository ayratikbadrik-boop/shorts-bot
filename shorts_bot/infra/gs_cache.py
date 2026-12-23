"""Кэш артефактов прогона по стадиям — не платим дважды за одно и то же."""
import hashlib
import json
import os
import threading
from pathlib import Path
from typing import Any

from shorts_bot.infra.gs_settings import get_raw, get_str

RUNS_DIR = Path(get_str("RUNS_DIR", "runs"))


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

# ---------- кэш картинок: ключ с backend/моделью/параметрами ----------

IMAGE_CACHE_KEY_VERSION = "v2"


def image_cache_key(img_prompt: str, master: str, style: str) -> str:
    """Ключ файла кэша картинок.

    Раньше ключ был sha1("prompt|master|style"), то есть смена backend
    (use_hf_image/gen_backend), модели, Space или размеров/параметров
    генерации возвращала старую картинку от другого генератора. Теперь
    все параметры, влияющие на результат, входят в ключ; версия ключа
    позволяет инвалидировать весь кэш при изменении схемы.
    """
    def norm(key: str, default: str = "") -> str:
        return (get_raw(key) or default).strip()

    use_hf = norm("USE_HF_IMAGE", "off").lower() in ("1", "on", "true", "yes", "y")
    parts = [
        "imgcache", IMAGE_CACHE_KEY_VERSION,
        str(img_prompt), str(master), str(style),
        f"hf={int(use_hf)}",
        f"backend={norm('GEN_BACKEND', 'hf').lower()}",
        f"model={norm('HF_IMAGE_MODEL', 'black-forest-labs/FLUX.1-schnell')}",
        f"space={norm('HF_IMAGE_SPACE')}",
        f"w={norm('HF_IMG_W', '768')}",
        f"h={norm('HF_IMG_H', '1344')}",
        f"steps={norm('HF_IMAGE_STEPS')}",
        f"guidance={norm('HF_IMAGE_GUIDANCE_SCALE')}",
        f"seed={norm('HF_IMAGE_SEED')}",
        f"rand={norm('HF_IMAGE_RANDOMIZE_SEED')}",
    ]
    payload = "\x1f".join(parts).encode("utf-8")
    return hashlib.sha1(payload).hexdigest()[:16]


# ── Счётчики кэш-хитов для run_summary.json ────────────────────────────
# Простая статистика за процесс: кто из стадий реально попал в кэш,
# а кто платил за генерацию. Ничего не читает с диска.
_CACHE_STATS = {
    "tts": {"hits": 0, "misses": 0},
    "images": {"hits": 0, "misses": 0},
}
# Счётчики общие на процесс: при параллельной генерации (пулы сцен)
# record_cache_* зовутся из потоков — инкременты под локом, без потерь.
_CACHE_STATS_LOCK = threading.Lock()


def reset_cache_stats() -> None:
    with _CACHE_STATS_LOCK:
        for kind in _CACHE_STATS:
            _CACHE_STATS[kind] = {"hits": 0, "misses": 0}


def record_cache_hit(kind: str) -> None:
    with _CACHE_STATS_LOCK:
        if kind in _CACHE_STATS:
            _CACHE_STATS[kind]["hits"] += 1


def record_cache_miss(kind: str) -> None:
    with _CACHE_STATS_LOCK:
        if kind in _CACHE_STATS:
            _CACHE_STATS[kind]["misses"] += 1


def get_cache_stats() -> dict:
    with _CACHE_STATS_LOCK:
        stats: dict[str, Any] = {
            kind: {"hits": int(v["hits"]), "misses": int(v["misses"])}
            for kind, v in _CACHE_STATS.items()
        }
    hits = sum(v["hits"] for v in stats.values())
    misses = sum(v["misses"] for v in stats.values())
    stats["hits"] = hits
    stats["misses"] = misses
    return stats
