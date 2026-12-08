"""Pernix — LLM client facade (public API for application code)."""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import AsyncGenerator

from config import settings
from core.llm.budget import derive_max_output
from core.llm.router import ProviderRouter, auto_backup_enabled
from core.llm.semaphore import PRIORITY_BACKGROUND, PRIORITY_ORCHESTRATOR, PRIORITY_WORKER, LLMConcurrencyError
from core.llm.types import ChatResponse, HealthStatus, ModelInfo, StreamEvent

logger = logging.getLogger("pernix.llm.client")

# Module-level singletons
_router: ProviderRouter | None = None


def _get_router() -> ProviderRouter:
    global _router
    if _router is None:
        _router = ProviderRouter()
    return _router


async def reset_router() -> None:
    """Close and discard the cached router so the next request rebuilds it.

    Called after settings changes to llm_base_url or openrouter_base_url so
    providers pick up the new URL without requiring a server restart.
    """
    global _router, _client
    if _router is not None:
        try:
            await _router.close()
        except Exception:
            pass
        _router = None
    _client = None


def _get_semaphore_stats() -> dict:
    """Get combined semaphore stats from the router (for diagnostics)."""
    return _get_router().semaphore_stats


def _all_semaphores(router) -> list:
    """Every scheduler on the router — provider-map first, legacy attrs for
    stubbed/partial routers (tests, failed resets)."""
    sems = getattr(router, "_semaphores", None)
    if sems:
        return list(sems.values())
    return [
        s
        for s in (getattr(router, "_ollama_semaphore", None), getattr(router, "_openrouter_semaphore", None))
        if s is not None
    ]


def session_seconds_remaining(session_id: str) -> float:
    """Minimum remaining session-time budget across providers.

    A session may have acquired slots from both Ollama and OpenRouter
    schedulers (e.g. a model failover mid-turn). The constraining budget is
    whichever scheduler started counting earliest — that's the one that will
    fire LLMSessionTimeoutError first. Returns float('inf') if neither has
    started counting yet.
    """
    router = _get_router()
    remaining = [s.session_seconds_remaining(session_id) for s in _all_semaphores(router)]
    return min(remaining) if remaining else float("inf")


def extend_session_budget(session_id: str, additional_seconds: float) -> float:
    """Grant a session more LLM budget across both providers.

    Applied to both Ollama and OpenRouter schedulers because a session that
    starts on one provider may failover to the other mid-turn. Returns the
    new effective Ollama timeout (the typical primary) for diagnostics —
    both schedulers receive the same extension.

    Base-relative and therefore idempotent for a fixed argument: this is the
    right primitive for a TOTAL cap that scales with the shape of the work
    (spawn_worker asking for (workers+1) base timeouts, resume_worker asking
    for two), and the wrong one for a fresh window measured from now. The
    renewable-phase callers — goal continuation, round-budget renewal — use
    renew_phase_budget instead; asking here for one base timeout after every
    exhausted turn granted [1799s, 0s, 0s] across three cycles.
    """
    router = _get_router()
    ollama_sem = getattr(router, "_ollama_semaphore", None)
    result = 0.0
    for sem in _all_semaphores(router):
        val = sem.extend_session_budget(session_id, additional_seconds)
        if sem is ollama_sem or result == 0.0:
            result = val
    return result


def ensure_session_budget(session_id: str, min_remaining_seconds: float) -> float:
    """Ensure at least `min_remaining_seconds` of LLM budget remain, per provider.

    Unlike extend_session_budget (headroom relative to the base timeout —
    a no-op when re-granted within one turn), this measures each scheduler's
    elapsed clock and tops the cap up so the caller's full window is left.
    Use it before starting a long-running LLM-billed job (rlm_process) that
    may run back-to-back with earlier jobs in the same turn. Each scheduler
    computes its own deficit because each tracks its own first-acquire clock.
    Returns the new effective Ollama timeout for diagnostics.
    """
    router = _get_router()
    ollama_sem = getattr(router, "_ollama_semaphore", None)
    result = 0.0
    for sem in _all_semaphores(router):
        val = sem.ensure_session_budget(session_id, min_remaining_seconds)
        if sem is ollama_sem or result == 0.0:
            result = val
    return result


