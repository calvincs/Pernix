"""Workspace links in the chat point at this server, on any device.

The agent shared a page it made as `http://localhost:8090/workspace/x.html`
(the system prompt told it to), as a container path, as `file://`, or as a
bare relative path. On a phone or another computer localhost is that device,
a relative path resolved against the app's root and found nothing, and file:
was dropped by the sanitizer. Four changes, each driven here:

1. `render.js` maps every workspace spelling to this page's own origin +
   `/workspace/<path>` (scoped with `?session_id=` in an incognito chat) and
   marks it `data-ws-path`; external links are left alone. Video, audio and
   page previews carry the incognito scope too (they did not).
2. `sw.js` treats only `/` as the app shell: a workspace file opened in a tab
   was being stored over the cached app, and a slow one answered by it.
3. A signed-out page load of `/workspace/...` is sent to the login screen
   (`/?open=<path>`) instead of a raw JSON 401; a script's fetch still gets
   the 401. The app opens the path after sign-in, only if it is a same-origin
   `/workspace/` path.
4. The prompt says: localhost is for the agent to look; share relative links.
"""

from __future__ import annotations

import pytest

from tests.js_harness import requires_node, run_js

ORIGIN = "https://pernix.test:8090"

SCENARIO = r"""
import fs from 'node:fs';
import { APP, decls, fns, makeContext, mod, run, report } from './sandbox.mjs';

const RENDER = mod('render.js');
const SW = mod('../sw.js');
const MARKED = mod('../vendor/marked.min.js');
const out = {};

// ── a small fake DOM: just what the link and media passes touch ─────────────
function makeDom() {
  function matches(node, sel) {
    return sel.split(',').map(s => s.trim()).some(one => {
      const m = /^([a-z]*)(?:\[([a-z-]+)\])?$/i.exec(one);
      if (!m) throw new Error('selector not supported: ' + one);
      if (m[1] && node.tagName !== m[1].toUpperCase()) return false;
      if (m[2] && !(m[2] in node.attrs)) return false;
      return true;
    });
  }
  function textNode(v) { return { nodeType: 3, parent: null, get textContent() { return v; } }; }
  function element(tag) {
    const e = {
      nodeType: 1, tagName: tag.toUpperCase(), attrs: {}, childNodes: [], parent: null, style: {},
      handlers: {}, className: '',
      setAttribute(k, v) { e.attrs[k] = String(v); },
      getAttribute(k) { return k in e.attrs ? e.attrs[k] : null; },
      removeAttribute(k) { delete e.attrs[k]; },
      addEventListener(t, f) { (e.handlers[t] = e.handlers[t] || []).push(f); },
      click() { (e.handlers.click || []).forEach(f => f({ preventDefault() {}, stopPropagation() {} })); },
      appendChild(c) { if (c.parent) c.parent.childNodes.splice(c.parent.childNodes.indexOf(c), 1);
                       c.parent = e; e.childNodes.push(c); return c; },
      after(c) { const p = e.parent; c.parent = p; p.childNodes.splice(p.childNodes.indexOf(e) + 1, 0, c); },
      replaceWith(c) { const p = e.parent; c.parent = p; p.childNodes[p.childNodes.indexOf(e)] = c; e.parent = null; },
      remove() { if (e.parent) e.parent.childNodes.splice(e.parent.childNodes.indexOf(e), 1); e.parent = null; },
      closest(sel) { for (let n = e; n && n.nodeType === 1; n = n.parent) if (matches(n, sel)) return n; return null; },
      querySelectorAll(sel) {
        const acc = [];
        const walk = n => n.childNodes.forEach(c => { if (c.nodeType === 1) { if (matches(c, sel)) acc.push(c); walk(c); } });
        walk(e);
        return acc;
      },
      get textContent() { return e.childNodes.map(c => c.textContent).join(''); },
      set textContent(v) { e.childNodes = [textNode(v)]; },
      classList: { add() {}, contains() { return false; } },
    };
    return e;
  }
  return { createElement: element, createTextNode: textNode };
}

const LOCATION = { origin: 'https://pernix.test:8090', host: 'pernix.test:8090', port: '8090', protocol: 'https:' };

const CODE = [
  decls(['_marked', 'DOUBLE_TILDE_DEL', 'CHAT_IMAGE_EXT', '_imageQuery', 'LOOPBACK_HOSTS', 'WS_PREFIX',
         'CHAT_VIDEO_EXT', 'CHAT_AUDIO_EXT', 'CHAT_PAGE_EXT', 'PAGE_SANDBOX'], RENDER),
  fns(['el', 'text', 'initMarked', 'workspaceFileSrc', 'setChatImageScope', '_wsSegments', '_effectivePort',
       'chatLinkHref', 'enhanceChatLinks', '_mediaPlayer', '_pagePreview', 'enhanceChatMedia'], RENDER),
].join('\n\n');

const document = makeDom();
const { ctx } = makeContext({ console, URL, location: LOCATION, document });
run(ctx, fs.readFileSync(MARKED, 'utf8'));
run(ctx, CODE);

const link = h => { ctx.__h = h; return run(ctx, 'JSON.stringify(chatLinkHref(__h))'); };
const L = {
  relative: 'frog-pond/frog-pond.html',
  dotSlash: './frog-pond/frog-pond.html',
  prefixed: '/workspace/frog-pond/frog-pond.html',
  barePrefix: 'workspace/frog-pond/frog-pond.html',
  dataPrefix: 'data/workspace/frog-pond/frog-pond.html',
  container: '/app/data/workspace/frog-pond/frog-pond.html',
  fileUrl: 'file:///app/data/workspace/frog-pond/frog-pond.html',
  localhostWs: 'http://localhost:8090/workspace/frog-pond/frog-pond.html',
  localhostOtherPortWs: 'http://127.0.0.1:9999/workspace/frog-pond/frog-pond.html',
  anyHostWs: 'http://0.0.0.0:8090/workspace/frog-pond/frog-pond.html',
  v6Ws: 'http://[::1]:8090/workspace/frog-pond/frog-pond.html',
  localhostSamePortApp: 'https://localhost:8090/docs',
  localhostOtherPortApp: 'http://localhost:3000/frog.html',
  sameOriginWs: 'https://pernix.test:8090/workspace/a.html',
  spaces: 'my pages/Frog Pond.html',
  encoded: 'my%20pages/Frog%20Pond.html',
  hash: 'frog-pond/frog-pond.html#lily',
  localhostQuery: 'http://localhost:8090/workspace/a.html?session_id=old',
  external: 'https://example.com/workspace/a.html',
  externalPlain: 'https://example.com/page',
  mailto: 'mailto:someone@example.com',
  js: 'javascript:alert(1)',
  anchor: '#section',
  protoRel: '//example.com/a.html',
  staticPath: '/static/img/favicon.png',
  traversal: '../secrets.txt',
  traversalWs: '/workspace/a/../../etc/passwd',
  traversalLocalhost: 'http://localhost:8090/workspace/../api/settings',
  traversalEncoded: 'a/%2e%2e/b.html',
  traversalFile: 'file:///app/data/workspace/../../etc/passwd',
  fileOutside: 'file:///etc/passwd',
  empty: '',
};
out.links = {};
for (const [k, v] of Object.entries(L)) out.links[k] = JSON.parse(link(v));

run(ctx, "setChatImageScope('inc 1')");
out.incognitoLink = JSON.parse(link('frog-pond/frog-pond.html'));
out.incognitoLocalhost = JSON.parse(link('http://localhost:8090/workspace/a.html?session_id=other'));
run(ctx, 'setChatImageScope(null)');

// marked: a file: link is mapped before the sanitizer could drop it.
run(ctx, 'initMarked()');
ctx.__md = '[pond](file:///app/data/workspace/frog-pond/frog-pond.html) and [web](https://example.com/x)';
out.markedHtml = run(ctx, '_marked.parse(__md)');

// enhanceChatLinks + enhanceChatMedia over a rendered message, incognito.
function message(build) {
  const root = document.createElement('div');
  build(root, (tag, attrs = {}, kids = []) => {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
    kids.forEach(k => e.appendChild(typeof k === 'string' ? document.createTextNode(k) : k));
    return e;
  });
  return root;
}
run(ctx, "setChatImageScope('inc1')");
const msg = message((root, h) => {
  root.appendChild(h('p', {}, [h('a', { href: 'clips/run.mp4' }, ['Play'])]));
  root.appendChild(h('p', {}, [h('a', { href: 'http://localhost:8090/workspace/frog-pond/frog-pond.html' }, ['Frog pond'])]));
  root.appendChild(h('p', {}, [h('img', { src: 'sounds/croak.mp3', alt: 'croak' })]));
  root.appendChild(h('p', {}, [h('a', { href: 'https://example.com/', 'data-ws-path': 'spoofed.html' }, ['ext'])]));
});
ctx.__msg = msg;
run(ctx, 'enhanceChatLinks(__msg); enhanceChatMedia(__msg)');
const anchors = msg.querySelectorAll('a');
out.msgAnchors = anchors.map(a => ({ href: a.getAttribute('href'), ws: a.getAttribute('data-ws-path') }));
out.videoSrc = msg.querySelectorAll('video').map(v => v.getAttribute('src'));
out.audioSrc = msg.querySelectorAll('audio').map(v => v.getAttribute('src'));
const btn = msg.querySelectorAll('button')[0];
btn.click();
out.iframeSrc = msg.querySelectorAll('iframe').map(f => f.getAttribute('src'));
out.iframeSandbox = msg.querySelectorAll('iframe').map(f => f.getAttribute('sandbox'));

run(ctx, 'setChatImageScope(null)');
const plain = message((root, h) => root.appendChild(h('p', {}, [h('a', { href: 'clips/run.mp4' }, ['Play'])])));
ctx.__plain = plain;
run(ctx, 'enhanceChatLinks(__plain); enhanceChatMedia(__plain)');
out.plainVideoSrc = plain.querySelectorAll('video').map(v => v.getAttribute('src'));

// ── sw.js: only / is the shell ──────────────────────────────────────────────
{
  const { ctx: sw } = makeContext({ URL });
  run(sw, fns(['_isShellNavigation'], SW));
  const nav = (url, mode = 'navigate') => { sw.__r = { url, mode }; return run(sw, '_isShellNavigation(__r)'); };
  out.sw = {
    root: nav('https://pernix.test:8090/'),
    rootQuery: nav('https://pernix.test:8090/?session=abc'),
    workspace: nav('https://pernix.test:8090/workspace/frog-pond/frog-pond.html'),
    wsview: nav('https://pernix.test:8090/wsview/grant/x.html'),
    docs: nav('https://pernix.test:8090/docs'),
    rootFetch: nav('https://pernix.test:8090/', 'cors'),
  };
  out.swHandlerUsesGuard = /if \(_isShellNavigation\(event\.request\)\)/.test(fs.readFileSync(SW, 'utf8'));
}

// ── app.js: ?open= after sign-in ─────────────────────────────────────────────
{
  const APP_CODE = [
    decls(['OPEN_PENDING_KEY', 'OPEN_LAST_KEY', 'OPEN_LOOP_MS'], APP),
    fns(['safeOpenPath', '_resumeOpenRequest'], APP),
  ].join('\n\n');

  async function openCase({ search, authOk = true, storage = {} }) {
    const store = Object.assign({}, storage);
    const res = { replaced: null, opened: null, url: null, fetched: 0 };
    const loc = Object.assign({}, LOCATION, {
      pathname: '/', search, hash: '',
      replace: u => { res.replaced = u; },
    });
    const { ctx: a } = makeContext({
      console, URL, URLSearchParams, JSON, Date,
      location: loc,
      history: { replaceState: (_s, _t, u) => { res.url = u; } },
      sessionStorage: {
        getItem: k => (k in store ? store[k] : null),
        setItem: (k, v) => { store[k] = String(v); },
        removeItem: k => { delete store[k]; },
      },
      getAuthToken: () => 'tok',
      fetch: async () => { res.fetched++; return { ok: authOk }; },
      openWorkspaceFile: p => { res.opened = p; },
    });
    run(a, APP_CODE);
    await run(a, '_resumeOpenRequest()');
    res.store = store;
    return res;
  }
  const q = p => '?open=' + encodeURIComponent(p);
  out.open = {
    ok: await openCase({ search: q('/workspace/frog%20pond/x.html?session_id=s1') }),
    notSignedIn: await openCase({ search: q('/workspace/a.html'), authOk: false }),
    evil: await openCase({ search: q('https://evil.example/workspace/a.html') }),
    protoRel: await openCase({ search: q('//evil.example/workspace/a.html') }),
    api: await openCase({ search: q('/api/settings') }),
    traversal: await openCase({ search: q('/workspace/../api/settings') }),
    traversalEnc: await openCase({ search: q('/workspace/%2e%2e/api/settings') }),
    keepsOtherParams: await openCase({ search: '?session=abc&open=' + encodeURIComponent('/workspace/a.html') }),
    loop: await openCase({
      search: q('/workspace/frog%20pond/x.html'),
      storage: { pernix_open_last: JSON.stringify({ path: '/workspace/frog%20pond/x.html', at: Date.now() }) },
    }),
    nothing: await openCase({ search: '' }),
  };
}

report(out);
"""


