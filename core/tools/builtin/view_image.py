"""view_image — let the agent LOOK at an image it rendered.

The context compiler inlines image bytes for exactly one location: an
``[attached: file]`` reference in the LATEST user-role message (vision models
only). Agent-side paths are all text: tool results carry no image blocks,
file_read refuses binaries, and mid-turn system messages get stripped by
provider normalization. Field case (ARC-2 task 136b0064): agents rendered
grids to ASCII coordinate tables for hours because a self-made PNG had no
route into context — while the chained-path structure was visible at a
glance.

This tool closes the loop by riding the one path that already works: it
validates the file, then inserts a clearly-labelled synthetic user-role note
containing the ``[attached: ...]`` reference. On the next round that note IS
the latest user message, so the existing expansion turns it into a real
image block. No compiler or provider changes — the battle-tested user-image
path end to end.
"""

from __future__ import annotations

import logging
import threading

from config import settings
from db import models as db

logger = logging.getLogger(__name__)

# Keep in lockstep with the compiler's inline set (core/context/compiler.py).
_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}

_NOTE_PREFIX = "[view_image]"

# Pictures one round may queue when settings.image_max_per_prompt is 0 (no
# server limit). Each one costs prompt tokens, so the number stays small.
_DEFAULT_ROUND_CAP = 4
# view_image calls of one round can run at the same time; they share one note.
_note_lock = threading.Lock()
# Paths one call may name. Past the round's picture limit they are combined
# into one contact sheet, so the limit here is about sheet legibility.
_MAX_PATHS = 6
# Longest edge of one contact-sheet tile, in pixels.
_SHEET_TILE = 512

_VISIBILITY_TEXT = (
    "From your NEXT round it appears as an actual image in your context, attached to a "
    "'[view_image]' note. Only the pictures queued in your most recent round are visible; "
    "older ones revert to text markers, so call view_image again to look at one again. "
    "If the active model cannot accept images, the reference stays text."
)


def _round_cap() -> int:
    return int(getattr(settings, "image_max_per_prompt", 0) or 0) or _DEFAULT_ROUND_CAP


def _open_round_note(session_id: str) -> dict | None:
    """The view_image note this round already wrote, if it is still the newest message.

    A reply from the model or a tool result after it means a new round began.
    """
    try:
        rows = db.get_messages(session_id, last=1)
    except Exception:
        return None
    last = rows[-1] if rows else None
    if last and last.get("role") == "user" and (last.get("content") or "").startswith(_NOTE_PREFIX):
        return last
    return None


def _check_image(path: str):
    """(resolved path, size) for a file view_image may queue, or an error string."""
    from pathlib import Path

    from core.context.compiler import MAX_INLINE_ATTACH_BYTES
    from core.tools.paths import safe_read_path

    ext = Path(path).suffix.lower()
    if ext not in _IMAGE_EXTENSIONS:
        return (
            f"Error: '{path}' is not a supported image type "
            f"({', '.join(sorted(_IMAGE_EXTENSIONS))}). Render to PNG first."
        )
    try:
        resolved = safe_read_path(path)
    except ValueError as e:
        return f"Error: path rejected — {e}"
    if not resolved.exists() or not resolved.is_file():
        return f"Error: '{path}' does not exist (render it first, then call view_image)."

    budget = int(settings.max_inline_attach_bytes or MAX_INLINE_ATTACH_BYTES)
    size = resolved.stat().st_size
    if int(size * 1.34) > budget:  # base64 overhead, same maths as the compiler
        return (
            f"Error: '{path}' is {size} bytes; the inline budget is {budget}. "
            "Downscale the render (smaller figure, lower DPI) and retry."
        )
    return resolved, size


def _requested_paths(path, paths) -> list[str]:
    """path and paths merged, in order, without repeats. A paths value sent as
    a JSON string or a single string is read the way it was meant."""
    import json as _json

    items: list = [path] if path else []
    if isinstance(paths, str):
        try:
            decoded = _json.loads(paths)
        except ValueError:
            decoded = paths
        paths = decoded if isinstance(decoded, list) else [decoded]
    if isinstance(paths, (list, tuple)):
        items.extend(paths)
    out: list[str] = []
    for item in items:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def view_image(path: str = "", paths: list | None = None, _context: dict | None = None) -> str:
    """Queue image files so the model actually sees them next round."""
    session_id = (_context or {}).get("session_id", "")
    if not session_id:
        return "Error: view_image needs a session context and none was provided."

    requested = _requested_paths(path, paths)
    if not requested:
        return "Error: view_image needs path='<image>' or paths=['<image>', ...]."
    if len(requested) > _MAX_PATHS:
        return (
            f"Error: view_image takes at most {_MAX_PATHS} images per call; {len(requested)} were given. "
            "Nothing was queued. Pass the ones you need most."
        )

    if len(requested) == 1:
        checked = _check_image(requested[0])
        if isinstance(checked, str):
            return checked
        return _queue_one(session_id, requested[0], *checked)

    good: list[tuple] = []
    refused: list[str] = []
    for item in requested:
        checked = _check_image(item)
        if isinstance(checked, str):
            refused.append(checked)
        else:
            good.append(checked)
    if not good:
        return "Error: none of the images could be queued:\n" + "\n".join(refused)
    answer = _queue_many(session_id, good)
    if refused:
        answer += "\nNot queued:\n" + "\n".join(refused)
    return answer


