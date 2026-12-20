# -*- coding: utf-8 -*-
"""Точные пины тестовых зависимостей из requirements.txt.

Печатает строки `name==version` для пакетов, которые нужны unit-тестам
(requests, pillow, httpx, numpy, pynacl), чтобы tests.yml не расходился
с requirements.txt при обновлениях Dependabot.
"""
import argparse
import re
from pathlib import Path

TEST_PACKAGES = ("requests", "pillow", "httpx", "numpy", "pynacl")
_PIN_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;#\\]+)")


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def select_test_pins(requirements_text: str, packages=TEST_PACKAGES) -> list:
    wanted = {_norm(p) for p in packages}
    pins = {}
    for raw in requirements_text.splitlines():
        line = raw.split("#", 1)[0].strip()
        m = _PIN_RE.match(line)
        if m and _norm(m.group(1)) in wanted:
            pins[_norm(m.group(1))] = "%s==%s" % (m.group(1), m.group(2))
    missing = sorted(w for w in wanted if w not in pins)
    if missing:
        raise ValueError("в requirements.txt нет точных пинов: %s" % ", ".join(missing))
    return [pins[_norm(p)] for p in packages]


def main(argv=None) -> int:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description="Пины тестовых зависимостей из requirements.txt")
    parser.add_argument("--requirements", default=str(root / "requirements.txt"))
    args = parser.parse_args(argv)
    text = Path(args.requirements).read_text(encoding="utf-8")
    print("\n".join(select_test_pins(text)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
