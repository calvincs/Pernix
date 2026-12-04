"""Fixes from the 2026-12-03 phone/tablet audit that live in CSS or in wiring.

Each test pins one fix so a later edit cannot quietly undo it.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "static"


def _css(name: str) -> str:
    return (ROOT / "css" / name).read_text()


def _block(css: str, head: str) -> str:
    start = css.index(head)
    depth = 0
    for i in range(start, len(css)):
        if css[i] == "{":
            depth += 1
        elif css[i] == "}":
            depth -= 1
            if depth == 0:
                return css[start : i + 1]
    raise AssertionError(head)


def test_dialogs_sit_in_the_visible_viewport_above_the_keyboard():
    touch = _css("touch.css")
    rule = touch[touch.index("2026-12-03 phone/tablet audit") :]
    m = re.search(r"\.modal-overlay \{([^}]*)\}", rule)
    assert m and "var(--vvh" in m.group(1) and "var(--vv-top" in m.group(1)


def test_landscape_phone_scrolls_the_whole_explorer_tab():
    land = _block(_css("touch.css"), "@media (orientation: landscape) and (max-height: 500px)")
    assert ".fp-tab-content.active { overflow-y: auto; }" in land
    assert ".fp-tree { flex: none; overflow: visible; }" in land
    assert "#sidebar-legend" in land and "nowrap" in land
    assert "width: 280px !important" in land


def test_the_hover_checkbox_is_off_on_an_ipad():
    fp = _css("file-panel.css")
    assert (
        "html:not([data-touch-ui]) body:not([data-touch]) .fp-tree:not(.selecting) .fp-tree-item:hover > .fp-check"
        in fp
    )


def test_phone_toolbar_wraps_and_columns_give_the_name_room():
    compact = _css("compact.css")
    assert re.search(r"\.fp-toolbar \{\s*flex-wrap: wrap;", compact)
    assert ".fp-col-headers .fp-col-h.col-h-count { display: none; }" in compact
    assert ".fp-col-headers .fp-col-h.col-h-date { display: none; }" in compact


def test_lightbox_uses_the_dynamic_viewport():
    assert "max-height: 94dvh;" in _css("modals.css")


def test_page_viewer_has_no_white_band_at_the_home_indicator():
    modals = _css("modals.css")
    frame = _block(modals, ".page-viewer-frame {")
    assert "safe-area-inset-bottom" not in frame
    assert ".page-viewer-card { padding-bottom: env(safe-area-inset-bottom" in modals


def test_zip_and_export_use_the_share_sheet_on_phones():
    fp = (ROOT / "js/components/file-panel.js").read_text()
    assert "if (prefersShareSheet()) await saveFromUrl(res.url, res.name);" in fp
    app = (ROOT / "js/app.js").read_text()
    assert "await offerSave(new File([blob]" in app
    assert "setTimeout(() => URL.revokeObjectURL(url), 60000);" in app


def test_a_long_hold_does_not_undo_its_own_selection():
    fp = (ROOT / "js/components/file-panel.js").read_text()
    press = fp[fp.index("function _attachLongPress") : fp.index("function _attachMarquee")]
    assert "setTimeout(() => { _wsSuppressClick = false; }, 800)" not in press
    assert "item.addEventListener('touchend', lift" in press


def test_opening_the_drawer_on_touch_does_not_raise_the_keyboard():
    mobile = (ROOT / "js/mobile.js").read_text()
    assert "if (isTouch()) {" in mobile and "sidebar.focus({ preventScroll: true })" in mobile
