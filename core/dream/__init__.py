"""Pernix — Dream: idle-time introspection over memory and outcome evidence.

Design: docs/dev/dream-plan.md. One bounded unit per snooze cycle (Activity
14): either validate one pending hypothesis or generate new ones — never
both — then promote what validated. Round-robin between the two
via snooze_state[dream_last_action] so neither starves.

Write-permission rule (enforced by construction): this package writes only
the dream_* tables, snooze_state dream_* keys, and
memory entries with source="dream"/"dream_fix". Entries it did not author it
MAY ARCHIVE (the losing side of a validated contradiction, hash-checked,
restorable) — never rewrite or delete — and never in user.* files.
"""

from __future__ import annotations

import logging

from config import settings
from core import notices
from db import models as db

logger = logging.getLogger("pernix.dream")

# Kinds with no validation path. They are generated, reported, and never
# resolved, so they must be kept out of the validator's queue window and
# aged out of `pending` — see archive_stale_dream_hypotheses.
_NON_VALIDATED_KINDS = ("open_question",)
_RETIRED_TTL_DAYS = 14
_METRICS_KEY = "dream_metrics:"
# Validation backlog cap: above it, hypothesis generation pauses.
DREAM_MAX_PENDING = 200


def _today() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _count_today(stats: dict) -> None:
    """Fold this step's verdicts and archives into today's metrics line."""
    import json

    add = {
        "validated": stats.get("dream_validated", 0),
        "refuted": stats.get("dream_refuted", 0),
        "archived": stats.get("dream_promoted", 0),
    }
    if not any(add.values()):
        return
    key = _METRICS_KEY + _today()
    try:
        cur = json.loads(db.get_snooze_state(key) or "{}")
    except (TypeError, ValueError):
        cur = {}
    for k, v in add.items():
        cur[k] = int(cur.get(k, 0)) + int(v or 0)
    db.set_snooze_state(key, json.dumps(cur))


def _day_metrics(day: str) -> dict:
    import json

    try:
        cur = json.loads(db.get_snooze_state(_METRICS_KEY + day) or "{}")
    except (TypeError, ValueError):
        cur = {}
    return {k: int(cur.get(k, 0)) for k in ("validated", "refuted", "archived")}


async def run_step(is_cancelled) -> dict:
    """One dream unit. Called from snooze Activity 14. Never raises upward
    with partial writes — each sub-step is internally guarded."""
    stats = {
        "dream_hypotheses": 0,
        "dream_validated": 0,
        "dream_refuted": 0,
        "dream_expired": 0,
    }
    if not settings.dream_enabled:
        return stats

    from core.memory.store import get_memory_store

    store = get_memory_store()
    if store is None:
        return stats

    # Genuinely oldest-first pending queue (ordered at the query, so a
    # backlog larger than the window cannot starve its oldest rows); open
    # questions are report material, not validation candidates.
    #
    # The kind exclusion belongs in the QUERY, not in a comprehension over
    # its result. Filtering after the LIMIT windows over the wrong
    # population: open_question rows are never validated and never expire,
    # so once 200 of them accumulated they filled the window completely and
    # this list came back empty — which reads exactly like "nothing to
    # validate". Dream then generated on every cycle instead, for two days,
    # while 58 real candidates sat unreachable behind them.
    # The fetch window must exceed the backpressure cap, or the comparison
    # below can never be true: a hard limit=200 against a cap of 200 made
    # `len(pending) > cap` unreachable, backpressure never engaged, and the
    # queue grew unbounded (observed at 310 pending). The 200 floor keeps
    # the batch big enough to do real work when the cap is small.
    _cap = max(1, int(DREAM_MAX_PENDING))
    pending = db.list_dream_hypotheses(
        status="pending", limit=max(200, _cap + 1), oldest_first=True, exclude_kinds=_NON_VALIDATED_KINDS
    )
    last_action = db.get_snooze_state("dream_last_action") or ""
    # Backpressure: generation adds up to dream_hypotheses_per_cycle rows per
    # step while validation resolves ~one, so an unbounded queue only grows.
    # Past the cap, every step validates until the backlog drains.
    backlogged = len(pending) > _cap

    did = None
    if pending and (last_action != "validate" or backlogged):
        from core.dream.validate import validate_one

        outcome, expired_count = await validate_one(store, pending, is_cancelled)
        if outcome == "validated":
            stats["dream_validated"] = 1
        elif outcome == "refuted":
            stats["dream_refuted"] = 1
        stats["dream_expired"] = expired_count
        if outcome is not None:
            did = "validate"
    if did is None and not backlogged and not is_cancelled():
        from core.dream.hypothesize import generate

        stats["dream_hypotheses"] = await generate(store, is_cancelled)
        did = "generate"

    if did:
        db.set_snooze_state("dream_last_action", did)

    # Promotion: validated contradiction/memory_stale findings archive the
    # losing entry; retired kinds leave the queue report-only.
    # Bounded per step, stamped status='promoted' so each promotes once.
    if not is_cancelled():
        from core.dream.promote import promote_validated

        try:
            stats["dream_promoted"] = await promote_validated()
        except Exception as e:
            logger.warning("dream: promotion failed: %s", e)
    _count_today(stats)

    # Journal retention: once per day, drop journal sessions past the window.
    # The same daily slot ages out the kinds that have no validation path, so
    # `pending` converges instead of growing without bound.
    if not is_cancelled():
        import asyncio
        from datetime import datetime, timezone

        from core.dream.journal import prune_old_journals_sync

        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if db.get_snooze_state("dream_journal_prune") != today:
            await asyncio.to_thread(prune_old_journals_sync)
            for kind in _NON_VALIDATED_KINDS:
                try:
                    n = await asyncio.to_thread(db.archive_stale_dream_hypotheses, kind, _RETIRED_TTL_DAYS)
                    if n:
                        logger.info("dream: archived %d stale %s rows (>%dd)", n, kind, _RETIRED_TTL_DAYS)
                except Exception as e:
                    logger.warning("dream: %s archival failed: %s", kind, e)
            from datetime import timedelta

            from core.dream.promote import send_daily_notice

            yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
            try:
                send_daily_notice(yesterday, _day_metrics(yesterday))
            except Exception as e:
                logger.warning("dream: daily notice failed: %s", e)
            from core.dream.secret_sweep import run_daily as secret_sweep

            try:
                await asyncio.to_thread(secret_sweep, store)
            except Exception as e:
                logger.warning("dream: secret sweep failed: %s", e)
            _check_queue_health(pending)
            _check_promotion_health()
            db.set_snooze_state("dream_journal_prune", today)

    return stats


