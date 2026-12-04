"""Move and Archive ask in the app's own dialog, not window.prompt().

Drives the real `file-panel.js` and `modals/prompt.js` sources under node
(tests/js_harness.py).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.js_harness import requires_node, run_js

ROOT = Path(__file__).resolve().parents[1]

SCENARIO = r"""
import { decls, fns, makeContext, mod, run, report, settle } from './sandbox.mjs';

const FP = mod('components/file-panel.js');
const CODE = [
  decls(['_wsSelected', '_wsAnchor', '_wsSelectMode', '_scopeSid', '_wsCurrentPath', '_wsParent', '_wsEntries'], FP),
  fns(['_pickFolder', '_bulkArchive', '_cleanFolderPath', '_scopeBody', '_clearSelection', '_setSelection'], FP),
].join('\n\n');

function build(answers, sheetPick) {
  const log = { prompts: [], posts: [], notes: [], loads: [] };
  const base = {
    console, Math, Set, Map, JSON, String,
    announce: () => {}, _syncSelection: () => {}, _renderSelectionBar: () => {},
    _sortedWsEntries: (e) => e,
    actionSheet: async () => sheetPick,
    promptText: async (o) => { log.prompts.push(o); return answers.shift() ?? null; },
    post: async (url, body) => { log.posts.push([url, body]); return { name: body.name, files: 2 }; },
    notify: (lvl, msg) => log.notes.push([lvl, msg]),
    loadWorkspace: async (o) => { log.loads.push(o); },
    window: { prompt: () => { throw new Error('window.prompt used'); } },
  };
  const { ctx } = makeContext(base);
  run(ctx, CODE);
  run(ctx, `_scopeSid = ''; _wsCurrentPath = 'pics'; _wsParent = ''; _wsEntries = []; _wsSelected = new Set(); _wsAnchor = null; _wsSelectMode = false;`);
  ctx.log = log;
  return ctx;
}

const out = {};

{
  const ctx = build(['  album/2026 '], '\u0001');
  out.typed = await run(ctx, `_pickFolder(['pics/a.png'])`);
  const p = ctx.log.prompts[0];
  out.prompt = { title: p.title, value: p.value, verb: p.verb, allowEmpty: p.allowEmpty,
                 bad: p.validate('../x'), good: p.validate('a/b') };
}
{
  const ctx = build([null], '\u0001');
  out.cancelled = await run(ctx, `_pickFolder(['pics/a.png'])`);
}
{
  const ctx = build(['holiday.zip'], null);
  await run(ctx, `_bulkArchive(['pics/a.png', 'pics/b.png'])`);
  await settle();
  const p = ctx.log.prompts[0];
  out.archive = { value: p.value, selectUntil: p.selectUntil, verb: p.verb,
                  slash: p.validate('a/b.zip'), ok: p.validate('b.zip'),
                  post: ctx.log.posts[0], loads: ctx.log.loads.length };
}
{
  const ctx = build([null], null);
  await run(ctx, `_bulkArchive(['pics/a.png'])`);
  out.archiveCancel = ctx.log.posts.length;
}

report(out);
"""


@pytest.fixture(scope="module")
def r(tmp_path_factory):
    return run_js(SCENARIO, tmp_path_factory.mktemp("prompt_dialog"))


def test_file_panel_never_calls_window_prompt():
    src = (ROOT / "static/js/components/file-panel.js").read_text()
    assert "window.prompt(" not in src


@requires_node
def test_a_typed_folder_goes_through_the_dialog(r):
    assert r["typed"] == "album/2026"
    assert r["prompt"]["title"] == "Move to which folder?"
    assert r["prompt"]["value"] == "pics"
    assert r["prompt"]["verb"] == "Move"
    assert r["prompt"]["allowEmpty"] is True
    assert r["prompt"]["bad"]
    assert r["prompt"]["good"] == ""


@requires_node
def test_cancelling_the_folder_dialog_moves_nothing(r):
    assert r["cancelled"] is None


@requires_node
def test_archive_name_comes_from_the_dialog(r):
    a = r["archive"]
    assert a["value"] == "pics.zip"
    assert a["selectUntil"] == ".zip"
    assert a["verb"] == "Archive"
    assert a["slash"]
    assert a["ok"] == ""
    assert a["post"][0] == "/api/workspace/archive"
    assert a["post"][1]["name"] == "holiday.zip"
    assert a["post"][1]["paths"] == ["pics/a.png", "pics/b.png"]
    assert a["loads"] == 1


@requires_node
def test_cancelling_the_archive_dialog_posts_nothing(r):
    assert r["archiveCancel"] == 0


def test_prompt_dialog_is_a_form_with_focus_on_the_field():
    src = (ROOT / "static/js/components/modals/prompt.js").read_text()
    assert "window.prompt(" not in src.split("\nimport", 1)[1]
    assert "initialFocus: input" in src
    assert "onSubmit: accept" in src