# The absolute wall-clock a single session may ever occupy, whatever it
# renews. Same 24h clamp spawn_worker already applies to its own extension —
# past a day, a session that still cannot finish is a task-shape problem, and
# a renewal loop that ran unbounded would be indistinguishable from one.
MAX_SESSION_WALL_CLOCK_S = 24 * 3600.0


def phase_budget_ceiling(base_seconds: float, phases_authorized: int, worker_count: int = 0) -> float:
    """The hard cumulative budget a renewable task is allowed to reach.

    One base window for the phase running now, one for each renewal the user
    authorized (a goal's continuation_budget, a turn's round_cap_auto_continue),
    and one for each worker whose runtime the parent has to sit through — the
    same accounting spawn_worker uses, because the parent's wall-clock is
    dominated by children it is waiting on rather than by its own inference.

    An active goal is not unlimited consent: this is the number that says so.
    Returns inf for an unlimited (0) configured timeout so that setting keeps
    meaning what it says.
    """
    if not base_seconds or base_seconds <= 0 or base_seconds == float("inf"):
        return float("inf")
    units = 1 + max(0, int(phases_authorized)) + max(0, int(worker_count))
    return min(units * base_seconds, MAX_SESSION_WALL_CLOCK_S)


def renew_phase_budget(session_id: str, window_seconds: float, ceiling_seconds: float = 0.0) -> float:
    """Open a fresh phase window on every provider; return the headroom left.

    Clock-relative (see SessionAwareLLMScheduler.renew_phase_budget) and
    bounded by `ceiling_seconds`, so repeated renewals cannot become an
    unlimited spending bypass. Returns the MINIMUM remaining headroom across
    schedulers — the constraining one is whichever started counting first,
    and it is the one that will raise LLMSessionTimeoutError.
    """
    router = _get_router()
    granted = [sem.renew_phase_budget(session_id, window_seconds, ceiling_seconds) for sem in _all_semaphores(router)]
    return min(granted) if granted else float("inf")


def slot_wait_seconds(session_id: str) -> float:
    """Seconds the session's oldest queued LLM acquire has waited, or 0.0.

    The maximum over every provider scheduler. 0.0 when the session has no
    queued acquire (it holds a slot, or makes no call).
    """
    if not session_id:
        return 0.0
    try:
        sems = _all_semaphores(_get_router())
    except Exception:
        return 0.0
    waits = [sem.waiting_seconds(session_id) for sem in sems if hasattr(sem, "waiting_seconds")]
    return max(waits) if waits else 0.0


def reset_session_budget(session_id: str) -> None:
    """Reset a session's wall-clock LLM budget tracking on every provider.

    Called by SessionManager.prompt() at the start of a new user turn so
    each turn gets a fresh llm_session_timeout window. Without this, the
    cap accumulates from the session's first ever acquire and locks the
    session out after the wall-clock total exceeds the cap — even if most
    of that time was the user thinking, not the model running.
    """
    router = _get_router()
    for sem in _all_semaphores(router):
        sem.reset_session_budget(session_id)


def sched_identity(session_id: str) -> tuple[float, int]:
    """Scheduling identity for in-band calls made on behalf of a live session.

    Compaction and reflect block the turn that awaits them, so they must queue
    with the session's own priority and identity. Acquiring with the
    defaults (created_at=inf, PRIORITY_BACKGROUND) ranks them behind every
    worker in the fair queue — a priority inversion in the hot path.
    """
    created_at = float("inf")
    priority = PRIORITY_BACKGROUND
    try:
        from db import models as db

        row = db.get_session(session_id) or {}
        from datetime import datetime as _dt

        created_at = _dt.fromisoformat(row.get("created_at", "").replace("Z", "+00:00")).timestamp()
        stype = row.get("session_type", "")
        if stype == "worker":
            priority = PRIORITY_WORKER
        elif stype in ("normal", "cron"):
            priority = PRIORITY_ORCHESTRATOR
    except Exception:
        pass
    return created_at, priority


