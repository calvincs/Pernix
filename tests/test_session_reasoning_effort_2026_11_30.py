"""A session can carry its own reasoning effort (2026-11-30).

The Primary setting is global. A quick chat and a hard debugging session then
ran at the same effort. The session's own choice comes before the Primary
setting and after the background rule.
"""

from __future__ import annotations

import asyncio
import contextvars

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from config import settings
from core.llm import reasoning


def _one_model(monkeypatch, primary="medium", background="low"):
    monkeypatch.setattr(settings, "llm_model", "served-model")
    monkeypatch.setattr(settings, "background_model", "")
    monkeypatch.setattr(settings, "reasoning_effort", primary)
    monkeypatch.setattr(settings, "reasoning_effort_background", background)


def _in_fresh_context(fn):
    return contextvars.copy_context().run(fn)


def test_session_effort_comes_before_the_primary_setting(monkeypatch):
    _one_model(monkeypatch)

    def run():
        reasoning.set_session_effort("high")
        return reasoning.effort_for("served-model")

    assert _in_fresh_context(run) == "high"
    assert reasoning.effort_for("served-model") == "medium"


def test_no_session_choice_falls_back_to_the_setting(monkeypatch):
    _one_model(monkeypatch)

    def run():
        reasoning.set_session_effort("high")
        reasoning.set_session_effort(None)  # the next turn, another session
        return reasoning.effort_for("served-model")

    assert _in_fresh_context(run) == "medium"


def test_background_work_inside_a_turn_stays_on_the_background_effort(monkeypatch):
    _one_model(monkeypatch)

    def run():
        reasoning.set_session_effort("xhigh")
        with reasoning.background_work():
            return reasoning.effort_for("served-model")

    assert _in_fresh_context(run) == "low"


def test_an_unknown_value_is_dropped_not_sent(monkeypatch):
    _one_model(monkeypatch)

    def run():
        reasoning.set_session_effort("turbo")
        return reasoning.effort_for("served-model")

    assert _in_fresh_context(run) == "medium"


async def test_a_thread_started_in_the_turn_inherits_the_session_effort(monkeypatch):
    _one_model(monkeypatch)

    async def turn():
        reasoning.set_session_effort("high")
        return await asyncio.to_thread(reasoning.effort_for, "served-model")

    assert await asyncio.create_task(turn()) == "high"
    assert reasoning.effort_for("served-model") == "medium"


async def test_patch_sets_persists_and_clears_the_session_effort():
    from api.routers import sessions
    from db import models as db
    from sessions.manager import get_manager

    app = FastAPI()
    app.include_router(sessions.router)
    sid = db.create_session(title="Effort")
    before = db.get_session(sid)["updated_at"]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(f"/api/sessions/{sid}", json={"reasoning_effort": "Low"})
        assert resp.status_code == 200
        assert resp.json()["reasoning_effort"] == "low"
        assert get_manager().get(sid).reasoning_effort == "low"
        row = db.get_session(sid)
        assert row["reasoning_effort"] == "low"
        assert row["updated_at"] == before  # the sidebar order does not move
        assert get_manager().get_status(sid)["reasoning_effort"] == "low"

        bad = await client.patch(f"/api/sessions/{sid}", json={"reasoning_effort": "turbo"})
        assert bad.status_code == 400
        assert db.get_session(sid)["reasoning_effort"] == "low"

        resp = await client.patch(f"/api/sessions/{sid}", json={"reasoning_effort": ""})
        assert resp.json()["reasoning_effort"] is None
        assert db.get_session(sid)["reasoning_effort"] is None
        assert get_manager().get(sid).reasoning_effort is None
