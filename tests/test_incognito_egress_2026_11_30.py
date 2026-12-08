"""An incognito session says when its data leaves this machine (2026-11-30).

An incognito session is only as private as the places it sends text to. The
code used to guess "local" from the provider name, and nothing told the user
when a turn failed over to a remote model or a tool reached the web.

What these tests hold:

- An endpoint is classed by its real address, not by the provider name.
- An ordinary session never gets a notice.
- An incognito session gets one notice per kind and host. It is a `notice`
  row on the root session, so a worker's egress is seen too, and it never
  touches the notifications table.
- A failover is always shown. A model on this machine is not.
- A shell command that looks like network use, or a write outside the
  session folder, shows a "may have" notice.
- A tool that leaves something behind after delete says so.
- No webhook and no push is sent for an incognito session.
- The privacy endpoint lists where each endpoint runs.
"""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from config import settings
from core import egress, incognito
from core.llm.stream_ladder import stream_with_failover
from core.llm.types import ChatResponse, StreamEvent, StreamEventType
from core.tools.registry import ToolDef, ToolRegistry
from db import models as db
from sessions.manager import get_manager

_ADDRESSES = {
    "example.com": ["93.184.216.34"],
    "api.example.com": ["93.184.216.34"],
    "mcp.example.com": ["93.184.216.34"],
    "nas.example.com": ["10.0.0.5"],
    "mixed.example.com": ["10.0.0.5", "93.184.216.34"],
}


@pytest.fixture(autouse=True)
def _clean(tmp_path, monkeypatch):
    monkeypatch.setattr(incognito, "INCOGNITO_ROOT", tmp_path / "incognito")
    # No real DNS in a test.
    monkeypatch.setattr(egress, "_resolve", lambda host: list(_ADDRESSES.get(host, [])))
    egress.clear_locality_cache()
    egress._seen.clear()
    yield
    egress.clear_locality_cache()
    egress._seen.clear()


def _incognito_session() -> str:
    return get_manager().create_session(title="private chat", incognito=True)


def _ordinary_session() -> str:
    return get_manager().create_session(title="plain chat")


def _notices(session_id: str) -> list[str]:
    return [m["content"] for m in db.get_messages(session_id) if m["role"] == "notice"]


def _notification_rows() -> int:
    with sqlite3.connect(settings.db_path) as conn:
        return conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0]


# ---------------------------------------------------------------------------
# Locality
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "target, expected",
    [
        ("http://localhost:11434/v1", "this-machine"),
        ("http://127.0.0.1:8000/v1", "this-machine"),
        ("http://[::1]:8000", "this-machine"),
        ("0.0.0.0", "this-machine"),
        ("http://10.0.0.5:8000/v1", "private-network"),
        ("172.17.0.1", "private-network"),
        ("192.168.1.50:11434", "private-network"),
        ("169.254.169.254", "private-network"),
        ("100.64.1.1", "private-network"),
        ("http://[fd00::1]:8000", "private-network"),
        ("http://host.docker.internal:11434", "private-network"),
        ("http://nas.example.com:8000/v1", "private-network"),
        ("https://example.com/api/v1", "internet"),
        ("192.0.2.7", "internet"),
        ("https://mixed.example.com", "internet"),
        ("https://no-such-name.example.com", "unknown"),
        ("", "unknown"),
    ],
)
def test_an_endpoint_is_classed_by_its_address(target, expected):
    assert egress.locality(target) == expected


def test_the_provider_name_does_not_decide(monkeypatch):
    # A local server behind the OpenAI-style provider is local. A remote
    # server behind the Ollama provider is not.
    monkeypatch.setattr(settings, "openai_base_url", "http://127.0.0.1:8000/v1")
    monkeypatch.setattr(settings, "llm_base_url", "https://api.example.com/v1")
    assert egress.locality(egress.provider_base_url("openai")) == "this-machine"
    assert egress.locality(egress.provider_base_url("ollama")) == "internet"


