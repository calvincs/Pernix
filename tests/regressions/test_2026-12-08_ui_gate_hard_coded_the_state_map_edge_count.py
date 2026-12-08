"""The UI gate pinned the State map's edge count as a typed number.

`tools/ui-gate/check.py` asserted that the map drew exactly 39 edges, with a
comment naming the commits that had added edges so far. The map draws every
distinct (from, to) pair of `sessions.state_v2.TRANSITIONS`, so each new edge
in the backend failed the gate until someone found and bumped the number (the
README had already drifted to 31).

The gate now imports the table and counts the pairs itself. This test pins
that: the count is derived, not typed, and it matches the table.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CHECK = REPO_ROOT / "tools" / "ui-gate" / "check.py"


def _distinct_pairs() -> int:
    from sessions.state_v2 import TRANSITIONS

    return len({(src.value, dst.value) for (src, _event), dst in TRANSITIONS.items()})


def test_the_gate_counts_edges_from_the_backend_table():
    src = CHECK.read_text()
    tree = ast.parse(src)
    imports = [n for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module == "sessions.state_v2"]
    assert imports and any(a.name == "TRANSITIONS" for a in imports[0].names)
    assert "MAP_EDGE_COUNT = len(" in src
    assert 'len(m["edges"]) != MAP_EDGE_COUNT' in src


def test_no_typed_edge_count_is_left():
    src = CHECK.read_text()
    assert not re.search(r'len\(m\["edges"\]\)\s*!=\s*\d', src)
    assert "the table has 39" not in src


def test_the_derived_count_matches_the_table():
    # The same expression the gate evaluates, run against the live table.
    line = next(ln for ln in CHECK.read_text().splitlines() if ln.startswith("MAP_EDGE_COUNT = "))
    from sessions.state_v2 import TRANSITIONS

    value = eval(line.split("=", 1)[1], {"TRANSITIONS": TRANSITIONS, "len": len})  # noqa: S307
    assert value == _distinct_pairs()
    assert value > 7  # the seeded arc's seven used edges are a subset
