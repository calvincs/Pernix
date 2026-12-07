"""Migration v50: the canary suite and the gates table are removed.

Canary sessions go with every row that names them (and any session under
one), the suite's notices go, canary_runs and gates are dropped. Ordinary
sessions and their rows are untouched.
"""

from __future__ import annotations

from db.database import connect_sessions

NOW = "2026-12-01T00:00:00+00:00"


def _session(conn, sid, session_type="normal", parent=None):
    conn.execute(
        "INSERT INTO sessions (id, title, created_at, updated_at, session_type, parent_session_id) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (sid, sid, NOW, NOW, session_type, parent),
    )
    mid = conn.execute(
        "INSERT INTO messages (session_id, role, content, created_at) VALUES (?, 'assistant', 'zarquon', ?)",
        (sid, NOW),
    ).lastrowid
    conn.execute(
        "INSERT INTO messages_fts (rowid, session_id, role, content) VALUES (?, ?, 'assistant', 'zarquon')",
        (mid, sid),
    )
    conn.execute(
        "INSERT INTO token_usage (session_id, model, prompt_tokens, completion_tokens, created_at) "
        "VALUES (?, 'm', 1, 1, ?)",
        (sid, NOW),
    )
    conn.execute(
        "INSERT INTO post_mortems (id, session_id, created_at, verdict, payload_json) VALUES (?, ?, ?, 'pass', '{}')",
        (f"pm-{sid}", sid, NOW),
    )
    conn.execute(
        "INSERT INTO notifications (id, session_id, title, body, urgency, created_at, category, tier) "
        "VALUES (?, ?, 't', 'b', 'normal', ?, 'sessions.timeout', 'bell')",
        (f"n-{sid}", sid, NOW),
    )


def test_v50_removes_canary_sessions_their_rows_and_tables(tmp_path, monkeypatch):
    from db import database

    full = list(database.MIGRATIONS)
    assert any(m[0] == 50 for m in full)
    monkeypatch.setattr("config.settings.db_path", str(tmp_path / "v49.db"))
    monkeypatch.setattr(database, "MIGRATIONS", [m for m in full if m[0] <= 49])
    database.init_sessions_db()
    with connect_sessions() as conn:
        _session(conn, "chat")
        _session(conn, "can")
        conn.execute("UPDATE sessions SET session_type = 'canary' WHERE id = 'can'")
        _session(conn, "can-child", "worker", parent="can")
        conn.execute(
            "INSERT INTO canary_runs (task, trigger, session_id, gate_results_json, passed, created_at) "
            "VALUES ('t', 'manual', 'can', '[]', 1, ?)",
            (NOW,),
        )
        conn.execute(
            "INSERT INTO gates (session_id, scope, name, command, watch_paths, enabled, created_at) "
            "VALUES ('chat', 'session', 'g', 'true', '[]', 1, ?)",
            (NOW,),
        )
        for nid, cat, resolved in (("c-open", "canary.sweep_failed", None), ("c-done", "canary.sweep_result", NOW)):
            conn.execute(
                "INSERT INTO notifications (id, title, body, urgency, created_at, category, tier, resolved_at) "
                "VALUES (?, 't', 'b', 'normal', ?, ?, 'bell', ?)",
                (nid, NOW, cat, resolved),
            )

    monkeypatch.setattr(database, "MIGRATIONS", [m for m in full if m[0] <= 50])
    database.init_sessions_db()
    with connect_sessions() as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "canary_runs" not in tables and "gates" not in tables
        assert [r[0] for r in conn.execute("SELECT id FROM sessions")] == ["chat"]
        for table in ("messages", "token_usage", "post_mortems"):
            ids = {r[0] for r in conn.execute(f"SELECT session_id FROM {table}")}
            assert ids == {"chat"}, (table, ids)
        assert [r[0] for r in conn.execute("SELECT id FROM notifications")] == ["n-chat"]
        hits = conn.execute("SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH 'zarquon'").fetchone()[0]
        assert hits == 1
        assert int(conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[0]) == 50
