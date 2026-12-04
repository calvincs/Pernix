"""Pernix — Workspace file management and upload endpoints."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import os
import secrets
import shutil
import time
import unicodedata
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from starlette.background import BackgroundTask

from config import settings
from core.pools import run_background

logger = logging.getLogger("pernix.api.workspace")

router = APIRouter(tags=["workspace"])

MAX_SEARCH_RESULTS = 50

BLOCKED_EXTENSIONS = {".exe", ".sh", ".php", ".bat", ".cmd", ".com", ".scr", ".msi", ".dll"}
MAX_UPLOAD_SIZE = 250 * 1024 * 1024  # 250MB

# Slack for the mtime comparison in a conditional PUT. Filesystem timestamp
# resolution and the round-trip through JSON both cost precision, and a
# sub-second difference is never a real second writer.
MTIME_TOLERANCE_S = 0.5

_CONTENT_TYPES = {
    ".html": "text/html",
    ".htm": "text/html",
    ".js": "application/javascript",
    ".ts": "application/javascript",
    ".css": "text/css",
    ".json": "application/json",
    ".py": "text/x-python",
    ".md": "text/markdown",
    ".svg": "image/svg+xml",
    ".xml": "application/xml",
    ".csv": "text/csv",
    ".txt": "text/plain",
    ".yaml": "text/yaml",
    ".yml": "text/yaml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".pdf": "application/pdf",
    ".bmp": "image/bmp",
    # video and audio: served with the right type so <video>/<audio> and range requests work
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".ogv": "video/ogg",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
}


def _workspace_root(session_id: str = "") -> Path:
    """The folder these routes work in: the shared workspace, or the session's
    own folder when the caller names an incognito session.

    An incognito session's files are reachable ONLY with its id. Without one
    every route sees the shared workspace, which does not contain them.
    """
    # Tests call these routes as plain functions, where an omitted argument
    # is the Query default object, not a string.
    if isinstance(session_id, str) and session_id:
        from core import incognito

        private = incognito.session_workspace(session_id)
        if private is not None:
            private.mkdir(parents=True, exist_ok=True)
            return private.resolve()
    return Path(settings.workspace_dir).resolve()


@router.get("/api/workspace")
async def list_workspace(
    path: str = Query("", description="Directory path relative to workspace root"),
    q: str = Query("", description="Search query — substring match on file paths"),
    session_id: str = Query("", description="An incognito session: list its own folder"),
):
    """List workspace directory contents or search for files.

    Without ``q``: returns immediate children (files + dirs) of ``path``.
    With ``q``: searches the full workspace tree for matching file paths.
    """
    workspace = _workspace_root(session_id)
    if not workspace.exists():
        return {"entries": [], "path": path, "parent": None}

    # ── Search mode ──────────────────────────────────────────────────
    if q:
        # A full tree walk: 2.3 s over the box's 285k files, which froze every
        # session's stream when it ran on the event loop.
        return await run_background(_search_workspace, workspace, q.strip(), path)

    # ── Directory listing mode ───────────────────────────────────────
    target = (workspace / path).resolve() if path else workspace
    if not target.is_relative_to(workspace):
        raise HTTPException(403, detail="Path traversal blocked")
    if not target.exists() or not target.is_dir():
        raise HTTPException(404, detail=f"Directory not found: {path}")

    parent = None
    if path:
        parent_path = str(Path(path).parent)
        parent = "" if parent_path == "." else parent_path

    entries = []
    try:
        with os.scandir(target) as it:
            for entry in it:
                rel = os.path.relpath(entry.path, workspace)
                try:
                    if entry.is_dir(follow_symlinks=False):
                        child_count = 0
                        dir_size = 0
                        dir_mtime = 0.0
                        try:
                            dir_mtime = entry.stat(follow_symlinks=False).st_mtime
                            with os.scandir(entry.path) as sub_it:
                                for child in sub_it:
                                    child_count += 1
                                    if child.is_file(follow_symlinks=False):
                                        try:
                                            dir_size += child.stat(follow_symlinks=False).st_size
                                        except OSError:
                                            pass
                        except OSError:
                            pass
                        entries.append(
                            {
                                "name": entry.name,
                                "type": "dir",
                                "path": rel,
                                "children": child_count,
                                "size": dir_size,
                                "modified": dir_mtime,
                            }
                        )
                    elif entry.is_file(follow_symlinks=False):
                        st = entry.stat(follow_symlinks=False)
                        entries.append(
                            {
                                "name": entry.name,
                                "type": "file",
                                "path": rel,
                                "size": st.st_size,
                                "modified": st.st_mtime,
                            }
                        )
                except OSError:
                    continue
    except OSError:
        raise HTTPException(500, detail="Failed to read directory")

    # Sort: dirs first (alphabetical), then files (alphabetical)
    entries.sort(key=lambda e: (0 if e["type"] == "dir" else 1, e["name"].lower()))
    return {"entries": entries, "path": path, "parent": parent}


def _search_workspace(workspace: Path, query: str, scope: str) -> dict:
    """Search workspace files by substring match on path. Returns flat list."""
    q_lower = query.lower()
    results = []

    start_dir = workspace
    if scope:
        scoped = (workspace / scope).resolve()
        if scoped.is_relative_to(workspace) and scoped.is_dir():
            start_dir = scoped

    for dirpath, dirnames, filenames in os.walk(start_dir):
        dirnames.sort()
        for fname in filenames:
            fpath = os.path.join(dirpath, fname)
            rel = os.path.relpath(fpath, workspace)
            if q_lower in rel.lower():
                try:
                    st = os.lstat(fpath)
                    results.append(
                        {
                            "name": fname,
                            "type": "file",
                            "path": rel,
                            "size": st.st_size,
                            "modified": st.st_mtime,
                        }
                    )
                except OSError:
                    continue
                if len(results) >= MAX_SEARCH_RESULTS:
                    return {
                        "entries": results,
                        "path": scope,
                        "search": query,
                        "truncated": True,
                    }

    results.sort(key=lambda e: e["path"].lower())
    return {"entries": results, "path": scope, "search": query}


# Shared with the chat preview frame (static/js/render.js PAGE_SANDBOX).
WORKSPACE_SANDBOX_CSP = "sandbox allow-scripts allow-forms allow-modals allow-pointer-lock allow-popups allow-downloads"


# --- Page view links ------------------------------------------------------------
# A sandboxed page has an opaque origin, so the browser does not send the
# SameSite=Lax auth cookie with its own requests: a page's sibling script,
# stylesheet or picture got 401. So an HTML page is redirected to a view link
# whose path carries a signed, expiring grant to read the page's OWN folder
# (and below). Relative URLs in the page resolve under the same grant. A
# leaked link reads only that folder, only until it expires, and never the API.

_VIEW_PREFIX = "/wsview/"
_VIEW_TTL_S = 3600  # users must always be logged in; keep a leaked link short
_VIEW_PAGE_EXTS = {".html", ".htm"}
_view_fallback_key = os.urandom(32)


def _view_key() -> bytes:
    return (settings.auth_token or "").encode() or _view_fallback_key


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _view_sig(exp: int, sid: str, folder: str) -> str:
    msg = f"{exp}|{sid}|{folder}".encode()
    return _b64(hmac.new(_view_key(), msg, hashlib.sha256).digest()[:18])


def make_view_grant(folder: str, session_id: str = "", now: float | None = None) -> str:
    """A signed grant to read ``folder`` (workspace-relative, '' = root)."""
    exp = int((time.time() if now is None else now) + _VIEW_TTL_S)
    sid = session_id or "-"
    return f"{exp}.{sid}.{_b64(folder.encode()) or '-'}.{_view_sig(exp, sid, folder)}"


def _check_view_grant(grant: str) -> tuple[str, str]:
    """(session_id, folder) of a valid grant; HTTPException otherwise."""
    try:
        exp_s, sid, folder_b, sig = grant.split(".")
        exp = int(exp_s)
        folder = "" if folder_b == "-" else _unb64(folder_b).decode()
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(404, detail="File not found") from None
    if not hmac.compare_digest(sig, _view_sig(exp, sid, folder)):
        raise HTTPException(404, detail="File not found")
    if exp < time.time():
        raise HTTPException(410, detail="This view link has expired; open the file again from Pernix")
    return ("" if sid == "-" else sid), folder


def _serve_sandboxed(file_path: Path) -> FileResponse:
    media_type = _CONTENT_TYPES.get(file_path.suffix.lower())
    # The editor keeps this value and hands it back as base_mtime on save,
    # which is how a PUT can tell "nobody touched it" from "the agent
    # rewrote it while you were typing".
    try:
        mtime = file_path.stat().st_mtime
    except OSError:
        mtime = 0.0
    # Workspace files are agent- and upload-authored, i.e. untrusted. Served
    # bare, an .html/.svg document would execute on the app origin with the
    # auth token one `localStorage` read away. `sandbox` WITHOUT
    # allow-same-origin gives the document an opaque origin: its scripts run
    # (a generated game or chart works), but it cannot read the app's
    # localStorage, and its requests are cross-site, so the SameSite=Lax auth
    # cookie is not sent and the API answers 401. Never add
    # allow-same-origin or allow-top-navigation here. `nosniff` stops a
    # browser from promoting a .txt to HTML on content sniffing.
    #
    # The app page sets COEP credentialless, and a browser then blocks any
    # framed document that does not set COEP itself: every in-app preview
    # showed the "blocked" icon. A PDF is the one type served without the
    # sandbox: Chrome's PDF viewer refuses to run in a sandboxed document,
    # and a PDF (pinned to application/pdf by nosniff) cannot run as a page
    # on the app origin.
    headers = {
        "Content-Security-Policy": WORKSPACE_SANDBOX_CSP,
        "Cross-Origin-Embedder-Policy": "credentialless",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "X-File-Mtime": f"{mtime:.6f}",
        "Access-Control-Expose-Headers": "X-File-Mtime",
    }
    if file_path.suffix.lower() == ".pdf":
        media_type = "application/pdf"
        del headers["Content-Security-Policy"]
    return FileResponse(file_path, media_type=media_type, headers=headers)


@router.get("/workspace/{path:path}")
async def serve_workspace_file(path: str, session_id: str = Query("")):
    workspace = _workspace_root(session_id)
    file_path = (workspace / path).resolve()
    if not file_path.is_relative_to(workspace):
        raise HTTPException(403, detail="Path traversal blocked")
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(404, detail="File not found")
    if file_path.suffix.lower() in _VIEW_PAGE_EXTS:
        rel = file_path.relative_to(workspace)
        folder = rel.parent.as_posix()
        folder = "" if folder == "." else folder
        grant = make_view_grant(folder, session_id)
        target = _VIEW_PREFIX + grant + "/" + "/".join(quote(part) for part in rel.parts)
        return RedirectResponse(
            target, status_code=302, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
        )
    return _serve_sandboxed(file_path)


@router.get(_VIEW_PREFIX + "{grant}/{path:path}")
async def serve_view_file(grant: str, path: str):
    """A file under a page view grant. Public route: the grant is the auth."""
    session_id, folder = _check_view_grant(grant)
    workspace = _workspace_root(session_id)
    scope = (workspace / folder).resolve()
    file_path = (workspace / path).resolve()
    if not scope.is_relative_to(workspace) or not file_path.is_relative_to(scope):
        raise HTTPException(403, detail="Outside this page's folder")
    if not file_path.is_file():
        raise HTTPException(404, detail="File not found")
    return _serve_sandboxed(file_path)


# --- Video preview ------------------------------------------------------------
# A phone records HEVC (H.265). Chrome and Firefox on Linux have no decoder for
# it, so the Explorer player gave sound and a black picture. The player asks
# here for an H.264 copy, which every browser plays. The copy is made once and
# kept in the cache; the file in the workspace is not changed.

_VIDEO_EXTS = {".mov", ".mp4", ".m4v", ".mkv", ".webm", ".avi", ".ogg"}
_PREVIEW_MAX_EDGE = 1920
_PREVIEW_TIMEOUT_S = 1800
_PREVIEW_KEEP_DAYS = 14
_preview_jobs: dict[str, asyncio.Task] = {}
_preview_failed: dict[str, str] = {}
_preview_slot: asyncio.Semaphore | None = None


def _preview_dir() -> Path:
    return Path(settings.workspace_dir).resolve().parent / "cache" / "video_preview"


def _preview_dir_for(file_path: Path) -> Path:
    """The shared cache, or the session's own folder for a video an incognito
    session holds: a copy in the shared cache would outlive the session."""
    from core import incognito

    try:
        rel = file_path.resolve().relative_to(Path(incognito.INCOGNITO_ROOT).resolve())
    except ValueError:
        return _preview_dir()
    return incognito.root_dir(rel.parts[0]) / "preview"


def _preview_target(file_path: Path) -> Path:
    st = file_path.stat()
    key = hashlib.sha256(f"{file_path}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()[:32]
    return _preview_dir_for(file_path) / f"{key}.mp4"


def _preview_command(src: Path, dst: Path) -> list[str]:
    # ffmpeg applies the rotation tag itself, so the copy is upright. The
    # longer edge is brought down to 1920: a 4K phone clip is 20 MB a second.
    edge = _PREVIEW_MAX_EDGE
    scale = f"scale='if(gt(a,1),min({edge},iw),-2)':'if(gt(a,1),-2,min({edge},ih))'"
    return [
        "ffmpeg", "-nostdin", "-y", "-loglevel", "error",
        "-i", str(src),
        "-map", "0:v:0", "-map", "0:a:0?",
        "-vf", scale,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        "-f", "mp4", str(dst),
    ]  # fmt: skip


async def _make_preview(src: Path, target: Path) -> None:
    global _preview_slot
    if _preview_slot is None:
        _preview_slot = asyncio.Semaphore(1)  # one conversion at a time
    key = target.name
    tmp = target.with_suffix(".part")
    try:
        async with _preview_slot:
            target.parent.mkdir(parents=True, exist_ok=True)
            cutoff = time.time() - _PREVIEW_KEEP_DAYS * 86400
            for old in target.parent.iterdir():
                try:
                    if old.stat().st_mtime < cutoff:
                        old.unlink()
                except OSError:
                    pass
            proc = await asyncio.create_subprocess_exec(
                *_preview_command(src, tmp),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, err = await asyncio.wait_for(proc.communicate(), timeout=_PREVIEW_TIMEOUT_S)
            except (TimeoutError, asyncio.CancelledError):
                proc.kill()
                raise
            if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
                raise RuntimeError((err or b"").decode(errors="replace").strip()[-300:] or "ffmpeg failed")
            tmp.replace(target)
    except Exception as e:  # noqa: BLE001 — the player shows the reason
        _preview_failed[key] = "the conversion took too long" if isinstance(e, TimeoutError) else str(e)[:300]
        logger.warning("video preview failed for %s: %s", src.name, _preview_failed[key])
    finally:
        tmp.unlink(missing_ok=True)
        _preview_jobs.pop(key, None)


@router.get("/api/workspace/video-preview")
async def video_preview(path: str = Query(...), probe: bool = Query(False), session_id: str = Query("")):
    """An H.264 copy of a workspace video, for a browser that cannot play the original.

    probe=1 answers with the state only: ready, converting or failed. The
    first call starts the conversion. Without probe the copy itself is served
    once it is ready (202 until then).
    """
    workspace = _workspace_root(session_id)
    file_path = (workspace / path).resolve()
    if not file_path.is_relative_to(workspace):
        raise HTTPException(403, detail="Path traversal blocked")
    if not file_path.is_file():
        raise HTTPException(404, detail="File not found")
    if file_path.suffix.lower() not in _VIDEO_EXTS:
        raise HTTPException(400, detail="Not a video file")
    if shutil.which("ffmpeg") is None:
        return JSONResponse({"status": "failed", "detail": "ffmpeg is not installed on the server"}, status_code=200)
    target = _preview_target(file_path)
    key = target.name
    if target.is_file():
        if probe:
            return {"status": "ready"}
        return FileResponse(
            target,
            media_type="video/mp4",
            headers={"Content-Security-Policy": "sandbox", "X-Content-Type-Options": "nosniff"},
        )
    if key in _preview_failed and key not in _preview_jobs:
        detail = _preview_failed[key]
        if not probe:
            _preview_failed.pop(key, None)  # a direct request may try again
        return JSONResponse({"status": "failed", "detail": detail}, status_code=200 if probe else 422)
    if key not in _preview_jobs:
        _preview_jobs[key] = asyncio.create_task(_make_preview(file_path, target))
    return JSONResponse({"status": "converting"}, status_code=200 if probe else 202)


# --- Thumbnails ---------------------------------------------------------------
# The Explorer's list and grid show a small picture of an image or a video. A
# thumbnail is made once per (file, mtime, size) and cached beside the video
# copies, so an incognito session's thumbnails stay in its own folder and are
# deleted with it. Anything that cannot be made (a broken file, a format
# Pillow does not read, a decompression bomb) answers 415 and the row keeps
# its icon. SVG is never rasterized here: the client shows it with <img>, in
# which its scripts cannot run.

_THUMB_SIZES = (64, 128, 256)
_THUMB_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff"}
_THUMB_VIDEO_EXTS = _VIDEO_EXTS | {".ogv"}
_THUMB_TIMEOUT_S = 15
# Far above any photo a phone takes (a 200 MP sensor is the outlier) and far
# below what would exhaust memory decoding it.
_THUMB_MAX_PIXELS = 120_000_000
_THUMB_KEEP_DAYS = 30
_THUMB_FAILED_MAX = 2000
_thumb_failed: dict[str, str] = {}
_thumb_slot: asyncio.Semaphore | None = None
_thumb_pruned_at = 0.0

try:  # HEIC/HEIF from a phone, only where the optional plugin is installed
    import pillow_heif  # type: ignore[import-not-found]

    pillow_heif.register_heif_opener()
    _THUMB_IMAGE_EXTS |= {".heic", ".heif"}
except Exception:  # noqa: BLE001 — absent plugin: those files keep their icon
    pass


def _thumb_size(size: int) -> int:
    """The smallest supported edge that is at least ``size``."""
    for s in _THUMB_SIZES:
        if size <= s:
            return s
    return _THUMB_SIZES[-1]


def _thumb_target(file_path: Path, size: int) -> Path:
    st = file_path.stat()
    key = hashlib.sha256(f"{file_path}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()[:32]
    return _preview_dir_for(file_path) / "thumbs" / f"{key}-{size}.webp"


def _thumb_from_image(im, size: int, dst: Path) -> None:
    from PIL import ImageOps

    w, h = im.size
    if w * h > _THUMB_MAX_PIXELS:
        raise ValueError(f"image too large to preview ({w}x{h})")
    # JPEG decodes at 1/2, 1/4 or 1/8 scale when asked first: a 48 MP photo
    # costs a fraction of the memory and time.
    im.draft("RGB", (size * 2, size * 2))
    im = ImageOps.exif_transpose(im)
    im.thumbnail((size, size))
    if im.mode not in ("RGB", "RGBA"):
        im = im.convert("RGBA" if "A" in im.getbands() or im.mode == "P" else "RGB")
    tmp = dst.with_suffix(".part")
    try:
        im.save(tmp, "WEBP", quality=80, method=4)
        tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)


def _make_image_thumb(src: Path, size: int, dst: Path) -> None:
    from PIL import Image

    with Image.open(src) as im:
        _thumb_from_image(im, size, dst)


def _video_poster_png(src: Path) -> bytes:
    """One frame as PNG: a second in, or the first frame of a shorter clip."""
    import subprocess

    for at in ("1", "0"):
        cmd = [
            "ffmpeg", "-nostdin", "-loglevel", "error", "-ss", at, "-i", str(src),
            "-frames:v", "1", "-vf", "scale='min(512,iw)':-2", "-f", "image2pipe", "-vcodec", "png", "-",
        ]  # fmt: skip
        out = subprocess.run(cmd, capture_output=True, timeout=_THUMB_TIMEOUT_S, check=False).stdout
        if out:
            return out
    raise ValueError("no frame could be read from the video")


def _make_video_thumb(src: Path, size: int, dst: Path) -> None:
    import io

    from PIL import Image

    with Image.open(io.BytesIO(_video_poster_png(src))) as im:
        _thumb_from_image(im, size, dst)


def _prune_thumbs(folder: Path) -> None:
    global _thumb_pruned_at
    now = time.time()
    if now - _thumb_pruned_at < 3600:
        return
    _thumb_pruned_at = now
    cutoff = now - _THUMB_KEEP_DAYS * 86400
    try:
        for old in folder.iterdir():
            try:
                if old.stat().st_mtime < cutoff:
                    old.unlink()
            except OSError:
                pass
    except OSError:
        pass


def _build_thumb(src: Path, size: int, dst: Path, video: bool) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    _prune_thumbs(dst.parent)
    (_make_video_thumb if video else _make_image_thumb)(src, size, dst)


def _remember_thumb_failure(key: str, reason: str) -> None:
    if len(_thumb_failed) >= _THUMB_FAILED_MAX:
        _thumb_failed.pop(next(iter(_thumb_failed)))
    _thumb_failed[key] = reason


@router.get("/api/workspace/thumb")
async def workspace_thumb(
    path: str = Query(...),
    size: int = Query(128),
    session_id: str = Query(""),
    v: str = Query("", description="The file's mtime; makes the URL safe to cache forever"),
):
    """A small WebP of a workspace image or video, for the Explorer."""
    workspace = _workspace_root(session_id)
    file_path = (workspace / path).resolve()
    if not file_path.is_relative_to(workspace):
        raise HTTPException(403, detail="Path traversal blocked")
    if not file_path.is_file():
        raise HTTPException(404, detail="File not found")
    ext = file_path.suffix.lower()
    video = ext in _THUMB_VIDEO_EXTS
    if not video and ext not in _THUMB_IMAGE_EXTS:
        raise HTTPException(415, detail="No thumbnail for this kind of file")
    if video and shutil.which("ffmpeg") is None:
        raise HTTPException(415, detail="ffmpeg is not installed on the server")
    edge = _thumb_size(size)
    target = _thumb_target(file_path, edge)
    key = target.name
    if key in _thumb_failed:
        raise HTTPException(415, detail=_thumb_failed[key])
    if not target.is_file():
        global _thumb_slot
        if _thumb_slot is None:
            # Its own slots: the video-preview one can be busy for half an hour.
            _thumb_slot = asyncio.Semaphore(3)
        async with _thumb_slot:
            if not target.is_file():
                try:
                    await asyncio.wait_for(
                        run_background(_build_thumb, file_path, edge, target, video), timeout=_THUMB_TIMEOUT_S + 5
                    )
                except Exception as e:  # noqa: BLE001 — any failure means "show the icon"
                    reason = "the thumbnail took too long" if isinstance(e, TimeoutError) else str(e)[:200]
                    _remember_thumb_failure(key, reason or type(e).__name__)
                    logger.info("thumbnail failed for %s: %s", file_path.name, _thumb_failed[key])
                    raise HTTPException(415, detail=_thumb_failed[key]) from None
    if workspace != Path(settings.workspace_dir).resolve():
        cache = "no-store"  # an incognito session's pictures stay out of the browser's disk cache
    elif v:
        cache = "private, max-age=31536000, immutable"
    else:
        cache = "private, max-age=60"
    return FileResponse(
        target,
        media_type="image/webp",
        headers={"Content-Security-Policy": "sandbox", "X-Content-Type-Options": "nosniff", "Cache-Control": cache},
    )


def _stale(file_path: Path, base_mtime) -> float | None:
    """Current mtime when ``base_mtime`` is stale, else None.

    Optimistic concurrency, opt-in: a caller that omits ``base_mtime`` keeps
    the old last-writer-wins behaviour, so agent tools, curl and older clients
    are unaffected. Only the editor, which knows what it read, sends one.
    """
    if base_mtime is None or not file_path.is_file():
        return None
    try:
        base = float(base_mtime)
    except (TypeError, ValueError):
        return None
    try:
        current = file_path.stat().st_mtime
    except OSError:
        return None
    return current if abs(current - base) > MTIME_TOLERANCE_S else None


@router.put("/workspace/{path:path}")
async def save_workspace_file(path: str, body: dict, session_id: str = Query("")):
    workspace = _workspace_root(session_id)
    file_path = (workspace / path).resolve()
    if not file_path.is_relative_to(workspace):
        raise HTTPException(403, detail="Path traversal blocked")
    content = body.get("content", "")
    if len(content) > MAX_UPLOAD_SIZE:
        raise HTTPException(413, detail=f"Content too large ({len(content)} bytes, max {MAX_UPLOAD_SIZE})")
    changed = _stale(file_path, body.get("base_mtime"))
    if changed is not None:
        return JSONResponse(status_code=409, content={"detail": "changed_on_disk", "mtime": changed})
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(content)
    return {"saved": True, "path": path, "bytes": len(content), "mtime": file_path.stat().st_mtime}


@router.delete("/workspace/{path:path}")
async def delete_workspace_entry(path: str, session_id: str = Query("")):
    workspace = _workspace_root(session_id)
    target = (workspace / path).resolve()
    if not target.is_relative_to(workspace):
        raise HTTPException(403, detail="Path traversal blocked")
    if target == workspace:
        raise HTTPException(400, detail="Cannot delete workspace root")
    # A folder here can hold 100k+ files, so the scan and rmtree stay off the loop.
    await run_background(_delete_entry, workspace, target)
    return {"deleted": True, "path": path}


def _delete_entry(workspace: Path, target: Path) -> None:
    if not target.exists():
        raise HTTPException(404, detail="Not found")
    if target.is_file():
        target.unlink()
    elif target.is_dir():
        for dirpath, dirnames, filenames in os.walk(str(target)):
            for name in dirnames + filenames:
                entry = Path(dirpath) / name
                if not entry.is_symlink():
                    continue
                try:
                    dest = entry.resolve()
                except (OSError, RuntimeError):
                    # Unresolvable link — a self-referential or circular one,
                    # or a dangling target. There is no real path outside the
                    # workspace for it to reach, and rmtree unlinks the link
                    # itself without following it. Letting resolve() raise
                    # turned the whole delete into a 500, so such a directory
                    # could never be removed from the UI. Both exception types
                    # are needed: pathlib re-raises the ELOOP OSError as a
                    # RuntimeError("Symlink loop from ...").
                    continue
                if not dest.is_relative_to(workspace):
                    raise HTTPException(
                        400, detail=f"Refusing to delete: external symlink at {entry.relative_to(workspace)}"
                    )
        shutil.rmtree(target)
    else:
        raise HTTPException(400, detail="Not a file or directory")


# --- Several entries at once: zip download, archive, move ---------------------
# The Explorer can select many rows. These routes take the selection as a list
# of workspace-relative paths, each checked like any single path. A zip for
# download is built in the cache (an incognito session's own folder for its
# files), and handed back as a short-lived, single-use link under /api/, so it
# still needs the login: the browser navigates to it and the server streams
# the file and deletes it. Nothing is held in the page's memory.

_BULK_MAX_PATHS = 2000
_BULK_MAX_FILES = 20_000
_BULK_MAX_BYTES = 2 * 1024**3
_ZIP_TTL_S = 300
# Already compressed: deflating them again costs CPU and saves nothing.
_ZIP_STORED_EXTS = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".avif",
    ".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".ogv",
    ".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".flac",
    ".zip", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar", ".zst",
    ".pdf", ".docx", ".xlsx", ".pptx", ".woff", ".woff2",
}  # fmt: skip


def _bulk_paths(body: dict) -> list[str]:
    paths = body.get("paths")
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p.strip() for p in paths):
        raise HTTPException(400, detail="paths must be a non-empty list of workspace paths")
    if len(paths) > _BULK_MAX_PATHS:
        raise HTTPException(413, detail=f"Too many entries selected ({len(paths)}, max {_BULK_MAX_PATHS})")
    return paths


def _selected_entry(workspace: Path, rel: str) -> Path:
    """One selected path, checked. The last part is kept as it is, not
    resolved, so a selected link is the link and not what it points to."""
    name = Path(rel).name
    if name in ("", ".", ".."):
        raise HTTPException(400, detail=f"Not a file or folder: {rel}")
    parent = (workspace / rel).parent.resolve()
    target = parent / name
    if not parent.is_relative_to(workspace) or target == workspace:
        raise HTTPException(403, detail="Path traversal blocked")
    if not target.exists() and not target.is_symlink():
        raise HTTPException(404, detail=f"Not found: {rel}")
    return target


def _selection(workspace: Path, paths: list[str]) -> list[Path]:
    """The selected entries, de-duplicated, with any entry that sits inside
    another selected folder dropped: the folder already carries it."""
    out: dict[Path, None] = {}
    for rel in paths:
        out.setdefault(_selected_entry(workspace, rel), None)
    return [t for t in out if not any(p in out for p in t.parents)]


def _inside(workspace: Path, entry: Path) -> bool:
    """Does ``entry`` (a link is followed) stay inside the workspace?"""
    try:
        return entry.resolve(strict=True).is_relative_to(workspace)
    except (OSError, RuntimeError):
        return False


def _zip_plan(workspace: Path, targets: list[Path]) -> list[tuple[Path | None, str]]:
    """(source file, name in the zip) for every file, and (None, "dir/") for
    an empty folder. Names are relative to the selection's common parent, so
    a selected folder keeps its own name at the top. Links that leave the
    workspace are left out; a selected one is refused."""
    common = Path(os.path.commonpath([str(t.parent) for t in targets]))
    plan: list[tuple[Path | None, str]] = []
    total = 0

    def add(src: Path) -> None:
        nonlocal total
        size = src.stat().st_size
        total += size
        plan.append((src, src.relative_to(common).as_posix()))
        if len(plan) > _BULK_MAX_FILES:
            raise HTTPException(413, detail=f"Too many files (more than {_BULK_MAX_FILES})")
        if total > _BULK_MAX_BYTES:
            raise HTTPException(413, detail="The selection is larger than 2 GB")

    for target in targets:
        if not _inside(workspace, target):
            raise HTTPException(403, detail=f"{target.name} points outside the workspace")
        if target.is_file():
            add(target)
            continue
        if not target.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
            here = Path(dirpath)
            # A linked folder is not walked into; one that stays inside is
            # reached through its real place if that is selected too.
            dirnames[:] = [d for d in dirnames if not (here / d).is_symlink()]
            if not dirnames and not filenames:
                plan.append((None, here.relative_to(common).as_posix() + "/"))
            for name in filenames:
                f = here / name
                if f.is_symlink() and not _inside(workspace, f):
                    continue
                if f.is_file():
                    add(f)
    return plan


def _write_zip(plan: list[tuple[Path | None, str]], dst: Path) -> None:
    import zipfile

    tmp = dst.with_name(dst.name + ".part")
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as zf:
            for src, arc in plan:
                if src is None:
                    zf.writestr(arc, b"")
                    continue
                stored = src.suffix.lower() in _ZIP_STORED_EXTS
                zf.write(src, arc, compress_type=zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED)
        tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)


def _zip_dir_for(workspace: Path) -> Path:
    """Download zips: the shared cache, or an incognito session's own folder."""
    from core import incognito

    try:
        rel = workspace.relative_to(Path(incognito.INCOGNITO_ROOT).resolve())
    except ValueError:
        return Path(settings.workspace_dir).resolve().parent / "cache" / "zips"
    return incognito.root_dir(rel.parts[0]) / "zips"


