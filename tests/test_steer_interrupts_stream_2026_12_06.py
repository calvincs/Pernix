"""A user correction can interrupt a generation that is still running.

A correction bumps session.user_steer_seq, but only the bash wait loop read
it: the model kept writing an answer to the old ask until the stream ended.
Now the call runs as a task; once the counter moves and the call has run
steer_interrupt_stream_after_s, the call is cancelled, a stream.reset tells
the UI to drop the partial, nothing of it is saved, and the round re-compiles
with the correction.
"""

import asyncio
import json
from unittest.mock import MagicMock, patch

import pytest

import core.agent as agent_mod
from core.agent import _stream_unless_corrected, run_agent
from core.llm.types import StreamEvent, StreamEventType, TokenUsage, ToolCall
from sessions.state import AgentSession

PARTIAL = "PARTIAL-ANSWER-TO-THE-OLD-ASK"


def _answer(text="the corrected answer") -> list[StreamEvent]:
    return [
        StreamEvent(type=StreamEventType.TOKEN, content=text),
        StreamEvent(type=StreamEventType.USAGE, usage=TokenUsage(prompt_tokens=10, completion_tokens=5)),
        StreamEvent(type=StreamEventType.DONE, finish_reason="stop"),
    ]


class _HangingClient:
    """Script entries: an event list, or "hang" / "hang_tool" for a call that
    writes a partial and then waits until `release` is set."""

    def __init__(self, scripts):
        from tests.conftest import FakeLLMClient

        self._base = FakeLLMClient()
        self.router = self._base.router
        self.scripts = scripts
        self.calls = []
        self.closed = 0
        self.release = asyncio.Event()
        self.hanging = asyncio.Event()

    def __getattr__(self, name):
        return getattr(self._base, name)

    async def chat_stream(self, messages, **kwargs):
        self.calls.append({"messages": messages, "tools": kwargs.get("tools")})
        script = self.scripts[len(self.calls) - 1]
        try:
            if isinstance(script, str):
                yield StreamEvent(type=StreamEventType.TOKEN, content=PARTIAL)
                if script == "hang_tool":
                    yield StreamEvent(
                        type=StreamEventType.TOOL_CALL,
                        tool_calls=[ToolCall(id="tc1", name="bash", arguments='{"command": "rm -rf build"}')],
                    )
                self.hanging.set()
                await self.release.wait()
                yield StreamEvent(type=StreamEventType.DONE, finish_reason="stop")
            else:
                for event in script:
                    yield event
        finally:
            self.closed += 1


@pytest.fixture
def fast(monkeypatch):
    from config import settings

    monkeypatch.setattr(agent_mod, "_STEER_POLL_S", 0.02)
    monkeypatch.setattr(settings, "steer_interrupt_stream_after_s", 0.2, raising=False)


def _install(monkeypatch, client):
    from core.tools.registry import ToolRegistry

    monkeypatch.setattr("core.agent.get_llm_client", lambda: client)
    monkeypatch.setattr("core.llm.client._client", client)
    monkeypatch.setattr("core.agent.get_registry", lambda: ToolRegistry())


def _session(db):
    sid = db.create_session(title="steer interrupt")
    root = db.add_message(sid, "user", "Summarise the old file.")
    session = AgentSession(session_id=sid)
    session.current_turn_user_msg_id = root
    events = []
    session.emit_event = events.append
    return sid, root, session, events


def _steer(db, session, sid, root, text, *, bump=True):
    """What manager.steer does for a live turn."""
    meta = {"injected": True, "delivery_kind": "correction", "delivery_status": "pending", "parent_user_msg_id": root}
    db.add_message(sid, "user", text, metadata=json.dumps(meta))
    session.turn.user_row_version += 1
    if bump:
        session.user_steer_seq += 1


def _texts(messages) -> str:
    return "\n".join(str(m.get("content", "")) for m in messages)


async def _steer_after(client, delay, fn):
    await client.hanging.wait()
    await asyncio.sleep(delay)
    fn()


