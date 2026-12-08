"""Pernix — remove files that removed features left on disk.

Migrations clean the database. This is the same step for the data folder:
it runs once at every start, after the migrations, and deletes the folders
and files whose only reader or writer was a feature that no longer exists.
A pull or an image rebuild removes the tracked copies; anything the running
system created there, and everything on an install that upgrades by copying
files, stays behind without this.

What it removes, and nothing else:

  <data>/canaries/                  the canary suite's task folder
  <workspace>/.canary-serve/        its per-run file server folder
  <data>/eval/grader/               the grader hold-out fixtures
                                    (<data>/eval/ too, when that leaves it empty)
  <workspace>/dreams/DREAM-*.md     the periodic dream reports
                                    (the folder too, when that leaves it empty)
  <data>/adaptive/                  the retired adaptive layer's rendered
                                    rule file and its retirement export

Every path is fixed under the data folder or the workspace. A symlink at
one of them is unlinked, never followed. The step is idempotent, logs each
thing it removed, and never raises: a leftover folder is not a reason to
refuse to start.
"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

logger = logging.getLogger("pernix.upgrade_cleanup")

_DREAM_REPORT_GLOB = "DREAM-*.md"


def _remove_tree(path: Path, what: str, removed: list[str]) -> None:
    """Delete one leftover folder (or the symlink standing in its place)."""
    try:
        if path.is_symlink():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()
        else:
            return
    except OSError as e:
        logger.warning("Upgrade cleanup: could not remove %s (%s): %s", path, what, e)
        return
    removed.append(str(path))
    logger.info("Upgrade cleanup: removed %s (%s)", path, what)


def _remove_dir_if_empty(path: Path, what: str, removed: list[str]) -> None:
    try:
        if path.is_symlink() or not path.is_dir() or any(path.iterdir()):
            return
        path.rmdir()
    except OSError as e:
        logger.warning("Upgrade cleanup: could not remove %s (%s): %s", path, what, e)
        return
    removed.append(str(path))
    logger.info("Upgrade cleanup: removed %s (%s)", path, what)


def _remove_dream_reports(folder: Path, removed: list[str]) -> None:
    """Delete the report files the removed dream report wrote. Other files
    in the folder are the user's and stay, and then so does the folder."""
    if folder.is_symlink() or not folder.is_dir():
        return
    count = 0
    for report in sorted(folder.glob(_DREAM_REPORT_GLOB)):
        try:
            if report.is_symlink() or report.is_file():
                report.unlink()
                count += 1
        except OSError as e:
            logger.warning("Upgrade cleanup: could not remove %s (dream report): %s", report, e)
    if count:
        removed.append(f"{folder}/{_DREAM_REPORT_GLOB} ({count})")
        logger.info("Upgrade cleanup: removed %d dream report(s) from %s", count, folder)
    _remove_dir_if_empty(folder, "dream report folder", removed)


def remove_leftovers(data_root: Path | str | None = None, workspace: Path | str | None = None) -> list[str]:
    """Delete what removed features left on disk. Returns what was removed.

    Safe to call at every start: when nothing is left it does nothing and
    logs nothing.
    """
    removed: list[str] = []
    try:
        import config

        # The folder settings.json lives in: `data/` on an install, the
        # test's own folder under the test fixtures.
        data = Path(data_root) if data_root is not None else Path(config.SETTINGS_PATH).parent
        work = Path(workspace) if workspace is not None else Path(config.settings.workspace_dir)

        _remove_tree(data / "canaries", "canary suite tasks", removed)
        _remove_tree(work / ".canary-serve", "canary run file server", removed)
        _remove_tree(data / "eval" / "grader", "grader hold-out fixtures", removed)
        _remove_dir_if_empty(data / "eval", "empty eval folder", removed)
        _remove_dream_reports(work / "dreams", removed)
        _remove_tree(data / "adaptive", "retired adaptive layer files", removed)
    except Exception as e:
        logger.warning("Upgrade cleanup failed: %s", e)
    return removed
