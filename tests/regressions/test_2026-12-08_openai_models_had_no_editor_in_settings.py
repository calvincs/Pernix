"""`openai_models` could only be changed by editing settings.json.

The server reads `openai_models` (it routes bare model names to the
OpenAI-compatible server and refreshes the model catalogue when it changes),
but Settings had an editor for `openrouter_models` only. The list editor is
now parameterised by list: the Models tab shows an "OpenAI-compatible Models"
list when the server has the setting, `collectChanges` sends its diff, and a
saved change refreshes the model pickers. No validation marks: the validate
endpoint knows OpenRouter only.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SETTINGS_JS = Path(__file__).resolve().parents[2] / "static/js/components/modals/settings.js"
NODE = shutil.which("node")
requires_node = pytest.mark.skipif(NODE is None, reason="node is not installed")


def _src() -> str:
    return SETTINGS_JS.read_text()


def _function(name: str) -> str:
    lines = _src().split("\n")
    start = next(i for i, ln in enumerate(lines) if re.match(rf"^(async\s+)?function {name}\s*\(", ln))
    end = next(i for i in range(start + 1, len(lines)) if lines[i] == "}")
    return "\n".join(lines[start : end + 1])


def _const_block(name: str) -> str:
    src = _src()
    i = src.index(f"const {name} = ")
    j = src.index("\n};", i)
    return "var " + src[i + 6 : j + 3]


FAKE = r"""
var validated = [];
function text(t) { return { text: t }; }
function el(tag, attrs, children) { return { tag, attrs: attrs || {}, children: children || [], style: {},
  listeners: {}, addEventListener(ev, fn) { this.listeners[ev] = fn; } }; }
function clear(e) { e.children = []; }
function formatCost(c) { return String(c); }
function validateModel(i) { validated.push(i); }
var document = { getElementById: () => null };
var _models = [], _openaiModels = [];
function list() { return { children: [], appendChild(c) { this.children.push(c); } }; }
"""


@requires_node
def test_the_openai_list_adds_and_removes_without_validation_marks():
    code = (
        FAKE
        + _const_block("MODEL_LISTS")
        + "\n"
        + "\n".join(_function(n) for n in ("_modelListState", "renderModelList", "addModel"))
        + r"""
        const l = list();
        const input = { value: ' served-model ', style: {} };
        addModel(input, l, 'openai');
        const afterAdd = { state: _openaiModels.map(m => m.id), or: _models.length,
          rows: l.children.length, classes: l.children[0].children.map(c => c.attrs.class) };
        const remove = l.children[0].children[l.children[0].children.length - 1];
        remove.listeners.click();
        console.log(JSON.stringify({ afterAdd, validated, afterRemove: _openaiModels.length,
          empty: l.children[0].children[0].text }));
        """
    )
    out = subprocess.run([NODE, "-e", code], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    r = json.loads(out.stdout.strip().splitlines()[-1])
    assert r["afterAdd"]["state"] == ["served-model"]
    assert r["afterAdd"]["or"] == 0
    assert "or-status" not in " ".join(c or "" for c in r["afterAdd"]["classes"])
    assert r["validated"] == []
    assert r["afterRemove"] == 0
    assert r["empty"] == "No OpenAI-compatible models listed"


def test_the_diff_is_sent_and_the_pickers_refresh():
    collect = _function("collectChanges")
    assert "changes.openai_models = oaIds" in collect
    assert "accepted.has('openai_models')" in _src()
    assert "key === 'openai_models'" in _function("_revertField")
    assert "id: 'oa-model-list'" in _function("buildModelsTab")
