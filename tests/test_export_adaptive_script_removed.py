"""scripts/export_adaptive_entries.py is removed (2026-12-07).

It exported the adaptive entries that were live when the adaptive layer was
retired in 3.2, and was the last code that read the adaptive tables. Pinned
here: the script and its imports are gone, the tables it read are still
created (their rows are history and are not dropped), and the upgrade guide
says where the script can still be found.
"""

from __future__ import annotations

from pathlib import Path

from db.database import connect_sessions

ROOT = Path(__file__).resolve().parent.parent


def test_the_script_is_gone_and_nothing_imports_it():
    assert not (ROOT / "scripts" / "export_adaptive_entries.py").exists()
    for folder in ("core", "api", "sessions", "db", "scripts", "tools"):
        for path in (ROOT / folder).rglob("*.py"):
            assert "export_adaptive_entries" not in path.read_text(encoding="utf-8", errors="ignore"), path


def test_the_adaptive_tables_are_kept_as_history():
    with connect_sessions() as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"adaptive_entries", "adaptive_events", "adaptive_batches", "adaptive_proposals"} <= tables


def test_the_upgrade_guide_says_where_the_script_went():
    guide = (ROOT / "docs" / "upgrade.md").read_text(encoding="utf-8")
    assert "`scripts/export_adaptive_entries.py` is removed" in guide
    assert "v3.5.1" in guide