async def chat_with_backup(client: "LLMClient", *, model: str, **kwargs) -> "ChatResponse":
    """One-shot chat with Backup-role failover (three-role scheme).

    Tries `model`; on failure retries once on settings.fallback_model when
    settings.auto_backup_failover is on and the Backup is set and different.
    With the setting off the first error is raised as it is. This gives every one-shot call site (compaction,
    reflect, titles, eval, distill) the same resilience the streaming agent
    loop already has — Backup is used whenever Primary or Background fail.
    """
    try:
        return await client.chat(model=model, **kwargs)
    except Exception as first_err:
        # A slot-wait timeout (or a spent session budget) means the model
        # never ran: it is not a model failure, and retrying on Backup would
        # be the harness switching models on its own.
        if isinstance(first_err, LLMConcurrencyError):
            raise
        # Automatic failover is the user's switch (auto_backup_failover).
        if not auto_backup_enabled():
            raise
        backup = settings.fallback_model
        if not backup or backup == model:
            raise
        # The router falls back on its own for one-shot calls, and when that
        # attempt is the one that failed, the exception arriving here already
        # IS the backup's. Retrying it would pay for the same failure twice
        # and double the latency of a turn that is already going badly.
        if getattr(first_err, "_pernix_backup_attempted", False):
            logger.warning("chat failed on %s and on backup %s (%s); not retrying the backup", model, backup, first_err)
            raise
        logger.warning("chat failed on %s (%s); retrying once on backup %s", model, first_err, backup)
        return await client.chat(model=backup, **kwargs)


# Usage-row source for a one-shot call, from the first calling module outside
# core.llm. One table here instead of a tag at twenty call sites.
_SOURCE_BY_MODULE = (
    ("core.scout", "scout"),
    ("core.reflect", "reflect"),
    ("core.memory.distill", "distill"),
    ("core.context.compaction", "compaction"),
    ("core.extensions.rlm", "rlm"),
    ("core.extensions.model_mgmt", "call_model"),
    ("sessions.hooks", "title"),
)


def _caller_source(depth: int = 2) -> str:
    """The usage source of the code that called LLMClient.chat."""
    try:
        frame = sys._getframe(depth)
    except ValueError:
        return "oneshot"
    while frame is not None:
        name = frame.f_globals.get("__name__", "") or ""
        if not name.startswith("core.llm"):
            for prefix, source in _SOURCE_BY_MODULE:
                if name == prefix or name.startswith(prefix + "."):
                    return source
            return "oneshot"
        frame = frame.f_back
    return "oneshot"


async def _record_usage(response: ChatResponse, requested: str, session_id: str, source: str) -> None:
    """Book one non-streaming call to token_usage. Never fails the call.

    Without a session id, work done inside an incognito turn books to that
    session's root, so the row is purged with it; other work books to no
    session (NULL).
    """
    try:
        usage = getattr(response, "usage", None)
        prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
        completion = int(getattr(usage, "completion_tokens", 0) or 0)
        if usage is None or (prompt <= 0 and completion <= 0):
            return
        from core import incognito
        from core.llm.pricing import estimate
        from db import models as db

        sid = session_id or incognito.active_root() or None
        cache_read = int(getattr(usage, "cache_read_tokens", 0) or 0)
        cache_write = int(getattr(usage, "cache_write_tokens", 0) or 0)
        served = getattr(response, "model", "") or requested
        await asyncio.to_thread(
            db.add_token_usage,
            session_id=sid,
            model=served,
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=int(getattr(usage, "total_tokens", 0) or 0) or prompt + completion,
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
            cost_estimate=estimate(served, prompt, completion, cache_read, cache_write),
            source=source,
            provider=getattr(response, "provider", "") or "",
            requested_model=requested,
            routing_reason="automatic_failover" if served != requested else "selected",
        )
        response.usage_recorded = True
    except Exception as e:
        logger.warning("usage row not written (%s, source %s): %s", requested, source, e)


