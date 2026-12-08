"""Pernix — the one retry/fallback ladder for a streamed LLM turn.

The agent makes two kinds of streamed call per turn: the tool-loop rounds and
the final tools=None answer. Each used to carry its own copy of the same
ladder — backoff on transient errors, then switch to the fallback model once,
then give up — and the copies had drifted:

  * only the tool loop waited on capacity (`session.waiting_llm`);
  * only the tool loop recorded cache_read / cache_write tokens, so every
    final answer's prompt-cache hit was invisible to the usage ledger even
    though the final call attaches cache breakpoints;
  * the final loop re-normalized already-normalized messages when it fell
    back, instead of re-normalizing the compiled originals for the new model.

Those are the divergences you get for free from a second implementation. One
ladder, one behavior.

What stays with the caller: what to DO with a failure. The tool loop
soft-lands an exhausted LLM time budget and hard-errors everything else; the
final-answer path saves whatever partial text it has and stops. The ladder
returns a StreamOutcome and lets each site decide.

Context overflow is the one error the caller can act on mid-ladder — the fix
is to compact and re-compile, not to retry the same oversized request — so
`raise_on_context_overflow` hands that FailoverError straight back.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from dataclasses import dataclass, field
from typing import Any

from config import settings
from core.context.compiler import attach_cache_breakpoints, normalize_for_openrouter
from core.llm.budget import derive_max_output
from core.llm.errors import FailoverError, FailoverReason, classify_http_error
from core.llm.router import (
    LOCAL_STREAM_BREAK_MARKERS,
    OPENAI_FORMAT_PROVIDERS,
    auto_backup_enabled,
    local_retry_backoff,
    local_retry_window_s,
)
from core.llm.semaphore import LLMConcurrencyError
from core.llm.types import StreamEventType
from db import models as db

logger = logging.getLogger("pernix.agent")

STREAM_BACKOFFS = (5, 10, 15)


def estimate_cost(
    model: str, prompt_tokens: int, completion_tokens: int, cache_read_tokens: int = 0, cache_write_tokens: int = 0
) -> float | None:
    """USD estimate for one call, or None for an unpriced model.

    Delegates to core.llm.pricing: the manual settings.model_prices override,
    then free for a self-hosted model, then the prices fetched from the
    provider catalog. Exact model-id match only: a partial match pricing the
    wrong model is worse than a NULL. Display/telemetry only.
    """
    from core.llm.pricing import estimate

    return estimate(model, prompt_tokens, completion_tokens, cache_read_tokens, cache_write_tokens)


# Substrings that mark an error as worth retrying against the same model:
# gateway/5xx codes and transport-level failures. Anything else (auth, bad
# request, model-not-found) is a config problem that retrying only delays.
_RETRYABLE_MARKERS = (
    "500",
    "502",
    "503",
    "504",
    "ConnectError",
    "ReadTimeout",
    "ConnectTimeout",
    "Connection refused",
    # A stream that produced no tokens at all is an upstream flake, not a
    # config problem — the request was well-formed and the provider simply
    # sent nothing back. Field case ae952f40e3d1: one "Provider returned an
    # empty response" from the fallback model killed a 61-round turn dead
    # (classified non-retryable, fallback rung already spent).
    "empty response",
)


def is_stream_retryable(error: str) -> bool:
    return any(k in error for k in _RETRYABLE_MARKERS)


# A self-hosted server that is restarting also breaks open streams; those are
# retried within the local window but stay non-retryable for hosted models.
_LOCAL_OUTAGE_MARKERS = _RETRYABLE_MARKERS + LOCAL_STREAM_BREAK_MARKERS

# Failure categories that come from a running server refusing the request.
_NOT_AN_OUTAGE = frozenset({"auth", "model_not_found", "format_error", "context_overflow", "rate_limit"})


def _is_local_outage(err: str, category: str) -> bool:
    if category in _NOT_AN_OUTAGE or _is_quota_error(err) or _is_budget_exhaustion(err):
        return False
    # A read timeout is a slow server, not a missing one: it keeps the plain
    # ladder. Only a connect timeout enters the local window.
    if category == "timeout" and "ConnectTimeout" not in err:
        return False
    return any(k in err for k in _LOCAL_OUTAGE_MARKERS)


def _is_self_hosted(client, model: str) -> bool:
    """Fakes and older clients without is_self_hosted keep the plain ladder."""
    try:
        return bool(getattr(client, "is_self_hosted", lambda m: False)(model))
    except Exception:
        return False


def stream_failure_category(error: str) -> str:
    """Bounded diagnostic label; never persist raw errors that may contain secrets."""
    lowered = error.lower()
    if "timeout" in lowered or "timed out" in lowered:
        return "timeout"
    if "connecterror" in lowered or "connection refused" in lowered:
        return "connection_error"
    if "empty response" in lowered:
        return "empty_response"
    match = re.search(r"\b(400|401|402|403|404|408|429|500|502|503|504)\b", error)
    if match:
        return classify_http_error(int(match.group(1)), "").value
    return "provider_stream_error"


def serving_provider(client, model: str) -> str:
    """The provider that actually served `model`, for the usage ledger.

    `resolve_provider` reports the registry's intent, which is not always what
    ran: the router downgrades an unavailable remote to Ollama. Booking usage
    against the intent writes free local tokens into the paid column. Falls
    back to the intent for clients that predate `effective_provider` (the
    fakes, chiefly).
    """
    try:
        resolver = getattr(client, "effective_provider", None)
        if resolver is not None:
            return resolver(model)
    except Exception:
        pass
    return client.resolve_provider(model)


@dataclass
class StreamOutcome:
    """What one full ladder run produced.

    `error` is None on success. `content` / `tool_calls` carry the last
    attempt's output either way — on failure they are the partial the caller
    may still want to persist.
    """

    content: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    # The model's reasoning for this attempt, kept apart from `content`: it is
    # stored beside the answer and shown folded, never read as the answer.
    reasoning: str = ""
    error: str | None = None
    finish_reason: str | None = None
    # The model that served the last attempt — the fallback, if the ladder
    # switched. Callers report this, not the model they asked for.
    model: str = ""
    usage: Any | None = None
    # time.monotonic() at the start of the last attempt, so round latency
    # measures the attempt that actually answered rather than the sum of
    # everything that failed first.
    started_at: float = 0.0
    tried_fallback: bool = False
    requested_model: str = ""
    failure_reason: str | None = None
    # Set instead of `error` when the caller asked to handle context overflow
    # itself. Returned rather than raised so the ladder still reports whether
    # it had already burned the fallback before the overflow hit.
    context_overflow: FailoverError | None = None


# --- Quota circuit breaker state -------------------------------------------
# model -> monotonic deadline until which failover TO that model is refused.
# Populated when a stream attempt dies on an exhausted-quota error (OpenRouter
# daily key cap 403, billing hard limits). Field case 2026-08-25/26: the
# fallback 403'd its daily cap every time, so each failover paid one doomed
# request and masked the primary's real error — killing two workers and a
# turn before anyone saw the word "budget".
_quota_block_until: dict[str, float] = {}
# Failover to a model that 403'd on an exhausted quota is refused this long.
PROVIDER_QUOTA_COOLDOWN_S = 600

_QUOTA_ERR_RE = re.compile(
    r"key limit exceeded|quota exceeded|insufficient[_ ]quota|billing hard limit",
    re.IGNORECASE,
)


def _is_budget_exhaustion(err: str) -> bool:
    """True for the per-session LLM time-limit error (semaphore.py)."""
    return "exceeded the" in err and "LLM time limit" in err


def _is_quota_error(err: str) -> bool:
    return bool(_QUOTA_ERR_RE.search(err))


def _note_quota_block(model: str) -> None:
    cooldown = float(PROVIDER_QUOTA_COOLDOWN_S or 0)
    if cooldown > 0:
        _quota_block_until[model] = time.monotonic() + cooldown


def _quota_block_remaining(model: str) -> float:
    until = _quota_block_until.get(model)
    if until is None:
        return 0.0
    remaining = until - time.monotonic()
    if remaining <= 0:
        _quota_block_until.pop(model, None)
        return 0.0
    return remaining


def _note_egress(session_id: str, model: str, provider: str, *, failover: bool = False) -> None:
    """Incognito egress notice for one model call. Never raises into the ladder."""
    try:
        from core import egress

        egress.note_model_call(session_id, model, provider, failover=failover)
    except Exception as e:
        logger.debug("egress notice skipped: %s", type(e).__name__)


def _record_interrupted_usage(
    *,
    session_id: str,
    model: str,
    provider: str,
    messages: list[dict],
    tools,
    content: str,
    reasoning: str,
    tool_calls: list[dict],
    goal_id: int | None,
    requested_model: str,
    tried_fallback: bool,
    failure_reason: str | None,
) -> None:
    """Write one estimated usage row for a call stopped mid-stream.

    Runs in the default executor, handed off from the CancelledError
    handler without being awaited: counting a long prompt and the SQLite
    write stay off the event loop, and the cancel is never held up. Never
    raises.
    """
    try:
        import json

        from core.context.tokens import get_estimator, model_factor

        est = get_estimator()
        factor = model_factor(model)
        prompt_tokens = est.count_messages(messages)
        if tools:
            prompt_tokens += est.count(json.dumps(tools, default=str))
        completion_tokens = est.count(content) + est.count(reasoning)
        if tool_calls:
            completion_tokens += est.count(json.dumps(tool_calls, default=str))
        prompt_tokens = int(prompt_tokens * factor)
        completion_tokens = int(completion_tokens * factor)
        db.add_token_usage(
            session_id=session_id,
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            cost_estimate=estimate_cost(model, prompt_tokens, completion_tokens),
            source="estimate",
            provider=provider,
            goal_id=goal_id,
            requested_model=requested_model,
            routing_reason="automatic_failover" if tried_fallback else "selected",
            # A failover keeps the reason the ladder switched for, as the
            # provider rows do; otherwise the stop itself is the reason.
            failure_reason=(failure_reason if tried_fallback and failure_reason else "interrupted"),
        )
    except Exception as e:
        logger.debug("interrupted usage row skipped: %s", type(e).__name__)


def _schedule_interrupted_usage(client, **kwargs) -> None:
    """Hand the interrupted-usage row to the executor; never raises."""
    try:
        kwargs["provider"] = serving_provider(client, kwargs["model"])
        loop = asyncio.get_running_loop()
        loop.run_in_executor(None, lambda: _record_interrupted_usage(**kwargs))
    except Exception as e:
        logger.debug("interrupted usage row not scheduled: %s", type(e).__name__)


async def stream_with_failover(
    *,
    client,
    session_id: str,
    emit,
    messages: list[dict],
    base_messages: list[dict],
    static_prefix_chars: int,
    tools,
    model: str,
    max_output_cap: int,
    goal_id: int | None,
    sched_created_at: float,
    sched_priority,
    tried_fallback: bool = False,
    requested_model: str | None = None,
    failure_reason: str | None = None,
    surface_context_overflow: bool = False,
    label: str = "LLM stream",
    on_activity=None,
) -> StreamOutcome:
    """Stream one response, retrying and failing over as needed.

    on_activity    — called on every provider event. A long generation is
                     work: a worker streaming a 130 s file_write call emitted
                     no event at all (tool-call deltas are not forwarded), so
                     await_workers read it as idle > 120 s and gave up on it
                     (field case, session 0e6c653fae70).

    messages       — what to send now (already normalized for the provider).
    base_messages  — the compiled, un-normalized messages. Re-normalized for
                     the fallback model if the ladder switches: a fallback on
                     a different provider needs its own normalization and its
                     own cache breakpoints, and normalizing the already-
                     normalized `messages` a second time is not the same thing.
    max_output_cap — payload.effective_max_output. The compiler shrinks the
                     output reservation when the context is tight; asking the
                     provider for the model's full max_tokens while the
                     compiler has reserved less is how a request overflows a
                     budget the compiler thought it had balanced. 0 disables.

    With surface_context_overflow, an overflow FailoverError comes back on
    StreamOutcome.context_overflow instead of being laddered — retrying the
    same oversized request can only fail the same way; the caller has to
    compact and re-compile.
    """
    retries = 0
    current_model = model
    requested_model = requested_model or model
    current_messages = messages
    overflow: FailoverError | None = None
    # Usage persists across attempts: a retry that dies before the provider
    # sends its usage frame should not erase what the previous attempt
    # reported to the caller's stream.done payload.
    usage: Any | None = None
    # Local outage window: set on the first outage error of a self-hosted
    # model, then retried with backoff until it passes (see router.py).
    local_deadline: float | None = None
    local_attempts = 0

    while True:
        content = ""
        reasoning = ""
        tool_calls: list[dict] = []
        err: str | None = None
        finish_reason: str | None = None
        attempt_failure_reason = "provider_stream_error"
        # Set when the attempt never got a local slot (queue timeout or spent
        # session budget): not a model fault, so no other model is tried.
        no_failover = False
        started_at = time.monotonic()
        # Set once this attempt's provider usage row is on its way, so a
        # cancel that lands afterwards does not write a second one.
        usage_row_written = False

        # Incognito: say where this attempt's model runs when it is not this
        # machine. A notice only; the model is never changed for it.
        _note_egress(session_id, current_model, serving_provider(client, current_model))

        if not client.has_capacity(current_model):
            emit({"type": "session.waiting_llm"})

        max_tokens = derive_max_output(current_model)
        if max_output_cap > 0:
            max_tokens = min(max_tokens, max_output_cap)

        try:
            async for event in client.chat_stream(
                current_messages,
                tools=tools,
                model=current_model,
                max_tokens=max_tokens,
                session_id=session_id,
                session_created_at=sched_created_at,
                session_priority=sched_priority,
            ):
                if on_activity is not None:
                    on_activity()
                if event.type == StreamEventType.TOKEN and event.content:
                    content += event.content
                    emit({"type": "stream.token", "content": event.content})

                elif event.type == StreamEventType.REASONING and event.reasoning:
                    # Its own event type, so no client can paint thinking into
                    # the answer. stream.reset clears it with the partial.
                    reasoning += event.reasoning
                    emit({"type": "stream.reasoning", "content": event.reasoning})

                elif event.type == StreamEventType.TOOL_CALL and event.tool_calls:
                    _merge_tool_call_deltas(tool_calls, event.tool_calls)

                elif event.type == StreamEventType.USAGE and event.usage:
                    usage = event.usage
                    # `current_model` is the model that served this response,
                    # not the one the turn started with: the ladder owns
                    # failover end to end, so the substitution it makes is the
                    # only one there is. It used to be possible for the router
                    # to swap the model a level lower without telling anyone,
                    # and these rows then billed a local answer to the remote
                    # primary's price list.
                    usage_row_written = True
                    await asyncio.to_thread(
                        db.add_token_usage,
                        session_id=session_id,
                        model=current_model,
                        prompt_tokens=event.usage.prompt_tokens,
                        completion_tokens=event.usage.completion_tokens,
                        total_tokens=event.usage.total_tokens,
                        cache_read_tokens=event.usage.cache_read_tokens,
                        cache_write_tokens=event.usage.cache_write_tokens,
                        cost_estimate=estimate_cost(
                            current_model,
                            event.usage.prompt_tokens,
                            event.usage.completion_tokens,
                            event.usage.cache_read_tokens,
                            event.usage.cache_write_tokens,
                        ),
                        source="provider",
                        provider=serving_provider(client, current_model),
                        goal_id=goal_id,
                        requested_model=requested_model,
                        routing_reason="automatic_failover" if tried_fallback else "selected",
                        failure_reason=failure_reason,
                    )

                elif event.type == StreamEventType.ERROR:
                    # An ERROR event is an error even when the adapter could
                    # not describe it. Testing `event.error` for truth used to
                    # drop the empty-string case (str(httpx.ReadTimeout()) is
                    # ''), and the adapter's finally-DONE then ended the turn
                    # as a clean, empty completion.
                    err = event.error or "provider stream ended with an error and no detail"
                    attempt_failure_reason = stream_failure_category(err)
                    break

                elif event.type == StreamEventType.DONE:
                    # The provider's finish_reason lets the caller detect
                    # max_tokens truncation and continue in-turn instead of
                    # paying for a full reflect-retry.
                    finish_reason = event.finish_reason

        except asyncio.CancelledError:
            # A stopped call (user interrupt, turn cancel) never sees the
            # usage frame, which only comes at stream end. Without this the
            # tokens it already spent, paid ones included, go unrecorded.
            if not usage_row_written and (content or reasoning or tool_calls):
                usage_row_written = True
                _schedule_interrupted_usage(
                    client,
                    session_id=session_id,
                    model=current_model,
                    messages=list(current_messages),
                    tools=tools,
                    content=content,
                    reasoning=reasoning,
                    tool_calls=list(tool_calls),
                    goal_id=goal_id,
                    requested_model=requested_model,
                    tried_fallback=tried_fallback,
                    failure_reason=failure_reason,
                )
            raise

        except FailoverError as fe:
            attempt_failure_reason = fe.reason.value
            if surface_context_overflow and fe.reason == FailoverReason.CONTEXT_OVERFLOW:
                overflow = fe
            else:
                err = fe.message

        except LLMConcurrencyError as e:
            err = str(e)
            attempt_failure_reason = "slot_wait"
            no_failover = True

        except Exception as e:
            err = str(e)
            attempt_failure_reason = stream_failure_category(type(e).__name__ + " " + err)

        outcome = StreamOutcome(
            content=content,
            tool_calls=tool_calls,
            reasoning=reasoning,
            error=err,
            finish_reason=finish_reason,
            model=current_model,
            usage=usage,
            started_at=started_at,
            tried_fallback=tried_fallback,
            requested_model=requested_model,
            failure_reason=failure_reason,
            context_overflow=overflow,
        )

        if err is None:
            return outcome

        if _is_quota_error(err):
            _note_quota_block(current_model)

        # Budget exhaustion is not a provider fault. Switching models cannot
        # buy time on a spent per-session clock, and the fallback's own
        # failure then MASKS the budget error so the agent loop's soft-land
        # (_terminate_stream_error -> BUDGET_EXHAUSTED) never runs and the
        # turn hard-errors. Propagate untouched.
        if _is_budget_exhaustion(err):
            return outcome

        # Timed out waiting for a local slot: the model never ran. Another
        # model would only be a silent switch (the harness never makes one).
        if no_failover:
            return outcome

        # Same-model retry: first the local outage window (self-hosted model
        # only), else the plain 5/10/15 s ladder.
        wait: float | None = None
        retry_event: dict = {}
        window = local_retry_window_s()
        if (
            window > 0
            and not tried_fallback
            and _is_local_outage(err, attempt_failure_reason)
            and _is_self_hosted(client, current_model)
        ):
            now = time.monotonic()
            if local_deadline is None:
                local_deadline = now + window
            remaining = local_deadline - now
            if remaining > 0:
                wait = min(local_retry_backoff(local_attempts), remaining)
                local_attempts += 1
                retry_event = {"attempt": local_attempts, "local": True}
                logger.warning(
                    "%s local server unreachable (retry %d, %.0fs left in the window) in session %s, "
                    "retrying in %.0fs: %s",
                    label,
                    local_attempts,
                    remaining,
                    session_id,
                    wait,
                    err,
                )
            else:
                # The window is spent: go straight to the fallback instead of
                # adding the 30 s ladder on top of it.
                retries = len(STREAM_BACKOFFS)

        if wait is None and retries < len(STREAM_BACKOFFS) and is_stream_retryable(err):
            wait = STREAM_BACKOFFS[retries]
            retries += 1
            retry_event = {"attempt": retries}
            logger.warning(
                "%s error (attempt %d/%d) in session %s, retrying in %ds: %s",
                label,
                retries,
                len(STREAM_BACKOFFS),
                session_id,
                wait,
                err,
            )

        if wait is not None:
            # Tell the UI to drop whatever partial text it has already
            # rendered: the retry re-streams the answer from the beginning,
            # and without this the viewer saw <partial><full answer> while
            # the database stored only the second one.
            emit({"type": "stream.reset", "discard_partial": True, "reason": "retry"})
            emit({"type": "stream.retry", **retry_event, "wait": math.ceil(wait), "error": err})
            # Waiting out the window is still work: a worker that reports no
            # activity for 90 s plus a cold first token reads as stalled.
            if on_activity is not None:
                on_activity()
            await asyncio.sleep(wait)
            continue

        # A different model is a viable fallback even on the same provider
        # (model-specific failures, per-model rate buckets). Requiring a
        # different provider meant an Ollama-primary/Ollama-fallback config
        # silently had no failover at all.
        # Only when the user turned automatic failover on; otherwise the
        # error goes back to the turn after the same-model retries above.
        fallback = settings.fallback_model if auto_backup_enabled() else ""
        if fallback and not tried_fallback and fallback != current_model:
            _blocked = _quota_block_remaining(fallback)
            if _blocked > 0:
                logger.warning(
                    "%s NOT failing over for session %s: fallback %s is quota-capped "
                    "for another %.0fs — returning the original error",
                    label,
                    session_id,
                    fallback,
                    _blocked,
                )
                return outcome
            tried_fallback = True
            # Store only a bounded classification, never provider bodies or credentials.
            failure_reason = attempt_failure_reason
            retries = 0
            current_model = fallback
            logger.warning(
                "%s failing over for session %s to fallback model %s (error was: %s)",
                label,
                session_id,
                fallback,
                err,
            )
            emit({"type": "stream.reset", "discard_partial": True, "reason": "fallback"})
            emit({"type": "stream.fallback", "model": fallback})
            # Always shown in an incognito session, wherever the backup runs:
            # the turn is now on a model the user did not pick.
            _note_egress(session_id, fallback, serving_provider(client, fallback), failover=True)
            fb_provider = client.resolve_provider(fallback)
            if fb_provider in OPENAI_FORMAT_PROVIDERS:
                current_messages = normalize_for_openrouter(base_messages)
                # Re-run for the NEW model: flattens stale anthropic cache
                # parts when the fallback isn't anthropic/*.
                current_messages = attach_cache_breakpoints(
                    current_messages, fallback, fb_provider, static_prefix_chars
                )
            else:
                current_messages = base_messages
            continue

        return outcome


def _merge_tool_call_deltas(collected: list[dict], deltas) -> None:
    """Fold streamed tool-call fragments into `collected`, merging by id."""
    for tc in deltas:
        existing = next((c for c in collected if c["id"] == tc.id and tc.id), None)
        # A fragment with its own name is a NEW call, not a continuation:
        # merging on id alone let an id collision (Ollama's per-chunk
        # numbering) silently overwrite one call with another and glue their
        # argument bodies together. A true delta carries only more arguments.
        if existing and not tc.name:
            existing["arguments"] += tc.arguments
        elif existing and tc.name and not existing["name"]:
            existing["name"] = tc.name
            existing["arguments"] += tc.arguments
        else:
            collected.append({"id": tc.id, "name": tc.name, "arguments": tc.arguments})
