"""Explorer thumbnails, client side (2026-12-03).

Drives the real `file-panel.js` helpers under node (tests/js_harness.py):

- a row's <img> has no src until the observer reports it on screen;
- no more than four pictures load at once, and the next starts as one ends;
- a failed picture is removed (the kind icon shows) and not asked for again;
- with Save-Data on, or no IntersectionObserver, rows get icons only;
- the URL carries size, the mtime key and the incognito scope; SVG is shown
  as itself under a size cap; other files get no picture.
"""

from __future__ import annotations

import pytest

from tests.js_harness import requires_node, run_js

pytestmark = requires_node


SCENARIO = r"""
import { decls, fns, makeContext, makeDoc, mod, run, report } from './sandbox.mjs';

const FP = mod('components/file-panel.js');
const CODE = [
  decls(['_thumbObserver', '_thumbQueue', '_thumbInFlight', 'THUMB_MAX_IN_FLIGHT', 'SVG_THUMB_MAX',
         '_thumbFailed', 'THUMB_IMAGE_EXTS', 'THUMB_VIDEO_EXTS', 'IMAGE_EXTS', 'VIDEO_EXTS', 'AUDIO_EXTS',
         '_scopeSid'], FP),
  fns(['getExt', '_scopeQuery', '_fileKind', '_thumbSrc', '_thumbsEnabled', '_resetThumbs', '_observeThumb',
       '_pumpThumbs', '_entryIcon'], FP),
].join('\n\n');

function build({ saveData = false, io = true } = {}) {
  const doc = makeDoc();
  const observers = [];
  class IO {
    constructor(cb, opts) { this.cb = cb; this.opts = opts; this.targets = new Set(); observers.push(this); }
    observe(t) { this.targets.add(t); }
    unobserve(t) { this.targets.delete(t); }
    disconnect() { this.targets.clear(); }
    fire(ts) { this.cb(ts.map(t => ({ target: t, isIntersecting: true }))); }
  }
  const base = {
    console, Math, Set, encodeURIComponent,
    navigator: { connection: { saveData } },
    el(tag, attrs = {}, kids = []) {
      const e = doc.element(tag);
      for (const [k, v] of Object.entries(attrs)) {
        if (k === 'class') e.className = v; else e.setAttribute(k, v);
      }
      for (const k of kids) if (k) e.appendChild(k);
      e.isConnected = true;
      e.remove = function () { e.removed = true; e.isConnected = false; if (e.parentNode) e.parentNode.removeChild(e); };
      return e;
    },
    icon(name) { const e = doc.element('svg'); e.setAttribute('data-icon', name); return e; },
  };
  if (io) base.IntersectionObserver = IO;
  const { ctx } = makeContext(base);
  run(ctx, CODE);
  return { ctx, observers };
}

const out = {};
const entry = (name, extra = {}) => ({ type: 'file', name, path: 'pics/' + name, size: 1000, modified: 1700000000.5, ...extra });

// Lazy: no src until seen; at most four at once.
{
  const h = build();
  h.ctx.ents = Array.from({ length: 6 }, (_, i) => entry(`p${i}.jpg`));
  const cells = run(h.ctx, 'ents.map(e => _entryIcon(e, false))');
  const imgs = cells.map(c => c.children.find(k => k.tagName === 'IMG'));
  out.allHaveImg = imgs.every(Boolean);
  out.srcBeforeObserve = imgs.map(i => i.src || null);
  out.dataSrc0 = imgs[0].dataset.src;
  out.observed = h.observers.length === 1 ? h.observers[0].targets.size : -1;
  h.observers[0].fire(imgs);
  out.loadingAfterFire = imgs.filter(i => i.src).length;
  out.inFlight = run(h.ctx, '_thumbInFlight');
  imgs[0].onload();
  out.loadingAfterOneLoads = imgs.filter(i => i.src).length;
  out.firstHasThumb = cells[0].classList.contains('has-thumb');
  imgs[1].onerror();
  out.loadingAfterOneFails = imgs.filter(i => i.src).length;
  out.failedRemoved = imgs[1].removed === true;
  out.failedRemembered = run(h.ctx, `_thumbFailed.has(${JSON.stringify(imgs[1].dataset.src)})`);
  // The same file again gets no <img>: the icon only.
  const again = run(h.ctx, `_entryIcon(ents[1], false)`);
  out.retriedFailed = again.children.some(k => k.tagName === 'IMG');
  out.kindIcon = again.children[0].getAttribute('data-icon');
  // A new render forgets the queue of the old one.
  run(h.ctx, '_resetThumbs()');
  out.queueAfterReset = run(h.ctx, '_thumbQueue.length');
}

// Save-Data and no IntersectionObserver: icons only.
for (const [name, opts] of [['saveData', { saveData: true }], ['noIO', { io: false }]]) {
  const h = build(opts);
  h.ctx.e = entry('a.png');
  const cell = run(h.ctx, '_entryIcon(e, true)');
  out[name + '_img'] = cell.children.some(k => k.tagName === 'IMG');
  out[name + '_icon'] = cell.children[0].getAttribute('data-icon');
}

// URLs and kinds.
{
  const h = build();
  const src = (e, size, sid) => run(h.ctx, `_thumbSrc(${JSON.stringify(e)}, ${size}, ${JSON.stringify(sid)})`);
  out.url_plain = src(entry('a b.png'), 64, null);
  out.url_incog = src(entry('c.mov'), 256, 'sid1');
  out.url_svg = src(entry('d.svg'), 64, null);
  out.url_svg_big = src(entry('e.svg', { size: 600 * 1024 }), 64, null);
  out.url_txt = src(entry('f.txt'), 64, null);
  out.url_mp3 = src(entry('g.mp3'), 64, null);
  out.kinds = ['a.png', 'b.mp4', 'c.mp3', 'd.txt', 'e.ogg', 'f.HEIC'].map(n => run(h.ctx, `_fileKind(${JSON.stringify(n)})`));
  h.ctx.d = { type: 'dir', name: 'sub', path: 'sub' };
  const dcell = run(h.ctx, '_entryIcon(d, false)');
  out.dirIcon = dcell.children[0].getAttribute('data-icon');
  out.dirImg = dcell.children.some(k => k.tagName === 'IMG');
}

report(out);
"""