async def test_a_correction_cancels_the_call_and_the_next_request_holds_it(fast, monkeypatch):
    from db import models as db

    client = _HangingClient(["hang", _answer()])
    _install(monkeypatch, client)
    sid, root, session, events = _session(db)

    steer = asyncio.create_task(
        _steer_after(client, 0.25, lambda: _steer(db, session, sid, root, "Actually summarise the NEW file."))
    )
    await asyncio.wait_for(run_agent(sid, "Summarise the old file.", session, pre_saved=True), 10)
    await steer

    assert len(client.calls) == 2
    assert client.closed == 2, "the cancelled stream must be closed"
    resets = [e for e in events if e.get("type") == "stream.reset"]
    assert resets and resets[0]["reason"] == "user_correction" and resets[0]["discard_partial"] is True
    assert "Actually summarise the NEW file." in _texts(client.calls[1]["messages"])
    assert "Actually summarise the NEW file." not in _texts(client.calls[0]["messages"])
    rows = db.get_messages(sid)
    assert not any(PARTIAL in (m.get("content") or "") for m in rows), "nothing of the partial is saved"
    assert session.termination_reason == "complete"


async def test_a_partial_tool_call_is_dropped_whole(fast, monkeypatch):
    from db import models as db

    client = _HangingClient(["hang_tool", _answer()])
    _install(monkeypatch, client)
    sid, root, session, _events = _session(db)

    steer = asyncio.create_task(_steer_after(client, 0.25, lambda: _steer(db, session, sid, root, "Stop, do not.")))
    await asyncio.wait_for(run_agent(sid, "Summarise the old file.", session, pre_saved=True), 10)
    await steer

    rows = db.get_messages(sid)
    assert not any(m["role"] == "tool" for m in rows), "no call from the cancelled reply may reach the gate"
    assert not any(m.get("tool_calls") for m in rows)


async def test_a_correction_before_the_threshold_waits_for_it(monkeypatch):
    from config import settings
    from db import models as db

    monkeypatch.setattr(agent_mod, "_STEER_POLL_S", 0.02)
    monkeypatch.setattr(settings, "steer_interrupt_stream_after_s", 0.6, raising=False)
    client = _HangingClient(["hang", _answer()])
    _install(monkeypatch, client)
    sid, root, session, events = _session(db)

    reset_at = {}
    loop = asyncio.get_running_loop()
    started = loop.time()

    def _emit(e):
        events.append(e)
        if e.get("type") == "stream.reset" and e.get("reason") == "user_correction":
            reset_at["t"] = loop.time() - started

    session.emit_event = _emit
    steer = asyncio.create_task(_steer_after(client, 0.0, lambda: _steer(db, session, sid, root, "Correction.")))
    await asyncio.wait_for(run_agent(sid, "Summarise the old file.", session, pre_saved=True), 10)
    await steer

    assert reset_at["t"] >= 0.6
    assert len(client.calls) == 2


async def test_a_worker_steer_does_not_interrupt(fast, monkeypatch):
    from db import models as db

    # The second script is the existing late-correction re-read pass, which
    # a worker row also triggers; it is not an interrupt.
    client = _HangingClient(["hang", _answer()])
    _install(monkeypatch, client)
    sid, root, session, events = _session(db)

    async def _worker_then_release():
        await client.hanging.wait()
        _steer(db, session, sid, root, "[Worker abc finished] note", bump=False)
        await asyncio.sleep(0.5)  # well past the threshold
        client.release.set()

    helper = asyncio.create_task(_worker_then_release())
    await asyncio.wait_for(run_agent(sid, "Summarise the old file.", session, pre_saved=True), 10)
    await helper

    assert not any(e.get("reason") == "user_correction" for e in events)
    rows = db.get_messages(sid)
    assert any(m["role"] == "assistant" and PARTIAL in (m.get("content") or "") for m in rows), (
        "the first call must have run to its end and been saved"
    )