def _prune_zips(folder: Path) -> None:
    cutoff = time.time() - _ZIP_TTL_S - 60
    try:
        for old in folder.iterdir():
            try:
                if old.stat().st_mtime < cutoff:
                    old.unlink()
            except OSError:
                pass
    except OSError:
        pass


def _zip_name(workspace: Path, targets: list[Path]) -> str:
    if len(targets) == 1:
        base = targets[0].stem if targets[0].is_file() else targets[0].name
    else:
        parent = Path(os.path.commonpath([str(t.parent) for t in targets]))
        base = "workspace" if parent == workspace else parent.name
    base = "".join(c for c in base if c.isalnum() or c in " ._-()").strip(" .") or "files"
    return f"{base[:80]}.zip"


def _zip_sig(exp: int, sid: str, token: str, name: str) -> str:
    msg = f"zip|{exp}|{sid}|{token}|{name}".encode()
    return _b64(hmac.new(_view_key(), msg, hashlib.sha256).digest()[:18])


def make_zip_ticket(token: str, name: str, session_id: str = "", now: float | None = None) -> str:
    exp = int((time.time() if now is None else now) + _ZIP_TTL_S)
    sid = session_id or "-"
    return f"{exp}.{sid}.{token}.{_b64(name.encode())}.{_zip_sig(exp, sid, token, name)}"


