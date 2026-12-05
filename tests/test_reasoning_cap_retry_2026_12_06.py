"""A reply that spends the whole output budget on reasoning gets one retry.

finish_reason "length" with no answer and no tool call used to be logged and
then read as a finished, empty turn: nothing saved, termination "complete".
Now the harness writes a one-round note, retries once at low effort, and on a
second such reply ends the turn as "reasoning_cap" with a row a parent can read.
"""

import json

import pytest

from core.agent import run_agent
from core.llm import reasoning as reasoning_mod
from core.llm.types import StreamEvent, StreamEventType, TokenUsage
from sessions.state import AgentSession

NOTE = "Harness note (not from the user): your last reply spent the whole output budget"


def _cap() -> list[StreamEvent]:
    return [
        StreamEvent(type=StreamEventType.REASONING, reasoning="thinking " * 50),
        StreamEvent(type=StreamEventType.USAGE, usage=TokenUsage(prompt_tokens=10, completion_tokens=4096)),
        StreamEvent(type=StreamEventType.DONE, finish_reason="length"),
    ]


def _length_with_text() -> list[StreamEvent]:
    return [
        StreamEvent(type=StreamEventType.TOKEN, content="part one of the answer"),
        StreamEvent(type=StreamEventType.USAGE, usage=TokenUsage(prompt_tokens=10, completion_tokens=50)),
        StreamEvent(type=StreamEventType.DONE, finish_reason="length"),
    ]


def _answer() -> list[StreamEvent]:
    return [
        StreamEvent(type=StreamEventType.TOKEN, content="the answer"),
        StreamEvent(type=StreamEventType.USAGE, usage=TokenUsage(prompt_tokens=10, completion_tokens=5)),
        StreamEvent(type=StreamEventType.DONE, finish_reason="stop"),
    ]


def _install(monkeypatch, scripts):
    from core.tools.registry import ToolRegistry
    from tests.conftest import FakeLLMClient

    class _Recording(FakeLLMClient):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.efforts = []

        def chat_stream(self, messages, **kwargs):
            self.efforts.append(reasoning_mod.effort_for(kwargs.get("model", "")))
            return super().chat_stream(messages, **kwargs)

    fake = _Recording(stream_events=scripts)
    monkeypatch.setattr("core.agent.get_llm_client", lambda: fake)
    monkeypatch.setattr("core.llm.client._client", fake)
    monkeypatch.setattr("core.agent.get_registry", lambda: ToolRegistry())
    return fake


def _session(db):
    sid = db.create_session(title="reasoning cap")
    root = db.add_message(sid, "user", "Work it out.")
    session = AgentSession(session_id=sid)
    session.current_turn_user_msg_id = root
    session.reasoning_effort = "high"
    return sid, root, session


def _has_note(messages) -> bool:
    return any(NOTE in str(m.get("content", "")) for m in messages)


async def test_one_retry_at_low_effort_then_effort_is_restored(monkeypatch):
    from db import models as db

    fake = _install(monkeypatch, [_cap(), _length_with_text(), _answer()])
    sid, root, session = _session(db)

    await run_agent(sid, "Work it out.", session, pre_saved=True)

    assert len(fake.calls) == 3
    assert fake.efforts == ["high", "low", "high"]
    assert _has_note(fake.calls[1]["messages"]), "the retry must see the note"
    assert session.termination_reason == "complete"

    note = next(m for m in db.get_messages(sid) if NOTE in (m.get("content") or ""))
    meta = json.loads(note["metadata"])
    assert meta["ephemeral_rounds"] == 1
    assert meta["ephemeral_turn"] == root


async def test_a_second_cap_ends_the_turn_with_a_readable_row(monkeypatch):
    from db import models as db

    fake = _install(monkeypatch, [_cap(), _cap()])
    sid, _root, session = _session(db)

    await run_agent(sid, "Work it out.", session, pre_saved=True)

    assert len(fake.calls) == 2
    assert session.termination_reason == "reasoning_cap"
    last = [m for m in db.get_messages(sid) if m["role"] == "assistant"][-1]
    assert last["content"].startswith("(no answer: the output budget was used up by reasoning on two calls in a row")
    assert "4096 tokens each" in last["content"]
    assert reasoning_mod.effort_for("") == "high", "effort must be restored after the low call"


async def test_setting_off_keeps_the_old_path(monkeypatch):
    from config import settings
    from db import models as db

    monkeypatch.setattr(settings, "reasoning_cap_retry", False, raising=False)
    fake = _install(monkeypatch, [_cap(), _answer()])
    sid, _root, session = _session(db)

    await run_agent(sid, "Work it out.", session, pre_saved=True)

    assert len(fake.calls) == 1
    assert session.termination_reason == "complete"
    assert not any(NOTE in (m.get("content") or "") for m in db.get_messages(sid))


async def test_a_length_reply_with_text_takes_the_continuation(monkeypatch):
    from db import models as db

    fake = _install(monkeypatch, [_length_with_text(), _answer()])
    sid, _root, session = _session(db)

    await run_agent(sid, "Work it out.", session, pre_saved=True)

    assert len(fake.calls) == 2
    assert fake.efforts == ["high", "high"]
    assert not _has_note(fake.calls[1]["messages"])


async def test_effort_is_restored_when_the_low_call_raises(monkeypatch):
    """The effort is a contextvar; a call that raises must not leave the
    rest of the turn (or the next turn in this task) at low."""
    import core.agent as agent_mod
    from db import models as db

    _install(monkeypatch, [_cap(), _answer()])
    real = agent_mod.stream_with_failover
    calls = {"n": 0}

    async def _ladder(**kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            assert reasoning_mod.effort_for("") == "low"
            raise RuntimeError("ladder exploded")
        return await real(**kwargs)

    monkeypatch.setattr("core.agent.stream_with_failover", _ladder)
    sid, _root, session = _session(db)

    with pytest.raises(RuntimeError):
        await run_agent(sid, "Work it out.", session, pre_saved=True)

    assert calls["n"] == 2
    assert reasoning_mod.effort_for("") == "high"


async def test_the_limit_is_two_caps_in_a_row_not_two_per_turn(monkeypatch):
    from db import models as db

    fake = _install(monkeypatch, [_cap(), _length_with_text(), _cap(), _answer()])
    sid, _root, session = _session(db)

    await run_agent(sid, "Work it out.", session, pre_saved=True)

    assert len(fake.calls) == 4
    assert fake.efforts == ["high", "low", "high", "low"]
    assert session.termination_reason == "complete"
    notes = [m for m in db.get_messages(sid) if NOTE in (m.get("content") or "")]
    assert len(notes) == 2


async def test_a_cap_on_a_tools_off_round_retries_with_tools_off(monkeypatch, tool_registry):
    import core.agent as agent_mod
    from db import models as db

    fake = _install(monkeypatch, [_cap(), _answer()])
    monkeypatch.setattr("core.agent.get_registry", lambda: tool_registry)

    class _LoopBroken(agent_mod.StuckDetector):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.force_text = True  # the first round is a loop-break round

    monkeypatch.setattr("core.agent.StuckDetector", _LoopBroken)
    sid, _root, session = _session(db)

    await run_agent(sid, "Work it out.", session, pre_saved=True)

    assert len(fake.calls) == 2
    assert fake.calls[0]["tools"] is None
    assert fake.calls[1]["tools"] is None, "the retry must keep tools off"
