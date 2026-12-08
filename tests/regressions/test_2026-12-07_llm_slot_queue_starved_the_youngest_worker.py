"""Regression — 2026-12-07, the LLM slot queue starved the youngest worker.

Waiters were ordered by (session creation time, priority, seq). Five workers
created a few milliseconds apart on three slots: whenever an older worker had
a waiter queued, the youngest never reached the head, and it waited for most
of the run. Priority was secondary to creation time, so a parent beat its own
workers only because it was older.

The queue now picks at grant time by priority first, then the session served
least recently, with aging so background work is not starved.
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


async def test_five_workers_on_three_slots_share_fairly():
    sem = SessionAwareLLMScheduler(max_concurrent=3)
    sids = [f"w{i}" for i in range(5)]
    created = {sid: 1000.0 + i * 0.02 for i, sid in enumerate(sids)}
    grants: list[str] = []
    rounds = 200

    async def worker(sid):
        for _ in range(rounds):
            await sem.acquire(session_id=sid, session_created_at=created[sid], priority=PRIORITY_WORKER)
            grants.append(sid)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            sem.release()

    tasks = [asyncio.create_task(worker(s)) for s in sids]
    # Stop at a point where every worker is still contending.
    while len(grants) < 500:
        await asyncio.sleep(0)
    window = grants[:500]
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)

    counts = {sid: window.count(sid) for sid in sids}
    mean = len(window) / len(sids)
    assert all(abs(c - mean) <= 1 for c in counts.values()), counts
    # Longest gap between two grants of one session, in grants.
    for sid in sids:
        idx = [i for i, g in enumerate(window) if g == sid]
        gaps = [b - a for a, b in zip(idx, idx[1:])]
        assert max(gaps) <= 5, (sid, max(gaps))


async def test_orchestrator_waiter_beats_queued_workers_even_if_younger():
    sem = SessionAwareLLMScheduler(max_concurrent=1)
    await sem.acquire(session_id="holder", session_created_at=0.0, priority=PRIORITY_WORKER)
    order: list[str] = []

    async def want(sid, created, prio):
        await sem.acquire(session_id=sid, session_created_at=created, priority=prio)
        order.append(sid)
        sem.release()

    tasks = [
        asyncio.create_task(want("old-worker", 1.0, PRIORITY_WORKER)),
        asyncio.create_task(want("young-parent", 9.0, PRIORITY_ORCHESTRATOR)),
    ]
    await asyncio.sleep(0.01)
    sem.release()
    await asyncio.gather(*tasks)
    assert order == ["young-parent", "old-worker"]


async def test_background_waiter_is_promoted_after_aging(monkeypatch):
    clock = {"t": 0.0}
    monkeypatch.setattr(semmod, "_now", lambda: clock["t"])
    sem = SessionAwareLLMScheduler(max_concurrent=1)
    await sem.acquire(session_id="holder", session_created_at=0.0, priority=PRIORITY_WORKER)

    bg_done = asyncio.Event()

    async def bg():
        await sem.acquire(session_id="", priority=PRIORITY_BACKGROUND)
        bg_done.set()
        sem.release()

    bg_task = asyncio.create_task(bg())
    await asyncio.sleep(0)

    async def worker(sid):
        while not bg_done.is_set():
            await sem.acquire(session_id=sid, session_created_at=1.0, priority=PRIORITY_WORKER)
            await asyncio.sleep(0)
            sem.release()

    # Steady worker load: before aging the background waiter is never chosen.
    workers = [asyncio.create_task(worker(f"w{i}")) for i in range(2)]
    for _ in range(5):
        await asyncio.sleep(0)
    sem.release()
    for _ in range(50):
        await asyncio.sleep(0)
    assert not bg_done.is_set()

    clock["t"] = semmod._AGING_PROMOTE_S + 1
    for _ in range(50):
        await asyncio.sleep(0)
        if bg_done.is_set():
            break
    assert bg_done.is_set()
    await asyncio.gather(bg_task, *workers)


async def test_never_served_sessions_go_oldest_first():
    sem = SessionAwareLLMScheduler(max_concurrent=1)
    await sem.acquire(session_id="holder", session_created_at=0.0, priority=PRIORITY_WORKER)
    order: list[str] = []

    async def want(sid, created):
        await sem.acquire(session_id=sid, session_created_at=created, priority=PRIORITY_WORKER)
        order.append(sid)
        await asyncio.sleep(0)
        sem.release()

    tasks = [asyncio.create_task(want(s, c)) for s, c in (("c", 3.0), ("a", 1.0), ("b", 2.0))]
    await asyncio.sleep(0.01)
    sem.release()
    await asyncio.gather(*tasks)
    assert order == ["a", "b", "c"]


async def test_purge_forgets_last_served():
    sem = SessionAwareLLMScheduler(max_concurrent=1)
    await sem.acquire(session_id="x", session_created_at=1.0)
    sem.release()
    assert "x" in sem._last_served
    sem.reset_session_budget("x")
    assert "x" in sem._last_served
    sem.purge_session("x")
    assert "x" not in sem._last_served


@pytest.mark.parametrize("n", [semmod._LAST_SERVED_MAX + 10])
async def test_last_served_is_bounded(n):
    sem = SessionAwareLLMScheduler(max_concurrent=1)
    for i in range(n):
        await sem.acquire(session_id=f"s{i}", session_created_at=1.0)
        sem.release()
    assert len(sem._last_served) == semmod._LAST_SERVED_MAX
