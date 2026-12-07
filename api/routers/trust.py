"""Pernix — /api/trust: canary self-check counts.

`canaries` — runs, failures, and how many were contaminated by the memory
they exist to test. Inputs that do not exist yet answer with zeros.

The grader-agreement and outcome-source sections were removed with the model
grade: most turns now record 'unchecked', so they had nothing real to count.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter

from db import models as db

router = APIRouter(tags=["trust"])

logger = logging.getLogger("pernix.api.trust")

_CANARY_WINDOW_DAYS = 14


def _since(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def _snapshot() -> dict:
    """Assemble the surface. Runs off-loop; fails to zeros."""
    canaries = db.canary_outcome_counts(_since(_CANARY_WINDOW_DAYS))
    return {
        "canaries": {
            "contaminated_14d": canaries["contaminated"],
            "runs_14d": canaries["runs"],
            "fails_14d": canaries["fails"],
        },
    }


@router.get("/api/trust")
async def get_trust():
    """Canary runs, failures and contamination."""
    return await asyncio.to_thread(_snapshot)
