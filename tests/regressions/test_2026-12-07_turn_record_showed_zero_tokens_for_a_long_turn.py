"""Regression — 2026-12-07, a 13-round turn recorded tokens 0 and llm_calls 0.

turn_metrics ended the turn at the next user-role row. Injected rows (a
steer correction, a worker note, the resume row) are user-role rows that
arrive inside the turn, so one landing in the turn's first second put the
end anchor next to the start and the window held no token_usage at all.
The end bound is now the next user row the user actually sent, exclusive,
or no bound when the turn is still the newest; a multi-leg turn starts at
its first leg's root.
"""

from __future__ import annotations

import json

from core.turn_close import close_turn
from db import models as db

T0 = "2026-01-01T10:00:00+00:00"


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


def _long_turn(sid: str) -> tuple[int, int]:
    root = db.add_message(sid, "user", "run the long task")
    _stamp_msg(root, T0)
    # A row before the injected one, in the same second (a harness note).
    # With nothing between them the old helper found no end and counted
    # everything; with one, the window closed in the turn's first second.
    note = db.add_message(sid, "system", "[note]")
    _stamp_msg(note, "2026-01-01T10:00:00.300000+00:00")
    inj = db.add_message(
        sid, "user", "[correction]", metadata=json.dumps({"injected": True, "delivery_kind": "correction"})
    )
    _stamp_msg(inj, "2026-01-01T10:00:00.500000+00:00")
    for i in range(13):
        a = db.add_message(sid, "assistant", f"round {i}")
        sec = 5 + i * 24
        _stamp_msg(a, f"2026-01-01T10:{sec // 60:02d}:{sec % 60:02d}+00:00")
        _usage(sid, 100 + i, f"2026-01-01 10:{sec // 60:02d}:{sec % 60:02d}")
    return root, inj


def _metrics(sid: str) -> dict:
    return json.loads(db.list_post_mortems(session_id=sid)[0]["payload_json"])["turn_metrics"]


def test_an_early_injected_row_no_longer_empties_the_window():
    sid = db.create_session(title="t")
    root, _ = _long_turn(sid)
    # The cause: the old end anchor stops at the injected row's second.
    assert db.session_last_message_at(sid, root).startswith("2026-01-01T10:00:00")
    old = db.session_token_usage_since(sid, T0, until_iso=db.session_last_message_at(sid, root))
    assert old["calls"] == 0 and old["total"] == 0

    close_turn(sid, attempt=1, gate_results=[], turn_user_msg_id=root)
    tm = _metrics(sid)
    assert tm["llm_calls"] == 13
    assert tm["tokens"] == sum(100 + i for i in range(13))


def test_a_later_real_user_row_bounds_the_window():
    sid = db.create_session(title="t")
    root, _ = _long_turn(sid)
    nxt = db.add_message(sid, "user", "next question")
    _stamp_msg(nxt, "2026-01-01T10:06:00+00:00")
    _usage(sid, 9999, "2026-01-01 10:06:00")  # the next turn's first second

    close_turn(sid, attempt=1, gate_results=[], turn_user_msg_id=root)
    tm = _metrics(sid)
    assert tm["llm_calls"] == 13
    assert tm["wall_ms"] == 360_000


def test_a_multi_leg_turn_counts_every_leg():
    sid = db.create_session(title="t")
    first_root = db.add_message(sid, "user", "start")
    _stamp_msg(first_root, "2026-01-01T09:50:00+00:00")
    _usage(sid, 500, "2026-01-01 09:51:00")
    resume = db.add_message(sid, "user", "[workers done]", metadata=json.dumps({"injected": True}))
    _stamp_msg(resume, "2026-01-01T09:59:00+00:00")
    _usage(sid, 40, "2026-01-01 09:59:30")

    close_turn(sid, attempt=1, gate_results=[], turn_user_msg_id=resume, metrics_root_msg_id=first_root, legs=2)
    payload = json.loads(db.list_post_mortems(session_id=sid)[0]["payload_json"])
    assert payload["turn_metrics"]["llm_calls"] == 2
    assert payload["turn_metrics"]["tokens"] == 540
    assert payload["legs"] == 2
