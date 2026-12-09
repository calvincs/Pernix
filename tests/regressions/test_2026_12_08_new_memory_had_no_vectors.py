"""New memory entries had no vectors until the next idle snooze cycle.

2026-12-08: corpus embedding ran only from snooze's index reconciliation.
Through a busy afternoon four new entries had no vectors, so the semantic
channel could not see them and recall missed them. Index writes now
schedule a debounced background embed; the snooze sweep stays the net.
"""

from __future__ import annotations

import time

import pytest

from core.memory import embed_soon
from core.memory.store import MemoryStore


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.embedding_model", "fake-embed")
    monkeypatch.setattr(embed_soon, "_ENABLED", True)
    monkeypatch.setattr(embed_soon, "_DEBOUNCE_S", 0.05)
    monkeypatch.setattr(embed_soon, "_MAX_WAIT_S", 0.2)
    return MemoryStore(str(tmp_path / "memories"))


def _vector_count(store) -> int:
    conn = store._connect()
    try:
        return conn.execute("SELECT COUNT(*) FROM vectors").fetchone()[0]
    finally:
        conn.close()


def _wait_for(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_a_written_entry_gains_a_vector_without_a_snooze_cycle(store, monkeypatch):
    calls = []

    def fake(texts):
        calls.append(list(texts))
        return [[1.0, 0.0, 0.0] for _ in texts]

    monkeypatch.setattr(embed_soon, "_embed_sync", fake)
    store.add_entry("Project Kestrel listens on port 6001.", file_name="pernix.projects")
    store.add_entry("Project Kestrel deploys on Mondays.", file_name="pernix.projects")
    assert _wait_for(lambda: _vector_count(store) == 2)
    assert len(calls) == 1  # two quick writes, one batched embed


def test_embed_failure_does_not_break_the_write(store, monkeypatch):
    def boom(texts):
        raise RuntimeError("embed server down")

    monkeypatch.setattr(embed_soon, "_embed_sync", boom)
    result = store.add_entry("Project Kestrel uses a blue theme.", file_name="pernix.projects")
    assert "Saved" in result
    time.sleep(0.4)
    assert _vector_count(store) == 0
    assert len(store.pending_embeddings()) == 1  # left for the snooze sweep


def test_schedule_returns_immediately_and_is_a_no_op_when_embeddings_are_off(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.embedding_model", "")
    s = MemoryStore(str(tmp_path / "memories"))
    t0 = time.monotonic()
    s.add_entry("Plain note.", file_name="pernix.notes")
    assert time.monotonic() - t0 < 1.0
    assert _vector_count(s) == 0