@router.post("/api/workspace/zip")
async def zip_selection(body: dict):
    """Build a zip of the selected entries; answer with a link to fetch it once."""
    session_id = body.get("session_id") or ""
    session_id = session_id if isinstance(session_id, str) else ""
    workspace = _workspace_root(session_id)
    targets = _selection(workspace, _bulk_paths(body))
    plan = await run_background(_zip_plan, workspace, targets)
    folder = _zip_dir_for(workspace)
    folder.mkdir(parents=True, exist_ok=True)
    _prune_zips(folder)
    token = secrets.token_hex(16)
    await run_background(_write_zip, plan, folder / f"{token}.zip")
    name = _zip_name(workspace, targets)
    ticket = make_zip_ticket(token, name, session_id)
    return {
        "url": f"/api/workspace/zip/{ticket}",
        "name": name,
        "files": sum(1 for src, _ in plan if src is not None),
        "expires_in": _ZIP_TTL_S,
    }


@router.get("/api/workspace/zip/{ticket}")
async def download_zip(ticket: str):
    """Stream a zip built by POST /api/workspace/zip, once, then delete it."""
    try:
        exp_s, sid, token, name_b, sig = ticket.split(".")
        exp = int(exp_s)
        name = _unb64(name_b).decode()
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(404, detail="No such download") from None
    if not token.isalnum() or not hmac.compare_digest(sig, _zip_sig(exp, sid, token, name)):
        raise HTTPException(404, detail="No such download")
    if exp < time.time():
        raise HTTPException(410, detail="This download link has expired; make the zip again")
    folder = _zip_dir_for(_workspace_root("" if sid == "-" else sid))
    claimed = folder / f"{token}.sending"
    try:
        # A rename is atomic: of two requests for one link, one gets the file.
        os.rename(folder / f"{token}.zip", claimed)
    except OSError:
        raise HTTPException(410, detail="This download link was already used") from None
    return FileResponse(
        claimed,
        media_type="application/zip",
        filename=name,
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        background=BackgroundTask(claimed.unlink, missing_ok=True),
    )