@pytest.fixture(scope="module")
def js(tmp_path_factory):
    return run_js(SCENARIO, tmp_path_factory.mktemp("chatlinks"))


WS = f"{ORIGIN}/workspace/frog-pond/frog-pond.html"


@requires_node
@pytest.mark.parametrize(
    "case",
    [
        "relative",
        "dotSlash",
        "prefixed",
        "barePrefix",
        "dataPrefix",
        "container",
        "fileUrl",
        "localhostWs",
        "localhostOtherPortWs",
        "anyHostWs",
        "v6Ws",
    ],
)
def test_every_spelling_of_a_workspace_link_points_at_this_server(js, case):
    got = js["links"][case]
    assert got == {"href": WS, "wsPath": "frog-pond/frog-pond.html"}


@requires_node
def test_names_with_spaces_are_encoded_once(js):
    want = {"href": f"{ORIGIN}/workspace/my%20pages/Frog%20Pond.html", "wsPath": "my pages/Frog Pond.html"}
    assert js["links"]["spaces"] == want
    assert js["links"]["encoded"] == want


@requires_node
def test_fragment_is_kept_and_a_stale_query_dropped(js):
    assert js["links"]["hash"]["href"] == WS + "#lily"
    assert js["links"]["localhostQuery"]["href"] == f"{ORIGIN}/workspace/a.html"


