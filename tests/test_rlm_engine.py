"""Tests for the RLM engine core (core/extensions/rlm/).

Scripted root/sub LLMs + REAL child subprocesses: every test that executes a
cell spawns an actual sandboxed child REPL, so the socket protocol, namespace
persistence, and kill discipline are exercised for real.
"""

import socket
import struct
import threading
import time

import pytest

from core.extensions.rlm import child_env as child_env_mod
from core.extensions.rlm import protocol
from core.extensions.rlm.broker import LLMBroker, SubcallLedger, SubcallLimiter
from core.extensions.rlm.child_env import ChildREPL, stage_context
from core.extensions.rlm.engine import RLMEngine
from core.extensions.rlm.parsing import MAX_CELL_OUTPUT_CHARS, find_code_blocks, format_iteration
from core.extensions.rlm.prompts import BUDGET_NOTICE, NO_BLOCK_NUDGE
from core.extensions.rlm.types import CellResult, RLMBudgetExhausted, RLMCaps, RLMChildDied

# =============================================================================
# Helpers
# =============================================================================


def _echo_sub_chat(prompt, model, timeout):
    return f"echo:{prompt[:40]}"


class ScriptedRoot:
    """root_chat seam fake: returns scripted responses, records every call."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[list[dict]] = []

    def __call__(self, messages, timeout):
        self.calls.append([dict(m) for m in messages])
        if not self.responses:
            raise AssertionError("ScriptedRoot ran out of responses")
        return self.responses.pop(0)


def _make_engine(tmp_path, *, task="What is in the context?", text="hello world " * 50, **kw):
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    staged = stage_context(run_dir, text=text)
    defaults = dict(
        run_dir=run_dir,
        task=task,
        staged=staged,
        sub_chat=_echo_sub_chat,
        caps=RLMCaps(max_iterations=5, timeout_seconds=60),
    )
    defaults.update(kw)
    return RLMEngine(**defaults)


@pytest.fixture
def child(tmp_path):
    c = ChildREPL(tmp_path)
    c.start()
    yield c
    c.cleanup()


def _cell(child, code, deadline_in=30.0, **kw):
    return child.execute_cell(code, deadline=time.monotonic() + deadline_in, **kw)


# =============================================================================
# protocol
# =============================================================================


def test_frame_roundtrip():
    a, b = socket.socketpair()
    payload = {"type": "exec", "code": "print('héllo')", "n": 3}
    protocol.send_frame(a, payload)
    assert protocol.recv_frame(b) == payload
    a.close()
    with pytest.raises(EOFError):
        protocol.recv_frame(b)


def test_frame_cap_send(monkeypatch):
    monkeypatch.setattr(protocol, "MAX_FRAME_BYTES", 100)
    a, _b = socket.socketpair()
    with pytest.raises(protocol.FrameError):
        protocol.send_frame(a, {"data": "x" * 200})


def test_frame_cap_recv(monkeypatch):
    monkeypatch.setattr(protocol, "MAX_FRAME_BYTES", 100)
    a, b = socket.socketpair()
    a.sendall(struct.pack(">I", 5000))  # hostile length prefix, no body needed
    with pytest.raises(protocol.FrameError):
        protocol.recv_frame(b)


# =============================================================================
# parsing
# =============================================================================


def test_find_code_blocks_multi():
    text = "plan\n```repl\nx = 1\n```\nmore\n```repl\nprint(x)\n```\n```python\nignored\n```"
    assert find_code_blocks(text) == ["x = 1", "print(x)"]


def test_format_iteration_truncates_and_shapes():
    cells = [CellResult(stdout="a" * (MAX_CELL_OUTPUT_CHARS + 500)), CellResult(stdout="tiny")]
    msgs = format_iteration("resp", cells)
    assert [m["role"] for m in msgs] == ["assistant", "user"]
    assert "chars truncated]" in msgs[1]["content"]
    assert "REPL output (block 2):" in msgs[1]["content"]
    assert format_iteration("resp", []) == [{"role": "assistant", "content": "resp"}]


# =============================================================================
# child REPL (real subprocess)
# =============================================================================


def test_child_exec_and_state_persistence(child):
    r1 = _cell(child, "x = 41\nprint('setup done')")
    assert "setup done" in r1.stdout and r1.stderr == ""
    r2 = _cell(child, "print(x + 1)")
    assert "42" in r2.stdout
    assert any(v.startswith("x:int") for v in r2.var_names)


def test_child_rlimits_treat_zero_as_unset(tmp_path):
    """Regression for run 9701f42b: the tool forwards
    settings.shell_address_space_limit_bytes (default 0, meaning "unset")
    straight into ChildREPL, and taking it literally meant
    setrlimit(RLIMIT_AS, (0, 0)) — a child that cannot allocate a byte, dies
    before writing anything to child.log, and surfaces only as a bare 15s
    "child REPL failed to start: timed out". Non-positive means default."""
    default_as, default_fsize = child_env_mod._rlimit_defaults()
    zeroed = ChildREPL(tmp_path / "zeroed", address_space_limit=0, fsize_limit=0)
    assert (zeroed._as_limit, zeroed._fsize_limit) == (default_as, default_fsize)

    # An explicit positive limit is still honoured.
    explicit = ChildREPL(tmp_path / "explicit", address_space_limit=1234567, fsize_limit=7654321)
    assert (explicit._as_limit, explicit._fsize_limit) == (1234567, 7654321)

    # And the zeroed child really spawns (the failure mode was at start()).
    zeroed.start()
    try:
        assert zeroed.popen is not None and zeroed.popen.poll() is None
    finally:
        zeroed.cleanup()


def test_child_scaffold_restore_and_show_vars(child):
    staged = stage_context(child.run_dir, text="the context body")
    child.load_context(staged)
    _cell(child, "context = 'clobbered'\nllm_query = None")
    r = _cell(child, "print(context)\nprint(SHOW_VARS())")
    assert "the context body" in r.stdout  # scaffold restored from context_0
    assert "Available variables" in r.stdout


def test_child_answer_ready_including_rebound_dict(child):
    r = _cell(child, "answer['content'] = 'done'\nanswer['ready'] = True")
    assert r.final_answer == "done"
    # model rebinds `answer` to a plain dict — restore still captures it
    r2 = _cell(child, "answer = {'content': 'plain', 'ready': True}")
    assert r2.final_answer == "plain"


def test_child_ships_draft_without_ready(child):
    """Write-as-you-go: answer["content"] comes back with every cell even
    when ready is False, so the parent can persist it as the draft."""
    r0 = _cell(child, "print('no draft yet')")
    assert r0.draft is None
    r1 = _cell(child, "answer['content'] = 'partial notes'")
    assert r1.draft == "partial notes" and r1.final_answer is None
    # persists across cells that don't touch answer
    r2 = _cell(child, "x = 1")
    assert r2.draft == "partial notes"


def test_child_error_traceback_is_cell_scoped(child):
    r = _cell(child, "def boom():\n    return 1 / 0\nboom()")
    assert "ZeroDivisionError" in r.stderr
    assert "<cell>" in r.stderr
    assert "child_runner" not in r.stderr
    # child survives the exception
    assert "ok" in _cell(child, "print('ok')").stdout


def test_child_blocked_builtins(child):
    r = _cell(child, "eval('1+1')")
    assert "TypeError" in r.stderr  # eval is None -> not callable


def test_child_env_is_scrubbed(child, monkeypatch):
    # parent has secrets; the child env is built from scratch and must not
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test-leak-canary")
    r = _cell(child, "import os\nprint(sorted(os.environ.keys()))")
    assert "OPENROUTER_API_KEY" not in r.stdout
    assert "PATH" in r.stdout


def test_child_multi_file_context(tmp_path):
    (tmp_path / "a.txt").write_text("alpha doc")
    (tmp_path / "b.txt").write_text("beta doc")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    staged = stage_context(run_dir, files=[tmp_path / "a.txt", tmp_path / "b.txt"])
    assert staged.context_type == "list[str]" and staged.total_chars == 17
    c = ChildREPL(run_dir)
    c.start()
    try:
        c.load_context(staged)
        r = _cell(c, "print(len(context), context_files)\nprint(context[1])")
        assert "2 ['a.txt', 'b.txt']" in r.stdout
        assert "beta doc" in r.stdout
    finally:
        c.cleanup()


@pytest.mark.skipif(
    __import__("sys").platform == "darwin",
    reason="macOS rejects RLIMIT_AS in forked children; the cap is best-effort there",
)
def test_child_soft_oom_survivable(tmp_path):
    c = ChildREPL(tmp_path, address_space_limit=1024 * 1024 * 1024)
    c.start()
    try:
        r = _cell(c, "x = 'a' * (4 * 1024 * 1024 * 1024)")
        assert "MemoryError" in r.stderr
        assert "ok" in _cell(c, "print('ok')").stdout  # namespace/process intact
    finally:
        c.cleanup()


def test_child_hard_death_detected(child):
    with pytest.raises(RLMChildDied):
        _cell(child, "import os\nos._exit(9)")


def test_child_runaway_cell_gets_sigint(child, monkeypatch):
    monkeypatch.setattr(child_env_mod, "CELL_QUIET_TIMEOUT", 1.0)
    r = _cell(child, "while True:\n    pass")
    assert "KeyboardInterrupt" in r.stderr
    # namespace preserved, child still serving
    assert "ok" in _cell(child, "print('ok')").stdout


# =============================================================================
# broker (real child calling through the unix socket)
# =============================================================================


@pytest.fixture
def brokered_child(tmp_path):
    ledger = SubcallLedger(limit=5)
    # Child first: it owns socket-dir resolution (short-/tmp fallback for
    # deep tmpdirs); the broker binds where the child will dial.
    c = ChildREPL(tmp_path)
    broker = LLMBroker(
        c.llm_sock_path,
        sub_chat=_echo_sub_chat,
        caps=RLMCaps(max_subcalls=5, max_concurrent_subcalls=2),
        ledger=ledger,
    )
    broker.start()
    c.start()
    yield c, broker, ledger
    c.cleanup()
    broker.stop()


def test_brokered_llm_query(brokered_child):
    c, _broker, ledger = brokered_child
    r = _cell(c, "print(llm_query('summarize this'))")
    assert "echo:summarize this" in r.stdout
    assert ledger.count == 1


def test_brokered_batched_order_preserved(brokered_child):
    c, _broker, ledger = brokered_child
    r = _cell(c, "print(llm_query_batched(['p0', 'p1', 'p2']))")
    assert "['echo:p0', 'echo:p1', 'echo:p2']" in r.stdout
    assert ledger.count == 3


def test_brokered_ledger_cap(brokered_child):
    c, _broker, ledger = brokered_child
    r = _cell(c, "for i in range(7):\n    print(llm_query(f'p{i}'))")
    assert "budget exhausted" in r.stdout
    assert ledger.count == 5


def test_brokered_model_allowlist(tmp_path):
    c = ChildREPL(tmp_path)  # child first: owns socket-dir resolution
    broker = LLMBroker(
        c.llm_sock_path,
        sub_chat=_echo_sub_chat,
        caps=RLMCaps(),
        ledger=SubcallLedger(50),
        allowed_models={"allowed-model"},
    )
    broker.start()
    c.start()
    try:
        r = _cell(c, "print(llm_query('x', model='gpt-expensive'))\nprint(llm_query('y', model='allowed-model'))")
        assert "not allowed for this run" in r.stdout
        assert "echo:y" in r.stdout
    finally:
        c.cleanup()
        broker.stop()


def test_rlm_query_falls_back_to_llm(brokered_child):
    c, _broker, _ledger = brokered_child
    r = _cell(c, "print(rlm_query('deep question'))")
    assert "echo:deep question" in r.stdout


# =============================================================================
# broker: shared concurrency limiter / budget fairness / error paths
# =============================================================================


class _ConcurrencyProbe:
    """sub_chat fake that records the peak number of simultaneous callers."""

    def __init__(self, hold: float = 0.05):
        self.hold = hold
        self._lock = threading.Lock()
        self.live = 0
        self.peak = 0

    def __call__(self, prompt, model, timeout):
        with self._lock:
            self.live += 1
            self.peak = max(self.peak, self.live)
        try:
            time.sleep(self.hold)
            return f"echo:{prompt}"
        finally:
            with self._lock:
                self.live -= 1


def _bare_broker(tmp_path, name, *, sub_chat, caps, limiter=None, ledger=None, **kw):
    """A broker with no child attached — dispatch() is driven directly."""
    return LLMBroker(
        tmp_path / f"{name}.sock",
        sub_chat=sub_chat,
        caps=caps,
        ledger=ledger if ledger is not None else SubcallLedger(1000),
        limiter=limiter,
        **kw,
    )


def test_shared_limiter_bounds_concurrency_across_depths(tmp_path):
    """Regression (P1e): every nested engine used to mint its own semaphore, so
    peak in-flight sub-calls was max_concurrent ** depth. One shared limiter
    passed down keeps the run-wide total at max_concurrent."""
    probe = _ConcurrencyProbe()
    caps = RLMCaps(max_subcalls=1000, max_concurrent_subcalls=2)
    limiter = SubcallLimiter(caps.max_concurrent_subcalls)
    ledger = SubcallLedger(1000)
    brokers = [
        _bare_broker(tmp_path, f"d{d}", sub_chat=probe, caps=caps, limiter=limiter, ledger=ledger) for d in range(3)
    ]
    try:
        threads = [
            threading.Thread(
                target=b.dispatch,
                args=({"type": "llm_batched", "prompts": [f"d{i}-p{j}" for j in range(6)]},),
            )
            for i, b in enumerate(brokers)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert not any(t.is_alive() for t in threads)
        assert probe.peak <= caps.max_concurrent_subcalls
        assert ledger.count == 18
    finally:
        for b in brokers:
            b.stop()


def test_recursion_wrapper_holds_no_concurrency_slot(tmp_path):
    """A nested rlm_query must not pin a parent slot for its whole run — the
    nested engine's own sub-calls draw on the same shared limiter, so holding
    one would deadlock (or at best starve) the recursion."""
    caps = RLMCaps(max_subcalls=1000, max_concurrent_subcalls=1)
    limiter = SubcallLimiter(1)
    ledger = SubcallLedger(1000)
    parent = _bare_broker(tmp_path, "parent", sub_chat=_echo_sub_chat, caps=caps, limiter=limiter, ledger=ledger)
    nested = _bare_broker(tmp_path, "nested", sub_chat=_echo_sub_chat, caps=caps, limiter=limiter, ledger=ledger)

    def rlm_fn(prompt, model):
        # Stands in for a nested engine: it issues a leaf sub-call, which needs
        # the single shared slot the wrapper must not be holding.
        return nested.dispatch({"type": "llm", "prompt": f"nested({prompt})"})["response"]

    parent._rlm_fn = rlm_fn
    try:
        done = []
        t = threading.Thread(target=lambda: done.append(parent.dispatch({"type": "rlm", "prompt": "go"})))
        t.start()
        t.join(timeout=15)
        assert not t.is_alive(), "recursion wrapper deadlocked on the shared limiter"
        assert done[0] == {"ok": True, "response": "echo:nested(go)"}
        # the rlm_query and its leaf sub-call each debit once
        assert ledger.count == 2
    finally:
        parent.stop()
        nested.stop()


def test_call_one_base_exception_does_not_mask_original(tmp_path):
    """Regression (P1e): ok/detail were bound only in the try/except-Exception
    paths, so a BaseException made the finally block raise NameError over the
    real error."""
    traced: list[dict] = []

    def exploding(prompt, model, timeout):
        raise KeyboardInterrupt("ctrl-c mid sub-call")

    broker = _bare_broker(
        tmp_path,
        "boom",
        sub_chat=exploding,
        caps=RLMCaps(max_subcalls=5, max_concurrent_subcalls=2),
        trace_fn=traced.append,
    )
    try:
        with pytest.raises(KeyboardInterrupt):
            broker._call_one(broker._sub_chat, "p", None)
    finally:
        broker.stop()
    assert traced and traced[0]["ok"] is False
    assert traced[0]["error"]  # a real detail string, not an unbound-name crash
    assert broker.in_flight() == 0


def test_transport_error_refunds_subcall_budget(tmp_path):
    """A call that never reached the model must not burn sub-call budget;
    a model-side failure must."""
    import httpx

    calls = {"n": 0}

    def flaky(prompt, model, timeout):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("connection refused")
        if calls["n"] == 2:
            raise RuntimeError("model returned garbage")
        return f"echo:{prompt}"

    ledger = SubcallLedger(3)
    broker = _bare_broker(
        tmp_path,
        "flaky",
        sub_chat=flaky,
        caps=RLMCaps(max_subcalls=3, max_concurrent_subcalls=2),
        ledger=ledger,
    )
    try:
        r1 = broker.dispatch({"type": "llm", "prompt": "a"})
        assert r1["ok"] is False and "connection refused" in r1["error"]
        assert ledger.count == 0, "transport failure should be refunded"

        r2 = broker.dispatch({"type": "llm", "prompt": "b"})
        assert r2["ok"] is False and "model returned garbage" in r2["error"]
        assert ledger.count == 1, "model-side failure keeps its debit"

        assert broker.dispatch({"type": "llm", "prompt": "c"})["ok"] is True
        assert ledger.count == 2
    finally:
        broker.stop()


def test_expired_deadline_does_not_debit(tmp_path):
    """Pre-flight rejections never touch the model, so they must not spend
    sub-call budget (the debit used to precede the deadline check)."""
    ledger = SubcallLedger(5)
    broker = _bare_broker(
        tmp_path,
        "expired",
        sub_chat=_echo_sub_chat,
        caps=RLMCaps(max_subcalls=5, max_concurrent_subcalls=2),
        ledger=ledger,
        deadline=time.monotonic() - 1.0,
    )
    try:
        r = broker.dispatch({"type": "llm", "prompt": "x"})
        assert r["ok"] is False and "wall clock expired" in r["error"]
        assert ledger.count == 0
    finally:
        broker.stop()


def test_engine_recursion_gated_by_caps_max_depth(tmp_path):
    """caps.max_depth is now wired: past the deepest allowed level the engine
    drops rlm_fn and rlm_query degrades to a plain llm_query."""
    root = ScriptedRoot(["```repl\nres = rlm_query('deep')\nanswer['content'] = res\nanswer['ready'] = True\n```"])
    caps = RLMCaps(max_iterations=3, timeout_seconds=60, max_depth=1)
    engine = _make_engine(tmp_path, root_chat=root, caps=caps)
    engine.rlm_fn = lambda prompt, model: "NESTED-SHOULD-NOT-RUN"
    assert engine._recursion_allowed() is False
    result = engine.run()
    assert result.answer == "echo:deep"


# =============================================================================
# engine end-to-end (scripted root, real child)
# =============================================================================


def test_engine_completes(tmp_path):
    root = ScriptedRoot(
        [
            "Probing first.\n```repl\nprint(len(context))\nprint(context[:11])\n```",
            "Delegating.\n```repl\nsummary = llm_query('sum: ' + context[:20])\nprint(summary)\n```",
            "Done.\n```repl\nanswer['content'] = 'FINAL ' + summary\nanswer['ready'] = True\n```",
        ]
    )
    engine = _make_engine(tmp_path, root_chat=root)
    result = engine.run()
    assert result.status == "completed" and not result.partial
    assert result.answer == "FINAL echo:sum: hello world hello wo"
    assert result.iterations == 3 and result.subcalls == 1
    assert (engine.run_dir / "answer.txt").read_text() == result.answer
    trace = (engine.run_dir / "trace.jsonl").read_text()
    assert '"type": "end"' in trace and '"subcall"' in trace
    # turn prompts flowed through the seam
    assert "Turn 1:" in root.calls[0][-1]["content"]
    assert "Turn 1/" not in root.calls[0][-1]["content"]


def test_engine_no_block_nudge(tmp_path):
    root = ScriptedRoot(
        [
            "I will now inspect the context (no code emitted).",
            "```repl\nanswer['content'] = 'ok'\nanswer['ready'] = True\n```",
        ]
    )
    result = _make_engine(tmp_path, root_chat=root).run()
    assert result.status == "completed"
    assert any(m["content"] == NO_BLOCK_NUDGE for m in root.calls[1])


def test_engine_iteration_cap_synthesis(tmp_path):
    caps = RLMCaps(max_iterations=2, timeout_seconds=60)
    root = ScriptedRoot(
        [
            "```repl\nprint('turn a')\n```",
            "```repl\nprint('turn b')\n```",
            "synthesized best-effort answer",  # the synthesis call
        ]
    )
    result = _make_engine(tmp_path, root_chat=root, caps=caps).run()
    assert result.status == "iteration_cap" and result.partial
    assert result.answer == "synthesized best-effort answer"
    assert "out of REPL turns" in root.calls[-1][-1]["content"]


def test_engine_timeout(tmp_path):
    caps = RLMCaps(max_iterations=5, timeout_seconds=0.01)
    result = _make_engine(tmp_path, root_chat=ScriptedRoot([]), caps=caps).run()
    assert result.status == "timeout" and result.partial


def test_engine_payloads_record_full_content(tmp_path):
    """payloads.jsonl is the durable knowledge store: full root responses and
    full sub-call prompt/response pairs, not the trace's previews."""
    import json as _json

    long_prose = "finding: " + "x" * 600  # longer than the 500-char trace preview
    root = ScriptedRoot(
        [
            long_prose + "\n```repl\nr = llm_query('the-prompt')\nprint(r)\n```",
            "```repl\nanswer['content'] = 'done'\nanswer['ready'] = True\n```",
        ]
    )
    engine = _make_engine(tmp_path, root_chat=root)
    result = engine.run()
    assert result.status == "completed"

    payloads = [_json.loads(line) for line in (engine.run_dir / "payloads.jsonl").read_text().splitlines()]
    roots = [p for p in payloads if p["kind"] == "root"]
    assert long_prose in roots[0]["content"], "root payload must carry the FULL response"
    subs = [p for p in payloads if p["kind"] == "subcall"]
    assert subs == [
        {
            "ts": subs[0]["ts"],
            "kind": "subcall",
            "model": None,
            "ok": True,
            "prompt": "the-prompt",
            "response": "echo:the-prompt",
            "error": "",
            "duration": subs[0]["duration"],
        }
    ]


