# -*- coding: utf-8 -*-
"""Проверка актуальности requirements.lock относительно requirements.txt.

Скрипт только на стандартной библиотеке, без сети. Запуск:
    python scripts/check_lock.py [--requirements requirements.txt] [--lock requirements.lock]

Проверяется:
  * каждый пин из requirements.txt (name==version) присутствует в requirements.lock
    с тем же именем (нормализация PEP 503: регистр и -/_/. эквивалентны) и той же версией;
  * каждая запись lock имеет вид name==version и хотя бы один --hash=sha256:<64 hex>;
  * в lock нет дублей пакетов (с учётом нормализации имён).

Транзитивные зависимости lock с requirements.txt не сверяются — их корректность
обеспечивает pip при установке с --require-hashes.
"""
import argparse
import re
import sys
from pathlib import Path

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*")
_NORMALIZE_RE = re.compile(r"[-_.]+")
_SHA256_RE = re.compile(r"--hash=sha256:([0-9a-f]{64})(?![0-9a-f])")
_ANY_HASH_RE = re.compile(r"--hash=([A-Za-z0-9_-]+):([^\s]+)")
_HEAD_SPLIT_RE = re.compile(r"\s+--hash=")


def normalize_name(name: str) -> str:
    return _NORMALIZE_RE.sub("-", name.strip().lower())


def _strip_inline_comment(line: str) -> str:
    hash_pos = line.find(" --hash=")
    cut_pos = line.find(" #")
    if cut_pos != -1 and (hash_pos == -1 or cut_pos < hash_pos):
        return line[:cut_pos].strip()
    return line.strip()


def parse_requirements(text: str) -> list:
    """Возвращает [(нормализованное_имя, версия)]; ValueError на не-пин или мусор."""
    result = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = _strip_inline_comment(raw)
        if not line or line.startswith("#"):
            continue
        if line.startswith("-"):
            raise ValueError("requirements.txt:%d: неподдерживаемая опция: %s" % (lineno, line))
        line = line.split(";", 1)[0].strip()  # маркер окружения на пин не влияет
        if "==" not in line:
            raise ValueError("requirements.txt:%d: пакет не запинен точной версией: %s" % (lineno, raw))
        name, _, version = line.partition("==")
        name = name.split("[", 1)[0].strip()
        match = _NAME_RE.match(name)
        if not match or match.group(0) != name:
            raise ValueError("requirements.txt:%d: некорректное имя пакета: %s" % (lineno, raw))
        version = version.strip()
        if not version:
            raise ValueError("requirements.txt:%d: пустая версия: %s" % (lineno, raw))
        result.append((normalize_name(name), version))
    return result


def _logical_lines(text: str) -> list:
    """Склеивает строки lock с продолжением '\\' в логические записи; комментарии пропускает."""
    entries = []
    buf = ""
    start = 0
    for lineno, raw in enumerate(text.splitlines(), 1):
        stripped = raw.strip()
        if not stripped:
            if buf:
                entries.append((start, buf))
                buf = ""
            continue
        if stripped.startswith("#"):
            if buf:
                entries.append((start, buf))
                buf = ""
            continue
        if not buf:
            start = lineno
        if raw.rstrip().endswith("\\"):
            buf += raw.rstrip()[:-1] + " "
        else:
            buf += raw
            entries.append((start, buf.strip()))
            buf = ""
    if buf:
        entries.append((start, buf.strip()))
    return entries


