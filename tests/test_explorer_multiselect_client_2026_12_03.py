"""Explorer multi-select, client side (2026-12-03).

Drives the real `file-panel.js` source under node (tests/js_harness.py):

- the click rules: Ctrl/Cmd toggles, Shift selects a range from the anchor
  (added to the selection only with Ctrl too), checkbox mode toggles on a
  plain click, a plain click opens and clears, Enter always opens;
- Space on a row toggles it and Enter opens it;
- a reload of the same listing keeps what still exists, another listing
  starts empty;
- bulk delete asks ONCE, lists at most five names, sends one DELETE per
  path in the right scope, keeps going past a failure, and reloads once;
- a typed folder path cannot climb out of the workspace.
"""

from __future__ import annotations

import pytest

from tests.js_harness import requires_node, run_js

pytestmark = requires_node


SCENARIO = r"""
import { decls, fns, makeContext, mod, run, report, settle } from './sandbox.mjs';

const FP = mod('components/file-panel.js');
const CODE = [
  decls(['_wsSelected', '_wsAnchor', '_wsSelectMode', '_wsSuppressClick', '_wsVisibleOrder', '_wsRowEls',
         '_wsTreeEl', '_wsSelBar', '_wsSelectBtn', '_scopeSid', '_wsCurrentPath'], FP),
  fns(['_selectionAfterClick', '_selectionForListing', '_bulkDeleteBody', '_selectedPaths', '_setSelection',
       '_clearSelection', '_syncSelection', '_renderSelectionBar', '_onRowActivate', '_onRowSpace',
       '_bulkDelete', '_scopeQuery', '_cleanFolderPath', '_makeActivatable'], FP),
].join('\n\n');

function build() {
  const log = { confirms: [], dels: [], loads: [], notes: [], closed: [], spoken: [], opened: 0 };
  const base = {
    console, Math, Set, Map, JSON, String, encodeURIComponent,
    announce: (m) => log.spoken.push(m),
    isTouch: () => false,
    confirmDanger: async (o) => { log.confirms.push(o); return log.answer ?? true; },
    del: async (url) => { log.dels.push(url); if (url.includes('bad')) throw new Error('boom'); return {}; },
    loadWorkspace: async (o) => { log.loads.push(o); },
    notify: (lvl, msg) => log.notes.push([lvl, msg]),
    _closeViewerFor: (p) => log.closed.push(p),
  };
  const { ctx } = makeContext(base);
  run(ctx, CODE);
  ctx.log = log;
  return ctx;
}

const out = {};

// Pure click rules.
{
  const ctx = build();
  const order = ['a', 'b', 'c', 'd', 'e'];
  const click = (sel, anchor, path, mods) => {
    const r = run(ctx, `_selectionAfterClick(new Set(${JSON.stringify(sel)}), ${JSON.stringify(anchor)}, ${JSON.stringify(order)}, ${JSON.stringify(path)}, ${JSON.stringify(mods)})`);
    return { sel: [...r.selected], anchor: r.anchor };
  };
  out.toggleOn = click([], null, 'b', { toggle: true });
  out.toggleOff = click(['b', 'c'], 'b', 'b', { toggle: true });
  out.rangeDown = click(['a'], 'b', 'd', { range: true });
  out.rangeUp = click([], 'd', 'b', { range: true });
  out.rangeAdd = click(['a'], 'c', 'e', { range: true, toggle: true });
  out.rangeNoAnchor = click([], null, 'c', { range: true });
  out.keep = run(ctx, `[..._selectionForListing(new Set(['x', 'y', 'gone']), 'k', 'k', [{path:'x'},{path:'y'}])]`);
  out.other = run(ctx, `[..._selectionForListing(new Set(['x']), 'k', 'k2', [{path:'x'}])]`);
  out.body3 = run(ctx, `_bulkDeleteBody(['d/one.txt', 'two', 'three'])`);
  out.body7 = run(ctx, `_bulkDeleteBody(['1','2','3','4','5','6','7'])`)[0];
  out.clean = ['a/b', '/a//b/', '..', 'a/../b', './a', '', 'a\\b'].map(p => run(ctx, `_cleanFolderPath(${JSON.stringify(p)})`));
}

// Row activation: what a click, Ctrl+click, Enter and Space do.
{
  const ctx = build();
  run(ctx, `_wsVisibleOrder = ['a', 'b', 'c']; var opened = []; var ent = p => ({ path: p });`);
  const act = (path, ev) => run(ctx, `_onRowActivate(${JSON.stringify(ev)}, ent(${JSON.stringify(path)}), () => opened.push(${JSON.stringify(path)}))`);
  act('a', { type: 'click', ctrlKey: true });
  act('c', { type: 'click', shiftKey: true });
  out.afterCtrlShift = run(ctx, '_selectedPaths()');
  out.openedSoFar = run(ctx, 'opened.slice()');
  act('b', { type: 'click' });
  out.plainWhileSelecting = { opened: run(ctx, 'opened.slice()'), sel: run(ctx, '_selectedPaths()') };
  act('a', { type: 'click' }); act('c', { type: 'click' });
  out.lastOffEnds = run(ctx, '_selectedPaths()');
  act('b', { type: 'click' });
  out.plainOpensWhenNothingSelected = { opened: run(ctx, 'opened.slice()'), sel: run(ctx, '_selectedPaths()') };
  run(ctx, `opened.length = 0; var box = { target: { closest: (q) => q === '.fp-check' ? {} : null }, type: 'click' };`);
  run(ctx, `_onRowActivate(box, ent('a'), () => opened.push('a'))`);
  run(ctx, `_onRowActivate(box, ent('c'), () => opened.push('c'))`);
  out.boxToggles = { opened: run(ctx, 'opened.slice()'), sel: run(ctx, '_selectedPaths()') };
  run(ctx, `_onRowActivate(box, ent('a'), () => opened.push('a'))`);
  out.boxUntoggles = run(ctx, '_selectedPaths()');
  run(ctx, `_wsSelected = new Set(); _wsAnchor = null; opened.length = 0; opened.push('b');`);
  run(ctx, '_wsSelectMode = true');
  act('a', { type: 'click' });
  act('c', { type: 'click' });
  out.modeToggles = run(ctx, '_selectedPaths()');
  act('a', { type: 'keydown', key: 'Enter' });
  out.enterOpensInMode = run(ctx, 'opened.slice()');
  run(ctx, `_wsSelectMode = true; _wsSuppressClick = true;`);
  act('b', { type: 'click' });
  out.suppressed = run(ctx, `[_selectedPaths(), _wsSuppressClick]`);
  run(ctx, `_wsSelected = new Set(); _wsAnchor = null;`);
  run(ctx, `_onRowSpace({ shiftKey: false }, ent('b'))`);
  run(ctx, `_onRowSpace({ shiftKey: true }, ent('c'))`);
  out.space = run(ctx, '_selectedPaths()');

  // _makeActivatable routes Space to onSpace and Enter to onActivate.
  run(ctx, `
    var calls = [];
    var node = { attrs: {}, listeners: {}, setAttribute(k, v) { this.attrs[k] = v; },
      addEventListener(t, f) { this.listeners[t] = f; } };
    _makeActivatable(node, 'Open x', () => calls.push('open'), { onSpace: () => calls.push('space') });
    var key = k => node.listeners.keydown({ key: k, target: node, preventDefault() {} });
    key(' '); key('Enter');
    var plain = { attrs: {}, listeners: {}, setAttribute(k, v) { this.attrs[k] = v; },
      addEventListener(t, f) { this.listeners[t] = f; } };
    _makeActivatable(plain, 'Go', () => calls.push('plain'));
    plain.listeners.keydown({ key: ' ', target: plain, preventDefault() {} });
  `);
  out.keys = run(ctx, 'calls.slice()');
}

// Bulk delete: one confirm, one DELETE per path, failures reported, one reload.
{
  const ctx = build();
  run(ctx, `_scopeSid = 'inc1'; _wsCurrentPath = 'here'; _wsSelected = new Set(['here/a b.txt', 'here/bad', 'here/sub']);`);
  const done = await run(ctx, `_bulkDelete(['here/a b.txt', 'here/bad', 'here/sub'])`);
  await settle();
  out.del = {
    done,
    confirms: ctx.log.confirms.length,
    title: ctx.log.confirms[0].title,
    dels: ctx.log.dels,
    closed: ctx.log.closed,
    loads: ctx.log.loads,
    notes: ctx.log.notes,
    cleared: run(ctx, '_wsSelected.size'),
  };
  const ctx2 = build();
  ctx2.log.answer = false;
  const kept = await run(ctx2, `_bulkDelete(['x', 'y'])`);
  out.declined = { kept, dels: ctx2.log.dels.length, loads: ctx2.log.loads.length };
}

report(out);
"""


