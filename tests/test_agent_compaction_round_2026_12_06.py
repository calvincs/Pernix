"""Proactive compaction must apply to the round that paid for it.

The loop awaited the compactor and then sent the payload it had compiled
before the fold, so the summary cost a call and the round still shipped the
whole pre-fold history. A compaction that ran now re-compiles the same round;
a refusal sends the original payload once.
"""

import pytest

from core.agent import run_agent
from core.context.compaction import NOTHING_TO_SUMMARIZE
from core.llm.types import StreamEvent, StreamEventType, TokenUsage
from sessions.state import AgentSession


def _answer() -> list[StreamEvent]:
    return [
        StreamEvent(type=StreamEventType.TOKEN, content="done"),
        StreamEvent(type=StreamEventType.USAGE, usage=TokenUsage(prompt_tokens=10, completion_tokens=5)),
        StreamEvent(type=StreamEventType.DONE),
    ]


@pytest.fixture
def fake_stream(monkeypatch):
    from core.tools.registry import ToolRegistry
    from tests.conftest import FakeLLMClient

    fake = FakeLLMClient(stream_events=[_answer()])
    monkeypatch.setattr("core.agent.get_llm_client", lambda: fake)
    monkeypatch.setattr("core.llm.client._client", fake)
    monkeypatch.setattr("core.agent.get_registry", lambda: ToolRegistry())
    return fake


@pytest.fixture
def compile_flag(monkeypatch):
    """Wrap the real compiler; the test decides needs_compaction."""
    import core.agent as agent_mod

    real = agent_mod.compile_context
    state = {"needs": True, "compiles": 0}

    def _compile(**kwargs):
        payload = real(**kwargs)
        payload.needs_compaction = state["needs"]
        state["compiles"] += 1
        return payload

    monkeypatch.setattr("core.agent.compile_context", _compile)
    return state


def _texts(messages) -> str:
    return "\n".join(str(m.get("content", "")) for m in messages)


async def test_a_fold_is_sent_in_the_same_round(fake_stream, compile_flag, monkeypatch):
    from db import models as db

    calls = []

    async def _folds(session_id, messages, **kwargs):
        calls.append(len(messages))
        db.add_message(session_id, "system", "[Compacted summary] SUMMARY-MARKER of earlier work")
        compile_flag["needs"] = False
        return True

    monkeypatch.setattr("core.agent.compact_with_llm", _folds)
    sid = db.create_session(title="fold round")
    root = db.add_message(sid, "user", "Do the thing.")
    session = AgentSession(session_id=sid)
    session.current_turn_user_msg_id = root

    await run_agent(sid, "Do the thing.", session, pre_saved=True)

    assert len(calls) == 1, "exactly one compaction for the round"
    assert len(fake_stream.calls) == 1
    assert "SUMMARY-MARKER" in _texts(fake_stream.calls[0]["messages"]), "the request must be the recompiled one"
    assert compile_flag["compiles"] == 2
    assert session.termination_reason == "complete"


async def test_a_still_flagged_recompile_does_not_compact_again(fake_stream, compile_flag, monkeypatch):
    """The recompiled round is not proactive_due again even if the compiler
    still flags it: one compaction, one send, no loop."""
    from db import models as db

    calls = []

    async def _folds(session_id, messages, **kwargs):
        calls.append(1)
        return True

    monkeypatch.setattr("core.agent.compact_with_llm", _folds)
    sid = db.create_session(title="still flagged")
    root = db.add_message(sid, "user", "Do the thing.")
    session = AgentSession(session_id=sid)
    session.current_turn_user_msg_id = root

    await run_agent(sid, "Do the thing.", session, pre_saved=True)

    assert len(calls) == 1
    assert len(fake_stream.calls) == 1