@requires_node
def test_same_port_localhost_app_path_moves_to_this_origin_without_a_ws_mark(js):
    assert js["links"]["localhostSamePortApp"] == {"href": f"{ORIGIN}/docs", "wsPath": None}
    # Another local service (a dev server on another port) is not ours.
    assert js["links"]["localhostOtherPortApp"] is None


@requires_node
def test_already_correct_links_are_marked(js):
    assert js["links"]["sameOriginWs"] == {"href": f"{ORIGIN}/workspace/a.html", "wsPath": "a.html"}


@requires_node
@pytest.mark.parametrize(
    "case",
    [
        "external",
        "externalPlain",
        "mailto",
        "js",
        "anchor",
        "protoRel",
        "staticPath",
        "traversal",
        "traversalWs",
        "traversalLocalhost",
        "traversalEncoded",
        "traversalFile",
        "fileOutside",
        "empty",
    ],
)
def test_external_and_escaping_links_are_left_alone(js, case):
    assert js["links"][case] is None


@requires_node
def test_incognito_links_carry_the_session_scope(js):
    assert js["incognitoLink"]["href"] == f"{WS}?session_id=inc%201"
    # The incognito scope replaces whatever query the link came with.
    assert js["incognitoLocalhost"]["href"] == f"{ORIGIN}/workspace/a.html?session_id=inc%201"


