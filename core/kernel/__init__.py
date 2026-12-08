"""Pernix — Session kernel: a persistent per-session Python workspace.

Adaptation plan 2b. Wraps the RLM extension's ChildREPL (scaffold="plain":
no sub-LLM stubs, no answer dict) as long-lived per-session state:

- Variables, imports, and helper functions survive across tool rounds AND
  turns — and across compaction by construction (I1: compaction is a message
  view transform; the kernel is a process, untouched).
- Across restarts, per-variable dill snapshots revive the namespace; one
  unpicklable object is skipped-and-reported, never fatal.
- The kernel lives in its own slot — it is NEVER handed to
  session.register_process, whose consumers kill unconditionally when the
  owning tool dispatch times out. Cell aborts are soft (SIGINT preserving
  the namespace), with kill only as the unresponsive-child escalation.
- cwd = the shared workspace (or the session's 1g override at spawn time),
  so repl and bash see the same files; sockets, logs, and snapshots stay in
  data/kernels/<session_id>/.

Same security posture as RLM (I7): scrubbed env, rlimits, setsid —
defense-in-depth, not a boundary.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from config import settings
from core.extensions.rlm.child_env import ChildBusy, ChildREPL
from core.extensions.rlm.types import CellResult

logger = logging.getLogger("pernix.kernel")

KERNEL_STATE_ROOT = Path("data/kernels")

# A kernel idle this long is snapshotted and shut down. Must stay below the
# 1,800 s session reap, so a parked session's kernel goes first.
KERNEL_IDLE_SECONDS = 1500
# Namespace snapshot ceiling; a variable that would push past it is skipped.
KERNEL_SNAPSHOT_MAX_BYTES = 256 * 1024 * 1024
# Child RSS at which a cell result carries an offload warning.
KERNEL_RSS_WARN_BYTES = 4 * 1024 * 1024 * 1024
# Days a dead kernel's snapshot is kept on disk.
KERNEL_SNAPSHOT_RETENTION_DAYS = 30
# The live-kernel cap never drops below this.
KERNEL_MIN_LIVE = 3

# Session states in which a kernel may be evicted at the cap: only a session
# with no turn in progress at all. Anything else (scouting, processing,
# compacting, waiting on its workers, finalizing ...) keeps its kernel.
_EVICTABLE_STATES = ("idle_ready",)
# States in which an idle kernel may be reaped: the session is at rest.
# Wider than the eviction set so a session waiting days on the user or
# paused does not pin its kernel forever; the idle reap bounds every kernel.
_REAPABLE_STATES = ("idle_ready", "awaiting_user", "paused")


def kernel_cap() -> int:
    """Live kernels before the least recently used idle one is evicted:
    every worker plus the parent plus one, read live. A soft cap: kernels of
    sessions with a turn in progress are never evicted, so two parents with
    full waves can pass it; each kernel is still bounded by the idle reap."""
    try:
        workers = int(settings.max_concurrent_workers)
    except Exception:
        workers = 0
    return max(_this().KERNEL_MIN_LIVE, workers + 2)


def kernel_state_dir(session_id: str) -> Path:
    """Where one kernel keeps its state. An incognito session's kernel lives
    in the session's own folder, so it is removed with the folder and no
    other session's file tools can reach it."""
    try:
        from core import incognito

        root = incognito.root_of(session_id)
    except Exception as e:
        # "Could not tell" must not put an incognito kernel in the shared tree.
        raise KernelError(f"kernel state location unknown for {session_id[:12]}: {e}") from e
    if root:
        return (incognito.kernels_dir(root) / session_id).resolve()
    return (KERNEL_STATE_ROOT / session_id).resolve()


class KernelError(Exception):
    """The kernel could not run the cell (died, unresponsive, unstartable)."""


