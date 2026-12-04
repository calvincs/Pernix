"""iPad: both side columns resize by finger, and nothing sits under the status bar.

Also pins the leftovers from the 2026-12-03 audit: the header spacers (L2),
the bigger hit areas (L5), the app's own discard dialog (L6) and the PDF
Share button (H5 fallback).
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "static"


def _read(rel: str) -> str:
    return (ROOT / rel).read_text()


def _blocks(css: str, head: str) -> list[str]:
    out, pos = [], 0
    while (start := css.find(head, pos)) != -1:
        depth = 0
        for i in range(start, len(css)):
            if css[i] == "{":
                depth += 1
            elif css[i] == "}":
                depth -= 1
                if depth == 0:
                    out.append(css[start : i + 1])
                    pos = i + 1
                    break
    return out


def _wide_touch() -> str:
    return "\n".join(_blocks(_read("css/touch.css"), "@media (min-width: 900px)"))


def test_docked_tablet_shows_both_handles_sized_for_a_finger():
    wide = _wide_touch()
    side = re.search(r"#sidebar-resizer \{([^}]*)\}", wide)
    assert side and "width: 24px" in side.group(1) and "touch-action: none" in side.group(1)
    panel = re.search(r"\.fp-resize-handle \{([^}]*)\}", wide)
    assert panel and "display: block" in panel.group(1) and "touch-action: none" in panel.group(1)
    # A visible grip, not just an invisible strip.
    assert "#sidebar-resizer::after" in wide and ".fp-resize-handle::after" in wide


def test_handles_stay_hidden_on_a_phone():
    touch = _read("css/touch.css")
    outside = touch.replace(_wide_touch(), "")
    assert re.search(r"\.fp-resize-handle \{\s*display: none;\s*\}", outside)
    assert re.search(r"#sidebar-resizer \{\s*display: none;\s*\}", _read("css/compact.css"))


def test_drags_no_longer_refuse_a_finger():
    sb = _read("js/components/sidebar.js")
    guard = sb[sb.index("handle.addEventListener('pointerdown'") :][:900]
    assert "isTouch()" not in guard and "isCompact()" in guard
    fp = _read("js/components/file-panel.js")
    init = fp[fp.index("function initResize(handle)") :][:2600]
    assert "'pointerdown'" in init and "'mousedown'" not in init
    assert "isTouch()" not in init and "setPointerCapture" in init
    assert "'pointercancel'" in init
    # No width animation mid-drag, or the width saved at the end lags.
    assert "body.fp-resizing #file-panel { transition: none; }" in _read("css/file-panel.css")


def test_explorer_can_grow_until_the_chat_has_400px():
    wide = _wide_touch()
    m = re.search(r"#file-panel\.open \{([^}]*)\}", wide)
    assert m and "calc(100% - var(--sidebar-w) - 400px)" in m.group(1)
    assert "560px)," not in m.group(1)  # the old hard cap is gone from max-width


def test_ipad_headers_clear_the_status_bar():
    wide = _wide_touch()
    assert re.search(r"#sidebar header \{\s*padding-top: calc\(var\(--sp-4\) \+ var\(--safe-top\)\);", wide)
    assert re.search(r"#file-panel \.fp-header \{\s*padding-top: calc\(var\(--sp-3\) \+ var\(--safe-top\)\);", wide)


def test_discard_question_uses_the_app_dialog():
    fp = _read("js/components/file-panel.js")
    body = fp[fp.index("function guardDirty(retry)") :][:900]
    assert "confirmDanger(" in body and "confirm(" not in body.replace("confirmDanger(", "")
    # Every caller says how to carry on after Discard.
    assert "guardDirty()" not in fp


def test_column_header_mirrors_the_row_spacers():
    fp = _read("js/components/file-panel.js")
    assert "col-h-check" in fp and "col-h-menu" in fp
    css = _read("css/file-panel.css")
    assert ".fp-col-headers:has(+ .fp-tree.selecting) .fp-col-h.col-h-check { display: inline-block; }" in css
    assert ".fp-col-headers:has(+ .fp-tree.select-mode) .fp-col-h.col-h-menu { display: none; }" in css


def test_small_targets_grow_their_hit_area_on_touch():
    touch = _read("css/touch.css")
    assert re.search(r"\.section-help::after \{\s*inset: -15px;", touch)
    m = re.search(r"\.incognito-chip::after \{([^}]*)\}", touch)
    assert m and "height: 44px" in m.group(1)


def test_pdf_viewer_offers_share_on_touch():
    pv = _read("js/components/page-viewer.js")
    i = pv.index("page-viewer-share")
    near = pv[i - 600 : i + 300]
    assert "_PDF_EXT.test" in near and "isTouch()" in near and "saver.prime()" in near
    assert "saver.save()" in near
