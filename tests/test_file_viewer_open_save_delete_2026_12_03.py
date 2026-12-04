"""The Explorer's file viewer: Delete, and Open/Download that cannot strand an
installed app (2026-12-03).

Three things changed.

- Delete is in the viewer, and it deletes from the folder the open FILE came
  from. `deleteEntry` used to send the Explorer's current folder, so a file
  left open across a session switch was deleted from the wrong place (or 404).
- Open is a full-screen overlay inside the app, not a new tab. The manifest is
  `display: standalone, scope: /`, so in an installed iOS app a new tab to one
  of our URLs is the app's own web view with no way back.
- Download hands the file to the share sheet on touch devices and installed
  apps that can share files, and stays a plain download link on a desktop.

These run the real function bytes under node (tests/js_harness.py).
"""

from __future__ import annotations

import re

import pytest

from tests.js_harness import STATIC_JS, requires_node, run_js

pytestmark = requires_node


def _read(rel: str) -> str:
    return (STATIC_JS / rel).read_text(encoding="utf-8")


def _page_sandbox() -> str:
    m = re.search(r"^export const PAGE_SANDBOX = '([^']+)';", _read("render.js"), re.M)
    assert m, "render.js must export PAGE_SANDBOX"
    return m.group(1)


# A tiny DOM: `el()` the way render.js builds nodes, with listeners kept so a
# scenario can press a button.
FAKE_DOM = r"""
const D = makeDoc();
function mk(tag) {
  const e = D.element(tag);
  e.listeners = {};
  e.addEventListener = (t, f) => { e.listeners[t] = f; };
  e.click = () => { if (e.listeners.click) e.listeners.click(); };
  return e;
}
function el(tag, attrs = {}, children = []) {
  const e = mk(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === 'onClick') e.listeners.click = v;
    else if (k === 'class') e.className = v;
    else if (k === 'style') e.style = v;
    else e.setAttribute(k, v);
  }
  for (const c of children || []) if (c) e.appendChild(c);
  return e;
}
function text(v) { return D.textNode(String(v)); }
function icon(name) { return el('svg', { 'data-icon': name }); }
function find(root, pred) {
  if (!root || !root.childNodes) return null;
  for (const c of root.childNodes) {
    if (c && c.nodeType === 1) {
      if (pred(c)) return c;
      const hit = find(c, pred);
      if (hit) return hit;
    }
  }
  return null;
}
"""


# ── page-viewer.js ──────────────────────────────────────────────────────────