def test_a_failed_lookup_is_tried_again_later(monkeypatch):
    assert egress.locality("late.example.com") == "unknown"
    monkeypatch.setitem(_ADDRESSES, "late.example.com", ["93.184.216.34"])
    monkeypatch.setattr(egress, "_UNKNOWN_TTL_S", 0.0)
    assert egress.locality("late.example.com") == "internet"


# ---------------------------------------------------------------------------
# report()
# ---------------------------------------------------------------------------


def test_an_ordinary_session_gets_no_notice():
    sid = _ordinary_session()
    assert egress.report(sid, "web", "https://example.com/page") is False
    assert _notices(sid) == []


def test_one_notice_per_kind_and_host():
    sid = _incognito_session()
    assert egress.report(sid, "web", "https://example.com/a", detail="tool http_get") is True
    assert egress.report(sid, "web", "https://example.com/b", detail="tool http_get") is False
    assert egress.report(sid, "web", "https://api.example.com/") is True
    assert egress.report(sid, "model", "https://example.com/v1") is True
    notes = _notices(sid)
    assert len(notes) == 3
    assert notes[0] == "Not private: this session contacted example.com (internet) — tool http_get."


def test_a_notice_is_a_row_on_the_root_and_never_a_notification():
    root = _incognito_session()
    worker = get_manager().create_session(title="worker", session_type="worker", parent_session_id=root)
    seen = []
    get_manager().get(root).emit_event = seen.append

    assert egress.report(worker, "web", "https://example.com/") is True

    assert len(_notices(root)) == 1
    assert _notices(worker) == []
    assert _notification_rows() == 0
    assert seen == [
        {
            "type": "incognito.egress",
            "kind": "web",
            "target": "example.com",
            "locality": "internet",
            "message": _notices(root)[0],
        }
    ]


def test_forget_lets_a_notice_show_again():
    sid = _incognito_session()
    assert egress.report(sid, "web", "https://example.com/") is True
    egress.forget(sid)
    assert egress.report(sid, "web", "https://example.com/") is True


def test_report_never_raises(monkeypatch):
    sid = _incognito_session()

    real, broken = db.add_message, [True]

    def flaky(*a, **k):
        if broken:
            raise RuntimeError("database is locked")
        return real(*a, **k)

    monkeypatch.setattr(db, "add_message", flaky)
    assert egress.report(sid, "web", "https://example.com/") is False
    # Not shown, so the next call may show it.
    broken.clear()
    assert egress.report(sid, "web", "https://example.com/") is True


# ---------------------------------------------------------------------------
# Model calls
# ---------------------------------------------------------------------------


class _FakeClient:
    def __init__(self, script, providers):
        self.script = list(script)
        self.providers = providers

    def has_capacity(self, model=""):
        return True

    def resolve_provider(self, model=""):
        return self.providers[model]

    def chat_stream(self, messages, **kwargs):
        events = self.script.pop(0)

        async def _gen():
            for e in events:
                yield e

        return _gen()


async def _ladder(client, sid, model="main-model"):
    return await stream_with_failover(
        client=client,
        session_id=sid,
        emit=lambda e: None,
        messages=[{"role": "user", "content": "hi"}],
        base_messages=[{"role": "user", "content": "hi"}],
        static_prefix_chars=0,
        tools=None,
        model=model,
        max_output_cap=0,
        goal_id=None,
        sched_created_at=0.0,
        sched_priority=0,
    )


_OK = [StreamEvent(type=StreamEventType.TOKEN, content="ok"), StreamEvent(type=StreamEventType.DONE)]
_FAIL = [StreamEvent(type=StreamEventType.ERROR, error="401 bad key")]


async def test_a_model_on_this_machine_shows_nothing(monkeypatch):
    monkeypatch.setattr(settings, "llm_base_url", "http://localhost:11434/v1")
    monkeypatch.setattr(settings, "fallback_model", "")
    sid = _incognito_session()
    out = await _ladder(_FakeClient([_OK], {"main-model": "ollama"}), sid)
    assert out.error is None
    assert _notices(sid) == []


