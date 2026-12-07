"""The browser tools open the harness's own workspace pages (2026-12-06).

browse_web on a workspace page failed every way the agent tried it: plain
http hit a server that speaks only TLS, https was a tunnel the egress proxy
refuses (it cannot see the path inside one), and an .html page redirects to a
/wsview/<grant>/ link that the proxy refused too. The agent fell back to its
own http.server in bash. Now the browser answers /workspace/<file> and
/wsview/<grant>/<file> on its own origin from disk, through a context route,
with file_read's path checks and the server's headers. Everything else on the
own server stays refused.
"""

from __future__ import annotations

import asyncio
import os
import socket
from pathlib import Path

import pytest

import core.extensions.web as web
from api.routers import workspace as ws_router
from core.extensions.web import browser_session

PNG_1PX = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360f8cf00000301010018dd8db00000000049454e44ae426082"
)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def own(monkeypatch):
    port = _free_port()  # nothing listens here: a request that leaks to the network fails
    monkeypatch.setattr(web.settings, "port", port, raising=False)
    return port


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "ws"
    (r / "site").mkdir(parents=True)
    (r / "site" / "index.html").write_text(
        "<!doctype html><html><head><title>Ferry page</title>"
        '<link rel="stylesheet" href="style.css"></head><body>'
        '<main><h1>Ferry page</h1><p id="css">css pending</p><p id="img">img pending</p>'
        '<p id="api">api pending</p><img src="pic.png" onload="document.getElementById(\'img\').textContent='
        "'The picture loaded from the workspace folder.'\" "
        "onerror=\"document.getElementById('img').textContent='The picture failed.'\">"
        "<script>"
        "const c = getComputedStyle(document.getElementById('css')).color;"
        "document.getElementById('css').textContent = c === 'rgb(1, 2, 3)' ?"
        " 'The stylesheet loaded from the workspace folder.' : 'The stylesheet failed: ' + c;"
        "fetch('/api/health').then(r => r.text()).then("
        " t => { document.getElementById('api').textContent = 'The API answered: ' + t; },"
        " () => { document.getElementById('api').textContent = 'The API request was refused.'; });"
        "</script></main></body></html>"
    )
    (r / "site" / "style.css").write_text("#css { color: rgb(1, 2, 3); }")
    (r / "site" / "pic.png").write_bytes(PNG_1PX)
    (r / "doc.pdf").write_bytes(b"%PDF-1.4\n")
    (r / ".env").write_text("SECRET=1")
    return r.resolve()


# --- which requests are answered from disk -----------------------------------


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_own_workspace_and_view_urls_map_to_a_workspace_path(own, scheme, host):
    base = f"{scheme}://{host}:{own}"
    assert web._own_file_path(f"{base}/workspace/site/index.html") == "site/index.html"
    assert web._own_file_path(f"{base}/workspace/site/a%20b.css?x=1") == "site/a b.css"
    assert web._own_file_path(f"{base}/wsview/123.-.c2l0ZQ.sig/site/pic.png") == "site/pic.png"


@pytest.mark.parametrize(
    "path",
    [
        "/api/health",
        "/",
        "/workspace/",
        "/wsview/",
        "/wsview/grant-only",
        "/wsview//site/x.html",
        "/workspace/../api/health",
        "/workspace/%2e%2e/api/health",
        "/workspace/site/%2E%2E/%2E%2E/etc/passwd",
        "/wsview/g/../../api/health",
        "/wsview/g/%2e%2e/x",
        "/workspace//etc/passwd",
        "/workspace/a%5c..%5cb",
        "/workspace/a%00.html",
    ],
)
def test_other_own_paths_and_traversal_shapes_are_not_files(own, path):
    assert web._own_file_path(f"http://localhost:{own}{path}") is None


def test_other_hosts_and_ports_are_not_own_files(own):
    assert web._own_file_path(f"http://localhost:{own + 1}/workspace/x.html") is None
    assert web._own_file_path("https://example.com/workspace/x.html") is None
    assert web._own_file_path(f"ftp://localhost:{own}/workspace/x.html") is None
    assert web._own_file_path("http://localhost:notaport/workspace/x.html") is None