VIEWER_SCENARIO = (
    r"""
import fs from 'node:fs';
import { decls, fns, makeContext, makeDoc, mod, run, report, settle } from './sandbox.mjs';

const PV = mod('components/page-viewer.js');
const RENDER_SRC = fs.readFileSync(mod('render.js'), 'utf8');
const PAGE_SANDBOX = /^export const PAGE_SANDBOX = '([^']+)';/m.exec(RENDER_SRC)[1];
const SHARE_MAX = /^const SHARE_MAX_BYTES = (.+);$/m.exec(fs.readFileSync(PV, 'utf8'))[1];
const CODE = decls(['_PDF_EXT', '_IMAGE_EXT'], PV) + '\n' + fns(['_nameOf', '_pathOf', 'openPageViewer', 'prefersShareSheet', '_authHeaders', '_linkDownload',
                  '_fetchFile', '_tooBigHere', '_notice', '_blobDownload', '_shareNow', 'offerSave',
                  '_shareOrSave', 'saveFromUrl', 'fileSaver'], PV);
"""
    + FAKE_DOM
    + r"""
function build({ standalone = false, touch = false, share = true, canShare = true,
                 shareError = null, size = 10, contentLength = null } = {}) {
  const log = { clicks: [], fetches: [], shares: [], overlays: [], closed: 0, revoked: [], notes: [] };
  const body = mk('body');
  const nav = {};
  if (share) {
    nav.share = (data) => { log.shares.push(data.files.map(f => f.name)); return shareError ? Promise.reject(shareError) : Promise.resolve(); };
    nav.canShare = () => canShare;
  }
  const { ctx } = makeContext({
    console, setTimeout, File, Blob, Promise,
    navigator: nav,
    document: { body, createElement: (tag) => { const a = mk(tag); a.click = () => log.clicks.push({ href: a.href, download: a.download }); return a; } },
    URL: { createObjectURL: () => 'blob:fake', revokeObjectURL: (u) => log.revoked.push(u) },
    fetch: (url, opts) => {
      log.fetches.push({ url, auth: (opts && opts.headers && opts.headers.Authorization) || null });
      const len = contentLength === null ? String(size) : contentLength;
      return Promise.resolve({
        ok: true, status: 200, statusText: 'OK',
        headers: { get: (k) => (k.toLowerCase() === 'content-length' ? len : null) },
        body: { cancel() { log.cancelled = true; } },
        // A chunked reply says nothing up front; the size is only known here.
        blob: () => {
          const b = new Blob(['x'], { type: 'text/plain' });
          Object.defineProperty(b, 'size', { value: size });
          return Promise.resolve(b);
        },
      });
    },
    el, text, icon, PAGE_SANDBOX,
    isStandalone: () => standalone, isTouch: () => touch,
    getAuthToken: () => 'tok',
    openOverlay: (card, opts) => { log.overlays.push({ card, opts }); return () => { log.closed++; }; },
    announce: () => {}, notify: (lvl, msg) => log.notes.push([lvl, msg]),
  });
  run(ctx, `var SHARE_MAX_BYTES = ${SHARE_MAX}; var _closeOpen = null; var _closeOffer = null;\n` + CODE);
  return { ctx, log, body };
}

const out = {};

// Open, in a browser tab.
{
  const { ctx, log, body } = build({ standalone: false });
  ctx.__src = '/workspace/out/page.html?session_id=inc1';
  const close = run(ctx, "openPageViewer(__src, { title: 'page.html' })");
  const overlay = body.childNodes[0];
  const frame = find(overlay, n => n.tagName === 'IFRAME');
  const tab = find(overlay, n => n._classes.has('page-viewer-tab'));
  const closeBtn = find(overlay, n => n._classes.has('page-viewer-close'));
  out.browser = {
    overlayClass: overlay.className,
    frameSrc: frame.getAttribute('src'),
    frameSandbox: frame.getAttribute('sandbox'),
    pageSandbox: PAGE_SANDBOX,
    tabHref: tab && tab.getAttribute('href'),
    tabTarget: tab && tab.getAttribute('target'),
    focusIsClose: log.overlays[0].opts.initialFocus === closeBtn,
    escCloses: typeof log.overlays[0].opts.onClose === 'function',
  };
  log.overlays[0].opts.onClose();          // Escape
  out.browser.afterEsc = { removed: overlay.removed, overlayClosed: log.closed };
  close();                                  // idempotent
  out.browser.afterSecondClose = log.closed;
}

// Open, in an installed app: no new tab, and the Close button closes.
{
  const { ctx, log, body } = build({ standalone: true });
  run(ctx, "openPageViewer('/workspace/a.pdf')");
  const overlay = body.childNodes[0];
  const closeBtn = find(overlay, n => n._classes.has('page-viewer-close'));
  out.standalone = {
    hasTab: !!find(overlay, n => n._classes.has('page-viewer-tab')),
    title: find(overlay, n => n.tagName === 'H2').textContent,
  };
  closeBtn.listeners.click();
  out.standalone.closed = { removed: overlay.removed, overlayClosed: log.closed };
}

// A second Open replaces the first.
{
  const { ctx, body } = build();
  run(ctx, "openPageViewer('/workspace/a.html')");
  const first = body.childNodes[0];
  run(ctx, "openPageViewer('/workspace/b.html')");
  out.replaced = { firstRemoved: first.removed, open: body.childNodes.length };
}

// The "Ready to save" card, if one is showing.
const offerIn = (body) => body.childNodes.find(n => !n.removed && find(n, m => m._classes && m._classes.has('save-offer-card')));

async function save(opts, { prime = false, name = 'notes.txt', tapOffer = true } = {}) {
  const h = build(opts);
  h.ctx.__name = name;
  const saver = run(h.ctx, "fileSaver('/workspace/notes.txt?session_id=inc1', __name)");
  if (prime) { saver.prime(); await settle(); }
  let done = false, result;
  const p = saver.save().then(r => { done = true; result = r; });
  const sharedAtOnce = h.log.shares.length;
  await settle();
  const offer = offerIn(h.body);
  let sharedOnTap = null;
  if (offer && tapOffer) {
    const btn = find(offer, n => n.tagName === 'BUTTON' && n._classes.has('btn-primary'));
    const before = h.log.shares.length;
    btn.listeners.click();
    sharedOnTap = h.log.shares.length - before;   // share() inside the tap
    await p; await settle();
  } else if (!offer) {
    await p; await settle();
  }
  return { result: done ? result : 'pending', offered: !!offer, sharedOnTap, sharedAtOnce, ...h.log, overlays: undefined };
}

out.desktop = await save({ touch: false, standalone: false }, { prime: true });
out.touchPrimed = await save({ touch: true }, { prime: true });
out.touchFirstTap = await save({ touch: true });
out.standaloneDesktop = await save({ touch: false, standalone: true }, { prime: true });
out.cancelled = await save({ touch: true, shareError: Object.assign(new Error('x'), { name: 'AbortError' }) }, { prime: true });
out.cannotShareFile = await save({ touch: true, canShare: false }, { prime: true });
out.tooBig = await save({ touch: true, contentLength: String(60 * 1024 * 1024) }, { prime: true });
out.tooBigChunked = await save({ touch: true, contentLength: '0', size: 60 * 1024 * 1024 }, { prime: true });
out.tooBigInstalled = await save({ touch: true, standalone: true, contentLength: String(60 * 1024 * 1024) }, { prime: true });
out.refusedOffer = await save({ touch: true, shareError: Object.assign(new Error('x'), { name: 'NotAllowedError' }) }, { prime: true, tapOffer: false });
out.noShareApi = await save({ touch: true, share: false }, { prime: true });

report(out);
"""
)


