"""A parent's worker wait that timed out was invisible in the UI.

sessions/state_v2.py ends AWAITING_WORKERS with the worker-timeout edge, and
the transition reaches the client as session.state_changed. The timeline now
badges that edge, marks the lane row and names it in the Story; the
transcript prints one line when the live event arrives.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _src(rel: str) -> str:
    return (ROOT / rel).read_text("utf-8")


def test_the_backend_edge_exists():
    from sessions import state_v2 as sv2

    S = sv2.SessionStateV2
    assert sv2.TRANSITIONS[(S.AWAITING_WORKERS, "worker-timeout")] is S.IDLE_READY


def test_timeline_badges_and_names_it():
    tl = _src("static/js/components/modals/timeline.js")
    assert "badge('tl-badge-warn', 'warning', 'worker wait timed out')" in tl
    assert "p.reason_out === 'worker-timeout'" in tl
    assert "tl-lane-timeout" in tl and "WORKER_TIMEOUT_TEXT" in tl
    css = _src("static/css/layout.css")
    for cls in (".tl-badge-warn", ".tl-lane-timeout", ".tl-story-timeout"):
        assert cls in css, cls
    # Theme tokens only, so both themes follow.
    line = next(ln for ln in css.splitlines() if ln.startswith(".tl-badge-warn"))
    assert "#" not in line


def test_the_live_event_prints_one_line():
    app = _src("static/js/app.js")
    i = app.index("type === 'session.state_changed'")
    branch = app[i : app.index("type === 'turn.forced_followup'", i)]
    assert "event.reason === 'worker-timeout'" in branch and "appendMessage('system'" in branch


def test_ui_gate_seeds_and_asserts_it():
    assert '"worker-timeout"' in _src("tools/ui-gate/seed.py")
    gate = _src("tools/ui-gate/check.py")
    assert "a worker-timeout edge carries the warning badge" in gate
