# -*- coding: utf-8 -*-
"""Тесты leaf-модуля gs_dotenv (без сети и без зависимости от python-dotenv)."""

import os
import sys
import types
from unittest import mock

import pytest

from shorts_bot.infra import gs_dotenv


def test_missing_file_is_silent_noop(tmp_path, monkeypatch):
    calls = []

    def fake_load(*args, **kwargs):
        calls.append((args, kwargs))
        return True

    fake = types.SimpleNamespace(load_dotenv=fake_load)
    path = str(tmp_path / "missing.env")
    monkeypatch.setitem(sys.modules, "dotenv", fake)
    assert not gs_dotenv.load_env_file(path)
    assert calls == []


def test_missing_package_is_silent_noop(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("GS_DOTENV_X=1\n", encoding="utf-8")
    monkeypatch.setitem(sys.modules, "dotenv", None)
    assert not gs_dotenv.load_env_file(str(path))


def test_default_path_used(tmp_path, monkeypatch):
    calls = []

    def fake_load(path, override=False, **kwargs):
        calls.append((path, override))
        return True

    fake = types.SimpleNamespace(load_dotenv=fake_load)
    path = tmp_path / ".env"
    path.write_text("GS_DOTENV_X=1\n", encoding="utf-8")
    monkeypatch.setitem(sys.modules, "dotenv", fake)
    assert gs_dotenv.load_env_file(str(path))
    assert calls == [(str(path), False)]


def test_load_dotenv_failure_is_silent_noop(tmp_path, monkeypatch):
    def fake_load(*args, **kwargs):
        raise RuntimeError("boom")

    fake = types.SimpleNamespace(load_dotenv=fake_load)
    path = tmp_path / ".env"
    path.write_text("GS_DOTENV_X=1\n", encoding="utf-8")
    monkeypatch.setitem(sys.modules, "dotenv", fake)
    assert not gs_dotenv.load_env_file(str(path))


def test_existing_env_not_overridden(tmp_path):
    try:
        import dotenv  # noqa: F401
    except Exception:
        pytest.skip("python-dotenv не установлен")
    path = tmp_path / ".env"
    path.write_text("GS_DOTENV_KEEP=from_file\nGS_DOTENV_FILL=from_file\n",
                    encoding="utf-8")
    with mock.patch.dict(os.environ, {"GS_DOTENV_KEEP": "from_env"}, clear=False):
        os.environ.pop("GS_DOTENV_FILL", None)
        assert gs_dotenv.load_env_file(str(path))
        assert os.environ.get("GS_DOTENV_KEEP") == "from_env"
        assert os.environ.get("GS_DOTENV_FILL") == "from_file"
