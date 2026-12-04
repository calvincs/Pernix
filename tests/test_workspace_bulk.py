"""Explorer multi-select: zip download, archive, move (2026-12-03).

The routes take a selection of workspace paths. These pin: names in the zip
(relative to the common parent, folders keep their name), symlinks that
leave the workspace are never packed, the size and count limits, the
download link (expires, works once, the temp file is gone after, a forged
one is refused, and it is not a public path), archive into a folder without
overwriting, and move with per-item conflicts. Every route stays inside an
incognito session's own folder when given its id.
"""

from __future__ import annotations

import io
import os
import time
import zipfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient


def _app(tmp_path, monkeypatch):
    from api.routers import workspace
    from core import incognito

    ws = tmp_path / "data" / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("config.settings.workspace_dir", str(ws))
    monkeypatch.setattr(incognito, "INCOGNITO_ROOT", tmp_path / "data" / "incognito")
    app = FastAPI()
    app.include_router(workspace.router)
    return app, ws.resolve()


def _client(app):
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _tree(ws: Path):
    (ws / "photos" / "trip").mkdir(parents=True)
    (ws / "photos" / "trip" / "a.jpg").write_bytes(b"\xff\xd8jpeg-a")
    (ws / "photos" / "b.txt").write_text("bee " * 100)
    (ws / "photos" / "empty").mkdir()
    (ws / "notes.md").write_text("# notes")


async def _zip(c, paths, **extra):
    r = await c.post("/api/workspace/zip", json={"paths": paths, **extra})
    return r


async def _fetch(c, url):
    r = await c.get(url)
    return r, (zipfile.ZipFile(io.BytesIO(r.content)) if r.status_code == 200 else None)


# ---------------------------------------------------------------------------
# Zip download
# ---------------------------------------------------------------------------


async def test_a_folder_keeps_its_name_and_names_are_relative_to_the_common_parent(tmp_path, monkeypatch):
    app, ws = _app(tmp_path, monkeypatch)
    _tree(ws)
    async with _client(app) as c:
        one = await _zip(c, ["photos"])
        assert one.status_code == 200, one.text
        assert one.json()["name"] == "photos.zip"
        assert one.json()["url"].startswith("/api/workspace/zip/")
        r, zf = await _fetch(c, one.json()["url"])
        assert sorted(zf.namelist()) == ["photos/b.txt", "photos/empty/", "photos/trip/a.jpg"]
        assert zf.read("photos/b.txt") == (b"bee " * 100)
        assert zf.getinfo("photos/trip/a.jpg").compress_type == zipfile.ZIP_STORED
        assert zf.getinfo("photos/b.txt").compress_type == zipfile.ZIP_DEFLATED
        assert r.headers["content-type"] == "application/zip"
        assert r.headers["content-disposition"].startswith("attachment")
        assert "photos.zip" in r.headers["content-disposition"]
        assert int(r.headers["content-length"]) == len(r.content)

        inner = await _zip(c, ["photos/trip", "photos/b.txt"])
        _, zf = await _fetch(c, inner.json()["url"])
        assert sorted(zf.namelist()) == ["b.txt", "trip/a.jpg"]
        assert inner.json()["name"] == "photos.zip"

        mixed = await _zip(c, ["notes.md", "photos/trip", "photos/trip/a.jpg"])
        _, zf = await _fetch(c, mixed.json()["url"])
        # The file inside a selected folder is not packed twice.
        assert sorted(zf.namelist()) == ["notes.md", "photos/trip/a.jpg"]


