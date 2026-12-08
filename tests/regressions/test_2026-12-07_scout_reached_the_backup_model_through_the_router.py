"""Regression — 2026-12-07: the scout could still reach the Backup model.

The scout's own fallback-model block was removed, but its model calls go
through ProviderRouter.chat, which retries a failed one-shot request on
settings.fallback_model when the primary sits on a remote-style provider:
a 429, a 5xx, a provider timeout or a refused connection on the scout's
model was answered by the Backup model after all. The scout's calls now run
inside router.no_backup(), where the router raises the provider's own error
instead, and the scout ends in its deterministic report.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from config import settings
from core.llm.errors import FailoverError
from core.llm.router import ProviderRouter, no_backup
from core.scout.report import SessionBrief
from tests.faux_provider import FauxProvider, StubRegistry, raise_connect, raise_status, respond

PRIMARY = "vendor/local-model"
BACKUP = "paid/backup-model"


def _router(primary_steps):
    router = ProviderRouter()
    primary = FauxProvider("openai", steps=primary_steps)
    backup = FauxProvider("openrouter", steps=[respond("backup says hi")])
    router._providers["openai"] = router._openai = primary
    router._providers["openrouter"] = router._openrouter = backup
    router.registry = StubRegistry({PRIMARY: "openai", BACKUP: "openrouter"})
    return router, primary, backup


@pytest.fixture(autouse=True)
def _backup_configured(monkeypatch):
    monkeypatch.setattr(settings, "fallback_model", BACKUP)
    monkeypatch.setattr(settings, "auto_backup_failover", True)
    monkeypatch.setattr(settings, "local_llm_retry_window_s", 0)


@pytest.mark.parametrize("step", [raise_status(429, "rate limited"), raise_status(503, "busy"), raise_connect()])
async def test_no_backup_scope_raises_the_primary_error(step):
    router, primary, backup = _router([step])
    with no_backup():
        with pytest.raises(FailoverError):
            await router.chat([{"role": "user", "content": "hi"}], model=PRIMARY)
    assert len(primary.chat_calls) == 1
    assert backup.chat_calls == []


async def test_outside_the_scope_the_router_fails_over_as_before():
    router, primary, backup = _router([raise_status(429, "rate limited")])
    resp = await router.chat([{"role": "user", "content": "hi"}], model=PRIMARY)
    assert resp.content == "backup says hi"
    assert len(backup.chat_calls) == 1


async def test_the_scout_call_never_reaches_the_backup_model(monkeypatch):
    """The real scout loop over a real router whose primary answers 503."""
    from core.scout.runner import _run_scout_llm

    router, primary, backup = _router([raise_status(503, "busy")] * 6)

    class _Client:
        def __init__(self):
            self.router = router
            self.has_capacity = MagicMock(return_value=True)

        async def chat(self, messages, tools=None, model="", **_kw):
            return await router.chat(messages, tools=tools, model=model or PRIMARY)

    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: _Client())
    monkeypatch.setattr("core.memory.store.get_memory_store", lambda: None)
    monkeypatch.setattr("db.models.search_messages_fts", lambda *a, **kw: [])
    monkeypatch.setattr(settings, "background_model", PRIMARY)
    monkeypatch.setattr(settings, "llm_model", PRIMARY)
    monkeypatch.setattr(settings, "scout_max_rounds", 1)

    try:
        report = await _run_scout_llm("count the errors in log.txt", SessionBrief(session_id="s", is_fresh=True))
    except Exception:  # noqa: BLE001 — the caller turns a raise into the deterministic report
        report = None

    assert primary.chat_calls, "the scout did call its own model"
    assert backup.chat_calls == [], "and never the Backup model"
    assert report is None or report.from_fallback