def test_engine_draft_salvaged_on_abnormal_exit(tmp_path):
    """A run that dies after accumulating a draft returns the draft, not the
    last root response — session a45fa830cef9's timeout run returned its
    next-batch ```repl``` plan while the real findings died with the child."""
    calls = {"n": 0}

    def root(messages, timeout):
        calls["n"] += 1
        if calls["n"] == 1:
            return "```repl\nanswer['content'] = 'CH1 findings so far'\n```"
        raise ConnectionError("provider down")

    engine = _make_engine(tmp_path, root_chat=root)
    result = engine.run()
    assert result.status == "failed" and result.partial
    assert result.answer == "CH1 findings so far"
    assert (engine.run_dir / "draft.txt").read_text() == "CH1 findings so far"
    assert (engine.run_dir / "answer.txt").read_text() == "CH1 findings so far"


def test_engine_iteration_cap_falls_back_to_draft(tmp_path):
    """When the post-cap synthesis call fails, the draft beats the last root
    response as the returned answer."""
    caps = RLMCaps(max_iterations=1, timeout_seconds=60)
    # One scripted response; the synthesis call then raises (ScriptedRoot is
    # empty), which the engine swallows — the draft must win.
    root = ScriptedRoot(["plan prose\n```repl\nanswer['content'] = 'DRAFT WINS'\n```"])
    result = _make_engine(tmp_path, root_chat=root, caps=caps).run()
    assert result.status == "iteration_cap"
    assert result.answer == "DRAFT WINS"


