"""reasoning_effort_tool_rounds: one step down after round 1, never back up.

The chat template writes the reasoning effort at the very start of the
prompt, so every change of effort makes the server read the whole prompt
again. Round 1 of a turn (reading the ask, planning) runs at the normal
effort; every later round of the same turn runs at the tool-round effort, and
the turn never switches back. "" (the default) leaves every round at the
normal effort. A per-session effort the user picked wins on every round.
"""

import logging

import pytest

from core.agent import run_agent
from core.llm import reasoning as reasoning_mod
from core.llm.types import StreamEvent, StreamEventType, TokenUsage, ToolCall
from sessions.state import AgentSession


def _tool(n: int) -> list[StreamEvent]:
    return [
        StreamEvent(
            type=StreamEventType.TOOL_CALL,
            tool_calls=[ToolCall(id=f"tc{n}", name="noop", arguments=f'{{"n": {n}}}')],
        ),
        StreamEvent(type=StreamEventType.USAGE, usage=TokenUsage(prompt_tokens=10, completion_tokens=5)),
        StreamEvent(type=StreamEventType.DONE, finish_reason="tool_calls"),
    ]


def _cap() -> list[StreamEvent]:
    return [
        StreamEvent(type=StreamEventType.REASONING, reasoning="thinking " * 50),
        StreamEvent(type=StreamEventType.USAGE, usage=TokenUsage(prompt_tokens=10, completion_tokens=4096)),
        StreamEvent(type=StreamEventType.DONE, finish_reason="length"),
    ]


def _answer() -> list[StreamEvent]:
    return [
        StreamEvent(type=StreamEventType.TOKEN, content="All done."),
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

    reg = ToolRegistry()
    reg.register(
        name="noop",
        func=lambda n=0, _context=None: f"ok {n}",
        description="Does nothing.",
        parameters={"type": "object", "properties": {"n": {"type": "integer"}}},
    )
    fake = _Recording(stream_events=scripts)
    monkeypatch.setattr("core.agent.get_llm_client", lambda: fake)
    monkeypatch.setattr("core.llm.client._client", fake)
    monkeypatch.setattr("core.agent.get_registry", lambda: reg)
    return fake


def _session(db, effort=None):
    sid = db.create_session(title="tool rounds")
    root = db.add_message(sid, "user", "Do the steps.")
    session = AgentSession(session_id=sid)
    session.current_turn_user_msg_id = root
    session.reasoning_effort = effort
    return sid, session


@pytest.fixture
def efforts(monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "reasoning_effort", "high", raising=False)
    monkeypatch.setattr(settings, "reasoning_effort_tool_rounds", "medium", raising=False)


async def test_round_one_normal_then_tool_round_effort(monkeypatch, efforts, caplog):
    from db import models as db

    fake = _install(monkeypatch, [_tool(1), _tool(2), _answer()])
    sid, session = _session(db)

    with caplog.at_level(logging.INFO, logger="pernix.agent"):
        await run_agent(sid, "Do the steps.", session, pre_saved=True)

    assert fake.efforts == ["high", "medium", "medium"]
    assert session.termination_reason == "complete"
    rounds = [r.getMessage() for r in caplog.records if r.getMessage().startswith("agent.round ")]
    assert any("effort=high" in r for r in rounds), rounds
    assert any("effort=medium" in r and "(final)" in r for r in rounds), rounds


async def test_default_off_keeps_every_round_at_the_normal_effort(monkeypatch):
    from config import settings
    from db import models as db

    monkeypatch.setattr(settings, "reasoning_effort", "high", raising=False)
    monkeypatch.setattr(settings, "reasoning_effort_tool_rounds", "", raising=False)
    fake = _install(monkeypatch, [_tool(1), _tool(2), _answer()])
    sid, session = _session(db)

    await run_agent(sid, "Do the steps.", session, pre_saved=True)

    assert fake.efforts == ["high", "high", "high"]


async def test_a_session_effort_wins_on_every_round(monkeypatch, efforts):
    from db import models as db

    fake = _install(monkeypatch, [_tool(1), _tool(2), _answer()])
    sid, session = _session(db, effort="xhigh")

    await run_agent(sid, "Do the steps.", session, pre_saved=True)

    assert fake.efforts == ["xhigh", "xhigh", "xhigh"]


async def test_the_cap_retry_restores_the_round_effort(monkeypatch, efforts):
    from db import models as db

    fake = _install(monkeypatch, [_tool(1), _cap(), _tool(2), _answer()])
    sid, session = _session(db)

    await run_agent(sid, "Do the steps.", session, pre_saved=True)

    # Not back to the Primary effort after the low retry: the round's own.
    assert fake.efforts == ["high", "medium", "low", "medium"]


async def test_the_next_turn_starts_at_the_normal_effort_again(monkeypatch, efforts):
    from db import models as db

    fake = _install(monkeypatch, [_tool(1), _answer(), _tool(2), _answer()])
    sid, session = _session(db)

    await run_agent(sid, "Do the steps.", session, pre_saved=True)
    root = db.add_message(sid, "user", "Again.")
    session.current_turn_user_msg_id = root
    await run_agent(sid, "Again.", session, pre_saved=True)

    assert fake.efforts == ["high", "medium", "high", "medium"]


def test_effort_for_ranking(monkeypatch):
    """Background > one-call override > session > tool rounds > Primary."""
    import contextvars

    from config import settings

    monkeypatch.setattr(settings, "reasoning_effort", "high", raising=False)
    monkeypatch.setattr(settings, "reasoning_effort_tool_rounds", "low", raising=False)
    monkeypatch.setattr(settings, "reasoning_effort_background", "minimal", raising=False)

    def _run():
        reasoning_mod.set_session_effort(None)
        reasoning_mod.reset_tool_rounds()
        seen = [reasoning_mod.effort_for("")]
        reasoning_mod.enter_tool_rounds()
        seen.append(reasoning_mod.effort_for(""))
        with reasoning_mod.call_effort("none"):
            seen.append(reasoning_mod.effort_for(""))
            with reasoning_mod.background_work():
                seen.append(reasoning_mod.effort_for(""))
        seen.append(reasoning_mod.effort_for(""))
        reasoning_mod.set_session_effort("max")
        seen.append(reasoning_mod.effort_for(""))
        return seen

    assert contextvars.copy_context().run(_run) == ["high", "low", "none", "minimal", "low", "max"]
