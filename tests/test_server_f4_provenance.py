# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Tests for F4 Pipe A: MCP origin provenance, X-Agent-Id/X-Host headers,
Windows-on-POSIX workspace path normalization, and SSE X-Accel-Buffering."""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

import server as botex_server
from botex.chat import ChatMessage, default_chat_manager
from botex.config import (
    MCP_CLIENT_ORIGIN,
    get_mcp_client_origin,
    get_tasks_dir,
    is_cross_host_windows_path,
    resolve_workspace,
)
from botex.security import filter_reserved_tags, sanitize_origin_claim
from botex.server.task_store import load_task_persistent
from botex.server.server_cloud import (
    CloudAuthMiddleware,
    _MCPSseErrorGuard,
    _extract_mcp_origin_from_headers,
    _normalize_origin_claim,
    _sanitize_mcp_client_origin,
)
from botex.server_cloud import app


@pytest.fixture
def client(monkeypatch):
    """Unauthenticated TestClient (Zero Friction Local mode)."""
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN_HASH", raising=False)
    with TestClient(app) as test_client:
        yield test_client


def test_extract_mcp_origin_from_headers():
    assert (
        _extract_mcp_origin_from_headers({b"x-agent-id": b"devin", b"x-host": b"workstation"})
        == "devin@workstation"
    )
    assert _extract_mcp_origin_from_headers({b"x-agent-id": b"zcode"}) == "zcode"
    assert _extract_mcp_origin_from_headers({b"x-host": b"vps-01"}) == "botex@vps-01"
    assert _extract_mcp_origin_from_headers({}) == ""
    # Sanitizes unsafe characters
    assert (
        _extract_mcp_origin_from_headers(
            {b"x-agent-id": b"antigravity;rm -rf", b"x-host": b"host\nname"}
        )
        == "antigravityrm-rf@hostname"
    )


def test_save_memory_uses_explicit_and_contextvar_origin(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    # 1. Explicit origin parameter
    res1 = asyncio.run(
        botex_server.save_memory(
            title="Test Explicit Origin",
            content="Explicit origin body",
            workspace_dir=str(tmp_path),
            scope="local",
            project="swarm",
            origin="devin@host-a",
        )
    )
    assert res1["ok"] is True
    read1 = asyncio.run(
        botex_server.read_memory(
            memory_id=res1["id"],
            workspace_dir=str(tmp_path),
            scope="local",
        )
    )
    assert read1["ok"] is True
    assert read1["metadata"]["source"] == "devin@host-a"

    # 2. ContextVar fallback when origin="" is omitted
    tok = MCP_CLIENT_ORIGIN.set("antigravity@workstation")
    try:
        res2 = asyncio.run(
            botex_server.save_memory(
                title="Test Header Origin",
                content="Header origin body",
                workspace_dir=str(tmp_path),
                scope="local",
                project="swarm",
            )
        )
    finally:
        MCP_CLIENT_ORIGIN.reset(tok)

    assert res2["ok"] is True
    read2 = asyncio.run(
        botex_server.read_memory(
            memory_id=res2["id"],
            workspace_dir=str(tmp_path),
            scope="local",
        )
    )
    assert read2["ok"] is True
    assert read2["metadata"]["source"] == "antigravity@workstation"
    assert get_mcp_client_origin("botex") == "botex"


def test_cross_host_windows_path_detection_and_normalization(monkeypatch, tmp_path: Path):
    monkeypatch.setattr("botex.server.config.os.name", "posix")
    assert is_cross_host_windows_path(r"C:\Users\dev\.ai\harness") is True
    assert is_cross_host_windows_path("D:/Projects/app") is True
    assert is_cross_host_windows_path("/opt/botex/workspace") is False

    # On POSIX, passing a Windows drive path to resolve_workspace falls back to default/cwd
    # instead of concatenating /opt/botex/C:\Users\...
    monkeypatch.chdir(tmp_path)
    resolved = resolve_workspace(r"C:\Users\dev\.ai\harness")
    assert "C:" not in resolved


def test_sse_error_guard_injects_no_buffering_header():
    sent_messages = []

    async def dummy_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})

    async def capture_send(msg):
        sent_messages.append(msg)

    guard = _MCPSseErrorGuard(dummy_app)
    asyncio.run(
        guard(
            {"type": "http", "path": "/mcp/sse"},
            lambda: None,
            capture_send,
        )
    )
    assert len(sent_messages) == 1
    hdrs = dict(sent_messages[0]["headers"])
    assert hdrs.get(b"x-accel-buffering") == b"no"


def test_cloud_auth_middleware_populates_mcp_client_origin(monkeypatch):
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "tok-test")
    seen_origin = []

    async def inner(scope, receive, send):
        seen_origin.append(MCP_CLIENT_ORIGIN.get(""))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = CloudAuthMiddleware(inner)
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/mcp/sse",
        "headers": [
            (b"authorization", b"Bearer tok-test"),
            (b"x-agent-id", b"devin"),
            (b"x-host", b"workstation"),
        ],
    }

    async def _noop_receive():
        return {"type": "http.request", "body": b""}

    async def _noop_send(_msg):
        pass

    asyncio.run(mw(scope, _noop_receive, _noop_send))
    assert seen_origin == ["devin@workstation"]
    assert MCP_CLIENT_ORIGIN.get("") == ""


# ---------------------------------------------------------------------------
# POST /api/memory — server-side origin hardening (PR 3)
# ---------------------------------------------------------------------------


def _post_memory_and_read_source(client, ws: Path, *, payload_extra=None, headers=None) -> str:
    payload = {
        "workspace_dir": str(ws),
        "title": "Origin Probe",
        "content": "provenance check",
        "kind": "context",
        "scope": "local",
    }
    if payload_extra:
        payload.update(payload_extra)
    resp = client.post("/api/memory", json=payload, headers=headers or {})
    assert resp.status_code == 200, resp.text
    mid = resp.json()["id"]
    rd = client.get(f"/api/memory?workspace_dir={ws}&memory_id={mid}&scope=local")
    assert rd.status_code == 200
    entry = rd.json()
    assert entry["ok"] is True
    return str(entry["metadata"].get("source") or "")


@pytest.mark.parametrize("claim", ["human", "operator", "curator", "HUMAN", "attacker@evil"])
def test_post_memory_ignores_client_origin_claim(client, tmp_path: Path, claim: str):
    """body.origin is never trusted: privileged claims are dropped and stored
    provenance always comes from server-side context."""
    source = _post_memory_and_read_source(client, tmp_path, payload_extra={"origin": claim})
    assert source == "cloud_api"
    assert source != "human"


def test_post_memory_records_safe_agent_headers(client, tmp_path: Path):
    """Safe X-Agent-Id/X-Host headers are honored and recorded as 'agent@host'."""
    source = _post_memory_and_read_source(
        client, tmp_path, headers={"X-Agent-Id": "devin", "X-Host": "workstation"}
    )
    assert source == "devin@workstation"
    # A spoofed body claim cannot override header-derived provenance either.
    source2 = _post_memory_and_read_source(
        client,
        tmp_path,
        payload_extra={"origin": "human"},
        headers={"X-Agent-Id": "devin", "X-Host": "workstation"},
    )
    assert source2 == "devin@workstation"


@pytest.mark.parametrize(
    "headers",
    [
        {"X-Agent-Id": "human"},
        {"X-Agent-Id": "operator"},
        {"X-Agent-Id": "curator"},
        {"X-Agent-Id": "curator", "X-Host": "vps"},
    ],
)
def test_post_memory_rejects_reserved_header_claims(client, tmp_path: Path, headers):
    """Reserved identity claims via headers are normalized to 'cloud_api'."""
    source = _post_memory_and_read_source(client, tmp_path, headers=headers)
    assert source == "cloud_api"


def test_sanitize_mcp_client_origin_reserved_and_homoglyph():
    """Unit-level: NFKC folding neutralizes full-width homoglyph claims."""
    assert _sanitize_mcp_client_origin("") == ""
    assert _sanitize_mcp_client_origin("devin@workstation") == "devin@workstation"
    assert _sanitize_mcp_client_origin("devin") == "devin"
    assert _sanitize_mcp_client_origin("botex@vps-01") == "botex@vps-01"
    for claim in (
        "human",
        "HUMAN",
        "ｈｕｍａｎ",  # full-width lookalike folds to ASCII 'human' under NFKC
        "human-curated",
        "operator",
        "curator",
        "curator@vps",
    ):
        assert _sanitize_mcp_client_origin(claim) == "cloud_api"
    assert _normalize_origin_claim("ｈｕｍａｎ@vps") == "human"
    assert _normalize_origin_claim("curator@vps") == "curator"


@pytest.mark.parametrize(
    "raw_agent,expected",
    [
        (b"devin", "devin@workstation"),
        (b"human", "cloud_api"),
        (b"operator", "cloud_api"),
        (b"curator", "cloud_api"),
        # Non-ASCII claim bytes are stripped by the header extractor; the
        # sanitized fallback is the generic 'botex@<host>', never 'human'.
        ("ｈｕｍａｎ".encode("utf-8"), "botex@workstation"),
    ],
)
def test_middleware_sanitizes_api_origin_claims(monkeypatch, raw_agent, expected):
    """CloudAuthMiddleware honors X-Agent-Id/X-Host on /api paths too, but
    reserved identity claims can never survive sanitization."""
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN_HASH", raising=False)
    seen = []

    async def inner(scope, receive, send):
        seen.append(MCP_CLIENT_ORIGIN.get(""))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = CloudAuthMiddleware(inner)
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/memory",
        "client": ("testclient", 50000),
        "headers": [(b"x-agent-id", raw_agent), (b"x-host", b"workstation")],
    }

    async def _noop_receive():
        return {"type": "http.request", "body": b""}

    async def _noop_send(_msg):
        pass

    asyncio.run(mw(scope, _noop_receive, _noop_send))
    assert seen == [expected]
    assert MCP_CLIENT_ORIGIN.get("") == ""


# ---------------------------------------------------------------------------
# Provenance forgery — reserved origin/tag claims on vault write paths
# ---------------------------------------------------------------------------


def test_shared_provenance_helpers_unit():
    """Shared guard helpers: reserved claims fold to '', legit input passes."""
    assert sanitize_origin_claim("") == ""
    assert sanitize_origin_claim("devin@workstation") == "devin@workstation"
    assert sanitize_origin_claim("botex@vps-01") == "botex@vps-01"
    for claim in (
        "human",
        "HUMAN",
        "ｈｕｍａｎ",  # full-width lookalike folds to ASCII 'human' under NFKC
        "human-curated",
        "operator",
        "curator",
        "human@vps",
    ):
        assert sanitize_origin_claim(claim) == ""
    assert filter_reserved_tags(None) is None
    assert filter_reserved_tags(["lesson", "foo"]) == ["lesson", "foo"]
    assert filter_reserved_tags(["human-curated", "frozen", "FROZEN", "#frozen", "x"]) == ["x"]


@pytest.mark.parametrize(
    "claim",
    ["human", "HUMAN", "ｈｕｍａｎ", "human-curated", "operator", "curator", "human@vps"],
)
def test_mcp_save_memory_rejects_forged_origin(tmp_path: Path, monkeypatch, claim: str):
    """origin= on the local MCP tool can never forge privileged provenance:
    reserved claims are dropped and the stored source falls back to real
    session provenance (MCP_CLIENT_ORIGIN context var)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    tok = MCP_CLIENT_ORIGIN.set("devin@workstation")
    try:
        res = asyncio.run(
            botex_server.save_memory(
                title="Forged Origin Probe",
                content="provenance check",
                workspace_dir=str(tmp_path),
                scope="local",
                origin=claim,
            )
        )
    finally:
        MCP_CLIENT_ORIGIN.reset(tok)
    assert res["ok"] is True
    read = asyncio.run(
        botex_server.read_memory(memory_id=res["id"], workspace_dir=str(tmp_path), scope="local")
    )
    assert read["ok"] is True
    assert read["metadata"]["source"] == "devin@workstation"