def _dest_dir(workspace: Path, dest: object) -> Path:
    if not isinstance(dest, str):
        raise HTTPException(400, detail="dest_dir must be a workspace folder")
    target = (workspace / dest).resolve() if dest.strip("/") else workspace
    if not target.is_relative_to(workspace):
        raise HTTPException(403, detail="Path traversal blocked")
    if not target.is_dir():
        raise HTTPException(404, detail=f"Folder not found: {dest}")
    return target


def _archive_name(raw: object) -> str:
    name = unicodedata.normalize("NFKC", raw if isinstance(raw, str) else "").strip()
    name = "".join(c for c in name if unicodedata.category(c) not in ("Cc", "Cf"))
    if not name or "/" in name or "\\" in name or name.startswith(".") or name in ("..",):
        raise HTTPException(400, detail="Give the archive a plain file name, like photos.zip")
    if not name.lower().endswith(".zip"):
        name += ".zip"
    return name[:200]


def _place_archive(tmp: Path, dest: Path, name: str, unique: bool) -> Path:
    """Give the finished zip its name without ever replacing a file: a hard
    link fails when the name is taken, where a rename would overwrite."""
    stem, suffix = name[: -len(".zip")], ".zip"
    candidates = [name] + ([f"{stem}_{i}{suffix}" for i in range(1, 101)] if unique else [])
    try:
        for cand in candidates:
            final = dest / cand
            try:
                os.link(tmp, final)
                return final
            except FileExistsError:
                continue
        raise HTTPException(409, detail=f"{name} already exists in this folder")
    finally:
        tmp.unlink(missing_ok=True)


