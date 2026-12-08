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


def _branch(app: str, start: str, end: str) -> str:
    i = app.index(start)
    return app[i : app.index(end, i)]


# U4: the check.* lines use the fields the emitters send (no reasoning).
def test_check_exhausted_and_breaker_lines_use_sent_fields():
    app = _src("static/js/app.js")
    ex = _branch(app, "type === 'check.exhausted'", "type === 'check.circuit_breaker'")
    cb = _branch(app, "type === 'check.circuit_breaker'", "type === 'model.divider'")
    assert "event.reasoning" not in ex and "event.reasoning" not in cb
    assert "Check retries: stopped" in ex and "event.max" in ex
    assert "reflect asked" not in cb
    hooks = _src("sessions/hooks.py")
    assert '"type": "check.exhausted", "attempts"' in hooks and '"max": max_retries' in hooks


# U5: the renewal line does not print granted/authorized, which read as a cap.
def test_round_renewal_line_is_a_checkpoint_not_a_cap():
    app = _src("static/js/app.js")
    br = _branch(app, "type === 'turn.round_renewal'", "type === 'tool.call.intercepted'")
    assert "event.authorized" not in br
    assert "Round checkpoint ${event.granted}" in br and "event.rounds_spent" in br


# U6: settings text names no removed reflect, eval or gate machinery.
def test_settings_text_names_no_removed_graders():
    st = _src("static/js/components/modals/settings.js")
    assert "reflect verdicts" not in st and "compaction/reflect/eval" not in st
    assert "(a gate," not in st and "terminals and gates" not in st
    assert "compaction summaries, the RLM root" in st


# U7: the notification area blurbs describe the categories core/notices.py has.
def test_notification_area_blurbs_match_the_registry():
    st = _src("static/js/components/modals/settings.js")
    m = re.search(r"const NOTIFY_AREA_LABELS = \{(.*?)\n\};", st, re.S)
    assert m
    labels = m.group(1)
    for gone in ("timed out", "Unsafe verifications", "quarantined tools"):
        assert gone not in labels, gone
    notices = _src("core/notices.py")
    assert '"dream.secrets_found"' in notices and "credential-like" in labels
    assert '"system.push_rejected"' in notices and "rejected push" in labels
    assert '"system.workspace_large"' in notices and "storage size" in labels


# U8: every {"tab": ...} link core/ passes to notify() has a bell target.
def test_every_notice_tab_link_has_a_target():
    bell = _src("static/js/components/notification-bell.js")
    m = re.search(r"const TAB_TARGETS = \{(.*?)\n\};", bell, re.S)
    assert m
    targets = set(re.findall(r"^\s*(\w+): \{", m.group(1), re.M))
    tabs = set()
    for p in (ROOT / "core").rglob("*.py"):
        tabs |= set(re.findall(r'"kind": "tab", "tab": "(\w+)"', p.read_text("utf-8")))
    assert "spaces" in tabs
    assert tabs <= targets, tabs - targets
    assert "focusSuggestedSpaces" in m.group(1)
    assert "export function focusSuggestedSpaces" in _src("static/js/components/sidebar.js")
