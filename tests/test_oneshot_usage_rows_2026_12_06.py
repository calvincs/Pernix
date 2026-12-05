"""One-shot model calls book their tokens to token_usage, in one place.

Only the stream ladder and compaction wrote usage rows, so scout, reflect,
titles, call_model and RLM sub-calls spent tokens (and money, on a paid
model) that no row showed. LLMClient.chat now books every successful call,
tagged with where it came from.
"""

from __future__ import annotations

import asyncio
import threading

import pytest

from core.llm.client import LLMClient, _caller_source
from core.llm.types import ChatResponse, TokenUsage


class _Registry:
    def resolve_model_id(self, m):
        return m

    def get_model_info(self, m):
        return object()

    def resolve_provider(self, m):
        return "fake"


class _Router:
    def __init__(self, content="answer", usage=None, model=None, finish="stop", fail=False):
        self.registry = _Registry()
        self.kwargs = []
        self._content, self._usage, self._model, self._finish = content, usage, model, finish

    async def chat(self, messages, **kwargs):
        self.kwargs.append(kwargs)
        return ChatResponse(
            content=self._content,
            tool_calls=None,
            usage=self._usage if self._usage is not None else TokenUsage(100, 20, 120),
            model=self._model or kwargs.get("model", ""),
            provider="fake",
            finish_reason=self._finish,
        )


def _client(**kw) -> LLMClient:
    client = LLMClient.__new__(LLMClient)
    client.router = _Router(**kw)
    return client


def _rows(sid=None):
    from db.database import connect_sessions

    with connect_sessions() as conn:
        if sid is None:
            q = conn.execute("SELECT * FROM token_usage ORDER BY id")
        else:
            q = conn.execute("SELECT * FROM token_usage WHERE session_id = ? ORDER BY id", (sid,))
        return [dict(r) for r in q.fetchall()]


async def _call_from(module: str, client, **kw):
    """Run client.chat from a function that lives in `module`."""
    scope = {"__name__": module, "client": client}
    exec("async def call(**kw):\n    return await client.chat([{'role': 'user', 'content': 'hi'}], **kw)\n", scope)
    return await scope["call"](**kw)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "module,source",
    [
        ("core.scout.runner", "scout"),
        ("core.reflect", "reflect"),
        ("sessions.hooks", "title"),
        ("core.other", "oneshot"),
    ],
)
async def test_a_call_books_one_row_with_the_inferred_source(module, source):
    from db import models as db

    sid = db.create_session()
    resp = await _call_from(module, _client(), model="some-model", session_id=sid)
    [row] = _rows(sid)
    assert row["source"] == source
    assert (row["prompt_tokens"], row["completion_tokens"], row["total_tokens"]) == (100, 20, 120)
    assert row["model"] == "some-model" and row["routing_reason"] == "selected"
    assert resp.usage_recorded is True


def test_module_table_names_rlm_and_call_model():
    scope = {"__name__": "core.extensions.rlm", "f": _caller_source}
    exec("def g():\n    return f(1)\n", scope)
    assert scope["g"]() == "rlm"
    scope["__name__"] = "core.extensions.model_mgmt"
    exec("def g():\n    return f(1)\n", scope)
    assert scope["g"]() == "call_model"


@pytest.mark.asyncio
async def test_explicit_source_wins_and_a_served_backup_is_a_failover():
    from db import models as db

    sid = db.create_session()
    client = _client(model="backup-model")
    await _call_from("core.scout.runner", client, model="asked-model", session_id=sid, usage_source="rlm")
    [row] = _rows(sid)
    assert row["source"] == "rlm"
    assert row["model"] == "backup-model" and row["requested_model"] == "asked-model"
    assert row["routing_reason"] == "automatic_failover"
    assert client.router.kwargs[0]["_usage_source"] == "rlm"


@pytest.mark.asyncio
async def test_no_usage_means_no_row_and_no_error():
    from db import models as db

    sid = db.create_session()
    resp = await _client(usage=TokenUsage()).chat([], model="m", session_id=sid)
    assert _rows(sid) == [] and resp.usage_recorded is False


@pytest.mark.asyncio
async def test_an_incognito_turn_without_a_session_id_books_to_its_root():
    from core import incognito
    from db import models as db

    root = db.create_session(incognito=True)
    with incognito.scope(root):
        await _client().chat([], model="m")
    [row] = _rows(root)
    assert row["source"] == "oneshot"


@pytest.mark.asyncio
async def test_background_work_books_to_no_session():
    await _client().chat([], model="m")
    [row] = _rows()
    assert row["session_id"] is None


@pytest.mark.asyncio
async def test_a_db_error_does_not_fail_the_call(monkeypatch):
    def boom(**kw):
        raise RuntimeError("disk full")

    monkeypatch.setattr("db.models.add_token_usage", boom)
    resp = await _client().chat([], model="m", session_id="x")
    assert resp.content == "answer" and resp.usage_recorded is False


# call_model ----------------------------------------------------------------


@pytest.fixture
def loop():
    lp = asyncio.new_event_loop()
    threading.Thread(target=lp.run_forever, daemon=True).start()
    yield lp
    lp.call_soon_threadsafe(lp.stop)


def test_call_model_books_a_call_model_row_on_the_session(monkeypatch, loop):
    import core.llm.client as llm_client
    from core.extensions.model_mgmt import call_model
    from db import models as db

    monkeypatch.setattr("config.settings.call_model_max_tokens", 1234)
    client = _client()
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: client)
    sid = db.create_session()
    out = call_model("vendor/m", "q", _context={"_loop": loop, "session_id": sid})
    assert out.startswith("[vendor/m via fake")
    [row] = _rows(sid)
    assert row["source"] == "call_model"
    assert client.router.kwargs[0]["max_tokens"] == 1234


def test_call_model_empty_body_names_finish_reason_and_counts(monkeypatch, loop):
    import core.llm.client as llm_client
    from core.extensions.model_mgmt import call_model

    client = _client(content="", usage=TokenUsage(900, 8192, 9092), finish="length")
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: client)
    out = call_model("vendor/m", "q", _context={"_loop": loop})
    assert "empty response (finish_reason=length, prompt=900, completion=8192)" in out
    assert "output budget went to reasoning" in out
