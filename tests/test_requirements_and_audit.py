# -*- coding: utf-8 -*-
"""Guard-тесты для пинов зависимостей и dependency-audit workflow.

Проверяют: точные пины в requirements.txt, запиненный pip-audit,
блокирующий порог High/Critical с ignore-list, отдельную проверку torch,
кэш pip и paths-ignore в тестовом workflow, синхронность тестовых пинов.
"""
import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQS = (ROOT / "requirements.txt").read_text(encoding="utf-8")
SHORTS = (ROOT / ".github" / "workflows" / "shorts.yml").read_text(encoding="utf-8")
TESTS = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")


def _requirement_lines(text: str) -> dict:
    reqs = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "==" in line:
            name, ver = line.split("==", 1)
        else:
            name = re.split(r"[<>!~= ]", line, maxsplit=1)[0]
            ver = line[len(name):]
        reqs[name.lower()] = ver.strip()
    return reqs


def _audit_block() -> str:
    return SHORTS[SHORTS.index("\n  dependency-audit:"):]


def _rotate_block() -> str:
    return SHORTS[SHORTS.index("\n  rotate-token:"):SHORTS.index("\n  save-state:")]


# --- Пины requirements.txt --------------------------------------------------

def test_exact_pins_present():
    # Ревизия 2026-12: диапазоны заменены точными пинами
    # (httpx, huggingface_hub, six, pyyaml, python-dotenv).
    assert re.search(r"(?m)^huggingface_hub==0\.36\.2$", REQS)
    assert re.search(r"(?m)^httpx==0\.29\.0$", REQS)
    assert re.search(r"(?m)^six==1\.17\.0$", REQS)
    assert re.search(r"(?m)^pyyaml==6\.0\.5$", REQS)
    assert re.search(r"(?m)^python-dotenv==1\.2\.4$", REQS)
    assert re.search(r"(?m)^kaggle==1\.8\.4$", REQS)
    assert re.search(r"(?m)^still-motion==0\.1\.2$", REQS)
    assert re.search(r"(?m)^pip-audit==2\.10\.1$", REQS)


def test_old_wide_ranges_removed():
    assert "huggingface_hub>=0.23" not in REQS
    assert "kaggle>=1.8.4" not in REQS
    assert "still-motion>=0.1.2" not in REQS
    # Мёртвые зависимости удалены (ревизия 2026-12): google-auth-oauthlib
    # нигде не импортируется; OAuth-flow не используется.
    assert not re.search(r"(?m)^google-auth-oauthlib\b", REQS)


# --- job dependency-audit ---------------------------------------------------

def test_pip_audit_is_pinned():
    block = _audit_block()
    assert "pip-audit==2.10.1" in block
    assert "pip install --quiet pip-audit\n" not in block


def test_audit_is_blocking():
    block = _audit_block()
    assert "continue-on-error" not in block
    assert "set +e" not in block
    assert "exit 0" not in block
    assert 'HIGH = {"HIGH", "CRITICAL"}' in block
    assert "sys.exit(1)" in block


def test_ignore_list_supported():
    block = _audit_block()
    assert "AUDIT_IGNORE_JSON" in block
    assert '"vulns"' in block
    assert "IGNORED" in block


def test_torch_checked_separately_via_osv():
    block = _audit_block()
    assert 'TORCH_VERSION = "2.13.0"' in block
    assert "https://api.osv.dev/v1/query" in block
    assert '"name": "torch"' in block
    assert '"-m", "pip_audit"' in block


def test_lock_is_checked_before_audit():
    block = _audit_block()
    assert "python -X utf8 scripts/check_lock.py" in block
    assert block.index("scripts/check_lock.py") < block.index("Install pip-audit")


# --- rotate-token: требования к установке ----------------------------------

def test_install_uses_hashes_and_binary_only():
    block = _rotate_block()
    assert "--require-hashes" in block
    assert "--only-binary=:all:" in block
    assert "requirements-rotate.txt" in block
    assert 'pip install --quiet "pynacl==1.6.2"' not in block
    assert not re.search(r"pip install[^\n]*pynacl==1\.6\.2", block)


def test_requirements_rotate_file_pinned_with_hashes():
    req_path = ROOT / ".github" / "requirements-rotate.txt"
    assert req_path.exists()
    text = req_path.read_text(encoding="utf-8")
    for pin in ("pynacl==1.6.2", "cffi==2.1.1", "pycparser==3.12"):
        assert pin in text
    assert re.search(r"--hash=sha256:[0-9a-f]{64}", text)
    assert text.count("--hash=sha256:") >= 5


# --- workflow тестов --------------------------------------------------------

def test_pip_cache_enabled():
    assert re.search(r"(?m)^\s+cache: \"?pip\"?$", TESTS)
    assert "cache-dependency-path: requirements.txt" in TESTS


def test_lock_check_step_present():
    assert "scripts/check_lock.py" in TESTS


def test_docs_only_changes_ignored():
    assert "paths-ignore:" in TESTS
    assert '- "**.md"' in TESTS
    assert '- "docs/**"' in TESTS
    assert '- "state.json"' in TESTS
    assert '- "used_topics.txt"' in TESTS
    assert "  pull_request:" in TESTS


def test_test_pins_satisfy_requirements():
    # tests.yml не хардкодит версии тестовых пинов: шаг установки берёт точные
    # пины из requirements.txt через scripts/test_requirements.py, поэтому
    # бампы Dependabot (requirements.txt) не ломают Unit Tests.
    assert "scripts/test_requirements.py" in TESTS
    assert "pip install -r" in TESTS
    assert "scripts/check_lock.py" in TESTS
    spec = importlib.util.spec_from_file_location(
        "test_requirements", ROOT / "scripts" / "test_requirements.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    reqs = _requirement_lines(REQS)
    pins = mod.select_test_pins(REQS)
    assert [pin.split("==")[0] for pin in pins] == [
        "requests", "pillow", "httpx", "numpy", "pynacl"]
    for pin in pins:
        name, ver = pin.split("==", 1)
        assert name.lower() in reqs, "тестовый пин вне requirements"
        spec_req = reqs[name.lower()]
        if spec_req.startswith("=="):
            spec_req = spec_req[2:]
        assert spec_req == ver