def _queue_one(session_id: str, path: str, resolved, size: int) -> str:
    # Only the newest user message has its pictures sent. Each call used to
    # write its own note, so five calls in one round showed the last picture
    # only, and every call still answered "Image queued": the agent then
    # described four pictures it never saw. The calls of one round now share
    # one note, up to the cap, and a call over the cap says so.
    cap = _round_cap()
    with _note_lock:
        open_note = _open_round_note(session_id)
        if open_note is not None:
            queued = open_note["content"].count("[attached:")
            if f"[attached: {resolved}]" in open_note["content"]:
                return f"Image queued: {resolved} is already queued for your next round."
            if queued >= cap:
                return (
                    f"Error: '{path}' is NOT queued. A round can show {cap} picture(s) and {queued} "
                    "are queued already. Look at those first, then call view_image for this one "
                    "in a later round."
                )
            db.update_message_content(open_note["id"], open_note["content"] + f"\n[attached: {resolved}]")
            logger.info("view_image queued %s (%d bytes) for session %s", resolved, size, session_id[:12])
            return _queued_text(resolved, size, queued + 1, cap)
        return _queue_new_note(session_id, resolved, size, cap)


def _queue_many(session_id: str, good: list[tuple]) -> str:
    """Queue several checked images in the round's one shared note.

    They go in as separate pictures while the round has room for all of them;
    otherwise as ONE labelled contact sheet, which takes one place. A sheet
    shows less detail than the pictures it combines, so the answer says how
    to look at one alone.
    """
    cap = _round_cap()
    with _note_lock:
        open_note = _open_round_note(session_id)
        content = open_note["content"] if open_note is not None else ""
        queued = content.count("[attached:")
        new = [(r, s) for r, s in good if f"[attached: {r}]" not in content]
        if not new:
            return "Images queued: all of them are already queued for your next round."
        room = cap - queued
        if room <= 0:
            return (
                f"Error: the images are NOT queued. A round can show {cap} picture(s) and {queued} "
                "are queued already. Look at those first, then call view_image for these "
                "in a later round."
            )
        if len(new) <= room:
            attach = [r for r, _ in new]
            first = queued + 1
            last = queued + len(new)
            names = ", ".join(str(r) for r in attach)
            count = f"{len(new)} picture" + ("s" if len(new) != 1 else "")
            place = f"pictures {first}-{last}" if last > first else f"picture {first}"
            text = f"Images queued: {count} ({names}), {place} of at most {cap} this round. "
        else:
            try:
                sheet, labels = _contact_sheet([r for r, _ in new])
            except Exception as e:
                logger.warning("view_image contact sheet failed: %s", e)
                return (
                    f"Error: the images are NOT queued. {len(new)} images do not fit the {room} "
                    f"place(s) left this round, and combining them into one sheet failed ({e}). "
                    "Pass fewer paths."
                )
            attach = [sheet]
            text = (
                f"Contact sheet queued: {sheet} combines {len(new)} images as ONE picture "
                f"(picture {queued + 1} of at most {cap} this round), because a round can show "
                f"{cap} picture(s). Tiles, left to right, top to bottom: {'; '.join(labels)}. "
                "Each tile is smaller than its image: for full detail call view_image(path=...) "
                "on one image. "
            )
        markers = "".join(f"\n[attached: {r}]" for r in attach)
        if open_note is not None:
            db.update_message_content(open_note["id"], content + markers)
        else:
            _write_note(session_id, markers)
        logger.info("view_image queued %d picture(s) for session %s", len(attach), session_id[:12])
    return text + _VISIBILITY_TEXT


