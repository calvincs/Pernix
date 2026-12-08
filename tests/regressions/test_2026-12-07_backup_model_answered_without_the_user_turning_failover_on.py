"""Regression — 2026-12-07, the Backup model answered calls nobody sent to it.

Setting settings.fallback_model was enough for three code paths to call it on
their own after a provider error or timeout:

- the stream ladder's failover block (agent turns, workers, the final answer);
- ProviderRouter.chat -> _fallback_chat (every one-shot call, RLM included);
- chat_with_backup (compaction, titles, space suggestions).

Automatic failover is now the user's switch, settings.auto_backup_failover,
off by default. Off: the call is retried on the model that was asked for and
then its own error is returned. On: the old behaviour. An explicit choice,
like call_model's fallback_model argument, is not automatic failover.
"""

from __future__ import annotations

import pytest

from config import Settings
from core.llm.client import chat_with_backup
from core.llm.errors import FailoverError
from core.llm.router import ProviderRouter, auto_backup_enabled
from core.llm.stream_ladder import stream_with_failover
from core.llm.types import StreamEvent, StreamEventType
from tests.faux_provider import FauxProvider, StubRegistry, raise_connect, raise_status, respond

PRIMARY = "vendor/primary"
BACKUP = "paid/backup"


@pytest.fixture(autouse=True)
def _backup_configured(monkeypatch):
    monkeypatch.setattr("config.settings.fallback_model", BACKUP)
    monkeypatch.setattr("config.settings.local_llm_retry_window_s", 0)


@pytest.fixture(params=[False, True], ids=["off", "on"])
def toggle(request, monkeypatch):
    monkeypatch.setattr("config.settings.auto_backup_failover", request.param)
    return request.param


def test_the_default_is_off():
    assert Settings().auto_backup_failover is False


def test_the_switch_needs_a_backup_model(monkeypatch):
    monkeypatch.setattr("config.settings.auto_backup_failover", True)
    assert auto_backup_enabled() is True
    monkeypatch.setattr("config.settings.fallback_model", "")
    assert auto_backup_enabled() is False


async def test_the_schema_publishes_the_setting_as_a_bool_that_defaults_off():
    from api.routers.health import get_settings_schema

    schema = await get_settings_schema()
    rec = schema["fields"]["auto_backup_failover"]
    assert rec["type"] == "bool" and rec["default"] is False


# --- ProviderRouter.chat ------------------------------------------------------


def _router(primary_steps):
    router = ProviderRouter()
    primary = FauxProvider("openrouter", steps=primary_steps)
    backup = FauxProvider("openai", steps=[respond("backup says hi")])
    router._providers["openrouter"] = router._openrouter = primary
    router._providers["openai"] = router._openai = backup
    router.registry = StubRegistry({PRIMARY: "openrouter", BACKUP: "openai"})
    return router, primary, backup


@pytest.mark.parametrize("step", [raise_status(429, "rate limited"), raise_status(503, "overloaded"), raise_connect()])
async def test_router_chat(toggle, step):
    router, primary, backup = _router([step])
    if toggle:
        resp = await router.chat([{"role": "user", "content": "hi"}], model=PRIMARY)
        assert resp.model == BACKUP and len(backup.chat_calls) == 1
    else:
        with pytest.raises(FailoverError):
            await router.chat([{"role": "user", "content": "hi"}], model=PRIMARY)
        assert backup.chat_calls == []
    assert len(primary.chat_calls) == 1


# --- chat_with_backup -----------------------------------------------------------


async def test_chat_with_backup(toggle):
    calls: list[str] = []

    class _C:
        async def chat(self, *, model, **kw):
            calls.append(model)
            if model == PRIMARY:
                raise RuntimeError("500 from the model")
            return "backup answer"

    if toggle:
        assert await chat_with_backup(_C(), model=PRIMARY, messages=[]) == "backup answer"
        assert calls == [PRIMARY, BACKUP]
    else:
        with pytest.raises(RuntimeError, match="500 from the model"):
            await chat_with_backup(_C(), model=PRIMARY, messages=[])
        assert calls == [PRIMARY]


# --- the stream ladder ------------------------------------------------------------