@pytest.fixture(scope="module")
def r(tmp_path_factory):
    return run_js(SCENARIO, tmp_path_factory.mktemp("multiselect_client"))


def test_ctrl_toggles_and_moves_the_anchor(r):
    assert r["toggleOn"] == {"sel": ["b"], "anchor": "b"}
    assert r["toggleOff"] == {"sel": ["c"], "anchor": "b"}


def test_shift_selects_a_range_from_the_anchor(r):
    assert sorted(r["rangeDown"]["sel"]) == ["b", "c", "d"]
    assert r["rangeDown"]["anchor"] == "b"
    assert sorted(r["rangeUp"]["sel"]) == ["b", "c", "d"]
    assert sorted(r["rangeAdd"]["sel"]) == ["a", "c", "d", "e"]
    assert r["rangeNoAnchor"] == {"sel": ["c"], "anchor": "c"}


def test_a_reload_keeps_what_still_exists_and_another_listing_starts_empty(r):
    assert sorted(r["keep"]) == ["x", "y"]
    assert r["other"] == []


def test_rows_select_with_modifiers_and_open_with_a_plain_click_or_enter(r):
    assert r["afterCtrlShift"] == ["a", "b", "c"]
    assert r["openedSoFar"] == []
    assert r["plainOpensWhenNothingSelected"] == {"opened": ["b"], "sel": []}
    assert r["modeToggles"] == ["a", "c"]
    assert r["enterOpensInMode"] == ["b", "a"]
    assert r["suppressed"] == [[], False], "the click that ends a long press does not toggle"


