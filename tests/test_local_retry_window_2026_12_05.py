"""A self-hosted model server that restarts is waited for, not paid around.

A model reload on the local server takes about a minute. The stream ladder
retried for 30 s in total and did not retry a stream broken mid-response at
all, and one-shot chat() never retried, so every reload sent work to the paid
backup model. A self-hosted primary is now retried with backoff for
`local_llm_retry_window_s` before the fallback; hosted providers keep the old
ladder. No test here really sleeps: the clock and the sleep are faked.
"""

from __future__ import annotations

import asyncio
import types

import httpx
import pytest

from core.llm import router as router_mod
from core.llm import stream_ladder
from core.llm.client import LLMClient
from core.llm.errors import FailoverError, FailoverReason
from core.llm.router import ProviderRouter
from core.llm.stream_ladder import STREAM_BACKOFFS, stream_with_failover
from core.llm.types import StreamEvent, StreamEventType
from tests.faux_provider import FauxProvider, StubRegistry, raise_connect, raise_status, respond

PRIMARY = "local/model"
BACKUP = "paid/model"
WINDOW = 90


class _Clock:
    """Fake monotonic clock; the fake sleep advances it."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def _install_clock(monkeypatch, module, clock: _Clock, sleep=None):
    fake_time = types.SimpleNamespace(monotonic=clock.monotonic)
    fake_asyncio = types.SimpleNamespace(
        sleep=sleep or clock.sleep,
        to_thread=asyncio.to_thread,
        CancelledError=asyncio.CancelledError,
        get_running_loop=asyncio.get_running_loop,
    )
    monkeypatch.setattr(module, "time", fake_time)
    monkeypatch.setattr(module, "asyncio", fake_asyncio)


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setattr("config.settings.local_llm_retry_window_s", WINDOW)
    monkeypatch.setattr("config.settings.fallback_model", BACKUP)
    monkeypatch.setattr("config.settings.auto_backup_failover", True)
    c = _Clock()
    _install_clock(monkeypatch, stream_ladder, c)
    _install_clock(monkeypatch, router_mod, c)
    return c


def test_setting_defaults_to_90_seconds():
    from config import Settings

    assert Settings().local_llm_retry_window_s == 90
    assert Settings().image_token_patch_px == 28
    assert Settings().token_estimate_factors == {}
    assert Settings().token_usage_retention_days == 400


# ---------------------------------------------------------------------------
# Stream ladder
# ---------------------------------------------------------------------------

_OK = [
    StreamEvent(type=StreamEventType.TOKEN, content="answer"),
    StreamEvent(type=StreamEventType.DONE, finish_reason="stop"),
]


class _Client:
    """Scripted stream client. A script step is an event list, or an
    exception to raise when the stream opens."""

    def __init__(self, script, *, self_hosted=(PRIMARY,), default=None):
        self.script = list(script)
        self.default = default
        self.self_hosted = set(self_hosted)
        self.calls: list[str] = []

    def has_capacity(self, model=""):
        return True

    def resolve_provider(self, model=""):
        return "ollama"

    def is_self_hosted(self, model=""):
        return model in self.self_hosted

    def chat_stream(self, messages, **kwargs):
        model = kwargs["model"]
        self.calls.append(model)
        step = self.script.pop(0) if self.script else self.default
        if model == BACKUP:
            step = _OK

        async def _gen():
            if isinstance(step, BaseException):
                raise step
            for e in step:
                yield e

        return _gen()


async def _run(client, **overrides):
    from db import models as db

    events: list[dict] = []
    kwargs = dict(
        client=client,
        session_id=db.create_session(title="local-window"),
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
    kwargs.update(overrides)
    out = await stream_with_failover(**kwargs)
    return out, events


def _refused():
    return FailoverError(FailoverReason.UNKNOWN, "OpenAI ConnectError: Connection refused")


async def test_local_5xx_then_success_within_window_never_falls_back(clock):
    script = [_refused()] * 3 + [FailoverError(FailoverReason.OVERLOADED, "OpenAI 503: loading")] * 2 + [_OK]
    client = _Client(script)
    out, events = await _run(client)
    assert out.error is None and out.content == "answer"
    assert out.model == PRIMARY and not out.tried_fallback
    assert BACKUP not in client.calls
    assert clock.sleeps == [2, 4, 8, 15, 15]
    retries = [e for e in events if e["type"] == "stream.retry"]
    assert len(retries) == 5 and all(e.get("local") for e in retries)


async def test_local_down_past_window_falls_back_once(clock):
    client = _Client([], default=_refused())
    out, events = await _run(client)
    assert out.error is None and out.model == BACKUP and out.tried_fallback
    assert client.calls.count(BACKUP) == 1
    # The window, not the window plus the old 30 s ladder on top.
    assert WINDOW <= sum(clock.sleeps) <= WINDOW + max(router_mod.LOCAL_RETRY_BACKOFFS)
    assert any(e["type"] == "stream.fallback" for e in events)


async def test_stream_broken_mid_response_is_retried_locally(clock):
    broken = FailoverError(FailoverReason.UNKNOWN, "OpenAI stream RemoteProtocolError: peer closed connection")
    client = _Client([broken, _OK])
    out, _ = await _run(client)
    assert out.error is None and out.model == PRIMARY
    assert client.calls == [PRIMARY, PRIMARY]


async def test_stream_error_event_after_partial_output_is_retried_locally(clock):
    partial = [
        StreamEvent(type=StreamEventType.TOKEN, content="half"),
        StreamEvent(type=StreamEventType.ERROR, error="ReadError: connection dropped"),
    ]
    client = _Client([partial, _OK])
    out, events = await _run(client)
    assert out.error is None and out.content == "answer" and out.model == PRIMARY
    assert any(e["type"] == "stream.reset" for e in events)


async def test_hosted_primary_keeps_the_plain_ladder(clock):
    hosted_503 = FailoverError(FailoverReason.OVERLOADED, "openrouter 503: busy")
    client = _Client([], default=hosted_503, self_hosted=())
    out, _ = await _run(client)
    assert out.model == BACKUP
    assert clock.sleeps == list(STREAM_BACKOFFS)


async def test_hosted_stream_break_still_falls_back_at_once(clock):
    broken = FailoverError(FailoverReason.UNKNOWN, "OpenAI stream RemoteProtocolError: peer closed connection")
    client = _Client([], default=broken, self_hosted=())
    out, _ = await _run(client)
    assert out.model == BACKUP and clock.sleeps == []


async def test_a_400_on_a_local_server_does_not_wait(clock):
    bad = FailoverError(FailoverReason.FORMAT_ERROR, "OpenAI 400: bad request")
    client = _Client([], default=bad)
    out, _ = await _run(client)
    assert out.model == BACKUP and clock.sleeps == []


async def test_window_zero_restores_the_plain_ladder(clock, monkeypatch):
    monkeypatch.setattr("config.settings.local_llm_retry_window_s", 0)
    client = _Client([], default=_refused())
    out, _ = await _run(client)
    assert out.model == BACKUP
    assert clock.sleeps == list(STREAM_BACKOFFS)


async def test_cancel_during_the_wait_stops_without_fallback(clock, monkeypatch):
    entered = asyncio.Event()

    async def blocking_sleep(seconds):
        entered.set()
        await asyncio.Event().wait()  # never set: only a cancel ends it

    _install_clock(monkeypatch, stream_ladder, clock, sleep=blocking_sleep)
    client = _Client([], default=_refused())
    task = asyncio.ensure_future(_run(client))
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert client.calls == [PRIMARY]


# ---------------------------------------------------------------------------
# One-shot chat through the real router
# ---------------------------------------------------------------------------


def _router(primary_steps, *, self_hosted=True, primary_provider="openai"):
    router = ProviderRouter()
    primary = FauxProvider(primary_provider, steps=primary_steps)
    primary.self_hosted = self_hosted
    backup = FauxProvider("openrouter", steps=[respond("backup")])
    router._providers[primary_provider] = primary
    router._providers["openrouter"] = router._openrouter = backup
    if primary_provider == "openai":
        router._openai = primary
    router.registry = StubRegistry({PRIMARY: primary_provider, BACKUP: "openrouter"})
    return router, primary, backup


def test_is_self_hosted_follows_the_provider():
    router, _, _ = _router([])
    assert router.is_self_hosted(PRIMARY) is True
    assert router.is_self_hosted(BACKUP) is False
    hosted, _, _ = _router([], self_hosted=False)
    assert hosted.is_self_hosted(PRIMARY) is False
    client = LLMClient()
    client.router = router
    assert client.is_self_hosted(PRIMARY) is True


async def test_router_chat_retries_a_local_server_before_fallback(clock):
    router, primary, backup = _router([raise_connect(), raise_status(503), respond("local")])
    resp = await router.chat([{"role": "user", "content": "hi"}], model=PRIMARY)
    assert resp.content == "local"
    assert len(primary.chat_calls) == 3 and backup.chat_calls == []
    assert clock.sleeps == [2, 4]


async def test_router_chat_falls_back_after_the_window(clock):
    router, primary, backup = _router([raise_connect()] * 50)
    resp = await router.chat([{"role": "user", "content": "hi"}], model=PRIMARY)
    assert resp.content == "backup"
    assert len(backup.chat_calls) == 1
    assert sum(clock.sleeps) == pytest.approx(WINDOW)


async def test_router_chat_hosted_provider_falls_back_at_once(clock):
    router, primary, backup = _router([raise_connect()], self_hosted=False)
    resp = await router.chat([{"role": "user", "content": "hi"}], model=PRIMARY)
    assert resp.content == "backup"
    assert len(primary.chat_calls) == 1 and clock.sleeps == []


async def test_router_chat_does_not_wait_on_a_400(clock):
    router, primary, backup = _router([raise_status(400, "bad request")])
    with pytest.raises(FailoverError):
        await router.chat([{"role": "user", "content": "hi"}], model=PRIMARY)
    assert len(primary.chat_calls) == 1 and clock.sleeps == []


async def test_router_chat_cancel_during_the_wait_releases_the_slot(clock, monkeypatch):
    entered = asyncio.Event()

    async def blocking_sleep(seconds):
        entered.set()
        await asyncio.Event().wait()

    _install_clock(monkeypatch, router_mod, clock, sleep=blocking_sleep)
    router, primary, backup = _router([raise_connect()] * 5)
    sem = router.get_semaphore(primary)
    free = sem.available
    task = asyncio.ensure_future(router.chat([{"role": "user", "content": "hi"}], model=PRIMARY))
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert backup.chat_calls == []
    assert sem.available == free


def test_outage_classification():
    assert router_mod.is_local_outage_error(httpx.ConnectError("x"))
    assert router_mod.is_local_outage_error(httpx.RemoteProtocolError("peer closed"))
    assert not router_mod.is_local_outage_error(FailoverError(FailoverReason.AUTH, "OpenAI 401: no"))
    assert not router_mod.is_local_outage_error(ValueError("500"))


async def test_the_local_wait_reports_activity(clock):
    """A worker waiting out the window must not read as stalled."""
    ticks: list[float] = []
    client = _Client([_refused(), _refused(), _OK])
    out, _ = await _run(client, on_activity=lambda: ticks.append(clock.now))
    assert out.error is None and out.model == PRIMARY
    # The failed attempts stream no events, so ticks before the last wait
    # ends (clock 1000 + 2 + 4) can only come from the wait itself.
    assert [t for t in ticks if t < 1006] == [1000, 1002]


async def test_router_chat_does_not_rerun_a_read_timeout(clock):
    """A slow but healthy server is not an outage: no re-run with the slot held."""

    class _Slow(FauxProvider):
        async def chat(self, messages, **kwargs):
            self.chat_calls.append(kwargs)
            raise httpx.ReadTimeout("read timed out")

    router, _, backup = _router([])
    slow = _Slow("openai")
    slow.self_hosted = True
    router._providers["openai"] = router._openai = slow
    with pytest.raises(httpx.ReadTimeout):
        await router.chat([{"role": "user", "content": "hi"}], model=PRIMARY)
    assert len(slow.chat_calls) == 1 and clock.sleeps == []


def test_timeouts_count_as_an_outage_only_when_connecting():
    assert not router_mod.is_local_outage_error(httpx.ReadTimeout("x"))
    assert not router_mod.is_local_outage_error(httpx.PoolTimeout("x"))
    assert router_mod.is_local_outage_error(httpx.ConnectTimeout("x"))
    assert not router_mod.is_local_outage_error(FailoverError(FailoverReason.TIMEOUT, "OpenAI stream ReadTimeout: "))
    assert router_mod.is_local_outage_error(FailoverError(FailoverReason.TIMEOUT, "OpenAI stream ConnectTimeout: "))


async def test_stream_read_timeout_keeps_the_plain_ladder(clock):
    slow = FailoverError(FailoverReason.TIMEOUT, "OpenAI stream ReadTimeout: ")
    client = _Client([], default=slow)
    out, events = await _run(client)
    assert out.model == BACKUP
    assert clock.sleeps == list(STREAM_BACKOFFS)
    assert not any(e.get("local") for e in events)
