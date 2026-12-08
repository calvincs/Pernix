"""Limits pass 2026-12-08 / B1: `max_tool_rounds` is a renewing checkpoint.

A healthy window renewed only `round_cap_auto_continue` times, so a long but
healthy turn hit a wall set by a renewal count rather than by anything wrong
with the work. Now the window renews at every checkpoint while
`_round_renewal_refusal` finds nothing against it, and the hard constant
`core.agent.MAX_ROUNDS_PER_TURN` bounds the turn. The constant counts every
round spent across windows, not the window index, which a renewal resets.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from core.agent import run_agent
from core.llm.types import StreamEvent, StreamEventType, TokenUsage, ToolCall
from core.scout.report import ScoutReport
from sessions.state import AgentSession
from tests.conftest import FakeLLMClient


class WorkingClient(FakeLLMClient):
    """Calls a tool on each of the first `tool_calls` offered rounds (all of
    them when None), then answers in prose."""

    def __init__(self, session, tool_calls=None, on_call=None):
        super().__init__()
        self.session = session
        self.tool_calls = tool_calls
        self.on_call = on_call
        self.n = 0
        self.tools_offered: list[bool] = []

    async def chat_stream(self, messages, tools=None, model="", **kw):
        self.n += 1
        self.tools_offered.append(tools is not None)
        if self.on_call:
            self.on_call(self.n, tools, self.session)
        if tools and (self.tool_calls is None or self.n <= self.tool_calls):
            yield StreamEvent(
                type=StreamEventType.TOOL_CALL,
                tool_calls=[ToolCall(id=f"tc{self.n}", name="step_tool", arguments=json.dumps({"n": self.n}))],
            )
        else:
            yield StreamEvent(type=StreamEventType.TOKEN, content=f"Done after {self.n} calls.")
        yield StreamEvent(
            type=StreamEventType.USAGE,
            usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )
        yield StreamEvent(type=StreamEventType.DONE)


async def _drive(monkeypatch, *, window: int, ceiling: int = 5000, tool_calls=None, on_call=None):
    from core.tools.registry import ToolRegistry
    from db import models as db

    monkeypatch.setattr("config.settings.max_tool_rounds", window)
    monkeypatch.setattr("core.agent.MAX_ROUNDS_PER_TURN", ceiling)
    monkeypatch.setattr("core.llm.client.renew_phase_budget", lambda sid, w, c=0.0: w)

    reg = ToolRegistry()
    reg.register(
        name="step_tool",
        func=lambda n=0: f"step {n} done",
        description="do one step",
        parameters={"type": "object", "properties": {"n": {"type": "integer"}}},
        parallel_safe=True,
        timeout=5,
    )
    monkeypatch.setattr("core.agent.get_registry", lambda: reg)

    sid = db.create_session(title="B1")
    session = AgentSession(session_id=sid)
    session.last_scout_report = ScoutReport(recommended_tools=["step_tool"])
    events: list[dict] = []
    _orig_emit = session.emit_event
    monkeypatch.setattr(session, "emit_event", lambda ev: (events.append(ev), _orig_emit(ev))[1])
    fake = WorkingClient(session, tool_calls=tool_calls, on_call=on_call)
    monkeypatch.setattr("core.agent.get_llm_client", lambda: fake)
    monkeypatch.setattr("core.llm.client._client", fake)

    await run_agent(sid, "a long task", session)
    msgs = db.get_messages(sid)
    return SimpleNamespace(
        session=session,
        fake=fake,
        renewals=[e for e in events if e.get("type") == "turn.round_renewal"],
        notices=[m["content"] for m in msgs if m["role"] == "system" and "round budget renewed" in m["content"]],
        tool_rows=[m for m in msgs if m["role"] == "tool"],
    )


async def test_a_healthy_turn_renews_three_times_and_completes(monkeypatch):
    # Window of 3: tools on rounds 1-7, prose on call 8. Checkpoints after
    # rounds 2, 4 and 6 each renew; the turn then finishes on its own.
    run = await _drive(monkeypatch, window=3, tool_calls=7)

    assert len(run.renewals) == 3
    assert [e["rounds_spent"] for e in run.renewals] == [2, 4, 6]
    assert len(run.notices) == 3
    assert all("LAST renewal" not in n for n in run.notices)
    assert len(run.tool_rows) == 7
    assert run.session.termination_reason == "complete"


@pytest.mark.parametrize(
    "reason",
    [
        "turn already errored (boom)",
        "no progress — the stuck detector is repeating",
        "a user message is queued for the next turn",
        "goal budget spent (tokens 10/10)",
    ],
)
async def test_each_refusal_reason_ends_at_the_first_checkpoint(monkeypatch, reason):
    async def _refuse(session, session_id, stuck):
        return reason

    monkeypatch.setattr("core.agent._round_renewal_refusal", _refuse)
    run = await _drive(monkeypatch, window=3)

    assert run.renewals == []
    assert run.fake.tools_offered == [True, True, False]
    assert run.session.termination_reason == "round_ceiling"


async def test_the_hard_ceiling_counts_rounds_spent_not_the_window(monkeypatch):
    # Constant 7, window 3: renewals after rounds 2 and 4; the third window's
    # checkpoint falls on round 7, the turn's own synthesis round.
    run = await _drive(monkeypatch, window=3, ceiling=7)

    assert run.fake.n == 7
    assert run.fake.tools_offered == [True] * 6 + [False]
    assert len(run.renewals) == 2
    assert run.session.termination_reason == "round_ceiling"


async def test_the_hard_ceiling_lands_mid_window(monkeypatch):
    # A window bigger than the ceiling: the ceiling still binds.
    run = await _drive(monkeypatch, window=50, ceiling=5)

    assert run.fake.n == 5
    assert run.fake.tools_offered == [True] * 4 + [False]
    assert run.session.termination_reason == "round_ceiling"


async def test_a_queued_user_message_still_refuses_renewal(monkeypatch):
    def _queue_on_second_call(n, tools, session):
        if n == 2:
            session.pending_messages.append(("one more thing", None, False))

    run = await _drive(monkeypatch, window=3, on_call=_queue_on_second_call)

    assert run.renewals == []
    assert run.fake.n <= 3
    assert run.session.termination_reason != "complete"


def test_the_agent_no_longer_reads_the_renewal_count_setting():
    import inspect

    from core import agent

    assert 'round_cap_auto_continue"' not in inspect.getsource(agent)
    assert 'getattr(settings, "round_cap_auto_continue"' not in inspect.getsource(agent)
