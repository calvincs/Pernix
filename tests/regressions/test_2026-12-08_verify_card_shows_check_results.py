"""The Verify card said "No verification ran" and never showed check results.

The worker checks (core/worker_checks.py) record which named files were
found, missing or pre-existing, what ran over a stated budget and how many
gates passed. The turns endpoint gains `checks` per reflect entry and
`checks_apply` per turn; the client lists the results and, for a turn with
no check, says why in plain words. Every field is optional, so an older
server still renders.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _src(rel: str) -> str:
    return (ROOT / rel).read_text("utf-8")


def _tl() -> str:
    return _src("static/js/components/modals/timeline.js")


def test_results_cover_every_field_of_the_stored_shape():
    tl = _tl()
    fn = tl[tl.index("function _checkResults(") :]
    fn = fn[: fn.index("\n}\n")]
    wc = _src("core/worker_checks.py")
    for field in (
        "deliverables_found",
        "deliverables_missing",
        "deliverables_stale",
        "over_budget",
        "gates_passed",
        "flags",
        "checked",
    ):
        assert f'"{field}"' in wc, field
        assert f"checks.{field}" in fn, field
    assert "(pre-existing, not written by this run)" in fn
    assert "Nothing to check: no named output file or gate." in fn


def test_lists_and_dicts_both_read():
    tl = _tl()
    fn = tl[tl.index("function _checkNames(") :]
    fn = fn[: fn.index("\n}\n")]
    assert "Array.isArray(v)" in fn and "Object.keys(v)" in fn


def test_the_empty_card_says_why():
    tl = _tl()
    fn = tl[tl.index("function _verifyCard(") :]
    fn = fn[: fn.index("\n}\n")]
    assert "No verification ran" not in tl
    assert "turn.checks_apply === false" in fn and "turn.checks_apply === true" in fn
    for msg in (
        "Checks run on worker turns only; none applies to this turn.",
        "No check ran for this turn.",
        "'No check ran.'",
    ):
        assert msg in fn, msg


def test_new_styles_use_theme_tokens():
    css = _src("static/css/layout.css")
    for cls in (".tl-check-list", ".tl-check-row", ".tl-check-path"):
        m = re.search(re.escape(cls) + r" \{(.*?)\}", css, re.S)
        assert m, cls
        assert "#" not in m.group(1), cls


def test_ui_gate_asserts_the_results():
    gate = _src("tools/ui-gate/check.py")
    assert "check results list found, missing (pre-existing marked) and gates" in gate
    assert "a turn with no check says so plainly" in gate
