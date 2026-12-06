"""The agent is not promised browser access to its own https address (2026-12-06).

In network mode the server speaks https. The egress proxy refuses a tunnel
to the own port, because it cannot see the path inside one, yet the server
context told the agent to view workspace files at that address and that
browse_web could reach /workspace/. The agent got a raw tunnel error.
"""

import socket

import pytest

from config import settings
from core.extensions import web
from core.extensions.web import egress_proxy

OWN = 8090


def test_https_context_makes_no_browser_promise(monkeypatch):
    from core.context.compiler import _build_server_context

    monkeypatch.setattr(settings, "network_enabled", True)
    monkeypatch.setattr(settings, "port", OWN)
    text = _build_server_context()
    assert "cannot open this server's own address" in text
    assert "file_read" in text and "view_image" in text
    assert "To VIEW a file yourself (e.g." not in text
    assert "except /workspace/ paths" not in text


def test_http_context_is_unchanged(monkeypatch):
    from core.context.compiler import _build_server_context

    monkeypatch.setattr(settings, "network_enabled", False)
    monkeypatch.setattr(settings, "port", OWN)
    text = _build_server_context()
    assert (
        f"To VIEW a file yourself (e.g. myproject/app.html): http://localhost:{OWN}/workspace/myproject/app.html"
        in text
    )
    assert "everywhere on this address except /workspace/ paths." in text
    assert "cannot open" not in text


def test_own_https_url_maps_to_the_blocked_text(monkeypatch):
    monkeypatch.setattr(settings, "network_enabled", True)
    monkeypatch.setattr(settings, "port", OWN)
    msg = web._own_tunnel_error(f"https://localhost:{OWN}/api/x")
    assert msg.startswith("Error: Blocked: localhost:8090/api/x is the harness's own server.")
    # It names the URL form that works (2026-12-06: the browser answers
    # workspace files from disk, over http or https).
    assert "localhost:8090/workspace/<file> (http or https)" in msg
    assert "file_read or view_image" in msg
    assert web._own_tunnel_error("https://example.org/") is None
    assert web._own_tunnel_error(f"http://localhost:{OWN}/api/x") is None
    # A workspace file never reaches the tunnel, so it never gets this error.
    assert web._own_tunnel_error(f"https://localhost:{OWN}/workspace/page.html") is None


@pytest.mark.parametrize("network", [True, False])
def test_refusal_names_the_working_url_in_both_modes(monkeypatch, network):
    monkeypatch.setattr(settings, "network_enabled", network)
    monkeypatch.setattr(settings, "port", OWN)
    msg = web._own_server_refusal(f"http://localhost:{OWN}/api/x")
    assert "http_get, browse_web and browser open localhost:8090/workspace/<file> (http or https)" in msg
    assert "its API and other pages are not." in msg


@pytest.fixture
def proxy(monkeypatch):
    monkeypatch.setattr(web.settings, "port", OWN, raising=False)
    url = egress_proxy.ensure_started()
    yield int(url.rsplit(":", 1)[1])
    egress_proxy.stop()


def test_refused_tunnel_to_the_own_port_says_blocked_and_what_to_use(proxy, monkeypatch):
    monkeypatch.setattr(web, "_loopback_allowed", lambda: True)
    with socket.create_connection(("127.0.0.1", proxy), timeout=10) as s:
        s.sendall(f"CONNECT 127.0.0.1:{OWN} HTTP/1.1\r\nHost: 127.0.0.1:{OWN}\r\n\r\n".encode())
        data = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    status = data.split(b"\r\n", 1)[0]
    assert status.startswith(b"HTTP/1.1 403 Blocked: 127.0.0.1:8090 is the harness's own server")
    assert b"localhost:8090/workspace/<file> (http or https)" in data
    assert b"file_read or view_image" in data