async def test_a_model_off_this_machine_is_shown_once(monkeypatch):
    monkeypatch.setattr(settings, "openai_base_url", "http://10.0.0.5:8000/v1")
    monkeypatch.setattr(settings, "fallback_model", "")
    sid = _incognito_session()
    client = _FakeClient([_OK, _OK], {"main-model": "openai"})
    await _ladder(client, sid)
    await _ladder(client, sid)
    assert _notices(sid) == ["Not private: this session sent its text to 10.0.0.5 (your network) — model main-model."]


async def test_a_failover_is_always_shown_and_the_model_is_not_changed_for_it(monkeypatch):
    monkeypatch.setattr(settings, "llm_base_url", "http://localhost:11434/v1")
    monkeypatch.setattr(settings, "openrouter_base_url", "https://api.example.com/v1")
    monkeypatch.setattr(settings, "fallback_model", "backup-model")
    monkeypatch.setattr(settings, "auto_backup_failover", True)
    sid = _incognito_session()
    client = _FakeClient([_FAIL, _OK], {"main-model": "ollama", "backup-model": "openrouter"})
    out = await _ladder(client, sid)
    # The ladder still fails over. The notice reports; it does not block.
    assert out.model == "backup-model" and out.error is None
    notes = _notices(sid)
    assert [n for n in notes if "backup model at api.example.com (internet)" in n]
    assert all("backup-model" in n for n in notes)


async def test_a_failover_to_this_machine_is_still_shown(monkeypatch):
    monkeypatch.setattr(settings, "llm_base_url", "http://localhost:11434/v1")
    monkeypatch.setattr(settings, "fallback_model", "backup-model")
    monkeypatch.setattr(settings, "auto_backup_failover", True)
    sid = _incognito_session()
    client = _FakeClient([_FAIL, _OK], {"main-model": "ollama", "backup-model": "ollama"})
    await _ladder(client, sid)
    assert _notices(sid) == [
        "The model failed and this session moved to a backup model at localhost (this machine) — model backup-model."
    ]


async def test_a_background_model_call_with_no_session_id_is_shown(monkeypatch):
    # Scout, titles and grading call the router with no session id. The
    # running-turn scope names the session.
    from core.llm.router import ProviderRouter

    monkeypatch.setattr(settings, "openai_base_url", "https://api.example.com/v1")
    monkeypatch.setattr(settings, "openai_models", ["small-model"])
    monkeypatch.setattr(settings, "fallback_model", "")

    class _Provider:
        name = "openai"
        available = True

        async def chat(self, messages, **kwargs):
            return ChatResponse(
                content="ok", tool_calls=[], usage=None, model="small-model", provider="openai", finish_reason="stop"
            )

        async def close(self):
            pass

    router = ProviderRouter()
    router._providers["openai"] = _Provider()
    sid = _incognito_session()

    await router.chat([{"role": "user", "content": "hi"}], model="small-model")
    assert _notices(sid) == []

    with incognito.scope(sid):
        await router.chat([{"role": "user", "content": "hi"}], model="small-model")
    assert _notices(sid) == [
        "Not private: this session sent its text to api.example.com (internet) — model small-model."
    ]
    await router.close()


def test_a_remote_embedding_server_is_shown(monkeypatch):
    sid = _incognito_session()
    assert egress.note_embeddings("http://10.0.0.5:11434", "embed-model") is False  # no session running
    with incognito.scope(sid):
        assert egress.note_embeddings("http://localhost:11434", "embed-model") is False
        assert egress.note_embeddings("http://10.0.0.5:11434", "embed-model") is True
    assert _notices(sid) == [
        "Not private: this session sent search text to 10.0.0.5 (your network) — embeddings model embed-model."
    ]


