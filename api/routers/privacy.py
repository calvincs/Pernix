"""Pernix — where a session's data can go.

The incognito card and the mic button show this. It lists each endpoint the
session can reach and says whether it runs on this machine, on the private
network, or on the internet.
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException

from core import egress
from db import models as db

router = APIRouter(tags=["privacy"])


@router.get("/api/sessions/{session_id}/privacy")
async def session_privacy(session_id: str):
    if not await asyncio.to_thread(db.get_session, session_id):
        raise HTTPException(404, detail="Session not found")
    # Off the loop: the report resolves host names.
    return await asyncio.to_thread(egress.privacy_report, session_id)
