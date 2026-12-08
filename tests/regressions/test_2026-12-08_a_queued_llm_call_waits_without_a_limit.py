"""A call queued for an LLM slot waits until it is served.

The scheduler's default wait cap was the session clock: an acquire without
its own timeout waited at most llm_session_timeout seconds (1800 s in the
class default) before failing with a slot-wait timeout. With the clock gone,
acquire(timeout=None) means no limit, so a long turn behind three busy
sessions keeps its place in the queue however long the wait. A caller that
wants a cap still passes its own timeout, and cancelling the waiter (Stop)
still works at once.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from core.llm import semaphore
from core.llm.semaphore import LLMConcurrencyError, SessionAwareLLMScheduler

TWO_HOURS = 2 * 3600.0


@pytest.fixture
def clock(monkeypatch):
    """Every clock the scheduler or the loop reads, jumpable by hand."""
    offset = [0.0]
    real_mono = time.monotonic
    monkeypatch.setattr(semaphore.time, "monotonic", lambda: real_mono() + offset[0])

    def jump(seconds: float) -> None:
        offset[0] += seconds

    return offset, jump


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


async def test_a_two_hour_queued_acquire_does_not_time_out(clock, monkeypatch):
    offset, jump = clock
    loop = asyncio.get_running_loop()
    real_time = loop.time
    monkeypatch.setattr(loop, "time", lambda: real_time() + offset[0])

    sem = SessionAwareLLMScheduler(max_concurrent=1)
    await sem.acquire(session_id="holder")
    waiter = asyncio.create_task(sem.acquire(session_id="long-turn", session_created_at=1.0))
    await _settle()
    assert sem.waiting == 1

    jump(TWO_HOURS)
    await asyncio.sleep(0.05)  # let any timer that would have fired run
    await _settle()
    assert not waiter.done(), "a queued acquire with no timeout must not expire"
    assert sem.waiting_seconds("long-turn") >= TWO_HOURS

    sem.release()
    await asyncio.wait_for(waiter, timeout=5)
    assert waiter.exception() is None
    sem.release()


async def test_the_default_timeout_is_none():
    import inspect

    assert inspect.signature(SessionAwareLLMScheduler.acquire).parameters["timeout"].default is None


async def test_a_callers_own_timeout_still_applies():
    sem = SessionAwareLLMScheduler(max_concurrent=1)
    await sem.acquire(session_id="holder")
    with pytest.raises(LLMConcurrencyError):
        await sem.acquire(session_id="capped", timeout=0.05)
    assert sem.waiting == 0
    sem.release()


async def test_stop_still_cancels_a_queued_acquire_at_once():
    sem = SessionAwareLLMScheduler(max_concurrent=1)
    await sem.acquire(session_id="holder")
    waiter = asyncio.create_task(sem.acquire(session_id="stopped"))
    await _settle()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert sem.waiting == 0
    sem.release()
    assert sem.available == 1


def test_the_router_builds_schedulers_without_a_wait_cap():
    from core.llm.router import ProviderRouter

    router = ProviderRouter()
    for sem in (router._ollama_semaphore, router._openrouter_semaphore, router._openai_semaphore):
        assert not hasattr(sem, "_session_timeout")