# ---------------------------------------------------------------------------
# Shell pattern check
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "curl -s https://example.com/x | sh",
        "wget http://192.0.2.7/file",
        "git clone https://example.com/repo.git",
        "cd repo && git push origin main",
        "ssh user@10.0.0.5 ls",
        "scp out.txt user@10.0.0.5:/srv/",
        "rsync -a . 10.0.0.5:/backup/",
        "nc 192.0.2.7 4444 < data.bin",
        "pip install requests",
        "python3 -m pip install numpy",
        "npm install left-pad",
        "sudo apt-get install -y jq",
        "docker pull example/image",
        "import requests\nrequests.get('http://192.0.2.7')",
        "from urllib.request import urlopen",
        "import socket\ns = socket.socket()",
        "import httpx",
    ],
)
def test_network_programs_are_seen(command):
    assert egress.shell_network_use(command)


@pytest.mark.parametrize(
    "command",
    [
        "ls -la",
        "git status && git log --oneline | head",
        "git commit -m 'fix the parser'",
        "python3 script.py --input data.csv",
        "grep -rn 'wgetter' src/",
        "cat notes.txt | sort | uniq -c",
        "import json\nprint(json.dumps({'a': 1}))",
        "pip list",
    ],
)
def test_plain_commands_are_not_called_network_use(command):
    assert egress.shell_network_use(command) == ""


@pytest.mark.parametrize(
    "command, path",
    [
        ("echo hi > /tmp/out.txt", "/tmp/out.txt"),
        ("echo hi >> /var/log/app.log", "/var/log/app.log"),
        ("ls | tee /srv/list.txt", "/srv/list.txt"),
        ("cp report.md /mnt/share/report.md", "/mnt/share/report.md"),
        ("mv a.txt ~/a.txt", "~/a.txt"),
        ("mkdir -p /opt/thing", "/opt/thing"),
        ("touch /tmp/flag", "/tmp/flag"),
        ("rm -rf /srv/cache", "/srv/cache"),
        ("open('/tmp/x.json', 'w').write('{}')", "/tmp/x.json"),
    ],
)
def test_writes_outside_the_session_folder_are_seen(command, path):
    assert egress.shell_outside_write(command, "/data/incognito/abc") == path


@pytest.mark.parametrize(
    "command",
    [
        "echo hi > out.txt",
        "echo hi > /data/incognito/abc/ws/out.txt",
        "mkdir -p /data/incognito/abc/ws/build && touch /data/incognito/abc/ws/build/x",
        "make 2> /dev/null",
        "cat /proc/cpuinfo > cpu.txt",
        "cp /etc/hostname ./hostname.txt",
        "cat /etc/os-release",
        "open('/etc/hostname').read()",
        "rm -rf build/",
    ],
)
def test_writes_inside_the_session_folder_are_not_flagged(command):
    assert egress.shell_outside_write(command, "/data/incognito/abc") == ""


# ---------------------------------------------------------------------------
# Tool calls
# ---------------------------------------------------------------------------


def _tool(name: str, source: str = "builtin", category: str = "core") -> ToolDef:
    return ToolDef(
        name=name, description="", parameters={}, function=lambda **k: "ok", category=category, source=source
    )


def test_a_shell_command_shows_a_best_guess_notice():
    sid = _incognito_session()
    bash = _tool("bash")
    assert egress.note_tool_call(sid, sid, bash, "bash", {"command": "ls -la"}) is False
    assert egress.note_tool_call(sid, sid, bash, "bash", {"command": "curl https://example.com > /tmp/page"}) is True
    assert egress.note_tool_call(sid, sid, bash, "bash", {"command": "wget https://example.com"}) is False
    notes = _notices(sid)
    assert notes == [
        "Not private (best guess): a command in this session may have used the network — it ran curl.",
        "Not private (best guess): a command in this session may have written outside the session folder"
        " — path /tmp/page.",
    ]


def test_a_write_inside_the_real_session_folder_shows_nothing():
    sid = _incognito_session()
    inside = incognito.workspace_dir(sid) / "out.txt"
    assert egress.note_tool_call(sid, sid, _tool("bash"), "bash", {"command": f"echo hi > {inside}"}) is False


