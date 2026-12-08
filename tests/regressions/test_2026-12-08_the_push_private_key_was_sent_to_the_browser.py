"""Regression — 2026-12-08, the push private key was sent to the browser.

vapid_private_key was not in health._REDACTED_FIELDS, so GET /api/settings
returned the Web Push signing key to every client. It is now redacted (and
so left out of the schema). Sending a push reads the attribute, not the API.
"""

from __future__ import annotations

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient


def _client():
    from api.routers import health

    app = FastAPI()
    app.include_router(health.router)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_get_settings_leaves_the_private_key_out(monkeypatch):
    monkeypatch.setattr("config.settings.vapid_private_key", "private-test-key")
    monkeypatch.setattr("config.settings.vapid_public_key", "public-test-key")
    async with _client() as client:
        resp = await client.get("/api/settings")
        schema = (await client.get("/api/settings/schema")).json()["fields"]
    assert "vapid_private_key" not in resp.json()
    assert "private-test-key" not in resp.text
    assert resp.json()["vapid_public_key"] == "public-test-key"
    assert "vapid_private_key" not in schema


def test_push_still_reads_the_attribute():
    import inspect

    from core import push

    assert "settings.vapid_private_key" in inspect.getsource(push)
