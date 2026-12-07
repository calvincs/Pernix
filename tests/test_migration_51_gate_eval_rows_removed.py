"""Migration v51: transcript rows written by the removed gate runner go.

Those are role='eval' rows whose JSON says kind 'gate'. The client no longer
draws them, and left in place they would render through the feature-judge
card as a failure. Every other row stays, including other eval rows and an
eval row that is not JSON at all.
"""

from __future__ import annotations

import json

from db.database import connect_sessions

NOW = "2026-12-01T00:00:00+00:00"


def _msg(conn, role: str, content: str) -> int:
    mid = conn.execute(
        "INSERT INTO messages (session_id, role, content, created_at) VALUES ('chat', ?, ?, ?)",
        (role, content, NOW),
    ).lastrowid
    conn.execute(
        "INSERT INTO messages_fts (rowid, session_id, role, content) VALUES (?, 'chat', ?, ?)",
        (mid, role, content),
    )
    return mid


def test_v51_deletes_gate_eval_rows_and_nothing_else(tmp_path, monkeypatch):
    from db import database

    full = list(database.MIGRATIONS)
    assert any(m[0] == 51 for m in full)
    monkeypatch.setattr("config.settings.db_path", str(tmp_path / "v50.db"))
    monkeypatch.setattr(database, "MIGRATIONS", [m for m in full if m[0] <= 50])
    database.init_sessions_db()
    with connect_sessions() as conn:
        conn.execute(
            "INSERT INTO sessions (id, title, created_at, updated_at, session_type) VALUES ('chat', 'chat', ?, ?, 'normal')",
            (NOW, NOW),
        )
        gate = _msg(conn, "eval", json.dumps({"kind": "gate", "attempt": 1, "gates": [{"name": "zarquon"}]}))
        judge = _msg(conn, "eval", json.dumps({"results": [], "all_passed": True}))
        broken = _msg(conn, "eval", "]][[")
        said = _msg(conn, "assistant", json.dumps({"kind": "gate", "note": "an answer that quotes one"}))

    monkeypatch.setattr(database, "MIGRATIONS", [m for m in full if m[0] <= 51])
    database.init_sessions_db()
    with connect_sessions() as conn:
        left = {r[0] for r in conn.execute("SELECT id FROM messages")}
        assert left == {judge, broken, said}
        assert gate not in left
        hits = conn.execute("SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH 'zarquon'").fetchone()[0]
        assert hits == 0
        assert int(conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[0]) == 51
