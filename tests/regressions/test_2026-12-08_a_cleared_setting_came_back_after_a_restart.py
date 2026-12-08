"""Regression — 2026-12-08, a cleared setting came back after a restart.

Settings.load() skipped every empty string whose default was non-empty, so
clearing the embedding fallback model or the scratch-folder list in Settings
saved "" and the next start loaded the default again. Those two fields now
keep "". Every other non-empty default (base URLs, enums) still ignores "",
because an empty one there is invalid, not a choice.
"""

from __future__ import annotations

import json

import pytest

import config
from config import Settings


@pytest.fixture
def settings_path(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setattr(config, "SETTINGS_PATH", path)
    return path


@pytest.mark.parametrize("key", ["embedding_fallback_model", "workspace_scratch_dirs"])
def test_a_clearable_field_keeps_its_empty_value(settings_path, key):
    s = Settings()
    setattr(s, key, "")
    s.save()
    assert getattr(Settings.load(), key) == ""


@pytest.mark.parametrize("key", ["ssl_mode", "llm_base_url"])
def test_an_empty_enum_or_url_still_loads_the_default(settings_path, key):
    settings_path.write_text(json.dumps({key: "", "settings_version": 1}))
    assert getattr(Settings.load(), key) == getattr(Settings(), key)
