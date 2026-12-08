"""Regression — 2026-12-08, the retry reason and events kept the reflect name.

A failing check re-ran the turn under the state-log reason `reflect-retry`
and ended with the SSE events `reflect.exhausted` / `reflect.circuit_breaker`,
named for a grade that no longer exists. The server now writes `check-retry`
and sends `check.exhausted` / `check.circuit_breaker`. The old names are
still accepted until 3.5.3, so an old state-log row validates and renders and
an old record's event is still handled. The old reason shares its (from, to)
pair with the new one, so the State map gains no edge.
"""

from __future__ import annotations

import re
from pathlib import Path

from sessions import state_v2 as sv2

ROOT = Path(__file__).resolve().parents[2]
S = sv2.SessionStateV2


def _js(rel: str) -> str:
    return (ROOT / rel).read_text()


def test_both_reasons_are_the_same_retry_edge():
    assert sv2.TRANSITIONS[(S.FINALIZING, "check-retry")] is S.SCOUTING
    assert sv2.TRANSITIONS[(S.FINALIZING, "reflect-retry")] is S.SCOUTING
    assert {"check-retry", "reflect-retry"} <= sv2._RETRY_REASONS
    pairs = {(a, b) for (a, _r), b in sv2.TRANSITIONS.items()}
    without_old = {(a, b) for (a, r), b in sv2.TRANSITIONS.items() if r != "reflect-retry"}
    assert pairs == without_old


def test_the_server_writes_and_sends_only_the_new_names():
    manager = (ROOT / "sessions/manager.py").read_text()
    hooks = (ROOT / "sessions/hooks.py").read_text()
    assert '"check-retry"' in manager and '"reflect-retry"' not in manager
    assert '"check.exhausted"' in hooks and '"check.circuit_breaker"' in hooks
    assert "reflect.exhausted" not in hooks and "reflect.circuit_breaker" not in hooks


def test_the_client_accepts_old_and_new_names():
    sse = _js("static/js/sse.js")
    app = _js("static/js/app.js")
    for event in ("check.exhausted", "check.circuit_breaker", "reflect.exhausted", "reflect.circuit_breaker"):
        assert sse.count(f"'{event}'") == 1, event
        assert f"type === '{event}'" in app, event
    timeline = _js("static/js/components/modals/timeline.js")
    match = re.search(r"const CHECK_RETRY_REASONS = new Set\(\[([^\]]*)\]\)", timeline)
    assert match and set(re.findall(r"'([^']+)'", match.group(1))) == {"check-retry", "reflect-retry"}
    assert "=== 'reflect-retry'" not in timeline