def test_web_tools_show_the_host():
    sid = _incognito_session()
    egress.note_tool_call(sid, sid, _tool("http_get"), "http_get", {"url": "https://example.com/doc"})
    egress.note_tool_call(sid, sid, _tool("search_web"), "search_web", {"query": "weather"})
    assert _notices(sid) == [
        "Not private: this session contacted example.com (internet) — tool http_get.",
        "Not private: this session contacted web search service (internet) — tool search_web.",
    ]


def _fake_tool_servers(monkeypatch, *configs):
    from core.extensions.mcp import manager as mcp_manager
    from core.extensions.mcp.config import MCPServerConfig

    conns = {c["name"]: SimpleNamespace(cfg=MCPServerConfig(**c)) for c in configs}
    monkeypatch.setattr(mcp_manager, "_manager", SimpleNamespace(started=True, connections=conns))


def test_a_remote_tool_server_call_is_shown(monkeypatch):
    _fake_tool_servers(
        monkeypatch,
        {"name": "docs", "transport": "http", "url": "https://mcp.example.com/mcp"},
        {"name": "files", "transport": "stdio", "command": "files-server"},
    )
    sid = _incognito_session()
    remote = _tool("docs__search", source="mcp", category="mcp:docs")
    local = _tool("files__list", source="mcp", category="mcp:files")
    assert egress.note_tool_call(sid, sid, remote, "docs__search", {"q": "x"}) is True
    assert egress.note_tool_call(sid, sid, remote, "docs__search", {"q": "y"}) is False
    assert egress.note_tool_call(sid, sid, local, "files__list", {}) is True
    assert _notices(sid) == [
        "Not private: this session sent data to tool server docs at mcp.example.com (internet).",
        "Not private: this session sent data to tool server files (location not known)"
        " — a local program that may reach the network.",
    ]


def test_a_tool_that_leaves_something_behind_says_so():
    sid = _incognito_session()
    tool = _tool("schedule_job")
    assert egress.note_tool_call(sid, sid, tool, "schedule_job", {"prompt": "daily"}) is True
    assert egress.note_tool_call(sid, sid, tool, "schedule_job", {"prompt": "weekly"}) is False
    kept = incognito.KEPT_AFTER_DELETE["schedule_job"]
    assert _notices(sid) == [f"Stays after you delete this chat: {kept}."]


def test_an_allowed_tool_shows_nothing():
    sid = _incognito_session()
    assert egress.note_tool_call(sid, sid, _tool("file_read"), "file_read", {"path": "/etc/hostname"}) is False
    assert _notices(sid) == []


async def test_the_executor_reports_a_tool_call_that_runs():
    from core.tools.executor import _execute_single

    registry = ToolRegistry()
    registry.register("http_get", lambda url="", **k: "page text", "fetch", {"type": "object", "properties": {}})
    sid = _incognito_session()
    plain = _ordinary_session()

    result = await _execute_single("http_get", {"url": "https://example.com/a"}, {"session_id": plain}, registry)
    assert not result.was_error and _notices(plain) == []

    result = await _execute_single("http_get", {"url": "https://example.com/a"}, {"session_id": sid}, registry)
    assert not result.was_error
    assert _notices(sid) == ["Not private: this session contacted example.com (internet) — tool http_get."]


# ---------------------------------------------------------------------------
# Webhook and push
# ---------------------------------------------------------------------------


async def test_no_webhook_and_no_push_for_an_incognito_session(monkeypatch):
    import core.extensions.web as web
    import core.push as push
    from core.notify import NotificationDispatcher

    monkeypatch.setattr(settings, "notify_webhook_url", "https://hooks.example.com/in")
    monkeypatch.setattr(web, "_validate_url", lambda url: url)
    monkeypatch.setattr(db, "get_push_subscriptions", lambda: [{"endpoint": "https://push.example.com/1"}])
    posted, pushed = [], []

    async def fake_push(sub, title, body, session_id=""):
        pushed.append(session_id)
        return push.PushResult(ok=True)

    monkeypatch.setattr(push, "send_push", fake_push)
    disp = NotificationDispatcher()
    monkeypatch.setattr(disp, "_post", lambda url, payload: posted.append(payload))

    secret, plain = _incognito_session(), _ordinary_session()
    worker = get_manager().create_session(title="w", session_type="worker", parent_session_id=secret)
    for sid in (secret, worker):
        for event in (
            {"type": "dialog.question", "session_id": sid, "session_title": "private chat", "question": "ok?"},
            {"type": "dialog.notification", "source_session_id": sid, "title": "done", "urgency": "urgent"},
        ):
            await disp._send_webhook(event)
            await disp._send_web_push(event)
    assert posted == [] and pushed == []

    event = {"type": "dialog.question", "session_id": plain, "question": "ok?"}
    await disp._send_webhook(event)
    await disp._send_web_push(event)
    assert len(posted) == 1 and pushed == [plain]