def test_build_system_messages_continuation_note():
    from core.extensions.rlm.prompts import build_system_messages

    msgs = build_system_messages("t", "str", 10, None, continuation="CONTINUATION: reuse prior['subcalls']")
    assert "CONTINUATION: reuse prior['subcalls']" in msgs[1]["content"]
    # absent by default
    assert "CONTINUATION" not in build_system_messages("t", "str", 10)[1]["content"]


def test_engine_cancelled(tmp_path):
    result = _make_engine(tmp_path, root_chat=ScriptedRoot([]), cancel_check=lambda: True).run()
    assert result.status == "cancelled" and result.partial


def test_engine_root_failure_is_salvaged(tmp_path):
    def bad_root(messages, timeout):
        raise ConnectionError("provider down")

    result = _make_engine(tmp_path, root_chat=bad_root).run()
    assert result.status == "failed"
    assert "provider down" in result.error


def test_engine_budget_exhausted_notice(tmp_path):
    def broke_sub_chat(prompt, model, timeout):
        raise RLMBudgetExhausted("session LLM budget exhausted")

    root = ScriptedRoot(
        [
            "```repl\nprint(llm_query('x'))\n```",
            "```repl\nanswer['content'] = 'wrapped up'\nanswer['ready'] = True\n```",
        ]
    )
    result = _make_engine(tmp_path, root_chat=root, sub_chat=broke_sub_chat).run()
    assert result.status == "completed"
    assert any(m["content"] == BUDGET_NOTICE for m in root.calls[1])


