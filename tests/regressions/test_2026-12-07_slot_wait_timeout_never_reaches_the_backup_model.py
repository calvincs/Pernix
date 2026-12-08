"""Regression — 2026-12-07, a slot-wait timeout reached the Backup model.

Besides the scout, two more paths turned "timed out waiting for a local
slot" into a call on settings.fallback_model:

- chat_with_backup caught every Exception, LLMConcurrencyError included,
  and retried on Backup;
- stream_with_failover turned it into an error string that matched no
  retry marker and so failed over.

The model never ran in either case, so there is nothing to fail over from,
and the harness never switches models on its own. The router itself does
not fail over: the acquire raises before its try block.
"""

from __future__ import annotations

import pytest

from core.llm.client import chat_with_backup
from core.llm.router import ProviderRouter
from core.llm.semaphore import LLMConcurrencyError, LLMSlotWaitTimeout
from core.llm.stream_ladder import stream_with_failover
from tests.faux_provider import FauxProvider, StubRegistry, respond

PRIMARY = "local/model"
BACKUP = "paid/model"


@pytest.fixture(autouse=True)
def _backup(monkeypatch):
    monkeypatch.setattr("config.settings.fallback_model", BACKUP)
    monkeypatch.setattr("config.settings.auto_backup_failover", True)


async def test_chat_with_backup_reraises_a_slot_wait_timeout():
    calls: list[str] = []

    class _C:
        async def chat(self, *, model, **kw):
            calls.append(model)
            raise LLMSlotWaitTimeout("Gave up after 600s waiting for an LLM slot")

    with pytest.raises(LLMConcurrencyError):
        await chat_with_backup(_C(), model=PRIMARY, messages=[])
    assert calls == [PRIMARY]


async def test_chat_with_backup_still_retries_a_model_failure():
    calls: list[str] = []

    class _C:
        async def chat(self, *, model, **kw):
            calls.append(model)
            if model == PRIMARY:
                raise RuntimeError("500 from the model")
            return "ok"

    assert await chat_with_backup(_C(), model=PRIMARY, messages=[]) == "ok"
    assert calls == [PRIMARY, BACKUP]


class _StreamClient:
    def __init__(self):
        self.calls: list[str] = []

    def has_capacity(self, model=""):
        return True

    def resolve_provider(self, model=""):
        return "ollama"

    def is_self_hosted(self, model=""):
        return True

    def chat_stream(self, messages, **kwargs):
        self.calls.append(kwargs["model"])

        async def _gen():
            raise LLMConcurrencyError("Timed out after 30s waiting for LLM slot (4 still waiting, 0/3 free)")
            yield  # pragma: no cover

        return _gen()


async def test_stream_ladder_does_not_fail_over_on_a_slot_wait_timeout():
    from db import models as db

    client = _StreamClient()
    events: list[dict] = []
    out = await stream_with_failover(
        client=client,
        session_id=db.create_session(title="slot-wait stream"),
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
    assert out.error and "waiting for LLM slot" in out.error
    assert out.tried_fallback is False
    assert client.calls == [PRIMARY]
    assert not [e for e in events if e.get("type") == "stream.fallback"]


async def test_router_chat_raises_without_falling_back(monkeypatch):
    router = ProviderRouter()
    primary = FauxProvider("openai", steps=[respond("local")])
    backup = FauxProvider("openrouter", steps=[respond("backup")])
    router._providers["openai"] = router._openai = primary
    router._providers["openrouter"] = router._openrouter = backup
    router.registry = StubRegistry({PRIMARY: "openai", BACKUP: "openrouter"})

    async def _timeout(*a, **k):
        raise LLMConcurrencyError("Timed out after 30s waiting for LLM slot")

    monkeypatch.setattr(router, "_acquire_timed", _timeout)
    fell_back = []

    async def _fb(*a, **k):
        fell_back.append(1)

    monkeypatch.setattr(router, "_fallback_chat", _fb)
    with pytest.raises(LLMConcurrencyError):
        await router.chat([{"role": "user", "content": "hi"}], model=PRIMARY)
    assert fell_back == [] and primary.chat_calls == [] and backup.chat_calls == []
