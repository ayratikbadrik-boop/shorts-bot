# -*- coding: utf-8 -*-
"""Guard-тесты для пинов зависимостей и dependency-audit workflow.

Проверяют: точные пины в requirements.txt, запиненный pip-audit,
блокирующий порог High/Critical с ignore-list, отдельную проверку torch,
кэш pip и paths-ignore в тестовом workflow, синхронность тестовых пинов.
"""
import importlib.util
import re
import unittest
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


def _version_tuple(ver: str) -> tuple:
    return tuple(int(p) for p in re.findall(r"\d+", ver)[:3])


class TestRequirementsPins(unittest.TestCase):
    def test_exact_pins_present(self):
        # Ревизия 2026-12: диапазоны заменены точными пинами
        # (httpx, huggingface_hub, six, pyyaml, python-dotenv).
        self.assertRegex(REQS, r"(?m)^huggingface_hub==0\.36\.2$")
        self.assertRegex(REQS, r"(?m)^httpx==0\.29\.0$")
        self.assertRegex(REQS, r"(?m)^six==1\.17\.0$")
        self.assertRegex(REQS, r"(?m)^pyyaml==6\.0\.5$")
        self.assertRegex(REQS, r"(?m)^python-dotenv==1\.2\.4$")
        self.assertRegex(REQS, r"(?m)^kaggle==1\.8\.4$")
        self.assertRegex(REQS, r"(?m)^still-motion==0\.1\.2$")
        self.assertRegex(REQS, r"(?m)^pip-audit==2\.10\.1$")

    def test_old_wide_ranges_removed(self):
        self.assertNotIn("huggingface_hub>=0.23", REQS)
        self.assertNotIn("kaggle>=1.8.4", REQS)
        self.assertNotIn("still-motion>=0.1.2", REQS)
        # Мёртвые зависимости удалены (ревизия 2026-12): google-auth-oauthlib
        # нигде не импортируется; OAuth-flow не используется.
        self.assertNotRegex(REQS, r"(?m)^google-auth-oauthlib\b")


class TestDependencyAuditJob(unittest.TestCase):
    def setUp(self):
        self.block = SHORTS[SHORTS.index("\n  dependency-audit:"):]

    def test_pip_audit_is_pinned(self):
        self.assertIn('pip-audit==2.10.1', self.block)
        self.assertNotIn("pip install --quiet pip-audit\n", self.block)

    def test_audit_is_blocking(self):
        self.assertNotIn("continue-on-error", self.block)
        self.assertNotIn("set +e", self.block)
        self.assertNotIn("exit 0", self.block)
        self.assertIn('HIGH = {"HIGH", "CRITICAL"}', self.block)
        self.assertIn("sys.exit(1)", self.block)

    def test_ignore_list_supported(self):
        self.assertIn("AUDIT_IGNORE_JSON", self.block)
        self.assertIn('"vulns"', self.block)
        self.assertIn("IGNORED", self.block)

    def test_torch_checked_separately_via_osv(self):
        self.assertIn('TORCH_VERSION = "2.13.0"', self.block)
        self.assertIn("https://api.osv.dev/v1/query", self.block)
        self.assertIn('"name": "torch"', self.block)
        self.assertIn('"-m", "pip_audit"', self.block)

    def test_lock_is_checked_before_audit(self):
        self.assertIn("python -X utf8 scripts/check_lock.py", self.block)
        self.assertLess(self.block.index("scripts/check_lock.py"),
                        self.block.index("Install pip-audit"))


class TestRotateTokenRequirements(unittest.TestCase):
    def setUp(self):
        self.block = SHORTS[SHORTS.index("\n  rotate-token:"):
                            SHORTS.index("\n  save-state:")]
        self.req_path = ROOT / ".github" / "requirements-rotate.txt"

    def test_install_uses_hashes_and_binary_only(self):
        self.assertIn("--require-hashes", self.block)
        self.assertIn("--only-binary=:all:", self.block)
        self.assertIn("requirements-rotate.txt", self.block)
        self.assertNotIn('pip install --quiet "pynacl==1.6.2"', self.block)
        self.assertNotRegex(self.block,
                            r"pip install[^\n]*pynacl==1\.6\.2")

    def test_requirements_rotate_file_pinned_with_hashes(self):
        self.assertTrue(self.req_path.exists())
        text = self.req_path.read_text(encoding="utf-8")
        for pin in ("pynacl==1.6.2", "cffi==2.1.1", "pycparser==3.12"):
            self.assertIn(pin, text)
        self.assertRegex(text, r"--hash=sha256:[0-9a-f]{64}")
        self.assertGreaterEqual(text.count("--hash=sha256:"), 5)


class TestTestsWorkflowSync(unittest.TestCase):
    def test_pip_cache_enabled(self):
        self.assertRegex(TESTS, r"(?m)^\s+cache: \"?pip\"?$")
        self.assertIn("cache-dependency-path: requirements.txt", TESTS)

    def test_lock_check_step_present(self):
        self.assertIn("scripts/check_lock.py", TESTS)

    def test_docs_only_changes_ignored(self):
        self.assertIn('paths-ignore:', TESTS)
        self.assertIn('- "**.md"', TESTS)
        self.assertIn('- "docs/**"', TESTS)
        self.assertIn('- "state.json"', TESTS)
        self.assertIn('- "used_topics.txt"', TESTS)
        self.assertIn("  pull_request:", TESTS)

    def test_test_pins_satisfy_requirements(self):
        # tests.yml не хардкодит версии: шаг установки берёт точные пины
        # из requirements.txt через scripts/test_requirements.py, поэтому
        # бампы Dependabot (requirements.txt) не ломают Unit Tests.
        self.assertIn("scripts/test_requirements.py", TESTS)
        self.assertIn("pip install -r", TESTS)
        self.assertIn("scripts/check_lock.py", TESTS)
        spec = importlib.util.spec_from_file_location(
            "test_requirements", ROOT / "scripts" / "test_requirements.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        reqs = _requirement_lines(REQS)
        pins = mod.select_test_pins(REQS)
        self.assertEqual(
            [pin.split("==")[0] for pin in pins],
            ["requests", "pillow", "httpx", "numpy", "pynacl"])
        for pin in pins:
            name, ver = pin.split("==", 1)
            self.assertIn(name.lower(), reqs, "тестовый пин вне requirements")
            spec_req = reqs[name.lower()]
            if spec_req.startswith("=="):
                spec_req = spec_req[2:]
            self.assertEqual(spec_req, ver)


if __name__ == "__main__":
    unittest.main()