@router.post("/api/workspace/archive")
async def archive_selection(body: dict):
    """Pack the selected entries into a .zip saved in a workspace folder."""
    session_id = body.get("session_id") or ""
    session_id = session_id if isinstance(session_id, str) else ""
    workspace = _workspace_root(session_id)
    targets = _selection(workspace, _bulk_paths(body))
    dest = _dest_dir(workspace, body.get("dest_dir", ""))
    name = _archive_name(body.get("name"))
    unique = bool(body.get("unique", False))
    if not unique and (dest / name).exists():
        raise HTTPException(409, detail=f"{name} already exists in this folder")
    plan = await run_background(_zip_plan, workspace, targets)
    tmp = dest / f".{secrets.token_hex(8)}.zip.part"
    await run_background(_write_zip, plan, tmp)
    final = _place_archive(tmp, dest, name, unique)
    return {
        "path": final.relative_to(workspace).as_posix(),
        "name": final.name,
        "files": sum(1 for src, _ in plan if src is not None),
        "bytes": final.stat().st_size,
    }


def _move_entries(workspace: Path, targets: list[Path], dest: Path) -> dict:
    moved, conflicts = [], []
    for target in targets:
        rel = target.relative_to(workspace).as_posix()
        if target == dest or dest.is_relative_to(target):
            conflicts.append({"path": rel, "reason": "a folder cannot be moved into itself"})
            continue
        if target.parent == dest:
            conflicts.append({"path": rel, "reason": "already in that folder"})
            continue
        new = dest / target.name
        if new.exists() or new.is_symlink():
            conflicts.append({"path": rel, "reason": f"{target.name} already exists there"})
            continue
        try:
            shutil.move(str(target), str(new))
        except OSError as e:
            conflicts.append({"path": rel, "reason": e.strerror or str(e)})
            continue
        moved.append({"from": rel, "to": new.relative_to(workspace).as_posix()})
    return {"moved": moved, "conflicts": conflicts}


