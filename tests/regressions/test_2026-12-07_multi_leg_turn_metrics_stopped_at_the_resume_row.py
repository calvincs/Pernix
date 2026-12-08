"""Regression — 2026-12-07: a multi-leg turn's metrics left out its last leg.

A turn that parked on its workers and resumed writes one record, with
turn_metrics starting at the first leg's user row. The end bound was looked
up from that same row: the first later user row that is not injected. The
resume row ("[Watched workers have completed ...") is stored as a plain user
row, so the window closed there and the leg that finished the task, the one
writing the record, was not counted. The bound is now looked up from the
last leg's own row.
"""

from __future__ import annotations

import json

from core.turn_close import close_turn
from db import models as db


def _stamp_msg(mid: int, iso: str) -> None:
    with db.connect_sessions() as conn:
        conn.execute("UPDATE messages SET created_at=? WHERE id=?", (iso, mid))


def _usage(sid: str, total: int, at: str) -> None:
    db.add_token_usage(session_id=sid, model="m", total_tokens=total)
    with db.connect_sessions() as conn:
        conn.execute(
            "UPDATE token_usage SET created_at=? WHERE id=(SELECT MAX(id) FROM token_usage WHERE session_id=?)",
            (at, sid),
        )


def _metrics(sid: str) -> dict:
    return json.loads(db.list_post_mortems(session_id=sid)[0]["payload_json"])["turn_metrics"]


def _two_legs(sid: str) -> tuple[int, int]:
    root = db.add_message(sid, "user", "fan the work out")
    _stamp_msg(root, "2026-01-01T09:50:00+00:00")
    _usage(sid, 500, "2026-01-01 09:51:00")
    # The resume row as the manager saves it: a plain user row, no metadata.
    resume = db.add_message(sid, "user", "[Watched workers have completed — 2 to read, 0 still running, 2 total]")
    _stamp_msg(resume, "2026-01-01T09:59:00+00:00")
    _usage(sid, 40, "2026-01-01 09:59:30")
    _usage(sid, 60, "2026-01-01 10:01:00")
    return root, resume


def test_the_resume_leg_is_inside_the_window():
    sid = db.create_session(title="t")
    root, resume = _two_legs(sid)
    # The cause: from the first leg's root, the bound is the resume row.
    assert db.turn_end_bound(sid, root).startswith("2026-01-01T09:59:00")

    close_turn(sid, attempt=1, gate_results=[], turn_user_msg_id=resume, metrics_root_msg_id=root, legs=2)
    tm = _metrics(sid)
    assert tm["llm_calls"] == 3
    assert tm["tokens"] == 600


def test_the_next_real_turn_still_bounds_a_multi_leg_window():
    sid = db.create_session(title="t")
    root, resume = _two_legs(sid)
    nxt = db.add_message(sid, "user", "next question")
    _stamp_msg(nxt, "2026-01-01T10:06:00+00:00")
    _usage(sid, 9999, "2026-01-01 10:06:00")

    close_turn(sid, attempt=1, gate_results=[], turn_user_msg_id=resume, metrics_root_msg_id=root, legs=2)
    tm = _metrics(sid)
    assert tm["llm_calls"] == 3
    assert tm["wall_ms"] == 16 * 60 * 1000
