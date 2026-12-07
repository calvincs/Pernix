"""Secret masking: detector, write chokepoint, and the dream daily sweep.

All secrets here are synthetic and assembled at runtime so no credential-
shaped literal sits in the repository.
"""

import json
from pathlib import Path

import pytest

import config
from core.memory.secrets import MASK, find_secrets, mask_secrets
from core.memory.store import MemoryStore
from db import models as db

_SK = "sk-" + "Ab1" * 9
_GH = "ghp_" + "x1Y2" * 9
_CASES = json.loads((Path(__file__).parent / "fixtures" / "dream_cases.json").read_text())["secret_cases"]


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["text"][:30])
def test_fixture_cases(case):
    text = case["text"].replace("{SK_KEY}", _SK)
    assert bool(find_secrets(text)) == case["masked"]
    out = mask_secrets(text)
    assert (MASK in out) == case["masked"]
    if not case["masked"]:
        assert out == text


def test_detector_formats():
    dashes = "-" * 5
    key_block = f"{dashes}BEGIN OPENSSH PRIVATE KEY{dashes}\nabc\ndef\n{dashes}END OPENSSH PRIVATE KEY{dashes}"
    for text in (
        f"use {_GH} for the bot",
        "AKIA" + "ABCDEFGHIJKLMNOP",
        f"header: Bearer {'z9' * 15}",
        "api_key: 'q8Hn2LxP0vWm'",
        "db url postgres://svc:pa55word9@db.example.test:5432/app",
        f"before\n{key_block}\nafter",
    ):
        assert find_secrets(text), text
        assert MASK in mask_secrets(text)
    assert "abc" not in mask_secrets(key_block)


def test_low_false_positives():
    for text in (
        "The password policy needs twelve characters and a symbol.",
        "token: required for the upload step",
        "Set password=$DB_PASSWORD in the env file.",
        "Visit https://example.test/path@section for docs.",
        "The token budget is 4096 and the key point is brevity.",
        "port: 8080, secret: none",
    ):
        assert find_secrets(text) == [], text


def test_masking_is_idempotent():
    once = mask_secrets(f"password=Zx9!longvalue and {_SK}")
    assert mask_secrets(once) == once
    assert "Zx9" not in once and _SK not in once


def test_a_credential_is_masked_on_write(tmp_path):
    store = MemoryStore(str(tmp_path / "memories"))
    store.add_entry(f"The sandbox account uses password=Qw3rty!Zx and key {_SK}.", file_name="demo.creds")
    raw = store.read_file("demo.creds")
    assert "Qw3rty" not in raw and _SK not in raw and MASK in raw
    hits = store.search("sandbox account", mode="bm25", _track_hits=False)
    assert hits and "Qw3rty" not in hits[0].entry.content


def test_daily_sweep_masks_memory_and_reports_the_rest(tmp_path, monkeypatch):
    from core.dream import secret_sweep

    store = MemoryStore(str(tmp_path / "memories"))
    store.add_entry("A plain note about the demo service.", file_name="demo.old")
    # Simulate an entry stored before the chokepoint existed.
    path = Path(store._dir) / "demo.old.md"
    path.write_text(path.read_text().replace("plain note", f"plain note token={_SK}"))
    store._reindex_commit("demo.old", path.read_text())

    ws = tmp_path / "ws"
    (ws / "proj").mkdir(parents=True)
    (ws / "proj" / "notes.txt").write_text("deploy with password=Hj7!kLm2pq\n")
    (ws / "proj" / "clean.txt").write_text("nothing here\n")
    monkeypatch.setattr(config.settings, "workspace_dir", str(ws))
    sid = db.create_session(title="demo")
    db.add_message(sid, "user", f"here is my key {_GH}")

    out = secret_sweep.run_daily(store)
    assert out == {"memory_masked": 1, "workspace": 1, "sessions": 1}
    assert _SK not in path.read_text()
    assert (ws / "proj" / "notes.txt").read_text().startswith("deploy with password=Hj7"), "workspace never rewritten"
    rows = db.list_notifications("bell", None, None, 50)
    note = [n for n in rows if n["category"] == "dream.secrets_found"][0]
    assert "proj/notes.txt" in note["body"] and sid in note["body"]
    assert "Hj7" not in note["body"] and _GH not in note["body"]

    # Incremental: nothing new, nothing reported.
    assert secret_sweep.run_daily(store) == {"memory_masked": 0, "workspace": 0, "sessions": 0}