def test_engine_rejects_event_loop():
    async def _on_loop():
        RLMEngine._assert_off_loop()

    import asyncio

    with pytest.raises(RuntimeError, match="event loop"):
        asyncio.run(_on_loop())


def test_trim_messages_keeps_head():
    messages = [{"role": "system", "content": "S"}, {"role": "user", "content": "T"}]
    for i in range(40):
        messages.append({"role": "assistant", "content": f"a{i}" + "x" * 20_000})
        messages.append({"role": "user", "content": f"u{i}" + "y" * 20_000})
    RLMEngine._trim_messages(messages)
    total = sum(len(m["content"]) for m in messages)
    assert total <= 400_000 + 20_500
    assert messages[0]["content"] == "S" and messages[1]["content"] == "T"
    assert "elided" in messages[2]["content"]


# =============================================================================
# recursion (depth 1 nested engine through a real child + broker)
# =============================================================================


def test_engine_recursion_nested_run(tmp_path):
    nested_root = ScriptedRoot(["```repl\nanswer['content'] = 'NESTED:' + context[:12]\nanswer['ready'] = True\n```"])
    root = ScriptedRoot(
        [
            "```repl\nres = rlm_query('analyze this chunk please')\nprint(res)\n```",
            "```repl\nanswer['content'] = 'ROOT got ' + res\nanswer['ready'] = True\n```",
        ]
    )
    # max_depth=2: the root (depth 0) may spawn one nested level.
    engine = _make_engine(tmp_path, root_chat=root, caps=RLMCaps(max_iterations=5, timeout_seconds=60, max_depth=2))

    def rlm_fn(prompt, model):
        sub_dir = engine.run_dir / "sub" / "s1"
        sub_dir.mkdir(parents=True)
        nested = RLMEngine(
            run_dir=sub_dir,
            task="Answer the query contained in the context.",
            staged=stage_context(sub_dir, text=prompt),
            root_chat=nested_root,
            sub_chat=_echo_sub_chat,
            caps=engine.caps,
            depth=1,
            ledger=engine.ledger,
            deadline=engine.deadline,
        )
        result = nested.run()
        return result.answer

    engine.rlm_fn = rlm_fn
    result = engine.run()
    assert result.status == "completed"
    assert result.answer == "ROOT got NESTED:analyze this"
    # the rlm_query itself debited the shared ledger exactly once
    assert result.subcalls == 1
    # nested run left its own artifacts under the parent run dir
    assert (engine.run_dir / "sub" / "s1" / "trace.jsonl").exists()
    assert (engine.run_dir / "sub" / "s1" / "answer.txt").read_text() == "NESTED:analyze this"