async def test_a_refusal_sends_the_original_payload_once(fake_stream, compile_flag, monkeypatch):
    from db import models as db

    calls = []

    async def _refuses(session_id, messages, **kwargs):
        calls.append(1)
        outcome = kwargs.get("outcome")
        if outcome is not None:
            outcome.reason = NOTHING_TO_SUMMARIZE
        return False

    monkeypatch.setattr("core.agent.compact_with_llm", _refuses)
    sid = db.create_session(title="refusal")
    root = db.add_message(sid, "user", "Do the thing.")
    session = AgentSession(session_id=sid)
    session.current_turn_user_msg_id = root

    await run_agent(sid, "Do the thing.", session, pre_saved=True)

    assert len(calls) == 1
    assert len(fake_stream.calls) == 1
    assert compile_flag["compiles"] == 1, "a refusal must not recompile"
    assert "Do the thing." in _texts(fake_stream.calls[0]["messages"])


# --- Item 3c (agent side): the refusal lapses once new rows exist ---------


def _controller(monkeypatch, db, behaviour):
    from core.agent import _CompactionController
    from sessions import state_v2 as sv2

    calls = []

    async def _compactor(session_id, messages, **kwargs):
        calls.append(1)
        outcome = kwargs.get("outcome")
        if behaviour == "refuse" and outcome is not None:
            outcome.reason = NOTHING_TO_SUMMARIZE
        if behaviour == "in_turn_fail" and outcome is not None:
            outcome.in_turn = True
        return False

    monkeypatch.setattr("core.agent.compact_with_llm", _compactor)
    sid = db.create_session(title="refusal lapse")
    db.add_message(sid, "user", "long ask")
    session = AgentSession(session_id=sid)
    session.emit_event = lambda e: None
    sv2._set_state(session, sv2.SessionStateV2.PROCESSING)
    payload = type("P", (), {"token_count": 19_000, "messages": [], "history_budget": 15_000})()
    return _CompactionController(session, sid), sid, payload, calls


def _add_rows(db, sid, n):
    for i in range(n):
        db.add_message(sid, "assistant" if i % 2 == 0 else "tool", f"row {i}")


async def test_a_refusal_lapses_after_eight_new_rows(monkeypatch):
    from db import models as db

    ctl, sid, payload, calls = _controller(monkeypatch, db, "refuse")
    await ctl.run(payload, transition_reason="compact-proactive", tool_round=0)
    assert ctl.cannot_help and not ctl.proactive_due(1)

    _add_rows(db, sid, 3)
    await ctl.recheck_refusal()
    assert ctl.cannot_help, "three rows later the refusal still stands"
    assert not ctl.proactive_due(2)

    _add_rows(db, sid, 5)
    await ctl.recheck_refusal()
    assert not ctl.cannot_help, "eight rows later the compactor may be asked again"
    assert ctl.proactive_due(3)
    await ctl.run(payload, transition_reason="compact-proactive", tool_round=3)
    assert len(calls) == 2


async def test_a_failed_in_turn_fold_stays_sticky(monkeypatch):
    from db import models as db

    ctl, sid, payload, calls = _controller(monkeypatch, db, "in_turn_fail")
    await ctl.run(payload, transition_reason="compact-proactive", tool_round=0)
    assert ctl.cannot_help
    _add_rows(db, sid, 20)
    await ctl.recheck_refusal()
    assert ctl.cannot_help
    assert not ctl.proactive_due(9)


async def test_too_few_rows_in_the_live_turn_lapses_too(monkeypatch):
    """compact_with_llm marks in_turn before its "fewer than four foldable
    rows" return; that refusal is NOTHING_TO_SUMMARIZE and must lapse."""
    from db import models as db

    ctl, sid, payload, calls = _controller(monkeypatch, db, "in_turn_fail")

    async def _few_rows(session_id, messages, **kwargs):
        calls.append(1)
        outcome = kwargs["outcome"]
        outcome.in_turn = True
        outcome.reason = NOTHING_TO_SUMMARIZE
        return False

    monkeypatch.setattr("core.agent.compact_with_llm", _few_rows)
    await ctl.run(payload, transition_reason="compact-proactive", tool_round=0)
    assert ctl.cannot_help
    _add_rows(db, sid, 8)
    await ctl.recheck_refusal()
    assert not ctl.cannot_help
    assert ctl.proactive_due(1)