@router.post("/api/workspace/move")
async def move_selection(body: dict):
    """Move the selected entries into a folder. Nothing is ever overwritten:
    an entry whose name is taken there is reported and left where it is."""
    session_id = body.get("session_id") or ""
    session_id = session_id if isinstance(session_id, str) else ""
    workspace = _workspace_root(session_id)
    targets = _selection(workspace, _bulk_paths(body))
    dest = _dest_dir(workspace, body.get("dest_dir", ""))
    return await run_background(_move_entries, workspace, targets, dest)


_SENSITIVE_FILES = {"settings.json", ".env", "secrets.json", "credentials.json"}


@router.get("/api/datafiles")
async def list_datafiles():
    data_dir = Path("data")
    if not data_dir.exists():
        return {"files": []}
    files = []
    for f in sorted(data_dir.iterdir()):
        if f.is_file() and f.suffix not in (".db", ".db-wal", ".db-shm") and f.name not in _SENSITIVE_FILES:
            files.append({"name": f.name, "size": f.stat().st_size})
    return {"files": files}


@router.post("/api/upload")
async def upload_file(file: UploadFile = File(...), path: str = Form(""), session_id: str = Form("")):
    """Upload one file into the workspace.

    ``path`` is an optional directory relative to the workspace root — the
    folder the Explorer is currently showing. Omitted, uploads land at the
    root, which is the old behaviour and what every other caller does. It goes
    through the same traversal check as every other workspace route.
    """
    if not file.filename:
        raise HTTPException(400, detail="No filename")

    # Sanitize filename: normalize Unicode, strip control chars, block traversal
    filename = unicodedata.normalize("NFKC", file.filename)
    filename = "".join(c for c in filename if unicodedata.category(c) not in ("Cc", "Cf"))
    filename = filename.replace("/", "_").replace("\\", "_").replace("..", "_")

    # Check extension
    ext = Path(filename).suffix.lower()
    if ext in BLOCKED_EXTENSIONS:
        raise HTTPException(400, detail=f"Extension {ext} not allowed")

    # Read with size limit
    content = await file.read()
    if len(content) > MAX_UPLOAD_SIZE:
        raise HTTPException(400, detail=f"File too large ({len(content)} bytes, max {MAX_UPLOAD_SIZE})")

    # Save to workspace. Up to 250 MB of disk writes, so this stays off the loop.
    workspace = _workspace_root(session_id)
    workspace.mkdir(parents=True, exist_ok=True)

    dest_dir = workspace
    if path:
        candidate = (workspace / path).resolve()
        if not candidate.is_relative_to(workspace):
            raise HTTPException(403, detail="Path traversal blocked")
        dest_dir = candidate

    dest = await run_background(_write_upload, dest_dir, filename, content)
    rel = dest.relative_to(workspace).as_posix()
    return {"filename": dest.name, "path": rel, "size": len(content)}


def _write_upload(dest_dir: Path, filename: str, content: bytes) -> Path:
    """Write to the first free name. Off the loop, two uploads can overlap, so
    exclusive create picks the name: an exists() check could lose that race."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    plain = Path(filename)
    candidates = [plain.name, *(f"{plain.stem}_{i}{plain.suffix}" for i in range(1, 101))]
    for name in candidates:
        dest = dest_dir / name
        try:
            with open(dest, "xb") as f:
                f.write(content)
            return dest
        except FileExistsError:
            continue
    raise HTTPException(409, detail="Too many filename collisions")