def test_mcp_save_memory_safe_origin_and_reserved_tags(tmp_path: Path, monkeypatch):
    """A legit origin claim passes through unchanged while freeze-gate
    vocabulary in caller tags is stripped."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    res = asyncio.run(
        botex_server.save_memory(
            title="Tag Probe",
            content="forged tags",
            workspace_dir=str(tmp_path),
            scope="local",
            origin="devin@host",
            tags=["human-curated", "frozen", "FROZEN", "#frozen", "lesson", "foo"],
        )
    )
    assert res["ok"] is True
    read = asyncio.run(
        botex_server.read_memory(memory_id=res["id"], workspace_dir=str(tmp_path), scope="local")
    )
    assert read["ok"] is True
    assert read["metadata"]["source"] == "devin@host"
    assert read["metadata"]["tags"] == ["lesson", "foo"]


def test_post_memory_strips_reserved_tags(client, tmp_path: Path):
    """REST POST /api/memory filters freeze-gate vocabulary from caller tags."""
    payload = {
        "workspace_dir": str(tmp_path),
        "title": "REST Tag Probe",
        "content": "forged tags",
        "kind": "context",
        "scope": "local",
        "tags": ["human-curated", "FROZEN", "operator", "alpha"],
    }
    resp = client.post("/api/memory", json=payload)
    assert resp.status_code == 200, resp.text
    mid = resp.json()["id"]
    rd = client.get(f"/api/memory?workspace_dir={tmp_path}&memory_id={mid}&scope=local")
    assert rd.status_code == 200
    entry = rd.json()
    assert entry["ok"] is True
    assert entry["metadata"]["tags"] == ["alpha"]


def test_save_to_memory_endpoint_strips_reserved_tags(client, tmp_path: Path, monkeypatch):
    """REST chat-export path filters caller tags before reaching the vault."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    sess = default_chat_manager.get_or_create_session(
        session_id="prov-forge-1",
        workspace_dir=str(tmp_path),
        model="test/model",
        provider="test",
    )
    sess.messages.append(ChatMessage(role="user", content="forge tags please"))
    try:
        resp = client.post(
            "/api/chat/sessions/prov-forge-1/save_to_memory",
            json={
                "workspace_dir": str(tmp_path),
                "scope": "local",
                "tags": ["frozen", "human-curated", "chat"],
            },
        )
        assert resp.status_code == 200, resp.text
        mid = resp.json()["memory_id"]
        rd = client.get(f"/api/memory?workspace_dir={tmp_path}&memory_id={mid}&scope=local")
        assert rd.status_code == 200
        assert rd.json()["metadata"]["tags"] == ["chat"]
    finally:
        default_chat_manager._sessions.pop("prov-forge-1", None)


