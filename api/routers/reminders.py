"""Pernix — one-shot reminders: list, set, cancel.

For clients that set or move a reminder without a model turn (a voice device
snoozing an alert posts the same text again with a new delay).
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException

router = APIRouter(tags=["reminders"])


@router.get("/api/reminders")
async def list_reminders():
    """Reminders that have not fired yet, soonest first."""
    from core.extensions.scheduling import reminders

    items = [reminders.describe(r) for r in await asyncio.to_thread(reminders.pending)]
    return {"items": items, "count": len(items)}


@router.post("/api/reminders")
async def create_reminder(body: dict):
    """Set a reminder: {text, in_seconds | at, session_id?, kind?}. `at` is server
    local time ('HH:MM', '9am', 'YYYY-MM-DD HH:MM') unless it carries an offset."""
    from core.extensions.scheduling import reminders

    try:
        rem = await asyncio.to_thread(
            reminders.create,
            str(body.get("text") or ""),
            body.get("in_seconds"),
            str(body.get("at") or ""),
            str(body.get("session_id") or ""),
            str(body.get("kind") or ""),
        )
    except ValueError as e:
        raise HTTPException(400, detail=str(e)) from None
    return {"status": "created", **reminders.describe(rem)}


@router.delete("/api/reminders/{reminder_id}")
async def delete_reminder(reminder_id: str):
    """Cancel a waiting reminder by id."""
    from core.extensions.scheduling import reminders

    waiting = {r["id"] for r in await asyncio.to_thread(reminders.pending)}
    if reminder_id not in waiting or not await asyncio.to_thread(reminders.cancel, reminder_id):
        raise HTTPException(404, detail=f"No waiting reminder {reminder_id!r}")
    return {"status": "cancelled", "id": reminder_id}
