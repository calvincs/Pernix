"""Regression — 2026-12-08, the configuration docs listed removed settings.

docs/configuration.md kept a row for every setting wave 2 of the limits
overhaul deleted, quoted the old defaults (50 rounds, a 30 s shell, a 900 s
RLM clock) and said `trust_local_requests` could be changed with no restart
although the settings API now refuses it. Every row must name a live field,
the three sandbox keys must say how to change them, and the fixed limits
must be one link away.
"""

from __future__ import annotations

import re
from dataclasses import fields
from pathlib import Path

from config import Settings

DOCS = Path(__file__).resolve().parents[2] / "docs"
CONFIG_DOC = DOCS / "configuration.md"
_ROW = re.compile(r"^\|\s*`([a-z0-9_]+)`\s*\|")


def _rows():
    for line in CONFIG_DOC.read_text().splitlines():
        m = _ROW.match(line)
        if m:
            yield m.group(1), line


def test_every_row_names_a_live_setting():
    live = {f.name for f in fields(Settings)}
    dead = sorted({key for key, _ in _rows() if key not in live})
    assert not dead, dead


def test_new_defaults_are_documented():
    rows = dict(_rows())
    assert "| `500` |" in rows["max_tool_rounds"] and "5,000" in rows["max_tool_rounds"]
    assert "| `600` |" in rows["shell_timeout"]
    assert "| `3600` |" in rows["rlm_timeout_seconds"]


def test_locked_keys_say_how_to_change_them():
    rows = dict(_rows())
    for key in ("mcp_stdio_enabled", "trust_local_requests", "cors_origins"):
        assert "edit `data/settings.json` and restart" in rows[key], key
    assert "no restart needed" not in rows["trust_local_requests"]


def test_the_fixed_limits_are_linked():
    assert "internals/limits.md" in CONFIG_DOC.read_text()
    assert (DOCS / "internals" / "limits.md").exists()
