"""Pernix — Background job manager: job_start / job_status / job_tail / job_kill.

Born from the ARC-3 campaign post-mortems: heavy searches (1-2M state BFS,
CP-SAT solves, big builds) need minutes of wall clock, but a blocking bash
call burns a tool round per wait and dies at its timeout with the work lost.
Agents hand-rolled nohup+pkill cycles and their own reflects condemned it
("burned tool rounds without converging", "ran unbounded and produced no
output"). These tools make that shape first-class:

- job_start launches the command DETACHED (setsid; survives turn end and
  cancellation) with output streaming to a log file the whole toolchain can
  read, an optional wall-clock cap enforced by coreutils `timeout`, and the same
  RLIMIT_AS/RLIMIT_FSIZE caps as bash.
- job_status / job_tail are cheap polls: state, elapsed, CPU, RSS, and paged
  output. Their results carry a timestamp line so identical-looking polls
  never collapse into the cross-round dedup cache.
- job_kill terminates the job's containment unit.

A job is admitted by the same policy as a foreground bash call
(`check_shell_command`): same shell, same environment, a much longer leash,
so the same command rules — otherwise job_start is the way around bash.

Containment: the leader is launched with start_new_session, so it opens a
SESSION of its own and everything the job spawns inherits it. That session is
the job's containment unit, and it is what job_kill targets. The leader's own
process GROUP is not: `timeout` calls setpgid on itself, so the workload runs
in timeout's group, not the leader's, and killing the leader's group killed
the bookkeeping while the work ran on. Only a descendant that calls setsid
itself leaves the unit, and that case is reported as unresolved rather than
claimed as killed.

Durability: rows live in the sessions DB. The exit code is written by the
wrapper shell to a sidecar file, so completion is detectable even after a
server restart (when the Popen handle is long gone), and the containment
identity is written beside it so a kill after a restart still knows what it
may signal. A job is 'lost' only when its containment unit is empty and no
exit code was recorded.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import shutil
import signal
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from config import settings

logger = logging.getLogger("pernix.tools.jobs")

# Wall-clock limits. A job runs to done unless the caller asks for a limit:
# 0 means no `timeout` wrapper at all. A requested limit is clamped to
# JOBS_MAX_TIMEOUT_S. job_status waits at most JOBS_STATUS_MAX_WAIT_S per call.
# Read through the module at call time so tests can patch them.
JOBS_DEFAULT_TIMEOUT_S = 0
JOBS_MAX_TIMEOUT_S = 7 * 86400
JOBS_STATUS_MAX_WAIT_S = 600

_LOG_READ_CAP = 50_000  # chars per job_tail call, mirroring bash output cap
_STATUS_TAIL_LINES = 5
_KILL_GRACE_S = 2.0
_KILL_HARD_GRACE_S = 1.0
_CONTAINMENT_FILE = "containment"
# Written beside exit_code once the agent has been told the job ended — by the
# round-start notice or by a job_status/job_tail that showed the final state.
_NOTIFIED_FILE = "notified"
# Final-state jobs older than this get the marker silently instead of a notice:
# jobs that ended before the notice existed, or long before the session's
# next round, are history, not news.
_NOTICE_MAX_AGE_S = 24 * 3600
_NOTICE_TAIL_LINES = 3
# How often job_status(wait_s=...) re-checks the job, the turn and the inbox.
_WAIT_POLL_S = 2.0
# How long a deleted session's job rows stay as a record of how each ended.
JOB_TOMBSTONE_TTL_S = 24 * 3600


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _jobs_root(root: Path | None = None) -> Path:
    """Where job bookkeeping lives: under the CONTAINMENT root, never under the
    job's cwd. Logs and exit sidecars are harness state shared by every session
    in the workspace — only the working directory follows a space."""
    if root is None:
        from core.tools.paths import workspace

        root = workspace()
    jobs = root / ".jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    return jobs


def _rlimits():
    """(RLIMIT_AS, RLIMIT_FSIZE) from settings — one knob governs bash,
    kernel children, and jobs alike."""
    as_limit = int(getattr(settings, "shell_address_space_limit_bytes", 0) or 0)
    fsize = int(getattr(settings, "shell_fsize_limit_bytes", 0) or 0)
    return as_limit, fsize


def _preexec():
    """Child setup: rlimits + nice. setsid comes from start_new_session."""
    import resource

    as_limit, fsize = _rlimits()
    try:
        if as_limit > 0:
            resource.setrlimit(resource.RLIMIT_AS, (as_limit, as_limit))
    except (ValueError, OSError):
        pass  # macOS rejects RLIMIT_AS in a forked child
    try:
        if fsize > 0:
            resource.setrlimit(resource.RLIMIT_FSIZE, (fsize, fsize))
    except (ValueError, OSError):
        pass
    try:
        os.nice(10)
    except OSError:
        pass


def _pid_alive(pid: int) -> bool:
    """True for a live, non-zombie pid. A job killed externally becomes a
    zombie child of THIS server process (we spawned it and nothing waits on
    it), and os.kill(pid, 0) succeeds on zombies — so without the state
    check a dead job would read 'running' forever. Zombies are reaped
    opportunistically here."""
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        state = open(f"/proc/{pid}/stat").read().split()[2]
    except (OSError, IndexError):
        return True  # alive but unreadable — assume running
    if state == "Z":
        try:
            os.waitpid(pid, os.WNOHANG)  # reap if it is our child
        except ChildProcessError:
            pass
        return False
    return True


def _proc_ident(pid: int) -> dict | None:
    """Identity fields from /proc/<pid>/stat, or None when the pid is gone.

    `start` is field 22, the process's start time in clock ticks since boot.
    A pid on its own is not an identity — the kernel hands the number out
    again — but (pid, start) is, which is what lets a kill refuse to signal a
    stranger. comm can contain spaces and parens, so the split is on the last
    ')' rather than on whitespace.
    """
    if not pid:
        return None
    try:
        raw = open(f"/proc/{pid}/stat").read()
        fields = raw.rsplit(")", 1)[1].split()
        return {
            "state": fields[0],
            "ppid": int(fields[1]),
            "pgid": int(fields[2]),
            "sid": int(fields[3]),
            "start": int(fields[19]),
        }
    except (OSError, IndexError, ValueError):
        return None


def _record_containment(job_dir: Path, leader_pid: int) -> dict:
    """Write the job's containment identity beside its log, at launch.

    Durable on purpose: the kill can come from a different server process
    than the launch, and by then the Popen handle is long gone. The session
    id is knowable immediately (start_new_session makes the leader its own
    session leader, so sid == pid), while the process group that ends up
    holding the workload is not — `timeout` re-groups itself microseconds
    after Popen returns, and job_start promises to return instantly rather
    than wait for it. The group is therefore derived from this identity at
    kill time, when it can be read instead of guessed.
    """
    ident = _proc_ident(leader_pid)
    rec = {
        "leader_pid": leader_pid,
        "sid": leader_pid,
        "leader_start": ident["start"] if ident else None,
    }
    try:
        (job_dir / _CONTAINMENT_FILE).write_text(json.dumps(rec))
    except OSError:
        pass
    return rec


def _read_containment(job: dict) -> dict:
    """The job's recorded containment identity, or one rebuilt from the row.

    Jobs launched before the record existed still resolve: they were started
    with start_new_session too, so their leader pid is their session id. Only
    the recycle guard is weaker, because no start time was captured.
    """
    try:
        rec = json.loads((Path(job["log_path"]).parent / _CONTAINMENT_FILE).read_text())
        if isinstance(rec, dict) and rec.get("leader_pid"):
            rec.setdefault("sid", rec["leader_pid"])
            rec.setdefault("leader_start", None)
            return rec
    except (OSError, ValueError, KeyError, TypeError):
        pass
    pid = int(job.get("pid") or 0)
    return {"leader_pid": pid, "sid": pid, "leader_start": None}


def _identity_ok(rec: dict) -> bool:
    """False when the recorded pid now belongs to somebody else.

    A leader that is simply gone does not fail this: while any member of the
    session is alive the kernel keeps the number reserved as that session's
    id, so nobody else can be holding it. What fails is a live process on
    that pid with the wrong start time, or in a different session — that is
    the number having been handed on, and signalling it would hit a stranger.
    """
    if not rec.get("sid"):
        return False
    ident = _proc_ident(rec["leader_pid"])
    if ident is None:
        return True
    if ident["sid"] != rec["sid"]:
        return False
    return rec.get("leader_start") is None or ident["start"] == rec["leader_start"]


def _live_members(rec: dict | None) -> list[tuple[int, dict]]:
    """Live processes in the job's containment unit — its session.

    Everything a job spawns inherits that session: `timeout`'s own group, the
    inner shell, grandchildren, and orphans that outlived the leader and were
    reparented to init. Zombies are not live, and a process that started
    before the leader cannot be ours.
    """
    if not rec or not _identity_ok(rec):
        return []
    sid = rec["sid"]
    floor = rec.get("leader_start")
    try:
        entries = os.listdir("/proc")
    except OSError:
        # No procfs (non-Linux dev boxes): fall back to the leader's own
        # group, which is all a kill could reach before this record existed.
        if _pid_alive(rec["leader_pid"]):
            return [(rec["leader_pid"], {"pgid": rec["leader_pid"], "sid": sid, "state": "R", "start": 0})]
        return []
    members = []
    for entry in entries:
        if not entry.isdigit():
            continue
        ident = _proc_ident(int(entry))
        if ident is None or ident["sid"] != sid or ident["state"] == "Z":
            continue
        if floor is not None and ident["start"] < floor:
            continue
        members.append((int(entry), ident))
    return sorted(members, key=lambda m: m[0])


def _terminate_containment(rec: dict) -> tuple[int, list[int]]:
    """SIGTERM the group(s) holding the workload, escalate to SIGKILL on
    whatever is left, and report anything still standing.

    Escalation waits on the containment unit being empty, not on the leader
    being gone — the same rule foreground `_kill_process_tree` applies to its
    group, which is the check this file was missing. Returns
    (processes_signalled, leftover_pids).
    """
    members = _live_members(rec)
    if not members:
        return 0, []
    leader = rec["leader_pid"]
    groups = {ident["pgid"] for _, ident in members}
    # The wrapper shell sits alone in the leader's group; the workload sits in
    # the group `timeout` made for itself. Spare the leader on the first pass
    # so it outlives its child and still runs `echo $? > exit_code` — that is
    # the only way a killed job keeps an exit code. If the workload turned out
    # to share the leader's group there is nothing to spare.
    workload = groups - {leader} or groups
    for pgid in sorted(workload):
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    deadline = time.time() + _KILL_GRACE_S
    while time.time() < deadline and _live_members(rec):
        time.sleep(0.05)
    left = _live_members(rec)
    if left:
        for pgid in sorted({ident["pgid"] for _, ident in left}):
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        deadline = time.time() + _KILL_HARD_GRACE_S
        while time.time() < deadline and _live_members(rec):
            time.sleep(0.05)
    _pid_alive(leader)  # reap the wrapper if it is our zombie
    return len(members), [pid for pid, _ in _live_members(rec)]


def _unresolved_note(leftovers: list[int]) -> str:
    pids = ", ".join(str(p) for p in leftovers[:8])
    more = "" if len(leftovers) <= 8 else f" (+{len(leftovers) - 8} more)"
    return (
        f"\nCLEANUP UNRESOLVED: {len(leftovers)} process(es) outlived SIGKILL: "
        f"pid(s) {pids}{more}. They are no longer tracked — check them with ps "
        f"before reusing a port, file or lock this job held."
    )


def _exit_sidecar(job: dict) -> int | None:
    """The exit code the wrapper recorded, or None if it never got that far."""
    try:
        return int((Path(job["log_path"]).parent / "exit_code").read_text().strip())
    except (OSError, ValueError, KeyError):
        return None


def _proc_stats(pid: int) -> tuple[str, str]:
    """(rss_human, cpu_human) for a live pid; empty strings when unreadable."""
    rss = cpu = ""
    try:
        for line in open(f"/proc/{pid}/status"):
            if line.startswith("VmRSS:"):
                kb = int(line.split()[1])
                rss = f"{kb / 1024:.0f}MB" if kb < 1024 * 1024 else f"{kb / 1024 / 1024:.1f}GB"
                break
    except OSError:
        pass
    try:
        parts = open(f"/proc/{pid}/stat").read().split()
        ticks = int(parts[13]) + int(parts[14])
        cpu = f"{ticks / os.sysconf('SC_CLK_TCK'):.0f}s cpu"
    except (OSError, ValueError, IndexError):
        pass
    return rss, cpu


def _refresh(job: dict) -> dict:
    """Reconcile a DB row against reality (exit file, pid). Returns the
    up-to-date row, persisting any state change."""
    from db import models as db

    if job["state"] != "running":
        return job
    exit_file = Path(job["log_path"]).parent / "exit_code"
    if exit_file.exists():
        try:
            raw = exit_file.read_text().strip()
            if not raw:
                return job  # A legacy wrapper may still be publishing its status.
            code = int(raw)
        except ValueError:
            code = 1
        # 124 is the `timeout` wrapper's code only for a job that has one. A
        # job with no limit that exits 124 did so on its own: a failure.
        timed_out = code == 124 and int(job.get("deadline_s") or 0) > 0
        state = "timeout" if timed_out else ("done" if code == 0 else "failed")
        finished_at = None
        try:
            stamp = (exit_file.parent / "finished_at").read_text().strip()
            parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                finished_at = parsed.isoformat()
        except (OSError, ValueError):
            pass  # Legacy sidecars have no trustworthy completion timestamp.
        db.update_job(job["id"], expected_state="running", state=state, exit_code=code, finished_at=finished_at)
        job = db.get_job(job["id"]) or job
        return job
    if not _pid_alive(job["pid"]):
        # The wrapper is gone, which is not the same as the job being gone: a
        # command that backgrounds its work outlives its own shell, and those
        # descendants stay in the job's session. Only an empty containment
        # unit with no exit code is genuinely lost — killed externally, or
        # lost to a server restart racing the wrapper's last write.
        if _live_members(_read_containment(job)):
            return job
        db.update_job(job["id"], expected_state="running", state="lost", finished_at=None)
        job = db.get_job(job["id"]) or job
    return job


def _notified_path(job: dict) -> Path | None:
    try:
        return Path(job["log_path"]).parent / _NOTIFIED_FILE
    except (KeyError, TypeError):
        return None


def _is_notified(job: dict) -> bool:
    # A job whose folder went with its deleted session has nobody to tell.
    path = _notified_path(job)
    return path is None or path.exists() or not path.parent.exists()


def _mark_notified(job: dict) -> None:
    """Record that the agent has seen this job's final state. Only for final
    states: a running job has nothing to announce yet."""
    if job.get("state") == "running":
        return
    path = _notified_path(job)
    if path is None or path.exists():
        return
    try:
        path.write_text(_now_iso())
    except OSError:
        pass


def _ended_long_ago(job: dict) -> bool:
    stamp = job.get("finished_at") or job.get("created_at") or ""
    try:
        when = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - when).total_seconds() > _NOTICE_MAX_AGE_S


def take_finished_unnotified(session_id: str) -> list[dict]:
    """Jobs of this session that ended since the agent last heard about them.

    Refreshes the session's running jobs first, so a job whose exit code just
    landed counts. Each job returned is marked (a `notified` file beside its
    exit_code), so it is returned once: the caller turns the list into one
    notice. Oldest first. Keys: id, name, command, state, exit_code,
    started_at, finished_at, elapsed, log_path, last_lines. One indexed query
    when the session has no jobs. Never raises.
    """
    if not session_id or not getattr(settings, "jobs_finish_notice", True):
        return []
    from db import models as db

    try:
        jobs = db.list_jobs(session_id=session_id, limit=50)
    except Exception as e:
        logger.warning("job notice lookup failed: %s", type(e).__name__)
        return []
    out: list[dict] = []
    for job in reversed(jobs):
        try:
            job = _refresh(job)
            if job["state"] == "running" or _is_notified(job):
                continue
            _mark_notified(job)
            if _ended_long_ago(job):
                continue
            out.append(
                {
                    "id": job["id"],
                    "name": job.get("name") or "",
                    "command": (job.get("command") or "")[:200],
                    "state": job["state"],
                    "exit_code": job.get("exit_code"),
                    "started_at": job.get("created_at"),
                    "finished_at": job.get("finished_at"),
                    "elapsed": _elapsed(job),
                    "log_path": job.get("log_path") or "",
                    "last_lines": _tail_lines(job.get("log_path") or "", _NOTICE_TAIL_LINES),
                }
            )
        except Exception as e:
            logger.warning("job notice check failed for %s: %s", job.get("id"), type(e).__name__)
    return out


def reconcile_running_jobs(limit: int = 100) -> int:
    """Bounded read-only process inspection; never sends signals to a PID."""
    from db import models as db

    cursor = db.get_snooze_state("detached_job_cursor") or ""
    jobs = db.list_running_jobs(limit, cursor)
    if not jobs and cursor:
        jobs = db.list_running_jobs(limit)
    db.set_snooze_state("detached_job_cursor", jobs[-1]["id"] if len(jobs) == limit else "")
    return sum(_refresh(job)["state"] != "running" for job in jobs)


def _log_removed(job: dict) -> bool:
    """True when a finished job's log folder is gone: a session delete
    removes it and keeps the row for a while as a record."""
    try:
        return job.get("state") != "running" and not Path(job["log_path"]).parent.exists()
    except (KeyError, TypeError):
        return False


def _remove_job_dir(job: dict) -> bool:
    """Remove one job's log folder. Only `<...>/.jobs/<job id>/`, never a
    path the row merely points at; a symlink there is unlinked, not
    followed. True when a folder (or link) was removed."""
    try:
        folder = Path(job["log_path"]).parent
    except (KeyError, TypeError):
        return False
    if folder.name != job.get("id") or folder.parent.name != ".jobs":
        return False
    try:
        if folder.is_symlink():
            folder.unlink()
            return True
        if not folder.is_dir():
            return False
        shutil.rmtree(folder)
        return True
    except OSError as e:
        logger.warning("could not remove log folder of job %s: %s", str(job.get("id"))[:12], type(e).__name__)
        return False


def prune_job_tombstones(max_age_s: int = JOB_TOMBSTONE_TTL_S) -> int:
    """Delete job rows a session delete left behind once they are older than
    `max_age_s`: a final state, no session row, and finished (or, with no
    finish time, started) before the cutoff. Their log folder goes too if
    one somehow remains. Never a running row (the reconcile owns those) and
    never a row whose session exists. Returns rows deleted. Never raises."""
    from datetime import timedelta

    from db import models as db

    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=max_age_s)).isoformat()
        rows = db.list_orphan_final_jobs(before=cutoff)
        folders = sum(_remove_job_dir(r) for r in rows)
        deleted = db.delete_orphan_final_jobs([r["id"] for r in rows])
    except Exception as e:
        logger.warning("job tombstone prune failed: %s", type(e).__name__)
        return 0
    if deleted:
        logger.info(
            "Job tombstones: removed %d row(s) of deleted sessions older than %dh (%d log folder(s))",
            deleted,
            max_age_s // 3600,
            folders,
        )
    return deleted


def _tail_lines(log_path: str, n: int) -> list[str]:
    try:
        with open(log_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 20_000))
            chunk = fh.read().decode("utf-8", errors="replace")
        lines = chunk.splitlines()
        return lines[-n:] if lines else []
    except OSError:
        return []


def _job_cwd(job: dict) -> str:
    """The root the job was launched against, from the sidecar written at
    start. Empty for a job that predates the sidecar."""
    try:
        return (Path(job["log_path"]).parent / "cwd").read_text().strip()
    except (OSError, KeyError):
        return ""


def _elapsed(job: dict) -> str:
    try:
        if job.get("state") != "running" and not job.get("finished_at"):
            return "unknown"
        start = datetime.fromisoformat(job["created_at"])
        end = datetime.fromisoformat(job["finished_at"]) if job.get("finished_at") else datetime.now(timezone.utc)
        s = int((end - start).total_seconds())
        return f"{s // 60}m{s % 60:02d}s" if s >= 60 else f"{s}s"
    except (ValueError, TypeError, KeyError):
        return "?"


def _limit_text(deadline_s) -> str:
    try:
        seconds = int(deadline_s or 0)
    except (TypeError, ValueError):
        seconds = 0
    return f"time limit {seconds}s" if seconds > 0 else "no time limit"


def _format_job(job: dict, verbose: bool = False) -> str:
    rss, cpu = ("", "")
    if job["state"] == "running":
        rss, cpu = _proc_stats(job["pid"])
    bits = [
        f"[{job['id']}] {job.get('name') or job['command'][:40]}",
        f"state={job['state']}",
        f"elapsed={_elapsed(job)}",
    ]
    if job.get("exit_code") is not None:
        bits.append(f"exit={job['exit_code']}")
    if rss:
        bits.append(rss)
    if cpu:
        bits.append(cpu)
    line = " | ".join(bits)
    if not verbose:
        return line
    line += "\n  " + _limit_text(job.get("deadline_s"))
    if _log_removed(job):
        return line + "\n  (log removed with its deleted session)"
    tail = _tail_lines(job["log_path"], _STATUS_TAIL_LINES)
    if tail:
        line += "\n  last output:\n" + "\n".join(f"    {t}" for t in tail)
    else:
        line += "\n  (no output yet)"
    cwd = _job_cwd(job)
    if cwd:
        line += f"\n  [cwd: {cwd}]"
    line += f"\n  full log: job_tail(job_id='{job['id']}')  file: {job['log_path']}"
    return line


def job_start(
    command: str,
    name: str = "",
    wall_seconds: int | None = None,
    _context: dict | None = None,
) -> str:
    """Start a detached background job."""
    from core.tools.builtin.core_tools import check_shell_command
    from db import models as db

    if not settings.jobs_enabled:
        return "Error: background jobs are disabled (settings.jobs_enabled)."

    # Same admission as foreground bash, in whichever mode is configured, and
    # before the concurrency cap so a refusal says what is actually wrong. A
    # job runs the same shell in the same environment for as long as it needs instead of
    # ten minutes; if the policy did not follow it here, job_start would be
    # the documented way around bash.
    blocked = check_shell_command(command)
    if blocked:
        return blocked

    session_id = (_context or {}).get("session_id", "") or "unknown"

    running = [j for j in db.list_jobs(session_id=session_id, limit=50) if _refresh(j)["state"] == "running"]
    cap = int(settings.jobs_max_concurrent)
    if len(running) >= cap:
        listing = "\n".join(_format_job(j) for j in running)
        return f"Error: {cap} job(s) already running for this session — finish or job_kill one first:\n{listing}"

    try:
        requested = int(wall_seconds or 0)
    except (TypeError, ValueError):
        requested = 0
    timeout_s = min(requested, int(JOBS_MAX_TIMEOUT_S)) if requested > 0 else int(JOBS_DEFAULT_TIMEOUT_S)

    from core.tools.paths import build_shell_env, roots_for_context

    # The one relative-path root, taken from this call's context rather than
    # the paths ContextVars: the job outlives the thread that starts it, so the
    # root it runs against has to be decided and passed here, explicitly. Jobs
    # used to launch in the global workspace while bash ran in the space home,
    # which is how `job_start("cd impl && pytest")` reported a green suite from
    # a different copy of the project than the one under edit (2026-09-08).
    ws_root, job_cwd = roots_for_context(
        (_context or {}).get("workspace_override"),
        (_context or {}).get("workspace_home"),
    )
    job_cwd.mkdir(parents=True, exist_ok=True)

    job_id = uuid.uuid4().hex[:12]
    job_dir = _jobs_root(ws_root) / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    log_path = job_dir / "output.log"
    exit_file = job_dir / "exit_code"
    finish_file = job_dir / "finished_at"

    # coreutils `timeout` gives a thread-free hard cap (exit 124) when a
    # limit applies; with none the job runs to done. The wrapper's final echo
    # makes completion durable across server restarts.
    runner = f"timeout -k 10 {timeout_s} bash -c" if timeout_s > 0 else "bash -c"
    wrapped = (
        f"{runner} {shlex.quote(command)}; result=$?; "
        f"date -u +%Y-%m-%dT%H:%M:%SZ > {shlex.quote(str(finish_file) + '.tmp')}; "
        f"mv {shlex.quote(str(finish_file) + '.tmp')} {shlex.quote(str(finish_file))}; "
        f'echo "$result" > {shlex.quote(str(exit_file) + ".tmp")}; '
        f"mv {shlex.quote(str(exit_file) + '.tmp')} {shlex.quote(str(exit_file))}"
    )

    # Same environment bash gets — venv on PATH, VIRTUAL_ENV set, env-mode
    # filter applied. A bare os.environ.copy() left jobs on the system
    # python, so `python3 script.py` in a job failed to import packages the
    # agent had just installed in bash (session 3dc5a307d751: sympy). The venv
    # and PATH stay on the containment root because the toolchain is shared;
    # only HOME and the cwd follow the space, exactly as the bash tool does it.
    env = build_shell_env(ws_root, job_cwd)
    # Durable next to the log, so a poll after a server restart can still say
    # which project the job actually ran against.
    try:
        (job_dir / "cwd").write_text(str(job_cwd))
    except OSError:
        pass

    try:
        with open(log_path, "ab") as log_fh:
            proc = subprocess.Popen(
                ["/bin/bash", "-c", wrapped],
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                cwd=str(job_cwd),
                env=env,
                start_new_session=True,  # own group; survives our cleanup paths
                preexec_fn=_preexec,
            )
    except OSError as e:
        return f"Error: failed to start job: {e}"

    _record_containment(job_dir, proc.pid)
    db.create_job(
        job_id=job_id,
        session_id=session_id,
        name=name or "",
        command=command[:2000],
        pid=proc.pid,
        log_path=str(log_path),
        deadline_s=timeout_s,
    )
    logger.info(
        "job %s started (session %s, pid %d, cap %ds, cwd %s)",
        job_id,
        session_id[:12],
        proc.pid,
        timeout_s,
        job_cwd,
    )
    return (
        f"Job started: {job_id} (pid {proc.pid}, {_limit_text(timeout_s)}).\n"
        f"[cwd: {job_cwd}]\n"
        f"It runs detached — keep working on something else. A notice arrives at the start "
        f"of your next round after it ends (no wake-up once your turn is over); if nothing "
        f"else is left, job_status('{job_id}', wait_s=...) waits for it, job_tail('{job_id}') "
        f"reads the output. Output streams to {log_path}."
    )


def _wait_interrupt(context: dict | None, start_seq: int) -> str:
    """Why a job_status wait must stop early, or "" to keep waiting."""
    from core.tools.executor import _session_cancel_requested, dispatch_cancelled

    if dispatch_cancelled(context) or _session_cancel_requested(context):
        return "the turn was cancelled"
    session = _session_of(context)
    if session is not None and getattr(session, "user_steer_seq", 0) != start_seq:
        return "a user message arrived — read it before going on"
    return ""


def _session_of(context: dict | None):
    sid = (context or {}).get("session_id", "")
    if not sid:
        return None
    try:
        from sessions.manager import get_manager

        return get_manager().get(sid)
    except Exception:
        return None


def _wait_for_job(job: dict, wait_s: int, context: dict | None) -> tuple[dict, str]:
    """Block until the job leaves 'running', the wait runs out, the turn is
    cancelled, or a user message arrives. Returns (fresh row, note)."""
    from db import models as db

    session = _session_of(context)
    start_seq = getattr(session, "user_steer_seq", 0) if session is not None else 0
    started = time.monotonic()
    deadline = started + wait_s
    while job["state"] == "running":
        left = deadline - time.monotonic()
        if left <= 0:
            return job, f"(still running after waiting {wait_s}s)"
        time.sleep(min(_WAIT_POLL_S, left))
        reason = _wait_interrupt(context, start_seq)
        job = _refresh(db.get_job(job["id"]) or job)
        if reason and job["state"] == "running":
            return job, f"(stopped waiting after {int(time.monotonic() - started)}s: {reason})"
    return job, ""


def job_status(job_id: str = "", wait_s: int = 0, _context: dict | None = None) -> str:
    """Status of one job, or all of this session's recent jobs. With wait_s,
    waits up to that many seconds for the job to end."""
    from db import models as db

    if job_id:
        job = db.get_job(job_id)
        if job is None:
            return f"Error: no job '{job_id}'"
        job = _refresh(job)
        try:
            wait = max(0, min(int(wait_s or 0), int(JOBS_STATUS_MAX_WAIT_S)))
        except (TypeError, ValueError):
            wait = 0
        note = ""
        if wait and job["state"] == "running":
            job, note = _wait_for_job(job, wait, _context)
        _mark_notified(job)
        stamp = f"[as of {_now_iso()[11:19]}Z]"
        return f"{stamp}\n{_format_job(job, verbose=True)}" + (f"\n{note}" if note else "")
    stamp = f"[as of {_now_iso()[11:19]}Z]"
    session_id = (_context or {}).get("session_id", "") or "unknown"
    jobs = db.list_jobs(session_id=session_id, limit=10)
    if not jobs:
        return f"{stamp}\nNo jobs for this session. Start one with job_start(command)."
    jobs = [_refresh(j) for j in jobs]
    for j in jobs:
        _mark_notified(j)
    return stamp + "\n" + "\n".join(_format_job(j) for j in jobs)


def job_tail(job_id: str, offset: int = 0, _context: dict | None = None) -> str:
    """Read job output from a byte offset (paged, complete-lines)."""
    from db import models as db

    job = db.get_job(job_id)
    if job is None:
        return f"Error: no job '{job_id}'"
    job = _refresh(job)
    _mark_notified(job)
    try:
        offset = max(0, int(offset))
    except (TypeError, ValueError):
        offset = 0
    try:
        with open(job["log_path"], "rb") as fh:
            fh.seek(offset)
            data = fh.read(_LOG_READ_CAP)
            end = fh.seek(0, os.SEEK_END)
    except OSError:
        if _log_removed(job):
            return f"[{job_id}] state={job['state']} — its log was removed with its deleted session"
        return f"[{job_id}] state={job['state']} — no output yet"
    text = data.decode("utf-8", errors="replace")
    header = f"[{job_id}] state={job['state']} elapsed={_elapsed(job)} bytes {offset}-{offset + len(data)} of {end} [as of {_now_iso()[11:19]}Z]"
    if offset + len(data) < end:
        header += f"\n(more available: job_tail('{job_id}', offset={offset + len(data)}))"
    return header + "\n" + (text if text else "(no output yet)")


def job_kill(job_id: str, _context: dict | None = None) -> str:
    """Terminate a job's containment unit (SIGTERM, then SIGKILL)."""
    from db import models as db

    job = db.get_job(job_id)
    if job is None:
        return f"Error: no job '{job_id}'"
    job = _refresh(job)
    rec = _read_containment(job)

    if not _identity_ok(rec):
        # The recorded pid belongs to somebody else now. There is nothing of
        # ours left to signal, and signalling anyway would hit a stranger.
        if job["state"] == "running":
            db.update_job(job_id, expected_state="running", state="lost", finished_at=_now_iso())
        return f"Job {job_id} could not be terminated: its process identity was reused, so nothing was signalled."

    signalled, leftovers = _terminate_containment(rec)
    _mark_notified({**job, "state": "killed"})  # the agent ended it; no notice

    if job["state"] != "running":
        # A finished row can still have live descendants: a command that
        # backgrounds its work lets the wrapper exit and write exit 0 while
        # the work runs on. Sweep them rather than report nothing to do.
        if not signalled:
            return f"Job {job_id} is not running (state={job['state']})."
        note = (
            f"Job {job_id} is not running (state={job['state']}) — killed {signalled} process(es) it had left behind."
        )
        return note + (_unresolved_note(leftovers) if leftovers else "")

    # Every write below is guarded on `running`: a reconcile that finalised
    # the row in the meantime keeps its state, and the reply reads the row.
    if not signalled:
        db.update_job(job_id, expected_state="running", state="lost", finished_at=_now_iso())
        row = db.get_job(job_id) or job
        if row["state"] not in ("running", "lost"):
            return f"Job {job_id} had already ended (state={row['state']})."
        return f"Job {job_id} was already gone."

    db.update_job(
        job_id, expected_state="running", state="killed", exit_code=_exit_sidecar(job), finished_at=_now_iso()
    )
    row = db.get_job(job_id) or job
    if row["state"] != "killed":
        note = f"Job {job_id} ended as {row['state']} before the kill landed ({signalled} process(es) terminated)."
        return note + (_unresolved_note(leftovers) if leftovers else "")
    code = row.get("exit_code")
    logger.info("job %s killed (%d process(es), %d leftover)", job_id, signalled, len(leftovers))
    msg = f"Job {job_id} killed ({signalled} process(es) terminated"
    msg += f", exit {code})." if code is not None else ", exit code unrecorded)."
    return msg + (_unresolved_note(leftovers) if leftovers else "")


