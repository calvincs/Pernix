"""Regression — 2026-12-07, stale clients requested removed scripts.

canary.js, trust.js and tab-kit.js were deleted with the features they
served. Clients still on the old build kept asking for them: the old
service worker serves the old file-panel.js cache-first and revalidates
its static imports, and the server rightly answers 404. The worker now
treats a 404 for a file it cached as proof of a newer deploy (drops the
entry, asks for an update once per worker lifetime), and the page checks
for an update on focus and on reconnect. The tree tests below keep a
removed file from being listed or imported again.
"""

from __future__ import annotations

import re
from pathlib import Path

from httpx import ASGITransport, AsyncClient

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "static"
REMOVED = ("canary.js", "trust.js", "tab-kit.js")


def _sw() -> str:
    return (STATIC / "sw.js").read_text()


def test_every_shell_asset_exists():
    block = re.search(r"const SHELL_ASSETS = \[(.*?)\];", _sw(), re.S).group(1)
    urls = re.findall(r"'(/static/[^']+)'", block)
    assert urls
    missing = [u for u in urls if not (ROOT / u.lstrip("/")).is_file()]
    assert missing == []


_IMPORT = re.compile(r"""(?:\bfrom\s*|\bimport\s*\(\s*|^\s*import\s+)['"]([^'"]+)['"]""", re.M)


def test_every_relative_import_resolves():
    broken = []
    for js in (STATIC / "js").rglob("*.js"):
        for spec in _IMPORT.findall(js.read_text()):
            if spec.startswith((".", "/static/")):
                target = (ROOT / spec.lstrip("/")) if spec.startswith("/") else (js.parent / spec)
                if not target.resolve().is_file():
                    broken.append(f"{js.relative_to(ROOT)} -> {spec}")
    assert broken == []


def test_no_file_names_a_removed_script():
    hits = [
        str(p.relative_to(ROOT))
        for p in STATIC.rglob("*")
        if p.is_file()
        and p.suffix in (".js", ".html", ".css", ".json")
        and any(r in p.read_text(errors="ignore") for r in REMOVED)
    ]
    assert hits == []


async def test_a_removed_script_is_a_404():
    from api.app import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.get("/static/js/components/modals/tab-kit.js")
    assert resp.status_code == 404


def test_the_worker_drops_a_404_entry_and_updates_once():
    sw = _sw()
    assert "resp.status === 404" in sw
    assert "cache.delete(event.request)" in sw
    assert "updateRequested" in sw and "self.registration.update()" in sw


def test_the_page_checks_for_updates_on_focus_and_online():
    pwa = (STATIC / "js" / "pwa.js").read_text()
    assert "addEventListener('online'" in pwa
    assert "addEventListener('focus'" in pwa
