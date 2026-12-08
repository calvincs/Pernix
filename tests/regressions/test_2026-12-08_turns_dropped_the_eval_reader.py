"""The /turns payload no longer reads role='eval' rows (2026-12-08).

Nothing has written such a row since the gate runner was removed. Older
databases still hold them: a turn that carries one, parsable or not, must
build normally, carry no `eval` key, and keep every other field as it was.
An old 'eval-retry' state-log row is still returned by the state-log reader.
"""

import json
from datetime import datetime, timezone

from db import models as db
from db.database import connect_sessions

T0 = 1_760_000_000_000


def _msg(sid, role, ms, content=""):
    mid = db.add_message(sid, role, content)
    stamp = datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()
    with connect_sessions() as conn:
        conn.execute("UPDATE messages SET created_at = ? WHERE id = ?", (stamp, mid))


def _session(with_eval: bool) -> str:
    sid = db.create_session(title="t")
    db.add_state_log(
        sid, turn_id=1, from_state="idle_ready", to_state="scouting", reason="prompt-arrived", timestamp_ms=T0
    )
    _msg(sid, "user", T0 - 2, "go")
    _msg(sid, "scout", T0 + 1000, json.dumps({"approach": "look"}))
    db.add_state_log(
        sid, turn_id=1, from_state="scouting", to_state="finalizing", reason="scout-done", timestamp_ms=T0 + 5000
    )
    _msg(sid, "reflect", T0 + 6000, json.dumps({"verdict": "pass", "reasoning": "ok"}))
    if with_eval:
        _msg(sid, "eval", T0 + 7000, json.dumps({"attempt": 1, "results": [], "all_passed": True}))
        _msg(sid, "eval", T0 + 7500, "]][[")
    _msg(sid, "notice", T0 + 8000, "a notice")
    db.add_state_log(
        sid, turn_id=1, from_state="finalizing", to_state="idle_ready", reason="turn-complete", timestamp_ms=T0 + 9000
    )
    return sid


def _strip(turn: dict) -> dict:
    turn = dict(turn)
    turn["notices"] = [n["text"] for n in turn["notices"]]
    return turn


def test_a_turn_with_old_eval_rows_builds_without_an_eval_key():
    (turn,) = db.get_turns(_session(with_eval=True))["turns"]
    assert "eval" not in turn
    (plain,) = db.get_turns(_session(with_eval=False))["turns"]
    assert _strip(turn) == _strip(plain)
    assert turn["reflect"][0]["verdict"] == "pass"
    assert turn["notices"][0]["text"] == "a notice"


def test_an_old_eval_retry_state_row_is_still_returned():
    sid = db.create_session(title="old")
    with connect_sessions() as conn:
        conn.execute(
            "INSERT INTO session_state_log (session_id, turn_id, retry_index, from_state, to_state, reason, "
            "eval_count, timestamp_ms) VALUES (?, 1, 1, 'finalizing', 'scouting', 'eval-retry', 1, 2000)",
            (sid,),
        )
    rows = db.get_state_log(sid)
    assert [r["reason"] for r in rows] == ["eval-retry"]