class LLMClient:
    """High-level LLM client used by agent, evaluator, scout, etc.

    Provider routing and per-provider concurrency are managed by ProviderRouter.
    """

    def __init__(self):
        self.router = _get_router()

    async def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        model: str = "",
        max_tokens: int | None = None,
        temperature: float | None = None,
        session_id: str = "",
        session_created_at: float = float("inf"),
        session_priority: int = PRIORITY_BACKGROUND,
        response_format: dict | None = None,
        tool_choice: dict | str | None = None,
        usage_source: str = "",
    ) -> ChatResponse:
        """Non-streaming chat. Semaphore managed per-provider by router.

        Books one token_usage row per successful call, tagged `usage_source`
        (else inferred from the calling module), and marks the response
        usage_recorded so a caller that books its own row can skip it.
        """
        # Read before the first await: the caller's frame is still the
        # one below this one.
        source = usage_source or _caller_source()
        model = model or settings.llm_model
        max_tokens = max_tokens or derive_max_output(model)

        extra: dict = {"response_format": response_format} if response_format else {}
        if tool_choice:
            extra["tool_choice"] = tool_choice
        response = await self.router.chat(
            messages,
            tools=tools,
            model=model,
            max_tokens=max_tokens,
            temperature=temperature,
            _session_id=session_id,
            _session_created_at=session_created_at,
            _session_priority=session_priority,
            _usage_source=source,
            **extra,
        )
        await _record_usage(response, model, session_id, source)
        return response

    async def chat_stream(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        model: str = "",
        max_tokens: int | None = None,
        temperature: float | None = None,
        session_id: str = "",
        session_created_at: float = float("inf"),
        session_priority: int = PRIORITY_BACKGROUND,
    ) -> AsyncGenerator[StreamEvent, None]:
        """Streaming chat. Semaphore managed per-provider by router."""
        model = model or settings.llm_model
        max_tokens = max_tokens or derive_max_output(model)

        stream = None
        try:
            stream = self.router.chat_stream(
                messages,
                tools=tools,
                model=model,
                max_tokens=max_tokens,
                temperature=temperature,
                _session_id=session_id,
                _session_created_at=session_created_at,
                _session_priority=session_priority,
            )
            async for event in stream:
                yield event
        finally:
            # Explicitly close the inner stream to release HTTP connection
            if stream is not None:
                try:
                    await stream.aclose()
                except Exception:
                    pass

    async def get_model_info(self, model: str = "") -> ModelInfo:
        return await self.router.get_model_info(model)

    async def list_models(self) -> list[ModelInfo]:
        return await self.router.list_all_models()

    async def check_health(self) -> dict[str, HealthStatus]:
        return await self.router.check_all_health()

    def resolve_provider(self, model: str = "") -> str:
        """Return provider name ('ollama' or 'openrouter') for a model."""
        return self.router.resolve_provider(model)

    def effective_provider(self, model: str = "") -> str:
        """The provider that will ACTUALLY serve this model.

        resolve_provider answers from the registry — the intent. The router
        downgrades to Ollama when the resolved provider reports unavailable
        (a lost API key, chiefly), and usage booked against the intent then
        records free local tokens as paid remote spend. Accounting asks this
        one; routing questions still ask resolve_provider.
        """
        try:
            return getattr(self.router.get_provider(model or settings.llm_model), "name", "") or self.resolve_provider(
                model
            )
        except Exception:
            return self.resolve_provider(model)

    def is_self_hosted(self, model: str = "") -> bool:
        """True when this model runs on a self-hosted server (local outage window applies)."""
        try:
            return bool(self.router.is_self_hosted(model or settings.llm_model))
        except Exception:
            return False

    def has_capacity(self, model: str = "") -> bool:
        """Check if the provider for this model has an available semaphore slot."""
        model = model or settings.llm_model
        provider = self.router.get_provider(model)
        sem = self.router.get_semaphore(provider)
        return sem.available > 0

    async def populate_registry(self) -> None:
        """Populate the model registry from provider APIs."""
        await self.router.populate_registry()

    async def refresh_registry(self) -> None:
        """Re-populate the model registry (e.g. after model switch)."""
        await self.router.refresh_registry()

    def purge_session(self, session_id: str) -> None:
        """Remove session from LLM timeout tracking once it is fully reaped.

        Best-effort by design: this is teardown, called from remove() and
        delete_session(). A router without the expected schedulers (a stubbed
        one, or a partially constructed router after a failed reset) must not
        turn "delete this session" into an AttributeError.
        """
        for sem in _all_semaphores(self.router):
            try:
                sem.purge_session(session_id)
            except Exception as e:
                logger.debug("purge_session failed for %s: %s", session_id, e)

    async def close(self) -> None:
        await self.router.close()


# Convenience: module-level client
_client: LLMClient | None = None


def get_llm_client() -> LLMClient:
    """Get or create the singleton LLMClient."""
    global _client
    if _client is None:
        _client = LLMClient()
    return _client
