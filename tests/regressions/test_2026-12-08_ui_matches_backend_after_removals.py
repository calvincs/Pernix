"""The web client still spoke for features the backend no longer has.

After the reflect grader, gates, eval and the adaptive layer were removed, the
client kept their words, styles and branches. These source-level checks pin
each fix: the client names what the backend actually writes.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _src(rel: str) -> str:
    return (ROOT / rel).read_text("utf-8")


def _fn(src: str, name: str) -> str:
    """The text of a top-level JS function, up to the next top-level one."""
    start = src.index(f"function {name}(")
    nxt = re.search(r"\n(?:async )?function \w+\(", src[start + 10 :])
    return src[start : start + 10 + nxt.start()] if nxt else src[start:]


# U1: the check card speaks as the checks, and every verdict has a style.
def test_check_card_header_and_verdict_styles():
    card = _fn(_src("static/js/app.js"), "renderReflectCard")
    assert "check: ${verdict}" in card
    assert "reflect —" not in card
    assert "reflect_model" not in card and "deferred" not in card
    assert "'unchecked'" in card
    css = _src("static/css/layout.css")
    wc = _src("core/worker_checks.py")
    for verdict in set(re.findall(r'verdict(?:, verification)? = "(\w+)"', wc)):
        assert f".reflect-{verdict} " in css, verdict


# U2: the timeline Verify card labels each entry as a check and styles flagged.
def test_verify_card_labels_checks_and_styles_flagged():
    tl = _src("static/js/components/modals/timeline.js")
    assert "`check ${entry.attempt}`" in tl
    assert "`reflect ${entry.attempt}`" not in tl
    m = re.search(r"const _VERDICT_CLASS = \{(.*?)\};", tl, re.S)
    assert m and "flagged: 'tl-chip-fail'" in m.group(1)


# U3: a retry reads as a check retry in the status bar and the sidebar.
def test_retry_status_names_the_check():
    app = _src("static/js/app.js")
    assert "Reflect:" not in app and "reflect: retry" not in app
    assert "`Check: retry #${event.attempt}" in app
    assert "`check: retry #${event.attempt}`" in app