@requires_node
def test_a_file_link_survives_markdown_as_a_workspace_url(js):
    html = js["markedHtml"]
    assert f'href="{WS}"' in html
    assert "file:" not in html
    assert 'href="https://example.com/x"' in html


@requires_node
def test_rendered_message_links_are_rewritten_and_marked(js):
    anchors = js["msgAnchors"]
    assert anchors[0] == {"href": f"{ORIGIN}/workspace/clips/run.mp4?session_id=inc1", "ws": "clips/run.mp4"}
    assert anchors[1] == {"href": f"{WS}?session_id=inc1", "ws": "frog-pond/frog-pond.html"}
    # A data-ws-path written into the message itself is not trusted.
    assert anchors[2] == {"href": "https://example.com/", "ws": None}


@requires_node
def test_incognito_media_and_previews_load_from_the_sessions_folder(js):
    assert js["videoSrc"] == ["/workspace/clips/run.mp4?session_id=inc1"]
    assert js["audioSrc"] == ["/workspace/sounds/croak.mp3?session_id=inc1"]
    assert js["iframeSrc"] == ["/workspace/frog-pond/frog-pond.html?session_id=inc1"]
    assert "allow-same-origin" not in js["iframeSandbox"][0]
    # An ordinary chat keeps the plain URL.
    assert js["plainVideoSrc"] == ["/workspace/clips/run.mp4"]


