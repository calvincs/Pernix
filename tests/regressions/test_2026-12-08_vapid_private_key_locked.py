"""Regression — 2026-12-08, the Web Push key pair was writable through the settings API.

vapid_private_key was hidden from GET but not locked, so a POST to
/api/settings could replace the server's push signing key; vapid_public_key
had no legitimate writer either. Both are now locked. core/push.py fills them
at first boot by setting the attributes directly, so the lock does not stop
generation. The public key stays visible in GET.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from config import settings


def _client():
    from api.routers import health

    app = FastAPI()
    app.include_router(health.router)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.fixture(autouse=True)
def _restore(monkeypatch):
    for key in ["vapid_private_key", "vapid_public_key", "llm_model"]:
        monkeypatch.setattr(settings, key, getattr(settings, key))


def test_the_private_key_is_locked_and_redacted():
    from api.routers.health import _LOCKED_FIELDS, _REDACTED_FIELDS

    assert "vapid_private_key" in _LOCKED_FIELDS
    assert "vapid_private_key" in _REDACTED_FIELDS


@pytest.mark.parametrize("key", ["vapid_private_key", "vapid_public_key"])
async def test_a_post_is_a_400_and_nothing_is_applied(key):
    settings.vapid_private_key = "priv-before"
    settings.vapid_public_key = "pub-before"
    model = settings.llm_model
    async with _client() as client:
        resp = await client.post("/api/settings", json={key: "x", "llm_model": "other-model"})
    assert resp.status_code == 400
    assert key in resp.json()["detail"]
    assert settings.vapid_private_key == "priv-before"
    assert settings.vapid_public_key == "pub-before"
    assert settings.llm_model == model


async def test_the_private_key_is_absent_from_get_and_schema():
    settings.vapid_private_key = "priv-secret"
    settings.vapid_public_key = "pub-visible"
    async with _client() as client:
        body = (await client.get("/api/settings")).json()
        fields = (await client.get("/api/settings/schema")).json()["fields"]
    assert "vapid_private_key" not in body
    assert "priv-secret" not in str(body)
    assert "vapid_private_key" not in fields
    # The public key is public: still shown, but marked locked.
    assert body.get("vapid_public_key") == "pub-visible"
    assert fields["vapid_public_key"]["locked"] is True


def test_first_boot_generation_still_fills_both_keys(monkeypatch):
    from core import push

    settings.vapid_private_key = ""
    settings.vapid_public_key = ""
    monkeypatch.setattr(type(settings), "save", lambda self, *a, **k: None, raising=False)
    push.generate_vapid_keys()
    assert settings.vapid_private_key and settings.vapid_public_key
