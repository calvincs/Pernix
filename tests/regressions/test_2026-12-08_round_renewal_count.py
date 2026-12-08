"""Regression — 2026-12-08, the round renewal overstated its fresh rounds by one.

A window of `max_tool_rounds` holds `max_tool_rounds - 1` tool rounds: its
last slot is the tools-off wrap-up, and the renewal fires just before it.
The log line, transcript notice and `turn.round_renewal` event all quoted
`max_tool_rounds`. They now quote the real figure (never below 1), and the
log says "after N completed round(s)". `rounds_spent`, `granted`,
`authorized` and the renewal point are unchanged.
"""

from __future__ import annotations

import importlib.util
import logging
from pathlib import Path

# Reuse the fake provider and driver of the round-window test.
_spec = importlib.util.spec_from_file_location(
    "_round_window_test",
    Path(__file__).with_name("test_2026-12-08_the_round_window_renews_until_the_per_turn_ceiling.py"),
)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
_drive = _mod._drive


async def test_renewals_quote_the_real_fresh_rounds(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="pernix.agent")
    run = await _drive(monkeypatch, window=5, tool_calls=9)

    spent = [e["rounds_spent"] for e in run.renewals]
    assert spent == [4, 8]
    assert len(run.tool_rows) == 9
    for e in run.renewals:
        assert e["rounds"] == 4
        assert e["authorized"] == e["granted"]
    assert len(run.notices) == 2
    assert all("4 fresh tool rounds" in n for n in run.notices)
    log = caplog.text
    assert "after 4 completed round(s)" in log
    assert "after 8 completed round(s)" in log


async def test_the_ceiling_is_unchanged(monkeypatch):
    run = await _drive(monkeypatch, window=3, ceiling=7)
    assert run.fake.n == 7
    assert all(e["rounds"] == 2 for e in run.renewals)


async def test_a_window_of_one_never_renews(monkeypatch):
    run = await _drive(monkeypatch, window=1)
    assert run.renewals == []
    assert run.notices == []


async def test_fresh_is_never_below_one(monkeypatch):
    from types import SimpleNamespace

    from core import agent

    events, rows = [], []
    session = SimpleNamespace(emit_event=events.append, touch=lambda: None, active_goal_id=None)
    monkeypatch.setattr("config.settings.max_tool_rounds", 1)
    monkeypatch.setattr(agent.db, "add_message", lambda *a, **k: rows.append(a))
    await agent._grant_round_renewal(session, "s", granted=1, rounds_spent=1)
    assert events[0]["rounds"] == 1
    assert "1 fresh tool rounds" in rows[0][2]
