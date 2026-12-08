"""Regression — 2026-12-08, a saved session clock was dropped without a word.

llm_session_timeout, the last field of the removed session clock, is deleted.
A settings.json that still sets it to a non-zero value loads normally, logs
one line pointing to goal time budgets, and loses the key at the next save.
A saved 0 (the old default, which did nothing) is dropped silently.
"""

from __future__ import annotations

import json
import logging

import pytest

import config
from config import Settings


@pytest.fixture
def settings_path(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setattr(config, "SETTINGS_PATH", path)
    return path


def _notes(caplog):
    return [r.getMessage() for r in caplog.records if "llm_session_timeout" in r.getMessage()]


def test_the_field_and_its_bound_are_gone():
    from api.routers import health

    assert not hasattr(Settings(), "llm_session_timeout")
    assert "llm_session_timeout" not in health._SETTING_BOUNDS


def test_a_saved_nonzero_value_logs_one_line_and_is_dropped(settings_path, caplog):
    settings_path.write_text(json.dumps({"settings_version": 1, "llm_session_timeout": 1800, "shell_timeout": 120}))
    with caplog.at_level(logging.INFO, logger="pernix.config"):
        s = Settings.load()
    notes = _notes(caplog)
    assert len(notes) == 1 and "goal" in notes[0] and "time budget" in notes[0]
    assert s.shell_timeout == 120
    s.save()
    assert "llm_session_timeout" not in json.loads(settings_path.read_text())


def test_a_saved_zero_is_dropped_silently(settings_path, caplog):
    settings_path.write_text(json.dumps({"settings_version": 1, "llm_session_timeout": 0}))
    with caplog.at_level(logging.INFO, logger="pernix.config"):
        Settings.load()
    assert _notes(caplog) == []