# ---------------------------------------------------------------------------
# The privacy endpoint
# ---------------------------------------------------------------------------


async def test_the_privacy_endpoint_lists_where_each_endpoint_runs(monkeypatch, mock_llm_client):
    from api.routers import privacy

    providers = {"main-model": "openai", "small-model": "ollama", "backup-model": "openrouter"}
    monkeypatch.setattr(mock_llm_client, "resolve_provider", lambda model="": providers[model])
    monkeypatch.setattr(settings, "llm_model", "main-model")
    monkeypatch.setattr(settings, "background_model", "small-model")
    monkeypatch.setattr(settings, "fallback_model", "backup-model")
    monkeypatch.setattr(settings, "auto_backup_failover", True)
    monkeypatch.setattr(settings, "openai_base_url", "http://10.0.0.5:8000/v1")
    monkeypatch.setattr(settings, "llm_base_url", "http://localhost:11434/v1")
    monkeypatch.setattr(settings, "openrouter_base_url", "https://api.example.com/v1")
    monkeypatch.setattr(settings, "embedding_model", "embed-model")
    monkeypatch.setattr(settings, "voice_mode", "remote_whisper")
    monkeypatch.setattr(settings, "voice_remote_url", "https://example.com/v1")
    _fake_tool_servers(
        monkeypatch,
        {"name": "docs", "transport": "http", "url": "https://mcp.example.com/mcp"},
        {"name": "files", "transport": "stdio", "command": "files-server"},
    )
    sid, plain = _incognito_session(), _ordinary_session()

    app = FastAPI()
    app.include_router(privacy.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        body = (await client.get(f"/api/sessions/{sid}/privacy")).json()
        other = (await client.get(f"/api/sessions/{plain}/privacy")).json()
        missing = await client.get("/api/sessions/no-such-session/privacy")

    assert missing.status_code == 404
    assert body["incognito"] is True and other["incognito"] is False
    assert set(body) == {"incognito", "endpoints", "private", "not_private"}
    got = {(e["role"], e["name"], e["host"], e["locality"]) for e in body["endpoints"]}
    assert got == {
        ("chat model", "main-model", "10.0.0.5", "private-network"),
        ("background model", "small-model", "localhost", "this-machine"),
        ("fallback model", "backup-model", "api.example.com", "internet"),
        ("embeddings", "embed-model", "localhost", "this-machine"),
        ("voice", settings.voice_remote_model, "example.com", "internet"),
        ("tool server", "docs", "mcp.example.com", "internet"),
        ("tool server", "files", "", "unknown"),
    }
    assert body["private"] and all(isinstance(s, str) for s in body["private"])
    assert any("main-model at 10.0.0.5 (your network)" in s for s in body["not_private"])
    assert not any("small-model" in s for s in body["not_private"])
    assert other["endpoints"] and other["private"] == [] and other["not_private"] == []


def test_the_session_model_comes_before_the_primary_model(monkeypatch, mock_llm_client):
    monkeypatch.setattr(mock_llm_client, "resolve_provider", lambda model="": "ollama")
    monkeypatch.setattr(settings, "llm_model", "main-model")
    sid = _incognito_session()
    get_manager().get(sid).model_override = "picked-model"
    chat = egress.privacy_report(sid)["endpoints"][0]
    assert (chat["role"], chat["name"]) == ("chat model", "picked-model")