async def test_symlinks_out_of_the_workspace_are_never_packed(tmp_path, monkeypatch):
    app, ws = _app(tmp_path, monkeypatch)
    secret = tmp_path / "secret.txt"
    secret.write_text("outside")
    (tmp_path / "outdir").mkdir()
    (tmp_path / "outdir" / "x.txt").write_text("outside too")
    (ws / "d").mkdir()
    (ws / "d" / "ok.txt").write_text("ok")
    (ws / "d" / "leak.txt").symlink_to(secret)
    (ws / "d" / "leakdir").symlink_to(tmp_path / "outdir")
    (ws / "d" / "inner.txt").symlink_to(ws / "d" / "ok.txt")
    (ws / "top-leak.txt").symlink_to(secret)
    async with _client(app) as c:
        r = await _zip(c, ["d"])
        _, zf = await _fetch(c, r.json()["url"])
        assert sorted(zf.namelist()) == ["d/inner.txt", "d/ok.txt"]
        assert b"outside" not in b"".join(zf.read(n) for n in zf.namelist())
        refused = await _zip(c, ["top-leak.txt"])
        assert refused.status_code == 403


async def test_traversal_and_bad_bodies_are_refused(tmp_path, monkeypatch):
    app, ws = _app(tmp_path, monkeypatch)
    (tmp_path / "data" / "other.txt").write_text("x")
    (ws / "a.txt").write_text("a")
    async with _client(app) as c:
        assert (await _zip(c, ["../other.txt"])).status_code == 403
        assert (await _zip(c, ["a.txt", "../../x"])).status_code == 403
        assert (await _zip(c, ["missing.txt"])).status_code == 404
        assert (await _zip(c, [])).status_code == 400
        assert (await _zip(c, "a.txt")).status_code == 400
        assert (await _zip(c, [".."])).status_code == 400


async def test_limits_answer_413(tmp_path, monkeypatch):
    from api.routers import workspace

    app, ws = _app(tmp_path, monkeypatch)
    for i in range(5):
        (ws / f"f{i}.txt").write_text("x" * 100)
    async with _client(app) as c:
        monkeypatch.setattr(workspace, "_BULK_MAX_PATHS", 3)
        assert (await _zip(c, [f"f{i}.txt" for i in range(4)])).status_code == 413
        monkeypatch.setattr(workspace, "_BULK_MAX_PATHS", 2000)
        monkeypatch.setattr(workspace, "_BULK_MAX_FILES", 4)
        assert (await _zip(c, [f"f{i}.txt" for i in range(5)])).status_code == 413
        monkeypatch.setattr(workspace, "_BULK_MAX_FILES", 20_000)
        monkeypatch.setattr(workspace, "_BULK_MAX_BYTES", 250)
        r = await _zip(c, [f"f{i}.txt" for i in range(3)])
        assert r.status_code == 413 and "2 GB" in r.json()["detail"]
    zips = ws.parent / "cache" / "zips"
    assert not zips.exists() or not list(zips.glob("*.zip"))


async def test_the_link_works_once_and_the_temp_file_is_removed(tmp_path, monkeypatch):
    app, ws = _app(tmp_path, monkeypatch)
    (ws / "a.txt").write_text("a")
    zips = ws.parent / "cache" / "zips"
    async with _client(app) as c:
        url = (await _zip(c, ["a.txt"])).json()["url"]
        assert len(list(zips.glob("*.zip"))) == 1
        first, zf = await _fetch(c, url)
        assert first.status_code == 200 and zf.namelist() == ["a.txt"]
        again = await c.get(url)
    assert again.status_code == 410
    assert list(zips.iterdir()) == []


async def test_an_expired_or_forged_link_is_refused(tmp_path, monkeypatch):
    from api.routers import workspace

    app, ws = _app(tmp_path, monkeypatch)
    (ws / "a.txt").write_text("a")
    async with _client(app) as c:
        url = (await _zip(c, ["a.txt"])).json()["url"]
        ticket = url.rsplit("/", 1)[1]
        exp, sid, token, name_b, sig = ticket.split(".")
        forged_name = workspace.make_zip_ticket(token, "x.zip").split(".")
        forged = ".".join([exp, sid, token, forged_name[3], sig])
        assert (await c.get(f"/api/workspace/zip/{forged}")).status_code == 404
        assert (await c.get("/api/workspace/zip/garbage")).status_code == 404
        later = time.time() + workspace._ZIP_TTL_S + 5
        monkeypatch.setattr(workspace.time, "time", lambda: later)
        assert (await c.get(url)).status_code == 410