class _StreamClient:
    def __init__(self, error: str):
        self.calls: list[str] = []
        self.error = error

    def has_capacity(self, model=""):
        return True

    def resolve_provider(self, model=""):
        return "openrouter"

    def is_self_hosted(self, model=""):
        return False

    def chat_stream(self, messages, **kwargs):
        model = kwargs["model"]
        self.calls.append(model)

        async def _gen():
            if model == BACKUP:
                yield StreamEvent(type=StreamEventType.TOKEN, content="backup answer")
                yield StreamEvent(type=StreamEventType.DONE)
            else:
                yield StreamEvent(type=StreamEventType.ERROR, error=self.error)

        return _gen()


async def _ladder(client, events):
    from db import models as db

    return await stream_with_failover(
        client=client,
        session_id=db.create_session(title="failover switch"),
        emit=events.append,
        messages=[{"role": "user", "content": "hi"}],
        base_messages=[{"role": "user", "content": "hi"}],
        static_prefix_chars=0,
        tools=None,
        model=PRIMARY,
        max_output_cap=0,
        goal_id=None,
        sched_created_at=0.0,
        sched_priority=0,
    )


async def test_stream_ladder_non_retryable_error(toggle):
    client, events = _StreamClient("401 Unauthorized"), []
    out = await _ladder(client, events)
    if toggle:
        assert out.error is None and out.model == BACKUP and out.tried_fallback
        assert client.calls == [PRIMARY, BACKUP]
    else:
        # The turn gets the provider's own error, on the model it asked for.
        assert out.error == "401 Unauthorized"
        assert out.model == PRIMARY and out.tried_fallback is False
        assert client.calls == [PRIMARY]
        assert not [e for e in events if e.get("type") == "stream.fallback"]


async def test_stream_ladder_retries_the_same_model_before_it_gives_up(toggle, monkeypatch):
    waits: list[float] = []

    async def _sleep(s):
        waits.append(s)

    monkeypatch.setattr("core.llm.stream_ladder.asyncio.sleep", _sleep)
    client, events = _StreamClient("503 Service Unavailable"), []
    out = await _ladder(client, events)
    retries = [e for e in events if e.get("type") == "stream.retry"]
    assert len(retries) == 3 and len(waits) == 3
    assert client.calls[:4] == [PRIMARY] * 4
    if toggle:
        assert client.calls == [PRIMARY] * 4 + [BACKUP] and out.error is None
    else:
        assert client.calls == [PRIMARY] * 4
        assert out.error == "503 Service Unavailable" and out.tried_fallback is False


# --- explicit choices are not automatic failover ----------------------------------


def test_call_model_with_an_explicit_fallback_still_works_with_the_switch_off(monkeypatch):
    import asyncio
    import threading
    from unittest.mock import MagicMock

    import core.llm.client as llm_client
    from core.extensions.model_mgmt import call_model

    monkeypatch.setattr("config.settings.auto_backup_failover", False)
    fake = MagicMock()
    fake.router.registry.resolve_model_id = lambda m: m
    fake.router.registry.get_model_info = lambda m: MagicMock()
    calls: list[str] = []

    async def chat(messages, model="", max_tokens=0, **_kw):
        calls.append(model)
        resp = MagicMock()
        resp.content, resp.model, resp.provider = ("" if model == "a/primary" else "the answer"), model, "test"
        return resp

    async def list_models():
        return []

    fake.chat, fake.list_models = chat, list_models
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: fake)
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    try:
        out = call_model("a/primary", "q", fallback_model="b/chosen", _context={"_loop": loop})
    finally:
        loop.call_soon_threadsafe(loop.stop)
    assert calls == ["a/primary", "b/chosen"] and "the answer" in out


def test_the_privacy_report_lists_the_backup_only_while_the_switch_is_on(toggle, monkeypatch):
    from core import egress

    monkeypatch.setattr(egress, "_model_endpoint", lambda role, name: {"role": role, "name": name, "local": True})
    monkeypatch.setattr("config.settings.embedding_model", "")
    report = egress.privacy_report("")
    roles = [e.get("role") for e in report.get("endpoints", [])]
    assert ("fallback model" in roles) is toggle