def _contact_sheet(images: list) -> tuple:
    """One labelled grid of the images, written to the tool-output tree.

    The tree is the incognito session's own folder when the call belongs to
    one, and it is a read root, so the compiler can inline the sheet.
    Returns (sheet path, tile labels).
    """
    import math
    import time
    import uuid

    from PIL import Image, ImageDraw, ImageFont

    from core.tools.truncation import output_dir

    count = len(images)
    cols = min(3, math.ceil(math.sqrt(count)))
    rows = math.ceil(count / cols)
    tile, label_h, pad = _SHEET_TILE, 26, 6
    sheet = Image.new("RGB", (cols * (tile + pad) + pad, rows * (tile + label_h + pad) + pad), (255, 255, 255))
    draw = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.load_default(size=16)
    except TypeError:  # older Pillow: fixed-size bitmap font
        font = ImageFont.load_default()
    labels = []
    for i, src in enumerate(images):
        x = pad + (i % cols) * (tile + pad)
        y = pad + (i // cols) * (tile + label_h + pad)
        label = f"{i + 1}. {src.name}"
        try:
            with Image.open(src) as im:
                im.thumbnail((tile, tile))
                pic = im.convert("RGB")
            sheet.paste(pic, (x + (tile - pic.width) // 2, y + (tile - pic.height) // 2))
        except Exception:
            label += " (unreadable)"
            draw.rectangle([x, y, x + tile - 1, y + tile - 1], outline=(200, 0, 0), width=2)
        draw.text((x, y + tile + 4), label[:60], fill=(0, 0, 0), font=font)
        labels.append(label)
    if all(lbl.endswith("(unreadable)") for lbl in labels):
        raise ValueError("no image could be read")
    folder = output_dir().resolve()
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / f"view_image_sheet_{int(time.time())}_{uuid.uuid4().hex[:6]}.jpg"
    sheet.save(out, "JPEG", quality=85)
    return out, labels


def _queued_text(resolved, size: int, position: int, cap: int) -> str:
    return (
        f"Image queued: {resolved} ({size} bytes), picture {position} of at most {cap} this round. " + _VISIBILITY_TEXT
    )


def _queue_new_note(session_id: str, resolved, size: int, cap: int) -> str:
    _write_note(session_id, f"\n[attached: {resolved}]")
    logger.info("view_image queued %s (%d bytes) for session %s", resolved, size, session_id[:12])
    return _queued_text(resolved, size, 1, cap)


def _write_note(session_id: str, markers: str) -> None:
    """Start the round's shared note with these `[attached: ...]` lines."""
    note = (
        f"{_NOTE_PREFIX} Harness-injected on the agent's own request via the "
        "view_image tool — not a human message. The agent asked to look at "
        f"this rendered image:{markers}"
    )
    # Stamp EXACTLY like /api/chat/inject: without metadata.injected the
    # compiler's turn-scoping filter reads this row as a QUEUED next-turn
    # message and excludes it from the current compile — the model never
    # received the note or the image (field case 66cc9f8865ae: smoke test
    # answered "Red" for a yellow PNG; prompt-token delta proved no image
    # was inlined; sessions f586/1aec were vision-blind all along). The
    # parent stamp also sorts the note chronologically inside the turn.
    import json as _json

    meta: dict = {"injected": True}
    try:
        from sessions.manager import get_manager

        _s = get_manager().get(session_id)
        _turn_root = getattr(_s, "current_turn_user_msg_id", None) if _s else None
        if _turn_root is not None:
            meta["parent_user_msg_id"] = _turn_root
    except Exception:
        pass  # stamp what we can — injected:True alone unblocks the filter
    db.add_message(session_id, "user", note, metadata=_json.dumps(meta))


def register(reg) -> None:
    reg.register(
        name="view_image",
        func=view_image,
        description=(
            "LOOK at an image file with your own eyes (vision-capable models). "
            "Render grids/plots/diagrams to PNG in the workspace, then call this "
            "with the path — the actual image enters your context on the next "
            "round. Visual structure (paths, symmetry, alignment, shapes) is "
            "often obvious in a picture and invisible in coordinate printouts. "
            "Pass paths=[...] (up to 6) to look at several at once: past the round's "
            "picture limit they arrive as ONE labelled contact sheet. Several calls in one "
            "round arrive together, up to that limit; a call over it returns an error. "
            "A picture is visible for one round: call again for a second look. "
            "Supported: .png .jpg .jpeg .gif .webp."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Image file path (workspace-relative or absolute within allowed roots)",
                },
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Several image paths at once, up to 6 (instead of, or with, path)",
                },
            },
        },
        category="core",
        tags=["vision", "image", "analysis"],
        safety_level="safe",
    )
