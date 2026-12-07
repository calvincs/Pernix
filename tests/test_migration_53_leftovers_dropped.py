"""Migration v53: the dream report index and dead state keys are removed.

dream_reports had no reader or writer left after the periodic report was
removed. The snooze_state keys named in the migration belonged to features
removed in the same cleanup. Everything else in snooze_state, and the dream
hypotheses table, is untouched. The migration is safe on a database that
never had the table.
"""

from __future__ import annotations

from db.database import connect_sessions

NOW = "2026-12-01T00:00:00+00:00"

DEAD_KEYS = (
    "dream_last_report",
    "dream_last_probe",
    "dream_pm_cursor",
    "dream_mem_cursor",
    "trust.grader_holdout",
    "dream_replays:2026-11-30",
)
LIVE_KEYS = ("dream_last_action", "dream_seed_cursor", "dream_journal_prune", "skill_content_hash", "dream_applied")


def _tables(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'index')")}


def _version(conn) -> int:
    return int(conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[0])


def test_v53_drops_the_report_table_and_the_dead_keys(tmp_path, monkeypatch):
    from db import database

    full = list(database.MIGRATIONS)
    assert [m[0] for m in full] == sorted(m[0] for m in full), "migrations must be in ascending order"
    assert any(m[0] == 53 for m in full)
    monkeypatch.setattr("config.settings.db_path", str(tmp_path / "v52.db"))
    monkeypatch.setattr(database, "MIGRATIONS", [m for m in full if m[0] <= 52])
    database.init_sessions_db()
    with connect_sessions() as conn:
        assert {"dream_reports", "idx_dream_reports_created"} <= _tables(conn)
        conn.execute(
            "INSERT INTO dream_reports (id, created_at, period_start, period_end, path, stats_json) "
            "VALUES ('r1', ?, ?, ?, 'dreams/DREAM-2026-11-30.md', '{}')",
            (NOW, NOW, NOW),
        )
        conn.execute(
            "INSERT INTO dream_hypotheses (id, kind, statement, evidence_json, created_at, updated_at) "
            "VALUES ('h1', 'contradiction', 's', '[]', ?, ?)",
            (NOW, NOW),
        )
        for key in (*DEAD_KEYS, *LIVE_KEYS):
            conn.execute("INSERT INTO snooze_state (key, value, updated_at) VALUES (?, 'x', ?)", (key, NOW))

    monkeypatch.setattr(database, "MIGRATIONS", [m for m in full if m[0] <= 53])
    database.init_sessions_db()
    with connect_sessions() as conn:
        names = _tables(conn)
        assert "dream_reports" not in names and "idx_dream_reports_created" not in names
        assert "dream_hypotheses" in names
        assert [r[0] for r in conn.execute("SELECT id FROM dream_hypotheses")] == ["h1"]
        keys = {r[0] for r in conn.execute("SELECT key FROM snooze_state")}
        assert not keys & set(DEAD_KEYS)
        assert set(LIVE_KEYS) <= keys
        assert _version(conn) == 53

    # Running again changes nothing.
    database.init_sessions_db()
    with connect_sessions() as conn:
        assert _version(conn) == 53


def test_v53_is_safe_when_the_table_is_already_gone(tmp_path, monkeypatch):
    from db import database

    full = list(database.MIGRATIONS)
    monkeypatch.setattr("config.settings.db_path", str(tmp_path / "v52.db"))
    monkeypatch.setattr(database, "MIGRATIONS", [m for m in full if m[0] <= 52])
    database.init_sessions_db()
    with connect_sessions() as conn:
        conn.execute("DROP TABLE dream_reports")

    monkeypatch.setattr(database, "MIGRATIONS", [m for m in full if m[0] <= 53])
    database.init_sessions_db()
    with connect_sessions() as conn:
        assert "dream_reports" not in _tables(conn)
        assert _version(conn) == 53


def test_a_fresh_database_has_no_report_table():
    with connect_sessions() as conn:
        assert "dream_reports" not in _tables(conn)


def test_nothing_in_the_code_names_the_table():
    import re
    from pathlib import Path

    table = re.compile(r"\bdream_reports\b")
    root = Path(__file__).resolve().parent.parent
    hits = []
    for folder in ("core", "api", "sessions", "db", "scripts"):
        for path in (root / folder).rglob("*.py"):
            if path.name == "database.py":
                continue
            if table.search(path.read_text(encoding="utf-8", errors="ignore")):
                hits.append(str(path.relative_to(root)))
    assert hits == []