@requires_node
def test_service_worker_treats_only_root_as_the_shell(js):
    sw = js["sw"]
    assert sw["root"] is True and sw["rootQuery"] is True
    assert sw["workspace"] is False and sw["wsview"] is False and sw["docs"] is False
    assert sw["rootFetch"] is False
    assert js["swHandlerUsesGuard"]


@requires_node
def test_open_after_sign_in_goes_to_the_file(js):
    ok = js["open"]["ok"]
    assert ok["replaced"] == "/workspace/frog%20pond/x.html?session_id=s1"
    assert ok["url"] == "/"
    assert "pernix_open_after_login" not in ok["store"]


@requires_node
def test_open_waits_for_sign_in(js):
    r = js["open"]["notSignedIn"]
    assert r["replaced"] is None
    assert r["store"]["pernix_open_after_login"] == "/workspace/a.html"
    assert r["url"] == "/"


@requires_node
@pytest.mark.parametrize("case", ["evil", "protoRel", "api", "traversal", "traversalEnc"])
def test_open_refuses_anything_but_a_workspace_path_here(js, case):
    r = js["open"][case]
    assert r["replaced"] is None and r["opened"] is None
    assert r["fetched"] == 0
    assert r["url"] == "/"


@requires_node
def test_open_keeps_other_parameters(js):
    r = js["open"]["keepsOtherParams"]
    assert r["url"] == "/?session=abc"
    assert r["replaced"] == "/workspace/a.html"


@requires_node
def test_open_does_not_loop_when_the_page_bounces_back(js):
    r = js["open"]["loop"]
    assert r["replaced"] is None
    assert r["opened"] == "frog pond/x.html"


@requires_node
def test_no_open_parameter_does_nothing(js):
    r = js["open"]["nothing"]
    assert r["fetched"] == 0 and r["url"] is None and r["replaced"] is None


# ---------------------------------------------------------------------------
# Server: a signed-out page load goes to the login screen; a fetch gets 401.
# ---------------------------------------------------------------------------


class _Recorder:
    def __init__(self):
        self.messages: list[dict] = []
        self.reached_inner = False

    async def inner(self, scope, receive, send):
        self.reached_inner = True

    async def send(self, message):
        self.messages.append(message)

    @property
    def start(self) -> dict:
        return next(m for m in self.messages if m.get("type") == "http.response.start")


