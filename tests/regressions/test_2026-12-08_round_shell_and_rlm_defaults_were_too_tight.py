"""Regression — 2026-12-08, the round, shell and RLM defaults were too tight.

A fresh install stopped a deep task at 50 tool rounds, a shell command at
30 s and an RLM run at 900 s. The defaults are now 500 rounds, 600 s and
3600 s; settings_version 1 moves a saved old default (see the migration
regression of the same date).

The scratch-folder list is empty for a fresh install, and it is not in the
migration table: an existing install keeps the list it saved.
"""

from __future__ import annotations

import json

import config
from config import _DEFAULT_MIGRATIONS, Settings


def test_new_defaults():
    s = Settings()
    assert s.max_tool_rounds == 500
    assert s.shell_timeout == 600
    assert s.rlm_timeout_seconds == 3600
    assert s.workspace_scratch_dirs == ""


def test_the_table_and_the_dataclass_agree():
    s = Settings()
    for key, (_old, new) in _DEFAULT_MIGRATIONS[1].items():
        assert getattr(s, key) == new, key


def test_an_existing_scratch_list_is_kept_by_the_migration(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setattr(config, "SETTINGS_PATH", path)
    assert "workspace_scratch_dirs" not in _DEFAULT_MIGRATIONS[1]
    path.write_text(json.dumps({"workspace_scratch_dirs": "some-tool-tmp"}))
    s = Settings.load()
    assert s._migrated_from == 0
    assert s.workspace_scratch_dirs == "some-tool-tmp"
