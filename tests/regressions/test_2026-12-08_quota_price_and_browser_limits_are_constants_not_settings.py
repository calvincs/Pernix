"""The quota cooldown, price refresh age and browser idle close are constants (2026-12-08).

`provider_quota_cooldown_s`, `model_price_refresh_hours` and
`browser_session_idle_s` were settings nobody tuned. They are now module
constants with the same values, read at call time, and the code no longer
reads the settings.
"""

from __future__ import annotations

import re
import time
import types
from pathlib import Path

import core.extensions.web.browser_session as browser_session
import core.llm.pricing as pricing
import core.llm.stream_ladder as stream_ladder

ROOT = Path(__file__).resolve().parents[2]
SITES = {
    "core/llm/stream_ladder.py": "provider_quota_cooldown_s",
    "core/llm/pricing.py": "model_price_refresh_hours",
    "core/extensions/web/browser_session.py": "browser_session_idle_s",
}


def test_constants_keep_the_old_values():
    assert stream_ladder.PROVIDER_QUOTA_COOLDOWN_S == 600
    assert pricing.MODEL_PRICE_REFRESH_HOURS == 24
    assert browser_session.SESSION_IDLE_S == 900


def test_source_no_longer_reads_the_settings():
    for rel, key in SITES.items():
        text = (ROOT / rel).read_text()
        assert not re.search(rf"settings\.{key}\b|getattr\(\s*\w*settings\w*,\s*[\"']{key}[\"']", text), rel


def test_quota_block_reads_the_module_constant(monkeypatch):
    monkeypatch.setattr(stream_ladder, "_quota_block_until", {})
    monkeypatch.setattr(stream_ladder, "PROVIDER_QUOTA_COOLDOWN_S", 0)
    stream_ladder._note_quota_block("m")
    assert "m" not in stream_ladder._quota_block_until
    monkeypatch.setattr(stream_ladder, "PROVIDER_QUOTA_COOLDOWN_S", 30)
    stream_ladder._note_quota_block("m")
    assert 25 < stream_ladder._quota_block_until["m"] - time.monotonic() <= 30


async def test_price_refresh_age_reads_the_module_constant(monkeypatch):
    async def refresh():
        return True

    provider = types.SimpleNamespace(available=True, refresh_catalog=refresh)
    client = types.SimpleNamespace(router=types.SimpleNamespace(_openrouter=provider))
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: client)
    monkeypatch.setattr(pricing, "_last_failed_at", 0.0)
    monkeypatch.setattr(pricing, "disk_age_hours", lambda: 5.0)
    monkeypatch.setattr("config.settings.model_price_auto_fetch", True, raising=False)
    assert await pricing.maybe_refresh() is False  # 5 h < 24 h
    monkeypatch.setattr(pricing, "MODEL_PRICE_REFRESH_HOURS", 1)
    assert await pricing.maybe_refresh() is True


async def test_browser_idle_close_reads_the_module_constant(monkeypatch):
    closed = []

    async def close_one(pid):
        closed.append(pid)

    monkeypatch.setattr(browser_session, "_close_one", close_one)
    monkeypatch.setattr(browser_session, "_pages", {"p1": types.SimpleNamespace(last_used=time.monotonic() - 100)})
    await browser_session._sweep_idle()
    assert closed == []  # 100 s < 900 s
    monkeypatch.setattr(browser_session, "SESSION_IDLE_S", 50)
    await browser_session._sweep_idle()
    assert closed == ["p1"]
