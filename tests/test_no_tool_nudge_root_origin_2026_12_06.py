"""The "no tool ran this turn" nudge is for turns the user started.

A turn opened by a worker notification, a worker resume or a schedule
restates work an earlier turn did. Nudging it produced a pointless round and
a reply that apologised for work that was in fact done.
"""

import json

import pytest

from core.agent import _turn_root_is_from_user, run_agent
from core.llm.types import StreamEvent, StreamEventType, TokenUsage
from sessions.state import AgentSession

NUDGE = "No tool ran this turn"


def _claim() -> list[StreamEvent]:
    return [
        StreamEvent(type=StreamEventType.TOKEN, content="I fixed the parser and verified the suite."),
        StreamEvent(type=StreamEventType.USAGE, usage=TokenUsage(prompt_tokens=10, completion_tokens=5)),
        StreamEvent(type=StreamEventType.DONE, finish_reason="stop"),
    ]


def _plain() -> list[StreamEvent]:
    return [
        StreamEvent(type=StreamEventType.TOKEN, content="It happened in an earlier turn."),
        StreamEvent(type=StreamEventType.USAGE, usage=TokenUsage(prompt_tokens=10, completion_tokens=5)),
        StreamEvent(type=StreamEventType.DONE, finish_reason="stop"),
    ]


@pytest.fixture
def fake(monkeypatch):
    from core.tools.registry import ToolRegistry
    from tests.conftest import FakeLLMClient

    client = FakeLLMClient(stream_events=[_claim(), _plain()])
    monkeypatch.setattr("core.agent.get_llm_client", lambda: client)
    monkeypatch.setattr("core.llm.client._client", client)
    monkeypatch.setattr("core.agent.get_registry", lambda: ToolRegistry())
    return client


async def _run(db, content, metadata=None):
    sid = db.create_session(title="root origin")
    root = db.add_message(sid, "user", content, metadata=json.dumps(metadata) if metadata else None)
    session = AgentSession(session_id=sid)
    session.current_turn_user_msg_id = root
    await run_agent(sid, content, session, pre_saved=True)
    return sid


def _nudged(db, sid) -> bool:
    return any(NUDGE in (m.get("content") or "") for m in db.get_messages(sid))


async def test_a_user_rooted_turn_is_nudged(fake):
    from db import models as db

    sid = await _run(db, "Fix the parser.")
    assert _nudged(db, sid)
    assert len(fake.calls) == 2


async def test_a_worker_rooted_turn_is_not_nudged(fake):
    from db import models as db

    sid = await _run(db, "[Worker abc123 finished] report at reports/x.md", {"delivery_kind": "worker"})
    assert not _nudged(db, sid)
    assert len(fake.calls) == 1


@pytest.mark.parametrize(
    ("content", "meta", "expected"),
    [
        ("Fix the parser.", None, True),
        ("Fix the parser.", {"delivery_kind": "user"}, True),
        ("run the nightly report", {"delivery_kind": "scheduled"}, False),
        ("a note from a child", {"origin": "worker"}, False),
        ("[Worker abc finished] see the report", None, False),
        ("[Watched workers have completed — 2 total]", {"delivery_kind": "user"}, False),
    ],
)
def test_root_origin_reading(content, meta, expected):
    from db import models as db

    sid = db.create_session(title="origin")
    mid = db.add_message(sid, "user", content, metadata=json.dumps(meta) if meta else None)
    assert _turn_root_is_from_user(mid) is expected


def test_an_unknown_root_keeps_the_check():
    assert _turn_root_is_from_user(None) is True
    assert _turn_root_is_from_user(987654321) is True
