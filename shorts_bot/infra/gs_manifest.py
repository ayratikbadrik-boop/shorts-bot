# -*- coding: utf-8 -*-
"""Манифест прогона: runs/<run_id>/manifest.json.

Манифест — снимок всего, что нужно для публикации без генерации
(`generate_short.py --stage publish --run-id <id>`): заголовки/описание/
теги/файлы/обложки/флаги целей. Пишется в обычном прогоне до публикации,
чтобы существовал даже при частичном сбое.

Формат: JSON, UTF-8, indent=2, schema_version=1. Запись атомарная
(temp в той же папке + os.replace).
"""
import json
import os
import tempfile
from pathlib import Path

SCHEMA_VERSION = 1
MANIFEST_NAME = "manifest.json"


class ManifestError(Exception):
    """Понятная ошибка выбора/чтения манифеста (CLI печатает её без трассировки)."""


def manifest_path(run_dir) -> str:
    return os.path.join(str(run_dir), MANIFEST_NAME)


def write_manifest(run_dir, manifest: dict) -> str:
    """Атомарно записать manifest.json в run_dir. Возвращает путь файла."""
    run_dir = str(run_dir)
    os.makedirs(run_dir, exist_ok=True)
    data = dict(manifest)
    data.setdefault("schema_version", SCHEMA_VERSION)
    path = manifest_path(run_dir)
    fd, tmp_path = tempfile.mkstemp(
        prefix=".manifest.", suffix=".tmp", dir=run_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            try:
                fh.flush()
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return path


def load_manifest(path) -> dict:
    """Прочитать и провалидировать manifest.json (иначе ManifestError)."""
    path = str(path)
    if not os.path.isfile(path):
        raise ManifestError(f"манифест не найден: {path}")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as e:
        raise ManifestError(
            f"манифест повреждён ({path}): {type(e).__name__}: {e}") from e
    if not isinstance(data, dict):
        raise ManifestError(
            f"манифест повреждён ({path}): ожидался JSON-объект")
    ver = data.get("schema_version")
    if ver != SCHEMA_VERSION:
        raise ManifestError(
            f"неподдерживаемая версия манифеста {ver!r} ({path}): "
            f"нужна schema_version={SCHEMA_VERSION}")
    if not str(data.get("run_id") or "").strip():
        raise ManifestError(f"в манифесте нет run_id: {path}")
    return data


def find_runs(runs_dir) -> list:
    """[(run_dir, manifest_path, mtime)] для runs/*/manifest.json, свежие первыми."""
    root = Path(runs_dir)
    if not root.is_dir():
        return []
    found = []
    for child in root.iterdir():
        try:
            if not child.is_dir():
                continue
            mp = child / MANIFEST_NAME
            if not mp.is_file():
                continue
            mtime = mp.stat().st_mtime
        except OSError:
            continue
        found.append((str(child), str(mp), mtime))
    found.sort(key=lambda item: (item[2], item[0]), reverse=True)
    return found


def _available_runs(root) -> str:
    runs = find_runs(root)
    if not runs:
        return "прогонов с манифестом нет"
    ids = [os.path.basename(r[0]) for r in runs[:5]]
    tail = ", ..." if len(runs) > 5 else ""
    return "есть: " + ", ".join(ids) + tail


def resolve_run(runs_dir, run_id=None, run_dir_path=None):
    """Найти (run_id, run_dir, manifest) для publish-only.

    Приоритет: run_dir_path > run_id > самый свежий runs/* с manifest.json.
    """
    if run_dir_path:
        rd = os.path.abspath(str(run_dir_path))
        if not os.path.isdir(rd):
            raise ManifestError(f"папка прогона не найдена: {rd}")
        mp = manifest_path(rd)
        if not os.path.isfile(mp):
            raise ManifestError(f"в папке прогона нет manifest.json: {rd}")
        manifest = load_manifest(mp)
        rid = str(manifest.get("run_id") or "").strip() or os.path.basename(rd)
        return rid, rd, manifest

    root = str(runs_dir)
    if run_id:
        rid = str(run_id).strip()
        if not rid or rid in (".", "..") or os.sep in rid or "/" in rid:
            raise ManifestError(f"некорректный run_id: {run_id!r}")
        rd = os.path.join(root, rid)
        if not os.path.isdir(rd):
            raise ManifestError(
                f"прогон не найден: нет папки {rd} ({_available_runs(root)})")
        mp = manifest_path(rd)
        if not os.path.isfile(mp):
            raise ManifestError(
                f"в прогоне {rid} нет manifest.json ({mp}): прогон сделан "
                f"до появления манифеста — publish-only невозможен")
        manifest = load_manifest(mp)
        rid = str(manifest.get("run_id") or "").strip() or rid
        return rid, rd, manifest

    if not os.path.isdir(root):
        raise ManifestError(
            f"нет папки прогонов {root} — сначала нужен обычный прогон")
    runs = find_runs(root)
    if not runs:
        raise ManifestError(
            f"в {root} нет прогонов с manifest.json — сначала нужен обычный прогон")
    rd, mp, _ = runs[0]
    manifest = load_manifest(mp)
    rid = str(manifest.get("run_id") or "").strip() or os.path.basename(rd)
    return rid, rd, manifest
