"""Rolling cache breakpoints for anthropic/* on OpenRouter (2026-12-06).

Only the system head was marked, so the conversation itself was never
cached: every round of a tool loop paid full price for the whole history.
Two more marks now roll with the conversation; each request reads at the
point the previous one wrote.
"""

import json

import pytest

from core.context.compiler import attach_cache_breakpoints

ANTH = "anthropic/claude-sonnet-4"
HEAD = "STATIC-BYTES\n\nSCOUT-BYTES"
TAIL = "[CURRENT STATE]\nCurrent time (UTC): now"


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    monkeypatch.setattr("config.settings.openrouter_cache_control", True)
    monkeypatch.setattr("config.settings.openrouter_cache_rolling", True, raising=False)


def _marks(messages) -> list[int]:
    return [
        i
        for i, m in enumerate(messages)
        for p in (m["content"] if isinstance(m.get("content"), list) else [])
        if isinstance(p, dict) and "cache_control" in p
    ]


def _convo():
    return [
        {"role": "system", "content": HEAD},
        {"role": "user", "content": "first ask"},  # 1
        {"role": "assistant", "content": "first answer"},  # 2
        {"role": "user", "content": "second ask"},  # 3
        {"role": "user", "content": "[TURN BRIEFING, from the harness]\nnotes"},  # 4
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},  # 5
        {"role": "tool", "tool_call_id": "c1", "content": "result"},  # 6
        {"role": "user", "content": "[harness note] one-off"},  # 7
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c2"}]},  # 8
        {"role": "tool", "tool_call_id": "c2", "content": "result 2"},  # 9
        {"role": "user", "content": TAIL},  # 10
    ]


def test_eligible_model_gets_four_marks_at_the_stated_places():
    msgs = _convo()
    out = attach_cache_breakpoints(msgs, ANTH, "openrouter", 12)
    # Head: two. The newest markable message is 7 (the tail and tool rows
    # are not markable). The request that produced assistant 8 ended at 7
    # too, so both rolling marks fall on it: one mark, no duplicate.
    assert _marks(out) == [0, 0, 7]
    assert out[7]["content"] == [
        {"type": "text", "text": "[harness note] one-off", "cache_control": {"type": "ephemeral"}}
    ]
    # Input not mutated; unmarked rows are the same objects.
    assert isinstance(msgs[7]["content"], str)
    assert out[6] is msgs[6]


def test_new_turn_reads_where_the_previous_request_wrote():
    msgs = _convo()[:4] + [{"role": "user", "content": TAIL}]
    out = attach_cache_breakpoints(msgs, ANTH, "openrouter", 12)
    # Newest: the new ask (3). Before the final assistant (2): the old ask (1).
    assert _marks(out) == [0, 0, 1, 3]
    assert len(_marks(out)) == 4


def test_two_message_conversation_gets_no_duplicate_mark():
    msgs = [{"role": "system", "content": HEAD}, {"role": "user", "content": "hi"}]
    out = attach_cache_breakpoints(msgs, ANTH, "openrouter", 12)
    assert _marks(out) == [0, 0, 1]


def test_other_models_and_providers_unchanged():
    msgs = _convo()
    assert attach_cache_breakpoints(msgs, "openai/gpt-5", "openrouter", 12) is msgs
    assert attach_cache_breakpoints(msgs, ANTH, "openai", 12) is msgs


def test_flatten_strips_marks_from_every_message():
    msgs = _convo()
    marked = attach_cache_breakpoints(msgs, ANTH, "openrouter", 12)
    flat = attach_cache_breakpoints(marked, "openai/gpt-5", "openrouter", 12)
    assert "cache_control" not in json.dumps(flat)
    assert [m["content"] for m in flat] == [m["content"] for m in msgs]
    # Idempotent for the same eligible model.
    assert attach_cache_breakpoints(marked, ANTH, "openrouter", 12) is marked


def test_image_parts_are_kept_and_the_last_text_part_is_marked():
    img = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    msgs = [
        {"role": "system", "content": HEAD},
        {"role": "user", "content": [{"type": "text", "text": "look"}, img, {"type": "text", "text": "this"}]},
        {"role": "user", "content": TAIL},
    ]
    out = attach_cache_breakpoints(msgs, ANTH, "openrouter", 12)
    parts = out[1]["content"]
    assert parts[1] == img
    assert "cache_control" not in parts[0] and parts[2]["cache_control"] == {"type": "ephemeral"}
    flat = attach_cache_breakpoints(out, "openai/gpt-5", "openrouter", 12)
    assert flat[1]["content"] == msgs[1]["content"]


def test_empty_messages_are_skipped():
    msgs = [
        {"role": "system", "content": HEAD},
        {"role": "user", "content": "ask"},
        {"role": "user", "content": "   "},
        {"role": "user", "content": TAIL},
    ]
    out = attach_cache_breakpoints(msgs, ANTH, "openrouter", 12)
    assert _marks(out) == [0, 0, 1]


def test_setting_off_is_todays_output(monkeypatch):
    monkeypatch.setattr("config.settings.openrouter_cache_rolling", False, raising=False)
    msgs = _convo()
    out = attach_cache_breakpoints(msgs, ANTH, "openrouter", 12)
    assert _marks(out) == [0, 0]
    assert out[1:] == msgs[1:]