async def test_the_download_link_is_not_a_public_path(monkeypatch):
    """The link is short-lived and single-use, but it is a capability for
    the user's files, so it still needs the login."""
    from api.app import _PUBLIC_EXACT, _PUBLIC_PREFIXES, _AuthMiddleware

    path = "/api/workspace/zip/123.-.abc.eA.sig"
    assert path not in _PUBLIC_EXACT
    assert not any(path.startswith(p) for p in _PUBLIC_PREFIXES)

    monkeypatch.setattr("config.settings.network_enabled", True)
    monkeypatch.setattr("config.settings.auth_token", "tok-123")
    monkeypatch.setattr("config.settings.trust_local_requests", False)
    sent, reached = [], []

    async def inner(scope, receive, send):
        reached.append(True)

    async def send(msg):
        sent.append(msg)

    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "client": ("10.0.0.5", 1),
        "headers": [],
        "query_string": b"",
    }
    await _AuthMiddleware(inner)(scope, lambda: None, send)
    assert not reached
    assert sent[0]["status"] == 401


# ---------------------------------------------------------------------------
# Archive into the workspace
# ---------------------------------------------------------------------------


async def test_archive_writes_a_zip_into_the_folder_and_never_overwrites(tmp_path, monkeypatch):
    app, ws = _app(tmp_path, monkeypatch)
    _tree(ws)
    async with _client(app) as c:
        r = await c.post(
            "/api/workspace/archive",
            json={"paths": ["photos/trip", "photos/b.txt"], "dest_dir": "photos", "name": "pack"},
        )
        assert r.status_code == 200, r.text
        assert r.json()["path"] == "photos/pack.zip"
        zf = zipfile.ZipFile(ws / "photos" / "pack.zip")
        assert sorted(zf.namelist()) == ["b.txt", "trip/a.jpg"]

        again = await c.post(
            "/api/workspace/archive", json={"paths": ["notes.md"], "dest_dir": "photos", "name": "pack.zip"}
        )
        assert again.status_code == 409
        assert sorted(zipfile.ZipFile(ws / "photos" / "pack.zip").namelist()) == ["b.txt", "trip/a.jpg"]

        unique = await c.post(
            "/api/workspace/archive",
            json={"paths": ["notes.md"], "dest_dir": "photos", "name": "pack.zip", "unique": True},
        )
        assert unique.json()["name"] == "pack_1.zip"
        assert zipfile.ZipFile(ws / "photos" / "pack_1.zip").namelist() == ["notes.md"]

        for bad in ("../evil.zip", ".hidden.zip", "", "a/b.zip"):
            rr = await c.post("/api/workspace/archive", json={"paths": ["notes.md"], "dest_dir": "", "name": bad})
            assert rr.status_code == 400, bad
        out = await c.post("/api/workspace/archive", json={"paths": ["notes.md"], "dest_dir": "..", "name": "x.zip"})
        assert out.status_code == 403
    # No temp file left behind.
    assert not [p for p in ws.rglob("*") if p.name.endswith(".part")]


# ---------------------------------------------------------------------------
# Move
# ---------------------------------------------------------------------------