@pytest.fixture(scope="module")
def pv(tmp_path_factory):
    return run_js(VIEWER_SCENARIO, tmp_path_factory.mktemp("pageviewer"))


def test_open_is_an_in_app_overlay_with_the_chat_preview_sandbox(pv):
    b = pv["browser"]
    assert "modal-overlay" in b["overlayClass"] and "page-viewer-overlay" in b["overlayClass"]
    assert b["frameSrc"] == "/workspace/out/page.html?session_id=inc1"
    assert b["frameSandbox"] == b["pageSandbox"] == _page_sandbox()
    assert "allow-same-origin" not in b["frameSandbox"]
    assert "allow-top-navigation" not in b["frameSandbox"]


def test_close_has_focus_and_escape_closes(pv):
    b = pv["browser"]
    assert b["focusIsClose"] and b["escCloses"]
    assert b["afterEsc"] == {"removed": True, "overlayClosed": 1}
    assert b["afterSecondClose"] == 1


def test_a_browser_tab_also_gets_open_in_new_tab(pv):
    assert pv["browser"]["tabHref"] == "/workspace/out/page.html?session_id=inc1"
    assert pv["browser"]["tabTarget"] == "_blank"


def test_an_installed_app_gets_no_new_tab_button(pv):
    assert pv["standalone"]["hasTab"] is False
    assert pv["standalone"]["title"] == "a.pdf"
    assert pv["standalone"]["closed"] == {"removed": True, "overlayClosed": 1}


def test_one_viewer_at_a_time(pv):
    assert pv["replaced"] == {"firstRemoved": True, "open": 1}


def test_a_desktop_keeps_the_plain_download(pv):
    d = pv["desktop"]
    assert d["result"] == "link"
    assert d["fetches"] == [] and d["shares"] == []
    assert d["clicks"] == [{"href": "/workspace/notes.txt?session_id=inc1", "download": "notes.txt"}]


def test_touch_shares_the_prefetched_file_inside_the_tap(pv):
    t = pv["touchPrimed"]
    assert t["result"] == "shared"
    # share() ran before save() yielded: the tap's user activation still holds.
    assert t["sharedAtOnce"] == 1
    assert t["shares"] == [["notes.txt"]]
    assert t["fetches"] == [{"url": "/workspace/notes.txt?session_id=inc1", "auth": "Bearer tok"}]
    assert t["clicks"] == []


def test_touch_without_a_prefetch_asks_for_a_save_tap_then_shares_in_it(pv):
    t = pv["touchFirstTap"]
    assert t["offered"] is True and t["sharedAtOnce"] == 0
    assert t["sharedOnTap"] == 1, "share() runs inside the Save tap, before any await"
    assert len(t["fetches"]) == 1 and t["shares"] == [["notes.txt"]]
    assert t["result"] == "saving"