def parse_lock(text: str) -> list:
    """Возвращает список записей lock; ValueError на синтаксически плохую запись."""
    entries = []
    for lineno, line in _logical_lines(text):
        if line.startswith("-"):
            raise ValueError("requirements.lock:%d: неподдерживаемая опция: %s" % (lineno, line))
        parts = _HEAD_SPLIT_RE.split(line, maxsplit=1)
        head = parts[0].strip()
        hashes_part = (" --hash=" + parts[1]) if len(parts) > 1 else ""
        req_part = head.split(";", 1)[0].strip()  # маркер окружения допустим
        if "==" not in req_part:
            raise ValueError("requirements.lock:%d: запись не вида name==version: %s" % (lineno, head))
        name, _, version = req_part.partition("==")
        name = name.split("[", 1)[0].strip()
        match = _NAME_RE.match(name)
        if not match or match.group(0) != name:
            raise ValueError("requirements.lock:%d: некорректное имя пакета: %s" % (lineno, head))
        version = version.strip()
        if not version:
            raise ValueError("requirements.lock:%d: пустая версия: %s" % (lineno, head))
        entries.append({
            "line": lineno,
            "name": normalize_name(name),
            "version": version,
            "hashes": _SHA256_RE.findall(hashes_part),
            "all_hashes": _ANY_HASH_RE.findall(hashes_part),
        })
    return entries


def check_lock(requirements_text: str, lock_text: str) -> list:
    """Возвращает список ошибок (пустой список — lock актуален)."""
    try:
        reqs = parse_requirements(requirements_text)
    except ValueError as exc:
        return [str(exc)]
    try:
        lock_entries = parse_lock(lock_text)
    except ValueError as exc:
        return [str(exc)]

    errors = []
    lock_by_name = {}
    for entry in lock_entries:
        name = entry["name"]
        if not entry["hashes"]:
            errors.append("requirements.lock:%d: запись %s==%s без --hash=sha256:<64 hex>" % (
                entry["line"], name, entry["version"]))
        elif len(entry["hashes"]) != len(entry["all_hashes"]):
            errors.append("requirements.lock:%d: запись %s==%s содержит не-sha256 или некорректный хеш" % (
                entry["line"], name, entry["version"]))
        if name in lock_by_name:
            prev = lock_by_name[name]
            errors.append("requirements.lock: дубль пакета %s (строки %d и %d)" % (
                name, prev["line"], entry["line"]))
            continue
        lock_by_name[name] = entry

    seen_reqs = set()
    for name, version in reqs:
        if name in seen_reqs:
            errors.append("requirements.txt: дубль пакета %s" % name)
            continue
        seen_reqs.add(name)
        entry = lock_by_name.get(name)
        if entry is None:
            errors.append("в requirements.lock отсутствует пакет из requirements.txt: %s==%s" % (name, version))
        elif entry["version"] != version:
            errors.append("версия %s не совпадает: requirements.txt=%s, requirements.lock=%s (строка %d)" % (
                name, version, entry["version"], entry["line"]))
    return errors


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Проверка актуальности requirements.lock по requirements.txt")
    root = Path(__file__).resolve().parents[1]
    parser.add_argument("--requirements", default=str(root / "requirements.txt"))
    parser.add_argument("--lock", default=str(root / "requirements.lock"))
    args = parser.parse_args(argv)

    req_path = Path(args.requirements)
    lock_path = Path(args.lock)
    for path in (req_path, lock_path):
        if not path.is_file():
            print("ERROR: файл не найден: %s" % path, file=sys.stderr)
            return 1
    req_text = req_path.read_text(encoding="utf-8")
    lock_text = lock_path.read_text(encoding="utf-8")
    errors = check_lock(req_text, lock_text)
    if errors:
        for err in errors:
            print("ERROR: " + err, file=sys.stderr)
        print("requirements.lock неактуален: ошибок %d." % len(errors), file=sys.stderr)
        return 1
    try:
        reqs_count = len(parse_requirements(req_text))
        lock_count = len(parse_lock(lock_text))
    except ValueError as exc:  # pragma: no cover - уже отловлено в check_lock
        print("ERROR: " + str(exc), file=sys.stderr)
        return 1
    print("OK: requirements.lock актуален: %d пинов из requirements.txt совпадают, "
          "записей в lock %d, у всех есть sha256-хеши, дублей нет." % (reqs_count, lock_count))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
