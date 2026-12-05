"""A model call stopped mid-stream still leaves one usage row.

Usage arrives at stream end, so a call cancelled by a user interrupt or a
turn cancel used to write nothing, and its spend on a paid model was lost.
"""

from __future__ import annotations

import asyncio

import pytest

from core.llm.stream_ladder import stream_with_failover
from core.llm.types import StreamEvent, StreamEventType, TokenUsage
from db import models as db


class _HangingClient:
    """Yields the scripted events, then blocks until cancelled."""

    def __init__(self, events, hang=True):
        self.events = events
        self.hang = hang
        self.reached_hang = asyncio.Event()

    def has_capacity(self, model=""):
        return True

    def resolve_provider(self, model=""):
        return "ollama"

    def chat_stream(self, messages, **kwargs):
        async def _gen():
            for e in self.events:
                yield e
            if self.hang:
                self.reached_hang.set()
                await asyncio.Event().wait()

        return _gen()


def _kwargs(client, sid):
    return dict(
        client=client,
        session_id=sid,
        emit=lambda e: None,
        messages=[{"role": "user", "content": "write a long story about a lighthouse"}],
        base_messages=[{"role": "user", "content": "write a long story about a lighthouse"}],
        static_prefix_chars=0,
        tools=None,
        model="test/model",
        max_output_cap=0,
        goal_id=None,
        sched_created_at=0.0,
        sched_priority=0,
    )


def _rows(sid):
    with db.connect_sessions() as conn:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT model, prompt_tokens, completion_tokens, total_tokens, failure_reason, source"
                " FROM token_usage WHERE session_id = ?",
                (sid,),
            ).fetchall()
        ]


async def _settled_rows(sid, want=1, timeout=3.0):
    """The row is written off-loop after the cancel; wait for it."""
    deadline = asyncio.get_running_loop().time() + timeout
    rows = _rows(sid)
    while len(rows) < want and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.02)
        rows = _rows(sid)
    return rows


async def _cancel_when_hanging(client, sid, **overrides):
    kwargs = _kwargs(client, sid)
    kwargs.update(overrides)
    task = asyncio.create_task(stream_with_failover(**kwargs))
    await asyncio.wait_for(client.reached_hang.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_cancel_after_output_writes_one_interrupted_row():
    sid = db.create_session(title="interrupted")
    client = _HangingClient(
        [
            StreamEvent(type=StreamEventType.REASONING, reasoning="thinking about the sea " * 5),
            StreamEvent(type=StreamEventType.TOKEN, content="Once upon a time " * 10),
        ]
    )
    await _cancel_when_hanging(client, sid)
    rows = await _settled_rows(sid)
    assert len(rows) == 1
    row = rows[0]
    assert row["failure_reason"] == "interrupted"
    assert row["source"] == "estimate"
    assert row["model"] == "test/model"
    assert row["prompt_tokens"] > 0
    assert row["completion_tokens"] > 0
    assert row["total_tokens"] == row["prompt_tokens"] + row["completion_tokens"]


async def test_cancel_before_any_output_writes_no_row():
    sid = db.create_session(title="interrupted-empty")
    client = _HangingClient([])
    await _cancel_when_hanging(client, sid)
    await asyncio.sleep(0.2)
    assert _rows(sid) == []


async def test_cancel_after_usage_frame_does_not_write_twice():
    sid = db.create_session(title="interrupted-after-usage")
    client = _HangingClient(
        [
            StreamEvent(type=StreamEventType.TOKEN, content="done"),
            StreamEvent(type=StreamEventType.USAGE, usage=TokenUsage(10, 5, 15)),
        ]
    )
    await _cancel_when_hanging(client, sid)
    await asyncio.sleep(0.2)
    rows = _rows(sid)
    assert len(rows) == 1
    assert rows[0]["failure_reason"] is None
    assert rows[0]["total_tokens"] == 15


async def test_db_failure_never_swallows_the_cancel(monkeypatch):
    def boom(**kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr("db.models.add_token_usage", boom)
    sid = db.create_session(title="interrupted-db-down")
    client = _HangingClient([StreamEvent(type=StreamEventType.TOKEN, content="partial")])
    await _cancel_when_hanging(client, sid)


async def test_normal_completion_unchanged():
    sid = db.create_session(title="normal")
    client = _HangingClient(
        [
            StreamEvent(type=StreamEventType.TOKEN, content="hello"),
            StreamEvent(type=StreamEventType.USAGE, usage=TokenUsage(10, 5, 15)),
            StreamEvent(type=StreamEventType.DONE, finish_reason="stop"),
        ],
        hang=False,
    )
    out = await stream_with_failover(**_kwargs(client, sid))
    assert out.error is None and out.content == "hello"
    rows = _rows(sid)
    assert len(rows) == 1
    assert rows[0]["failure_reason"] is None
    assert rows[0]["prompt_tokens"] == 10


async def test_interrupted_row_carries_the_price(monkeypatch):
    seen = {}

    def fake_cost(model, prompt, completion, *rest):
        seen["args"] = (model, prompt, completion)
        return 0.25

    monkeypatch.setattr("core.llm.stream_ladder.estimate_cost", fake_cost)
    sid = db.create_session(title="interrupted-paid")
    client = _HangingClient([StreamEvent(type=StreamEventType.TOKEN, content="partial answer")])
    await _cancel_when_hanging(client, sid)
    await _settled_rows(sid)
    with db.connect_sessions() as conn:
        cost = conn.execute("SELECT cost_estimate FROM token_usage WHERE session_id = ?", (sid,)).fetchone()[0]
    assert cost == 0.25
    assert seen["args"][0] == "test/model" and seen["args"][2] > 0


async def test_a_failover_keeps_its_reason():
    sid = db.create_session(title="interrupted-failover")
    client = _HangingClient([StreamEvent(type=StreamEventType.TOKEN, content="partial")])
    await _cancel_when_hanging(client, sid, tried_fallback=True, failure_reason="provider_stream_error")
    rows = await _settled_rows(sid)
    assert len(rows) == 1
    assert rows[0]["failure_reason"] == "provider_stream_error"


async def test_the_cancel_is_not_held_up_by_the_row(monkeypatch):
    import threading

    gate = threading.Event()

    def slow(**kwargs):
        gate.wait(5)

    monkeypatch.setattr("db.models.add_token_usage", slow)
    sid = db.create_session(title="interrupted-slow-db")
    client = _HangingClient([StreamEvent(type=StreamEventType.TOKEN, content="partial")])
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    await _cancel_when_hanging(client, sid)
    assert loop.time() - t0 < 1.0
    gate.set()