def test_a_share_refused_for_a_used_up_tap_offers_a_fresh_tap(pv):
    r = pv["refusedOffer"]
    assert r["offered"] is True and r["clicks"] == []


def test_a_big_file_in_the_installed_app_is_refused_with_a_message(pv):
    r = pv["tooBigInstalled"]
    assert r["result"] == "too-big" and r["clicks"] == [] and r["shares"] == []
    assert r["notes"] and r["notes"][0][0] == "error"


def test_an_installed_app_on_a_desktop_also_shares(pv):
    assert pv["standaloneDesktop"]["result"] == "shared"


def test_a_cancelled_share_sheet_is_not_an_error(pv):
    c = pv["cancelled"]
    assert c["result"] == "cancelled" and c["clicks"] == []


@pytest.mark.parametrize("case", ["cannotShareFile"])
def test_a_refused_share_falls_back_to_a_download_of_the_bytes(pv, case):
    r = pv[case]
    assert r["result"] == "blob"
    assert r["clicks"] == [{"href": "blob:fake", "download": "notes.txt"}]


@pytest.mark.parametrize("case", ["tooBig", "tooBigChunked"])
def test_a_big_file_is_not_pulled_into_memory(pv, case):
    r = pv[case]
    assert r["result"] == "link" and r["shares"] == []
    assert r["clicks"] == [{"href": "/workspace/notes.txt?session_id=inc1", "download": "notes.txt"}]


def test_no_share_api_means_the_plain_download(pv):
    r = pv["noShareApi"]
    assert r["result"] == "link" and r["fetches"] == []


# ── mobile.js isStandalone ─────────────────────────────────────────────────

STANDALONE_SCENARIO = r"""
import { fns, makeContext, mod, run, report } from './sandbox.mjs';
const CODE = fns(['isStandalone'], mod('mobile.js'));
const probe = (mm, iosFlag) => {
  const { ctx } = makeContext({
    window: mm === undefined ? {} : { matchMedia: (q) => ({ matches: mm && q === '(display-mode: standalone)' }) },
    navigator: iosFlag === undefined ? {} : { standalone: iosFlag },
  });
  run(ctx, CODE);
  return run(ctx, 'isStandalone()');
};
report({
  tab: probe(false, undefined),
  displayMode: probe(true, undefined),
  ios: probe(false, true),
  iosTab: probe(false, false),
  noMatchMedia: probe(undefined, undefined),
});
"""


def test_is_standalone(tmp_path):
    r = run_js(STANDALONE_SCENARIO, tmp_path)
    r.pop("_stdout", None)
    assert r == {"tab": False, "displayMode": True, "ios": True, "iosTab": False, "noMatchMedia": False}


def test_the_bell_uses_the_shared_check():
    bell = _read("components/notification-bell.js")
    assert "import { isStandalone } from '../mobile.js';" in bell
    assert "!isStandalone()" in bell
    assert "display-mode: standalone" not in bell


# ── file-panel.js: scoped delete, and the viewer's toolbar ─────────────────

DELETE_SCENARIO = r"""
import { decls, fns, makeContext, mod, run, report, settle } from './sandbox.mjs';
const FP = mod('components/file-panel.js');
const CODE = [decls(['_scopeSid'], FP), fns(['_scopeQuery', 'deleteEntry'], FP)].join('\n\n');

async function go(scope, args) {
  const log = { del: [], closed: [], loaded: 0, rendered: 0, asked: 0 };
  const { ctx } = makeContext({
    console, encodeURIComponent,
    confirmDanger: async () => { log.asked++; return true; },
    del: async (url) => { log.del.push(url); },
    _closeViewerFor: (p) => { log.closed.push(p); },
    loadWorkspace: async () => { log.loaded++; },
    renderCurrentTab: () => { log.rendered++; },
    notify: (...a) => { log.error = a; },
    _wsCurrentPath: '',
  });
  run(ctx, CODE);
  ctx._scopeSid = scope;
  ctx.__args = args;
  await run(ctx, 'deleteEntry(...__args)');
  await settle();
  return log;
}

report({
  shared: await go(null, ['out/a b.txt']),
  inheritsScope: await go('inc1', ['out/a.txt']),
  ownScopeOtherView: await go(null, ['out/a.txt', 'file', 'inc1']),
  sharedFileWhileIncognito: await go('inc1', ['out/a.txt', 'file', null]),
  sameScope: await go('inc1', ['out/a.txt', 'file', 'inc1']),
});
"""