@pytest.mark.parametrize("network", [True, False])
def test_validate_url_lets_the_browser_open_view_links_only(own, monkeypatch, network):
    monkeypatch.setattr(web.settings, "network_enabled", network, raising=False)
    view = f"https://localhost:{own}/wsview/g/site/index.html"
    assert web._validate_url(view, own_files=True) == view
    assert web._validate_url(f"localhost:{own}/workspace/site/index.html", own_files=True).startswith("https://")
    with pytest.raises(ValueError, match="own server"):
        web._validate_url(view)  # http_get keeps the old rule
    with pytest.raises(ValueError, match="own server"):
        web._validate_url(f"https://localhost:{own}/api/health", own_files=True)


# --- the response -----------------------------------------------------------


def test_a_file_is_served_with_the_servers_headers(root):
    resp = web._own_file_response(root, "site/index.html")
    assert resp["status"] == 200
    assert resp["body"].startswith(b"<!doctype html>")
    h = resp["headers"]
    assert h["Content-Type"] == "text/html; charset=utf-8"
    assert h["Content-Security-Policy"] == ws_router.WORKSPACE_SANDBOX_CSP
    assert h["Cross-Origin-Embedder-Policy"] == "credentialless"
    assert h["X-Content-Type-Options"] == "nosniff"
    assert web._own_file_response(root, "site/pic.png")["headers"]["Content-Type"] == "image/png"
    assert web._own_file_response(root, "site/style.css")["headers"]["Content-Type"] == "text/css; charset=utf-8"


def test_security_headers_match_what_the_server_sends(root):
    """The server's _serve_sandboxed is the source of truth; drift fails here."""
    for rel in ("site/index.html", "doc.pdf"):
        served = ws_router._serve_sandboxed(root / rel).headers
        ours = web._own_file_response(root, rel)["headers"]
        for name in ("content-security-policy", "cross-origin-embedder-policy", "x-content-type-options"):
            assert served.get(name) == {k.lower(): v for k, v in ours.items()}.get(name), (rel, name)
    assert "Content-Security-Policy" not in web._own_file_response(root, "doc.pdf")["headers"]


