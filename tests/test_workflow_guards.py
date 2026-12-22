# -*- coding: utf-8 -*-
"""Статические проверки-guard'ы для критичных мест workflow.

Это не запуск shell, а защита от случайного возврата опасных конструкций:
- VK refresh-токен не должен уходить в artifact открытым текстом;
- rotate-token не должен удалять зашифрованный токен после сбоя ротации;
- save-state не должен молча игнорировать конфликт rebase и ложный push;
- зависимости в generate ставятся из hashed-lock (requirements.lock), а не из requirements.txt;
- актуальность lock проверяется скриптом scripts/check_lock.py в CI.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHORTS = (ROOT / ".github" / "workflows" / "shorts.yml").read_text(encoding="utf-8")
TESTS = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")


def _between(text: str, start: str, end: str) -> str:
    i = text.index(start)
    j = text.index(end, i)
    return text[i:j]


# --- VK refresh-токен: не утекает в artifact --------------------------------

def test_plaintext_token_is_not_uploaded():
    assert "path: vk_new_refresh.txt" not in SHORTS
    assert "path: vk_refresh_sealed.json" in SHORTS
    assert "seal_token(token, os.environ[\"VK_TOKEN_SEAL_PUBKEY\"])" in SHORTS
    assert "VK_TOKEN_SEAL_KEY" in SHORTS
    assert "open_token(sealed, priv)" in SHORTS


def test_plaintext_file_is_removed_even_after_failure():
    block = _between(SHORTS, "- name: Remove plaintext VK refresh token",
                     "- name: Upload sealed VK refresh token")
    assert "if: always()" in block
    assert "rm -f vk_new_refresh.txt" in block


def test_missing_token_artifact_is_not_treated_as_no_rotation():
    block = _between(SHORTS, "- name: Rotate VK refresh token",
                     "- name: Delete token artifact")
    assert "vk_refresh_sealed.json" in block
    assert "не скачан" in block
    assert "payload.get(\"empty\") is True" in block
    assert "raise SystemExit(1)" in block


def test_artifact_is_deleted_only_after_success():
    block = _between(SHORTS, "- name: Delete token artifact", "\n  # ")
    assert "if: success()" in block
    assert "if: always()" not in block


# --- save-state: rebase и проверка push -------------------------------------

def _save_state_block() -> str:
    return _between(SHORTS, "- name: Save used topics and state",
                    "if [ \"$pushed\" -ne 1 ]")


def test_rebase_failure_is_not_ignored():
    block = _save_state_block()
    assert "git pull --rebase --autostash origin main || true" not in block
    assert "if ! git pull --rebase --autostash origin main" in block
    assert "git rebase --abort" in block


def test_push_is_verified_against_remote_sha():
    block = _save_state_block()
    assert "git ls-remote origin refs/heads/main" in block
    assert "remote_sha" in block
    assert "local_sha" in block
    assert 'if [ "$remote_sha" = "$local_sha" ]' in block


def test_failure_exits_nonzero():
    tail = SHORTS[SHORTS.index("if [ \"$pushed\" -ne 1 ]"):]
    assert "exit 1" in tail[:700]
    assert "Не удалось сохранить state" in tail[:700]


# --- CI тестов: utf-8, pytest, paths-ignore ---------------------------------

def test_utf8_mode_enabled():
    assert 'PYTHONUTF8: "1"' in TESTS
    assert 'PYTHONIOENCODING: "utf-8"' in TESTS
    assert "python -X utf8 -m pytest" in TESTS


def test_pytest_is_pinned_and_unittest_discover_retired():
    assert 'pytest==9.2.0' in TESTS
    assert "-m unittest" not in TESTS
    assert "-m unittest discover" not in SHORTS
    assert "python -X utf8 -m pytest" in SHORTS


def test_runtime_commits_do_not_trigger_tests():
    assert "paths-ignore:" in TESTS
    assert '- "state.json"' in TESTS
    assert '- "used_topics.txt"' in TESTS


# --- lock-файлы и зависимости workflow --------------------------------------

def _gen_block() -> str:
    return _between(SHORTS, "- name: Install dependencies",
                    "- name: Check critical deps")


def _audit_block() -> str:
    return SHORTS[SHORTS.index("\n  dependency-audit:"):]


def test_generate_installs_from_hashed_lock():
    gen = _gen_block()
    assert "python -m pip install --require-hashes" in gen
    assert "-r requirements.lock" in gen
    assert "--extra-index-url https://download.pytorch.org/whl/cpu" in gen


def test_no_requirements_txt_or_separate_torch_install():
    assert "pip install -r requirements.txt" not in SHORTS
    assert "Install PyTorch CPU build" not in SHORTS
    assert '"torch==2.13.0+cpu"' not in SHORTS


def test_generate_cache_keyed_on_lock():
    gen_job = SHORTS[:SHORTS.index("- name: Check critical deps")]
    assert "cache-dependency-path: requirements.lock" in gen_job
    assert "cache-dependency-path: requirements.txt" not in gen_job


def test_lock_check_runs_in_dependency_audit():
    assert "python -X utf8 scripts/check_lock.py" in _audit_block()


def test_tests_workflow_keeps_minimal_pins_and_checks_lock():
    # Версии тестовых пинов не хардкодятся в workflow: их берёт
    # scripts/test_requirements.py из requirements.txt.
    assert "scripts/test_requirements.py" in TESTS
    assert "python -m pip install -r" in TESTS
    assert "python -X utf8 scripts/check_lock.py" in TESTS
    assert "--require-hashes" not in TESTS