class SessionKernel:
    """One persistent plain-scaffold child REPL for one registry key.

    The key is usually a session id; space sessions share one kernel under
    the key "space-<space_id>" (v33) — same class, same lifecycle, just a
    key that more than one session resolves to. `cwd` pins the child's
    working directory (the space's workspace home); None keeps the
    historical behavior of resolving paths.workspace() at spawn time.
    """

    def __init__(self, session_id: str, cwd: str | None = None):
        self.session_id = session_id
        self.cwd = cwd
        self.state_dir = kernel_state_dir(session_id)
        self._repl: ChildREPL | None = None
        self._lock = threading.RLock()
        self.last_used = time.monotonic()
        self._bind_counter = 0

    def next_bind_ordinal(self) -> int:
        """Monotonic ordinal for tool_result_<n> bindings. Seeded from disk
        so a restart never reuses a number the transcript already cites."""
        with self._lock:
            if self._bind_counter == 0 and self.payloads_dir.exists():
                existing = [
                    int(p.stem.rsplit("_", 1)[-1])
                    for p in self.payloads_dir.glob("tool_result_*.txt")
                    if p.stem.rsplit("_", 1)[-1].isdigit()
                ]
                self._bind_counter = max(existing, default=0)
            self._bind_counter += 1
            return self._bind_counter

    # ------------------------------------------------------------------
    # Paths
    # ------------------------------------------------------------------

    @property
    def snapshot_path(self) -> Path:
        return self.state_dir / "kernel-state.dill"

    @property
    def manifest_path(self) -> Path:
        return self.state_dir / "manifest.json"

    @property
    def payloads_dir(self) -> Path:
        """Durable sidecar for bound tool-result payloads (plan 2c) — keeps
        the transcript reconstructible after binding truncates in-context."""
        return self.state_dir / "payloads"

    @property
    def alive(self) -> bool:
        repl = self._repl
        return bool(repl is not None and repl.popen is not None and repl.popen.poll() is None)

    # ------------------------------------------------------------------
    # Interpreter resolution (workspace venv, dill ensured)
    # ------------------------------------------------------------------

    def _interpreter(self) -> str:
        """The workspace venv python (created if missing, mirroring bash),
        with dill ensured for snapshots. Falls back to sys.executable."""
        try:
            venv_py = Path(settings.workspace_venv_python)
            if not venv_py.exists():
                ws = Path(settings.workspace_dir).resolve()
                ws.mkdir(parents=True, exist_ok=True)
                subprocess.run(
                    [sys.executable, "-m", "venv", str(ws / ".venv")],
                    capture_output=True,
                    timeout=120,
                )
            if not venv_py.exists():
                return sys.executable
            probe = subprocess.run([str(venv_py), "-c", "import dill"], capture_output=True, timeout=30)
            if probe.returncode != 0:
                logger.info("Installing dill into workspace venv for kernel snapshots")
                subprocess.run(
                    [str(venv_py), "-m", "pip", "install", "--quiet", "dill"],
                    capture_output=True,
                    timeout=120,
                )
            return str(venv_py)
        except Exception as e:
            logger.warning("Workspace venv unavailable for kernel (%s); using server interpreter", e)
            return sys.executable

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def ensure_started(self) -> str | None:
        """Start (or revive) the kernel. Returns a model-facing note when
        something noteworthy happened (fresh start, revival, failed
        restore), else None for the already-running case."""
        with self._lock:
            if self.alive:
                return None
            self.state_dir.mkdir(parents=True, exist_ok=True)
            from core.tools.paths import workspace

            repl = ChildREPL(
                self.state_dir,
                python_exe=self._interpreter(),
                scaffold="plain",
                # Pinned cwd (space home) beats the spawn-time ContextVar —
                # the spill-bind path can spawn a kernel OUTSIDE a tool-call
                # window, where workspace() knows nothing about the space.
                cwd=Path(self.cwd).resolve() if self.cwd else workspace(),
            )
            repl.start()
            self._repl = repl
            self.last_used = time.monotonic()

            if not self.snapshot_path.exists():
                return "[kernel started: fresh namespace]"
            try:
                r = repl.restore(self.snapshot_path)
            except Exception as e:
                return f"[kernel started; snapshot restore failed: {e}]"
            if not r.get("ok"):
                return f"[kernel started; snapshot not restorable: {r.get('error')}]"
            restored = r.get("restored", [])
            failed = r.get("failed", {})
            note = f"[kernel revived: {len(restored)} name(s) restored"
            if restored:
                note += f" ({', '.join(restored[:8])}{', …' if len(restored) > 8 else ''})"
            if failed:
                reasons = "; ".join(f"{k}: {v.split(':')[0]}" for k, v in list(failed.items())[:4])
                note += f", {len(failed)} failed ({reasons})"
            return note + "]"

    def execute(
        self, code: str, timeout: float, cancel_check=None, lock_timeout: float | None = None
    ) -> tuple[CellResult, str | None]:
        """Run one cell. Soft aborts on cancel/deadline (SIGINT, namespace
        preserved); a dead child surfaces as KernelError and the next call
        respawns (reviving from the last snapshot, if any)."""
        try:
            note = self.ensure_started()
        except Exception as e:
            # Spawn/restore failure (RLMChildDied from repl.start(), venv or
            # socket trouble). It must surface as KernelError: the repl tool
            # only catches that, and anything else escapes as a raw tool
            # error instead of the "kernel will restart" path.
            self._repl = None
            raise KernelError(f"kernel failed to start: {e}") from e
        self.last_used = time.monotonic()
        repl = self._repl
        try:
            result = repl.execute_cell(
                code,
                deadline=time.monotonic() + timeout,
                cancel_check=cancel_check,
                soft_abort=True,
                lock_timeout=lock_timeout,
            )
        except ChildBusy as e:
            # Another driver (snapshot/bind) held the round-trip lock past its
            # wait budget. The child is alive and working — report, never reap.
            # For a shared space kernel the "other driver" is usually a
            # sibling session's cell — say so, or the agent reads it as a hang.
            if self.session_id.startswith("space-"):
                raise KernelError(f"shared space kernel busy (another session in this space is executing): {e}") from e
            raise KernelError(f"kernel busy: {e}") from e
        except Exception as e:
            # RLMChildDied / RLMTimeout after failed interrupt / connection
            # loss — the process is gone or unusable. Drop it; next call
            # starts fresh (+ revival from the last snapshot).
            try:
                repl.cleanup()
            except Exception:
                pass
            self._repl = None
            raise KernelError(f"kernel cell failed: {e}") from e
        self.last_used = time.monotonic()
        note = self._append_rss_warning(note)
        return result, note

    def _append_rss_warning(self, note: str | None) -> str | None:
        """Early warning before in-kernel MemoryError: when the child's RSS
        passes KERNEL_RSS_WARN_BYTES, tell the agent to offload
        heavy compute (subprocess / background job) instead of crashing at
        the 8GB address-space cap with no warning (ARC-3 field case)."""
        try:
            warn_at = int(_this().KERNEL_RSS_WARN_BYTES)
            repl = self._repl
            if warn_at <= 0 or repl is None or repl.popen is None:
                return note
            rss_kb = 0
            with open(f"/proc/{repl.popen.pid}/status") as fh:
                for line in fh:
                    if line.startswith("VmRSS:"):
                        rss_kb = int(line.split()[1])
                        break
            if rss_kb * 1024 < warn_at:
                return note
            cap = int(getattr(settings, "shell_address_space_limit_bytes", 0) or 0)
            cap_txt = f"/{cap / 1024**3:.0f}GB cap" if cap else ""
            warning = (
                f"[kernel memory {rss_kb / 1024**2:.1f}GB{cap_txt} — offload heavy "
                "compute to a subprocess or background job (job_start) and free "
                "large variables (del x) before the kernel hits MemoryError]"
            )
            return f"{note}\n{warning}" if note else warning
        except (OSError, ValueError):
            return note

    def bind_variable(self, name: str, text: str) -> None:
        """Load a text payload into the kernel namespace (plan 2c binding).
        Uses the load_context frame via a spooled file so size is unbounded
        by the frame cap."""
        with self._lock:
            self.ensure_started()
            self.payloads_dir.mkdir(parents=True, exist_ok=True)
            spool = self.payloads_dir / f".bind_{name}.txt"
            spool.write_text(text, encoding="utf-8")
            from core.extensions.rlm.child_env import StagedContext

            try:
                self._repl.load_context(StagedContext(items=[{"var": name, "path": str(spool), "format": "text"}]))
            finally:
                spool.unlink(missing_ok=True)

    def snapshot_now(self) -> dict | None:
        """Snapshot the live namespace to disk + write the manifest."""
        with self._lock:
            if not self.alive:
                return None
            self.state_dir.mkdir(parents=True, exist_ok=True)
            reply = self._repl.snapshot(
                self.snapshot_path,
                max_bytes=int(_this().KERNEL_SNAPSHOT_MAX_BYTES),
            )
            manifest = {
                "created_at": datetime.now(timezone.utc).isoformat(),
                "session_id": self.session_id,
                "ok": bool(reply.get("ok")),
                "stored": reply.get("stored", []),
                "skipped": reply.get("skipped", {}),
                "bytes": reply.get("bytes", 0),
                "error": reply.get("error"),
            }
            tmp = self.manifest_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
            tmp.replace(self.manifest_path)
            return reply

    def cancel_cell(self) -> None:
        """SIGINT the running cell (namespace preserved). Lock-free — this
        is the escape hatch while a cell holds the round-trip lock."""
        repl = self._repl
        if repl is not None:
            repl.interrupt()

    def shutdown(self, snapshot: bool = True) -> None:
        with self._lock:
            repl = self._repl
            if repl is None:
                return
            if snapshot and self.alive:
                try:
                    self.snapshot_now()
                except Exception as e:
                    logger.warning("Kernel %s: shutdown snapshot failed: %s", self.session_id[:12], e)
            try:
                repl.cleanup()
            except Exception:
                pass
            self._repl = None
            logger.info("Kernel %s: shut down%s", self.session_id[:12], " (snapshotted)" if snapshot else "")

    def purge_state(self) -> None:
        """Delete snapshots + payload sidecars (session deletion)."""
        shutil.rmtree(self.state_dir, ignore_errors=True)


