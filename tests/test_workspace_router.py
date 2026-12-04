"""Tests for api/routers/workspace.py."""

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient


def _make_app():
    from api.routers import workspace

    app = FastAPI()
    app.include_router(workspace.router)
    return app


# ---------------------------------------------------------------------------
# GET /api/workspace (listing)
# ---------------------------------------------------------------------------


async def test_workspace_listing_empty(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/workspace")
    assert resp.status_code == 200
    data = resp.json()
    assert "entries" in data


async def test_workspace_listing_with_files(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    (tmp_path / "readme.txt").write_text("hello")
    (tmp_path / "subdir").mkdir()
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/workspace")
    assert resp.status_code == 200
    data = resp.json()
    names = [e["name"] for e in data["entries"]]
    assert "readme.txt" in names


async def test_workspace_listing_subdir(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    sub = tmp_path / "subdir"
    sub.mkdir()
    (sub / "file.py").write_text("code")
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/workspace?path=subdir")
    assert resp.status_code == 200
    data = resp.json()
    names = [e["name"] for e in data["entries"]]
    assert "file.py" in names


async def test_workspace_listing_traversal_blocked(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/workspace?path=../../etc")
    assert resp.status_code == 403


async def test_workspace_search(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    (tmp_path / "myproject.py").write_text("content")
    (tmp_path / "other.txt").write_text("content")
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/workspace?q=myproject")
    assert resp.status_code == 200


# ---------------------------------------------------------------------------
# GET /workspace/{path} (serve workspace file)
# ---------------------------------------------------------------------------


async def test_workspace_serve_file(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    (tmp_path / "test.txt").write_text("file content")
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/workspace/test.txt")
    assert resp.status_code == 200


async def test_workspace_serve_file_not_found(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/workspace/nonexistent.txt")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# PUT /workspace/{path} (save workspace file)
# ---------------------------------------------------------------------------


async def test_workspace_write_file(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.put("/workspace/new_file.txt", json={"content": "hello world"})
    assert resp.status_code in (200, 201)
    assert (tmp_path / "new_file.txt").exists()


async def test_workspace_write_too_large(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.put(
            "/workspace/big.txt", json={"content": "x" * (251 * 1024 * 1024)}
        )  # 251MB > 250MB limit
    assert resp.status_code == 413


# ---------------------------------------------------------------------------
# DELETE /workspace/{path}
# ---------------------------------------------------------------------------


async def test_workspace_delete_file(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    f = tmp_path / "to_delete.txt"
    f.write_text("bye")
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete("/workspace/to_delete.txt")
    assert resp.status_code == 200
    assert not f.exists()


async def test_workspace_delete_in_an_incognito_folder_touches_only_that_folder(tmp_path, monkeypatch):
    """The Explorer's viewer deletes a file from the folder it came from. With
    ?session_id= of an incognito chat that is the chat's own folder; a file of
    the same name in the shared workspace stays."""
    from core import incognito

    shared = tmp_path / "shared"
    shared.mkdir()
    monkeypatch.setattr("config.settings.workspace_dir", str(shared))
    monkeypatch.setattr(incognito, "INCOGNITO_ROOT", tmp_path / "incognito")
    monkeypatch.setattr(incognito, "root_of", lambda sid: "inc1" if sid == "inc1" else None)
    private = incognito.workspace_dir("inc1")
    (private / "out").mkdir(parents=True)
    (private / "out" / "same.txt").write_text("private")
    (shared / "out").mkdir()
    (shared / "out" / "same.txt").write_text("shared")

    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete("/workspace/out/same.txt?session_id=inc1")
    assert resp.status_code == 200
    assert not (private / "out" / "same.txt").exists()
    assert (shared / "out" / "same.txt").read_text() == "shared"

    # And without the id, the shared copy is the one that goes.
    (private / "out" / "same.txt").write_text("private")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete("/workspace/out/same.txt")
    assert resp.status_code == 200
    assert not (shared / "out" / "same.txt").exists()
    assert (private / "out" / "same.txt").read_text() == "private"


async def test_workspace_delete_not_found(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete("/workspace/nonexistent.txt")
    assert resp.status_code == 404


async def test_workspace_serve_file_is_sandboxed(tmp_path, monkeypatch):
    """Served workspace files must not run as the app origin.

    An agent-saved page (or an uploaded one) that renders inline on the app
    origin can read the auth token out of localStorage. `sandbox` without
    allow-same-origin gives it an opaque origin; scripts may run (a generated
    game must work) but never as the app. `nosniff` keeps a .txt a .txt.
    """
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    (tmp_path / "report.html").write_text("<script>localStorage.getItem('pernix_auth_token')</script>")
    (tmp_path / "notes.txt").write_text("plain")
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for name in ("report.html", "notes.txt"):
            resp = await client.get(f"/workspace/{name}", follow_redirects=True)
            assert resp.status_code == 200
            csp = resp.headers["content-security-policy"].split()
            assert csp[0] == "sandbox"
            assert "allow-scripts" in csp
            assert "allow-same-origin" not in csp
            assert "allow-top-navigation" not in csp
            assert resp.headers["x-content-type-options"] == "nosniff"
            assert resp.headers["referrer-policy"] == "no-referrer"


async def test_html_page_gets_a_view_link_that_reaches_its_own_folder_only(tmp_path, monkeypatch):
    """2026-12-03: a sandboxed page sends no auth cookie, so a generated
    site's sibling script/picture got 401. The page is redirected to a signed
    view link; siblings load under it, files outside its folder do not."""
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    (tmp_path / "site").mkdir()
    (tmp_path / "site" / "index.html").write_text("<script src='app.js'></script>")
    (tmp_path / "site" / "app.js").write_text("1")
    (tmp_path / "secret.txt").write_text("no")
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/workspace/site/index.html")
        assert resp.status_code == 302
        loc = resp.headers["location"]
        assert loc.startswith("/wsview/") and loc.endswith("/site/index.html")
        base = loc.rsplit("/", 1)[0]
        assert (await client.get(loc)).status_code == 200
        sib = await client.get(base + "/app.js")
        assert sib.status_code == 200 and sib.text == "1"
        assert "allow-same-origin" not in sib.headers["content-security-policy"]
        grant = loc.split("/")[2]
        assert (await client.get(f"/wsview/{grant}/secret.txt")).status_code == 403
        assert (await client.get(f"/wsview/{grant}/site/../secret.txt")).status_code in (403, 404)
        forged = grant[:-2] + ("AA" if not grant.endswith("AA") else "BB")
        assert (await client.get(f"/wsview/{forged}/site/app.js")).status_code == 404


async def test_view_link_expires(tmp_path, monkeypatch):
    from api.routers import workspace as ws

    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    (tmp_path / "a.html").write_text("x")
    grant = ws.make_view_grant("", now=0)
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(f"/wsview/{grant}/a.html")).status_code == 410


def test_view_grant_lasts_one_hour():
    """Users must always be logged in, so a leaked view link stays short."""
    from api.routers import workspace as ws

    assert ws._VIEW_TTL_S == 3600
    grant = ws.make_view_grant("", now=1000)
    assert grant.split(".", 1)[0] == str(1000 + 3600)


def test_view_route_is_public_only_under_its_prefix():
    from api.app import _PUBLIC_PREFIXES

    assert "/wsview/" in _PUBLIC_PREFIXES
    assert not any("/workspace".startswith(p) for p in _PUBLIC_PREFIXES)


# ---------------------------------------------------------------------------
# POST /api/upload — optional destination folder
# ---------------------------------------------------------------------------


async def test_upload_defaults_to_the_workspace_root(tmp_path, monkeypatch):
    """No `path` field = the old behaviour, for every caller that has none."""
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/upload", files={"file": ("note.txt", b"hi", "text/plain")})
    assert resp.status_code == 200
    assert resp.json()["path"] == "note.txt"
    assert (tmp_path / "note.txt").read_bytes() == b"hi"


async def test_upload_lands_in_the_requested_folder(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    (tmp_path / "reports" / "q3").mkdir(parents=True)
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/upload",
            files={"file": ("note.txt", b"hi", "text/plain")},
            data={"path": "reports/q3"},
        )
    assert resp.status_code == 200
    assert resp.json()["path"] == "reports/q3/note.txt"
    assert (tmp_path / "reports" / "q3" / "note.txt").read_bytes() == b"hi"
    assert not (tmp_path / "note.txt").exists()


async def test_upload_creates_a_missing_folder(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/upload",
            files={"file": ("note.txt", b"hi", "text/plain")},
            data={"path": "fresh/folder"},
        )
    assert resp.status_code == 200
    assert (tmp_path / "fresh" / "folder" / "note.txt").exists()


async def test_upload_path_traversal_blocked(tmp_path, monkeypatch):
    """The new field takes the same traversal check as every other route."""
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path / "ws"))
    (tmp_path / "ws").mkdir()
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/upload",
            files={"file": ("evil.txt", b"hi", "text/plain")},
            data={"path": "../outside"},
        )
    assert resp.status_code == 403
    assert not (tmp_path / "outside").exists()


async def test_upload_collision_renames_inside_the_target_folder(tmp_path, monkeypatch):
    """The collision loop rebuilt its candidate from the ROOT, not the folder."""
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "note.txt").write_bytes(b"first")
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/upload",
            files={"file": ("note.txt", b"second", "text/plain")},
            data={"path": "sub"},
        )
    assert resp.status_code == 200
    assert resp.json()["path"] == "sub/note_1.txt"
    assert (tmp_path / "sub" / "note_1.txt").read_bytes() == b"second"
    assert (tmp_path / "sub" / "note.txt").read_bytes() == b"first"
    assert not (tmp_path / "note_1.txt").exists()


async def test_workspace_files_can_be_framed_by_the_app_and_pdfs_render(tmp_path, monkeypatch):
    """2026-12-03: the app page sets COEP credentialless, so a framed workspace
    file without its own COEP was blocked: every in-app preview showed the
    "blocked" icon. And Chrome's PDF viewer will not run in a sandboxed
    document. Every file now sends COEP; a PDF drops only the sandbox and is
    pinned to application/pdf with nosniff."""
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    (tmp_path / "doc.pdf").write_bytes(b"%PDF-1.4\n<script>alert(1)</script>")
    (tmp_path / "page.html").write_text("<p>x</p>")
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        pdf = await client.get("/workspace/doc.pdf")
        assert pdf.status_code == 200
        assert pdf.headers["content-type"] == "application/pdf"
        assert pdf.headers["x-content-type-options"] == "nosniff"
        assert pdf.headers["cross-origin-embedder-policy"] == "credentialless"
        assert "content-security-policy" not in pdf.headers
        page = await client.get("/workspace/page.html", follow_redirects=True)
        assert page.headers["cross-origin-embedder-policy"] == "credentialless"
        assert page.headers["content-security-policy"].split()[0] == "sandbox"
