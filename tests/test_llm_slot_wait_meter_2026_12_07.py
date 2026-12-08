"""Slot-wait meter and active-time wait (2026-12-07).

wait_for_active() lets a caller put a timeout on model time without counting
the time a call spends queued for a local slot. waiting_seconds() lets the
session layer see how long a session has been queued.
"""

from __future__ import annotations

import asyncio

import pytest

from core.llm.semaphore import (
    LLMSlotWaitTimeout,
    SessionAwareLLMScheduler,
    SlotWaitMeter,
    run_metered,
    wait_for_active,
)


async def _hold(sem, seconds):
    await sem.acquire(session_id="holder", session_created_at=0.0)
    await asyncio.sleep(seconds)
    sem.release()


async def test_meter_accumulates_over_two_queued_acquires():
    sem = SessionAwareLLMScheduler(max_concurrent=1)
    meter = SlotWaitMeter()

    async def body():
        for _ in range(2):
            holder = asyncio.create_task(_hold(sem, 0.05))
            await asyncio.sleep(0)
            await sem.acquire(session_id="s", session_created_at=1.0)
            sem.release()
            await holder

    await run_metered(body(), meter)
    assert meter.total() >= 0.08
    assert not meter.queued


async def test_wait_for_active_ignores_queue_time():
    sem = SessionAwareLLMScheduler(max_concurrent=1)
    holder = asyncio.create_task(_hold(sem, 0.4))
    await asyncio.sleep(0)

    async def call():
        await sem.acquire(session_id="s", session_created_at=1.0)
        try:
            await asyncio.sleep(0.05)
            return "ok"
        finally:
            sem.release()

    # 0.4 s queued, 0.05 s of work, 0.2 s active budget: must succeed.
    assert await wait_for_active(call(), 0.2, max_slot_wait=5, poll=0.02) == "ok"
    await holder


async def test_wait_for_active_times_out_on_active_time():
    async def slow():
        await asyncio.sleep(5)

    with pytest.raises(asyncio.TimeoutError):
        await wait_for_active(slow(), 0.1, max_slot_wait=5, poll=0.02)


async def test_wait_for_active_slot_wait_ceiling():
    sem = SessionAwareLLMScheduler(max_concurrent=1)
    await sem.acquire(session_id="holder", session_created_at=0.0)

    async def call():
        await sem.acquire(session_id="s", session_created_at=1.0)
        sem.release()

    with pytest.raises(LLMSlotWaitTimeout):
        await wait_for_active(call(), 0.1, max_slot_wait=0.2, poll=0.02)
    await asyncio.sleep(0)
    assert sem.waiting_seconds("s") == 0.0
    sem.release()


async def test_waiting_seconds_zero_after_grant_timeout_and_cancel():
    sem = SessionAwareLLMScheduler(max_concurrent=1)
    await sem.acquire(session_id="holder", session_created_at=0.0)

    # grant
    t = asyncio.create_task(sem.acquire(session_id="g", session_created_at=1.0))
    await asyncio.sleep(0.05)
    assert sem.waiting_seconds("g") > 0.0
    sem.release()
    await t
    assert sem.waiting_seconds("g") == 0.0

    # timeout
    with pytest.raises(Exception):
        await sem.acquire(session_id="t", session_created_at=1.0, timeout=0.02)
    assert sem.waiting_seconds("t") == 0.0

    # cancel
    c = asyncio.create_task(sem.acquire(session_id="c", session_created_at=1.0))
    await asyncio.sleep(0.02)
    c.cancel()
    with pytest.raises(asyncio.CancelledError):
        await c
    assert sem.waiting_seconds("c") == 0.0
    assert sem.waiting_seconds("") == 0.0


def test_slot_wait_seconds_is_zero_without_a_queue(monkeypatch):
    from core.llm import client

    class _R:
        _semaphores = {"x": SessionAwareLLMScheduler(max_concurrent=1)}

    monkeypatch.setattr(client, "_get_router", lambda: _R())
    assert client.slot_wait_seconds("nobody") == 0.0
    assert client.slot_wait_seconds("") == 0.0