def _stop_session_jobs(session_id: str) -> tuple[list[dict], int]:
    """Stop one deleted session's jobs and record each one still running as
    `killed`. Returns (the session's job rows, how many had processes
    signalled). Never raises."""
    from db import models as db

    try:
        jobs = db.list_jobs(session_id=session_id, limit=1000)
    except Exception as e:
        logger.warning("job lookup failed during session delete: %s", type(e).__name__)
        return [], 0
    stopped = 0
    for job in jobs:
        try:
            job = _refresh(job)
            rec = _read_containment(job)
            if _identity_ok(rec):
                signalled, _left = _terminate_containment(rec)
                stopped += 1 if signalled else 0
            if job["state"] != "running":
                continue  # already final: its state, exit code and time stand
            # Written even when nothing was signalled: with the session gone
            # nobody else would finalise the row before the reconcile, which
            # could only call it `lost`. Guarded, so a concurrent reconcile
            # that already wrote a final state wins.
            db.update_job(
                job["id"],
                expected_state="running",
                state="killed",
                exit_code=_exit_sidecar(job),
                finished_at=_now_iso(),
            )
            _mark_notified({**job, "state": "killed"})
            logger.info("job %s stopped: session deleted (state=killed)", job["id"][:12])
        except Exception as e:
            logger.warning("job stop failed during session delete: %s", type(e).__name__)
    return jobs, stopped


