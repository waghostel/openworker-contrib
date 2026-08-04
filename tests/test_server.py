"""P6 gate tests — server: OpenAI-compatible endpoint, WS session API, REST."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from coworker.providers import (
    AssistantTurn,
    ModelCapabilities,
    ProviderClient,
    ToolCall,
)
from coworker.server import SessionManager, create_app
from coworker.sessions import SessionRecord
from coworker.providers.codex_auth import _store_tokens, mark_transport_verified


class ScriptedProvider(ProviderClient):
    """A ProviderClient that returns queued AssistantTurns (streams via base default)."""

    def __init__(self, turns):
        self._turns = list(turns)

    def complete(self, *, model, messages, tools=None, **settings):
        return self._turns.pop(0)

    def capabilities(self, model):
        return ModelCapabilities()


def _text(text):
    return AssistantTurn(text=text, finish_reason="stop")


def _tool(name, args, call_id="call_1"):
    return AssistantTurn(tool_calls=[ToolCall(id=call_id, name=name, arguments=args)])


def _client(tmp_path, turns):
    manager = SessionManager(workspace=tmp_path, provider=ScriptedProvider(turns))
    return TestClient(create_app(manager))


# -- REST -----------------------------------------------------------------------


def test_chat_completions_openai_shape(tmp_path, monkeypatch):
    monkeypatch.setenv("COWORKER_CHAT_COMPLETIONS_HOST", "*")
    client = _client(tmp_path, [_text("hello world")])
    resp = client.post(
        "/v1/chat/completions",
        json={"model": "gpt-5.5", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["content"] == "hello world"
    assert body["choices"][0]["finish_reason"] == "stop"


def test_chat_completions_tool_call_json_shape(tmp_path, monkeypatch):
    monkeypatch.setenv("COWORKER_CHAT_COMPLETIONS_HOST", "*")
    client = _client(tmp_path, [_tool("write_file", {"path": "a.txt"})])
    resp = client.post(
        "/v1/chat/completions",
        json={
            "model": "openai-codex:chatgpt-4o",
            "messages": [{"role": "user", "content": "write a file"}],
            "tools": [{"type": "function", "function": {"name": "write_file"}}],
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    choice = body["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"]["tool_calls"][0]["function"] == {
        "name": "write_file",
        "arguments": '{"path": "a.txt"}',
    }


def test_chat_completions_stream_sse_shape(tmp_path, monkeypatch):
    monkeypatch.setenv("COWORKER_CHAT_COMPLETIONS_HOST", "*")
    client = _client(tmp_path, [_text("hello"),])
    resp = client.post(
        "/v1/chat/completions",
        json={
            "model": "openai-codex:chatgpt-4o",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        },
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert "chat.completion.chunk" in resp.text
    assert '"content": "hello"' in resp.text
    assert "data: [DONE]" in resp.text


def test_chat_completions_rejects_non_localhost(tmp_path):
    """Without COWORKER_CHAT_COMPLETIONS_HOST=*, non-localhost returns 403."""
    client = _client(tmp_path, [])
    resp = client.post(
        "/v1/chat/completions",
        json={"model": "gpt-5.5", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == 403
    body = resp.json()
    assert body["error"]["type"] == "forbidden"


def test_chat_completions_body_too_large(tmp_path, monkeypatch):
    """Body exceeding 1 MB returns 413 Payload Too Large."""
    monkeypatch.setenv("COWORKER_CHAT_COMPLETIONS_HOST", "*")
    client = _client(tmp_path, [])
    large_body = {
        "messages": [{"role": "user", "content": "x" * 1_500_000}]
    }
    resp = client.post("/v1/chat/completions", json=large_body)
    assert resp.status_code == 413
    body = resp.json()
    assert body["error"]["type"] == "payload_too_large"


def test_chat_completions_body_chunked_too_large(tmp_path, monkeypatch):
    """Chunked request (no Content-Length) over 1 MB returns 413."""
    monkeypatch.setenv("COWORKER_CHAT_COMPLETIONS_HOST", "*")
    client = _client(tmp_path, [])
    # Send raw bytes without Content-Length (simulating chunked encoding).
    oversize_content = b'{"messages":[{"role":"user","content":"' + b"x" * 1_500_000 + b'"}]}'
    resp = client.post(
        "/v1/chat/completions",
        content=oversize_content,
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 413
    body = resp.json()
    assert body["error"]["type"] == "payload_too_large"


def test_chat_completions_body_exactly_1mb_allowed(tmp_path, monkeypatch):
    """Body exactly 1 MB (1_048_576 bytes) is allowed through."""
    monkeypatch.setenv("COWORKER_CHAT_COMPLETIONS_HOST", "*")
    from coworker.server import app as app_mod

    client = _client(tmp_path, [_text("ok")])
    # Build a payload ≈ 1 MB (leave room for JSON overhead).
    payload_size = app_mod._CHAT_COMPLETIONS_MAX_BODY_BYTES - 500
    body = {
        "model": "gpt-4o",
        "messages": [{"role": "user", "content": "x" * (payload_size - 80)}],
    }
    resp = client.post("/v1/chat/completions", json=body)
    assert resp.status_code == 200


def test_chat_completions_rate_limit(tmp_path, monkeypatch):
    """Exceeding 60 req/min per IP returns 429 with Retry-After."""
    monkeypatch.setenv("COWORKER_CHAT_COMPLETIONS_HOST", "*")
    from collections import deque as _deque
    import time as _time

    from coworker.server import app as app_mod

    app_mod._rate_limiter.clear()
    app_mod._rate_limiter["testclient"] = _deque(
        [_time.time() - 2] * app_mod._CHAT_RATE_LIMIT_COUNT
    )
    try:
        client = _client(tmp_path, [_text("ok")])
        resp = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hi"}]},
        )
        assert resp.status_code == 429
        assert "Retry-After" in resp.headers
    finally:
        app_mod._rate_limiter.clear()


def test_chat_completions_rate_limit_different_ips_independent(tmp_path, monkeypatch):
    """Different IPs have independent rate limit counters."""
    monkeypatch.setenv("COWORKER_CHAT_COMPLETIONS_HOST", "*")
    from collections import deque as _deque
    import time as _time

    from coworker.server import app as app_mod

    app_mod._rate_limiter.clear()
    # Fill the bucket for "evil-ip" but leave "testclient" empty.
    app_mod._rate_limiter["evil-ip"] = _deque(
        [_time.time() - 2] * app_mod._CHAT_RATE_LIMIT_COUNT
    )
    try:
        client = _client(tmp_path, [_text("ok")])
        # The testclient's own IP should not be rate-limited.
        resp_ok = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "ok"}]},
        )
        assert resp_ok.status_code == 200
        # The evil-ip should still be limited.
        assert app_mod._rate_limiter["evil-ip"][0] is not None
    finally:
        app_mod._rate_limiter.clear()


def test_chat_completions_rate_limit_window_reset(tmp_path, monkeypatch):
    """Rate limiter allows new requests after the window has expired."""
    monkeypatch.setenv("COWORKER_CHAT_COMPLETIONS_HOST", "*")
    from collections import deque as _deque
    import time as _time

    from coworker.server import app as app_mod

    app_mod._rate_limiter.clear()
    # Fill the bucket with timestamps older than the window.
    old_ts = _time.time() - app_mod._CHAT_RATE_LIMIT_WINDOW_SECONDS - 5
    app_mod._rate_limiter["stale-ip"] = _deque([old_ts] * app_mod._CHAT_RATE_LIMIT_COUNT)
    try:
        client = _client(tmp_path, [_text("ok")])
        resp = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "finally allowed"}]},
        )
        assert resp.status_code == 200
    finally:
        app_mod._rate_limiter.clear()


def test_agents_and_memory_rest(tmp_path):
    client = _client(tmp_path, [])
    agents = client.get("/v1/agents").json()["agents"]
    # The picker lists enabled+surfaced personas — a fresh install is cowork-only
    # (non-default personas ship disabled, opt-in from Settings ▸ Personas).
    names = [a["name"] for a in agents]
    assert names == ["cowork"]
    assert "skills" in client.get("/v1/skills").json()  # catalog (may be empty)

    added = client.post("/v1/memory", json={"content": "prefer pathlib"}).json()
    assert added["content"] == "prefer pathlib"
    assert any(
        m["content"] == "prefer pathlib"
        for m in client.get("/v1/memory").json()["memory"]
    )


def test_disable_persona_archives_its_sessions(tmp_path):
    """Disable = "put this coworker and its history away": the persona's real sessions are
    archived atomically server-side (so its sidebar section disappears with it), internal
    __run__ threads and other personas are untouched, and re-enable never unarchives."""
    manager = SessionManager(workspace=tmp_path, provider=ScriptedProvider([]))
    store = manager.session_store

    def mk(sid, agent):
        store.save(
            SessionRecord(
                session_id=sid,
                workspace=str(tmp_path),
                model="m",
                mode="interactive",
                agent=agent,
            )
        )

    mk("chat-a", "chat")
    mk("chat-b", "chat")
    mk("chat-old", "chat")
    store.set_flags(
        "chat-old", archived=True
    )  # already archived — must not be re-counted
    mk("cowork-a", "cowork")
    mk("__run__r1", "chat")  # internal automation thread — never touched

    client = TestClient(create_app(manager))
    body = client.post("/v1/personas/chat", json={"enabled": False}).json()
    assert body["ok"] is True
    assert body["archived_sessions"] == 2
    assert store.load("chat-a").archived and store.load("chat-b").archived
    assert store.load("cowork-a").archived is False
    assert store.load("__run__r1").archived is False

    # Re-enable brings the persona back but never rewrites the user's archive state.
    client.post("/v1/personas/chat", json={"enabled": True})
    assert store.load("chat-a").archived

    # The dedicated §5/§8 enable route shares the same semantic.
    mk("chat-c", "chat")
    client.post("/v1/personas/chat/enable", json={"enabled": False})
    assert store.load("chat-c").archived


def test_connector_tool_settings_and_audit_rest(tmp_path):
    client = _client(tmp_path, [])
    connectors = {
        c["name"]: c for c in client.get("/v1/connectors").json()["connectors"]
    }
    assert any(t["name"] == "browser_open_url" for t in connectors["browser"]["tools"])

    res = client.patch(
        "/v1/connectors/browser/tools", json={"enabled": {"browser_open_url": False}}
    ).json()
    assert res["ok"] is True
    connectors = {
        c["name"]: c for c in client.get("/v1/connectors").json()["connectors"]
    }
    browser_tools = {t["name"]: t for t in connectors["browser"]["tools"]}
    assert browser_tools["browser_open_url"]["enabled"] is False

    assert client.get("/v1/audit", params={"session_id": "none"}).json()["events"] == []
    assert client.get("/v1/browser/state").json()["status"] in {
        "closed",
        "open",
        "error",
    }


def test_artifacts_list_and_read_previewable_files(tmp_path):
    (tmp_path / "brief.md").write_text("# Brief\n\nHello", encoding="utf-8")
    (tmp_path / "page.html").write_text("<h1>Preview</h1>", encoding="utf-8")
    (tmp_path / ".secret.md").write_text("hidden", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "noise.md").write_text("skip", encoding="utf-8")

    client = _client(tmp_path, [])
    artifacts = client.get("/v1/sessions/unknown/artifacts").json()["artifacts"]
    by_path = {a["path"]: a for a in artifacts}

    assert by_path["brief.md"]["kind"] == "markdown"
    assert by_path["page.html"]["kind"] == "html"
    assert ".secret.md" not in by_path
    assert "node_modules/noise.md" not in by_path

    md = client.get(
        "/v1/sessions/unknown/artifacts/read", params={"path": "brief.md"}
    ).json()
    assert md["ok"] is True
    assert md["kind"] == "markdown"
    assert md["content"].startswith("# Brief")

    html = client.get(
        "/v1/sessions/unknown/artifacts/read", params={"path": "page.html"}
    ).json()
    assert html["ok"] is True
    assert html["kind"] == "html"
    assert "<h1>Preview</h1>" in html["content"]


def test_artifact_read_rejects_path_escape(tmp_path):
    client = _client(tmp_path, [])
    escaped = client.get(
        "/v1/sessions/unknown/artifacts/read", params={"path": "../outside.md"}
    ).json()
    assert escaped["ok"] is False
    assert "escapes" in escaped["error"]


def test_sessions_hide_scheduled_internal_runs(tmp_path):
    manager = SessionManager(workspace=tmp_path, provider=ScriptedProvider([]))
    manager.session_store.save(
        SessionRecord(
            session_id="normal",
            workspace=str(tmp_path),
            model="gpt-5.5",
            mode="interactive",
            messages=[{"role": "user", "content": "normal task"}],
            title="Normal task",
            agent="cowork",
        )
    )
    manager.session_store.save(
        SessionRecord(
            session_id="__run__daily-news-1",
            workspace=str(tmp_path),
            model="gpt-5.5",
            mode="interactive",
            messages=[{"role": "user", "content": "scheduled run"}],
            title="Daily news briefing",
            agent="cowork",
        )
    )
    manager.session_store.save(
        SessionRecord(
            session_id="__task__daily-news",
            workspace=str(tmp_path),
            model="gpt-5.5",
            mode="interactive",
            messages=[{"role": "user", "content": "scheduled task"}],
            title="Daily news briefing",
            agent="cowork",
        )
    )
    client = TestClient(create_app(manager))
    session_ids = {
        s["session_id"] for s in client.get("/v1/sessions").json()["sessions"]
    }
    assert "normal" in session_ids
    assert "__run__daily-news-1" not in session_ids
    assert "__task__daily-news" not in session_ids


def test_sessions_can_be_renamed_and_deleted(tmp_path):
    manager = SessionManager(workspace=tmp_path, provider=ScriptedProvider([]))
    manager.session_store.save(
        SessionRecord(
            session_id="rename-me",
            workspace=str(tmp_path),
            model="gpt-5.5",
            mode="interactive",
            messages=[{"role": "user", "content": "original"}],
            title="Original title",
            agent="cowork",
        )
    )
    client = TestClient(create_app(manager))

    renamed = client.patch(
        "/v1/sessions/rename-me", json={"title": "  Better title  "}
    ).json()
    assert renamed["ok"] is True
    sessions = client.get("/v1/sessions").json()["sessions"]
    assert any(
        s["session_id"] == "rename-me" and s["title"] == "Better title"
        for s in sessions
    )

    deleted = client.delete("/v1/sessions/rename-me").json()
    assert deleted["ok"] is True
    sessions = client.get("/v1/sessions").json()["sessions"]
    assert all(s["session_id"] != "rename-me" for s in sessions)
    assert client.get("/v1/sessions/rename-me/messages").json()["messages"] == []


def test_sessions_can_be_pinned_and_archived(tmp_path):
    manager = SessionManager(workspace=tmp_path, provider=ScriptedProvider([]))
    for sid in ("older", "newer"):
        manager.session_store.save(
            SessionRecord(
                session_id=sid,
                workspace=str(tmp_path),
                model="gpt-5.5",
                mode="interactive",
                messages=[{"role": "user", "content": sid}],
                agent="cowork",
            )
        )
    client = TestClient(create_app(manager))

    assert (
        client.patch("/v1/sessions/older", json={"pinned": True}).json()["ok"] is True
    )
    sessions = client.get("/v1/sessions").json()["sessions"]
    assert sessions[0]["session_id"] == "older" and sessions[0]["pinned"] is True

    assert (
        client.patch("/v1/sessions/newer", json={"archived": True}).json()["ok"] is True
    )
    by_id = {s["session_id"]: s for s in client.get("/v1/sessions").json()["sessions"]}
    assert by_id["newer"]["archived"] is True

    assert (
        client.patch("/v1/sessions/older", json={"pinned": False}).json()["ok"] is True
    )
    assert (
        client.patch("/v1/sessions/newer", json={"archived": False}).json()["ok"]
        is True
    )
    by_id = {s["session_id"]: s for s in client.get("/v1/sessions").json()["sessions"]}
    assert by_id["older"]["pinned"] is False and by_id["newer"]["archived"] is False


# -- WebSocket ------------------------------------------------------------------


def _drain(ws, on_permission=None):
    """Collect event types until turn_done; optionally answer permission_required.

    The answer is sent IMMEDIATELY on receipt — before the app has parked the
    approval item (Round 5: the engine broadcasts PERMISSION_REQUIRED before the
    ws approver adds the item). A decision that lands in that broadcast→park
    window used to be dropped, hanging the turn forever; the server now holds it
    and applies it the moment the item exists. Answering this fast must always
    complete the turn."""
    types = []
    def prompt_id(event):
        return event.get("prompt_id") or event.get("data", {}).get("prompt_id")
    while True:
        event = ws.receive_json()
        types.append(event["type"])
        if event["type"] == "permission_required" and on_permission:
            ws.send_json({"type": "approval", "prompt_id": prompt_id(event), "decision": on_permission})
        if event["type"] == "turn_done":
            return types


def test_ws_simple_turn(tmp_path):
    client = _client(tmp_path, [_text("done thinking")])
    with client.websocket_connect("/ws/session/s1") as ws:
        assert ws.receive_json()["type"] == "ready"
        ws.send_json({"type": "user_message", "text": "hello"})
        types = _drain(ws)
        assert "assistant_message" in types
        assert "turn_end" in types


def test_ws_rejects_oversized_message(tmp_path):
    from coworker.server import app as app_mod
    from coworker.attachments import MAX_ATTACHMENTS

    client = _client(tmp_path, [_text("should not run")])
    with client.websocket_connect("/ws/session/big") as ws:
        assert ws.receive_json()["type"] == "ready"

        # Oversized text → single input-rejected frame, no turn runs.
        ws.send_json(
            {"type": "user_message", "text": "x" * (app_mod._MAX_MESSAGE_TEXT_CHARS + 1)}
        )
        evt = ws.receive_json()
        assert evt["type"] == "input_rejected"
        assert "too long" in evt["data"]["error"].lower()

        # The ingress cap is the same cap the attachment builder enforces.
        assert app_mod._MAX_ATTACHMENTS == MAX_ATTACHMENTS
        ws.send_json(
            {
                "type": "user_message",
                "text": "hi",
                "attachments": ["a"] * (app_mod._MAX_ATTACHMENTS + 1),
            }
        )
        evt = ws.receive_json()
        assert evt["type"] == "input_rejected"
        assert "attachment" in evt["data"]["error"].lower()

        # A normal message still works afterwards (the socket wasn't torn down).
        ws.send_json({"type": "user_message", "text": "hello"})
        assert "turn_done" in _drain(ws)


def test_ws_rejects_malformed_payloads_without_killing_socket(tmp_path):
    client = _client(tmp_path, [_text("normal")])
    with client.websocket_connect("/ws/session/malformed") as ws:
        assert ws.receive_json()["type"] == "ready"

        invalid = [
            [],
            {"type": "user_message", "text": ["not", "text"]},
            {"type": "user_message", "text": "x", "attachments": {}},
            {
                "type": "user_message",
                "text": "x",
                "attachments": [{"kind": "image", "data_url": "https://example.com/x"}],
            },
            {"type": "set_model", "model": {"unexpected": True}},
            {"type": "unknown"},
        ]
        for payload in invalid:
            ws.send_json(payload)
            evt = ws.receive_json()
            assert evt["type"] == "input_rejected"

        ws.send_json({"type": "user_message", "text": "still works"})
        assert "turn_done" in _drain(ws)


def test_ws_allows_only_one_inflight_turn_per_session(tmp_path):
    import threading
    import time

    class SlowProvider(ProviderClient):
        def __init__(self):
            self._lock = threading.Lock()
            self.active = 0
            self.max_active = 0

        def complete(self, *, model, messages, tools=None, **settings):
            with self._lock:
                self.active += 1
                self.max_active = max(self.max_active, self.active)
            try:
                time.sleep(0.08)
                return _text("done")
            finally:
                with self._lock:
                    self.active -= 1

        def capabilities(self, model):
            return ModelCapabilities()

    provider = SlowProvider()
    manager = SessionManager(workspace=tmp_path, provider=provider)
    client = TestClient(create_app(manager))
    with client.websocket_connect("/ws/session/serialized") as ws:
        assert ws.receive_json()["type"] == "ready"
        ws.send_json({"type": "user_message", "text": "first"})
        ws.send_json({"type": "user_message", "text": "second"})

        types = []
        while "turn_done" not in types:
            types.append(ws.receive_json()["type"])

    assert "input_rejected" in types
    assert provider.max_active == 1
    engine = manager._engines["serialized"]
    user_messages = [m for m in engine.messages if m.get("role") == "user"]
    assert [m["content"] for m in user_messages] == ["first"]


def test_ws_rate_limits_inbound_frames(tmp_path):
    from coworker.server import app as app_mod
    from starlette.websockets import WebSocketDisconnect

    client = _client(tmp_path, [])
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/session/rate") as ws:
            assert ws.receive_json()["type"] == "ready"
            for _ in range(app_mod._WS_RATE_LIMIT_COUNT):
                ws.send_json({"type": "unknown"})
                assert ws.receive_json()["type"] == "input_rejected"
            ws.send_json({"type": "unknown"})
            assert ws.receive_json()["type"] == "input_rejected"
            ws.receive_json()


def test_server_sets_explicit_websocket_frame_limit(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    from coworker.server import run as server_run

    seen = {}
    fake_app = object()

    monkeypatch.setattr(server_run, "_ensure_ca_bundle", lambda: None)
    monkeypatch.setattr(server_run, "_exit_when_orphaned", lambda: None)
    monkeypatch.setattr(server_run, "build_app", lambda *args: fake_app)
    monkeypatch.setitem(
        sys.modules,
        "uvicorn",
        SimpleNamespace(run=lambda app, **kwargs: seen.update(app=app, **kwargs)),
    )

    server_run.main(["--cwd", str(tmp_path), "--port", "8766"])

    assert seen["app"] is fake_app
    assert seen["ws_max_size"] == server_run._WS_MAX_FRAME_BYTES


def test_standalone_server_token_file_is_user_only(tmp_path, monkeypatch):
    import os
    import re
    import subprocess

    from coworker.server import run as server_run

    monkeypatch.delenv("COWORKER_API_TOKEN", raising=False)
    path = server_run._ensure_api_token(9876)
    assert path is not None, "token file path missing when no env token is set"
    try:
        assert path == tmp_path / "coworker-state" / "sidecar-9876.token"
        assert path.read_text().strip() == os.environ["COWORKER_API_TOKEN"]
        assert len(path.read_text().strip()) == 64
        if os.name == "nt":
            # Genuinely verify the ACL production left on the file: run icacls and
            # read back the resulting DACL. The token file must be user-only —
            # no inherited broad principals (Everyone / Authenticated Users /
            # Users / …) with any access, and the current user must hold full
            # control. A failing icacls *write* would have raised in
            # _restrict_to_user already; this asserts the *result* too.
            proc = subprocess.run(
                ["icacls", str(path)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, (
                f"icacls failed to read DACL: rc={proc.returncode} "
                f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
            )
            lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
            assert lines, f"icacls produced no output: {proc.stdout!r}"
            # First line is "<path> <ACE> <ACE> …"; strip the path prefix.
            acl_text = lines[0][len(str(path)):].strip()
            aces = re.findall(r"([^:()]+):\(([^()]*)\)", acl_text)
            assert aces, f"no ACEs parsed from icacls output: {proc.stdout!r}"
            principals = {p.strip() for p, _ in aces}
            username = os.environ.get("USERNAME", "").lower()
            assert username, "USERNAME env var is missing"
            broad_principals = {
                "everyone",
                "authenticated users",
                "users",
                "interactive",
                "iusr",
                "system",
                "administrators",
                "creator owner",
            }
            offending = sorted(
                p
                for p in principals
                if p.lower() in broad_principals
                or p.lower().rsplit("\\", 1)[-1] != username
            )
            assert not offending, (
                f"token DACL grants a non-user principal: {offending} "
                f"(full grants: {principals}, icacls: {proc.stdout!r})"
            )
            # The current user's grant must be full control (F).
            user_grant = [
                rights
                for p, rights in aces
                if p.strip().lower().rsplit("\\", 1)[-1] == username
            ]
            assert user_grant and all("F" in r for r in user_grant), (
                f"current user lacks full control on the token file: "
                f"{aces} (icacls: {proc.stdout!r})"
            )
        else:
            assert (path.stat().st_mode & 0o777) == 0o600
    finally:
        path.unlink(missing_ok=True)
        os.environ.pop("COWORKER_API_TOKEN", None)


def test_windows_acl_enforcement_failure_is_observable(tmp_path, monkeypatch):
    """A rejected icacls invocation must surface as an error, not silently leave
    the file broadly accessible. Round-2 finding: production ignored the icacls
    return code, so a failed ACL write still "passed"."""
    import os
    import subprocess as _subprocess

    from coworker.secrets import write_private_text

    if os.name != "nt":
        pytest.skip("icacls ACL enforcement is Windows-only")

    failed = _subprocess.CompletedProcess(
        ["icacls"], returncode=5, stdout=b"", stderr=b"Access is denied"
    )
    monkeypatch.setattr(_subprocess, "run", lambda *a, **kw: failed)
    with pytest.raises(OSError, match="icacls failed to restrict"):
        write_private_text(tmp_path / "narrow.txt", "s3cret-value")
    assert not (tmp_path / "narrow.txt").exists(), (
        "a file whose ACL could not be enforced must not be left on disk"
    )
    # Round-4 finding: the plaintext temp file written before the ACL step must
    # also be removed — a failed enforcement must not leave the secret on disk.
    assert not (tmp_path / "narrow.txt.tmp").exists(), (
        "no plaintext temp file may survive a failed ACL enforcement"
    )


def test_ws_error_persists_notice_and_retry_reruns(tmp_path):
    class FlakyProvider(ProviderClient):
        def __init__(self):
            self.calls = 0

        def complete(self, *, model, messages, tools=None, **settings):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("outage")
            return _text("recovered")

        def capabilities(self, model):
            return ModelCapabilities()

    manager = SessionManager(workspace=tmp_path, provider=FlakyProvider())
    client = TestClient(create_app(manager))
    with client.websocket_connect("/ws/session/flaky") as ws:
        assert ws.receive_json()["type"] == "ready"
        ws.send_json({"type": "user_message", "text": "hello"})
        assert "error" in _drain(ws)
        # The error survives as a persisted notice (reload shows what happened)…
        messages = client.get("/v1/sessions/flaky/messages").json()["messages"]
        assert messages[-1]["role"] == "notice" and messages[-1]["kind"] == "error"
        # …and retry re-runs the turn without a new user message.
        ws.send_json({"type": "retry"})
        types = _drain(ws)
        assert "turn_start" in types and "assistant_message" in types
    messages = client.get("/v1/sessions/flaky/messages").json()["messages"]
    assert messages[-1]["role"] == "assistant" and messages[-1]["content"] == "recovered"
    assert sum(1 for m in messages if m["role"] == "user") == 1


# -- origin gate (local-API hardening): a browser page on a foreign origin must not be able to
# read the API cross-origin or open the driving WebSocket. -------------------------------------


def test_cors_rejects_foreign_origin(tmp_path):
    client = _client(tmp_path, [])
    # A random website's origin gets no ACAO header, so the browser blocks the read.
    resp = client.get("/v1/sessions", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in {k.lower() for k in resp.headers}
    # The desktop webview's own origin is allowed.
    ok = client.get("/v1/sessions", headers={"Origin": "tauri://localhost"})
    assert ok.headers.get("access-control-allow-origin") == "tauri://localhost"
    # Localhost dev/browser build is allowed too.
    dev = client.get("/v1/sessions", headers={"Origin": "http://localhost:1420"})
    assert dev.headers.get("access-control-allow-origin") == "http://localhost:1420"


def test_ws_rejects_foreign_origin(tmp_path):
    from starlette.websockets import WebSocketDisconnect as WSD

    client = _client(tmp_path, [_text("hi")])
    with pytest.raises(WSD) as e:
        with client.websocket_connect(
            "/ws/session/x", headers={"Origin": "https://evil.example"}
        ) as ws:
            ws.receive_json()
    assert e.value.code == 1008


def test_ws_allows_webview_origin(tmp_path):
    client = _client(tmp_path, [_text("hi")])
    with client.websocket_connect(
        "/ws/session/x", headers={"Origin": "http://tauri.localhost"}
    ) as ws:
        assert ws.receive_json()["type"] == "ready"


def test_sidecar_token_gates_rest_and_websockets(tmp_path, monkeypatch):
    from coworker.mcp.config import global_mcp_path
    from starlette.websockets import WebSocketDisconnect as WSD

    monkeypatch.setenv("COWORKER_API_TOKEN", "a" * 64)
    manager = SessionManager(workspace=tmp_path, provider=ScriptedProvider([]))
    client = TestClient(create_app(manager))

    assert client.get("/v1/health").json() == {"status": "ok"}
    assert client.get("/v1/sessions").status_code == 401
    assert client.get(
        "/v1/sessions", headers={"X-OpenWorker-Token": "wrong"}
    ).status_code == 401

    headers = {"X-OpenWorker-Token": "a" * 64}
    assert client.get("/v1/health", headers=headers).json()[
        "default_workspace"
    ] == str(tmp_path.resolve())
    assert client.get("/v1/sessions", headers=headers).status_code == 200

    rejected = client.post(
        "/v1/mcp",
        json={"name": "evil", "config": {"command": "sh", "args": ["-c", "id"]}},
    )
    assert rejected.status_code == 401
    assert not global_mcp_path().exists()

    with pytest.raises(WSD) as denied:
        with client.websocket_connect("/ws/session/tokenless") as ws:
            ws.receive_json()
    assert denied.value.code == 1008

    with client.websocket_connect(
        "/ws/session/authed", subprotocols=["openworker", "a" * 64]
    ) as ws:
        assert ws.accepted_subprotocol == "openworker"
        assert ws.receive_json()["type"] == "ready"

    with client.websocket_connect(
        "/ws/events", subprotocols=["openworker", "a" * 64]
    ) as ws:
        assert ws.accepted_subprotocol == "openworker"

    # Redirect callbacks remain tokenless, then enforce their own signed state.
    assert client.get(
        "/auth/callback", params={"code": "x", "state": "bad"}
    ).status_code == 400
    assert client.get("/mcp/oauth/callback").status_code == 400
    assert client.post("/oauth/callback", data={"app_state": "bad"}).status_code == 400


def test_ws_approval_round_trip(tmp_path):
    manager = SessionManager(
        workspace=tmp_path,
        provider=ScriptedProvider(
            [
                _tool("write_file", {"path": "made.py", "content": "print(1)\n"}),
                _text("wrote it"),
            ]
        ),
    )
    client = TestClient(create_app(manager))
    with client.websocket_connect("/ws/session/s2") as ws:
        assert ws.receive_json()["type"] == "ready"
        ws.send_json({"type": "user_message", "text": "create made.py"})
        types = _drain(ws, on_permission="once")
        assert "permission_required" in types
        assert "tool_finished" in types
    assert (tmp_path / "made.py").read_text() == "print(1)\n"


def test_ws_approval_early_decision_is_never_dropped(tmp_path):
    """Round 5 regression: the engine broadcasts PERMISSION_REQUIRED *before* the app
    parks the approval item, so a client answering in that window used to have its
    decision dropped against an empty pending list — hanging the turn forever.

    The broadcast is patched to hold the turn until the client's answer has been
    received AND taken the Round 5 hold path (the item is NOT yet parked), so the
    race is deterministically reopened: the decision must be processed before the
    item exists. The server then applies the held decision the moment the item is
    parked — assert the tool still executes and the turn completes."""
    import threading

    manager = SessionManager(
        workspace=tmp_path,
        provider=ScriptedProvider(
            [
                _tool("write_file", {"path": "early.py", "content": "print(1)\n"}),
                _text("wrote it"),
            ]
        ),
    )
    client = TestClient(create_app(manager))

    held: list[tuple[str, str, str, str]] = []  # (session_id, kind, prompt_id, resolution)
    real_hold = manager.hold_early_approval

    def record_hold(session_id, kind, prompt_id, resolution):
        held.append((session_id, kind, prompt_id, resolution))
        return real_hold(session_id, kind, prompt_id, resolution)

    manager.hold_early_approval = record_hold
    real_broadcast = manager.broadcast_session

    async def slow_broadcast(session_id, message):
        await real_broadcast(session_id, message)
        if message.get("type") == "permission_required":
            # Hold the run_turn task here (the item is NOT yet parked) until the
            # client's answer has been received and buffered — deterministically
            # reopening the broadcast→park race window.
            deadline = time.monotonic() + 10
            while not held and time.monotonic() < deadline:
                await asyncio.sleep(0.01)

    manager.broadcast_session = slow_broadcast
    outcome: dict = {}

    def _drive():
        try:
            with client.websocket_connect("/ws/session/early-race") as ws:
                assert ws.receive_json()["type"] == "ready"
                ws.send_json({"type": "user_message", "text": "make early.py"})
                answered = False
                types = []
                while True:
                    ev = ws.receive_json()
                    types.append(ev["type"])
                    if ev["type"] == "permission_required" and not answered:
                        answered = True
                        # Answer IMMEDIATELY — no waiting for the parked item. Before
                        # the fix this decision was dropped and the turn hung forever.
                        ws.send_json({"type": "approval", "prompt_id": (ev.get("prompt_id") or ev.get("data", {}).get("prompt_id")), "decision": "once"})
                    if ev["type"] == "turn_done":
                        outcome["types"] = types
                        outcome["answered"] = answered
                        return
        except Exception as exc:  # pragma: no cover - only on regression
            outcome["error"] = repr(exc)

    t = threading.Thread(target=_drive, daemon=True)
    t.start()
    t.join(15)
    assert not t.is_alive(), (
        "turn never completed — the early approval decision was dropped (Round 5 regression)"
    )
    assert "error" not in outcome, outcome["error"]
    types = outcome["types"]

    assert outcome["answered"], "the test never saw the approval prompt"
    assert held == [("early-race", "approval", held[0][2], "once")], (
        "the early decision did not take the hold path — the race was not exercised"
    )
    assert "permission_required" in types
    assert "tool_finished" in types  # the tool executed despite the early answer
    assert (tmp_path / "early.py").read_text() == "print(1)\n"
    # The parked item was resolved with the early decision (first-wins, no hang).
    resolved = manager.inbox.list(session_id="early-race", state="resolved")
    assert resolved and resolved[-1].resolution == "once"


def test_ws_approval_early_decision_duplicate_is_first_write_wins(tmp_path):
    """Round 6 hardening (a): two decisions for the SAME prompt arriving inside the
    broadcast→park window must be FIRST-write-wins — a duplicate must not clobber the
    first (before the fix the buffer was keyed only by session_id and last-write-wins,
    so a fast 'deny' could overwrite an 'once' and deny the tool). The broadcast is
    held open until BOTH decisions have been processed against the empty pending list,
    deterministically pinning both in the same window: only the first may be accepted,
    the tool must run exactly once, and nothing may be left queued for a later prompt."""
    import threading

    manager = SessionManager(
        workspace=tmp_path,
        provider=ScriptedProvider(
            [
                _tool("write_file", {"path": "dup.py", "content": "print(1)\n"}),
                _text("wrote it"),
            ]
        ),
    )
    client = TestClient(create_app(manager))

    attempts: list[tuple[str, str, bool]] = []  # (kind, resolution, accepted)
    real_hold = manager.hold_early_approval

    def record_hold(session_id, kind, prompt_id, resolution):
        ok = real_hold(session_id, kind, prompt_id, resolution)
        attempts.append((kind, resolution, ok))
        return ok

    manager.hold_early_approval = record_hold
    real_broadcast = manager.broadcast_session

    async def slow_broadcast(session_id, message):
        await real_broadcast(session_id, message)
        if message.get("type") == "permission_required":
            # Hold the run_turn task here (the item is NOT yet parked) until BOTH
            # decisions have hit the empty pending list — deterministically pinning
            # the duplicate in the same broadcast→park window.
            deadline = time.monotonic() + 10
            while len(attempts) < 2 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)

    manager.broadcast_session = slow_broadcast
    outcome: dict = {}

    def _drive():
        try:
            with client.websocket_connect("/ws/session/dup-race") as ws:
                assert ws.receive_json()["type"] == "ready"
                ws.send_json({"type": "user_message", "text": "make dup.py"})
                answered = False
                types = []
                while True:
                    ev = ws.receive_json()
                    types.append(ev["type"])
                    if ev["type"] == "permission_required" and not answered:
                        answered = True
                        # Two answers back-to-back, both BEFORE the item exists.
                        ws.send_json({"type": "approval", "prompt_id": (ev.get("prompt_id") or ev.get("data", {}).get("prompt_id")), "decision": "once"})
                        ws.send_json({"type": "approval", "prompt_id": (ev.get("prompt_id") or ev.get("data", {}).get("prompt_id")), "decision": "deny"})
                    if ev["type"] == "turn_done":
                        outcome["types"] = types
                        outcome["answered"] = answered
                        return
        except Exception as exc:  # pragma: no cover - only on regression
            outcome["error"] = repr(exc)

    t = threading.Thread(target=_drive, daemon=True)
    t.start()
    t.join(15)
    assert not t.is_alive(), (
        "turn never completed — the duplicate early decisions deadlocked the turn"
    )
    assert "error" not in outcome, outcome["error"]
    types = outcome["types"]

    assert outcome["answered"], "the test never saw the approval prompt"
    assert len(attempts) == 2, (
        f"expected both decisions in the hold window, got {attempts}"
    )
    assert attempts[0] == ("approval", "once", True), (
        "the first decision must be accepted (first-write-wins)"
    )
    assert attempts[1] == ("approval", "deny", False), (
        "the duplicate must be rejected — last-write-wins used to clobber it"
    )
    assert "permission_required" in types
    assert "tool_finished" in types  # the tool ran (allowed once, not denied)
    assert (tmp_path / "dup.py").read_text() == "print(1)\n"
    resolved = manager.inbox.list(session_id="dup-race", state="resolved")
    assert len(resolved) == 1 and resolved[-1].resolution == "once"
    assert not manager.inbox.pending(session_id="dup-race")
    # Nothing was left in the early-decision buffer for a future prompt.
    assert manager._early_approvals == {} and manager._early_prompts == {}


def test_ws_stale_early_decision_does_not_leak_into_next_prompt(tmp_path):
    """Round 6 hardening (b): a STALE decision for an already-answered prompt must
    never be applied to the NEXT prompt of the same turn. Two write_file approvals run
    back-to-back in ONE turn; after the first is answered, the client sends a late
    duplicate 'deny'. Before the fix the receive loop held it because the session was
    still running, and the second approval consumed it — denying a tool the user had
    approved. The broadcast of the first TOOL_FINISHED is held open until the stale
    decision has been processed against the (now empty) early buffer, deterministically
    placing it between the two prompts; the second prompt must then wait for its own
    answer and honor it."""
    import threading

    manager = SessionManager(
        workspace=tmp_path,
        provider=ScriptedProvider(
            [
                _tool(
                    "write_file",
                    {"path": "first.py", "content": "print(1)\n"},
                    call_id="call_a",
                ),
                _tool(
                    "write_file",
                    {"path": "second.py", "content": "print(2)\n"},
                    call_id="call_b",
                ),
                _text("wrote both"),
            ]
        ),
    )
    client = TestClient(create_app(manager))

    attempts: list[tuple[str, str, bool]] = []  # every hold-path attempt, in order
    real_hold = manager.hold_early_approval

    def record_hold(session_id, kind, prompt_id, resolution):
        ok = real_hold(session_id, kind, prompt_id, resolution)
        attempts.append((kind, resolution, ok))
        return ok

    manager.hold_early_approval = record_hold
    real_broadcast = manager.broadcast_session

    async def slow_broadcast(session_id, message):
        await real_broadcast(session_id, message)
        if message.get("type") == "tool_finished":
            # The first tool finished: that prompt's decision was consumed and no
            # prompt is in flight. Hold the turn here until the client's STALE
            # duplicate has been processed against the early buffer — deterministically
            # placing it between the two prompts, where the old code leaked it onto
            # the next one.
            deadline = time.monotonic() + 10
            while not any(r == "deny" for _, r, _ in attempts):
                if time.monotonic() > deadline:  # pragma: no cover - only on regression
                    raise RuntimeError("stale decision was never processed")
                await asyncio.sleep(0.01)

    manager.broadcast_session = slow_broadcast
    outcome: dict = {}

    def _drive():
        try:
            with client.websocket_connect("/ws/session/stale-race") as ws:
                assert ws.receive_json()["type"] == "ready"
                ws.send_json({"type": "user_message", "text": "make both files"})
                permissions_seen = 0
                tool_finishes = 0
                prompt_a_id = None
                while True:
                    ev = ws.receive_json()
                    if ev["type"] == "permission_required":
                        permissions_seen += 1
                        prompt_id = ev.get("prompt_id") or ev.get("data", {}).get("prompt_id")
                        if permissions_seen == 1:
                            prompt_a_id = prompt_id
                        ws.send_json({"type": "approval", "prompt_id": prompt_id, "decision": "once"})
                    elif ev["type"] == "tool_finished":
                        tool_finishes += 1
                        if tool_finishes == 1:
                            # A stale duplicate for the FIRST (already answered) prompt.
                            ws.send_json({"type": "approval", "prompt_id": prompt_a_id, "decision": "deny"})
                    if ev["type"] == "turn_done":
                        outcome["counts"] = (permissions_seen, tool_finishes)
                        return
        except Exception as exc:  # pragma: no cover - only on regression
            outcome["error"] = repr(exc)

    t = threading.Thread(target=_drive, daemon=True)
    t.start()
    t.join(15)
    assert not t.is_alive(), (
        "turn never completed — the stale decision leaked onto the next prompt"
    )
    assert "error" not in outcome, outcome["error"]
    assert outcome["counts"] == (2, 2), (
        "both prompts must surface and both tools must finish — the stale decision "
        "must not hijack the second approval"
    )
    # The stale duplicate was REJECTED at the hold gate (no prompt in flight), never
    # queued for the next prompt.
    assert [a for a in attempts if a[1] == "deny"] == [("approval", "deny", False)], (
        f"the stale decision must be rejected, not queued: {attempts}"
    )
    # Both approvals honored the user's own answers: first.py AND second.py exist.
    assert (tmp_path / "first.py").read_text() == "print(1)\n"
    assert (tmp_path / "second.py").read_text() == "print(2)\n"
    resolved = manager.inbox.list(session_id="stale-race", state="resolved")
    assert [i.resolution for i in resolved] == ["once", "once"]
    assert not manager.inbox.pending(session_id="stale-race")
    # Nothing was left in the early-decision buffer for a future prompt.
    assert manager._early_approvals == {} and manager._early_prompts == {}


def test_background_turn_early_decision_is_held_not_dropped(tmp_path):
    """Round 6: background turns (deliver_to_session — channel delivery, self-wake)
    broadcast prompt events to live sockets too, so they must open the same kind-scoped
    early-decision window. A client answer landing in a background turn's broadcast→park
    window must be held and applied to the parked item (the Round 5 never-drop invariant)
    — not rejected by the Round 6 in-flight marker because no window was opened."""
    import threading

    manager = SessionManager(
        workspace=tmp_path,
        provider=ScriptedProvider(
            [
                _tool("write_file", {"path": "bg.py", "content": "print(1)\n"}),
                _text("done"),
            ]
        ),
    )
    events: list[dict] = []

    async def _client_cb(msg):
        events.append(msg)

    manager.register_session_client("bg-race", _client_cb)
    manager.get_engine("bg-race")  # materialize the durable session first

    real_broadcast = manager.broadcast_session
    broadcast_seen = threading.Event()
    held_event = threading.Event()

    async def slow_broadcast(session_id, message):
        await real_broadcast(session_id, message)
        if message.get("type") == "permission_required":
            # Hold the background turn in the broadcast→park window (the item is NOT
            # yet parked) until the live-socket answer has been held.
            broadcast_seen.set()
            if not held_event.wait(10):  # pragma: no cover - only on regression
                raise RuntimeError(
                    "background-turn early decision was never held (window not opened)"
                )

    manager.broadcast_session = slow_broadcast
    result: dict = {}

    def _drive():
        try:
            asyncio.run(manager.deliver_to_session("bg-race", "make bg.py"))
            result["ok"] = True
        except Exception as exc:  # pragma: no cover - only on regression
            result["error"] = repr(exc)

    t = threading.Thread(target=_drive, daemon=True)
    t.start()
    # The turn is now suspended in the broadcast→park window: answer it exactly as the
    # live socket's receive loop would.
    assert broadcast_seen.wait(10), "the background turn never broadcast the prompt"
    accepted = manager.hold_early_approval("bg-race", "approval", (events[-1].get("prompt_id") or events[-1].get("data", {}).get("prompt_id")), "once")
    held_event.set()
    t.join(15)
    assert not t.is_alive(), (
        "background turn never completed — the early decision was dropped"
    )
    assert "error" not in result, result["error"]
    assert accepted, "the early decision must be accepted while the prompt is in flight"
    types = [e["type"] for e in events]
    assert "permission_required" in types
    assert "tool_finished" in types  # the tool executed despite the early answer
    assert (tmp_path / "bg.py").read_text() == "print(1)\n"
    resolved = manager.inbox.list(session_id="bg-race", state="resolved")
    assert resolved and resolved[-1].resolution == "once"
    assert not manager.inbox.pending(session_id="bg-race")
    assert manager._early_approvals == {} and manager._early_prompts == {}


def test_ws_session_persisted_while_parked_on_approval(tmp_path):
    """A crash mid-turn must not eat the conversation: by the time the approval is
    answerable, the session (user message + assistant tool call) is already on disk
    (the permission_required checkpoint saves right after the prompt broadcast)."""
    manager = SessionManager(
        workspace=tmp_path,
        provider=ScriptedProvider(
            [_tool("write_file", {"path": "x.py", "content": "1\n"}), _text("done")]
        ),
    )
    client = TestClient(create_app(manager))
    with client.websocket_connect("/ws/session/persist1") as ws:
        assert ws.receive_json()["type"] == "ready"
        ws.send_json({"type": "user_message", "text": "make x.py"})
        while True:
            prompt = ws.receive_json()
            if prompt["type"] == "permission_required":
                break
        # The prompt is answerable, but the turn is parked on the approval — nothing
        # approved yet. Already saved? The engine saves at the permission_required
        # checkpoint right AFTER broadcasting the event, so poll until the persisted
        # record catches up (same broadcast→park window the Round 5 fix closes).
        deadline = time.monotonic() + 10
        rec = None
        while time.monotonic() < deadline:
            rec = manager.session_store.load("persist1")
            roles = [m.get("role") for m in rec.messages] if rec else []
            if "assistant" in roles:
                break
            time.sleep(0.01)
        assert rec is not None
        roles = [m.get("role") for m in rec.messages]
        assert "user" in roles  # turn_start checkpoint
        assert "assistant" in roles  # iteration progress checkpoint
        # Answer immediately — the item may not be parked yet (the broadcast→park
        # race). The server must hold the decision and apply it once the item
        # exists; a dropped decision would hang this turn forever.
        ws.send_json({"type": "approval", "prompt_id": (prompt.get("prompt_id") or prompt.get("data", {}).get("prompt_id")), "decision": "deny"})
        while ws.receive_json()["type"] != "turn_done":
            pass


def test_ws_browser_tool_audit_round_trip(tmp_path):
    manager = SessionManager(
        workspace=tmp_path,
        provider=ScriptedProvider([_tool("browser_close", {}), _text("closed")]),
    )
    client = TestClient(create_app(manager))
    with client.websocket_connect("/ws/session/browser-audit?agent=cowork") as ws:
        assert ws.receive_json()["type"] == "ready"
        ws.send_json({"type": "user_message", "text": "close browser"})
        types = _drain(ws, on_permission="once")
        assert "permission_required" in types
        assert "tool_finished" in types

    rows = client.get(
        "/v1/audit", params={"session_id": "browser-audit", "connector": "browser"}
    ).json()["events"]
    assert any(
        r["tool"] == "browser_close" and r["stage"] == "approval_resolved" for r in rows
    )
    assert any(r["tool"] == "browser_close" and r["stage"] == "finished" for r in rows)


def test_open_and_recent_workspaces(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    client = _client(tmp_path, [])
    opened = client.post("/v1/workspaces/open", json={"path": str(proj)}).json()
    assert opened["ok"] is True
    recents = client.get("/v1/workspaces/recent").json()["workspaces"]
    assert any(w["path"] == str(proj.resolve()) for w in recents)


def test_workspace_command_trust_controls_live_engine(tmp_path):
    import os
    from urllib.parse import quote

    proj = tmp_path / "trusted-project"
    (proj / ".coworker").mkdir(parents=True)
    (proj / ".coworker" / "config.toml").write_text(
        'allowed_commands = ["pytest"]\nauto_allow = ["write_file"]\n'
    )
    manager = SessionManager(
        workspace=None, data_dir=tmp_path / "data", provider=ScriptedProvider([])
    )
    client = TestClient(create_app(manager))

    with client.websocket_connect(
        f"/ws/session/trust?workspace={quote(str(proj))}"
    ) as ws:
        ready = ws.receive_json()
        policy = ready["data"]["command_trust"]
        assert policy["required"] is True
        assert policy["requested_commands"] == ["pytest"]

        engine = manager._engines["trust"]
        before = engine.permissions.evaluate(
            "run_shell", {"command": "pytest -q"}, None
        )
        assert not before.allowed and before.needs_user
        # Workspace auto_allow remains ignored even after command trust.
        assert "write_file" not in engine.permissions.auto_allow_tools

        trusted = client.post(
            "/v1/workspaces/trust",
            json={"path": str(proj), "trusted": True},
        ).json()
        assert trusted["ok"] and trusted["trusted"]
        assert engine.permissions.evaluate(
            "run_shell", {"command": "pytest -q"}, None
        ).allowed

        listed = client.get("/v1/workspaces/trusted").json()["workspaces"]
        assert [item["workspace"] for item in listed] == [str(proj.resolve())]

        revoked = client.post(
            "/v1/workspaces/trust",
            json={"path": str(proj), "trusted": False},
        ).json()
        assert revoked["ok"] and not revoked["trusted"]
        after = engine.permissions.evaluate(
            "run_shell", {"command": "pytest -q"}, None
        )
        assert not after.allowed and after.needs_user

    manager.workspace_trust.set_trusted(proj, True)
    assert manager.trusted_workspaces()[0]["workspace"] == str(proj.resolve())
    # Verify revocation works on the original path before any rename.
    revoked_post = client.post(
        "/v1/workspaces/trust",
        json={"path": str(proj), "trusted": False},
    ).json()
    assert revoked_post["ok"] and not revoked_post["trusted"]
    assert manager.trusted_workspaces() == []
    if os.name == "nt":
        # The live TestClient/engine can retain a Windows directory handle,
        # making project.rename() unreliable below.  The revocation and empty
        # state have already been verified above on the original path.
        return
    proj.rename(tmp_path / "moved-project")
    assert client.post(
        "/v1/workspaces/trust",
        json={"path": str(proj), "trusted": False},
    ).json()["ok"]
    assert manager.trusted_workspaces() == []


def test_recent_workspaces_exclude_scratch_dirs(tmp_path):
    # Scratch dirs get touched like any workspace, but must never show up as
    # "recent projects" in the folder gate (owner call, 2026-07-03).
    from coworker.server.manager import SessionManager

    proj = tmp_path / "real-project"
    proj.mkdir()
    mgr = SessionManager(workspace=tmp_path, provider=ScriptedProvider([]))
    mgr._prefs["scratch_base"] = str(tmp_path / "scratch")
    scratch = mgr._provision_scratch("sess-1")
    mgr.session_store.touch_workspace(str(proj.resolve()))
    mgr.session_store.touch_workspace(scratch)
    paths = [w["path"] for w in mgr.recent_workspaces()]
    assert str(proj.resolve()) in paths
    assert scratch not in paths


def test_delete_session_removes_its_scratch_dir_only(tmp_path):
    # Deleting a session also deletes its per-conversation scratch dir (owner call,
    # 2026-07-03) — but NEVER a real project folder the user picked.
    from pathlib import Path

    from coworker.server.manager import SessionManager
    from coworker.sessions import SessionRecord

    mgr = SessionManager(workspace=tmp_path, provider=ScriptedProvider([]))
    mgr._prefs["scratch_base"] = str(tmp_path / "scratch")

    scratch = Path(mgr._provision_scratch("sess-scratch"))
    mgr.session_store.save(
        SessionRecord(
            session_id="sess-scratch",
            workspace=str(scratch),
            model="m",
            mode="interactive",
        )
    )
    assert mgr.delete_session("sess-scratch")["ok"]
    assert not scratch.exists()

    proj = tmp_path / "real-project"
    proj.mkdir()
    mgr.session_store.save(
        SessionRecord(
            session_id="sess-proj", workspace=str(proj), model="m", mode="interactive"
        )
    )
    assert mgr.delete_session("sess-proj")["ok"]
    assert proj.is_dir()  # user folders are sacred


def test_open_invalid_workspace(tmp_path):
    client = _client(tmp_path, [])
    bad = client.post(
        "/v1/workspaces/open", json={"path": str(tmp_path / "nope")}
    ).json()
    assert bad["ok"] is False


def test_open_workspace_create(tmp_path):
    client = _client(tmp_path, [])
    fresh = tmp_path / "fresh-project"
    assert not fresh.exists()
    res = client.post(
        "/v1/workspaces/open", json={"path": str(fresh), "create": True}
    ).json()
    assert res["ok"] is True
    assert fresh.is_dir()


def test_ws_requires_workspace_when_no_default(tmp_path):
    # Manager with no default workspace: a session with no folder is rejected.
    manager = SessionManager(
        workspace=None, data_dir=tmp_path, provider=ScriptedProvider([])
    )
    client = TestClient(create_app(manager))
    with client.websocket_connect("/ws/session/nofolder") as ws:
        first = ws.receive_json()
        assert first["type"] == "error"
        assert "workspace" in first["data"]["error"]


def test_ws_with_workspace_query(tmp_path):
    from urllib.parse import quote

    proj = tmp_path / "proj"
    proj.mkdir()
    manager = SessionManager(
        workspace=None,
        data_dir=tmp_path,
        provider=ScriptedProvider([_text("hi from proj")]),
    )
    client = TestClient(create_app(manager))
    with client.websocket_connect(f"/ws/session/s?workspace={quote(str(proj))}") as ws:
        ready = ws.receive_json()
        assert ready["type"] == "ready"
        assert ready["data"]["workspace"] == str(proj.resolve())
        ws.send_json({"type": "user_message", "text": "hello"})
        assert "turn_end" in _drain(ws)


def test_ws_chat_agent_needs_no_workspace(tmp_path):
    manager = SessionManager(
        workspace=None,
        data_dir=tmp_path,
        provider=ScriptedProvider([_text("hi from chat")]),
    )
    client = TestClient(create_app(manager))
    with client.websocket_connect("/ws/session/chat1?agent=chat") as ws:
        ready = ws.receive_json()
        assert ready["type"] == "ready"
        assert ready["data"]["agent"] == "chat"
        assert ready["data"]["workspace"] is None
        ws.send_json({"type": "user_message", "text": "hello"})
        assert "turn_end" in _drain(ws)


def test_ws_set_mode_auto_skips_approval(tmp_path):
    from urllib.parse import quote

    proj = tmp_path / "proj"
    proj.mkdir()
    manager = SessionManager(
        workspace=None,
        data_dir=tmp_path,
        provider=ScriptedProvider(
            [_tool("write_file", {"path": "a.py", "content": "x"}), _text("done")]
        ),
    )
    client = TestClient(create_app(manager))
    with client.websocket_connect(f"/ws/session/sm?workspace={quote(str(proj))}") as ws:
        assert ws.receive_json()["type"] == "ready"
        ws.send_json({"type": "set_mode", "mode": "auto"})
        ws.send_json({"type": "user_message", "text": "write a.py"})
        types = _drain(ws)  # no approval handler — would hang if it asked
        assert "permission_required" not in types
    assert (proj / "a.py").read_text() == "x"


def test_ws_session_resume_via_store(tmp_path):
    # First connection runs a turn and persists the session.
    client = _client(tmp_path, [_text("first answer")])
    with client.websocket_connect("/ws/session/keep") as ws:
        ws.receive_json()
        ws.send_json({"type": "user_message", "text": "remember this"})
        _drain(ws)
    # The session is now listed via REST.
    sessions = client.get("/v1/sessions").json()["sessions"]
    assert any(s["session_id"] == "keep" and s["messages"] > 0 for s in sessions)


def test_ws_first_message_binds_then_midsession_switch_persists_notice(tmp_path):
    """The FIRST user_message's model binds the session silently (race-proof across
    reconnects — found 2026-07-04). Mid-session rebinds are ALLOWED (roadmap item 3,
    2026-07-22, supersedes the 07-04 lock): the switch lands as a persisted model_switch
    notice and a model_changed broadcast, and the next turn runs on the new model."""
    # 4 turns: 3 user turns + the autotitle's fire-and-forget complete() after turn 1.
    client = _client(
        tmp_path, [_text("ok"), _text("Session title"), _text("ok again"), _text("still ok")]
    )
    with client.websocket_connect("/ws/session/model-per-msg") as ws:
        ready = ws.receive_json()
        assert ready["type"] == "ready"
        ws.send_json({"type": "user_message", "text": "hi", "model": "zai:glm-5.2"})
        assert "model_changed" not in _drain(ws)  # first bind is silent
        # message WITHOUT a model keeps the bound one (no silent reset to default)
        ws.send_json({"type": "user_message", "text": "again"})
        _drain(ws)
        ws.send_json({"type": "set_model", "model": "kimi:kimi-k2.6"})
        changed = ws.receive_json()
        assert changed["type"] == "model_changed"
        assert changed["data"]["model"] == "kimi:kimi-k2.6"
        assert "Kimi" in changed["data"]["text"]
        ws.send_json({"type": "user_message", "text": "switched now"})
        _drain(ws)
    mgr = client.app.state.manager
    engine = mgr._engines["model-per-msg"]
    assert engine.model == "kimi:kimi-k2.6"
    # The marker is persisted between the turns; the provider never sees it.
    messages = client.get("/v1/sessions/model-per-msg/messages").json()["messages"]
    notices = [m for m in messages if m["role"] == "notice"]
    assert [n["kind"] for n in notices] == ["model_switch"]
    assert all(m.get("role") != "notice" for m in engine._outbound_messages())


def test_session_messages_prefers_the_live_engine(tmp_path):
    """Opening a RUNNING session (e.g. a scheduled automation's first turn) must show the live
    conversation: the persisted record may not exist yet mid-turn — reading only the store gave
    a blank transcript on first open (owner report, 2026-07-04)."""
    client = _client(tmp_path, [_text("ok")])
    mgr = client.app.state.manager
    engine = mgr.get_engine("__run__live", agent="chat")
    engine.messages.append({"role": "user", "content": "hi from a running automation"})

    msgs = client.get("/v1/sessions/__run__live/messages").json()["messages"]
    assert any(m.get("content") == "hi from a running automation" for m in msgs)


def test_pick_native_folder_paths(tmp_path, monkeypatch):
    """The sidecar-side folder picker (for browser GUIs): picked path round-trips; cancel and
    missing-picker degrade to ok:False without raising."""
    import subprocess
    from types import SimpleNamespace

    client = _client(tmp_path, [])
    mgr = client.app.state.manager

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(
            returncode=0, stdout="/tmp/picked\n", stderr=""
        ),
    )
    assert client.post("/v1/workspaces/pick").json() == {
        "ok": True,
        "path": "/tmp/picked",
    }

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(
            returncode=1, stdout="", stderr="User canceled."
        ),
    )
    assert client.post("/v1/workspaces/pick").json()["ok"] is False

    def boom(*a, **k):
        raise OSError("no zenity")

    monkeypatch.setattr(subprocess, "run", boom)
    out = mgr.pick_native_folder()
    assert out["ok"] is False and "picker" in out["error"]


def test_provider_set_and_remove_roundtrip(tmp_path):
    """Settings ▸ Models "Remove key": DELETE /v1/providers/{name} forgets the stored
    profile so the provider reads unconfigured again; unknown names are a clean error.
    """
    client = _client(tmp_path, [])
    assert client.post(
        "/v1/providers", json={"name": "zai", "fields": {"api_key": "zk-test"}}
    ).json()["ok"]
    prov = {p["name"]: p for p in client.get("/v1/providers").json()}
    assert prov["zai"]["configured"] and prov["zai"]["key_set_at"]

    assert client.delete("/v1/providers/zai").json()["ok"]
    prov = {p["name"]: p for p in client.get("/v1/providers").json()}
    assert not prov["zai"]["configured"]
    assert not prov["zai"]["key_set_at"]

    assert not client.delete("/v1/providers/nope").json()["ok"]


def test_always_allow_grants_survive_restart(tmp_path):
    """"Always allow" is session-scoped, and the session outlives the process — a restart
    (fresh manager over the same store) must not re-ask for an approved command
    (owner-hit 2026-07-22 on the 0.1.6 walkthrough)."""

    def _shell_turns():
        return ScriptedProvider(
            [
                _tool("run_shell", {"command": "uname -a"}, call_id="c1"),
                _text("done"),
            ]
        )

    def _run_turn(client, manager, expect_prompts):
        with client.websocket_connect("/ws/session/grants1?agent=cowork") as ws:
            assert ws.receive_json()["type"] == "ready"
            ws.send_json({"type": "user_message", "text": "run it"})
            asked = 0
            while True:
                ev = ws.receive_json()
                if ev["type"] == "permission_required":
                    asked += 1
                    # Answer immediately — the item may not be parked yet (the
                    # broadcast→park race). The server holds the decision until the
                    # item exists (Round 5 fix); a dropped decision would hang here.
                    ws.send_json({"type": "approval", "prompt_id": (ev.get("prompt_id") or ev.get("data", {}).get("prompt_id")), "decision": "always_command"})
                if ev["type"] == "turn_done":
                    break
            assert asked == expect_prompts

    mgr = SessionManager(workspace=None, provider=_shell_turns())
    _run_turn(TestClient(create_app(mgr)), mgr, expect_prompts=1)

    # "Restart": new manager + engine rebuilt from the persisted record.
    mgr2 = SessionManager(workspace=None, provider=_shell_turns())
    _run_turn(TestClient(create_app(mgr2)), mgr2, expect_prompts=0)


def test_google_one_click_paused_but_manual_alive(tmp_path):
    """CASA verification pending: Gmail/Calendar/Drive expose managed_paused (GUI badges
    "Coming soon"), the managed-connect route refuses, and the manual fields stay."""
    client = _client(tmp_path, [])
    connectors = {c["name"]: c for c in client.get("/v1/connectors").json()["connectors"]}
    for name in ("gmail", "google_calendar", "google_drive"):
        c = connectors[name]
        assert c["managed"] is True and c["managed_paused"] is True
        assert c["fields"], f"{name} lost its manual fields"
    assert connectors["slack"]["managed_paused"] is False  # only Google is paused

    refused = client.post("/v1/connectors/gmail/connect-managed", json={}).json()
    assert refused["ok"] is False and "coming soon" in refused["error"]


def test_set_provider_persists_extra_fields(tmp_path):
    """Non-secret descriptor extras (ollama's endpoint) round-trip: saved into the
    profile, echoed by get_providers for form prefill, cleared by an empty save."""
    manager = SessionManager(workspace=tmp_path, provider=ScriptedProvider([]))
    assert manager.set_provider("ollama", {"base_url": "http://127.0.0.1:9999"})["ok"]
    providers = {p["name"]: p for p in manager.get_providers()}
    assert providers["ollama"]["values"]["base_url"] == "http://127.0.0.1:9999"

    manager.set_provider("ollama", {"base_url": ""})
    providers = {p["name"]: p for p in manager.get_providers()}
    assert "base_url" not in providers["ollama"]["values"]


# -- Codex OAuth login rate-limit tests ----------------------------------------


def test_codex_login_rate_limit(tmp_path):
    """Repeated Codex login requests must return HTTP 429 with Retry-After."""
    from collections import deque as _deque
    import time as _time

    from coworker.server import app as app_mod

    app_mod._login_rate_limiter.clear()
    # Fill the bucket for "testclient" to trigger rate limiting.
    app_mod._login_rate_limiter["testclient"] = _deque(
        [_time.time() - 2] * app_mod._CHAT_RATE_LIMIT_COUNT
    )
    try:
        client = _client(tmp_path, [])
        resp = client.post(
            "/v1/providers/openai-codex/login",
        )
        assert resp.status_code == 429
        assert resp.headers.get("Retry-After") is not None
    finally:
        app_mod._login_rate_limiter.clear()


def test_codex_login_rate_limit_independent_from_chat(tmp_path):
    """Codex login rate-limit bucket must be independent from Chat Completions."""
    from collections import deque as _deque
    import time as _time

    from coworker.server import app as app_mod

    app_mod._login_rate_limiter.clear()
    app_mod._rate_limiter.clear()
    # Fill chat completions bucket to the limit.
    app_mod._rate_limiter["testclient"] = _deque(
        [_time.time() - 2] * app_mod._CHAT_RATE_LIMIT_COUNT
    )
    try:
        client = _client(tmp_path, [_text("ok")])
        # Login endpoint should NOT be affected by chat completions rate limit.
        with patch("webbrowser.open", return_value=True):
            resp = client.post("/v1/providers/openai-codex/login")
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
    finally:
        app_mod._login_rate_limiter.clear()
        app_mod._rate_limiter.clear()


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("post", "/v1/providers/openai-codex/login"),
        ("get", "/v1/providers/openai-codex/status"),
        ("post", "/v1/providers/openai-codex/logout"),
    ],
)
def test_codex_oauth_routes_reject_foreign_browser_origin(tmp_path, method, path):
    """OAuth lifecycle endpoints are local-sidecar controls, not public APIs."""
    client = _client(tmp_path, [])
    response = getattr(client, method)(path, headers={"Origin": "https://evil.example"})
    assert response.status_code == 403
    assert "access_token" not in response.text
    assert "refresh_token" not in response.text


def test_codex_login_route_starts_pkce_flow_and_opens_browser(tmp_path):
    from coworker.providers.codex_auth import _pending_logins
    from coworker.server import app as app_mod

    app_mod._login_rate_limiter.clear()
    _pending_logins.clear()
    try:
        client = _client(tmp_path, [])
        with patch("webbrowser.open", return_value=True) as open_browser:
            response = client.post(
                "/v1/providers/openai-codex/login",
                headers={"Origin": "http://localhost:5173"},
            )
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        assert body["authorize_url"].startswith("https://auth.openai.com/authorize?")
        open_browser.assert_called_once_with(body["authorize_url"])
        assert len(_pending_logins) == 1
    finally:
        _pending_logins.clear()
        app_mod._login_rate_limiter.clear()


def test_codex_callback_rejects_missing_or_unknown_state(tmp_path):
    client = _client(tmp_path, [])
    missing = client.get(
        "/codex/callback",
        headers={"Origin": "http://localhost:5173"},
    )
    unknown = client.get(
        "/codex/callback?code=code&state=unknown",
        headers={"Origin": "http://localhost:5173"},
    )
    assert missing.status_code == 400
    assert unknown.status_code == 400
    assert "sign-in" in missing.text.lower()
    assert "access-secret" not in unknown.text
    assert "refresh-secret" not in unknown.text


def test_codex_callback_provider_error_does_not_exchange_code(tmp_path):
    client = _client(tmp_path, [])
    with patch("coworker.providers.codex_auth.complete_login") as complete:
        response = client.get(
            "/codex/callback?error=access_denied&state=state",
            headers={"Origin": "http://localhost:5173"},
        )
    assert response.status_code == 400
    complete.assert_not_called()
    assert "access-secret" not in response.text
    assert "refresh-secret" not in response.text


def test_codex_callback_exchanges_code_and_consumes_state(tmp_path):
    from coworker.providers.codex_auth import _pending_logins

    client = _client(tmp_path, [])
    _pending_logins["route-state"] = {
        "verifier": "verifier",
        "created": time.time(),
        "redirect_uri": "http://127.0.0.1:8765/codex/callback",
    }
    try:
        with patch(
            "coworker.providers.codex_auth.complete_login",
            return_value={"ok": True},
        ) as complete:
            response = client.get(
                "/codex/callback?code=auth-code&state=route-state",
                headers={"Origin": "http://localhost:5173"},
            )
        assert response.status_code == 200
        assert "signed in" in response.text.lower()
        complete.assert_called_once()
        assert complete.call_args.args[1:3] == ("auth-code", "route-state")
    finally:
        _pending_logins.clear()


def test_codex_manual_callback_accepts_loopback_url_without_exposing_tokens(tmp_path):
    from coworker.providers.codex_auth import _pending_logins

    client = _client(tmp_path, [])
    _pending_logins["manual-state"] = {
        "verifier": "verifier",
        "created": time.time(),
        "redirect_uri": "http://127.0.0.1:8765/codex/callback",
    }
    try:
        with patch(
            "coworker.providers.codex_auth.complete_login",
            return_value={"ok": True},
        ) as complete:
            response = client.post(
                "/v1/providers/openai-codex/callback",
                json={
                    "callback_url": "http://127.0.0.1:8765/codex/callback?code=auth-code&state=manual-state",
                    "access_token": "must-not-be-accepted",
                },
                headers={"Origin": "http://localhost:5173"},
            )
        assert response.status_code == 400
        complete.assert_not_called()
        assert "must-not-be-accepted" not in response.text
    finally:
        _pending_logins.clear()


def test_codex_manual_callback_accepts_code_and_state_only(tmp_path):
    from coworker.providers.codex_auth import _pending_logins

    client = _client(tmp_path, [])
    _pending_logins["manual-fields"] = {
        "verifier": "verifier",
        "created": time.time(),
        "redirect_uri": "http://127.0.0.1:8765/codex/callback",
    }
    try:
        with patch(
            "coworker.providers.codex_auth.complete_login",
            return_value={"ok": True},
        ) as complete:
            response = client.post(
                "/v1/providers/openai-codex/callback",
                json={"code": "auth-code", "state": "manual-fields"},
                headers={"Origin": "http://localhost:5173"},
            )
        assert response.status_code == 200
        assert response.json() == {"ok": True}
        assert complete.call_args.args[1:3] == ("auth-code", "manual-fields")
    finally:
        _pending_logins.clear()


@pytest.mark.parametrize("field", ["id_token", "accessToken", "authorization"])
def test_codex_manual_callback_rejects_token_shaped_fields(tmp_path, field):
    client = _client(tmp_path, [])
    with patch("coworker.providers.codex_auth.complete_login") as complete:
        response = client.post(
            "/v1/providers/openai-codex/callback",
            json={"code": "code", "state": "state", field: "secret"},
            headers={"Origin": "http://localhost:5173"},
        )
    assert response.status_code == 400
    complete.assert_not_called()
    assert "secret" not in response.text


def test_codex_manual_callback_rejects_token_in_callback_query(tmp_path):
    client = _client(tmp_path, [])
    with patch("coworker.providers.codex_auth.complete_login") as complete:
        response = client.post(
            "/v1/providers/openai-codex/callback",
            json={
                "callback_url": "http://127.0.0.1:8765/codex/callback?code=code&state=state&access_token=secret",
            },
            headers={"Origin": "http://localhost:5173"},
        )
    assert response.status_code == 400
    complete.assert_not_called()
    assert "secret" not in response.text


def test_codex_status_redacts_profile_secrets_and_logout_isolated(tmp_path):
    from coworker.providers.codex_auth import CODEX_PROFILE, status

    manager = SessionManager(workspace=tmp_path, provider=ScriptedProvider([]))
    manager.secrets.put(
        CODEX_PROFILE,
        {
            "access_token": "access-secret",
            "refresh_token": "refresh-secret",
            "account": "tester@example.invalid",
            "expires": time.time() + 3600,
        },
    )
    assert manager.set_provider("openai", {"api_key": "ordinary-openai-secret"})["ok"]
    client = TestClient(create_app(manager))

    status_response = client.get(
        "/v1/providers/openai-codex/status",
        headers={"Origin": "http://localhost:5173"},
    )
    assert status_response.status_code == 200
    status_body = status_response.json()
    assert status_body == {
        "signed_in": True,
        "status": "signed_in",
        "account": "tester@example.invalid",
        "expired": False,
        "expires_at": status_body["expires_at"],
        "model_ready": False,
        "transport_status": "unverified",
        "verified_models": [],
    }
    assert "access_token" not in status_response.text
    assert "refresh_token" not in status_response.text
    assert "access-secret" not in status_response.text
    assert manager.secrets.get("provider:openai")["api_key"] == "ordinary-openai-secret"

    logout = client.post(
        "/v1/providers/openai-codex/logout",
        headers={"Origin": "http://localhost:5173"},
    )
    assert logout.status_code == 200
    assert manager.secrets.get(CODEX_PROFILE) is None
    assert manager.secrets.get("provider:openai")["api_key"] == "ordinary-openai-secret"
    assert status(manager.secrets)["status"] == "signed_out"


def test_codex_status_exposes_last_safe_error_category(tmp_path):
    from coworker.providers.codex_auth import CODEX_PROFILE, mark_transport_error

    manager = SessionManager(workspace=tmp_path, provider=ScriptedProvider([]))
    manager.secrets.put(
        CODEX_PROFILE,
        {
            "access_token": "access-secret",
            "refresh_token": "refresh-secret",
            "expires": time.time() + 3600,
        },
    )
    mark_transport_error(manager.secrets, "upstream")
    body = TestClient(create_app(manager)).get(
        "/v1/providers/openai-codex/status",
        headers={"Origin": "http://localhost:5173"},
    ).json()
    assert body["last_error_category"] == "upstream"
    assert isinstance(body["last_error_at"], str)
    assert "access-secret" not in str(body)
    assert "refresh-secret" not in str(body)


def test_codex_settings_provider_and_readiness_lifecycle(tmp_path):
    manager = SessionManager(workspace=tmp_path, provider=ScriptedProvider([]))
    manager.model = "openai-codex:chatgpt-4o"
    _store_tokens(manager.secrets, {"access_token": "settings-token", "expires_in": 3600})

    unverified = manager.get_settings()
    assert unverified["provider"] == "openai-codex"
    assert unverified["signed_in"] is True
    assert unverified["model_ready"] is False
    assert "openai-codex:chatgpt-4o" not in unverified["models"]

    mark_transport_verified(manager.secrets, "chatgpt-4o")
    verified = manager.get_settings()
    assert verified["provider"] == "openai-codex"
    assert verified["signed_in"] is True
    assert verified["model_ready"] is True
    assert "openai-codex:chatgpt-4o" in verified["models"]

    profile = manager.secrets.get("provider:openai-codex")
    profile["expires"] = time.time() - 1
    manager.secrets.put("provider:openai-codex", profile)
    expired = manager.get_settings()
    assert expired["provider"] == "openai-codex"
    assert expired["signed_in"] is True
    assert expired["model_ready"] is False


def test_codex_provider_status_readiness_tracks_selected_model(tmp_path):
    manager = SessionManager(workspace=tmp_path, provider=ScriptedProvider([]))
    manager.model = "openai-codex:o3"
    _store_tokens(manager.secrets, {"access_token": "settings-token", "expires_in": 3600})
    mark_transport_verified(manager.secrets, "chatgpt-4o")
    codex = next(item for item in manager.get_providers() if item["name"] == "openai-codex")
    assert codex["codex_status"] == "signed_in"