def test_delete_goes_to_the_files_own_folder(tmp_path):
    r = run_js(DELETE_SCENARIO, tmp_path)
    r.pop("_stdout", None)
    assert r["shared"]["del"] == ["/workspace/out/a%20b.txt"]
    assert r["shared"]["loaded"] == 1 and r["shared"]["rendered"] == 0
    assert r["inheritsScope"]["del"] == ["/workspace/out/a.txt?session_id=inc1"]
    # A file from another folder: deleted THERE, the listing on screen left alone.
    other = r["ownScopeOtherView"]
    assert other["del"] == ["/workspace/out/a.txt?session_id=inc1"]
    assert other["closed"] == ["out/a.txt"] and other["loaded"] == 0 and other["rendered"] == 1
    assert r["sharedFileWhileIncognito"]["del"] == ["/workspace/out/a.txt"]
    assert r["sharedFileWhileIncognito"]["loaded"] == 0
    assert r["sameScope"]["loaded"] == 1
    for case in r.values():
        assert case["asked"] == 1 and "error" not in case


TOOLBAR_SCENARIO = (
    r"""
import { fns, makeContext, makeDoc, mod, run, report, runScenario, settle } from './sandbox.mjs';
const FP = mod('components/file-panel.js');
const CODE = fns(['_fileScope', '_scopeQuery', '_wsFileUrl', 'downloadWorkspaceFile', '_saverFor', 'renderViewer'], FP);
"""
    + FAKE_DOM
    + r"""
async function toolbar(file, { dirty = false, discard = true, scope = null } = {}) {
  const res = await runScenario((stubbed) => {
    const log = { deletes: [], viewers: [], saves: [], primes: [], asked: 0, windowOpen: 0 };
    const { ctx } = makeContext({
      console, encodeURIComponent,
      el, text, icon,
      canOpenInBrowser: (n) => /\.(html|png|txt)$/.test(n),
      isMarkdown: () => false,
      getLang: () => 'text',
      _state: { currentFile: file, dirty },
      confirmDanger: async (o) => { log.asked++; log.title = o.title; return discard; },
      deleteEntry: (...a) => { log.deletes.push(a); },
      openPageViewer: (src, o) => { log.viewers.push([src, o.title]); },
      fileSaver: (url, name) => ({ prime: () => log.primes.push(url), save: () => log.saves.push([url, name]) }),
      window: { open: () => { log.windowOpen++; } },
    });
    run(ctx, 'var _scopeSid = null; var _saver = null; var _discardAsk = null;\n' + CODE + '\n' + fns(['guardDirty'], FP));
    for (const n of stubbed) run(ctx, `var ${n} = function ${n}_autoStub() {};`);
    ctx._scopeSid = scope;
    return { ctx, log };
  }, async ({ ctx, log }) => {
    const container = mk('div');
    ctx.__c = container;
    run(ctx, 'renderViewer(__c)');
    const buttons = [];
    (function walk(n) { for (const c of n.childNodes || []) { if (c && c.tagName === 'BUTTON') buttons.push(c); if (c && c.nodeType === 1) walk(c); } })(container);
    const byText = (t) => buttons.find(b => b.textContent === t);
    const labels = buttons.map(b => b.textContent).filter(Boolean);   // Back is an icon
    const del = byText('delete');
    const out = { labels, deleteClass: del ? del.className : null };
    byText('open') && byText('open').listeners.click();
    byText('download') && byText('download').listeners.click();
    del && del.listeners.click();
    await settle();
    return { ...out, ...log };
  });
  return res.value;
}

report({
  workspace: await toolbar({ path: 'out/page.html', name: 'page.html', type: 'text', source: 'workspace', content: '<p>', scope: 'inc1' }),
  image: await toolbar({ path: 'pic.png', name: 'pic.png', type: 'image', source: 'workspace', content: 'blob:x' }),
  video: await toolbar({ path: 'clip.mp4', name: 'clip.mp4', type: 'video', source: 'workspace', content: '/workspace/clip.mp4' }),
  memory: await toolbar({ path: 'notes.md', name: 'notes.md', type: 'text', source: 'memory-file', content: '# x' }),
  dirtyKeep: await toolbar({ path: 'a.txt', name: 'a.txt', type: 'text', source: 'workspace', content: 'x' }, { dirty: true, discard: false }),
  dirtyDiscard: await toolbar({ path: 'a.txt', name: 'a.txt', type: 'text', source: 'workspace', content: 'x' }, { dirty: true, discard: true }),
});
"""
)


