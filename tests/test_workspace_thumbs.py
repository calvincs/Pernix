"""Explorer thumbnails (2026-12-03).

The Explorer list and grid show a small picture of an image or a video. These
pin the route: the sizes it makes, that it caches by the file's mtime, that a
path outside the workspace is refused, that a file it cannot read answers 415
(the client then keeps the icon), and that an incognito session's thumbnails
stay in its own folder.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from PIL import Image

URL = "/api/workspace/thumb"


def _app(tmp_path, monkeypatch):
    from api.routers import workspace
    from core import incognito

    ws = tmp_path / "data" / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("config.settings.workspace_dir", str(ws))
    monkeypatch.setattr(incognito, "INCOGNITO_ROOT", tmp_path / "data" / "incognito")
    workspace._thumb_failed.clear()
    monkeypatch.setattr(workspace, "_thumb_slot", None)
    app = FastAPI()
    app.include_router(workspace.router)
    return app, ws


def _client(app):
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _png(path: Path, size=(800, 600), color=(200, 40, 40)):
    Image.new("RGB", size, color).save(path, "PNG")


def _decode(body: bytes) -> Image.Image:
    im = Image.open(io.BytesIO(body))
    im.load()
    return im


@pytest.mark.parametrize("asked, edge", [(64, 64), (128, 128), (256, 256), (100, 128), (9999, 256), (1, 64)])
async def test_sizes_snap_to_the_supported_edges(tmp_path, monkeypatch, asked, edge):
    app, ws = _app(tmp_path, monkeypatch)
    _png(ws / "wide.png", (800, 400))
    async with _client(app) as c:
        r = await c.get(URL, params={"path": "wide.png", "size": asked, "v": "1"})
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/webp"
    im = _decode(r.content)
    assert im.format == "WEBP"
    assert im.size == (edge, edge // 2)


async def test_headers_cache_forever_with_v_and_keep_the_sandbox(tmp_path, monkeypatch):
    app, ws = _app(tmp_path, monkeypatch)
    _png(ws / "a.png")
    async with _client(app) as c:
        keyed = await c.get(URL, params={"path": "a.png", "v": "123"})
        bare = await c.get(URL, params={"path": "a.png"})
    assert "immutable" in keyed.headers["cache-control"]
    assert keyed.headers["cache-control"].startswith("private")
    assert "immutable" not in bare.headers["cache-control"]
    assert keyed.headers["content-security-policy"] == "sandbox"
    assert keyed.headers["x-content-type-options"] == "nosniff"


async def test_a_thumbnail_is_cached_and_a_new_mtime_makes_a_new_one(tmp_path, monkeypatch):
    from api.routers import workspace

    app, ws = _app(tmp_path, monkeypatch)
    src = ws / "pic.png"
    _png(src, color=(255, 0, 0))
    calls = []
    real = workspace._make_image_thumb
    monkeypatch.setattr(workspace, "_make_image_thumb", lambda *a: (calls.append(a), real(*a))[1])
    async with _client(app) as c:
        first = await c.get(URL, params={"path": "pic.png", "size": 64})
        again = await c.get(URL, params={"path": "pic.png", "size": 64})
        assert first.content == again.content
        assert len(calls) == 1
        # The cache is outside the workspace, and the workspace is untouched.
        thumbs = workspace._preview_dir() / "thumbs"
        assert len(list(thumbs.glob("*-64.webp"))) == 1
        assert sorted(p.name for p in ws.iterdir()) == ["pic.png"]

        _png(src, color=(0, 0, 255))
        st = src.stat()
        os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        changed = await c.get(URL, params={"path": "pic.png", "size": 64})
    assert len(calls) == 2
    r, g, b = _decode(changed.content).convert("RGB").getpixel((5, 5))
    assert b > 200 and r < 50


async def test_exif_rotation_is_applied(tmp_path, monkeypatch):
    app, ws = _app(tmp_path, monkeypatch)
    im = Image.new("RGB", (400, 200), (10, 10, 10))
    exif = im.getexif()
    exif[0x0112] = 6  # rotate 90 on display
    im.save(ws / "phone.jpg", "JPEG", exif=exif)
    async with _client(app) as c:
        r = await c.get(URL, params={"path": "phone.jpg", "size": 128})
    assert r.status_code == 200
    assert _decode(r.content).size == (64, 128)


async def test_traversal_is_refused(tmp_path, monkeypatch):
    app, ws = _app(tmp_path, monkeypatch)
    _png(tmp_path / "outside.png")
    async with _client(app) as c:
        r = await c.get(URL, params={"path": "../../outside.png"})
        missing = await c.get(URL, params={"path": "nope.png"})
    assert r.status_code == 403
    assert missing.status_code == 404


async def test_a_file_it_cannot_read_is_415_and_remembered(tmp_path, monkeypatch):
    from api.routers import workspace

    app, ws = _app(tmp_path, monkeypatch)
    (ws / "broken.png").write_bytes(b"not a png at all")
    (ws / "notes.txt").write_text("hello")
    (ws / "drawing.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
    calls = []
    real = workspace._make_image_thumb
    monkeypatch.setattr(workspace, "_make_image_thumb", lambda *a: (calls.append(a), real(*a))[1])
    async with _client(app) as c:
        broken = await c.get(URL, params={"path": "broken.png"})
        again = await c.get(URL, params={"path": "broken.png"})
        text_file = await c.get(URL, params={"path": "notes.txt"})
        svg = await c.get(URL, params={"path": "drawing.svg"})
    assert broken.status_code == 415 and again.status_code == 415
    assert len(calls) == 1, "a failure is remembered, not retried on every scroll"
    assert text_file.status_code == 415
    assert svg.status_code == 415, "SVG is never rasterized on the server"


async def test_a_decompression_bomb_is_415(tmp_path, monkeypatch):
    from api.routers import workspace

    app, ws = _app(tmp_path, monkeypatch)
    _png(ws / "big.png", (300, 300))
    monkeypatch.setattr(workspace, "_THUMB_MAX_PIXELS", 300 * 300 - 1)
    async with _client(app) as c:
        r = await c.get(URL, params={"path": "big.png"})
    assert r.status_code == 415
    assert "too large" in r.json()["detail"]


async def test_an_incognito_sessions_thumbnails_stay_in_its_folder(tmp_path, monkeypatch):
    from api.routers import workspace
    from core import incognito

    app, ws = _app(tmp_path, monkeypatch)
    sid = "incog-thumb-1"
    monkeypatch.setattr(incognito, "root_of", lambda s: sid if s == sid else None)
    private = incognito.workspace_dir(sid)
    private.mkdir(parents=True)
    _png(private / "secret.png")
    async with _client(app) as c:
        shared = await c.get(URL, params={"path": "secret.png"})
        mine = await c.get(URL, params={"path": "secret.png", "session_id": sid, "v": "1"})
    assert shared.status_code == 404
    assert mine.status_code == 200
    assert mine.headers["cache-control"] == "no-store", "nothing of it is kept in the browser's cache"
    assert list((incognito.root_dir(sid) / "preview" / "thumbs").glob("*.webp"))
    shared_thumbs = workspace._preview_dir() / "thumbs"
    assert not shared_thumbs.exists() or not list(shared_thumbs.iterdir())


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
@pytest.mark.parametrize("duration", ["3", "0.4"])
async def test_a_video_gets_a_poster_frame(tmp_path, monkeypatch, duration):
    app, ws = _app(tmp_path, monkeypatch)
    subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi",
         "-i", f"testsrc=duration={duration}:size=640x360:rate=10", "-c:v", "mpeg4", str(ws / "clip.mp4")],
        check=True,
    )  # fmt: skip
    async with _client(app) as c:
        r = await c.get(URL, params={"path": "clip.mp4", "size": 128})
    assert r.status_code == 200, r.text
    assert _decode(r.content).size == (128, 72)


async def test_a_video_without_ffmpeg_is_415(tmp_path, monkeypatch):
    from api.routers import workspace

    app, ws = _app(tmp_path, monkeypatch)
    (ws / "clip.mp4").write_bytes(b"\x00" * 64)
    monkeypatch.setattr(workspace.shutil, "which", lambda name: None)
    async with _client(app) as c:
        r = await c.get(URL, params={"path": "clip.mp4"})
    assert r.status_code == 415
