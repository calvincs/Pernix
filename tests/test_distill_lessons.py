"""Lessons come from distill now: one per evidenced tool failure, none from a
routine turn, and a paraphrase of a stored lesson is not stored again."""

import json

import pytest

from core.llm.types import ChatResponse, TokenUsage
from core.memory.distill import distill_session
from db import models as db


@pytest.fixture(autouse=True)
def _fresh_store(monkeypatch):
    monkeypatch.setattr("core.memory.store._store", None)


_FAIL = "bash: jq: command not found"


def _resp(entries) -> ChatResponse:
    return ChatResponse(
        content=json.dumps(entries),
        tool_calls=None,
        usage=TokenUsage(1, 1, 2),
        model="test",
        provider="fake",
        finish_reason="stop",
    )


def _session(failing: bool) -> tuple[str, list[dict]]:
    sid = db.create_session(title="Lessons")
    for i in range(3):
        db.add_message(sid, "user", f"Summarize field {i} of the sample data file please " * 4)
        db.add_message(sid, "assistant", f"Reading the sample data file for field {i} now " * 4)
        db.add_message(sid, "tool", _FAIL if failing and i == 0 else f"field {i} value is 42 and fine")
    return sid, db.get_messages(sid)


def _lessons(store) -> list:
    raw = store.read_file("pernix.lessons") or ""
    return [line for line in raw.splitlines() if "jq" in line and "evidence" in line]


def _lesson(text: str, evidence: str = _FAIL) -> dict:
    return {"type": "lesson", "tool": "bash", "evidence": evidence, "content": text, "file": "x", "tags": "jq"}


async def test_failing_tool_yields_one_lesson_and_paraphrases_collapse(mock_llm_client, tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.memory_dir", str(tmp_path / "memories"))
    from core.memory.store import get_memory_store

    sid, messages = _session(failing=True)
    mock_llm_client.responses = [
        _resp(
            [
                _lesson("When jq is not installed in the sandbox, parse the JSON with python3 -c and json.load."),
                _lesson("The sandbox lacks the jq binary; use a short Python json.loads snippet to read JSON."),
            ]
        )
    ]
    await distill_session(sid, title="t", messages=messages)
    store = get_memory_store()
    assert len(_lessons(store)) == 1

    # A later session's paraphrase of the same failure is not stored either.
    sid2, messages2 = _session(failing=True)
    mock_llm_client.responses = [_resp([_lesson("Without jq available, fall back to Python for JSON parsing work.")])]
    await distill_session(sid2, title="t", messages=messages2)
    assert len(_lessons(store)) == 1


async def test_routine_turn_yields_no_lesson(mock_llm_client, tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.memory_dir", str(tmp_path / "memories"))
    from core.memory.store import get_memory_store

    sid, messages = _session(failing=False)
    mock_llm_client.responses = [
        _resp([_lesson("Reading fields with jq from the sample file works quickly.", "field 1 value is 42 and fine")])
    ]
    await distill_session(sid, title="t", messages=messages)
    assert _lessons(get_memory_store()) == []


async def test_lesson_evidence_must_be_in_the_transcript(mock_llm_client, tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.memory_dir", str(tmp_path / "memories"))
    from core.memory.store import get_memory_store

    sid, messages = _session(failing=False)
    mock_llm_client.responses = [_resp([_lesson("When jq is missing, parse JSON with Python instead of the shell.")])]
    await distill_session(sid, title="t", messages=messages)
    assert _lessons(get_memory_store()) == []
