"""view_image took one path, so five clip strips took five rounds (2026-12-06).

Each new picture batch also turned the previous pictures back into text in
the middle of the prompt, which breaks the prefix cache. view_image now takes
paths=[...] (up to 6): separate pictures while the round has room, otherwise
one labelled contact sheet in the tool-output tree. The round's one shared
note stays, and the single-path wording does not change.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from PIL import Image

from config import settings
from core.tools.builtin.view_image import view_image
from db import models as db


@pytest.fixture()
def strips():
    from core.tools.paths import workspace

    root = workspace()
    root.mkdir(parents=True, exist_ok=True)
    made = []
    for i in range(1, 7):
        p = root / f"strip_{i}.png"
        Image.new("RGB", (80, 40), (40 * i, 10, 10)).save(p)
        made.append(p)
    yield made
    for p in made:
        p.unlink(missing_ok=True)


def _notes(sid):
    return [m["content"] for m in db.get_messages(sid) if m["role"] == "user"]


def _attached(note):
    return re.findall(r"\[attached: ([^\]]+)\]", note)


def test_several_paths_that_fit_go_in_as_separate_pictures(strips, monkeypatch):
    monkeypatch.setattr(settings, "image_max_per_prompt", 4)
    sid = db.create_session(title="many")
    out = view_image(paths=[str(p) for p in strips[:3]], _context={"session_id": sid})
    assert out.startswith("Images queued: 3 pictures") and "pictures 1-3 of at most 4" in out
    notes = _notes(sid)
    assert len(notes) == 1 and _attached(notes[0]) == [str(p) for p in strips[:3]]


def test_path_and_paths_combine_without_repeats(strips, monkeypatch):
    monkeypatch.setattr(settings, "image_max_per_prompt", 4)
    sid = db.create_session(title="combine")
    view_image(path=str(strips[0]), paths=[str(strips[0]), str(strips[1])], _context={"session_id": sid})
    assert _attached(_notes(sid)[0]) == [str(strips[0]), str(strips[1])]


def test_more_than_fit_become_one_labelled_contact_sheet(strips, monkeypatch):
    from core.tools.truncation import output_dir

    monkeypatch.setattr(settings, "image_max_per_prompt", 2)
    sid = db.create_session(title="sheet")
    out = view_image(paths=[str(p) for p in strips[:5]], _context={"session_id": sid})
    assert out.startswith("Contact sheet queued:"), out
    for i in range(1, 6):
        assert f"{i}. strip_{i}.png" in out
    attached = _attached(_notes(sid)[0])
    assert len(attached) == 1
    sheet = Path(attached[0])
    assert sheet.parent == output_dir().resolve() and sheet.exists()
    with Image.open(sheet) as im:
        assert im.width > 80 and im.height > 40


def test_the_sheet_reaches_the_model_as_one_picture(strips, monkeypatch):
    from core.context.compiler import _expand_user_message_with_attachments

    monkeypatch.setattr(settings, "image_max_per_prompt", 2)
    sid = db.create_session(title="sheet-compile")
    view_image(paths=[str(p) for p in strips[:4]], _context={"session_id": sid})
    blocks, _ = _expand_user_message_with_attachments(_notes(sid)[0], 32 * 1024 * 1024)
    assert len(blocks) == 2 and blocks[1]["type"] == "image_url"


def test_many_paths_join_the_rounds_open_note(strips, monkeypatch):
    monkeypatch.setattr(settings, "image_max_per_prompt", 3)
    sid = db.create_session(title="join")
    view_image(str(strips[0]), _context={"session_id": sid})
    out = view_image(paths=[str(p) for p in strips[1:4]], _context={"session_id": sid})
    assert out.startswith("Contact sheet queued:") and "picture 2 of at most 3" in out
    notes = _notes(sid)
    assert len(notes) == 1 and len(_attached(notes[0])) == 2


def test_a_full_round_refuses_the_batch(strips, monkeypatch):
    monkeypatch.setattr(settings, "image_max_per_prompt", 1)
    sid = db.create_session(title="full")
    view_image(str(strips[0]), _context={"session_id": sid})
    out = view_image(paths=[str(p) for p in strips[1:3]], _context={"session_id": sid})
    assert out.startswith("Error:") and "NOT queued" in out


def test_bad_paths_are_named_and_good_ones_still_queue(strips, monkeypatch):
    monkeypatch.setattr(settings, "image_max_per_prompt", 4)
    sid = db.create_session(title="mixed")
    out = view_image(paths=[str(strips[0]), "missing.png", "notes.txt"], _context={"session_id": sid})
    assert out.startswith("Images queued: 1 picture (") and "picture 1 of at most 4" in out
    assert "Not queued:" in out and "missing.png" in out and "notes.txt" in out
    assert _attached(_notes(sid)[0]) == [str(strips[0])]


def test_more_than_six_paths_are_refused(strips):
    sid = db.create_session(title="seven")
    out = view_image(paths=[str(p) for p in strips] + ["x.png"], _context={"session_id": sid})
    assert out.startswith("Error:") and "at most 6" in out
    assert _notes(sid) == []


def test_paths_sent_as_a_json_string_are_read(strips, monkeypatch):
    import json

    monkeypatch.setattr(settings, "image_max_per_prompt", 4)
    sid = db.create_session(title="json")
    view_image(paths=json.dumps([str(strips[0]), str(strips[1])]), _context={"session_id": sid})
    assert len(_attached(_notes(sid)[0])) == 2


def test_no_path_at_all_is_a_plain_error():
    sid = db.create_session(title="none")
    assert view_image(_context={"session_id": sid}).startswith("Error: view_image needs path")


def test_single_path_wording_is_unchanged(strips, monkeypatch):
    monkeypatch.setattr(settings, "image_max_per_prompt", 2)
    sid = db.create_session(title="single")
    out = view_image(paths=[str(strips[0])], _context={"session_id": sid})
    assert out.startswith(f"Image queued: {strips[0]}") and "picture 1 of at most 2" in out


def test_schema_offers_paths():
    from unittest.mock import MagicMock

    from core.tools.builtin import view_image as mod

    reg = MagicMock()
    mod.register(reg)
    params = reg.register.call_args.kwargs["parameters"]
    assert list(params["properties"]) == ["path", "paths"]
    assert params["properties"]["paths"]["type"] == "array"
