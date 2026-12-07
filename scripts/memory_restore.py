#!/usr/bin/env python3
"""Restore memory entries that were archived (for example by dream as the
losing side of a validated contradiction).

Usage:
    python scripts/memory_restore.py <file>@<epoch> [<file>@<epoch> ...]

The entry's archived tag is removed and the file's search index rebuilt; its
embedding is rebuilt by the next embedding sweep.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def main(argv: list[str]) -> int:
    from core.memory.store import get_memory_store
    from core.memory.sweeps import unarchive_entries

    if not argv or any("@" not in a for a in argv):
        print(__doc__)
        return 2
    store = get_memory_store()
    if store is None:
        print("memory store unavailable")
        return 1
    status = 0
    for arg in argv:
        file_name, _, epoch = arg.rpartition("@")
        try:
            restored = unarchive_entries(store, file_name, {int(epoch)})
        except (ValueError, OSError) as e:
            print(f"{arg}: {e}")
            status = 1
            continue
        print(f"{arg}: {'restored' if restored else 'not archived (nothing to do)'}")
    return status


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
