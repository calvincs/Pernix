"""Per-call prefix diagnostics name where the prompt changed (2026-12-06).

Several full prefix-cache misses landed within a minute of the previous call
with nothing in the log to say why. Each live compile now hashes the system
prompt, the tool schemas and every message once, compares them with the
session's previous payload, and logs one line only when something before
the previous volatile tail changed. The same fields ride on the payload metadata.
"""

from __future__ import annotations

import json
import logging

import pytest

from core.context import compiler
from core.context.compiler import _prefix_diff, compile_context

LOGGER = "pernix.context.compiler"
TOOLS = [{"type": "function", "function": {"name": "bash", "description": "run", "parameters": {"type": "object"}}}]


def _diff_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "context.prefix_diff" in r.getMessage()]


def _msgs(*contents: str) -> list[dict]:
    return [{"role": "system", "content": contents[0]}] + [{"role": "user", "content": c} for c in contents[1:]]


def _round(db, sid, root, i):
    db.add_message(
        sid,
        "assistant",
        "",
        tool_calls=json.dumps([{"id": f"c{i}", "name": "bash", "arguments": "{}"}]),
        metadata=json.dumps({"parent_user_msg_id": root}),
    )
    return db.add_message(
        sid, "tool", f"output {i}", tool_call_id=f"c{i}", metadata=json.dumps({"parent_user_msg_id": root})
    )


@pytest.fixture
def session():
    from db import models as db

    sid = db.create_session(title="diag")
    root = db.add_message(sid, "user", "do it")
    return db, sid, root


def test_a_growing_turn_with_a_held_prefix_logs_nothing(session, caplog):
    db, sid, root = session
    caplog.set_level(logging.INFO, logger=LOGGER)
    _round(db, sid, root, 1)
    first = compile_context(sid, tool_schemas=TOOLS, turn_user_msg_id=root)
    assert first.metadata.prefix_compared is False
    for i in range(2, 6):
        _round(db, sid, root, i)
        payload = compile_context(sid, tool_schemas=TOOLS, turn_user_msg_id=root)
        assert payload.metadata.prefix_compared is True
        assert payload.metadata.prefix_first_changed_msg == -1
        assert not payload.metadata.prefix_sys_changed
        assert not payload.metadata.prefix_tools_changed
        assert payload.metadata.prefix_msg_count == len(payload.messages)
    assert _diff_lines(caplog) == []


def test_a_system_prompt_change_is_reported(session, caplog):
    db, sid, root = session
    caplog.set_level(logging.INFO, logger=LOGGER)
    compile_context(sid, tool_schemas=TOOLS, scout_report_text="plan A", turn_user_msg_id=root)
    payload = compile_context(sid, tool_schemas=TOOLS, scout_report_text="plan B", turn_user_msg_id=root)
    assert payload.metadata.prefix_sys_changed is True
    assert payload.metadata.prefix_tools_changed is False
    lines = _diff_lines(caplog)
    assert len(lines) == 1 and f"session={sid}" in lines[0] and "sys_changed=True" in lines[0]


def test_a_tools_change_is_reported(session, caplog):
    db, sid, root = session
    caplog.set_level(logging.INFO, logger=LOGGER)
    compile_context(sid, tool_schemas=TOOLS, turn_user_msg_id=root)
    payload = compile_context(sid, tool_schemas=None, turn_user_msg_id=root)
    assert payload.metadata.prefix_tools_changed is True
    assert "tools_changed=True" in _diff_lines(caplog)[0]


def test_an_edited_middle_row_is_named_by_index(session, caplog):
    db, sid, root = session
    caplog.set_level(logging.INFO, logger=LOGGER)
    ids = [_round(db, sid, root, i) for i in range(1, 6)]
    before = compile_context(sid, tool_schemas=TOOLS, turn_user_msg_id=root)
    db.update_message_content(ids[1], "output 2, edited")
    payload = compile_context(sid, tool_schemas=TOOLS, turn_user_msg_id=root)
    idx = next(i for i, m in enumerate(payload.messages) if m.get("content") == "output 2, edited")
    assert before.messages[idx]["content"] == "output 2"
    assert payload.metadata.prefix_first_changed_msg == idx
    assert payload.metadata.prefix_sys_changed is False
    line = _diff_lines(caplog)[0]
    assert f"first_changed_msg={idx} of {len(payload.messages)}" in line


def test_compiles_outside_a_turn_are_not_tracked(session, caplog):
    db, sid, root = session
    caplog.set_level(logging.INFO, logger=LOGGER)
    compile_context(sid, tool_schemas=TOOLS, turn_user_msg_id=root)
    viewer = compile_context(sid, scout_report_text="other", tool_schemas=None)
    assert viewer.metadata.prefix_compared is False
    payload = compile_context(sid, tool_schemas=TOOLS, turn_user_msg_id=root)
    assert payload.metadata.prefix_first_changed_msg == -1
    assert _diff_lines(caplog) == []


def test_helper_only_skips_the_previous_volatile_tail(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    _prefix_diff("helper-a", _msgs("sys", "a", "b", "c", "tail1"), None)
    # Only the old volatile tail may change: no report.
    d = _prefix_diff("helper-a", _msgs("sys", "a", "b", "c", "y", "tail2"), None)
    assert d["first_changed_msg"] == -1 and _diff_lines(caplog) == []
    # The previous payload's last history row changing is reported.
    d = _prefix_diff("helper-a", _msgs("sys", "a", "b", "c", "Y", "tail3"), None)
    assert d["first_changed_msg"] == 4
    d = _prefix_diff("helper-a", _msgs("sys", "A", "b", "c", "Y", "tail4"), None)
    assert d["first_changed_msg"] == 1
    # A shorter payload (rows dropped) is a change too.
    d = _prefix_diff("helper-a", _msgs("sys", "A"), None)
    assert d["first_changed_msg"] == 2


def test_the_tracked_sessions_are_bounded(monkeypatch):
    monkeypatch.setattr(compiler, "_prefix_state", type(compiler._prefix_state)())
    for i in range(compiler.PREFIX_TRACK_SESSIONS + 10):
        _prefix_diff(f"s{i}", _msgs("sys"), None)
    assert len(compiler._prefix_state) == compiler.PREFIX_TRACK_SESSIONS
    assert "s0" not in compiler._prefix_state
