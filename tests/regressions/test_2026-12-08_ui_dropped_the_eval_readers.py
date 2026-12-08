"""The client dropped its readers for the removed eval grader.

Nothing writes role='eval' messages or 'eval-retry' state-log rows any more,
and the turns endpoint stops sending `eval`. Old databases keep such rows, so
the client must still handle them quietly: an eval message is skipped (no
card, no chat bubble, not in an export) and an eval-retry edge is drawn as a
plain retry with no "eval" label.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _src(rel: str) -> str:
    return (ROOT / rel).read_text("utf-8")


def test_no_eval_card_is_left():
    app = _src("static/js/app.js")
    assert "renderEvalCard" not in app
    assert "role === 'eval'" not in app
    assert ".reflect-model-chip" not in _src("static/css/layout.css")


def test_the_transcript_loader_skips_eval_rows():
    app = _src("static/js/app.js")
    m = re.search(r"const TRANSCRIPT_SKIPPED_ROLES = new Set\(\[([^\]]*)\]\);", app)
    assert m and {"compaction", "eval"} <= set(re.findall(r"'(\w+)'", m.group(1)))
    assert "if (TRANSCRIPT_SKIPPED_ROLES.has(m.role)) continue;" in app


def test_the_export_lists_only_the_roles_it_prints():
    app = _src("static/js/app.js")
    i = app.index("Exported ${new Date().toLocaleString()}")
    block = app[i : app.index("new Blob([lines.join", i)]
    roles = set(re.findall(r"m\.role === '(\w+)'", block))
    assert roles == {"user", "assistant", "tool", "system", "notice"}


def test_timeline_maps_eval_retry_to_a_generic_retry():
    tl = _src("static/js/components/modals/timeline.js")
    m = re.search(r"const OLD_RETRY_REASONS = new Set\(\[([^\]]*)\]\);", tl)
    assert m and "'eval-retry'" in m.group(1)
    fn = tl[tl.index("function _retryLabel(") :]
    fn = fn[: fn.index("\n}\n")]
    assert "OLD_RETRY_REASONS.has(reason)) return 'retry'" in fn
    # No special case of its own anywhere else, and no 'eval' label.
    assert tl.count("'eval-retry'") == 1
    assert "'eval')" not in tl and "evalRetries" not in tl
    assert "turn.eval" not in tl


def test_ui_gate_seeds_old_rows_and_asserts_them():
    seed = _src("tools/ui-gate/seed.py")
    assert '"eval-retry"' in seed and '"eval",' in seed
    gate = _src("tools/ui-gate/check.py")
    assert "an old eval-retry edge reads as a plain retry badge" in gate
    assert "an old eval row is skipped" in gate