@pytest.fixture(scope="module")
def r(tmp_path_factory):
    return run_js(SCENARIO, tmp_path_factory.mktemp("thumbs_client"))


def test_no_picture_is_requested_before_the_row_is_on_screen(r):
    assert r["allHaveImg"]
    assert r["srcBeforeObserve"] == [None] * 6
    assert r["observed"] == 6
    assert r["dataSrc0"].startswith("/api/workspace/thumb?")


def test_at_most_four_load_at_once(r):
    assert r["loadingAfterFire"] == 4
    assert r["inFlight"] == 4
    assert r["loadingAfterOneLoads"] == 5
    assert r["firstHasThumb"]
    assert r["loadingAfterOneFails"] == 6


def test_a_failed_picture_falls_back_to_the_icon_for_good(r):
    assert r["failedRemoved"]
    assert r["failedRemembered"]
    assert r["retriedFailed"] is False
    assert r["kindIcon"] == "image"
    assert r["queueAfterReset"] == 0


@pytest.mark.parametrize("name", ["saveData", "noIO"])
def test_save_data_or_no_observer_means_icons_only(r, name):
    assert r[f"{name}_img"] is False
    assert r[f"{name}_icon"] == "image"


def test_urls_carry_size_mtime_and_scope(r):
    assert r["url_plain"] == "/api/workspace/thumb?path=pics%2Fa%20b.png&size=64&v=1700000000500"
    assert r["url_incog"] == "/api/workspace/thumb?path=pics%2Fc.mov&size=256&v=1700000000500&session_id=sid1"
    assert r["url_svg"] == "/workspace/pics/d.svg"
    assert r["url_svg_big"] is None
    assert r["url_txt"] is None
    assert r["url_mp3"] is None


def test_kind_icons(r):
    assert r["kinds"] == ["image", "film", "music", "file", "music", "image"]
    assert r["dirIcon"] == "folder"
    assert r["dirImg"] is False
