"""The web client's side of incognito sessions (2026-11-30).

An incognito chat leaves nothing behind once deleted. The browser must not
keep traces of it either, must say plainly what is private and what is not,
and must hear the server's leak notices. These checks read the shipped files.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "static"


def _read(rel: str) -> str:
    return (STATIC / rel).read_text(encoding="utf-8")


def _fn(src: str, signature: str) -> str:
    """One function's source, by brace matching from its signature."""
    i = src.index(signature)
    depth = 0
    # The body opens at the first ") {" — a default like `{ anchor = null }`
    # in the parameter list is not the body.
    for k in range(src.index(") {", i) + 2, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[i : k + 1]
    raise AssertionError(f"unbalanced braces after {signature}")


def _luminance(hex_colour: str) -> float:
    h = hex_colour.lstrip("#")
    chans = [int(h[i : i + 2], 16) / 255 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in chans]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast(a: str, b: str) -> float:
    la, lb = _luminance(a), _luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def test_the_leak_notice_event_is_subscribed_and_rendered():
    assert "'incognito.egress'" in _read("js/sse.js")
    app = _read("js/app.js")
    branch = app[app.index("type === 'incognito.egress'") :][:900]
    assert "appendMessage('system', event.message)" in branch
    assert "countNotice(" in branch


def test_the_colour_is_in_all_three_theme_blocks_and_readable():
    css = _read("css/tokens.css")
    values = re.findall(r"--incognito:\s*(#[0-9a-fA-F]{6});", css)
    assert len(values) == 3, values
    dark, light_media, light_attr = values
    assert light_media == light_attr
    bgs = re.findall(r"--bg:\s*(#[0-9a-fA-F]{6});", css)
    assert _contrast(dark, bgs[0]) >= 4.5
    assert _contrast(light_media, bgs[1]) >= 4.5
    assert "--incognito-subtle: color-mix(" in css


def test_the_start_button_matches_the_icon_set():
    html = _read("index.html")
    assert 'id="new-incognito-btn"' in html
    assert 'aria-label="New incognito session — nothing is kept after you delete it"' in html
    icons = _read("js/icons.js")
    block = icons[icons.index("    incognito: [") :]
    block = block[: block.index("],")]
    for d in re.findall(r"'([^']+)'", block):
        assert f'<path d="{d}"/>' in html, d


def test_no_draft_or_prompt_history_is_written_for_an_incognito_chat():
    app = _read("js/app.js")
    assert "if (isIncognito(state.sid)) return;" in _fn(app, "function _pushPromptHistory(")
    save = _fn(app, "function _saveDraft(")
    assert "_memoryDrafts" in save and save.index("if (inMemory)") < save.index("localStorage.setItem")
    assert "isIncognito(sid)" in _fn(app, "function _saveDraftFor(")


def test_a_delete_clears_what_the_browser_kept():
    app = _read("js/app.js")
    delete = _fn(app, "async function deleteSession(")
    for call in ("_forgetDraft(sid)", "forgetSession(sid)", "forgetIncognito(sid)"):
        assert call in delete


def test_visit_stamps_and_explorer_paths_stay_out_of_storage():
    sidebar = _read("js/components/sidebar.js")
    assert "isIncognito(id)" in _fn(sidebar, "function _flushVisited(")
    panel = _read("js/components/file-panel.js")
    save = _fn(panel, "function saveState(")
    assert "_scopeSid ? (_ordinaryWs?.path" in save
    assert "_scopeSid ? (_ordinaryWs?.expanded" in save


def test_an_incognito_row_offers_no_pin_or_archive_and_deletes_at_once():
    sidebar = _read("js/components/sidebar.js")
    sheet = _fn(sidebar, "async function _openSessionSheet(")
    assert "if (!incognito) items.push({ id: 'pin'" in sheet
    assert "if (!incognito) {" in sheet
    actions = _fn(sidebar, "function _sessionActions(")
    assert "Deletes the transcript and every file this chat made. This cannot be undone." in actions
    assert "_deleteNow(session.id, titleText)" in actions


def test_the_new_module_is_in_the_offline_shell():
    assert "'/static/js/incognito.js'" in _read("sw.js")
