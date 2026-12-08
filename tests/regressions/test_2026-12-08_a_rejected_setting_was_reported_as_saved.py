"""Regression — 2026-12-08, a rejected setting was reported as saved.

POST /api/settings dropped an out-of-range number, a bad enum or a value
of the wrong type with a 200, and applied the rest of the request. Only a
handful of cost keys returned a 400. Now every value is checked first: one
bad value refuses the whole request with a 400 naming each bad key and
what it accepts, and nothing is applied.

The same pass raised six ceilings so the new defaults have headroom.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from config import settings

TOUCHED = ("shell_timeout", "ssl_mode", "llm_model", "openai_models", "max_tool_rounds", "mcp_default_safety")


def _client():
    from api.routers import health

    app = FastAPI()
    app.include_router(health.router)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.fixture(autouse=True)
def _restore(monkeypatch):
    for key in TOUCHED:
        monkeypatch.setattr(settings, key, getattr(settings, key))


@pytest.mark.parametrize(
    "body, key",
    [
        ({"shell_timeout": 99_999}, "shell_timeout"),
        ({"shell_timeout": "soon"}, "shell_timeout"),
        ({"ssl_mode": "none"}, "ssl_mode"),
        ({"mcp_default_safety": "yolo"}, "mcp_default_safety"),
        ({"openai_models": "one-model"}, "openai_models"),
        ({"max_tool_rounds": 12.5}, "max_tool_rounds"),
    ],
)
async def test_a_bad_value_is_a_400_and_nothing_is_applied(body, key):
    before = {k: getattr(settings, k) for k in TOUCHED}
    async with _client() as client:
        resp = await client.post("/api/settings", json={**body, "llm_model": "other-model"})
    assert resp.status_code == 400
    assert key in resp.json()["detail"]
    assert {k: getattr(settings, k) for k in TOUCHED} == before


async def test_every_bad_key_is_named():
    async with _client() as client:
        resp = await client.post("/api/settings", json={"shell_timeout": 0, "ssl_mode": "none"})
    detail = resp.json()["detail"]
    assert resp.status_code == 400 and "shell_timeout" in detail and "ssl_mode" in detail


@pytest.mark.parametrize(
    "key, ceiling",
    [
        ("shell_timeout", 7200),
        ("rlm_timeout_seconds", 14_400),
        ("rlm_max_subcalls", 5000),
        ("max_tool_rounds", 5000),
        ("browser_timeout", 600),
        ("scout_timeout", 600),
    ],
)
def test_raised_ceilings(key, ceiling):
    from api.routers.health import _SETTING_BOUNDS

    assert _SETTING_BOUNDS[key][1] == ceiling


async def test_a_value_at_the_new_ceiling_saves():
    async with _client() as client:
        resp = await client.post("/api/settings", json={"shell_timeout": 1200})
    assert resp.status_code == 200 and "shell_timeout" in resp.json()["updated"]
    assert settings.shell_timeout == 1200
