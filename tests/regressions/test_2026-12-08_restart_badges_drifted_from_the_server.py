"""Regression — 2026-12-08, restart badges drifted from the server.

The server's restart list held the five network keys; the Settings page
hard-coded its own badges, and settings read once at startup (the provider
concurrency caps, the tool switches, the executor pools) were missing from
the server list, so a save reported no restart while the running process
kept the old value. health._RESTART_KINDS is now the one list: it drives
restart_required on save and publishes restart_kind ("server", "router",
"tools" or "") in the schema.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from config import settings

DOC = Path(__file__).resolve().parents[2] / "docs" / "configuration.md"
_ROW = re.compile(r"^\|\s*`([a-z0-9_]+)`\s*\|")
_RESTART_NOTE = re.compile(
    r"\*\*Yes\*\*|\(restart\)|requires? a restart|needs a restart|restart required|needs a server restart",
    re.IGNORECASE,
)


def _client():
    from api.routers import health

    app = FastAPI()
    app.include_router(health.router)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def test_the_kinds():
    from api.routers.health import _RESTART_FIELDS, _RESTART_KINDS

    assert set(_RESTART_KINDS.values()) == {"server", "router", "tools"}
    assert _RESTART_FIELDS == set(_RESTART_KINDS)
    assert _RESTART_KINDS["openai_max_concurrent"] == "router"
    assert _RESTART_KINDS["rlm_enabled"] == "tools"
    assert _RESTART_KINDS["cors_origins"] == "server"


async def test_the_schema_publishes_restart_kind():
    from api.routers.health import _RESTART_KINDS

    async with _client() as client:
        fields = (await client.get("/api/settings/schema")).json()["fields"]
    for key, rec in fields.items():
        assert rec["restart_kind"] == _RESTART_KINDS.get(key, ""), key
        assert rec["restart"] is (key in _RESTART_KINDS), key


async def test_a_save_of_a_tool_switch_reports_a_restart(monkeypatch):
    monkeypatch.setattr(settings, "jobs_enabled", settings.jobs_enabled)
    async with _client() as client:
        resp = await client.post("/api/settings", json={"jobs_enabled": not settings.jobs_enabled})
    assert resp.status_code == 200 and resp.json()["restart_required"] is True


@pytest.mark.xfail(
    reason="docs/configuration.md restart notes are fixed by stream S in wave 2; S removes this mark",
    strict=False,
)
def test_the_docs_mark_exactly_the_restart_keys():
    from api.routers.health import _RESTART_KINDS

    marked = set()
    for line in DOC.read_text().splitlines():
        m = _ROW.match(line)
        if m and hasattr(settings, m.group(1)) and _RESTART_NOTE.search(line):
            marked.add(m.group(1))
    assert marked == set(_RESTART_KINDS)
