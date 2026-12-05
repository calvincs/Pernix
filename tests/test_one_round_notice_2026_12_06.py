"""A one-round notice is shown to exactly the next model call (compiler half).

The agent loop stamps a nudge with `ephemeral_rounds: 1`. Before, a stamped
row stayed for the rest of its turn and the model kept reading it as new.
"""

from __future__ import annotations

import json


def _system_texts(payload) -> list[str]:
    return [m["content"] for m in payload.messages if m["role"] == "system"]


def _setup(db, meta: dict):
    sid = db.create_session()
    root = db.add_message(sid, "user", "do the thing")
    db.add_message(sid, "assistant", "", tool_calls=json.dumps([{"id": "c1", "name": "bash", "arguments": "{}"}]))
    db.add_message(sid, "tool", "ok", tool_call_id="c1")
    db.add_message(sid, "system", "NUDGE: stop repeating", metadata=json.dumps(meta))
    return sid, root


def test_shown_right_after_then_gone_after_one_assistant_row():
    from core.context.compiler import compile_context
    from db import models as db

    sid, root = _setup(db, {})
    db.add_message(
        sid, "system", "NUDGE: one round", metadata=json.dumps({"ephemeral_turn": root, "ephemeral_rounds": 1})
    )
    payload = compile_context(sid, turn_user_msg_id=root)
    assert any("NUDGE: one round" in t for t in _system_texts(payload))

    db.add_message(sid, "assistant", "next reply")
    payload = compile_context(sid, turn_user_msg_id=root)
    assert not any("NUDGE: one round" in t for t in _system_texts(payload))
    # The row is still in the DB for the transcript.
    assert any(m["content"] == "NUDGE: one round" for m in db.get_messages(sid))


def test_two_rounds_survive_one_reply():
    from core.context.compiler import compile_context
    from db import models as db

    sid, root = _setup(db, {})
    db.add_message(sid, "system", "NUDGE: two", metadata=json.dumps({"ephemeral_turn": root, "ephemeral_rounds": 2}))
    db.add_message(sid, "assistant", "one")
    assert any("NUDGE: two" in t for t in _system_texts(compile_context(sid, turn_user_msg_id=root)))
    db.add_message(sid, "assistant", "two")
    assert not any("NUDGE: two" in t for t in _system_texts(compile_context(sid, turn_user_msg_id=root)))


def test_row_without_rounds_stays_for_the_turn():
    from core.context.compiler import compile_context
    from db import models as db

    sid, root = _setup(db, {})
    db.add_message(sid, "system", "NUDGE: turn", metadata=json.dumps({"ephemeral_turn": root}))
    for i in range(3):
        db.add_message(sid, "assistant", f"reply {i}")
    assert any("NUDGE: turn" in t for t in _system_texts(compile_context(sid, turn_user_msg_id=root)))
