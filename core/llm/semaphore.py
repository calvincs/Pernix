"""Pernix — Session-aware LLM scheduler with priority queuing."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field

logger = logging.getLogger("pernix.llm.semaphore")

# Scheduling priority levels (lower = served first within a capacity slot)
PRIORITY_ORCHESTRATOR = 0  # session_type "normal" or "cron" — the coordinating agent
PRIORITY_WORKER = 1  # session_type "worker" — sub-agents spawned by orchestrator
PRIORITY_BACKGROUND = 2  # snooze, distill, reflect, scout, compaction — best-effort

# A waiter is compared one priority level higher for every _AGING_PROMOTE_S it
# has been queued. One that has aged past the top level (a background waiter
# after three periods, a worker after two, an orchestrator after one) is
# overdue: overdue waiters are served before everything else, oldest first.
# That bounds every wait to its periods plus the calls already running, so
# sessions that keep the slots saturated cannot starve background work.
_AGING_PROMOTE_S = 300.0
_PRIORITY_OVERDUE = -1
# Bound on the least-recently-served map.
_LAST_SERVED_MAX = 4096


def _now() -> float:
    """Scheduler clock (patched in tests)."""
    return time.monotonic()


class LLMConcurrencyError(Exception):
    """Raised when a slot cannot be acquired within the timeout."""


class LLMSlotWaitTimeout(LLMConcurrencyError):
    """Raised by wait_for_active when a call spent too long queued for a slot."""


class SlotWaitMeter:
    """Accumulates the time a task (and its children) spent queued for a slot.

    Set through the ``_slot_meter`` context variable; acquire() calls begin()
    before it parks on its future and end() on every exit. Thread-safe so a
    tool thread can read it while the event loop updates it. Overlapping
    queued acquires (parallel children) count once.

    A meter may have a `parent`: the parent is queued whenever any of its
    children is, so its total is the wall-clock union of their waits, not
    their sum.
    """

    def __init__(self, parent: "SlotWaitMeter | None" = None) -> None:
        self.waited = 0.0
        self.waiting_since: float | None = None
        self.parent = parent
        self._depth = 0
        self._lock = threading.Lock()

    def begin(self) -> None:
        with self._lock:
            first = self._depth == 0
            if first:
                self.waiting_since = time.monotonic()
            self._depth += 1
        if first and self.parent is not None:
            self.parent.begin()

    def end(self) -> None:
        with self._lock:
            if self._depth <= 0:
                return
            self._depth -= 1
            last = self._depth == 0
            if last and self.waiting_since is not None:
                self.waited += time.monotonic() - self.waiting_since
                self.waiting_since = None
        if last and self.parent is not None:
            self.parent.end()

    @property
    def queued(self) -> bool:
        with self._lock:
            return self.waiting_since is not None

    def total(self, now: float | None = None) -> float:
        with self._lock:
            if self.waiting_since is None:
                return self.waited
            now = time.monotonic() if now is None else now
            return self.waited + max(0.0, now - self.waiting_since)


_slot_meter: contextvars.ContextVar[SlotWaitMeter | None] = contextvars.ContextVar("pernix_slot_meter", default=None)


async def run_metered(coro, meter: SlotWaitMeter):
    """Await `coro` with `meter` as the slot-wait meter of this task."""
    _slot_meter.set(meter)
    return await coro


async def wait_for_active(coro, timeout: float, *, max_slot_wait: float, poll: float = 1.0):
    """Like asyncio.wait_for, but the clock counts only time not spent queued.

    The coroutine runs in its own task with a fresh SlotWaitMeter. Raises
    asyncio.TimeoutError once active time (elapsed minus slot wait) reaches
    `timeout`, and LLMSlotWaitTimeout once the slot wait reaches
    `max_slot_wait`. The task is cancelled on either.
    """
    meter = SlotWaitMeter()
    task = asyncio.ensure_future(run_metered(coro, meter))
    start = time.monotonic()
    try:
        while True:
            now = time.monotonic()
            waited = meter.total(now)
            active = (now - start) - waited
            if waited >= max_slot_wait:
                raise LLMSlotWaitTimeout(f"Gave up after {waited:.0f}s waiting for an LLM slot")
            if active >= timeout:
                raise asyncio.TimeoutError()
            step = min(poll, max(0.01, timeout - active), max(0.01, max_slot_wait - waited))
            done, _ = await asyncio.wait({task}, timeout=step)
            if done:
                return task.result()
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001 — the cancel is ours
                pass


@dataclass
class _WaitItem:
    session_created_at: float
    priority: int  # 0 < 1 < 2
    seq: int  # insertion order
    session_id: str = field(compare=False)
    future: "asyncio.Future[None]" = field(compare=False)
    enqueued_at: float = field(default=0.0, compare=False)


class SessionAwareLLMScheduler:
    """Per-provider concurrency control: priority first, then round-robin.

    Scheduling rules, applied at grant time to the live waiters:
    - Priority first, across all sessions: orchestrator (0) beats workers (1)
      which beat background tasks (2). A waiter is compared one level higher
      for every _AGING_PROMOTE_S it has queued; once it has aged past the top
      level it is overdue and is served next, oldest overdue waiter first.
    - Within a priority level: the session served least recently goes first,
      so equal sessions take turns. Sessions never served go first, oldest
      session first; then insertion order.
      (Until 2026-12-07 the order was session creation time first, which let
      older sessions starve the youngest worker for as long as they kept a
      waiter queued.)
    - No session clock: a queued acquire waits until it is served, cancelled,
      or its caller's own `timeout` fires. None means no limit.
    """

    def __init__(self, max_concurrent: int):
        self._capacity = max_concurrent
        self._available = max_concurrent
        self._waiters: list[_WaitItem] = []
        # session_id → monotonic time of its last grant (least recently served first)
        self._last_served: OrderedDict[str, float] = OrderedDict()
        self._seq = 0
        self._waiting = 0

    async def acquire(
        self,
        session_id: str = "",
        session_created_at: float = float("inf"),
        priority: int = PRIORITY_BACKGROUND,
        timeout: float | None = None,
    ) -> None:
        """Acquire one slot.

        Blocks until a slot is available or the per-acquire timeout fires.

        Args:
            session_id: Identifies the requesting session for round-robin
                ordering. Empty string = background caller.
            session_created_at: Unix timestamp of session creation; orders
                sessions that have never been served (oldest first).
            priority: PRIORITY_ORCHESTRATOR (0), PRIORITY_WORKER (1), or
                PRIORITY_BACKGROUND (2).
            timeout: Per-acquire wait cap in seconds. None means no limit.
        """

        # Fast path: slot is free right now.
        if self._available > 0:
            self._available -= 1
            self._mark_served(session_id)
            return

        # No slot available — queue a Future; release() will resolve it.
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()
        item = _WaitItem(
            session_created_at=session_created_at,
            priority=priority,
            seq=self._seq,
            session_id=session_id,
            future=fut,
            enqueued_at=_now(),
        )
        self._seq += 1
        self._waiters.append(item)
        self._waiting += 1

        meter = _slot_meter.get()
        if meter is not None:
            meter.begin()
        try:
            await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            if meter is not None:
                meter.end()
            self._waiting -= 1
            # If release() resolved our future between the timeout and now,
            # the slot was granted to us — pass it straight to the next waiter.
            if not fut.cancelled() and fut.done():
                self._wake_next_or_free()
            # Our own item is still queued, dead. Reap here too: without
            # a release() to drive _wake_next_or_free, a run of timeouts
            # against a saturated provider would never prune.
            self._drop_dead_waiters()
            raise LLMConcurrencyError(
                f"Timed out after {timeout:.0f}s waiting for LLM slot "
                f"({self._waiting} still waiting, "
                f"{self.available}/{self._capacity} free)"
            )
        except asyncio.CancelledError:
            if meter is not None:
                meter.end()
            self._waiting -= 1
            if not fut.done():
                fut.cancel()
            elif not fut.cancelled():
                # Slot was granted just before cancellation — pass it on.
                self._wake_next_or_free()
            self._drop_dead_waiters()
            raise
        else:
            if meter is not None:
                meter.end()
            self._waiting -= 1

    def release(self) -> None:
        """Release a held slot; grant it to the highest-priority queued waiter."""
        self._wake_next_or_free()

    def _mark_served(self, session_id: str) -> None:
        if not session_id:
            return
        self._last_served[session_id] = _now()
        self._last_served.move_to_end(session_id)
        while len(self._last_served) > _LAST_SERVED_MAX:
            self._last_served.popitem(last=False)

    def _rank(self, item: _WaitItem, now: float) -> tuple:
        steps = int(max(0.0, now - item.enqueued_at) // _AGING_PROMOTE_S)
        if steps > item.priority:
            # Overdue: first come, first served, ahead of every other waiter.
            return (_PRIORITY_OVERDUE, item.enqueued_at, 0.0, item.seq)
        prio = max(PRIORITY_ORCHESTRATOR, item.priority - steps)
        return (prio, self._last_served.get(item.session_id, 0.0), item.session_created_at, item.seq)

    def _wake_next_or_free(self) -> None:
        """Grant the slot to the best live waiter, or free it."""
        # Futures already done were cancelled by a timeout or CancelledError.
        self._waiters = [w for w in self._waiters if not w.future.done()]
        if self._waiters:
            now = _now()
            best = min(self._waiters, key=lambda w: self._rank(w, now))
            self._waiters.remove(best)
            best.future.set_result(None)
            self._mark_served(best.session_id)
            return
        self._available += 1

    def _drop_dead_waiters(self) -> None:
        """Clear the queue when nothing is actually waiting on it.

        acquire() decrements _waiting on every exit path, so _waiting == 0
        means every remaining queued entry belongs to a caller that timed out
        or was cancelled. _wake_next_or_free already skips those, so this is
        not a correctness fix — but without it, repeated cancels against a
        saturated provider grow the queue without bound.
        """
        if self._waiting == 0 and self._waiters:
            dropped = len(self._waiters)
            self._waiters.clear()
            logger.debug("Dropped %d dead waiter(s) from the scheduler queue", dropped)

    def waiting_seconds(self, session_id: str) -> float:
        """Age of the oldest live queued acquire of `session_id`, or 0.0."""
        if not session_id:
            return 0.0
        oldest = None
        for item in self._waiters:
            if item.session_id == session_id and not item.future.done():
                if oldest is None or item.enqueued_at < oldest:
                    oldest = item.enqueued_at
        return 0.0 if oldest is None else max(0.0, time.monotonic() - oldest)

    def purge_session(self, session_id: str) -> None:
        """Forget a session's fairness record once it is fully reaped."""
        self._last_served.pop(session_id, None)

    @property
    def available(self) -> int:
        return self._available

    @property
    def waiting(self) -> int:
        return self._waiting

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def stats(self) -> dict:
        return {
            "available": self.available,
            "waiting": self._waiting,
            "capacity": self._capacity,
        }