class KernelRegistry:
    """All live kernels, LRU-capped at kernel_cap()."""

    def __init__(self):
        self._kernels: dict[str, SessionKernel] = {}
        self._lock = threading.Lock()

    # A kernel whose child holds the round-trip lock is mid-cell: evicting
    # or idle-reaping it would block up to RT_LOCK_TIMEOUT and then kill the
    # child WITHOUT a snapshot — irrecoverable namespace loss (audit polish
    # review). Busy kernels are never reap/evict candidates; the cap becomes
    # a soft cap while cells run (bounded by the number of active sessions).
    @staticmethod
    def _is_busy(kernel: "SessionKernel") -> bool:
        repl = getattr(kernel, "_repl", None)
        lock = getattr(repl, "_rt_lock", None)
        return bool(lock is not None and lock.locked())

    # A kernel can look idle while its SESSION is mid-turn: a long bash call
    # (e.g. a 10-minute solver run) keeps the agent away from the repl past
    # KERNEL_IDLE_SECONDS, and reaping then loses every live unpicklable
    # object (sockets, game envs) to the snapshot. Field case: cd82 session
    # 41e10cf3c7bd — kernel reaped at idle 1524s during a solver bash call,
    # the live env didn't survive the snapshot, and the agent paid a
    # NameError plus a full env rebuild. Sessions actively processing a turn
    # therefore protect their kernel regardless of kernel idleness. On any
    # lookup error we allow the reap (snapshot still preserves picklable
    # state) rather than risk kernels that can never be collected.
    @staticmethod
    def _session_mid_turn(session_id: str, rest_states: tuple[str, ...] = _EVICTABLE_STATES) -> bool:
        """True when the session (by registry key) is in none of
        `rest_states`. The default is the eviction test: any state but
        idle_ready protects the kernel (a worker scouting or waiting on its
        own workers is mid-turn too). A shared space kernel ("space-<id>")
        is protected while ANY member session is: evicting it under one
        member's feet because a different member was the last to touch it is
        exactly the reap-during-turn bug the single-session check prevents."""
        try:
            from db import models as db

            if session_id.startswith("space-"):
                return db.any_space_session_mid_turn(session_id[len("space-") :], rest_states=rest_states)
            row = db.get_session(session_id)
            return bool(row) and (row.get("state_v2") or "idle_ready") not in rest_states
        except Exception:
            logger.debug("kernel: mid-turn check failed for %s", session_id[:12], exc_info=True)
            return False

    def get_or_create(self, session_id: str, cwd: str | None = None) -> SessionKernel:
        with self._lock:
            kernel = self._kernels.get(session_id)
            if kernel is None:
                kernel = SessionKernel(session_id, cwd=cwd)
                self._kernels[session_id] = kernel
            evict = self._pick_lru_beyond_cap(exclude=session_id)
        # Evict outside the registry lock — a shutdown snapshot is seconds
        # of blocking IO and must not stall other sessions' lookups.
        for old in evict:
            logger.info("Kernel cap reached; snapshotting + reaping LRU kernel %s", old.session_id[:12])
            old.shutdown(snapshot=True)
        return kernel

    def _pick_lru_beyond_cap(self, exclude: str) -> list[SessionKernel]:
        cap = _this().kernel_cap()
        live = [k for sid, k in self._kernels.items() if k.alive and sid != exclude]
        overflow = len(live) + 1 - cap  # +1 for the kernel about to start
        if overflow <= 0:
            return []
        idle_lru = sorted(
            (k for k in live if not self._is_busy(k) and not self._session_mid_turn(k.session_id)),
            key=lambda k: k.last_used,
        )
        picked = idle_lru[:overflow]
        if len(picked) < overflow:
            logger.info(
                "Kernel cap exceeded but %d kernel(s) are mid-cell — deferring their eviction",
                overflow - len(picked),
            )
        return picked

    def get(self, session_id: str) -> SessionKernel | None:
        with self._lock:
            return self._kernels.get(session_id)

    def reap_idle(self, max_idle: float | None = None) -> int:
        """Snapshot + shut down kernels idle past KERNEL_IDLE_SECONDS whose
        session is at rest. Called from maintenance OFF the event loop
        (blocking dill IO)."""
        max_idle = max_idle if max_idle is not None else float(_this().KERNEL_IDLE_SECONDS)
        now = time.monotonic()
        with self._lock:
            candidates = [
                k for k in self._kernels.values() if k.alive and now - k.last_used > max_idle and not self._is_busy(k)
            ]
        # Off the registry lock (sqlite read per candidate); any_reapable()
        # stays cheap on the event loop and may say yes spuriously — this is
        # the authoritative check.
        candidates = [k for k in candidates if not self._session_mid_turn(k.session_id, _REAPABLE_STATES)]
        for kernel in candidates:
            logger.info("Reaping idle kernel %s (idle %.0fs)", kernel.session_id[:12], now - kernel.last_used)
            kernel.shutdown(snapshot=True)
        with self._lock:
            dead = [sid for sid, k in self._kernels.items() if not k.alive]
            for sid in dead:
                del self._kernels[sid]
        return len(candidates)

    def any_reapable(self) -> bool:
        max_idle = float(_this().KERNEL_IDLE_SECONDS)
        now = time.monotonic()
        with self._lock:
            return any(k.alive and now - k.last_used > max_idle for k in self._kernels.values()) or any(
                not k.alive for k in self._kernels.values()
            )

    def shutdown_session(self, session_id: str, snapshot: bool = True, purge_state: bool = False) -> None:
        with self._lock:
            kernel = self._kernels.pop(session_id, None)
        if kernel is None:
            if purge_state:
                shutil.rmtree(kernel_state_dir(session_id), ignore_errors=True)
            return
        kernel.shutdown(snapshot=snapshot and not purge_state)
        if purge_state:
            kernel.purge_state()

    def shutdown_session_detached(self, session_id: str, snapshot: bool = True, purge_state: bool = False) -> None:
        """Fire-and-forget shutdown for sync callers on the event loop
        (manager.remove / delete_session) — the snapshot must not block."""
        threading.Thread(
            target=self.shutdown_session,
            args=(session_id, snapshot, purge_state),
            daemon=True,
            name=f"kernel-shutdown-{session_id[:8]}",
        ).start()

    def stats(self) -> dict:
        with self._lock:
            return {
                "kernels": len(self._kernels),
                "alive": sum(1 for k in self._kernels.values() if k.alive),
            }


_registry: KernelRegistry | None = None
_registry_lock = threading.Lock()


def get_kernel_registry() -> KernelRegistry:
    global _registry
    if _registry is None:
        with _registry_lock:
            if _registry is None:
                _registry = KernelRegistry()
    return _registry


def _this():
    """This module, so constants are read at call time (monkeypatchable)."""
    return sys.modules[__name__]
