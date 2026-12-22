# -*- coding: utf-8 -*-
"""Тесты настроек gs_config: очистка env, флаги, числа, константы."""

import pytest

from shorts_bot.infra import gs_config


def test_clean_env_strips_whitespace(monkeypatch):
    monkeypatch.setenv("T_STRIP", "  abc  ")
    assert gs_config._clean_env("T_STRIP") == "abc"


@pytest.mark.parametrize("raw", ['"abc"', "'abc'"])
def test_clean_env_strips_quotes(monkeypatch, raw):
    monkeypatch.setenv("T_STRIP", raw)
    assert gs_config._clean_env("T_STRIP") == "abc"


def test_clean_env_missing_returns_empty(monkeypatch):
    monkeypatch.delenv("T_NO_SUCH_VAR", raising=False)
    assert gs_config._clean_env("T_NO_SUCH_VAR") == ""


def test_flag_default_on(monkeypatch):
    monkeypatch.delenv("T_FLAG", raising=False)
    assert gs_config._flag("T_FLAG", "on")


@pytest.mark.parametrize("v", ["off", "0", "no", "false", "OFF", "False"])
def test_flag_off_values(monkeypatch, v):
    monkeypatch.setenv("T_FLAG", v)
    assert gs_config._flag("T_FLAG", "on") is False


def test_flag_quoted_off(monkeypatch):
    # FIX: кавычки снимаются — '"off"' должен отключать флаг.
    monkeypatch.setenv("T_FLAG", '"off"')
    assert gs_config._flag("T_FLAG", "on") is False


@pytest.mark.parametrize("v", ["on", "1", "yes", "true", "anything"])
def test_flag_on_values(monkeypatch, v):
    monkeypatch.setenv("T_FLAG", v)
    assert gs_config._flag("T_FLAG", "off") is True


def test_safe_int_valid(monkeypatch):
    monkeypatch.setenv("T_INT", "42")
    assert gs_config._safe_int("T_INT", 7) == 42


def test_safe_int_quoted_valid(monkeypatch):
    monkeypatch.setenv("T_INT", '"42"')
    assert gs_config._safe_int("T_INT", 7) == 42


def test_safe_int_invalid_falls_back(monkeypatch):
    monkeypatch.setenv("T_INT", "abc")
    assert gs_config._safe_int("T_INT", 7) == 7


def test_safe_int_missing_falls_back(monkeypatch):
    monkeypatch.delenv("T_INT", raising=False)
    assert gs_config._safe_int("T_INT", 7) == 7


def test_safe_float_valid(monkeypatch):
    monkeypatch.setenv("T_FLT", "1.5")
    assert gs_config._safe_float("T_FLT", 0.5) == 1.5


def test_safe_float_invalid_falls_back(monkeypatch):
    monkeypatch.setenv("T_FLT", "x")
    assert gs_config._safe_float("T_FLT", 0.5) == 0.5


def test_whoosh_volume_clamped():
    assert 0.0 <= gs_config.WHOOSH_VOLUME <= 1.0


def test_max_total_sec_clamped():
    assert 10 <= gs_config.MAX_TOTAL_SEC <= 60
