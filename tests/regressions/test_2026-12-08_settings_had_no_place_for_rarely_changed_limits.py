"""Every limit in Settings sat at the same level as the switches people use.

Timeouts, size caps and MCP caps were plain rows between the settings a
person actually comes to change, and there was no fold component to put them
behind. A field can now carry `advanced: true`; `_buildSettingsSection`
renders those rows inside one native `<details class="settings-advanced">`
per section. The search opens a fold that holds a matching row and closes it
again when the query clears (a fold the user opened stays open), a fold with
no visible row is hidden while filtering, and an invalid row opens its fold
so the reason Save is disabled is never hidden. The summary is at least 28 px
tall (44 px on touch).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SETTINGS_JS = ROOT / "static/js/components/modals/settings.js"
NODE = shutil.which("node")
requires_node = pytest.mark.skipif(NODE is None, reason="node is not installed")


def _function(name: str) -> str:
    lines = SETTINGS_JS.read_text().split("\n")
    start = next(i for i, ln in enumerate(lines) if re.match(rf"^(async\s+)?function {name}\s*\(", ln))
    end = next(i for i in range(start + 1, len(lines)) if lines[i] == "}")
    return "\n".join(lines[start : end + 1])


FAKE = r"""
function cls(init) { const s = new Set(init || []);
  return { add: c => s.add(c), remove: c => s.delete(c), contains: c => s.has(c),
           toggle: (c, on) => { if (on) s.add(c); else s.delete(c); } }; }
function row(name) { return { name, style: {}, classList: cls() }; }
function fold(rows, open) { return { open: !!open, dataset: {}, classList: cls(), rows,
  querySelectorAll: () => rows }; }
"""


def _run(script: str):
    code = FAKE + _function("_foldFilter") + "\n" + _function("_restoreFolds") + "\n" + script
    out = subprocess.run([NODE, "-e", code], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


@requires_node
def test_a_hit_opens_its_fold_and_clearing_restores_it():
    r = _run("""
        const a = row('scout_timeout'), b = row('other');
        b.classList.add('filtered-out');
        const f = fold([a, b], false);
        const userOpen = fold([row('x')], true);
        const section = { querySelectorAll: () => [f] };
        _foldFilter(section, new Set([a]));
        const during = { open: f.open, hidden: f.classList.contains('filtered-out') };
        _restoreFolds({ querySelectorAll: () => [f, userOpen] });
        console.log(JSON.stringify({ during, after: f.open, userStill: userOpen.open }));
    """)
    assert r == {"during": {"open": True, "hidden": False}, "after": False, "userStill": True}


@requires_node
def test_a_fold_with_no_visible_row_is_hidden_and_not_opened():
    r = _run("""
        const a = row('a'); a.classList.add('filtered-out');
        const f = fold([a], false);
        _foldFilter({ querySelectorAll: () => [f] }, new Set());
        const hidden = f.classList.contains('filtered-out');
        _restoreFolds({ querySelectorAll: () => [f] });
        console.log(JSON.stringify({ hidden, open: f.open, shown: !f.classList.contains('filtered-out') }));
    """)
    assert r == {"hidden": True, "open": False, "shown": True}


def test_the_section_builder_renders_flagged_rows_in_a_details_fold():
    build = _function("_buildSettingsSection")
    assert "f.advanced" in build and "_buildAdvancedFold(" in build
    fold = _function("_buildAdvancedFold")
    assert "el('details', { class: 'settings-advanced' }" in fold
    assert "el('summary'" in fold


def test_an_invalid_row_opens_its_fold():
    assert "_openFoldOf(row)" in _function("_setInvalid")
    assert "_openFoldOf(row)" in _function("_refreshValidationUI")
    assert "_restoreFolds(body)" in _function("_applySettingsFilter")
    assert "_foldFilter(section" in _function("_applySettingsFilter")


def test_the_summary_is_a_real_target():
    css = (ROOT / "static/css/modals.css").read_text()
    block = css[css.index(".settings-advanced-summary {") :]
    block = block[: block.index("}")]
    assert re.search(r"min-height:\s*(2[89]|[3-9]\d)px", block)
    touch = (ROOT / "static/css/touch.css").read_text()
    tblock = touch[touch.index(".settings-advanced-summary {") :]
    assert "min-height: 44px" in tblock[: tblock.index("}")]
    gate = (ROOT / "tools/ui-gate/check.py").read_text()
    assert "Advanced fold summaries are at least 28px tall" in gate
