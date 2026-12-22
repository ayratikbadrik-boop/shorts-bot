# -*- coding: utf-8 -*-
"""Тесты leaf-модуля gs_env (без moviepy и сети)."""

import pytest

from shorts_bot.infra import gs_env


@pytest.mark.parametrize("raw,expected", [
    ('  "hello"  ', "hello"),
    ("  'hello'  ", "hello"),
    ("   ", ""),
    ("", ""),
])
def test_clean_env_strips_quotes_and_spaces(monkeypatch, raw, expected):
    monkeypatch.setenv("T", raw)
    assert gs_env.clean_env("T") == expected


def test_clean_env_missing_returns_empty(monkeypatch):
    monkeypatch.delenv("MISSING", raising=False)
    assert gs_env.clean_env("MISSING") == ""


@pytest.mark.parametrize("raw,expected", [(" 42 ", 42), ("  ", 7), ("", 7)])
def test_env_int_valid_and_empty(monkeypatch, raw, expected):
    monkeypatch.setenv("N", raw)
    assert gs_env.env_int("N", 7) == expected


def test_env_int_invalid_calls_callback_once_and_returns_default_object(monkeypatch):
    default = object()
    seen = []
    monkeypatch.setenv("N", '"42.5"')
    got = gs_env.env_int("N", default, on_invalid=seen.append)
    assert got is default
    assert seen == ["42.5"]


def test_env_int_quoted(monkeypatch):
    monkeypatch.setenv("N", '" -3 "')
    assert gs_env.env_int("N", 0) == -3


@pytest.mark.parametrize("raw,expected", [
    (" 0.25 ", 0.25), ("'1.5'", 1.5), ("", 3.0),
])
def test_env_float_valid_quoted_and_empty(monkeypatch, raw, expected):
    seen = []
    monkeypatch.setenv("F", raw)
    assert gs_env.env_float("F", 3.0, on_invalid=seen.append) == expected
    assert seen == []


def test_env_float_invalid_calls_callback(monkeypatch):
    seen = []
    monkeypatch.setenv("F", "abc")
    assert gs_env.env_float("F", 2.5, on_invalid=seen.append) == 2.5
    assert seen == ["abc"]


@pytest.mark.parametrize("raw", ["1", "on", "yes", "true", " On ", '"TRUE"'])
def test_env_bool_truthy(monkeypatch, raw):
    monkeypatch.setenv("B", raw)
    assert gs_env.env_bool("B", False) is True


@pytest.mark.parametrize("raw", ["0", "off", "no", "false", " OFF "])
def test_env_bool_falsy(monkeypatch, raw):
    monkeypatch.setenv("B", raw)
    assert gs_env.env_bool("B", True) is False


def test_env_bool_unknown_uses_callback_and_default(monkeypatch):
    seen = []
    monkeypatch.setenv("B", "maybe")
    assert gs_env.env_bool("B", False, on_invalid=seen.append) is False
    assert gs_env.env_bool("B", True) is True
    assert seen == ["maybe"]


def test_env_bool_empty_returns_default_without_callback(monkeypatch):
    seen = []
    monkeypatch.setenv("B", "")
    assert gs_env.env_bool("B", True, on_invalid=seen.append) is True
    assert seen == []
