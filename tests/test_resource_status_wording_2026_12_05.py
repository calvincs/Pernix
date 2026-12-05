"""Live check 2026-12-05: the resource line said "(auto-compacted)" on every turn.

The model read that as "the window was already compacted" and refused to quote a
document that was still in its context. The label must describe the policy, not
claim an event.
"""

import pytest

from core import agent


@pytest.mark.parametrize("context_tokens", [40_000, None])
def test_resource_status_does_not_claim_a_compaction(monkeypatch, context_tokens):
    monkeypatch.setattr(agent.db, "get_session_usage", lambda sid: {"total": 0, "calls": 0})
    text = agent._build_resource_status("s1", 0, context_tokens=context_tokens, context_budget=176_947)
    assert "auto-compacted" not in text
    assert "compacts automatically when full" in text
