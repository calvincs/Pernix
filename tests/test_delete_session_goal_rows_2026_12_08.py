"""Deleting a session removes its goal and goal-continuation rows (2026-12-08)."""

from datetime import datetime, timezone

from db import models as db
from db.database import connect_sessions


def _count(table: str, sid: str) -> int:
    with connect_sessions() as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE session_id = ?", (sid,)).fetchone()[0]


def test_delete_session_removes_goal_rows():
    sid = db.create_session(title="GoalRows")
    keep = db.create_session(title="GoalRowsKeep")
    now = datetime.now(timezone.utc).isoformat()
    with connect_sessions() as conn:
        cols = {r["name"]: r for r in conn.execute("PRAGMA table_info(session_goals)")}
        for s in (sid, keep):
            vals = {"session_id": s}
            for name, r in cols.items():
                if name in ("id", "session_id") or not r["notnull"] or r["dflt_value"] is not None:
                    continue
                vals[name] = now if name.endswith("_at") else ("active" if name == "status" else "t")
            q = f"INSERT INTO session_goals ({','.join(vals)}) VALUES ({','.join('?' * len(vals))})"
            gid = conn.execute(q, list(vals.values())).lastrowid
            conn.execute(
                "INSERT INTO goal_continuations (goal_id, session_id, ordinal, prompt, created_at) VALUES (?,?,?,?,?)",
                (gid, s, 1, "go on", now),
            )
    db.delete_session(sid)
    assert _count("session_goals", sid) == 0
    assert _count("goal_continuations", sid) == 0
    assert _count("session_goals", keep) == 1
    assert _count("goal_continuations", keep) == 1