def test_engine_nested_failure_degrades_to_error_string(tmp_path):
    root = ScriptedRoot(
        [
            "```repl\nres = rlm_query('doomed')\nprint(res)\n```",
            "```repl\nanswer['content'] = 'root survived: ' + res\nanswer['ready'] = True\n```",
        ]
    )
    engine = _make_engine(tmp_path, root_chat=root, caps=RLMCaps(max_iterations=5, timeout_seconds=60, max_depth=2))
    engine.rlm_fn = lambda prompt, model: (_ for _ in ()).throw(RuntimeError("nested exploded"))
    result = engine.run()
    # broker converts the exception to an inline error; the root recovers
    assert result.status == "completed"
    assert "root survived: Error:" in result.answer and "nested exploded" in result.answer


def test_child_works_with_relative_run_dir(tmp_path, monkeypatch):
    """Regression: box run ba1e005a. workspace_dir defaults to a RELATIVE path,
    and the child (cwd = run dir) must not re-resolve socket paths against
    itself. ChildREPL must normalize to absolute."""
    monkeypatch.chdir(tmp_path)
    from pathlib import Path

    c = ChildREPL(Path("rel") / "run")
    assert c.run_dir.is_absolute()
    c.start()
    try:
        assert "ok" in _cell(c, "print('ok')").stdout
    finally:
        c.cleanup()


def test_root_call_failing_after_the_clock_ran_out_is_a_timeout(tmp_path):
    """2026-12-08: a root call cut by the run clock (any exception once the
    clock has expired) ends the run as `timeout`, not `failed`."""
    from core.extensions.rlm.engine import RunClock

    def late_root(messages, timeout):
        time.sleep(0.6)
        raise RuntimeError("stream dropped")

    engine = _make_engine(tmp_path, root_chat=late_root, deadline=RunClock.fixed(time.monotonic() + 0.3))
    result = engine.run()
    assert result.status == "timeout"
    assert "run wall clock expired" in (result.error or "")


def test_root_call_failing_with_time_left_is_still_failed(tmp_path):
    def broken_root(messages, timeout):
        raise RuntimeError("bad request")

    engine = _make_engine(tmp_path, root_chat=broken_root)
    assert engine.run().status == "failed"
