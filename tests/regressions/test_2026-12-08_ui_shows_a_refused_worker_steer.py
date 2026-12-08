"""A refused worker steer was invisible in the parent's view.

core/extensions/orchestration emits worker.steer_rejected with the worker id
and a reason, and sse.js listened for it, but app.js had no branch: the user
saw nothing until a reload showed the stored system row. The client now
prints one plain line, mapping the admission reason codes to words and
printing any other reason as it came.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _src(rel: str) -> str:
    return (ROOT / rel).read_text("utf-8")


def test_the_event_is_emitted_with_worker_and_reason():
    orch = _src("core/extensions/orchestration/__init__.py")
    assert '{"type": "worker.steer_rejected", "reason": result.get("reason")}' in orch
    assert '"worker_id": worker_id' in orch
    assert "'worker.steer_rejected'" in _src("static/js/sse.js")


def test_the_client_prints_a_line_for_it():
    app = _src("static/js/app.js")
    i = app.index("type === 'worker.steer_rejected'")
    branch = app[i : app.index("else if", i + 10)]
    assert "appendMessage('system'" in branch and "steerRefusalText(event.reason)" in branch
    assert "_workerLabel(event.worker_id)" in branch


def test_every_admission_reason_has_words():
    app = _src("static/js/app.js")
    m = re.search(r"const STEER_REFUSAL_TEXT = \{(.*?)\n\};", app, re.S)
    assert m
    mapped = set(re.findall(r"^\s*(\w+): '", m.group(1), re.M))
    manager = _src("sessions/manager.py")
    codes = set(re.findall(r'_reject_admission\([^)]*"(\w+)"\)', manager))
    codes |= {"shutting_down", "cancelling"}  # steer()'s own early refusal
    assert codes and codes <= mapped, codes - mapped
    fn = app[app.index("function steerRefusalText(") :]
    assert "|| String(reason)" in fn[: fn.index("\n}\n")]


def test_ui_gate_fires_the_event():
    gate = _src("tools/ui-gate/check.py")
    assert "def steer_refused(browser)" in gate and "steer_refused(browser)" in gate.split("def steer_refused")[1]