def kill_for_sessions(session_ids: list[str]) -> int:
    """Stop every job these sessions started, for the delete of a session: a
    detached job outlives its turn by design, but not its session. Each job
    still running is recorded as `killed`. Returns how many jobs had
    processes signalled. Never raises."""
    stopped = 0
    for sid in session_ids:
        stopped += _stop_session_jobs(sid)[1]
    return stopped


def stop_jobs_of_deleted(session_ids: list[str], keep_logs: set[str] | frozenset[str] = frozenset()) -> int:
    """The job step of every session delete: stop each session's jobs (rows
    written `killed`), then remove the log folder of every one of them. The
    row stays as a short-lived record of how the job ended;
    prune_job_tombstones removes it later. Sessions in `keep_logs` keep
    their folders (the incognito purge removes those with everything else).
    Logs one line per session that had jobs, without the id for an
    incognito one. Returns how many jobs had processes signalled. Never
    raises."""
    from db import models as db

    stopped = 0
    for sid in session_ids:
        jobs, signalled = _stop_session_jobs(sid)
        stopped += signalled
        if not jobs:
            continue
        removed = 0 if sid in keep_logs else sum(_remove_job_dir(j) for j in jobs)
        try:
            private = bool(db.incognito_root_of(sid))
        except Exception:
            private = True
        who = "an incognito session" if private else f"session {sid[:12]}"
        logger.info(
            "Deleted %s had %d job(s): %d stopped, %d log folder(s) removed", who, len(jobs), signalled, removed
        )
    return stopped