@pytest.fixture(scope="module")
def tb(tmp_path_factory):
    return run_js(TOOLBAR_SCENARIO, tmp_path_factory.mktemp("toolbar"))


def test_the_viewer_has_a_danger_delete_for_workspace_files(tb):
    w = tb["workspace"]
    assert w["labels"] == ["edit", "open", "download", "delete"]
    assert "fp-btn" in w["deleteClass"] and "danger" in w["deleteClass"]
    # The file's OWN folder, not the Explorer's current one.
    assert w["deletes"] == [["out/page.html", "file", "inc1"]]


def test_open_uses_the_in_app_viewer_not_a_new_window(tb):
    w = tb["workspace"]
    assert w["viewers"] == [["/workspace/out/page.html?session_id=inc1", "page.html"]]
    assert w["windowOpen"] == 0
    assert "window.open" not in _read("components/file-panel.js")


def test_download_goes_through_the_saver_for_the_files_folder(tb):
    assert tb["workspace"]["saves"] == [["/workspace/out/page.html?session_id=inc1", "page.html"]]


def test_small_files_are_prefetched_media_is_not(tb):
    assert tb["workspace"]["primes"] == ["/workspace/out/page.html?session_id=inc1"]
    assert tb["image"]["primes"] == ["/workspace/pic.png"]
    assert tb["video"]["primes"] == []
    assert tb["video"]["labels"] == ["download", "delete"]


def test_a_memory_file_gets_no_delete(tb):
    m = tb["memory"]
    assert "delete" not in m["labels"] and m["deletes"] == []


def test_unsaved_edits_are_asked_about_first(tb):
    assert tb["dirtyKeep"]["asked"] == 1 and tb["dirtyKeep"]["deletes"] == []
    assert tb["dirtyDiscard"]["asked"] == 1 and tb["dirtyDiscard"]["deletes"] == [["a.txt", "file", None]]
    # Asked in the app's own dialog, never the browser's bare confirm() box.
    assert tb["dirtyKeep"]["title"] == "Discard unsaved changes?"


# ── lightbox.js ────────────────────────────────────────────────────────────


def test_the_image_viewer_opens_in_app_and_saves_through_the_share_path():
    lb = _read("components/lightbox.js")
    assert "target: '_blank'" not in lb and "window.open" not in lb
    assert "openPageViewer(item.src" in lb
    assert "fileSaver(item.src, name)" in lb
    assert "if (!saver || !prefersShareSheet()) return;" in lb


def test_the_new_module_is_in_the_offline_shell():
    assert "'/static/js/components/page-viewer.js'" in (STATIC_JS.parent / "sw.js").read_text()


def test_overlay_css_clears_the_notch():
    css = (STATIC_JS.parent / "css" / "modals.css").read_text()
    block = css[css.index(".page-viewer-bar {") :]
    block = block[: block.index("}")]
    assert "env(safe-area-inset-top" in block
    assert ".modal-overlay.page-viewer-overlay" in css


def test_a_picture_is_shown_as_a_fitted_image_not_a_page():
    """2026-12-03: a large picture opened in the viewer's frame showed at full
    size and scrolled. A picture now gets an <img> scaled to fit; pages keep
    the sandboxed frame. The saver's pre-fetched copy is dropped on close."""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "static"
    pv = (root / "js/components/page-viewer.js").read_text()
    assert "_IMAGE_EXT.test(_pathOf(src))" in pv
    assert "page-viewer-image" in pv
    css = (root / "css/modals.css").read_text()
    assert ".page-viewer-image img { max-width: 100%; max-height: 100%; object-fit: contain; }" in css
    fp = (root / "js/components/file-panel.js").read_text()
    body = fp.split("function _disposePreview() {", 1)[1].split("\n}\n", 1)[0]
    assert "_saver = null;" in body
