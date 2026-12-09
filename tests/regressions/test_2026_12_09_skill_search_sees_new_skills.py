"""A skill added, edited or removed on disk shows up in skill search with
no restart and no Skills-tab visit (search used to read a stale index)."""

import os

from core.skills.registry import SkillRegistry


def _write(root, name, desc):
    d = root / name
    d.mkdir(exist_ok=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {desc}\n---\n\nBody.\n")
    return d / "SKILL.md"


def test_search_finds_a_skill_added_after_the_scan(tmp_path):
    _write(tmp_path, "alpha-tool", "Convert spreadsheets to charts")
    reg = SkillRegistry()
    reg.scan(tmp_path)
    assert not [r for r in reg.discover("zebra stripes") if r.name == "zebra-painter"]
    _write(tmp_path, "zebra-painter", "Paint zebra stripes on images")
    assert any(r.name == "zebra-painter" for r in reg.discover("zebra stripes"))


def test_search_sees_an_in_place_edit_and_a_removal(tmp_path):
    md = _write(tmp_path, "alpha-tool", "Convert spreadsheets to charts")
    reg = SkillRegistry()
    reg.scan(tmp_path)
    md.write_text("---\nname: alpha-tool\ndescription: Transcribe whale songs\n---\n\nBody.\n")
    st = md.stat()
    os.utime(md, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    assert any(r.name == "alpha-tool" for r in reg.discover("whale songs"))
    for f in md.parent.iterdir():
        f.unlink()
    md.parent.rmdir()
    assert not any(r.name == "alpha-tool" for r in reg.discover("whale songs"))


def test_no_rescan_when_nothing_changed(tmp_path, monkeypatch):
    _write(tmp_path, "alpha-tool", "Convert spreadsheets to charts")
    reg = SkillRegistry()
    reg.scan(tmp_path)
    calls = []
    monkeypatch.setattr(reg, "scan", lambda *a, **k: calls.append(1))
    reg.discover("spreadsheets")
    reg.discover("charts")
    assert calls == []
