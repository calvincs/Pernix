"""Regression — 2026-12-07, busy orchestrators starved background LLM calls.

Aging promoted a queued waiter by one priority level, once. A background
waiter (distill, a scout without a session, a snooze activity) therefore
never ranked above a worker, and orchestrator sessions that kept every slot
taken with a fresh waiter always queued could hold it back until its acquire
timed out.

Aging now continues: one level per period. A waiter that has aged past the
top level is overdue and is served next, oldest first, so the wait is
bounded by (priority + 1) periods plus the calls already running.
"""

from __future__ import annotations

import asyncio

import pytest

from core.llm import semaphore as semmod
from core.llm.semaphore import (
    PRIORITY_BACKGROUND,
    PRIORITY_ORCHESTRATOR,
    PRIORITY_WORKER,
    SessionAwareLLMScheduler,
)

PERIOD = semmod._AGING_PROMOTE_S


@pytest.fixture
def clock(monkeypatch):
    now = {"t": 10_000.0}
    monkeypatch.setattr(semmod, "_now", lambda: now["t"])
    return now


async def _saturate(sem, clock, order, *, until: float, step: float = 30.0):
    """Orchestrators keep the single slot busy and always have a waiter queued."""

    async def orch(sid):
        while clock["t"] < until:
            await sem.acquire(session_id=sid, session_created_at=1.0, priority=PRIORITY_ORCHESTRATOR)
            order.append(sid)
            await asyncio.sleep(0)
            clock["t"] += step
            sem.release()
            await asyncio.sleep(0)

    return [asyncio.create_task(orch(f"orch{i}")) for i in range(3)]


async def test_a_background_waiter_wins_a_slot_within_three_periods(clock):
    sem = SessionAwareLLMScheduler(max_concurrent=1)
    order: list[str] = []
    start = clock["t"]
    await sem.acquire(session_id="holder", session_created_at=0.0, priority=PRIORITY_ORCHESTRATOR)
    tasks = await _saturate(sem, clock, order, until=start + 20 * PERIOD)
    granted_at: list[float] = []

    async def background():
        # A session id that was served a moment ago: round-robin alone
        # would not put it first even at the top level.
        sem._mark_served("bg")
        await sem.acquire(session_id="bg", session_created_at=9.0, priority=PRIORITY_BACKGROUND)
        granted_at.append(clock["t"])
        sem.release()

    bg = asyncio.create_task(background())
    await asyncio.sleep(0)
    sem.release()
    await asyncio.wait_for(bg, timeout=5)
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)

    waited = granted_at[0] - start
    # At two periods it ranks with the orchestrators and takes its turn among
    # them; at three it is overdue and goes first whatever they did.
    assert 2 * PERIOD <= waited <= 3 * PERIOD + 60, waited
    assert len(order) > 10, "the orchestrators were served the whole time before that"


async def test_overdue_waiters_are_served_oldest_first(clock):
    sem = SessionAwareLLMScheduler(max_concurrent=1)
    await sem.acquire(session_id="holder", session_created_at=0.0, priority=PRIORITY_ORCHESTRATOR)
    order: list[str] = []

    async def want(sid, prio):
        await sem.acquire(session_id=sid, session_created_at=1.0, priority=prio)
        order.append(sid)
        sem.release()

    first = asyncio.create_task(want("bg-first", PRIORITY_BACKGROUND))
    await asyncio.sleep(0)
    clock["t"] += 10
    second = asyncio.create_task(want("bg-second", PRIORITY_BACKGROUND))
    await asyncio.sleep(0)
    clock["t"] += 3 * PERIOD + 20  # both overdue
    fresh = asyncio.create_task(want("fresh-parent", PRIORITY_ORCHESTRATOR))
    await asyncio.sleep(0)
    sem.release()
    await asyncio.gather(first, second, fresh)
    assert order == ["bg-first", "bg-second", "fresh-parent"]


async def test_aging_is_one_level_per_period(clock):
    sem = SessionAwareLLMScheduler(max_concurrent=1)
    await sem.acquire(session_id="holder", session_created_at=0.0, priority=PRIORITY_ORCHESTRATOR)
    order: list[str] = []

    async def want(sid, prio):
        await sem.acquire(session_id=sid, session_created_at=1.0, priority=prio)
        order.append(sid)
        sem.release()

    bg = asyncio.create_task(want("bg", PRIORITY_BACKGROUND))
    await asyncio.sleep(0)
    clock["t"] += PERIOD + 1  # bg now ranks as a worker, not above one
    sem._mark_served("bg")
    worker = asyncio.create_task(want("worker", PRIORITY_WORKER))
    parent = asyncio.create_task(want("parent", PRIORITY_ORCHESTRATOR))
    await asyncio.sleep(0)
    sem.release()
    await asyncio.gather(bg, worker, parent)
    # The parent still wins; the never-served worker beats the just-served bg.
    assert order == ["parent", "worker", "bg"]
