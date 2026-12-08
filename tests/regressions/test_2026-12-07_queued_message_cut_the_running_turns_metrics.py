"""Regression — 2026-12-07: a message queued mid-turn cut that turn's metrics.

A message the user sends while a turn runs is saved at once, as a user row
with delivery_status "pending", and waits in the queue. The turn-metrics end
bound took that row as the start of the next turn, so the running turn's
window closed at the moment the user typed and every later round's tokens
were left out. A row still pending when the record is written has not
started a turn: it does not bound the window.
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


def _turn_with_a_queued_follow_up(sid: str) -> tuple[int, int]:
    root = db.add_message(sid, "user", "run the long task")
    _stamp_msg(root, "2026-01-01T10:00:00+00:00")
    _usage(sid, 100, "2026-01-01 10:00:30")
    queued = db.add_message(
        sid,
        "user",
        "and one more thing",
        metadata=json.dumps({"delivery_kind": "user", "delivery_status": "pending"}),
    )
    _stamp_msg(queued, "2026-01-01T10:02:00+00:00")
    _usage(sid, 200, "2026-01-01 10:05:00")
    _usage(sid, 300, "2026-01-01 10:08:00")
    return root, queued


def test_a_pending_queued_row_does_not_end_the_running_turn():
    sid = db.create_session(title="t")
    root, _queued = _turn_with_a_queued_follow_up(sid)
    assert db.turn_end_bound(sid, root) is None

    close_turn(sid, attempt=1, gate_results=[], turn_user_msg_id=root)
    tm = _metrics(sid)
    assert tm["llm_calls"] == 3
    assert tm["tokens"] == 600


def test_a_row_whose_turn_has_run_bounds_the_window():
    sid = db.create_session(title="t")
    root, queued = _turn_with_a_queued_follow_up(sid)
    db.set_message_delivery(sid, [queued], "settled")
    assert db.turn_end_bound(sid, root).startswith("2026-01-01T10:02:00")