async def test_move_reports_conflicts_and_moves_the_rest(tmp_path, monkeypatch):
    app, ws = _app(tmp_path, monkeypatch)
    _tree(ws)
    (ws / "dest").mkdir()
    (ws / "dest" / "notes.md").write_text("already here")
    (ws / "c.txt").write_text("c")
    async with _client(app) as c:
        r = await c.post(
            "/api/workspace/move",
            json={"paths": ["notes.md", "c.txt", "photos", "dest"], "dest_dir": "dest"},
        )
        assert r.status_code == 200, r.text
        body = r.json()
    assert {m["from"]: m["to"] for m in body["moved"]} == {"c.txt": "dest/c.txt", "photos": "dest/photos"}
    reasons = {x["path"]: x["reason"] for x in body["conflicts"]}
    assert "already exists" in reasons["notes.md"]
    assert "into itself" in reasons["dest"]
    assert (ws / "notes.md").read_text() == "# notes"
    assert (ws / "dest" / "notes.md").read_text() == "already here"
    assert (ws / "dest" / "photos" / "trip" / "a.jpg").exists()


async def test_move_refuses_a_folder_into_its_own_child_and_traversal(tmp_path, monkeypatch):
    app, ws = _app(tmp_path, monkeypatch)
    _tree(ws)
    async with _client(app) as c:
        r = await c.post("/api/workspace/move", json={"paths": ["photos"], "dest_dir": "photos/trip"})
        assert r.json()["moved"] == [] and "into itself" in r.json()["conflicts"][0]["reason"]
        assert (await c.post("/api/workspace/move", json={"paths": ["notes.md"], "dest_dir": "../"})).status_code == 403
        assert (await c.post("/api/workspace/move", json={"paths": ["../x"], "dest_dir": ""})).status_code == 403
        assert (
            await c.post("/api/workspace/move", json={"paths": ["notes.md"], "dest_dir": "nope"})
        ).status_code == 404
        same = await c.post("/api/workspace/move", json={"paths": ["notes.md"], "dest_dir": ""})
        assert "already in" in same.json()["conflicts"][0]["reason"]
    assert (ws / "photos" / "trip" / "a.jpg").exists()


# ---------------------------------------------------------------------------
# Incognito
# ---------------------------------------------------------------------------


@pytest.fixture
def incog(tmp_path, monkeypatch):
    from core import incognito

    sid = "incog-bulk-1"
    app, ws = _app(tmp_path, monkeypatch)
    monkeypatch.setattr(incognito, "root_of", lambda s: sid if s == sid else None)
    private = incognito.workspace_dir(sid)
    private.mkdir(parents=True)
    (private / "mine.txt").write_text("private")
    (private / "sub").mkdir()
    (ws / "shared.txt").write_text("shared")
    return app, ws, sid, private, incognito.root_dir(sid)


async def test_incognito_zip_stays_in_the_session_folder(incog):
    app, ws, sid, private, root = incog
    async with _client(app) as c:
        assert (await _zip(c, ["mine.txt"])).status_code == 404
        r = await _zip(c, ["mine.txt"], session_id=sid)
        assert r.status_code == 200
        assert list((root / "zips").glob("*.zip"))
        assert not (ws.parent / "cache" / "zips").exists()
        _, zf = await _fetch(c, r.json()["url"])
        assert zf.read("mine.txt") == b"private"
        assert (await _zip(c, ["shared.txt"], session_id=sid)).status_code == 404


async def test_incognito_archive_and_move_stay_in_the_session_folder(incog):
    app, ws, sid, private, root = incog
    async with _client(app) as c:
        a = await c.post(
            "/api/workspace/archive", json={"paths": ["mine.txt"], "dest_dir": "", "name": "p.zip", "session_id": sid}
        )
        assert a.status_code == 200
        assert (private / "p.zip").exists() and not (ws / "p.zip").exists()
        m = await c.post("/api/workspace/move", json={"paths": ["mine.txt"], "dest_dir": "sub", "session_id": sid})
        assert m.json()["moved"] == [{"from": "mine.txt", "to": "sub/mine.txt"}]
        assert (private / "sub" / "mine.txt").exists()
        miss = await c.post("/api/workspace/move", json={"paths": ["shared.txt"], "dest_dir": "sub", "session_id": sid})
        assert miss.status_code == 404
    assert (ws / "shared.txt").exists()
    assert os.listdir(ws) == ["shared.txt"]