@pytest.fixture
def network_mode(monkeypatch):
    monkeypatch.setattr("config.settings.network_enabled", True)
    monkeypatch.setattr("config.settings.auth_token", "correct-horse-battery-staple")
    monkeypatch.setattr("config.settings.trust_local_requests", True)


async def _call(path, headers, query=b"", method="GET", raw_path=None):
    from api.app import _AuthMiddleware

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "client": ("10.0.0.5", 5000),
        "headers": headers,
        "query_string": query,
    }
    if raw_path is not None:
        scope["raw_path"] = raw_path
    rec = _Recorder()
    await _AuthMiddleware(rec.inner)(scope, lambda: None, rec.send)
    return rec


def _location(rec) -> str | None:
    for k, v in rec.start["headers"]:
        if k == b"location":
            return v.decode()
    return None


async def test_signed_out_page_load_of_a_workspace_file_goes_to_login(network_mode):
    rec = await _call(
        "/workspace/frog pond/x.html",
        [(b"sec-fetch-mode", b"navigate"), (b"accept", b"text/html")],
        query=b"session_id=s1&token=nope",
        raw_path=b"/workspace/frog%20pond/x.html",
    )
    assert not rec.reached_inner
    assert rec.start["status"] == 302
    loc = _location(rec)
    assert loc == "/?open=%2Fworkspace%2Ffrog%2520pond%2Fx.html%3Fsession_id%3Ds1"
    assert "token" not in loc


async def test_accept_html_without_fetch_metadata_counts_as_a_page_load(network_mode):
    rec = await _call("/workspace/a.html", [(b"accept", b"text/html,application/xhtml+xml")])
    assert rec.start["status"] == 302
    assert _location(rec) == "/?open=%2Fworkspace%2Fa.html"


async def test_a_scripts_fetch_still_gets_a_json_401(network_mode):
    rec = await _call("/workspace/a.html", [(b"sec-fetch-mode", b"cors"), (b"accept", b"text/html")])
    assert rec.start["status"] == 401
    rec = await _call("/workspace/a.html", [(b"accept", b"application/json")])
    assert rec.start["status"] == 401


async def test_only_workspace_paths_redirect(network_mode):
    rec = await _call("/api/sessions", [(b"sec-fetch-mode", b"navigate")])
    assert rec.start["status"] == 401
    rec = await _call("/workspaces-elsewhere", [(b"sec-fetch-mode", b"navigate")])
    assert rec.start["status"] == 401
    rec = await _call("/workspace/a.html", [(b"sec-fetch-mode", b"navigate")], method="POST")
    assert rec.start["status"] == 401


async def test_signed_in_page_load_passes(network_mode):
    rec = await _call(
        "/workspace/a.html",
        [(b"sec-fetch-mode", b"navigate"), (b"cookie", b"pernix_auth=correct-horse-battery-staple")],
    )
    assert rec.reached_inner


# ---------------------------------------------------------------------------
# What the agent is told
# ---------------------------------------------------------------------------


def test_server_context_says_share_relative_links():
    from core.context.compiler import _build_server_context

    text = _build_server_context()
    assert "[Frog pond](frog-pond/frog-pond.html)" in text
    assert "Never share localhost" in text
    assert "file://" in text
    # The agent still has its own address for looking at a file itself.
    assert "/workspace/myproject/app.html" in text


def test_system_map_says_share_relative_links():
    from core.context.system_map import build_system_map

    text = build_system_map()
    assert "[Frog pond](frog-pond/frog-pond.html)" in text
    assert "never localhost" in text


def test_browse_web_description_has_no_fixed_port_and_says_share_relative():
    import inspect

    import core.extensions.web as web

    src = inspect.getsource(web)
    assert "http://localhost:8090/workspace/<file>" not in src
    assert "[Frog pond](frog-pond/frog-pond.html)" in src