async def test_turn_cancel_during_the_wait_propagates_and_closes_the_stream(fast, monkeypatch):
    from db import models as db

    client = _HangingClient(["hang"])
    _install(monkeypatch, client)
    sid, _root, session, _events = _session(db)

    turn = asyncio.create_task(run_agent(sid, "Summarise the old file.", session, pre_saved=True))
    await client.hanging.wait()
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn
    assert client.closed == 1


async def test_setting_zero_awaits_the_call_directly():
    async def _call():
        return "outcome"

    session = AgentSession(session_id="x")
    session.user_steer_seq = 5
    assert await _stream_unless_corrected(session, since_seq=0, after_s=0, call=_call) == "outcome"


async def test_cancelling_the_ladder_releases_the_provider_slot(monkeypatch):
    """Real router and client: the slot comes back and the provider stream
    is closed when an interrupt cancels a call mid-generation."""
    from core.llm.client import LLMClient
    from core.llm.router import ProviderRouter
    from core.llm.semaphore import SessionAwareLLMScheduler
    from core.llm.stream_ladder import stream_with_failover

    monkeypatch.setattr(agent_mod, "_STEER_POLL_S", 0.02)

    with patch.object(ProviderRouter, "__init__", lambda self: None):
        router = ProviderRouter()
    provider_closed = []
    hanging = asyncio.Event()

    async def _endless(*args, **kwargs):
        try:
            yield StreamEvent(type=StreamEventType.TOKEN, content=PARTIAL)
            hanging.set()
            await asyncio.Event().wait()
        finally:
            provider_closed.append(True)

    provider = MagicMock()
    provider.name = "ollama"
    provider.available = True
    provider.chat_stream = MagicMock(side_effect=_endless)
    sem = SessionAwareLLMScheduler(max_concurrent=1)
    router._ollama = provider
    router._ollama_semaphore = sem
    router._providers = {"ollama": provider}
    router._semaphores = {"ollama": sem}
    router.registry = MagicMock()
    router.registry.resolve_provider.side_effect = lambda model: "ollama"
    router.registry.get_model_info.return_value = None
    router.registry.resolve_model_id.side_effect = lambda model: model

    client = LLMClient.__new__(LLMClient)
    client.router = router

    session = AgentSession(session_id="slot")

    async def _bump():
        await hanging.wait()
        assert sem.available == 0, "the call holds the slot while it streams"
        session.user_steer_seq += 1

    bumper = asyncio.create_task(_bump())
    result = await asyncio.wait_for(
        _stream_unless_corrected(
            session,
            since_seq=0,
            after_s=0.05,
            call=lambda: stream_with_failover(
                client=client,
                session_id="slot",
                emit=lambda e: None,
                messages=[{"role": "user", "content": "hi"}],
                base_messages=[{"role": "user", "content": "hi"}],
                static_prefix_chars=0,
                tools=None,
                model="local-model",
                max_output_cap=0,
                goal_id=None,
                sched_created_at=0.0,
                sched_priority=2,
            ),
        ),
        10,
    )
    await bumper

    assert result is None
    assert sem.available == 1, "slot count must return to zero in use"
    assert provider_closed == [True], "the provider stream must be closed"


async def test_a_turn_cancel_reads_the_calls_exception():
    """A call that raised while the turn was being cancelled must not be
    logged as "Task exception was never retrieved"."""
    gate = asyncio.Event()
    inner = {}

    async def _call():
        inner["task"] = asyncio.current_task()
        try:
            await gate.wait()
        except asyncio.CancelledError:
            raise RuntimeError("provider blew up while closing") from None

    session = AgentSession(session_id="x")
    outer = asyncio.create_task(_stream_unless_corrected(session, since_seq=0, after_s=5, call=_call))
    await asyncio.sleep(0.05)
    outer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await outer
    task = inner["task"]
    assert task.done() and not task.cancelled()
    assert task._log_traceback is False, "the exception must have been retrieved"
