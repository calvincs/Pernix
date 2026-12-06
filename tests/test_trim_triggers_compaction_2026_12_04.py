"""Burn-in 2026-12-04: trimmed history was never summarized.

needs_compaction was measured after the trim. Dropping one large old message
usually brought history under the threshold, so the dropped rows were lost
for many turns with zero compactions. Any trim now asks for compaction.
"""

from config import settings
from core.context.compiler import compile_context


def test_trim_alone_requests_compaction(monkeypatch, tight_budget):
    from db import models as db

    # Threshold near 1.0, so only the trim can make compaction due.
    monkeypatch.setattr(settings, "compaction_threshold", 0.99)
    sid = db.create_session(title="TrimCompactTest")
    big = "alpha beta gamma delta " * 1200  # one old message far over the budget
    db.add_message(sid, "user", "old pasted document " + big)
    db.add_message(sid, "assistant", "ok")
    db.add_message(sid, "user", "short follow-up question")
    db.add_message(sid, "assistant", "short answer")

    payload = compile_context(sid, context_budget=tight_budget(sid))
    assert payload.metadata.messages_trimmed > 0
    assert payload.needs_compaction


def test_no_trim_under_threshold_does_not_request_compaction():
    from db import models as db

    sid = db.create_session(title="NoTrimTest")
    db.add_message(sid, "user", "hi")
    db.add_message(sid, "assistant", "hello")
    payload = compile_context(sid)
    assert payload.metadata.messages_trimmed == 0
    assert not payload.needs_compaction