# A validation candidate older than this has not been looked at in a week of
# cycles. Dream runs many times a day, so this is far past "busy" — it means
# the queue has stopped draining.
_STALL_DAYS = 7


def _check_queue_health(pending: list[dict]) -> None:
    """Absolute-health check: is the validator actually draining its queue?

    The tripwire-style signals in this codebase all measure *relative*
    change. None of them can see a loop that has stopped entirely, which is
    why the open_question starvation ran unnoticed for two days. This asks
    the absolute question instead — is the oldest thing in the queue older
    than any healthy cycle would leave it — and says so out loud.
    """
    from datetime import datetime, timezone

    if not pending:
        return
    oldest = min((r.get("created_at") or "") for r in pending)
    if not oldest:
        return
    try:
        age_days = (datetime.now(timezone.utc) - datetime.fromisoformat(oldest)).days
    except ValueError:
        return
    if age_days < _STALL_DAYS:
        return
    try:
        notices.notify(
            "dream.queue_stalled",
            "Dream: validation queue is not draining",
            (
                f"The oldest pending hypothesis is {age_days} days old and {len(pending)} "
                "candidates are waiting. Dream validates roughly one per idle cycle, so a "
                "backlog this old means validation is failing or starved rather than busy. "
                "Check the dream log for validator errors."
            ),
            link={"kind": "tab", "tab": "dream"},
        )
    except Exception as e:
        logger.warning("dream: queue health notification failed: %s", e)


def _check_promotion_health() -> None:
    """The other half of the absolute-health question: do VALIDATED rows
    reach promotion?

    The pending-queue check above cannot see this stall — on 2026-08-19 the
    validation loop was perfectly healthy while 55 validated rows sat parked
    for three days, because inflow (~18/day) had outrun the veto-window
    drain (10/day) and the per-producer proposal cap. That state logged one
    INFO line per cycle and alarmed nowhere. Since 3.2 promotion settles
    every row in the step that sees it (no review queue), so a row waiting
    longer than the stall threshold means promotion is not running or keeps
    failing — say so out loud, once a day, from the same daily slot as the
    pending check.
    """
    from datetime import datetime, timezone

    validated = db.list_dream_hypotheses(status="validated", limit=100, oldest_first=True)
    if not validated:
        return
    oldest = min((r.get("created_at") or "") for r in validated)
    if not oldest:
        return
    try:
        age_days = (datetime.now(timezone.utc) - datetime.fromisoformat(oldest)).days
    except ValueError:
        return
    if age_days < _STALL_DAYS:
        return
    try:
        notices.notify(
            "dream.promotion_stalled",
            "Dream: validated findings are not reaching promotion",
            (
                f"The oldest validated hypothesis is {age_days} days old and {len(validated)} "
                "are waiting. Promotion runs on every dream step and settles each row at once "
                "(a correction written, or reported only), so a backlog this old means the "
                "dream step itself is not running or promotion keeps failing — check the "
                "server log for 'dream: promotion failed'."
            ),
            link={"kind": "tab", "tab": "dream"},
        )
    except Exception as e:
        logger.warning("dream: promotion health notification failed: %s", e)
