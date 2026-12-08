"""The kernel cap evicted the kernel of a worker that was still working.

The cap was kernel_max_concurrent (3), below the workers a parent may run
plus the parent, and eviction protected only sessions in `processing`: a
worker scouting or waiting on its own workers lost its kernel. Eviction now
spares every session whose state is not idle_ready, and the cap is
max(3, max_concurrent_workers + 2), read live. The idle reap still frees a
session at rest (waiting on the user, paused), so every kernel stays bounded.
"""

import time

import pytest

import core.kernel as kernel_mod
from config import settings
from core.kernel import KernelRegistry
from db import models as db


class _StubKernel:
    def __init__(self, session_id):
        self.session_id = session_id
        self.alive = True
        self.last_used = time.monotonic() - 10_000
        self._repl = None
        self.shutdowns = []

    def shutdown(self, snapshot=True):
        self.shutdowns.append(snapshot)
        self.alive = False


def _session(state):
    sid = db.create_session(title=f"kernel cap {state}")
    db.update_session(sid, state_v2=state)
    return sid


@pytest.mark.parametrize("state", ["awaiting_workers", "scouting", "compacting", "awaiting_user"])
def test_a_session_with_a_turn_in_progress_is_not_evicted(state, monkeypatch):
    monkeypatch.setattr(kernel_mod, "kernel_cap", lambda: 1)
    sid = _session(state)
    reg = KernelRegistry()
    reg._kernels[sid] = stub = _StubKernel(sid)
    assert reg._pick_lru_beyond_cap(exclude="another") == []
    assert stub.alive


def test_an_idle_session_is_still_evicted(monkeypatch):
    monkeypatch.setattr(kernel_mod, "kernel_cap", lambda: 1)
    sid = _session("idle_ready")
    reg = KernelRegistry()
    reg._kernels[sid] = stub = _StubKernel(sid)
    assert reg._pick_lru_beyond_cap(exclude="another") == [stub]


def test_the_idle_reap_still_frees_a_session_at_rest():
    reg = KernelRegistry()
    waiting = _session("awaiting_user")
    working = _session("awaiting_workers")
    reg._kernels[waiting] = a = _StubKernel(waiting)
    reg._kernels[working] = b = _StubKernel(working)
    assert reg.reap_idle(max_idle=1.0) == 1
    assert a.shutdowns == [True] and b.alive


def test_the_cap_follows_the_worker_setting_live(monkeypatch):
    monkeypatch.setattr(settings, "max_concurrent_workers", 4)
    assert kernel_mod.kernel_cap() == 6
    monkeypatch.setattr(settings, "max_concurrent_workers", 0)
    assert kernel_mod.kernel_cap() == 3
    monkeypatch.setattr(kernel_mod, "KERNEL_MIN_LIVE", 5)
    assert kernel_mod.kernel_cap() == 5


def test_a_space_kernel_is_kept_while_any_member_is_not_idle():
    sp = db.create_space("Kernel cap", "#888888", "kernel-cap-space")
    sid = db.create_session(title="space member", space_id=sp["id"])
    db.update_session(sid, state_v2="scouting")
    assert db.any_space_session_mid_turn(sp["id"]) is True
    assert KernelRegistry._session_mid_turn(f"space-{sp['id']}") is True
    db.update_session(sid, state_v2="awaiting_user")
    assert KernelRegistry._session_mid_turn(f"space-{sp['id']}") is True  # eviction: kept
    assert db.any_space_session_mid_turn(sp["id"], rest_states=kernel_mod._REAPABLE_STATES) is False  # reap: at rest


def test_the_kernel_settings_are_not_read():
    import inspect

    src = inspect.getsource(kernel_mod)
    for key in ("kernel_max_concurrent", "kernel_idle_seconds", "kernel_snapshot_max_bytes", "kernel_rss_warn_bytes"):
        assert f"settings.{key}" not in src and f'"{key}"' not in src
