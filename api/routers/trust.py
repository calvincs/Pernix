"""Pernix — /api/trust: one surface for "is the learning loop honest?"

Every other dashboard in the app reports activity: how many turns ran, how
many entries exist, how many canaries passed. None of them answer the only
question that matters about a loop that changes its own behaviour — whether
the signal it is learning from is real.

So this endpoint reports the three things that can falsify it:

* `grader`   — how often the turn's recorded verdict and the user's own
               thumb agree.
* `outcomes` — the outcome-source mix (gate, user; llm and next_turn on rows
               from before the 2026-12 reflect overhaul) and how much of
               the week's traffic got graded at all.
* `canaries` — runs, failures, and how many were contaminated by the memory
               they exist to test.

Inputs that do not exist yet answer with zeros: a dashboard that 500s until
the last of its inputs lands is a dashboard nobody can use to watch them land.
The `entries` and `trials` sections went with the adaptive layer in 3.2.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter

from db import models as db

router = APIRouter(tags=["trust"])

logger = logging.getLogger("pernix.api.trust")

# The outcome mix is a "what is happening now" number; the canary counts are a
# "has anything leaked" number, and leaks are rarer than turns.
_OUTCOME_WINDOW_DAYS = 7
_CANARY_WINDOW_DAYS = 14


def _since(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def _snapshot() -> dict:
    """Assemble the whole surface. Runs off-loop; every part fails to zeros."""
    from core.metrics import grader_agreement

    outcome_since = _since(_OUTCOME_WINDOW_DAYS)
    canary_since = _since(_CANARY_WINDOW_DAYS)

    try:
        grader = grader_agreement()
    except Exception as e:
        logger.debug("Grader agreement unavailable: %s", e)
        grader = {"agreement": 0.0, "n": 0}

    outcomes = db.post_mortem_outcome_counts(outcome_since)
    canaries = db.canary_outcome_counts(canary_since)

    return {
        "grader": {
            "agreement": grader.get("agreement", 0.0),
            "n": grader.get("n", 0),
        },
        "outcomes": {
            "by_source": outcomes["by_source"],
            "graded_7d": outcomes["graded"],
            "user_turns_7d": db.count_user_turns_since(outcome_since),
        },
        "canaries": {
            "contaminated_14d": canaries["contaminated"],
            "runs_14d": canaries["runs"],
            "fails_14d": canaries["fails"],
        },
    }


@router.get("/api/trust")
async def get_trust():
    """Grader agreement, outcome-source mix, canary contamination."""
    return await asyncio.to_thread(_snapshot)
