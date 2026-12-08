"""Range checks for the cost and context settings, and clean catalog prices.

An out-of-range value for one of these settings is refused with a 400 that
names the range, before anything in the request is applied. Catalog prices
lose their float noise when built (0.09999999999999999 -> 0.1).
"""

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from config import settings

KEYS = {
    "paid_spend_alert_usd": (-0.01, 0, 25.5),
    "call_model_max_tokens": (0, 1, 200_000),
    "compaction_threshold": (0.96, 0.1, 0.95),
    "steer_interrupt_stream_after_s": (601, 0, 600),
    "skill_proposal_auto_apply_after_hours": (169, 0, 168),
    "context_critical_threshold": (0.49, 0.5, 0.99),
}


def _client():
    from api.routers import health

    app = FastAPI()
    app.include_router(health.router)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.fixture(autouse=True)
def _restore(monkeypatch):
    for key in KEYS:
        monkeypatch.setattr(settings, key, getattr(settings, key))
    monkeypatch.setattr(settings, "max_tool_rounds", settings.max_tool_rounds)


def test_retired_context_steps_are_not_settings():
    # view_prune_step and thinking_shed_step became constants in
    # core/context/compiler.py (2026-12-08); the Settings fields are gone.
    from config import Settings

    assert not hasattr(Settings(), "view_prune_step")
    assert not hasattr(Settings(), "thinking_shed_step")


@pytest.mark.parametrize("key", sorted(KEYS))
async def test_out_of_range_is_a_400_that_names_the_range(key):
    bad, _lo_ok, _hi_ok = KEYS[key]
    before = getattr(settings, key)
    before_rounds = settings.max_tool_rounds
    async with _client() as client:
        resp = await client.post("/api/settings", json={key: bad, "max_tool_rounds": 7})
    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert key in detail and "from" in detail
    assert getattr(settings, key) == before
    # Nothing in the request was applied.
    assert settings.max_tool_rounds == before_rounds


@pytest.mark.parametrize("key", sorted(KEYS))
async def test_in_range_values_are_saved(key):
    _bad, lo_ok, hi_ok = KEYS[key]
    async with _client() as client:
        for value in (lo_ok, hi_ok):
            resp = await client.post("/api/settings", json={key: value})
            assert resp.status_code == 200, resp.text
            assert key in resp.json()["updated"]
            assert getattr(settings, key) == pytest.approx(value)


@pytest.mark.parametrize("bad", ["lots", None, True, float("nan")])
async def test_non_numbers_are_refused(bad):
    async with _client() as client:
        resp = await client.post(
            "/api/settings", content=_json({"compaction_threshold": bad}), headers={"content-type": "application/json"}
        )
    assert resp.status_code == 400


async def test_whole_number_settings_refuse_fractions():
    async with _client() as client:
        resp = await client.post("/api/settings", json={"call_model_max_tokens": 100.5})
    assert resp.status_code == 400
    assert "whole number" in resp.json()["detail"]


async def test_schema_publishes_the_new_ranges():
    async with _client() as client:
        schema = (await client.get("/api/settings/schema")).json()
    fields = schema.get("fields", schema)
    entry = fields["compaction_threshold"]
    assert entry["min"] == 0.1 and entry["max"] == 0.95


def _json(obj):
    import json

    return json.dumps(obj, allow_nan=True)


@pytest.mark.parametrize(
    "per_token, expected",
    [
        ("0.0000001", 0.1),
        ("0.00000009999999999999999", 0.1),
        ("0.000003", 3.0),
        ("0.00000375", 3.75),
        ("0.0000000000123456", 0.00001235),
        ("0.0000000001234567", 0.0001235),
        ("0.00000000123456", 0.0012),
    ],
)
def test_catalog_prices_are_clean(per_token, expected):
    from core.llm import pricing

    p = pricing.prices_from_catalog([{"id": "m", "pricing": {"prompt": per_token, "completion": per_token}}])["m"]
    assert p["in"] == expected and p["out"] == expected
    assert repr(p["in"]) == repr(expected)


def test_clean_prices_keep_the_cost_math():
    from core.llm import pricing

    assert pricing._clean_price(0.09999999999999999) == 0.1
    assert pricing._clean_price(0.0) == 0.0
    assert pricing._clean_price(15.0) == 15.0


@pytest.mark.parametrize("raw", ["8192.0", 8192.0, "8192"])
async def test_whole_number_strings_are_saved_as_ints(raw):
    async with _client() as client:
        resp = await client.post("/api/settings", json={"call_model_max_tokens": raw})
    assert resp.status_code == 200
    assert "call_model_max_tokens" in resp.json()["updated"]
    assert settings.call_model_max_tokens == 8192 and isinstance(settings.call_model_max_tokens, int)