def test_per_call_origin_across_mcp_tools(tmp_path: Path, monkeypatch):
    """start_task, get_task_status, run_subagent, patch_memory_section, and
    botex_report_violation honor explicit per-call origin (and reject reserved claims)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    # 1. patch_memory_section returns explicit origin (and falls back on reserved)
    saved = asyncio.run(
        botex_server.save_memory(
            title="Patch Origin Test",
            content="## Compiled Truth\nInitial",
            workspace_dir=str(tmp_path),
            scope="local",
            origin="zcode@workstation",
        )
    )
    assert saved["ok"] is True
    patched = asyncio.run(
        botex_server.patch_memory_section(
            memory_id=saved["id"],
            section="Compiled Truth",
            new_content="Updated",
            workspace_dir=str(tmp_path),
            scope="local",
            origin="devin@workstation",
        )
    )
    assert patched["ok"] is True
    assert patched["origin"] == "devin@workstation"

    # Reserved origin falls back to session contextvar or 'botex'
    tok = MCP_CLIENT_ORIGIN.set("antigravity@workstation")
    try:
        patched_reserved = asyncio.run(
            botex_server.patch_memory_section(
                memory_id=saved["id"],
                section="Compiled Truth",
                new_content="Updated 2",
                workspace_dir=str(tmp_path),
                scope="local",
                origin="human@workstation",
            )
        )
        assert patched_reserved["origin"] == "antigravity@workstation"
    finally:
        MCP_CLIENT_ORIGIN.reset(tok)

    # 2. run_subagent attaches resolved origin to structured_content
    async def fake_run_botex_task(**kwargs):
        return {
            "ok": True,
            "status": "DONE",
            "summary": "ok",
            "files_touched": [],
            "exec_ran": False,
            "steps": 1,
            "attempts": [],
            "duration_s": 0.01,
            "cost_usd": 0.0,
        }

    monkeypatch.setattr(botex_server, "run_botex_task", fake_run_botex_task)
    sub_res = asyncio.run(
        botex_server.run_subagent(
            task="noop",
            workspace_dir=str(tmp_path),
            origin="devin@workstation",
            provider="openrouter",
        )
    )
    assert sub_res.structured_content["origin"] == "devin@workstation"

    # 3. start_task + get_task_status propagate origin
    async def _run_start_and_poll():
        started = await botex_server.start_task(
            task="noop",
            workspace_dir=str(tmp_path),
            origin="zcode@workstation",
            provider="openrouter",
        )
        assert started["status"] == "QUEUED"
        assert started["origin"] == "zcode@workstation"
        tid = started["task_id"]
        assert (get_tasks_dir(str(tmp_path)) / f"{tid}.json").exists()
        await botex_server._TASKS[tid]["async_task"]
        polled = await botex_server.get_task_status(tid)
        assert polled["status"] == "DONE"
        assert polled["origin"] == "zcode@workstation"
        assert polled["result_data"]["origin"] == "zcode@workstation"
        persisted = load_task_persistent(tid, str(tmp_path))
        assert persisted is not None
        assert persisted["status"] == "DONE"
        assert persisted["collected"] is True
        assert persisted["task"] == "noop"
        assert persisted["request"]["api_key"] == ""

    asyncio.run(_run_start_and_poll())

    # 4. botex_report_violation uses explicit origin as reported_by (with anti-spoofing)
    captured = {}

    def fake_record_incident(**kwargs):
        captured.update(kwargs)
        return {"ok": True, "incident_id": "inc-1"}

    monkeypatch.setattr(botex_server, "_record_incident", fake_record_incident)
    rep = asyncio.run(
        botex_server.botex_report_violation(
            offender="zcode-headless",
            violation_code="SCOPE_01",
            workspace_dir=str(tmp_path),
            origin="devin@workstation",
        )
    )
    assert rep["ok"] is True
    assert captured["reported_by"] == "devin@workstation"

    # Spoofed 'botex' origin still maps to 'peer-client'
    asyncio.run(
        botex_server.botex_report_violation(
            offender="zcode-headless",
            violation_code="SCOPE_01",
            workspace_dir=str(tmp_path),
            origin="botex@workstation",
        )
    )
    assert captured["reported_by"] == "peer-client"
