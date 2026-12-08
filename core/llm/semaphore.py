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


class LLMSessionTimeoutError(LLMConcurrencyError):
    """Raised when a session exceeds its maximum allowed LLM runtime."""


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
    - Session timeout: once a session has held its first slot, new acquire()
      calls from that session are rejected after llm_session_timeout seconds,
      preventing any single session from monopolising resources indefinitely.
    """

    def __init__(self, max_concurrent: int, session_timeout: float = 1800.0):
        self._capacity = max_concurrent
        self._available = max_concurrent
        self._session_timeout = session_timeout
        self._waiters: list[_WaitItem] = []
        # session_id → monotonic time of its last grant (least recently served first)
        self._last_served: OrderedDict[str, float] = OrderedDict()
        self._seq = 0
        self._waiting = 0
        # session_id → monotonic timestamp when session first acquired a slot
        self._session_first_active: dict[str, float] = {}
        # session_id → effective timeout (set by extend_session_budget when the
        # session takes on a long-running orchestrator role; the wall-clock
        # cap conflates "active LLM work" with "blocked waiting on workers",
        # which is wrong for a long orchestration). Absent → use the base timeout.
        self._session_timeout_override: dict[str, float] = {}

    def _effective_timeout(self, session_id: str) -> float:
        return self._session_timeout_override.get(session_id, self._session_timeout)

    async def acquire(
        self,
        session_id: str = "",
        session_created_at: float = float("inf"),
        priority: int = PRIORITY_BACKGROUND,
        timeout: float | None = None,
    ) -> None:
        """Acquire one slot.

        Blocks until a slot is available, the per-acquire timeout fires, or
        the session's total LLM time limit is exceeded.

        Args:
            session_id: Identifies the requesting session for timeout tracking
                and round-robin ordering. Empty string = background caller
                (no timeout).
            session_created_at: Unix timestamp of session creation; orders
                sessions that have never been served (oldest first).
            priority: PRIORITY_ORCHESTRATOR (0), PRIORITY_WORKER (1), or
                PRIORITY_BACKGROUND (2).
            timeout: Per-acquire wait cap. Defaults to session_timeout.
        """
        effective_timeout = timeout if timeout is not None else self._session_timeout
        now = time.monotonic()

        # Session-level timeout: reject new requests once runtime limit is hit.
        if session_id:
            first = self._session_first_active.get(session_id)
            cap = self._effective_timeout(session_id)
            if first is not None and (now - first) > cap:
                raise LLMSessionTimeoutError(
                    f"Session {session_id[:12]} has exceeded the " f"{cap:.0f}s LLM time limit"
                )

        # Fast path: slot is free right now.
        if self._available > 0:
            self._available -= 1
            self._mark_served(session_id)
            if session_id and session_id not in self._session_first_active:
                self._session_first_active[session_id] = now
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
            await asyncio.wait_for(fut, timeout=effective_timeout)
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
                f"Timed out after {effective_timeout:.0f}s waiting for LLM slot "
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
            if session_id and session_id not in self._session_first_active:
                self._session_first_active[session_id] = time.monotonic()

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
        """Remove a session from timeout tracking once it is fully reaped."""
        self._session_first_active.pop(session_id, None)
        self._session_timeout_override.pop(session_id, None)
        self._last_served.pop(session_id, None)

    def reset_session_budget(self, session_id: str) -> None:
        """Reset wall-clock budget tracking for a fresh user turn.

        The session-time budget is a wall-clock cap (default 1800s) measured
        from the session's FIRST LLM acquire and never reset after that.
        For interactive chat that's wrong: after 30 minutes of conversation
        the session locks itself out forever ("LLM time budget exhausted —
        turn aborted before scout") even if the user was idle most of that
        time and the model only ran for 2 minutes total. The cap should be
        a per-turn safety net, not a per-session lifetime cap.

        Called by SessionManager.prompt() at the start of a new user turn.
        Clears both _session_first_active (so the next acquire restarts
        the clock) and any extend_session_budget override (so the next turn
        starts at the base llm_session_timeout — orchestrations that need
        more headroom re-extend when they begin waiting on workers).

        Idempotent and cheap. session_id == "" is a no-op.
        """
        if not session_id:
            return
        self._session_first_active.pop(session_id, None)
        self._session_timeout_override.pop(session_id, None)

    def session_seconds_remaining(self, session_id: str) -> float:
        """Return seconds remaining in the session's LLM time budget.

        Returns float('inf') if the session has not yet acquired its first
        slot (so no budget has been started). Returns 0.0 if the budget is
        already exhausted. Honours any extension installed via
        extend_session_budget — orchestrators get more rope so the
        reflect-retry guard doesn't block legitimate long-runs. Used by hooks
        to refuse a retry that has no chance of completing — without this,
        reflect-retry can fire scout (which burns its own 180s timeout) only
        to discover the budget was gone all along, wasting wall-clock time
        and producing a confusing 15ms agent-error after a 220s scout pause.
        """
        first = self._session_first_active.get(session_id)
        if first is None:
            return float("inf")
        elapsed = time.monotonic() - first
        remaining = self._effective_timeout(session_id) - elapsed
        return max(0.0, remaining)

    def extend_session_budget(self, session_id: str, additional_seconds: float) -> float:
        """Grow a session's LLM budget by `additional_seconds` on top of base.

        Used when a session takes on an orchestrator role whose wall-clock is
        dominated by waiting on subordinate sessions, not by its own LLM work
        (e.g. await_workers blocking on workers). The base session_timeout is
        a wall-clock guard against any single session monopolising resources;
        for an orchestrator, that mental model is wrong because the workers
        are already independently capped. We grow the cap proportionally to
        the orchestration's natural shape so reconciliation rounds and post-flow
        reflect have budget left.

        Semantics:
        - Idempotent: calling with a smaller extension is a no-op (we never
          shrink — once granted, the budget stays granted for the session).
        - Persists for the session's lifetime; cleared by purge_session.
        - additional_seconds < 0 is clamped to 0 (no-op).
        - session_id == "" is a no-op (background callers have no budget).

        Returns the new effective timeout (for diagnostics / logging).
        """
        if not session_id:
            return self._session_timeout
        proposed = self._session_timeout + max(0.0, additional_seconds)
        existing = self._session_timeout_override.get(session_id, self._session_timeout)
        if proposed > existing:
            self._session_timeout_override[session_id] = proposed
        return self._effective_timeout(session_id)

    def ensure_session_budget(self, session_id: str, min_remaining_seconds: float) -> float:
        """Grow the session's cap so at least `min_remaining_seconds` remain.

        extend_session_budget grants headroom relative to the BASE timeout
        (effective = base + additional), so back-to-back long-running tool
        calls in one turn compose wrongly: the second call's identical
        extension is a no-op even though the first consumed most of the
        window, and the run dies on LLMSessionTimeoutError mid-flight
        (RLM stress-test session a45fa830cef9 lost three runs this way).
        This variant is relative to the clock: it measures elapsed time and
        raises the cap just enough that `session_seconds_remaining` comes
        back >= min_remaining_seconds.

        Same guarantees as extend: never shrinks a granted cap, cleared by
        purge/reset, session_id == "" is a no-op. A session that has not
        acquired yet (clock not started) counts elapsed as 0 — the first
        acquire then starts a window of at least min_remaining_seconds.
        Returns the new effective timeout.
        """
        if not session_id:
            return self._session_timeout
        first = self._session_first_active.get(session_id)
        elapsed = 0.0 if first is None else time.monotonic() - first
        needed = elapsed + max(0.0, min_remaining_seconds)
        existing = self._session_timeout_override.get(session_id, self._session_timeout)
        if needed > existing:
            self._session_timeout_override[session_id] = needed
        return self._effective_timeout(session_id)

    def renew_phase_budget(
        self,
        session_id: str,
        window_seconds: float,
        ceiling_seconds: float = 0.0,
    ) -> float:
        """Open a fresh bounded phase window; return the headroom it leaves.

        A renewable task runs as a sequence of phases — a goal continuation, a
        renewed round window — and each phase needs a window measured from
        NOW, not from the session's first acquire. extend_session_budget is
        base-relative and therefore idempotent for a fixed argument, which is
        right for an orchestrator's total cap and wrong here: three
        consecutive goal continuations asking for one base timeout each were
        granted [1799s, 0s, 0s], and a single prior spawn_worker had already
        installed a bigger cap, so even the FIRST of them added nothing.

        ensure_session_budget alone would fix that and open a different hole:
        a self-triggered phase that can top itself up without limit is an
        unbounded spend. `ceiling_seconds` is the hard cumulative wall-clock
        this session may ever occupy — computed by the caller from the
        allowance the user actually authorized (see phase_budget_ceiling).
        Once the cap reaches it, further renewals grant nothing and the phase
        dies on its own acquire, typed as a time-budget exhaustion.

        0/unlimited semantics survive untouched: an unlimited session's base
        timeout is inf, no finite `needed` ever exceeds it, and the cap is
        never lowered. Elapsed time is monotonic. Returns the seconds now
        remaining, which is the number worth asserting on — an extension that
        grants no headroom is the bug this exists to make visible.
        """
        if not session_id:
            return self._session_timeout
        first = self._session_first_active.get(session_id)
        elapsed = 0.0 if first is None else time.monotonic() - first
        needed = elapsed + max(0.0, window_seconds)
        if ceiling_seconds and ceiling_seconds > 0:
            needed = min(needed, ceiling_seconds)
        existing = self._session_timeout_override.get(session_id, self._session_timeout)
        if needed > existing:
            self._session_timeout_override[session_id] = needed
        return max(0.0, self._effective_timeout(session_id) - elapsed)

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
