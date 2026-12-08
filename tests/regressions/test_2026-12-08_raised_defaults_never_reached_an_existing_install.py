"""Regression — 2026-12-08, raised defaults never reached an existing install.

settings.json stores every field, so an install that never touched
max_tool_rounds, shell_timeout or rlm_timeout_seconds kept the old default
for ever once a release raised it: the saved copy looked like a choice.

The file now carries settings_version. load() migrates an older file once:
a saved value equal to the old default takes the new default; any other
saved value, higher or lower, is kept; a key absent from the file takes the
new default. load() never writes; run.py logs and saves once at startup.
"""

from __future__ import annotations

import json

import pytest

import config
from config import _DEFAULT_MIGRATIONS, SETTINGS_VERSION, Settings

TABLE = _DEFAULT_MIGRATIONS[1]


@pytest.fixture
def settings_path(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setattr(config, "SETTINGS_PATH", path)
    return path


def _write(path, values, version=None):
    data = dict(values)
    if version is not None:
        data["settings_version"] = version
    path.write_text(json.dumps(data))


def test_the_table_moves_exactly_three_defaults():
    assert TABLE == {
        "max_tool_rounds": (50, 500),
        "shell_timeout": (30, 600),
        "rlm_timeout_seconds": (900, 3600),
    }


def test_old_defaults_take_the_new_defaults(settings_path):
    _write(settings_path, {k: old for k, (old, _new) in TABLE.items()})
    s = Settings.load()
    for key, (_old, new) in TABLE.items():
        assert getattr(s, key) == new
    assert s.settings_version == SETTINGS_VERSION
    assert s._migrated_from == 0
    assert {c[0] for c in s._migration_changes} == set(TABLE)


def test_higher_hand_set_values_are_kept(settings_path):
    values = {k: new + 1 for k, (_old, new) in TABLE.items()}
    _write(settings_path, values)
    s = Settings.load()
    for key, value in values.items():
        assert getattr(s, key) == value
    assert s._migration_changes == ()


def test_lower_hand_set_values_are_kept(settings_path):
    # Below the old default too: the rule is "equals the old default", not "keep the higher".
    values = {"max_tool_rounds": 20, "shell_timeout": 60, "rlm_timeout_seconds": 1800}
    _write(settings_path, values)
    s = Settings.load()
    for key, value in values.items():
        assert getattr(s, key) == value


def test_absent_keys_take_the_new_default(settings_path):
    _write(settings_path, {"llm_model": "some-model"})
    s = Settings.load()
    for key, (_old, new) in TABLE.items():
        assert getattr(s, key) == new
    assert s.llm_model == "some-model"


def test_a_version_1_file_is_untouched(settings_path):
    values = {k: old for k, (old, _new) in TABLE.items()}
    _write(settings_path, values, version=1)
    s = Settings.load()
    for key, value in values.items():
        assert getattr(s, key) == value
    assert s._migrated_from is None


def test_load_does_not_write_and_twice_gives_the_same_result(settings_path):
    _write(settings_path, {"max_tool_rounds": 50, "shell_timeout": 45})
    before = settings_path.read_text()
    first = Settings.load()
    second = Settings.load()
    assert settings_path.read_text() == before
    assert first == second


def test_saving_a_migrated_file_ends_the_migration(settings_path):
    _write(settings_path, {"max_tool_rounds": 50})
    Settings.load().save()
    assert json.loads(settings_path.read_text())["settings_version"] == SETTINGS_VERSION
    s = Settings.load()
    assert s._migrated_from is None
    assert s.max_tool_rounds == 500


def test_the_clamp_runs_after_the_migration(settings_path):
    _write(settings_path, {"max_tool_rounds": 0})
    assert Settings.load().max_tool_rounds == 1


def test_run_saves_once_and_logs_each_change(settings_path, monkeypatch, caplog):
    import logging

    import run

    _write(settings_path, {"max_tool_rounds": 50, "shell_timeout": 45})
    loaded = Settings.load()
    monkeypatch.setattr(run, "settings", loaded)
    with caplog.at_level(logging.INFO, logger="pernix"):
        run._persist_settings_migration()
    saved = json.loads(settings_path.read_text())
    assert saved["settings_version"] == SETTINGS_VERSION
    assert saved["max_tool_rounds"] == 500 and saved["shell_timeout"] == 45
    lines = [r.getMessage() for r in caplog.records if "->" in r.getMessage()]
    assert len(lines) == 2  # max_tool_rounds and rlm_timeout_seconds (absent)
    # A second call is a no-op.
    settings_path.write_text("{}")
    run._persist_settings_migration()
    assert settings_path.read_text() == "{}"


def test_the_version_is_locked_and_not_in_the_schema():
    import asyncio

    from api.routers.health import _LOCKED_FIELDS, get_settings_schema

    assert "settings_version" in _LOCKED_FIELDS
    schema = asyncio.run(get_settings_schema())
    assert "settings_version" not in schema["fields"]
