"""Migration v54: the retired adaptive layer's tables are dropped.

The layer was retired in 3.2 and its four tables were kept as history. The
export script was the last code that read them; with it removed the tables
had no reader. v54 drops them with their indexes and leaves every other
table alone. It is safe on a database where they are already gone, and no
code names them outside the migration list.
"""

from __future__ import annotations

import re
from pathlib import Path

from db.database import connect_sessions

NOW = "2026-12-01T00:00:00+00:00"
TABLES = {"adaptive_entries", "adaptive_events", "adaptive_batches", "adaptive_proposals"}
ROOT = Path(__file__).resolve().parent.parent


def _names(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'index')")}


def _version(conn) -> int:
    return int(conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[0])


def test_v54_drops_the_adaptive_tables_and_nothing_else(tmp_path, monkeypatch):
    from db import database

    full = list(database.MIGRATIONS)
    assert [m[0] for m in full] == sorted(m[0] for m in full), "migrations must be in ascending order"
    assert any(m[0] == 54 for m in full)
    monkeypatch.setattr("config.settings.db_path", str(tmp_path / "v53.db"))
    monkeypatch.setattr(database, "MIGRATIONS", [m for m in full if m[0] <= 53])
    database.init_sessions_db()
    with connect_sessions() as conn:
        before = _names(conn)
        assert TABLES <= before
        conn.execute(
            "INSERT INTO adaptive_proposals (producer, payload_json, status, created_at) "
            "VALUES ('refine', '{}', 'pending', ?)",
            (NOW,),
        )
        conn.execute(
            "INSERT INTO sessions (id, title, created_at, updated_at) VALUES ('chat', 'chat', ?, ?)",
            (NOW, NOW),
        )
        conn.execute(
            "INSERT INTO notifications (id, title, body, urgency, created_at, category, tier) "
            "VALUES ('n1', 't', 'b', 'normal', ?, 'sessions.timeout', 'bell')",
            (NOW,),
        )

    monkeypatch.setattr(database, "MIGRATIONS", [m for m in full if m[0] <= 54])
    database.init_sessions_db()
    with connect_sessions() as conn:
        after = _names(conn)
        assert not {n for n in after if "adaptive" in n}
        gone = before - after
        assert TABLES <= gone
        assert all("adaptive" in n for n in gone), gone
        assert "workflow_runs" in after and "dream_hypotheses" in after
        assert [r[0] for r in conn.execute("SELECT id FROM sessions")] == ["chat"]
        assert [r[0] for r in conn.execute("SELECT id FROM notifications")] == ["n1"]
        assert _version(conn) == 54

    database.init_sessions_db()
    with connect_sessions() as conn:
        assert _version(conn) == 54


def test_v54_is_safe_when_the_tables_are_already_gone(tmp_path, monkeypatch):
    from db import database

    full = list(database.MIGRATIONS)
    monkeypatch.setattr("config.settings.db_path", str(tmp_path / "v53.db"))
    monkeypatch.setattr(database, "MIGRATIONS", [m for m in full if m[0] <= 53])
    database.init_sessions_db()
    with connect_sessions() as conn:
        for table in sorted(TABLES):
            conn.execute(f"DROP TABLE {table}")

    monkeypatch.setattr(database, "MIGRATIONS", [m for m in full if m[0] <= 54])
    database.init_sessions_db()
    with connect_sessions() as conn:
        assert not TABLES & _names(conn)
        assert _version(conn) == 54


def test_a_fresh_database_has_no_adaptive_tables():
    with connect_sessions() as conn:
        assert not {n for n in _names(conn) if "adaptive" in n}


def test_nothing_in_the_code_names_the_tables():
    table = re.compile(r"\badaptive_(?:entries|events|batches|proposals)\b")
    hits = []
    for folder in ("core", "api", "sessions", "db", "scripts", "tools"):
        for path in (ROOT / folder).rglob("*.py"):
            if path.name == "database.py":
                continue
            if table.search(path.read_text(encoding="utf-8", errors="ignore")):
                hits.append(str(path.relative_to(ROOT)))
    assert hits == []


def test_the_upgrade_guide_says_the_tables_and_the_folder_go():
    guide = (ROOT / "docs" / "upgrade.md").read_text(encoding="utf-8")
    assert "**Migration v54** drops" in guide
    assert "`data/adaptive/`, the adaptive layer's rendered rule file" in guide
    assert "kept as\n  history since 3.2" not in guide