def test_traversal_symlinks_protected_names_and_missing_files_are_refused(root, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    os.symlink(outside, root / "site" / "link.txt")
    assert web._own_file_response(root, "../outside.txt")["status"] == 403
    assert web._own_file_response(root, "site/link.txt")["status"] == 403
    assert web._own_file_response(root, ".env")["status"] == 403
    assert web._own_file_response(root, "site/nope.html")["status"] == 404
    assert web._own_file_response(root, "site")["status"] == 404


def test_an_oversize_file_is_refused_with_a_reason(root):
    resp = web._own_file_response(root, "site/index.html", cap=16)
    assert resp["status"] == 413
    assert b"over the web tools' 16-byte cap" in resp["body"]
    assert web._OWN_FILE_CAP == 64 * 1024 * 1024


def test_the_route_fulfils_from_disk(own):
    class Route:
        def __init__(self):
            self.kw = None

        async def fulfill(self, **kw):
            self.kw = kw

    async def go(root):
        r = Route()
        await web._fulfill_own_file(r, root, f"http://localhost:{own}/workspace/site/style.css")
        return r.kw

    import tempfile

    with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as d:
        root = Path(d)
        (root / "site").mkdir()
        (root / "site" / "style.css").write_text("p{}")
        kw = asyncio.run(go(root))
    assert kw["status"] == 200 and kw["body"] == b"p{}"


# --- a real browser ----------------------------------------------------------


def _chromium_available() -> bool:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            p.chromium.launch().close()
        return True
    except Exception:
        return False


needs_chromium = pytest.mark.skipif(not _chromium_available(), reason="Playwright Chromium is not installed")


@pytest.fixture
def real_browser(own, monkeypatch):
    from core.extensions.web import egress_proxy

    monkeypatch.setattr(web.settings, "browser_headless", True, raising=False)
    monkeypatch.setattr(web.settings, "browser_timeout", 20, raising=False)
    proxy_url = egress_proxy.ensure_started()
    yield proxy_url
    egress_proxy.stop()


@needs_chromium
@pytest.mark.parametrize("network", [True, False])
@pytest.mark.parametrize("scheme", ["http", "https"])
def test_browse_web_opens_a_workspace_page_with_its_subresources(root, own, real_browser, monkeypatch, network, scheme):
    monkeypatch.setattr(web.settings, "network_enabled", network, raising=False)

    async def go():
        try:
            page = await web._browse_and_extract_async(
                f"{scheme}://localhost:{own}/workspace/site/index.html", False, None, real_browser, root
            )
            view = await web._browse_and_extract_async(
                f"{scheme}://127.0.0.1:{own}/wsview/any-grant/site/index.html", False, None, real_browser, root
            )
            missing = await web._browse_and_extract_async(
                f"{scheme}://localhost:{own}/workspace/site/gone.html", False, None, real_browser, root
            )
            return page, view, missing
        finally:
            await web._close_browser()

    page, view, missing = asyncio.run(go())
    for text in (page, view):
        assert "Ferry page" in text, text
        assert "The stylesheet loaded from the workspace folder." in text, text
        assert "The picture loaded from the workspace folder." in text, text
        assert "The API request was refused." in text, text
    assert missing.startswith("Error: Not found: /workspace/site/gone.html"), missing


@needs_chromium
def test_the_browser_tool_opens_a_workspace_page(root, own, real_browser, monkeypatch):
    monkeypatch.setattr(web.settings, "network_enabled", True, raising=False)
    monkeypatch.setattr(web.settings, "workspace_dir", str(root), raising=False)

    async def go():
        try:
            out = await browser_session._open(
                "s1", f"https://localhost:{own}/workspace/site/index.html", 800, 600, root, False, real_browser
            )
            sess = next(iter(browser_session._pages.values()))
            texts = await sess.page.evaluate(
                "() => ['css','img','api'].map(i => document.getElementById(i).textContent)"
            )
            # The page's fetch('/api/health') was aborted by the route, not
            # merely failed on the network.
            blocked = sess.blocked_requests
            api = await browser_session._goto(sess, f"https://localhost:{own}/api/health", False)
            return out, texts, api, blocked
        finally:
            for pid in list(browser_session._pages):
                await browser_session._close_one(pid)
            await web._close_browser()

    out, texts, api, blocked = asyncio.run(go())
    assert blocked >= 1
    assert "Error" not in out["text"][:20], out
    assert texts == [
        "The stylesheet loaded from the workspace folder.",
        "The picture loaded from the workspace folder.",
        "The API request was refused.",
    ]
    assert "own server" in api["text"], api


# --- http_get ----------------------------------------------------------------


@pytest.fixture
def no_network(monkeypatch):
    """http_get must answer own files without the proxy or httpx."""
    from core.extensions.web import egress_proxy

    def boom(*a, **k):
        raise AssertionError("own workspace file went to the network")

    monkeypatch.setattr(egress_proxy, "ensure_started", boom)
    import httpx

    monkeypatch.setattr(httpx, "Client", boom)


@pytest.mark.parametrize("network", [True, False])
@pytest.mark.parametrize(
    "path", ["/workspace/site/index.html", "/wsview/any-grant/site/index.html", "/workspace/site/style.css"]
)
@pytest.mark.parametrize("scheme", ["http", "https"])
def test_http_get_reads_own_workspace_files_from_disk(root, own, no_network, monkeypatch, network, path, scheme):
    monkeypatch.setattr(web.settings, "network_enabled", network, raising=False)
    monkeypatch.setattr(web, "_own_files_root", lambda ctx=None: root)
    text, meta = web.http_get(f"{scheme}://localhost:{own}{path}")
    assert meta["fetch_status"] == "ok", text
    assert meta["source_complete"] is True
    assert text == (root / "site" / path.rsplit("/", 1)[1]).read_text()


def test_http_get_refuses_the_own_api_traversal_oversize_and_binary(root, own, no_network, monkeypatch):
    monkeypatch.setattr(web, "_own_files_root", lambda ctx=None: root)
    for path in ("/api/health", "/workspace/../api/health", "/workspace/%2e%2e/api/health", "/wsview/g/../../api/x"):
        text, meta = web.http_get(f"http://localhost:{own}{path}")
        assert meta["fetch_status"] == "refused" and "own server" in text, (path, text)
    text, meta = web.http_get(f"http://localhost:{own}/workspace/.env")
    assert meta["fetch_status"] == "refused" and "Protected" in text
    text, meta = web.http_get(f"http://localhost:{own}/workspace/site/gone.html")
    assert meta["fetch_status"] == "error" and "Not found: /workspace/site/gone.html" in text
    text, meta = web.http_get(f"http://localhost:{own}/workspace/site/pic.png")
    assert meta["fetch_status"] == "refused" and "not text" in text
    monkeypatch.setattr(web, "_OWN_FILE_CAP", 16)
    text, meta = web.http_get(f"http://localhost:{own}/workspace/site/index.html")
    assert meta["fetch_status"] == "refused" and "16-byte cap" in text


def test_http_get_clips_a_large_own_file_to_the_fetch_cap(root, own, no_network, monkeypatch):
    monkeypatch.setattr(web, "_own_files_root", lambda ctx=None: root)
    monkeypatch.setattr(web.settings, "max_fetch_size", 10, raising=False)
    monkeypatch.setattr(web, "write_artifact", lambda *a, **k: "artifact.txt")
    text, meta = web.http_get(f"http://localhost:{own}/workspace/site/index.html")
    assert meta["fetch_status"] == "capped" and meta["source_complete"] is False
    assert text.startswith("<!doctype ")


# --- own URLs resolve to what the server serves (2026-12-07) -----------------
# http_get of a served page answered 404: the tool resolved own URLs against
# the session's sandbox (workspace_override), which the server never serves.


@pytest.fixture
def served(root, tmp_path, monkeypatch):
    monkeypatch.setattr(web.settings, "workspace_dir", str(root), raising=False)
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    (sandbox / "only-in-sandbox.txt").write_text("sandbox")
    return {"session_id": "s-main", "workspace_override": str(sandbox)}


def test_a_served_file_is_fetched_even_from_a_sandboxed_session(root, own, no_network, served):
    text, meta = web.http_get(f"https://localhost:{own}/workspace/site/style.css", _context=served)
    assert meta["fetch_status"] == "ok", text
    assert text == (root / "site" / "style.css").read_text()
    grant = ws_router.make_view_grant("site")
    text, meta = web.http_get(f"https://localhost:{own}/wsview/{grant}/site/index.html", _context=served)
    assert meta["fetch_status"] == "ok", text


def test_files_the_server_does_not_serve_are_refused(root, tmp_path, own, no_network, served):
    # In the sandbox but not the served workspace: the server answers 404.
    text, meta = web.http_get(f"http://localhost:{own}/workspace/only-in-sandbox.txt", _context=served)
    assert meta["fetch_status"] == "error" and "Not found" in text
    # A symlink out of the workspace and an encoded traversal.
    (tmp_path / "secret.txt").write_text("TOPSECRET")
    os.symlink(tmp_path / "secret.txt", root / "site" / "escape.txt")
    text, meta = web.http_get(f"http://localhost:{own}/workspace/site/escape.txt", _context=served)
    assert meta["fetch_status"] == "refused" and "TOPSECRET" not in text
    text, meta = web.http_get(f"http://localhost:{own}/workspace/site/%2e%2e/%2e%2e/secret.txt", _context=served)
    assert meta["fetch_status"] == "refused" and "TOPSECRET" not in text
    # A grant reaches only its own folder, and a forged grant nothing.
    (root / "other").mkdir()
    (root / "other" / "x.txt").write_text("x")
    grant = ws_router.make_view_grant("site")
    text, meta = web.http_get(f"http://localhost:{own}/wsview/{grant}/other/x.txt", _context=served)
    assert meta["fetch_status"] == "refused"
    text, meta = web.http_get(f"http://localhost:{own}/wsview/1.-.-.forged/site/style.css", _context=served)
    assert meta["fetch_status"] != "ok"


def test_only_the_calling_session_reaches_its_incognito_folder(tmp_path, monkeypatch):
    from core import incognito

    private = tmp_path / "private"
    private.mkdir()
    (private / "p.txt").write_text("mine")
    monkeypatch.setattr(web.settings, "workspace_dir", str(tmp_path / "shared"), raising=False)
    monkeypatch.setattr(incognito, "session_workspace", lambda sid: private if sid == "s-inc" else None)
    monkeypatch.setattr(incognito, "root_of", lambda sid: "inc-root" if sid == "s-inc" else None)
    port = web.settings.port
    url = f"http://localhost:{port}/workspace/p.txt?session_id=s-inc"
    assert web._OwnFiles("s-inc").response(url)["status"] == 200
    assert web._OwnFiles("s-other").response(url)["status"] == 404