def delete_session_and_jobs(session_id: str) -> None:
    """Delete a session row the way the full delete treats its jobs: the
    jobs of the session and of every session below it are stopped first,
    then the row goes (db.delete_session cascades to the workers).

    For callers that delete a row directly, outside the session manager.
    Blocking (signalling waits up to a few seconds): call it from a worker
    thread, never on the event loop. The job step never raises; the row is
    deleted even when it fails, and a failure of the delete itself raises
    as db.delete_session does."""
    from db import models as db

    try:
        family = list(dict.fromkeys([session_id, *db.descendant_ids(session_id)]))
        stop_jobs_of_deleted(family)
    except Exception as e:
        logger.warning("Job cleanup failed during session delete: %s", type(e).__name__)
    db.delete_session(session_id)


def register(reg) -> None:
    if not settings.jobs_enabled:
        return
    reg.register(
        name="job_start",
        func=job_start,
        description=(
            "Start a shell command as a DETACHED background job, in the same working "
            "directory bash uses. Use it instead of a blocking bash call for anything that "
            "may take over about a minute: renders, media jobs (ffmpeg, transcription), "
            "builds, downloads, solvers, dataset crunching. The job survives the end of your "
            "turn; output streams to a log file. Returns a job_id — keep working on "
            "something else: a notice arrives at the start of your next round after it ends "
            "(there is no wake-up once your turn is over). job_status(job_id, wait_s=N) "
            "waits for it when nothing else is left; job_tail(job_id) reads the output. It runs "
            "until it ends or you job_kill it (no time limit unless you pass wall_seconds; "
            "exit 124 when that limit is hit); same memory cap and same "
            "command policy as bash. Print progress lines in your command so "
            "polls show advancement."
        ),
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command to run detached"},
                "name": {"type": "string", "description": "Optional short label shown in listings"},
                "wall_seconds": {
                    "type": "integer",
                    "description": "Optional wall-clock cap for the JOB in seconds (default: no limit, max 604800 = 7 days). Named wall_seconds, not timeout: the tool call itself returns instantly.",
                },
            },
            "required": ["command"],
        },
        category="core",
        tags=["job", "background", "detach", "long", "compute", "solver", "search", "async", "parallel"],
        timeout=30,
        parallel_safe=False,
        safety_level="caution",
    )
    reg.register(
        name="job_status",
        func=job_status,
        description=(
            "Check background jobs: state (running/done/failed/timeout/killed/"
            "lost), elapsed, CPU, memory, exit code, and the last output lines. "
            "No job_id lists this session's recent jobs. With job_id and wait_s, "
            "waits up to wait_s seconds and returns as soon as the job ends (or a "
            "user message arrives) — use that instead of sleep in bash."
        ),
        parameters={
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "Job to inspect; omit to list this session's jobs"},
                "wait_s": {
                    "type": "integer",
                    "description": "Seconds to wait for the job to end, 0-600 (default 0: answer now). Needs job_id.",
                },
            },
        },
        category="core",
        tags=["job", "background", "status", "poll", "check", "progress", "wait"],
        # Covers the longest wait plus the final poll; a wait is cut short by
        # job end, cancel or a user message, never by dispatch.
        timeout=lambda: int(JOBS_STATUS_MAX_WAIT_S) + 15,
        parallel_safe=True,
        idempotent=False,  # time-varying answers must never dedup-cache
    )
    reg.register(
        name="job_tail",
        func=job_tail,
        description=(
            "Read a background job's captured output from a byte offset "
            "(50KB pages; the result names the next offset). Works while the "
            "job runs and after it finishes."
        ),
        parameters={
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "Job whose output to read"},
                "offset": {"type": "integer", "description": "Byte offset to start from (default 0)"},
            },
            "required": ["job_id"],
        },
        category="core",
        tags=["job", "background", "output", "log", "tail", "read"],
        timeout=15,
        parallel_safe=True,
        idempotent=False,
    )
    reg.register(
        name="job_kill",
        func=job_kill,
        description=(
            "Terminate a running background job and every process it spawned "
            "(SIGTERM, then SIGKILL). Reports anything it could not prove "
            "stopped rather than claiming a clean kill."
        ),
        parameters={
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "Job to terminate"},
            },
            "required": ["job_id"],
        },
        category="core",
        tags=["job", "background", "kill", "stop", "terminate", "cancel"],
        timeout=15,
        parallel_safe=False,
        safety_level="caution",
    )
