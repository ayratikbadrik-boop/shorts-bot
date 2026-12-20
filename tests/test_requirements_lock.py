# -*- coding: utf-8 -*-
"""Тесты скрипта scripts/check_lock.py (проверка актуальности requirements.lock)."""
import importlib.util
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQ_PATH = ROOT / "requirements.txt"
LOCK_PATH = ROOT / "requirements.lock"
SCRIPT_PATH = ROOT / "scripts" / "check_lock.py"

_SPEC = importlib.util.spec_from_file_location("check_lock", SCRIPT_PATH)
check_lock_mod = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(check_lock_mod)

H1 = "a" * 64
H2 = "b" * 64


class TestCheckLockRealFiles(unittest.TestCase):
    def test_real_lock_is_up_to_date(self):
        reqs = REQ_PATH.read_text(encoding="utf-8")
        lock = LOCK_PATH.read_text(encoding="utf-8")
        self.assertEqual(check_lock_mod.check_lock(reqs, lock), [])

    def test_every_requirement_pin_present_with_same_version(self):
        reqs = check_lock_mod.parse_requirements(REQ_PATH.read_text(encoding="utf-8"))
        lock_entries = check_lock_mod.parse_lock(LOCK_PATH.read_text(encoding="utf-8"))
        lock_map = {e["name"]: e for e in lock_entries}
        self.assertGreaterEqual(len(reqs), 20)
        for name, version in reqs:
            self.assertIn(name, lock_map)
            self.assertEqual(lock_map[name]["version"], version)
            self.assertTrue(lock_map[name]["hashes"])

    def test_pynacl_and_torch_present_in_lock(self):
        # Версии не хардкодятся: берём текущие пины из requirements.txt,
        # чтобы бампы Dependabot не роняли тест.
        lock = LOCK_PATH.read_text(encoding="utf-8")
        req_lines = [ln.strip() for ln in REQ_PATH.read_text(encoding="utf-8").splitlines()
                     if ln.strip().startswith(("pynacl==", "torch=="))]
        self.assertEqual(len(req_lines), 2)
        errors = check_lock_mod.check_lock("\n".join(req_lines) + "\n", lock)
        self.assertEqual(errors, [])

    def test_cli_returns_zero_on_real_files(self):
        self.assertEqual(check_lock_mod.main([
            "--requirements", str(REQ_PATH),
            "--lock", str(LOCK_PATH),
        ]), 0)


class TestCheckLockErrors(unittest.TestCase):
    REQS = "requests==2.33.0\nnumpy==1.26.4\n"
    LOCK_OK = (
        "requests==2.33.0 \\\n"
        "    --hash=sha256:%s \\\n"
        "    --hash=sha256:%s\n"
        "    # via -r requirements.txt\n"
        "numpy==1.26.4 \\\n"
        "    --hash=sha256:%s\n"
        "    # via -r requirements.txt\n"
    ) % (H1, H2, H1)

    def test_valid_lock_passes(self):
        self.assertEqual(check_lock_mod.check_lock(self.REQS, self.LOCK_OK), [])

    def test_missing_package_is_error(self):
        lock = self.LOCK_OK.replace(
            "numpy==1.26.4 \\\n    --hash=sha256:%s\n    # via -r requirements.txt\n" % H1, "")
        errors = check_lock_mod.check_lock(self.REQS, lock)
        self.assertEqual(len(errors), 1)
        self.assertIn("отсутствует", errors[0])
        self.assertIn("numpy", errors[0])

    def test_version_mismatch_is_error(self):
        lock = self.LOCK_OK.replace("numpy==1.26.4", "numpy==1.26.5")
        errors = check_lock_mod.check_lock(self.REQS, lock)
        self.assertEqual(len(errors), 1)
        self.assertIn("numpy", errors[0])
        self.assertIn("1.26.5", errors[0])

    def test_entry_without_hash_is_error(self):
        lock = "requests==2.33.0\nnumpy==1.26.4 \\\n    --hash=sha256:%s\n" % H1
        errors = check_lock_mod.check_lock(self.REQS, lock)
        self.assertEqual(len(errors), 1)
        self.assertIn("без --hash=sha256", errors[0])
        self.assertIn("requests", errors[0])

    def test_non_sha256_or_broken_hash_is_error(self):
        lock = (
            "requests==2.33.0 --hash=md5:deadbeef\n"
            "numpy==1.26.4 --hash=sha256:not-a-sha\n"
        )
        errors = check_lock_mod.check_lock(self.REQS, lock)
        self.assertEqual(len(errors), 2)
        self.assertTrue(all("--hash=sha256" in e for e in errors))

    def test_duplicate_package_is_error(self):
        lock = (
            "requests==2.33.0 --hash=sha256:%s\n"
            "requests==2.33.0 --hash=sha256:%s\n"
            "numpy==1.26.4 --hash=sha256:%s\n"
        ) % (H1, H2, H1)
        errors = check_lock_mod.check_lock(self.REQS, lock)
        self.assertEqual(len(errors), 1)
        self.assertIn("дубль", errors[0])
        self.assertIn("requests", errors[0])

    def test_duplicate_with_different_name_normalization_is_error(self):
        reqs = "typing_extensions==4.12.2\n"
        lock = (
            "typing-extensions==4.12.2 --hash=sha256:%s\n"
            "typing_extensions==4.12.2 --hash=sha256:%s\n"
        ) % (H1, H2)
        errors = check_lock_mod.check_lock(reqs, lock)
        self.assertEqual(len(errors), 1)
        self.assertIn("дубль", errors[0])

    def test_name_normalization_case_and_separators(self):
        reqs = "PyYAML==6.0.5\nhuggingface_hub==0.36.2\n"
        lock = (
            "pyyaml==6.0.5 --hash=sha256:%s\n"
            "huggingface-hub==0.36.2 --hash=sha256:%s\n"
        ) % (H1, H2)
        self.assertEqual(check_lock_mod.check_lock(reqs, lock), [])

    def test_environment_marker_in_lock_allowed(self):
        lock = "requests==2.33.0 ; python_version >= '3.8' --hash=sha256:%s\nnumpy==1.26.4 --hash=sha256:%s\n" % (H1, H1)
        self.assertEqual(check_lock_mod.check_lock(self.REQS, lock), [])

    def test_unpinned_requirement_is_error(self):
        errors = check_lock_mod.check_lock("requests>=2.0\n", self.LOCK_OK)
        self.assertEqual(len(errors), 1)
        self.assertIn("не запинен", errors[0])

    def test_lock_entry_without_version_pin_is_error(self):
        lock = "requests>=2.33.0 --hash=sha256:%s\n" % H1
        errors = check_lock_mod.check_lock("requests==2.33.0\n", lock)
        self.assertEqual(len(errors), 1)
        self.assertIn("name==version", errors[0])

    def test_cli_returns_nonzero_and_writes_stderr_on_bad_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            req = Path(tmp) / "requirements.txt"
            lock = Path(tmp) / "requirements.lock"
            req.write_text(self.REQS, encoding="utf-8")
            lock.write_text("requests==2.33.0\n", encoding="utf-8")
            self.assertEqual(check_lock_mod.main([
                "--requirements", str(req), "--lock", str(lock),
            ]), 1)

    def test_cli_returns_nonzero_on_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(check_lock_mod.main([
                "--requirements", str(Path(tmp) / "nope.txt"),
                "--lock", str(LOCK_PATH),
            ]), 1)


if __name__ == "__main__":
    unittest.main()
