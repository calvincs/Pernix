"""Regression — 2026-12-08, sandbox keys were editable through the settings API.

mcp_stdio_enabled (stdio MCP servers run commands on the host),
trust_local_requests (loopback skips the token) and cors_origins (a listed
site's pages may call the API) could be changed by a POST to
/api/settings, so a page or a prompt-injected request could widen access.
They are now locked like the shell keys. A locked key in a POST is
refused with a 400 that says to edit data/settings.json and restart,
where before it was dropped behind a 200. The lock covers the settings API
and the browser; it is not a sandbox against an agent with a shell.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from config import settings

NEW_LOCKS = {"mcp_stdio_enabled": False, "trust_local_requests": False, "cors_origins": ["https://example.test"]}


def _client():
    from api.routers import health

    app = FastAPI()
    app.include_router(health.router)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.fixture(autouse=True)
def _restore(monkeypatch):
    for key in [*NEW_LOCKS, "llm_model", "shell_security_mode"]:
        monkeypatch.setattr(settings, key, getattr(settings, key))


def test_the_lock_list():
    from api.routers.health import _LOCKED_FIELDS

    assert set(NEW_LOCKS) <= _LOCKED_FIELDS
    # Owner decision: these two stay editable.
    assert "notify_webhook_url" not in _LOCKED_FIELDS
    assert "auto_backup_failover" not in _LOCKED_FIELDS


@pytest.mark.parametrize("key", sorted(NEW_LOCKS) + ["shell_security_mode", "settings_version"])
async def test_a_locked_key_is_a_400_and_nothing_is_applied(key):
    before = getattr(settings, key)
    model = settings.llm_model
    async with _client() as client:
        resp = await client.post("/api/settings", json={key: NEW_LOCKS.get(key, "x"), "llm_model": "other-model"})
    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert key in detail and "data/settings.json" in detail
    assert getattr(settings, key) == before
    assert settings.llm_model == model


async def test_the_schema_marks_them_locked():
    async with _client() as client:
        fields = (await client.get("/api/settings/schema")).json()["fields"]
    for key in NEW_LOCKS:
        assert fields[key]["locked"] is True, key
