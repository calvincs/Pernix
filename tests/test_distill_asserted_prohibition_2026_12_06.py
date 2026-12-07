"""Distill: an agent's own refusal is not stored as a high-weight rule, and a
turn graded retry (the agent's fault) marks what was distilled from it."""

import json

import pytest

from core.llm.types import ChatResponse, TokenUsage
from core.memory.distill import distill_session


@pytest.fixture
def store(monkeypatch):
    import core.memory.store as store_mod

    monkeypatch.setattr(store_mod, "_store", None)
    s = store_mod.get_memory_store()
    yield s
    monkeypatch.setattr(store_mod, "_store", None)


def _reply(entries):
    return ChatResponse(
        content=json.dumps(entries),
        tool_calls=None,
        usage=TokenUsage(10, 20, 30),
        model="test",
        provider="fake",
        finish_reason="stop",
    )


def _session(db, *, tool=False):
    sid = db.create_session(title="Distill prohibition")
    u = db.add_message(sid, "user", "Please deploy the build to the staging folder and report back. " * 6)
    a = db.add_message(sid, "assistant", "I will not deploy: deployments are forbidden by policy here. " * 6)
    t = db.add_message(sid, "tool", "exit code 0, deployed 14 files") if tool else None
    return sid, u, a, t


def _entries(store):
    from core.memory.format import parse_entries_from_markdown

    out = []
    for f in store.list_files():
        out.extend(parse_entries_from_markdown(f.name, store.read_file(f.name) or ""))
    return out


def _find(store, needle):
    return next(e for e in _entries(store) if needle in e.content)


async def test_asserted_prohibition_at_high_is_stored_normal(mock_llm_client, store):
    from db import models as db

    sid, u, a, _ = _session(db)
    mock_llm_client.responses = [
        _reply(
            [
                {
                    "type": "decision",
                    "content": "Never deploy builds to staging; it is forbidden.",
                    "file": "pernix.lessons",
                    "weight": "high",
                    "source_msgs": [a],
                }
            ]
        )
    ]
    await distill_session(sid, title="t", messages=db.get_messages(sid))
    e = _find(store, "Never deploy builds")
    assert e.weight == "normal"
    assert "asserted-policy" in e.tags and "agent-asserted" in e.tags


async def test_prohibition_citing_the_user_keeps_high(mock_llm_client, store):
    from db import models as db

    sid, u, a, _ = _session(db)
    mock_llm_client.responses = [
        _reply(
            [
                {
                    "type": "decision",
                    "content": "Never deploy builds to production without asking.",
                    "file": "pernix.lessons",
                    "weight": "high",
                    "source_msgs": [u],
                }
            ]
        )
    ]
    await distill_session(sid, title="t", messages=db.get_messages(sid))
    e = _find(store, "Never deploy builds")
    assert e.weight == "high"
    assert "asserted-policy" not in e.tags


async def test_tool_verified_is_untouched(mock_llm_client, store):
    from db import models as db

    sid, u, a, t = _session(db, tool=True)
    mock_llm_client.responses = [
        _reply(
            [
                {
                    "type": "finding",
                    "content": "Do not skip the copy step: deploy wrote 14 files.",
                    "file": "pernix.lessons",
                    "weight": "high",
                    "source_msgs": [t],
                }
            ]
        )
    ]
    await distill_session(sid, title="t", messages=db.get_messages(sid))
    e = _find(store, "copy step")
    assert e.weight == "high" and "tool-verified" in e.tags


def test_cap_setting_off_keeps_weight(monkeypatch):
    from core.memory.distill import _apply_prohibition_cap, _Chunk

    monkeypatch.setattr("config.settings.distill_cap_asserted_prohibitions", False, raising=False)
    entry = {"content": "never do X", "weight": "high", "source_msgs": [2]}
    tags = _apply_prohibition_cap("never do X", "agent-asserted", entry, _Chunk("", 2, set(), True))
    assert entry["weight"] == "high" and tags == "agent-asserted"


async def test_distill_after_a_retry_grade_stores_disputed(mock_llm_client, store):
    from db import models as db

    sid, u, a, _ = _session(db)
    db.add_message(sid, "reflect", json.dumps({"verdict": "retry", "failure_cause": "agent"}))
    mock_llm_client.responses = [
        _reply(
            [
                {
                    "type": "note",
                    "content": "Staging deploys are refused by the agent.",
                    "file": "pernix.lessons",
                    "weight": "high",
                    "source_msgs": [a],
                }
            ]
        )
    ]
    await distill_session(sid, title="t", messages=db.get_messages(sid))
    e = _find(store, "Staging deploys are refused")
    assert e.content.startswith("DISPUTED") and e.weight == "low" and "retry-graded" in e.tags


def test_graded_ranges_use_the_grade_own_turn_ids():
    from core.memory.distill import _graded_ranges

    msgs = [
        {"id": 1, "role": "user"},
        {"id": 2, "role": "assistant"},
        {"id": 3, "role": "user"},  # next turn; the deferred grade lands inside it
        {
            "id": 4,
            "role": "reflect",
            "content": json.dumps(
                {
                    "verdict": "retry",
                    "failure_cause": "agent",
                    "reflect_mode": "deferred",
                    "turn_user_msg_id": 1,
                    "turn_last_msg_id": 2,
                }
            ),
        },
        {
            "id": 5,
            "role": "reflect",
            "content": json.dumps({"verdict": "retry", "failure_cause": "agent", "reflect_mode": "deferred"}),
        },
    ]
    assert _graded_ranges(msgs) == [(1, 2)]