def test_a_plain_click_while_selecting_toggles_instead_of_dropping_the_selection(r):
    assert r["plainWhileSelecting"] == {"opened": [], "sel": ["a", "c"]}
    assert r["lastOffEnds"] == [], "unticking the last row ends selecting"


def test_the_checkbox_toggles_and_never_opens(r):
    assert r["boxToggles"] == {"opened": [], "sel": ["a", "c"]}
    assert r["boxUntoggles"] == ["c"]


def test_space_toggles_and_enter_opens(r):
    assert r["space"] == ["b", "c"]
    assert r["keys"] == ["space", "open", "plain"]


def test_bulk_delete_asks_once_and_deletes_each_path(r):
    d = r["del"]
    assert d["done"] is True
    assert d["confirms"] == 1
    assert d["title"] == "Delete 3 items?"
    assert d["dels"] == [
        "/workspace/here/a%20b.txt?session_id=inc1",
        "/workspace/here/bad?session_id=inc1",
        "/workspace/here/sub?session_id=inc1",
    ]
    assert d["closed"] == ["here/a b.txt", "here/sub"]
    assert d["loads"] == [{"path": "here"}]
    assert len(d["notes"]) == 1 and d["notes"][0][0] == "error" and "2 of 3" in d["notes"][0][1]
    assert d["cleared"] == 0


def test_declining_deletes_nothing(r):
    assert r["declined"] == {"kept": False, "dels": 0, "loads": 0}


def test_the_confirm_lists_at_most_five_names(r):
    assert r["body3"][0] == "one.txt, two, three."
    assert r["body7"] == "1, 2, 3, 4, 5 and 2 more."


def test_a_typed_folder_cannot_leave_the_workspace(r):
    assert r["clean"] == ["a/b", "a/b", None, None, "a", "", "a/b"]
