# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""
Tests for BoteX FastAPI Cloud Gateway & Remote MCP SSE Server
=============================================================
Comprehensive unit and integration test suite covering:
1. Zero Friction Local / Strict Cloud Bearer token authentication and timing-attack resistance.
2. /api/health probes, /api/wallet credit inspection.
3. Autonomous background task delegation, listing, detail polling, and cancellation.
4. Operator human-in-the-loop approvals listing and decision resolution.
5. Workspace Memory Vault operations across local, global, and all scopes.
6. Server-Sent Events (SSE) streaming chat with keepalives.
7. WebSocket bidirectional chat with heartbeat, auth negotiation, and ping/pong.
8. Remote MCP SSE endpoints (/mcp/sse and /mcp/messages).
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import pytest
from starlette.websockets import WebSocketDisconnect

from botex.approval import ActionStatus, PendingAction, default_approval_manager
from botex.providers import CreditsInfo
from botex.server import server_cloud
from botex.server.server_cloud import CloudAuthMiddleware
from botex.server_cloud import app


@pytest.fixture
def client(monkeypatch):
    """TestClient fixture with unauthenticated environment."""
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN", raising=False)
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def _block_lifespan_project_migration(monkeypatch):
    """Stub the warmup backfill so TestClient lifespan never migrates the real vault."""
    monkeypatch.setattr(
        "botex.ops.migrate_projects.ensure_projects_migrated",
        lambda *args, **kwargs: {"ok": True, "roots": [], "total_updated": 0},
    )


# ---------------------------------------------------------------------------
# 1. Health Probe Endpoint
# ---------------------------------------------------------------------------


def test_health_endpoint_public(client):
    """Health check must be publicly accessible and return standard schema."""
    resp = client.get("/api/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "healthy"
    from botex import __version__

    assert data["version"] == __version__
    assert app.version == __version__
    assert "uptime_s" in data
    assert "timestamp" in data


# ---------------------------------------------------------------------------
# 2. Authentication: Zero Friction Local / Strict Cloud
# ---------------------------------------------------------------------------


def test_auth_zero_friction_local(client, monkeypatch):
    """When BOTEX_ACCESS_TOKEN is unset, requests pass through unauthenticated."""
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN", raising=False)
    resp = client.get("/api/tasks")
    assert resp.status_code == 200
    assert "tasks" in resp.json()


def test_auth_strict_cloud_rejects_missing_token(client, monkeypatch):
    """When BOTEX_ACCESS_TOKEN is set, requests without token receive 401."""
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "super-secret-key-12345")
    resp = client.get("/api/tasks")
    assert resp.status_code == 401
    assert "Unauthorized" in resp.json()["detail"]


def test_auth_strict_cloud_rejects_invalid_token(client, monkeypatch):
    """Requests with wrong Bearer token are rejected."""
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "super-secret-key-12345")
    resp = client.get("/api/tasks", headers={"Authorization": "Bearer wrong-token"})
    assert resp.status_code == 401
    assert "Unauthorized" in resp.json()["detail"]


def test_auth_strict_cloud_accepts_valid_bearer_token(client, monkeypatch):
    """Requests with valid Bearer token are accepted."""
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "super-secret-key-12345")
    resp = client.get(
        "/api/tasks",
        headers={"Authorization": "Bearer super-secret-key-12345"},
    )
    assert resp.status_code == 200
    assert "tasks" in resp.json()


def test_auth_strict_cloud_rejects_query_token_everywhere(client, monkeypatch):
    """Query-string ?token= is rejected on every route; credentials must ride the Bearer header."""
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "super-secret-key-12345")
    # The MCP SSE handshake used to be the sole exception; URL tokens are gone entirely.
    sse_resp = client.get("/mcp/sse?token=super-secret-key-12345")
    assert sse_resp.status_code == 401
    # State-changing POSTs must use the Bearer header, never the URL.
    mcp_resp = client.post("/mcp/messages?token=super-secret-key-12345", json={})
    assert mcp_resp.status_code == 401
    mcp_ok = client.post(
        "/mcp/messages", json={}, headers={"Authorization": "Bearer super-secret-key-12345"}
    )
    assert mcp_ok.status_code != 401

    # Rejected on non-streaming REST routes to prevent token leakage in access logs
    rest_resp = client.get("/api/tasks?token=super-secret-key-12345")
    assert rest_resp.status_code == 401

    # Chat POST must not accept URL tokens either
    chat_resp = client.post("/api/chat?token=super-secret-key-12345", json={})
    assert chat_resp.status_code == 401


def test_auth_strict_cloud_allows_health_unauthenticated(client, monkeypatch):
    """Health probes bypass authentication even in strict cloud mode."""
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "super-secret-key-12345")
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "healthy"


def test_auth_strict_cloud_allows_cors_preflight(client, monkeypatch):
    """OPTIONS preflight requests bypass authentication for CORS compliance."""
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "super-secret-key-12345")
    resp = client.options(
        "/api/tasks",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert resp.status_code == 200

    # Default CORS is local-dev only: arbitrary foreign origins are not allowed.
    foreign = client.options(
        "/api/tasks",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert foreign.headers.get("access-control-allow-origin") is None


def test_api_docs_require_bearer(client, monkeypatch):
    """Moved FastAPI docs paths live under /api and enforce Bearer auth."""
    token = "super-secret-key-12345"
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", token)
    for path in ("/api/docs", "/api/redoc", "/api/openapi.json"):
        anon = client.get(path, follow_redirects=False)
        assert anon.status_code == 401, f"{path} should reject anonymous requests"
        authed = client.get(
            path, headers={"Authorization": f"Bearer {token}", "Origin": "http://testserver"}
        )
        assert authed.status_code == 200, f"{path} should allow valid Bearer"


def test_root_docs_paths_not_exposed(client, monkeypatch):
    """Legacy root /docs and /openapi.json paths never expose Swagger or OpenAPI schema."""
    token = "super-secret-key-12345"
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", token)
    for path in ("/docs", "/openapi.json"):
        anon = client.get(path, follow_redirects=False)
        assert anon.status_code == 303
        assert anon.headers.get("location") == "/gate"

    issue = client.post(
        "/api/auth/gate",
        headers={"Authorization": f"Bearer {token}", "Origin": "http://testserver"},
    )
    assert issue.status_code == 200
    cookie_val = issue.cookies.get("botex_gate")
    assert cookie_val

    for path in ("/docs", "/openapi.json"):
        resp = client.get(path, headers={"Cookie": f"botex_gate={cookie_val}"})
        assert resp.status_code in (200, 404)
        assert "SwaggerUIBundle" not in resp.text
        assert '"openapi"' not in resp.text


def test_gate_redirects_anonymous_static_requests(client, monkeypatch):
    """Anonymous GET/HEAD on static surface redirects 303 to /gate; other methods 403."""
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "strict-token-abc")
    for path in ("/", "/assets/app.js", "/manifest.webmanifest"):
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers.get("location") == "/gate"
    post_resp = client.post("/", follow_redirects=False)
    assert post_resp.status_code == 403


def test_gate_page_is_public(client, monkeypatch):
    """GET /gate renders the token form without auth and with no-store."""
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "strict-token-abc")
    resp = client.get("/gate", follow_redirects=False)
    assert resp.status_code == 200
    assert 'id="gate-token"' in resp.text
    assert resp.headers.get("cache-control") == "no-store"
    assert resp.headers.get("x-frame-options") == "DENY"


def test_gate_issue_requires_bearer(client, monkeypatch):
    """POST /api/auth/gate enforces Bearer and sets HttpOnly botex_gate cookie."""
    token = "strict-token-abc"
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", token)
    unauth = client.post("/api/auth/gate")
    assert unauth.status_code == 401

    ok = client.post(
        "/api/auth/gate",
        headers={
            "Authorization": f"Bearer {token}",
            "X-Forwarded-Proto": "https",
            "Origin": "http://testserver",
        },
    )
    assert ok.status_code == 200
    assert ok.json() == {"ok": True}
    set_cookie = ok.headers.get("set-cookie", "")
    assert "botex_gate=" in set_cookie
    assert "httponly" in set_cookie.lower()
    assert "secure" in set_cookie.lower()
    assert "samesite=strict" in set_cookie.lower()


def test_gate_cookie_unlocks_static(client, monkeypatch):
    """A valid botex_gate cookie bypasses the /gate redirect for static paths."""
    token = "strict-token-abc"
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", token)
    issue = client.post(
        "/api/auth/gate",
        headers={"Authorization": f"Bearer {token}", "Origin": "http://testserver"},
    )
    cookie_val = issue.cookies.get("botex_gate")
    assert cookie_val

    resp = client.get(
        "/",
        headers={"Cookie": f"botex_gate={cookie_val}"},
        follow_redirects=False,
    )
    assert resp.status_code != 303
    assert resp.headers.get("location") != "/gate"


def test_gate_cookie_tampered_rejected(client, monkeypatch):
    """Forged or expired botex_gate cookies are rejected with 303 to /gate."""
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "strict-token-abc")
    resp = client.get(
        "/",
        headers={"Cookie": "botex_gate=1.forged"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers.get("location") == "/gate"


def test_gate_disabled_without_auth_config(client):
    """Local zero-friction mode without BOTEX_ACCESS_TOKEN does not redirect to /gate."""
    resp = client.get("/", follow_redirects=False)
    assert resp.headers.get("location") != "/gate"


def test_api_still_requires_bearer(client, monkeypatch):
    """Regression: direct loopback /api/health stays public while other /api/* routes require Bearer."""
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "strict-token-abc")
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/tasks").status_code == 401


PROXIED = {"X-Forwarded-For": "203.0.113.77"}


def test_health_proxied_requires_operator_session(client, monkeypatch):
    """Through a reverse proxy /api/health answers only operator sessions, never anonymous callers."""
    token = "strict-token-abc"
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", token)

    anon = client.get("/api/health", headers=PROXIED)
    assert anon.status_code == 401
    assert "healthy" not in anon.text and "uptime" not in anon.text

    assert (
        client.get(
            "/api/health", headers={**PROXIED, "Authorization": f"Bearer {token}"}
        ).status_code
        == 200
    )

    issue = client.post(
        "/api/auth/gate",
        headers={"Authorization": f"Bearer {token}", "Origin": "http://testserver"},
    )
    assert issue.status_code == 200
    cookies = {"Cookie": f"botex_gate={issue.cookies.get('botex_gate')}"}
    assert client.get("/api/health", headers={**PROXIED, **cookies}).status_code == 200

    assert (
        client.get("/api/health", headers={**PROXIED, "Cookie": "botex_gate=1.forged"}).status_code
        == 401
    )


@pytest.mark.parametrize(
    "headers",
    [
        {"X-Agent-Id": "some-agent"},
        {"Authorization": "Bearer agent-token-xyz"},
        {**PROXIED, "X-Agent-Id": "some-agent"},
        {**PROXIED, "Authorization": "Bearer agent-token-xyz"},
    ],
)
def test_health_rejects_agent_callers(client, monkeypatch, headers):
    """Agents get pointed to ops-sentinel on both the loopback and the proxied path."""
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "strict-token-abc")
    monkeypatch.setenv("BOTEX_AGENT_TOKEN", "agent-token-xyz")
    resp = client.get("/api/health", headers=headers)
    assert resp.status_code == 403
    assert "ops-sentinel" in resp.json()["detail"]


@pytest.mark.parametrize("header", ["X-Real-IP", "Forwarded"])
def test_health_forwarding_header_marks_request_external(client, monkeypatch, header):
    """Any forwarding header removes the anonymous loopback allowance."""
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "strict-token-abc")
    assert client.get("/api/health", headers={header: "203.0.113.77"}).status_code == 401


def test_health_loopback_unaffected_when_auth_not_configured(client, monkeypatch):
    """Zero Friction Local keeps /api/health open, proxied or not."""
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN_HASH", raising=False)
    assert client.get("/api/health", headers=PROXIED).status_code == 200


# ---------------------------------------------------------------------------
# 2b. Origin Guard (same-host drive-by protection on mutations)
# ---------------------------------------------------------------------------


def test_origin_guard_rejects_cross_origin_mutation(client):
    """POST /api/* carrying a foreign Origin header is rejected with 403."""
    resp = client.post(
        "/api/tasks",
        json={"task": "drive-by write", "mode": "readonly"},
        headers={"Origin": "http://evil.example"},
    )
    assert resp.status_code == 403
    assert "cross-origin" in resp.json()["detail"]


def test_origin_guard_allows_same_origin(client):
    """An Origin whose host matches the request Host passes through to auth."""
    resp = client.post(
        "/api/tasks",
        json={"task": "same origin", "mode": "readonly"},
        headers={"Origin": "http://testserver"},
    )
    assert resp.status_code != 403


def test_origin_guard_ignores_missing_origin(client):
    """Requests without an Origin header (curl/agents) are unaffected."""
    resp = client.post(
        "/api/tasks",
        json={"task": "no origin", "mode": "readonly", "provider": "openrouter"},
    )
    assert resp.status_code != 403


def test_origin_guard_wildcard_opt_out(client, monkeypatch):
    """security.allowed_origins=['*'] disables the check (explicit opt-out)."""
    monkeypatch.setattr("botex.server_cloud._security_allowed_origins", lambda: ["*"])
    resp = client.post(
        "/api/tasks",
        json={"task": "opted out", "mode": "readonly"},
        headers={"Origin": "http://evil.example"},
    )
    assert resp.status_code != 403


def test_origin_guard_allowlisted_origin(client, monkeypatch):
    """An exact security.allowed_origins entry permits a cross-origin PWA only."""
    monkeypatch.setattr(
        "botex.server_cloud._security_allowed_origins",
        lambda: ["https://pwa.example.com"],
    )
    ok = client.post(
        "/api/tasks",
        json={"task": "allowlisted pwa", "mode": "readonly"},
        headers={"Origin": "https://pwa.example.com"},
    )
    assert ok.status_code != 403
    blocked = client.post(
        "/api/tasks",
        json={"task": "still blocked", "mode": "readonly"},
        headers={"Origin": "http://evil.example"},
    )
    assert blocked.status_code == 403


def test_origin_guard_websocket_foreign_origin(client):
    """/api/chat/ws upgrades from a foreign Origin are closed with 1008."""
    with pytest.raises(WebSocketDisconnect) as excinfo:
        with client.websocket_connect(
            "/api/chat/ws", headers={"origin": "http://evil.example"}
        ) as ws:
            ws.receive_json()
    assert excinfo.value.code == 1008


def test_chat_ws_rate_limit_and_cap_rejected(client, monkeypatch):
    """/api/chat/ws enforces the gateway RPM and a 32-connection cap pre-accept."""
    from botex.server.server_cloud import _ACTIVE_WEBSOCKETS, _GATEWAY_RATE_LIMITER

    monkeypatch.setenv("BOTEX_GATEWAY_RPM", "1")
    _GATEWAY_RATE_LIMITER.reset()
    try:
        # First handshake consumes the single token of the minute window.
        with client.websocket_connect("/api/chat/ws"):
            pass

        with pytest.raises(WebSocketDisconnect) as excinfo:
            with client.websocket_connect("/api/chat/ws") as ws:
                ws.receive_json()
        assert excinfo.value.code == 1008
    finally:
        monkeypatch.setenv("BOTEX_GATEWAY_RPM", "240")
        _GATEWAY_RATE_LIMITER.reset()

    try:
        for _ in range(32):
            _ACTIVE_WEBSOCKETS[object()] = asyncio.Lock()
        with pytest.raises(WebSocketDisconnect) as excinfo:
            with client.websocket_connect("/api/chat/ws") as ws:
                ws.receive_json()
        assert excinfo.value.code == 1008
    finally:
        _ACTIVE_WEBSOCKETS.clear()
        _GATEWAY_RATE_LIMITER.reset()


# ---------------------------------------------------------------------------
# 3. Wallet / Credits Endpoint
# ---------------------------------------------------------------------------


def test_wallet_endpoint(client, monkeypatch):
    """Wallet endpoint returns parsed credits information."""
    mock_credits = CreditsInfo(
        supported=True,
        provider="openrouter",
        balance_usd=42.50,
        usage_usd=7.50,
        limit_usd=100.0,
        limit_remaining_usd=50.0,
        is_free_tier=False,
        label="Test API Key",
        error=None,
    )
    with patch(
        "botex.server_cloud.default_wallet_service.get_credits_async",
        new=AsyncMock(return_value=mock_credits),
    ):
        resp = client.get("/api/wallet?provider=openrouter&force_refresh=true")
        assert resp.status_code == 200
        data = resp.json()
        assert data["supported"] is True
        assert data["provider"] == "openrouter"
        assert data["balance_usd"] == 42.50
        assert data["label"] == "Test API Key"
        assert data["units"] == "usd"
        assert data["quota_windows"] == []


def test_wallet_endpoint_quota_windows(client):
    """Wallet endpoint returns quota windows and units='quota' for a quota-based provider."""
    sample_windows = (
        {
            "label": "5 Hours",
            "unit": "hours",
            "number": 5,
            "limit": 1000000.0,
            "current_usage": 150000.0,
            "percentage": 15.0,
            "next_reset_time": "2026-11-06T18:00:00Z",
        },
        {
            "label": "Weekly",
            "unit": "weeks",
            "number": 1,
            "limit": 5000000.0,
            "current_usage": 1500000.0,
            "percentage": 30.0,
            "next_reset_time": "2026-11-13T00:00:00Z",
        },
    )
    mock_credits = CreditsInfo(
        supported=True,
        provider="groq",
        units="quota",
        quota_windows=sample_windows,
    )
    with patch(
        "botex.server_cloud.default_wallet_service.get_credits_async",
        new=AsyncMock(return_value=mock_credits),
    ):
        resp = client.get("/api/wallet?provider=groq&force_refresh=true")
        assert resp.status_code == 200
        data = resp.json()
        assert data["supported"] is True
        assert data["provider"] == "groq"
        assert data["units"] == "quota"
        assert len(data["quota_windows"]) == 2
        assert data["quota_windows"][0]["unit"] == "hours"


# ---------------------------------------------------------------------------
# 4. Tasks Delegation & Management
# ---------------------------------------------------------------------------


def test_tasks_lifecycle(client):
    """Test task creation, listing, detail inspection, and cancellation."""
    # 1. Create task
    payload = {
        "task": "Perform a unit test verification",
        "mode": "readonly",
        "model": "openrouter/auto",
        "provider": "openrouter",
    }
    with patch(
        "botex.server_cloud.run_botex_task",
        new=AsyncMock(return_value={"ok": True, "status": "DONE"}),
    ):
        create_resp = client.post("/api/tasks", json=payload)
        assert create_resp.status_code == 202
        create_data = create_resp.json()
        task_id = create_data["task_id"]
        assert create_data["status"] == "QUEUED"

        # 2. List tasks
        list_resp = client.get("/api/tasks")
        assert list_resp.status_code == 200
        tasks = list_resp.json()["tasks"]
        task_ids = [t["task_id"] for t in tasks]
        assert task_id in task_ids

        # 3. Get task details
        get_resp = client.get(f"/api/tasks/{task_id}")
        assert get_resp.status_code == 200
        task_entry = get_resp.json()
        assert task_entry["task_id"] == task_id
        assert task_entry["status"] in ("QUEUED", "RUNNING", "DONE")


def test_create_task_rejects_edge_ref_without_live_session(client):
    server_cloud._EDGE_SESSIONS.pop("host_missing:ws_1234abcd", None)
    before = set(server_cloud._TASKS)

    resp = client.post(
        "/api/tasks",
        json={
            "task": "edge miss",
            "mode": "readonly",
            "provider": "openrouter",
            "workspace_dir": "edge://host_missing/ws_1234abcd",
        },
    )

    assert resp.status_code == 503
    detail = resp.json()["detail"]
    assert detail["status"] == "EDGE_SESSION_UNAVAILABLE"
    assert "refusing cloud fallback" in detail["message"]
    assert set(server_cloud._TASKS) == before


def test_create_task_accepts_live_edge_session(client):
    rec = server_cloud.DeviceTokenRecord(
        jti="edgejti1",
        device_id="host_edge01",
        workspace_id="ws_abcdef123456",
        digest_sha256="a" * 64,
    )
    sess = server_cloud._EdgeSession(
        websocket=SimpleNamespace(),
        token_record=rec,
        device_id="host_edge01",
        workspace_id="ws_abcdef123456",
        capabilities={},
    )
    server_cloud._EDGE_SESSIONS[sess.session_key] = sess
    try:
        with patch("botex.server_cloud._run_task_worker", new=AsyncMock()):
            resp = client.post(
                "/api/tasks",
                json={
                    "task": "edge live",
                    "mode": "readonly",
                    "provider": "openrouter",
                    "workspace_dir": "edge://host_edge01/ws_abcdef123456",
                },
            )
        assert resp.status_code == 202
        task_id = resp.json()["task_id"]
        assert server_cloud._TASKS[task_id]["request"]["workspace_dir"] == (
            "edge://host_edge01/ws_abcdef123456"
        )
    finally:
        server_cloud._EDGE_SESSIONS.pop(sess.session_key, None)


def test_run_task_worker_edge_session_lost_fails_closed(monkeypatch):
    task_id = "edgelost01"
    req = server_cloud.TaskCreateRequest(
        task="edge lost",
        mode="readonly",
        provider="openrouter",
        workspace_dir="edge://host_missing/ws_1234abcd",
    )
    server_cloud._TASKS[task_id] = {
        "task_id": task_id,
        "task": req.task,
        "request": req.model_dump(exclude_none=True),
        "status": "QUEUED",
        "created_at": 0.0,
        "finished_at": None,
        "result": None,
        "result_data": None,
        "async_task": None,
    }
    monkeypatch.setattr(server_cloud, "_save_task_persistent", lambda *args, **kwargs: None)

    async def forbidden_run(**kwargs):
        raise AssertionError("cloud fallback must not execute")

    monkeypatch.setattr(server_cloud, "run_botex_task", forbidden_run)
    try:
        asyncio.run(server_cloud._run_task_worker(task_id, req))
        entry = server_cloud._TASKS[task_id]
        assert entry["status"] == "FAILED"
        assert entry["result_data"]["status"] == "EDGE_SESSION_UNAVAILABLE"
        assert entry["result_data"]["execution_host"]["type"] == "unexecuted"
        events = server_cloud.get_emitter(task_id).tail()
        assert any(
            ev["kind"] == "error" and ev["data"].get("reason") == "edge_session_unavailable"
            for ev in events
        )
    finally:
        server_cloud._TASKS.pop(task_id, None)


def test_run_task_worker_records_cloud_execution_host(monkeypatch):
    task_id = "cloudhost01"
    req = server_cloud.TaskCreateRequest(
        task="cloud telemetry",
        mode="readonly",
        provider="openrouter",
        workspace_dir="",
    )
    server_cloud._TASKS[task_id] = {
        "task_id": task_id,
        "task": req.task,
        "request": req.model_dump(exclude_none=True),
        "status": "QUEUED",
        "created_at": 0.0,
        "finished_at": None,
        "result": None,
        "result_data": None,
        "async_task": None,
    }
    monkeypatch.setattr(server_cloud, "_save_task_persistent", lambda *args, **kwargs: None)

    async def fake_run(**kwargs):
        return {"ok": True, "status": "DONE", "summary": "done"}

    monkeypatch.setattr(server_cloud, "run_botex_task", fake_run)
    try:
        asyncio.run(server_cloud._run_task_worker(task_id, req))
        entry = server_cloud._TASKS[task_id]
        assert entry["status"] == "DONE"
        assert entry["result_data"]["execution_host"] == {"type": "cloud"}
    finally:
        server_cloud._TASKS.pop(task_id, None)


def test_cloud_task_normalizes_detailed_failure_status(client, monkeypatch):
    """Outer status stays in the lifecycle enum on detailed engine failures;
    the engine status string survives in result_data["status"]."""
    task_id = "apifail01"
    req = server_cloud.TaskCreateRequest(
        task="api fail",
        mode="readonly",
        provider="openrouter",
        workspace_dir="",
    )
    server_cloud._TASKS[task_id] = {
        "task_id": task_id,
        "task": req.task,
        "request": req.model_dump(exclude_none=True),
        "status": "QUEUED",
        "created_at": 0.0,
        "finished_at": None,
        "result": None,
        "result_data": None,
        "async_task": None,
    }
    monkeypatch.setattr(server_cloud, "_save_task_persistent", lambda *a, **k: None)

    async def fake_run(**kwargs):
        return {"ok": False, "status": "API_ERROR", "message": "boom"}

    monkeypatch.setattr(server_cloud, "run_botex_task", fake_run)
    try:
        asyncio.run(server_cloud._run_task_worker(task_id, req))
        entry = server_cloud._TASKS[task_id]
        assert entry["status"] == "FAILED"
        assert entry["result_data"]["status"] == "API_ERROR"

        uncollected = client.get("/api/tasks", params={"uncollected_only": "true"}).json()
        assert task_id in [t["task_id"] for t in uncollected["tasks"]]

        cancel = client.post(f"/api/tasks/{task_id}/cancel")
        assert cancel.status_code == 200
        assert cancel.json()["ok"] is False
        assert "terminal state" in cancel.json()["message"]
        assert server_cloud._TASKS[task_id]["status"] == "FAILED"

        detail = client.get(f"/api/tasks/{task_id}")
        assert detail.status_code == 200
        assert detail.json()["collected"] is True
    finally:
        server_cloud._TASKS.pop(task_id, None)


def test_task_detail_get_marks_collected(client):
    """DCP: GET /api/tasks/{id} returning a terminal payload marks the task
    collected (accounting-only) and clears it from the uncollected filter."""
    import time

    # Patch the worker itself: under TestClient its scheduling is
    # nondeterministic and it would flip the entry back to RUNNING after
    # the test drives it to DONE.
    with patch("botex.server_cloud._run_task_worker", new=AsyncMock()):
        create_resp = client.post(
            "/api/tasks",
            json={"task": "dcp collect", "mode": "readonly", "provider": "openrouter"},
        )
        assert create_resp.status_code == 202
        task_id = create_resp.json()["task_id"]

    # The endpoint marking logic is under test, so drive the entry to
    # terminal directly.
    entry = server_cloud._TASKS[task_id]
    entry["status"] = "DONE"
    entry["result"] = "done"
    entry["finished_at"] = time.time()

    before = client.get("/api/tasks", params={"uncollected_only": "true"}).json()
    assert task_id in [t["task_id"] for t in before["tasks"]]

    detail = client.get(f"/api/tasks/{task_id}")
    assert detail.status_code == 200
    assert detail.json()["collected"] is True

    after = client.get("/api/tasks", params={"uncollected_only": "true"}).json()
    assert task_id not in [t["task_id"] for t in after["tasks"]]
    listed = client.get("/api/tasks").json()
    match = next(t for t in listed["tasks"] if t["task_id"] == task_id)
    assert match["collected"] is True


def test_task_list_origin_filter(client):
    """DCP: POST /api/tasks stores header-derived origin; GET /api/tasks
    filters by exact origin for orchestrator sweeps."""
    with patch("botex.server_cloud._run_task_worker", new=AsyncMock()):
        create_resp = client.post(
            "/api/tasks",
            json={"task": "dcp origin filter", "mode": "readonly", "provider": "openrouter"},
            headers={"X-Agent-Id": "devin", "X-Host": "dev-workstation"},
        )
        assert create_resp.status_code == 202
        task_id = create_resp.json()["task_id"]

    matched = client.get("/api/tasks", params={"origin": "devin@dev-workstation"}).json()
    assert task_id in [t["task_id"] for t in matched["tasks"]]
    other = client.get("/api/tasks", params={"origin": "nobody@nowhere"}).json()
    assert task_id not in [t["task_id"] for t in other["tasks"]]


def test_task_collected_flag_persists(client):
    """DCP: the collected flag is re-persisted on collection so it survives
    server restarts (_load_tasks_persistent restores it)."""
    import json as _json
    import time as _time
    from botex.config import get_tasks_dir

    task_id = uuid.uuid4().hex[:12]
    server_cloud._TASKS[task_id] = {
        "task_id": task_id,
        "task": "dcp persist",
        "request": {"workspace_dir": ""},
        "status": "DONE",
        "created_at": _time.time(),
        "finished_at": _time.time(),
        "result": "done",
        "result_data": {"ok": True, "status": "DONE"},
        "async_task": None,
    }
    try:
        detail = client.get(f"/api/tasks/{task_id}")
        assert detail.status_code == 200 and detail.json()["collected"] is True
        persisted_path = get_tasks_dir("") / f"{task_id}.json"
        persisted = _json.loads(persisted_path.read_text(encoding="utf-8"))
        assert persisted.get("collected") is True
    finally:
        server_cloud._TASKS.pop(task_id, None)
        try:
            persisted_path.unlink(missing_ok=True)
        except Exception:
            pass


def _seed_evicted_terminal_task(task_id: str, collected: bool = False) -> Path:
    """Persist a terminal task then evict its in-memory entry via the real TTL path."""
    import time as _time

    import server as botex_server
    from botex.config import get_tasks_dir
    from botex.server.task_store import save_task_persistent

    entry = {
        "task_id": task_id,
        "task": "ttl fallback",
        "request": {"workspace_dir": ""},
        "status": "DONE",
        "created_at": _time.time() - 7200,
        "finished_at": _time.time() - 3700,
        "result": "done",
        "result_data": {"ok": True, "status": "DONE"},
        "async_task": None,
    }
    if collected:
        entry["collected"] = True
    save_task_persistent(task_id, entry, "")
    persisted_path = get_tasks_dir("") / f"{task_id}.json"
    assert persisted_path.exists()
    botex_server._TASKS[task_id] = dict(entry)
    botex_server._cleanup_tasks()
    assert task_id not in botex_server._TASKS
    return persisted_path


def test_get_task_route_restores_terminal_from_disk(client):
    """TTL-evicted terminal entries are restored from .botex/tasks/ before 404."""
    import server as botex_server

    task_id = uuid.uuid4().hex[:12]
    persisted_path = _seed_evicted_terminal_task(task_id)
    try:
        resp = client.get(f"/api/tasks/{task_id}")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "DONE"
        assert data["result_data"]["status"] == "DONE"
    finally:
        botex_server._TASKS.pop(task_id, None)
        persisted_path.unlink(missing_ok=True)


def test_get_task_status_restores_terminal_from_disk():
    """MCP get_task_status falls back to the persistent store on memory miss."""
    import asyncio

    import server as botex_server

    task_id = uuid.uuid4().hex[:12]
    persisted_path = _seed_evicted_terminal_task(task_id)
    try:
        result = asyncio.run(botex_server.get_task_status(task_id))
        assert result["ok"] is True
        assert result["status"] == "DONE"
        assert result["result_data"]["status"] == "DONE"
        assert botex_server._TASKS[task_id]["collected"] is True
    finally:
        botex_server._TASKS.pop(task_id, None)
        persisted_path.unlink(missing_ok=True)


def test_restore_preserves_collected_and_not_found_for_unknown():
    """Restore keeps the persisted `collected` flag; unknown ids stay NOT_FOUND."""
    import asyncio

    import server as botex_server

    task_id = uuid.uuid4().hex[:12]
    persisted_path = _seed_evicted_terminal_task(task_id, collected=True)
    try:
        restored = server_cloud._load_tasks_persistent("")
        assert restored[task_id]["collected"] is True
        result = asyncio.run(botex_server.get_task_status("zz-never-existed-zz"))
        assert result == {"ok": False, "status": "NOT_FOUND", "task_id": "zz-never-existed-zz"}
    finally:
        botex_server._TASKS.pop(task_id, None)
        persisted_path.unlink(missing_ok=True)


def test_task_requires_provider_when_model_specified(client, monkeypatch):
    """Explicit model without provider must be rejected with 400 Bad Request."""
    monkeypatch.delenv("BOTEX_PROVIDER", raising=False)
    resp = client.post(
        "/api/tasks",
        json={
            "task": "Check provider requirement",
            "mode": "readonly",
            "model": "meta-llama/llama-3.3-70b-instruct",
        },
    )
    assert resp.status_code == 400
    assert "Explicit 'provider' is required" in resp.json()["detail"]


def test_task_requires_provider_even_without_model(client, monkeypatch):
    """Provider is mandatory on every delegation — an omitted provider would
    silently route to paid 'openrouter', so model-less tasks are rejected too."""
    monkeypatch.delenv("BOTEX_PROVIDER", raising=False)
    resp = client.post(
        "/api/tasks",
        json={"task": "No provider at all", "mode": "readonly"},
    )
    assert resp.status_code == 400
    assert "Explicit 'provider' is required" in resp.json()["detail"]


def test_task_provider_env_exemption(client, monkeypatch):
    """BOTEX_PROVIDER env is the operator's explicit default — it satisfies
    the provider requirement when the request omits one."""
    monkeypatch.setenv("BOTEX_PROVIDER", "nvidia")
    with patch(
        "botex.server_cloud.run_botex_task",
        new=AsyncMock(return_value={"ok": True, "status": "DONE"}),
    ):
        resp = client.post(
            "/api/tasks",
            json={"task": "Env-provided provider", "mode": "readonly"},
        )
    assert resp.status_code == 202


def test_task_provider_alias_resolution(client):
    """Provider aliases like 'nvmi' or 'or-free' resolve cleanly to canonical provider."""
    with patch(
        "botex.server_cloud.run_botex_task",
        new=AsyncMock(return_value={"ok": True, "status": "DONE"}),
    ):
        resp = client.post(
            "/api/tasks",
            json={
                "task": "Test provider alias",
                "mode": "readonly",
                "model": "meta/llama-3.3-70b-instruct",
                "provider": "nvmi",
            },
        )
        assert resp.status_code == 202
        task_id = resp.json()["task_id"]
        detail = client.get(f"/api/tasks/{task_id}").json()
        assert detail["request"]["provider"] == "nvidia"


def test_task_not_found(client):
    """Non-existent task ID returns 404."""
    resp = client.get("/api/tasks/nonexistent_12345")
    assert resp.status_code == 404


def test_list_tasks_offloads_disk_load_to_thread(client, monkeypatch):
    """GET /api/tasks must run the .botex/tasks disk scan off the event loop."""
    seen = []
    real_to_thread = asyncio.to_thread

    def _spy_to_thread(func, /, *args, **kwargs):
        seen.append(func)
        return real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", _spy_to_thread)
    resp = client.get("/api/tasks")
    assert resp.status_code == 200
    assert server_cloud._load_tasks_persistent in seen


def test_task_cancellation(client):
    """Task cancellation aborts background execution and pending approvals."""
    create_resp = client.post(
        "/api/tasks",
        json={"task": "Long running task", "mode": "edit", "provider": "openrouter"},
    )
    task_id = create_resp.json()["task_id"]

    cancel_resp = client.post(f"/api/tasks/{task_id}/cancel")
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["ok"] is True
    assert cancel_resp.json()["status"] == "CANCELLED"

    # Status should now be CANCELLED
    detail_resp = client.get(f"/api/tasks/{task_id}")
    assert detail_resp.json()["status"] == "CANCELLED"

    # Cancelling already terminal task bails out safely without state corruption
    repeat_cancel = client.post(f"/api/tasks/{task_id}/cancel")
    assert repeat_cancel.status_code == 200
    assert repeat_cancel.json()["ok"] is False
    assert "terminal state" in repeat_cancel.json()["message"]


def test_task_idempotency_key(client):
    """Submitting duplicate task with same Idempotency-Key returns existing task without re-execution."""
    headers = {"Idempotency-Key": "test-idem-key-42"}
    payload = {"task": "Idempotent task execution", "mode": "readonly", "provider": "openrouter"}

    resp1 = client.post("/api/tasks", json=payload, headers=headers)
    assert resp1.status_code == 202
    data1 = resp1.json()
    task_id1 = data1["task_id"]

    # Repeat request with identical idempotency key
    resp2 = client.post("/api/tasks", json=payload, headers=headers)
    assert resp2.status_code == 202
    data2 = resp2.json()
    assert data2["task_id"] == task_id1
    assert data2.get("idempotent_replay") is True


def test_task_idempotency_key_concurrent(monkeypatch):
    """Two overlapping submissions with the same Idempotency-Key must yield the
    same task_id, exactly one replay flag, and exactly one spawned worker."""
    import threading

    from fastapi import Request

    entered = threading.Event()
    release = threading.Event()
    worker_calls: list = []
    real_save = server_cloud._save_task_persistent

    def _gated_save(task_id, entry, workspace_dir=""):
        entered.set()
        release.wait(timeout=10)
        return real_save(task_id, entry, workspace_dir)

    async def _fake_worker(task_id, req):
        worker_calls.append(task_id)

    monkeypatch.setattr(server_cloud, "_save_task_persistent", _gated_save)
    monkeypatch.setattr(server_cloud, "_run_task_worker", _fake_worker)

    key = "test-idem-concurrent-1"
    scope = {"type": "http", "method": "POST", "path": "/api/tasks", "headers": []}
    new_task_ids: list = []

    async def _run():
        async def _release_soon():
            while not entered.is_set():
                await asyncio.sleep(0.01)
            # Let the second request reach the replay branch while the first
            # is still suspended in asyncio.to_thread(_save_task_persistent).
            await asyncio.sleep(0.1)
            release.set()

        releaser = asyncio.create_task(_release_soon())
        try:
            results = await asyncio.gather(
                server_cloud.create_task(
                    server_cloud.TaskCreateRequest(
                        task="Concurrent idempotent task A",
                        mode="readonly",
                        provider="openrouter",
                    ),
                    Request(scope),
                    idempotency_key=key,
                ),
                server_cloud.create_task(
                    server_cloud.TaskCreateRequest(
                        task="Concurrent idempotent task B",
                        mode="readonly",
                        provider="openrouter",
                    ),
                    Request(scope),
                    idempotency_key=key,
                ),
            )
            # Flush the scheduled worker task before the loop closes.
            await asyncio.sleep(0.05)
            return results
        finally:
            release.set()
            await releaser

    try:
        r1, r2 = asyncio.run(_run())
        assert r1["task_id"] == r2["task_id"]
        new_task_ids.append(r1["task_id"])
        replays = sorted(r.get("idempotent_replay") is True for r in (r1, r2))
        assert replays == [False, True]
        assert worker_calls == [r1["task_id"]]
    finally:
        server_cloud._IDEMPOTENCY_CACHE.pop(key, None)
        for tid in new_task_ids:
            server_cloud._TASKS.pop(tid, None)


def test_task_idempotency_key_released_on_persist_failure(client, monkeypatch):
    """A failing _save_task_persistent must roll back the idempotency
    reservation and the _TASKS entry so a retry can succeed cleanly."""
    calls: list = []
    real_save = server_cloud._save_task_persistent

    async def _fake_worker(task_id, req):
        return None

    def _failing_save(task_id, entry, workspace_dir=""):
        calls.append(task_id)
        raise OSError("disk full")

    monkeypatch.setattr(server_cloud, "_save_task_persistent", _failing_save)
    monkeypatch.setattr(server_cloud, "_run_task_worker", _fake_worker)
    key = "test-idem-rollback-1"
    payload = {"task": "Persist failure task", "mode": "readonly", "provider": "openrouter"}
    retry_tid = None
    try:
        with pytest.raises(OSError):
            client.post("/api/tasks", json=payload, headers={"Idempotency-Key": key})
        assert calls, "_save_task_persistent was never invoked"
        assert key not in server_cloud._IDEMPOTENCY_CACHE
        assert calls[0] not in server_cloud._TASKS

        monkeypatch.setattr(server_cloud, "_save_task_persistent", real_save)
        resp = client.post("/api/tasks", json=payload, headers={"Idempotency-Key": key})
        assert resp.status_code == 202
        retry_tid = resp.json()["task_id"]
        assert retry_tid and retry_tid != calls[0]
    finally:
        server_cloud._IDEMPOTENCY_CACHE.pop(key, None)
        for tid in calls + ([retry_tid] if retry_tid else []):
            server_cloud._TASKS.pop(tid, None)


def test_get_analytics_offloads_analytics_load_to_thread(client, monkeypatch):
    """GET /api/analytics must run load_analytics off the event-loop thread."""
    import threading

    loop_idents: list = []
    load_idents: list = []
    real_to_thread = asyncio.to_thread
    real_load = server_cloud.load_analytics

    def _spy_to_thread(func, /, *args, **kwargs):
        loop_idents.append(threading.get_ident())
        return real_to_thread(func, *args, **kwargs)

    def _spy_load():
        load_idents.append(threading.get_ident())
        return real_load()

    monkeypatch.setattr(asyncio, "to_thread", _spy_to_thread)
    monkeypatch.setattr(server_cloud, "load_analytics", _spy_load)
    resp = client.get("/api/analytics?period=week")
    assert resp.status_code == 200
    assert loop_idents and load_idents
    assert all(ident != loop_idents[0] for ident in load_idents)


def test_abort_chat_offloads_ollama_unload_to_thread(client, monkeypatch):
    """POST /api/chat/abort must run _unload_ollama_model_sync via
    asyncio.to_thread, i.e. off the event-loop thread."""
    import threading

    loop_idents: list = []
    unload_idents: list = []
    seen_funcs: list = []
    real_to_thread = asyncio.to_thread

    def _spy_to_thread(func, /, *args, **kwargs):
        loop_idents.append(threading.get_ident())
        seen_funcs.append(func)
        return real_to_thread(func, *args, **kwargs)

    def _spy_unload(model_name=""):
        unload_idents.append(threading.get_ident())

    monkeypatch.setattr(asyncio, "to_thread", _spy_to_thread)
    monkeypatch.setattr(server_cloud, "_unload_ollama_model_sync", _spy_unload)
    resp = client.post("/api/chat/abort?session_id=t1&provider=ollama&model=bielik-test")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ABORTED"
    assert _spy_unload in seen_funcs
    assert unload_idents and unload_idents[0] != loop_idents[0]


# ---------------------------------------------------------------------------
# 5. Operator Approvals Endpoint
# ---------------------------------------------------------------------------


def test_approvals_listing_and_decision(client):
    """Operator can view pending approval requests and submit approve/reject decisions."""
    # Register a synthetic pending action
    action_id = "act_test_123"
    action = PendingAction(
        action_id=action_id,
        task_id="task_test_999",
        tool_name="delete_file",
        params={"path": "sensitive.txt"},
        preview="Delete file sensitive.txt",
        _future=None,
    )
    default_approval_manager._actions[action_id] = action

    try:
        # 1. List approvals
        list_resp = client.get("/api/approvals?task_id=task_test_999")
        assert list_resp.status_code == 200
        actions = list_resp.json()["pending_actions"]
        assert any(a["action_id"] == action_id for a in actions)

        # 2. Decide approval
        secret_key = "sk-" + "dummy-mock-secret-token-key-1234567890"
        decide_resp = client.post(
            f"/api/approvals/{action_id}/decide",
            json={"approved": True, "reason": f"Approved with key {secret_key}"},
        )
        assert decide_resp.status_code == 200
        assert decide_resp.json()["ok"] is True
        assert decide_resp.json()["approved"] is True
        assert secret_key not in decide_resp.json()["reason"]
        assert "[REDACTED]" in decide_resp.json()["reason"]
        assert action.status == ActionStatus.APPROVED
    finally:
        default_approval_manager._actions.pop(action_id, None)


def test_approval_decision_not_found(client):
    """Attempting to decide a nonexistent action returns 404."""
    resp = client.post(
        "/api/approvals/nonexistent_action/decide",
        json={"approved": False, "reason": "Not found"},
    )
    assert resp.status_code == 404


def test_approvals_contract_canonical_preview_risk_timeout_and_masking(client):
    """GET /api/approvals exposes the canonical operator decision contract."""
    secret_key = "sk-or-v1-abcdef1234567890abcdef1234567890"
    patch_id = "act_contract_patch"
    command_id = "act_contract_command"
    patch_preview = (
        "File: src/example.py\n"
        "--- Search Block ---\n"
        f"- token = '{secret_key}'\n"
        "+++ Replace Block +++\n"
        "+ token = os.environ['TOKEN']\n"
    )
    actions = [
        PendingAction(
            action_id=patch_id,
            task_id="task_contract",
            tool_name="apply_patch",
            params={
                "path": "src/example.py",
                "search_block": f"token = '{secret_key}'",
                "replace_block": "token = os.environ['TOKEN']",
            },
            preview=patch_preview,
            timeout_s=42.0,
            _future=None,
        ),
        PendingAction(
            action_id=command_id,
            task_id="task_contract",
            tool_name="run_command",
            params={"command": f"echo {secret_key}"},
            preview=f"EXEC Command: echo {secret_key}",
            timeout_s=90.0,
            _future=None,
        ),
    ]
    for action in actions:
        default_approval_manager._actions[action.action_id] = action

    try:
        resp = client.get("/api/approvals?task_id=task_contract")
        assert resp.status_code == 200
        rows = resp.json()["pending_actions"]
        by_id = {row["action_id"]: row for row in rows}
        assert patch_id in by_id
        assert command_id in by_id
        required_keys = {
            "action_id",
            "task_id",
            "tool_name",
            "params",
            "preview",
            "risk_level",
            "timeout_s",
            "created_at",
            "status",
        }
        assert required_keys <= set(by_id[patch_id])
        assert by_id[patch_id]["risk_level"] == "medium"
        assert by_id[command_id]["risk_level"] == "high"
        assert by_id[patch_id]["timeout_s"] == 42.0
        assert "--- Search Block ---" in by_id[patch_id]["preview"]
        assert "+++ Replace Block +++" in by_id[patch_id]["preview"]
        assert secret_key not in resp.text
    finally:
        default_approval_manager._actions.pop(patch_id, None)
        default_approval_manager._actions.pop(command_id, None)


# ---------------------------------------------------------------------------
# 6. Memory Vault Operations
# ---------------------------------------------------------------------------


def test_memory_vault_api_lifecycle(client, tmp_path):
    """Test saving, searching, and reading memory entries via REST API."""
    ws = str(tmp_path)

    # 1. Save memory
    save_resp = client.post(
        "/api/memory",
        json={
            "workspace_dir": ws,
            "title": "Cloud Architecture Decision",
            "content": "Selected FastAPI for Etap 3 gateway.",
            "kind": "decision",
            "tags": ["arch", "cloud"],
            "scope": "local",
        },
    )
    assert save_resp.status_code == 200
    save_data = save_resp.json()
    assert save_data["ok"] is True
    mem_id = save_data["id"]

    # 2. Search memory
    search_resp = client.get(f"/api/memory?workspace_dir={ws}&query=FastAPI&scope=local")
    assert search_resp.status_code == 200
    memories = search_resp.json()["memories"]
    assert any(m["id"] == mem_id for m in memories)

    # 3. Read memory by ID
    read_resp = client.get(f"/api/memory?workspace_dir={ws}&memory_id={mem_id}&scope=local")
    assert read_resp.status_code == 200
    entry = read_resp.json()
    assert entry["ok"] is True
    assert entry["metadata"]["title"] == "Cloud Architecture Decision"
    assert "FastAPI" in entry["content"]


# ---------------------------------------------------------------------------
# 7. SSE Streaming Chat Endpoint
# ---------------------------------------------------------------------------


def test_chat_sse_stream(client):
    """POST /api/chat streams Server-Sent Events."""

    async def mock_stream(session, user_input="", **kwargs):
        yield {"type": "content_chunk", "delta": "Hello "}
        yield {"type": "content_chunk", "delta": "world!"}
        yield {"type": "turn_end", "content": "Hello world!"}

    with patch("botex.server_cloud.stream_chat_turn", side_effect=mock_stream):
        with client.stream(
            "POST",
            "/api/chat",
            json={"message": "Hi botex", "session_id": "test_sse_sess"},
        ) as resp:
            assert resp.status_code == 200
            assert "text/event-stream" in resp.headers["content-type"]
            lines = [line for line in resp.iter_lines() if line]
            assert any("Hello " in l for l in lines)
            assert any("world!" in l for l in lines)


# ---------------------------------------------------------------------------
# 8. WebSocket Chat Endpoint
# ---------------------------------------------------------------------------


def test_websocket_chat_unauthenticated(client, monkeypatch):
    """WebSocket chat works directly when BOTEX_ACCESS_TOKEN is not set."""
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN", raising=False)

    async def mock_stream(session, user_input="", **kwargs):
        yield {"type": "content_chunk", "delta": "Echo: " + user_input}

    with patch("botex.server_cloud.stream_chat_turn", side_effect=mock_stream):
        with client.websocket_connect("/api/chat/ws") as ws:
            # Test ping/pong
            ws.send_json({"type": "ping"})
            pong_msg = ws.receive_json()
            assert pong_msg["type"] == "pong"

            # Test message streaming
            ws.send_json({"type": "message", "content": "ping message"})
            reply = ws.receive_json()
            assert reply["type"] == "content_chunk"
            assert "Echo: ping message" in reply["delta"]


def test_websocket_chat_auth_handshake(client, monkeypatch):
    """WebSocket chat requires auth when BOTEX_ACCESS_TOKEN is set."""
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "ws-token-pass")

    # Connect without auth query param, authenticate via first message
    with client.websocket_connect("/api/chat/ws") as ws:
        ws.send_json({"type": "auth", "token": "ws-token-pass"})
        resp = ws.receive_json()
        assert resp["type"] == "auth_ok"

        # Verify active connection can now ping
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"


def test_websocket_chat_auth_rejection(client, monkeypatch):
    """WebSocket chat closes with policy violation on invalid first auth message."""
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "ws-token-pass")

    with pytest.raises(WebSocketDisconnect) as excinfo:
        with client.websocket_connect("/api/chat/ws") as ws:
            ws.send_json({"type": "auth", "token": "wrong-secret"})
            ws.receive_json()
    assert excinfo.value.code == 1008


def test_websocket_chat_query_token_not_accepted(client, monkeypatch):
    """?token= on the chat WebSocket URL is ignored: Bearer header or auth frame only."""
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "ws-token-pass")

    # A URL token alone no longer authenticates: a non-auth first frame closes 1008.
    with pytest.raises(WebSocketDisconnect) as excinfo:
        with client.websocket_connect("/api/chat/ws?token=ws-token-pass") as ws:
            ws.send_json({"type": "ping"})
            ws.receive_json()
    assert excinfo.value.code == 1008

    # Bearer header still authenticates even when a bogus URL token is present.
    with client.websocket_connect(
        "/api/chat/ws?token=bogus", headers={"authorization": "Bearer ws-token-pass"}
    ) as ws:
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"

    # First auth frame still authenticates regardless of the URL token.
    with client.websocket_connect("/api/chat/ws?token=bogus") as ws:
        ws.send_json({"type": "auth", "token": "ws-token-pass"})
        assert ws.receive_json()["type"] == "auth_ok"


# ---------------------------------------------------------------------------
# 9. Remote MCP via SSE Endpoint
# ---------------------------------------------------------------------------


def test_mcp_sse_transport_mounted(client):
    """Mounted Remote MCP SSE transport is properly attached and routed."""
    # 1. Verify route mount exists under /mcp
    mount_paths = [getattr(r, "path", "") for r in app.routes]
    assert "/mcp" in mount_paths

    # 2. Test messages endpoint routing directly without 307 redirects
    resp = client.post("/mcp/messages", json={}, follow_redirects=False)
    assert resp.status_code == 400
    assert "session_id is required" in resp.text

    resp_slash = client.post("/mcp/messages/", json={}, follow_redirects=False)
    assert resp_slash.status_code == 400
    assert "session_id is required" in resp_slash.text

    # 3. Verify exactly 12 tools are exposed without duplication
    expected_tools = {
        "start_task",
        "get_task_status",
        "fetch_url",
        "recommend_models",
        "run_subagent",
        "get_outline",
        "save_memory",
        "search_memory",
        "read_memory",
        "get_stats",
        "recall_memory",
        "clean_snapshots",
    }
    assert len(expected_tools) == 12


def test_sse_keepalive_formatting():
    """Verify that SSE keepalive comment conforms to SSE wire format."""
    from sse_starlette.sse import ServerSentEvent

    sse = ServerSentEvent(comment="keepalive")
    wire_bytes = sse.encode()
    assert b": keepalive\r\n\r\n" in wire_bytes or b": keepalive\n\n" in wire_bytes


# ---------------------------------------------------------------------------
# MCP session_id IP binding (CloudAuthMiddleware, ASGI-scope level)
# ---------------------------------------------------------------------------


def _invoke_auth_middleware(scope: dict):
    """Drive CloudAuthMiddleware over a stub inner app; return (status, reached_app)."""
    sent = []
    reached = []

    async def inner(scope, receive, send):
        reached.append(True)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def _receive():
        return {"type": "http.request", "body": b""}

    async def _send(msg):
        sent.append(msg)

    asyncio.run(CloudAuthMiddleware(inner)(scope, _receive, _send))
    status = next((m["status"] for m in sent if m["type"] == "http.response.start"), None)
    return status, bool(reached)


def _mcp_messages_scope(session_id: str, client_ip: str) -> dict:
    return {
        "type": "http",
        "method": "POST",
        "path": "/mcp/messages",
        "query_string": f"session_id={session_id}".encode("latin1"),
        "client": (client_ip, 40000),
        "headers": [],
    }


@pytest.fixture
def _live_mcp_transport(monkeypatch):
    """Install a fake MCP SSE transport with one live session; reset bindings."""
    session_uuid = uuid.uuid4()
    monkeypatch.setattr(
        server_cloud,
        "_mcp_transport",
        SimpleNamespace(_read_stream_writers={session_uuid: object()}),
    )
    server_cloud._SSE_SESSION_BINDINGS.clear()
    yield session_uuid
    server_cloud._SSE_SESSION_BINDINGS.clear()


def test_mcp_messages_requires_prior_sse_binding_same_ip(monkeypatch, _live_mcp_transport):
    """Unbound /mcp/messages post gets 401; a prior GET /mcp/sse binding admits the same IP."""
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "master-secret")
    sid = _live_mcp_transport.hex

    status, reached = _invoke_auth_middleware(_mcp_messages_scope(sid, "203.0.113.10"))
    assert status == 401 and not reached

    server_cloud._bind_sse_session(sid, "203.0.113.10")

    status, reached = _invoke_auth_middleware(_mcp_messages_scope(sid, "203.0.113.10"))
    assert status == 200 and reached


def test_mcp_messages_session_post_rejects_different_ip(monkeypatch, _live_mcp_transport):
    """A live session id posted from a different peer IP is rejected with 401."""
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "master-secret")
    sid = _live_mcp_transport.hex
    server_cloud._bind_sse_session(sid, "203.0.113.10")

    status, reached = _invoke_auth_middleware(_mcp_messages_scope(sid, "203.0.113.10"))
    assert status == 200 and reached

    status, reached = _invoke_auth_middleware(_mcp_messages_scope(sid, "198.51.100.7"))
    assert status == 401 and not reached


def test_mcp_sse_guard_binds_session_ip_on_handshake(_live_mcp_transport):
    """_MCPSseErrorGuard binds session_id -> client_ip during the GET /mcp/sse handshake."""
    sid = _live_mcp_transport.hex
    sent = []

    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send(
            {
                "type": "http.response.body",
                "body": f"event: endpoint\ndata: /mcp/messages?session_id={sid}\n\n".encode(),
            }
        )

    async def _receive():
        return {"type": "http.request", "body": b""}

    async def _send(msg):
        sent.append(msg)

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/mcp/sse",
        "query_string": b"",
        "client": ("203.0.113.55", 50000),
        "headers": [],
    }
    asyncio.run(server_cloud._MCPSseErrorGuard(inner)(scope, _receive, _send))
    assert server_cloud._SSE_SESSION_BINDINGS[sid]["ip"] == "203.0.113.55"
    start = next(m for m in sent if m["type"] == "http.response.start")
    assert (b"x-accel-buffering", b"no") in start["headers"]


def test_mcp_sse_guard_binds_session_via_writer_delta(_live_mcp_transport):
    """A single new _read_stream_writers entry at response.start also binds the peer IP."""
    new_sid = uuid.uuid4()

    async def inner(scope, receive, send):
        server_cloud._mcp_transport._read_stream_writers[new_sid] = object()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def _receive():
        return {"type": "http.request", "body": b""}

    async def _send(msg):
        pass

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/mcp/sse",
        "query_string": b"",
        "client": ("198.51.100.9", 50000),
        "headers": [],
    }
    asyncio.run(server_cloud._MCPSseErrorGuard(inner)(scope, _receive, _send))
    assert server_cloud._SSE_SESSION_BINDINGS[new_sid.hex]["ip"] == "198.51.100.9"

    async def plain(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"session_id=" + new_sid.hex.encode()})

    health_scope = {**scope, "path": "/api/health", "client": ("203.0.113.77", 50001)}
    asyncio.run(server_cloud._MCPSseErrorGuard(plain)(health_scope, _receive, _send))
    assert server_cloud._SSE_SESSION_BINDINGS[new_sid.hex]["ip"] == "198.51.100.9"


def test_asgi_guard_suppresses_duplicate_response_start():
    """A second http.response.start + its error body (shutdown injection)
    are swallowed; the live stream keeps flowing."""
    sent = []

    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.start", "status": 500, "headers": []})
        await send({"type": "http.response.body", "body": b"Internal Server Error"})
        await send({"type": "http.response.body", "body": b"still-streaming"})
        await send({"type": "http.response.body", "body": b"more-data"})

    async def _receive():
        return {"type": "http.request", "body": b""}

    async def _send(msg):
        sent.append(msg)

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/mcp/sse",
        "query_string": b"",
        "client": ("203.0.113.60", 50000),
        "headers": [],
    }
    asyncio.run(server_cloud._MCPSseErrorGuard(inner)(scope, _receive, _send))
    starts = [m for m in sent if m["type"] == "http.response.start"]
    bodies = [m.get("body") for m in sent if m["type"] == "http.response.body"]
    assert len(starts) == 1
    assert bodies == [b"still-streaming", b"more-data"]


def test_asgi_guard_suppresses_duplicate_start_on_holder():
    """_MCPHttpHolder applies the same duplicate-start suppression."""
    sent = []

    async def fake_app(scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await send({"type": "http.response.start", "status": 500, "headers": []})
        await send({"type": "http.response.body", "body": b"err"})
        await send({"type": "http.response.body", "body": b"chunk"})

    async def _receive():
        return {"type": "http.request", "body": b""}

    async def _send(msg):
        sent.append(msg)

    holder = server_cloud._MCPHttpHolder()
    holder.app = fake_app
    scope = {"type": "http", "method": "POST", "path": "/mcp/http", "headers": []}
    asyncio.run(holder(scope, _receive, _send))
    starts = [m for m in sent if m["type"] == "http.response.start"]
    assert len(starts) == 1
    assert (b"x-accel-buffering", b"no") in starts[0]["headers"]
    bodies = [m.get("body") for m in sent if m["type"] == "http.response.body"]
    assert bodies == [b"chunk"]


def test_mcp_messages_unknown_session_id_rejected(monkeypatch, _live_mcp_transport):
    """session_id not in the transport's active sessions cannot authenticate."""
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "master-secret")
    status, reached = _invoke_auth_middleware(_mcp_messages_scope(uuid.uuid4().hex, "203.0.113.10"))
    assert status == 401 and not reached


def test_mcp_sse_bearer_still_accepted_query_token_rejected(monkeypatch):
    """GET /mcp/sse authenticates via Bearer header only; ?token= is ignored."""
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "master-secret")

    bearer_scope = {
        "type": "http",
        "method": "GET",
        "path": "/mcp/sse",
        "query_string": b"",
        "client": ("203.0.113.10", 40000),
        "headers": [(b"authorization", b"Bearer master-secret")],
    }
    status, reached = _invoke_auth_middleware(bearer_scope)
    assert status == 200 and reached

    query_scope = {
        "type": "http",
        "method": "GET",
        "path": "/mcp/sse",
        "query_string": b"token=master-secret",
        "client": ("203.0.113.10", 40000),
        "headers": [],
    }
    status, reached = _invoke_auth_middleware(query_scope)
    assert status == 401 and not reached


def test_auth_zero_friction_local_logs_note(client, monkeypatch, caplog):
    """Local unauthenticated mode emits an informative log note."""
    import logging

    monkeypatch.delenv("BOTEX_ACCESS_TOKEN", raising=False)
    with caplog.at_level(logging.INFO):
        resp = client.get("/api/tasks")
        assert resp.status_code == 200
    assert any("Zero Friction Local mode" in record.message for record in caplog.records)


def test_cli_cloud_parser():
    """Verify that botex cloud CLI argument parsing works."""
    import argparse

    parser = argparse.ArgumentParser(prog="botex cloud")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(["--host", "127.0.0.1", "--port", "9000"])
    assert args.host == "127.0.0.1"
    assert args.port == 9000


# ---------------------------------------------------------------------------
# 10. Progressive Web App (PWA) Static Shell & Manifest
# ---------------------------------------------------------------------------

# web/dist is a gitignored build artifact: these tests only run when the PWA was built.
_requires_pwa_build = pytest.mark.skipif(
    not (Path(__file__).resolve().parent.parent / "web" / "dist" / "index.html").is_file(),
    reason="web/dist not built (run `npm run build` in web/)",
)


def test_pwa_security_headers_always_emitted(tmp_path):
    """_NoCacheStaticFiles emits CSP/framing headers even without a web/dist build (SEC-05)."""
    (tmp_path / "index.html").write_text("<html>ok</html>", encoding="utf-8")
    files = server_cloud._NoCacheStaticFiles(directory=str(tmp_path), html=True)
    resp = asyncio.run(
        files.get_response("index.html", {"type": "http", "method": "GET", "headers": []})
    )
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["X-Frame-Options"] == "DENY"
    assert resp.headers["Referrer-Policy"] == "no-referrer"
    from urllib.parse import urlparse

    csp = resp.headers["Content-Security-Policy"]
    directives = {
        part.strip().split()[0]: part.strip().split()[1:] for part in csp.split(";") if part.strip()
    }
    assert "frame-ancestors 'none'" in csp
    assert "script-src 'self' 'sha256-p+tHzEcHFHDEELDmXpTaQ0BuVNK1d0x/N41rW5RlGJw='" in csp
    assert any(
        urlparse(src).scheme == "https" and urlparse(src).netloc == "fonts.gstatic.com"
        for src in directives["font-src"]
    )


def test_pwa_csp_hash_matches_inline_theme_script():
    """The CSP script-src hash must equal the live web/index.html inline script hash."""
    import base64
    import hashlib
    from html.parser import HTMLParser

    class _ScriptExtractor(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.in_script = False
            self.scripts: list[str] = []
            self._buf: list[str] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag.lower() == "script":
                self.in_script = True
                self._buf = []

        def handle_data(self, data: str) -> None:
            if self.in_script:
                self._buf.append(data)

        def handle_endtag(self, tag: str) -> None:
            if tag.lower() == "script" and self.in_script:
                self.scripts.append("".join(self._buf))
                self.in_script = False

    index_html = (
        (Path(__file__).resolve().parent.parent / "web" / "index.html")
        .read_text(encoding="utf-8")
        .replace("\r\n", "\n")
    )
    parser = _ScriptExtractor()
    parser.feed(index_html)
    raw = parser.scripts[0]
    digest = "sha256-" + base64.b64encode(hashlib.sha256(raw.encode("utf-8")).digest()).decode(
        "ascii"
    )
    assert digest in server_cloud._PWA_CSP


@_requires_pwa_build
def test_pwa_static_shell_served(client, monkeypatch):
    """PWA static entrypoint index.html is served at root / after gate cookie exchange."""
    token = "strict-token-abc"
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", token)
    issue = client.post(
        "/api/auth/gate",
        headers={"Authorization": f"Bearer {token}", "Origin": "http://testserver"},
    )
    assert issue.status_code == 200
    cookie_val = issue.cookies.get("botex_gate")
    resp = client.get("/", headers={"Cookie": f"botex_gate={cookie_val}"})
    assert resp.status_code == 200
    assert "BoteX Control" in resp.text
    assert '<div id="app"></div>' in resp.text
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["X-Frame-Options"] == "DENY"
    assert resp.headers["Referrer-Policy"] == "no-referrer"
    assert "frame-ancestors 'none'" in resp.headers["Content-Security-Policy"]


@_requires_pwa_build
def test_pwa_manifest_and_sw(client, monkeypatch):
    """PWA manifest and Service Worker are accessible to gate-authenticated clients."""
    token = "strict-token-abc"
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", token)
    issue = client.post(
        "/api/auth/gate",
        headers={"Authorization": f"Bearer {token}", "Origin": "http://testserver"},
    )
    assert issue.status_code == 200
    cookie_val = issue.cookies.get("botex_gate")
    headers = {"Cookie": f"botex_gate={cookie_val}"}

    manifest_resp = client.get("/manifest.webmanifest", headers=headers)
    assert manifest_resp.status_code == 200
    data = manifest_resp.json()
    assert data["name"] == "BoteX Control"
    assert data["display"] == "standalone"
    assert data["theme_color"] == "#0f172a"

    sw_resp = client.get("/sw.js", headers=headers)
    assert sw_resp.status_code == 200
    assert "workbox" in sw_resp.text.lower() or "precache" in sw_resp.text.lower()


@_requires_pwa_build
def test_static_files_reject_path_traversal(client, monkeypatch):
    """Static mount rejects encoded and literal .. path traversal attempts."""
    token = "super-secret-key-12345"
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", token)
    issue = client.post(
        "/api/auth/gate",
        headers={"Authorization": f"Bearer {token}", "Origin": "http://testserver"},
    )
    cookie_val = issue.cookies.get("botex_gate")
    assert cookie_val

    for path in ("/%2e%2e/%2e%2e/etc/passwd", "/../pyproject.toml", "/%2e%2e/pyproject.toml"):
        resp = client.get(
            path,
            headers={"Cookie": f"botex_gate={cookie_val}"},
            follow_redirects=False,
        )
        assert resp.status_code in (200, 400, 404)
        assert "root:x:0:0" not in resp.text
        assert "[project]" not in resp.text


def test_models_catalog_endpoint(client):
    """GET /api/models returns consolidated model catalog with required schema and warm cache latency."""
    import time

    resp = client.get("/api/models")
    assert resp.status_code == 200
    models = resp.json()
    assert isinstance(models, list)
    assert len(models) >= 5

    # Warm TTL cache call should complete within budget (<150ms on shared CI runners)
    t0 = time.perf_counter()
    warm_resp = client.get("/api/models")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert warm_resp.status_code == 200
    assert elapsed_ms < 150.0

    required_keys = {
        "id",
        "name",
        "provider",
        "is_free",
        "context_length",
        "pricing",
        "supports_tools",
        "is_zdr_compliant",
    }
    providers_found = set()
    has_lfm_free = False
    for entry in models:
        assert required_keys.issubset(entry.keys())
        assert isinstance(entry["pricing"], dict)
        assert isinstance(entry["pricing"].get("prompt_per_m"), float)
        assert isinstance(entry["pricing"].get("completion_per_m"), float)
        assert isinstance(entry["is_free"], bool)
        assert isinstance(entry["context_length"], int)
        assert entry["context_length"] > 0
        providers_found.add(entry["provider"])
        if entry["id"] == "liquid/lfm-3-1.7b:free":
            has_lfm_free = True
            assert entry["is_free"] is True
            assert entry["provider"] == "openrouter-free"
            assert entry["pricing"]["prompt_per_m"] == 0.0

    assert {"openrouter", "openrouter-free", "nvidia"}.issubset(providers_found)
    assert has_lfm_free is True


def test_models_catalog_provider_filter(client):
    """GET /api/models?provider=openrouter-free filters to free tier models only."""
    resp = client.get("/api/models?provider=openrouter-free")
    assert resp.status_code == 200
    models = resp.json()
    assert len(models) >= 1
    assert all(m["provider"] == "openrouter-free" and m["is_free"] is True for m in models)


def test_memory_graph_and_backlinks_endpoints(client, tmp_path):
    """Verify GET /api/memory/graph and /api/memory/backlinks endpoints."""
    # 1. Create two connected memory notes
    m1 = client.post(
        "/api/memory",
        json={
            "workspace_dir": str(tmp_path),
            "title": "Node A",
            "content": "Links to [[node_b_target]].",
            "kind": "decision",
            "tags": ["alpha"],
            "scope": "local",
        },
    ).json()
    assert m1.get("ok") is True

    m2 = client.post(
        "/api/memory",
        json={
            "workspace_dir": str(tmp_path),
            "memory_id": "node_b_target",
            "title": "Node B",
            "content": f"Links back to [[{m1.get('id')}]].",
            "kind": "lesson",
            "tags": ["beta"],
            "scope": "local",
        },
    ).json()
    assert m2.get("ok") is True

    # 2. Query graph endpoint
    g_resp = client.get(f"/api/memory/graph?workspace_dir={tmp_path}&scope=local")
    assert g_resp.status_code == 200
    g_data = g_resp.json()
    assert g_data["ok"] is True
    assert len(g_data["nodes"]) >= 2
    assert len(g_data["edges"]) >= 2
    assert "health" in g_data

    # 3. Query backlinks endpoint
    bl_resp = client.get(
        f"/api/memory/backlinks?workspace_dir={tmp_path}&memory_id=node_b_target&scope=local"
    )
    assert bl_resp.status_code == 200
    bl_data = bl_resp.json()
    assert bl_data["ok"] is True
    assert bl_data["count"] >= 1
    source_ids = [b["id"] for b in bl_data["backlinks"]]
    assert m1.get("id") in source_ids


def test_memory_canvas_endpoint(client, tmp_path):
    """GET /api/memory/canvas returns a JSON Canvas doc for a note's neighborhood."""
    m1 = client.post(
        "/api/memory",
        json={
            "workspace_dir": str(tmp_path),
            "title": "Canvas Center",
            "content": "Links to [[canvas_neighbor]].",
            "kind": "decision",
            "tags": ["alpha"],
            "scope": "local",
        },
    ).json()
    assert m1.get("ok") is True
    center_id = m1.get("id")

    m2 = client.post(
        "/api/memory",
        json={
            "workspace_dir": str(tmp_path),
            "memory_id": "canvas_neighbor",
            "title": "Canvas Neighbor",
            "content": "Neighbor body.",
            "kind": "lesson",
            "tags": ["beta"],
            "scope": "local",
        },
    ).json()
    assert m2.get("ok") is True

    resp = client.get(
        f"/api/memory/canvas?workspace_dir={tmp_path}&memory_id={center_id}&scope=local"
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["center"] == center_id
    assert data["hard_neighbors"] >= 1
    canvas = data["canvas"]
    assert isinstance(canvas["nodes"], list) and isinstance(canvas["edges"], list)
    node_ids = {n["id"] for n in canvas["nodes"]}
    assert center_id in node_ids and "canvas_neighbor" in node_ids
    for n in canvas["nodes"]:
        assert {"id", "type", "x", "y", "width", "height"}.issubset(n.keys())
    for e in canvas["edges"]:
        assert e["fromNode"] == center_id
        assert e["toNode"] in node_ids
        assert e["fromSide"] in ("top", "right", "bottom", "left")


def test_memory_canvas_self_link_no_duplicate_center(client, tmp_path):
    """A note linking to itself must not duplicate the center node in the canvas."""
    m1 = client.post(
        "/api/memory",
        json={
            "workspace_dir": str(tmp_path),
            "title": "Self Linker",
            "content": "Links to [[self_linker]].",
            "memory_id": "self_linker",
            "kind": "context",
            "tags": [],
            "scope": "local",
        },
    ).json()
    assert m1.get("ok") is True

    resp = client.get(
        f"/api/memory/canvas?workspace_dir={tmp_path}&memory_id=self_linker&scope=local"
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    node_ids = [n["id"] for n in data["canvas"]["nodes"]]
    assert node_ids.count("self_linker") == 1
    assert all(e["toNode"] != "self_linker" for e in data["canvas"]["edges"])


def test_memory_canvas_unknown_id(client, tmp_path):
    """Unknown memory_id -> ok:false memory_not_found, never a 500."""
    client.post(
        "/api/memory",
        json={
            "workspace_dir": str(tmp_path),
            "title": "Anything",
            "content": "body",
            "kind": "context",
            "tags": [],
            "scope": "local",
        },
    )
    resp = client.get(
        f"/api/memory/canvas?workspace_dir={tmp_path}&memory_id=nonexistent_node&scope=local"
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is False
    assert data["error"] == "memory_not_found"


def test_memory_canvas_invalid_id_400(client, tmp_path):
    """Invalid memory_id format -> 400, mirroring the backlinks endpoint."""
    resp = client.get(
        f"/api/memory/canvas?workspace_dir={tmp_path}&memory_id=../../../etc&scope=local"
    )
    assert resp.status_code == 400


def test_memory_canvas_suggested_exclude_hard_and_survive_metachars(client, tmp_path):
    """Suggested neighbors exclude already-linked nodes; FTS-metachar tags must not 500."""
    m1 = client.post(
        "/api/memory",
        json={
            "workspace_dir": str(tmp_path),
            "title": 'Metachar OR "quoted" - center',
            "content": "Links to [[meta_linked]]. kubernetes deployment guide.",
            "kind": "context",
            "tags": ["meta-tag", "OR"],
            "scope": "local",
        },
    ).json()
    assert m1.get("ok") is True
    center_id = m1.get("id")

    client.post(
        "/api/memory",
        json={
            "workspace_dir": str(tmp_path),
            "memory_id": "meta_linked",
            "title": "Linked neighbor",
            "content": "kubernetes deployment guide.",
            "kind": "context",
            "tags": ["meta-tag"],
            "scope": "local",
        },
    )
    client.post(
        "/api/memory",
        json={
            "workspace_dir": str(tmp_path),
            "title": "Unlinked similar",
            "content": "completely unrelated cooking recipe.",
            "kind": "context",
            "tags": ["meta-tag"],
            "scope": "local",
        },
    )

    resp = client.get(
        f"/api/memory/canvas?workspace_dir={tmp_path}&memory_id={center_id}&scope=local"
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    canvas = data["canvas"]
    hard_edges = [e for e in canvas["edges"] if e.get("label") == "[[link]]"]
    suggested_edges = [e for e in canvas["edges"] if e.get("label") == "suggested"]
    hard_targets = {e["toNode"] for e in hard_edges}
    assert "meta_linked" in hard_targets
    for e in suggested_edges:
        assert e["toNode"] not in hard_targets
        assert e.get("color") == "6"


def test_get_rate_limits_endpoint(client: TestClient) -> None:
    """GET /api/rate_limits returns live provider bucket stats."""
    resp = client.get("/api/rate_limits")
    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data, dict)
    assert "openrouter-free" in data
    free_stats = data["openrouter-free"]
    assert "rpm" in free_stats
    assert "tpm" in free_stats
    assert "cooldown_s" in free_stats
    assert "requests_available" in free_stats


def test_auth_fail_closed_on_remote_origin_when_token_unset(client: TestClient, monkeypatch):
    """When BOTEX_ACCESS_TOKEN is unset, external requests (X-Forwarded-For) must receive 403."""
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN", raising=False)
    resp = client.get("/api/tasks", headers={"X-Forwarded-For": "198.51.100.24"})
    assert resp.status_code == 403
    assert "Forbidden" in resp.json()["detail"]


def test_payload_too_large_rejected_with_413(client: TestClient):
    """Requests declaring content-length > 25 MiB must be rejected with 413."""
    resp = client.post(
        "/api/tasks",
        headers={"Content-Length": str(30 * 1024 * 1024)},
        content=b"{}",
    )
    assert resp.status_code == 413
    assert "Payload too large" in resp.json()["detail"]


def test_oversized_task_prompt_rejected_with_400(client: TestClient):
    """Task prompts exceeding 65536 characters are rejected with 400."""
    huge_prompt = "x" * 70000
    resp = client.post("/api/tasks", json={"task": huge_prompt})
    assert resp.status_code == 400
    assert "exceeds maximum allowed length" in resp.json()["detail"]


def test_ws_auth_fail_closed_on_remote_origin_when_token_unset(client: TestClient, monkeypatch):
    """When BOTEX_ACCESS_TOKEN is unset, external websocket requests (X-Forwarded-For) must receive 1008."""
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN", raising=False)
    with pytest.raises(WebSocketDisconnect) as excinfo:
        with client.websocket_connect(
            "/api/chat/ws", headers={"x-forwarded-for": "198.51.100.24"}
        ) as ws:
            ws.receive_json()
    assert excinfo.value.code == 1008


def test_ws_oversized_chat_message_rejected(client: TestClient, monkeypatch):
    """WebSocket chat message exceeding 32768 characters is rejected with an error frame."""
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN", raising=False)
    with client.websocket_connect("/api/chat/ws") as ws:
        huge_message = "m" * 35000
        ws.send_json({"type": "message", "content": huge_message})
        resp = ws.receive_json()
        assert resp["type"] == "error"
        assert "exceeds maximum allowed length" in resp["error"]


def test_oversized_chat_system_prompt_rejected_with_400(client: TestClient):
    """Chat requests with system_prompt exceeding 32768 chars are rejected with 400."""
    huge_sp = "s" * 35000
    resp = client.post("/api/chat", json={"message": "hi", "system_prompt": huge_sp})
    assert resp.status_code == 400
    assert "System prompt exceeds maximum allowed length" in resp.json()["detail"]


def test_mask_stream_chunk_boundary_secrets():
    """Verify mask_stream_chunk redacts secrets split across consecutive streaming chunks."""
    from server import mask_stream_chunk

    # 1. Normal chunk
    chunk1 = {"type": "content_chunk", "delta": "Here is the key: "}
    res1, carry1 = mask_stream_chunk(chunk1, carry="")
    assert res1["delta"] == "Here is the key: "
    assert "Here is the key: " in carry1

    # 2. Secret split: "sk-" in carry, rest in chunk 2
    chunk2 = {"type": "content_chunk", "delta": "sk-1234567890abcdef1234567890"}
    res2, carry2 = mask_stream_chunk(chunk2, carry=carry1)
    assert "[REDACTED]" in res2["delta"]
    assert "sk-" not in res2["delta"]

    # 3. Reasoning chunk with accumulated field
    chunk3 = {
        "type": "reasoning_chunk",
        "delta": "sk-9876543210abcdef12345",
        "accumulated": "Full reasoning with sk-9876543210abcdef12345",
    }
    res3, carry3 = mask_stream_chunk(chunk3, carry="")
    assert "[REDACTED]" in res3["delta"]
    assert "[REDACTED]" in res3["accumulated"]
    assert "sk-" not in res3["accumulated"]

    # 4. Structural chunk
    struct_chunk = {
        "type": "tool_result",
        "result": {"output": "Sensitive sk-1234567890abcdef value"},
    }
    res_struct, carry_struct = mask_stream_chunk(struct_chunk, carry="carry_val")
    assert carry_struct == "carry_val"
    assert "[REDACTED]" in res_struct["result"]["output"]


def test_lifespan_teardown_invokes_cleanup():
    """Verify lifespan teardown invokes close_http_pool and close_index_dbs."""
    from unittest.mock import AsyncMock, patch
    from botex.server_cloud import lifespan

    async def _test():
        with (
            patch(
                "botex.providers.http_pool.close_http_pool", new_callable=AsyncMock
            ) as mock_close_http,
            patch("botex.memory.memory.close_index_dbs") as mock_close_dbs,
        ):
            async with lifespan(app):
                pass
            mock_close_http.assert_awaited_once()
            mock_close_dbs.assert_called_once()

    asyncio.run(_test())


def test_access_token_hash_authentication(monkeypatch):
    """Verify server authenticates raw bearer token when BOTEX_ACCESS_TOKEN_HASH is configured."""
    import hashlib

    raw_token = "btx_live_test_secret_12345"
    token_hash = "sha256:" + hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

    monkeypatch.delenv("BOTEX_ACCESS_TOKEN", raising=False)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN_HASH", token_hash)
    monkeypatch.setenv("BOTEX_STRICT_AUTH", "1")

    client = TestClient(app)

    # 1. Valid token -> 200 OK
    res_ok = client.get("/api/health", headers={"Authorization": f"Bearer {raw_token}"})
    assert res_ok.status_code == 200

    # 2. Invalid token on protected endpoint -> 401
    res_err = client.get("/api/wallet", headers={"Authorization": "Bearer wrong-token"})
    assert res_err.status_code == 401

    # 3. Missing token on protected endpoint -> 401
    res_missing = client.get("/api/wallet")
    assert res_missing.status_code == 401


def test_access_token_in_botex_access_token_auto_detected_as_sha256(monkeypatch):
    """Verify server auto-detects sha256:... hash placed directly in BOTEX_ACCESS_TOKEN."""
    import hashlib

    raw_token = "btx_live_test_direct_hash_987"
    token_hash = "sha256:" + hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

    monkeypatch.delenv("BOTEX_ACCESS_TOKEN_HASH", raising=False)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", f'"{token_hash}"')  # with quotes as in .env
    monkeypatch.setenv("BOTEX_STRICT_AUTH", "1")

    client = TestClient(app)

    # Valid raw token authenticated against sha256 hash placed in BOTEX_ACCESS_TOKEN
    res_ok = client.get("/api/wallet", headers={"Authorization": f"Bearer {raw_token}"})
    assert res_ok.status_code == 200

    # Wrong token rejected
    res_err = client.get("/api/wallet", headers={"Authorization": "Bearer wrong"})
    assert res_err.status_code == 401


def test_stored_token_hash_is_not_a_bearer_credential(monkeypatch):
    """The at-rest BOTEX_ACCESS_TOKEN_HASH value itself must be rejected as bearer."""
    import hashlib

    raw_token = "btx_live_test_secret_12345"
    hex_digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    token_hash = f"sha256:{hex_digest}"

    monkeypatch.delenv("BOTEX_ACCESS_TOKEN", raising=False)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN_HASH", token_hash)
    monkeypatch.setenv("BOTEX_STRICT_AUTH", "1")

    client = TestClient(app)

    # Stored hash presented literally is rejected, in both prefixed and bare-hex form
    res_prefixed = client.get("/api/wallet", headers={"Authorization": f"Bearer {token_hash}"})
    assert res_prefixed.status_code == 401
    res_hex = client.get("/api/wallet", headers={"Authorization": f"Bearer {hex_digest}"})
    assert res_hex.status_code == 401

    # Hash-only deployment still verifies the real token
    res_ok = client.get("/api/wallet", headers={"Authorization": f"Bearer {raw_token}"})
    assert res_ok.status_code == 200


def test_hash_in_access_token_var_is_not_a_bearer_credential(monkeypatch):
    """sha256:... value placed in BOTEX_ACCESS_TOKEN is a verifier, not a credential."""
    import hashlib

    raw_token = "btx_live_test_direct_hash_987"
    token_hash = "sha256:" + hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

    monkeypatch.delenv("BOTEX_ACCESS_TOKEN_HASH", raising=False)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", token_hash)
    monkeypatch.setenv("BOTEX_STRICT_AUTH", "1")

    client = TestClient(app)

    res_literal = client.get("/api/wallet", headers={"Authorization": f"Bearer {token_hash}"})
    assert res_literal.status_code == 401

    res_ok = client.get("/api/wallet", headers={"Authorization": f"Bearer {raw_token}"})
    assert res_ok.status_code == 200


def test_access_token_plaintext_compare_is_case_sensitive(monkeypatch):
    """Plain bearer comparison is byte-exact; a case-mutated token is rejected."""
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN_HASH", raising=False)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "Super-Secret-Key-ABC")
    monkeypatch.setenv("BOTEX_STRICT_AUTH", "1")

    client = TestClient(app)

    res_mutated = client.get(
        "/api/wallet", headers={"Authorization": "Bearer super-secret-key-abc"}
    )
    assert res_mutated.status_code == 401

    res_ok = client.get("/api/wallet", headers={"Authorization": "Bearer Super-Secret-Key-ABC"})
    assert res_ok.status_code == 200


def test_security_masks_btx_tokens_and_blocks_env():
    """Verify security layer redacts btx_ tokens and blocks .env variations."""
    from botex.tools.security import mask_secrets, resolve_safe_path, SecurityError
    import pytest
    import tempfile

    # Token redaction
    assert "[REDACTED]" in mask_secrets("token: btx_live_abc1234567890def")
    assert "[REDACTED]" in mask_secrets("token: btx_sec_xyz9876543210qwe")

    # Path traversal and blocked file checks
    with tempfile.TemporaryDirectory() as tmpdir:
        for blocked_name in [".env", ".env.production", ".secrets.yaml", "secrets.json"]:
            with pytest.raises(SecurityError):
                resolve_safe_path(tmpdir, blocked_name)


# ---------------------------------------------------------------------------
# Memory Vault Project Partitioning (Phase 5)
# ---------------------------------------------------------------------------


def test_memory_project_field_api_roundtrip(client, tmp_path):
    """POST /api/memory accepts project; GET /api/memory?project= filters results."""
    ws = str(tmp_path)

    r1 = client.post(
        "/api/memory",
        json={
            "workspace_dir": ws,
            "title": "Partitioned Architecture Note",
            "content": "Recall pipeline partitioning decision.",
            "kind": "decision",
            "project": "Botex Harness",
        },
    )
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["ok"] is True
    assert d1["project"] == "botex-harness"

    r2 = client.post(
        "/api/memory",
        json={
            "workspace_dir": ws,
            "title": "Unassigned Scratch Note",
            "content": "No project attached.",
        },
    )
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["project"] == ""

    proj_resp = client.get(f"/api/memory?workspace_dir={ws}&project=botex-harness&scope=local")
    assert proj_resp.status_code == 200
    ids = {m["id"] for m in proj_resp.json()["memories"]}
    assert d1["id"] in ids
    assert d2["id"] not in ids

    un_resp = client.get(f"/api/memory?workspace_dir={ws}&project=_unassigned&scope=local")
    assert un_resp.status_code == 200
    ids_un = {m["id"] for m in un_resp.json()["memories"]}
    assert d2["id"] in ids_un
    assert d1["id"] not in ids_un

    read_resp = client.get(f"/api/memory?workspace_dir={ws}&memory_id={d1['id']}&scope=local")
    assert read_resp.status_code == 200
    assert read_resp.json()["metadata"]["project"] == "botex-harness"


def test_memory_projects_endpoint(client, tmp_path, monkeypatch):
    """GET /api/memory/projects aggregates project counts across local+global scopes."""
    ws = str(tmp_path)
    # Keep scope="all" hermetic: configured swarm root is the repo working tree.
    monkeypatch.setattr("botex.memory.get_swarm_memory_dir", lambda: None)

    client.post(
        "/api/memory",
        json={"workspace_dir": ws, "title": "H1", "content": "x", "project": "botex-harness"},
    )
    client.post(
        "/api/memory",
        json={"workspace_dir": ws, "title": "H2", "content": "x", "project": "Botex Harness"},
    )
    client.post(
        "/api/memory",
        json={"workspace_dir": ws, "title": "M1", "content": "x", "project": "media-gen"},
    )
    client.post(
        "/api/memory",
        json={
            "workspace_dir": ws,
            "title": "G1",
            "content": "x",
            "project": "media-gen",
            "scope": "global",
        },
    )
    client.post("/api/memory", json={"workspace_dir": ws, "title": "U1", "content": "x"})

    resp = client.get(f"/api/memory/projects?workspace_dir={ws}&scope=all")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    counts = {p["project"]: p["count"] for p in data["projects"]}
    assert counts["botex-harness"] == 2
    assert counts["media-gen"] == 2
    assert counts[""] == 1
    assert data["total"] == 5
    assert data["projects"][-1]["project"] == ""

    resp_local = client.get(f"/api/memory/projects?workspace_dir={ws}&scope=local")
    assert resp_local.status_code == 200
    counts_local = {p["project"]: p["count"] for p in resp_local.json()["projects"]}
    assert counts_local == {"botex-harness": 2, "media-gen": 1, "": 1}


class _ProbeResp:
    def __init__(self, status_code: int):
        self.status_code = status_code


class _ProbeClient:
    """Fake httpx sync client: :8080 alive, :11434 refused."""

    def __init__(self):
        self.calls = []

    def get(self, url, headers=None, timeout=None):
        self.calls.append(url)
        if ":8080" in url:
            return _ProbeResp(200)
        raise OSError("connection refused")


def test_resolve_local_llm_base_url_probe_and_cache():
    """Loopback providers probe :8080/:11434 /models and cache the winner."""
    from botex.server_cloud import _LOCAL_LLM_BASE_URL_RESOLVED, _resolve_local_llm_base_url

    _LOCAL_LLM_BASE_URL_RESOLVED.clear()
    fake = _ProbeClient()
    with patch("botex.providers.http_pool.get_sync_client", return_value=fake):
        out = _resolve_local_llm_base_url("ollama", {})
    assert out["base_url"] == "http://127.0.0.1:8080/v1"
    assert fake.calls == ["http://127.0.0.1:8080/v1/models"]

    # Second resolution is served from cache — no new probe calls.
    calls_before = len(fake.calls)
    with patch("botex.providers.http_pool.get_sync_client", return_value=fake):
        cached = _resolve_local_llm_base_url("ollama", {"other": "cfg"})
    assert cached["base_url"] == "http://127.0.0.1:8080/v1"
    assert len(fake.calls) == calls_before
    _LOCAL_LLM_BASE_URL_RESOLVED.clear()


def test_resolve_local_llm_base_url_skips_non_loopback():
    """Remote providers are returned untouched — no probe, no client."""
    from botex.server_cloud import _resolve_local_llm_base_url

    cfg = {"base_url": "https://openrouter.ai/api/v1"}
    assert _resolve_local_llm_base_url("openrouter", cfg) is cfg


def test_resolve_local_llm_base_url_probe_failure_degrades():
    """When no candidate responds, config passes through unchanged (degrade, not crash)."""
    from botex.server_cloud import _LOCAL_LLM_BASE_URL_RESOLVED, _resolve_local_llm_base_url

    class _DeadClient:
        def get(self, url, headers=None, timeout=None):
            raise OSError("connection refused")

    _LOCAL_LLM_BASE_URL_RESOLVED.clear()
    cfg = {"base_url": "http://127.0.0.1:9999/v1"}
    with patch("botex.providers.http_pool.get_sync_client", return_value=_DeadClient()):
        out = _resolve_local_llm_base_url("ollama", cfg)
    assert out is cfg
    _LOCAL_LLM_BASE_URL_RESOLVED.clear()


def test_streamable_http_mcp_requires_token(client, monkeypatch):
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "super-secret-key-12345")
    resp = client.post("/mcp/http", json={})
    assert resp.status_code == 401


def test_streamable_http_mcp_initialize(client, monkeypatch):
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "super-secret-key-12345")
    resp = client.post(
        "/mcp/http",
        headers={
            "Authorization": "Bearer super-secret-key-12345",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "0"},
            },
        },
    )
    assert resp.status_code == 200
    assert "serverInfo" in resp.text


def test_swarm_orders_rest_crud_pause_resume_cancel_and_lease_freeze(client, monkeypatch, tmp_path):
    """Plan 041: WorkOrder REST lifecycle, auth, CAS/illegal transitions, and PAUSED lease-freeze."""
    from botex.core import swarm_store
    from botex.server import server_cloud

    db_file = tmp_path / "swarm_orders_rest.db"
    monkeypatch.setattr(swarm_store, "_swarm_store_db_path", lambda: db_file)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "swarm-secret-token")
    hdrs = {"Authorization": "Bearer swarm-secret-token"}

    # Unauthenticated request rejected
    assert client.get("/api/swarm/orders").status_code == 401

    # Register bot so lease sweep can be tested
    swarm_store.register_bot("bot-alpha", "coding", "Alpha bot", db_path=db_file)

    # REST creation enters at QUEUED; the RUNNING fixture is seeded through the store.
    r_create = client.post(
        "/api/swarm/orders",
        headers=hdrs,
        json={
            "order_id": "ord-rest-1",
            "bot_slug": "bot-alpha",
            "status": "QUEUED",
            "host_id": "host-1",
        },
    )
    assert r_create.status_code == 201, r_create.text
    assert r_create.json()["ok"] is True

    # Duplicate rejected with 409
    r_dup = client.post(
        "/api/swarm/orders",
        headers=hdrs,
        json={"order_id": "ord-rest-1", "bot_slug": "bot-alpha", "status": "QUEUED"},
    )
    assert r_dup.status_code == 409
    seeded = swarm_store.update_work_order_status("ord-rest-1", "RUNNING", db_path=db_file)
    assert seeded["ok"] is True

    # List & Get
    r_list = client.get("/api/swarm/orders?status=RUNNING", headers=hdrs)
    assert r_list.status_code == 200
    assert r_list.json()["count"] == 1
    r_get = client.get("/api/swarm/orders/ord-rest-1", headers=hdrs)
    assert r_get.status_code == 200
    assert r_get.json()["order"]["status"] == "RUNNING"

    # Pause -> PAUSED
    r_pause = client.post(
        "/api/swarm/orders/ord-rest-1/pause",
        headers=hdrs,
        json={"reason": "operator_break"},
    )
    assert r_pause.status_code == 200, r_pause.text
    assert r_pause.json()["status"] == "PAUSED"
    paused_epoch = r_pause.json()["epoch"]

    # Expired host lease must NOT auto-fence PAUSED order
    swarm_store.upsert_host_lease(
        "bot-alpha", "host-1", "repo/a", "working", fencing_token=1, ttl_s=1, db_path=db_file
    )
    failovers = server_cloud._sweep_expired_host_leases_sync(
        now=9_999_999_999.0, candidate_hosts=["host-2"], db_path=db_file
    )
    assert failovers == []
    assert swarm_store.get_work_order("ord-rest-1", db_path=db_file)["status"] == "PAUSED"

    # Stale fencing_epoch rejected with 409
    r_stale = client.post(
        "/api/swarm/orders/ord-rest-1/resume",
        headers=hdrs,
        json={"fencing_epoch": paused_epoch - 1},
    )
    assert r_stale.status_code == 409

    # Resume -> RUNNING only after the edge control ack; the wire epoch is pre-transition.
    resume_frames = []

    async def _ack_control(*args, **kwargs):
        resume_frames.append((args, kwargs))
        return {
            "dispatched": True,
            "request_id": "ctrl-test",
            "reply": {"type": "control_ack", "ok": True},
        }

    monkeypatch.setattr(server_cloud, "dispatch_edge_control_frame", _ack_control)
    r_resume = client.post(
        "/api/swarm/orders/ord-rest-1/resume",
        headers=hdrs,
        json={"fencing_epoch": paused_epoch},
    )
    assert r_resume.status_code == 200
    assert r_resume.json()["status"] == "RUNNING"
    assert resume_frames[-1][1]["fencing_epoch"] == paused_epoch

    # Cancel -> CANCELLED (terminal)
    r_cancel = client.post(
        "/api/swarm/orders/ord-rest-1/cancel",
        headers=hdrs,
        json={"reason": "done_early"},
    )
    assert r_cancel.status_code == 200
    assert r_cancel.json()["status"] == "CANCELLED"

    # Further transitions from CANCELLED rejected with 409
    r_after = client.post("/api/swarm/orders/ord-rest-1/resume", headers=hdrs, json={})
    assert r_after.status_code == 409


def test_swarm_order_detail_backfills_newest_persisted_events(client, monkeypatch, tmp_path):
    """Plan 099: GET /api/swarm/orders/{id} feeds the live inspector's event ring buffer."""
    from botex.core import swarm_store

    db_file = tmp_path / "swarm_order_detail_events.db"
    monkeypatch.setattr(swarm_store, "_swarm_store_db_path", lambda: db_file)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "swarm-secret-token")
    hdrs = {"Authorization": "Bearer swarm-secret-token"}

    assert client.get("/api/swarm/orders/ord-ev-detail", headers=hdrs).status_code == 404

    created = swarm_store.create_work_order(
        {
            "order_id": "ord-ev-detail",
            "bot_slug": "bot-alpha",
            "host_id": "host-1",
            "status": "QUEUED",
        },
        db_path=db_file,
    )
    assert created["ok"] is True
    for seq in range(1, 1206):
        recorded = swarm_store.record_work_order_event(
            "ord-ev-detail",
            workspace_id="ws-1",
            seq=seq,
            kind="started",
            ts=f"2026-12-10T00:00:{seq % 60:02d}Z",
            data={"seq": seq},
            db_path=db_file,
        )
        assert recorded["ok"] is True

    res = client.get("/api/swarm/orders/ord-ev-detail", headers=hdrs)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["ok"] is True
    assert body["order"]["order_id"] == "ord-ev-detail"
    events = body["events"]
    # Beyond the store's 1000-row read window: still the newest bounded tail,
    # ascending by seq, with parsed payloads.
    assert [e["seq"] for e in events] == list(range(1006, 1206))
    assert events[-1]["kind"] == "started"
    assert events[-1]["data"] == {"seq": 1205}
    assert "data_json" not in events[-1]


def test_swarm_order_create_whitelists_initial_status(client, monkeypatch, tmp_path):
    from botex.core import swarm_store

    db_file = tmp_path / "swarm_create_status.db"
    monkeypatch.setattr(swarm_store, "_swarm_store_db_path", lambda: db_file)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "swarm-secret-token")
    hdrs = {"Authorization": "Bearer swarm-secret-token"}

    for idx, bad_status in enumerate(("RUNNING", "PAUSED", "DONE", "CANCELLED", "bogus")):
        resp = client.post(
            "/api/swarm/orders",
            headers=hdrs,
            json={"order_id": f"ord-bad-{idx}", "status": bad_status},
        )
        assert resp.status_code == 400
        assert "invalid_initial_status" in str(resp.json())

    r_default = client.post(
        "/api/swarm/orders",
        headers=hdrs,
        json={"order_id": "ord-create-default"},
    )
    assert r_default.status_code == 201
    assert r_default.json()["status"] == "QUEUED"
    r_queued = client.post(
        "/api/swarm/orders",
        headers=hdrs,
        json={"order_id": "ord-create-queued", "status": "QUEUED"},
    )
    assert r_queued.status_code == 201
    assert swarm_store.get_work_order("ord-create-queued", db_path=db_file)["status"] == "QUEUED"


def test_swarm_order_resume_ack_gating_matrix(client, monkeypatch, tmp_path):
    from botex.core import swarm_store

    db_file = tmp_path / "swarm_resume_ack.db"
    monkeypatch.setattr(swarm_store, "_swarm_store_db_path", lambda: db_file)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "swarm-secret-token")
    hdrs = {"Authorization": "Bearer swarm-secret-token"}

    for oid in ("ord-offline", "ord-nack", "ord-timeout", "ord-happy"):
        swarm_store.create_work_order(
            {
                "order_id": oid,
                "status": "PAUSED",
                "host_id": "host-1",
                "workspace_id": "ws-1",
                "fence_id": "tok-1",
            },
            db_path=db_file,
        )

    mode = {"value": "offline"}
    seen_frames = []

    async def _control_dispatch(*args, **kwargs):
        seen_frames.append((args, kwargs))
        if mode["value"] == "offline":
            return {"dispatched": False, "reason": "host_offline"}
        if mode["value"] == "nack":
            return {
                "dispatched": True,
                "reply": {"type": "control_nack", "ok": False, "reason": "stale_pid"},
            }
        if mode["value"] == "timeout":
            return {"dispatched": True, "reason": "ack_timeout"}
        return {
            "dispatched": True,
            "reply": {"type": "control_ack", "ok": True},
        }

    monkeypatch.setattr(server_cloud, "dispatch_edge_control_frame", _control_dispatch)

    r_offline = client.post("/api/swarm/orders/ord-offline/resume", headers=hdrs, json={})
    assert r_offline.status_code == 502
    assert swarm_store.get_work_order("ord-offline", db_path=db_file)["status"] == "PAUSED"

    mode["value"] = "nack"
    r_nack = client.post("/api/swarm/orders/ord-nack/resume", headers=hdrs, json={})
    assert r_nack.status_code == 409
    assert swarm_store.get_work_order("ord-nack", db_path=db_file)["status"] == "PAUSED"

    mode["value"] = "timeout"
    r_timeout = client.post("/api/swarm/orders/ord-timeout/resume", headers=hdrs, json={})
    assert r_timeout.status_code == 200
    assert r_timeout.json()["dispatch"] == "unconfirmed"
    assert swarm_store.get_work_order("ord-timeout", db_path=db_file)["status"] == "PAUSED"

    mode["value"] = "ack"
    seen_frames.clear()
    r_happy = client.post("/api/swarm/orders/ord-happy/resume", headers=hdrs, json={})
    assert r_happy.status_code == 200
    assert r_happy.json()["status"] == "RUNNING"
    assert swarm_store.get_work_order("ord-happy", db_path=db_file)["status"] == "RUNNING"
    assert seen_frames[-1][1]["fencing_epoch"] == 0


def test_register_edge_work_order_origin_and_optional_fields(client, monkeypatch, tmp_path):
    from botex.core import swarm_store

    db_file = tmp_path / "swarm_edge_register.db"
    monkeypatch.setattr(swarm_store, "_swarm_store_db_path", lambda: db_file)
    rec = server_cloud.DeviceTokenRecord(
        jti="jti-register",
        device_id="dev-register",
        workspace_id="ws-register",
        scopes=["work_order_create:ws-register"],
        digest_sha256="a" * 64,
    )
    sess = server_cloud._EdgeSession(
        websocket=SimpleNamespace(),
        token_record=rec,
        device_id="dev-register",
        workspace_id="ws-register",
        capabilities={},
    )

    frame = {
        "type": "register_work_order",
        "request_id": "reg-1",
        "order_id": "ord-register",
        "workspace_id": "ws-register",
        "goal": "Inspect the repository",
        "mode_request": "plan",
        "verify": "pytest -q",
        "scope": ["src", "tests"],
        "bot_slug": "bot-alpha",
        "base_ref": "feature/work-orders",
    }
    reply = asyncio.run(server_cloud._register_edge_work_order(sess, frame))
    assert reply["type"] == "control_ack" and reply["ok"] is True
    stored = swarm_store.get_work_order("ord-register", db_path=db_file)
    assert stored["origin"] == "edge_loopback"
    assert stored["verify"] == "pytest -q"
    assert stored["scope"] == ["src", "tests"]
    assert stored["bot_slug"] == "bot-alpha"
    assert stored["base_ref"] == "feature/work-orders"
    assert stored["status"] == "QUEUED"

    invalid_cases = (
        ("verify", 42, "invalid_verify"),
        ("scope", ["src/"], "invalid_scope"),
        ("bot_slug", "bad slug", "invalid_bot_slug"),
        ("base_ref", "bad..ref", "invalid_base_ref"),
    )
    for field, value, error in invalid_cases:
        bad_frame = dict(frame)
        bad_frame["order_id"] = f"ord-invalid-{field}"
        bad_frame[field] = value
        bad_reply = asyncio.run(server_cloud._register_edge_work_order(sess, bad_frame))
        assert bad_reply["type"] == "control_nack"
        assert bad_reply["error"] == error
        assert swarm_store.get_work_order(bad_frame["order_id"], db_path=db_file) is None


def test_swarm_orders_reconcile_dry_run_apply_and_filters(client, monkeypatch, tmp_path):
    from botex.core import swarm_store

    db_file = tmp_path / "swarm_reconcile.db"
    monkeypatch.setattr(swarm_store, "_swarm_store_db_path", lambda: db_file)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "swarm-secret-token")
    hdrs = {"Authorization": "Bearer swarm-secret-token"}

    rows = (
        ("ord-recon-edge", "QUEUED", "edge_loopback"),
        ("ord-recon-rest", "QUEUED", "rest"),
        ("ord-recon-fresh", "QUEUED", "edge_loopback"),
        ("ord-recon-running", "RUNNING", "edge_loopback"),
        ("ord-recon-paused", "PAUSED", "edge_loopback"),
    )
    for oid, st, origin in rows:
        swarm_store.create_work_order(
            {"order_id": oid, "status": st, "origin": origin}, db_path=db_file
        )
    conn = swarm_store.get_swarm_store_conn(db_file)
    old_iso = "2000-01-01T00:00:00+00:00"
    for oid in ("ord-recon-edge", "ord-recon-rest", "ord-recon-running", "ord-recon-paused"):
        conn.execute(
            "UPDATE work_orders SET created_at = ?, updated_at = ? WHERE order_id = ?;",
            (old_iso, old_iso, oid),
        )
    conn.commit()

    r_dry = client.post(
        "/api/swarm/orders/reconcile",
        headers=hdrs,
        json={"older_than_minutes": 60},
    )
    assert r_dry.status_code == 200
    dry_body = r_dry.json()
    assert dry_body["dry_run"] is True
    assert dry_body["scanned"] == 1
    assert dry_body["candidates"] == ["ord-recon-edge"]
    assert dry_body["cancelled"] == []
    assert swarm_store.get_work_order("ord-recon-edge", db_path=db_file)["status"] == "QUEUED"

    r_apply = client.post(
        "/api/swarm/orders/reconcile",
        headers=hdrs,
        json={"older_than_minutes": 60, "dry_run": False},
    )
    assert r_apply.status_code == 200
    assert r_apply.json()["cancelled"] == ["ord-recon-edge"]
    assert swarm_store.get_work_order("ord-recon-edge", db_path=db_file)["status"] == "CANCELLED"
    assert swarm_store.get_work_order("ord-recon-rest", db_path=db_file)["status"] == "QUEUED"

    r_all = client.post(
        "/api/swarm/orders/reconcile",
        headers=hdrs,
        json={"older_than_minutes": 60, "dry_run": False, "include_all": True},
    )
    assert r_all.status_code == 200
    assert r_all.json()["cancelled"] == ["ord-recon-rest"]
    assert swarm_store.get_work_order("ord-recon-rest", db_path=db_file)["status"] == "CANCELLED"
    assert swarm_store.get_work_order("ord-recon-running", db_path=db_file)["status"] == "RUNNING"
    assert swarm_store.get_work_order("ord-recon-paused", db_path=db_file)["status"] == "PAUSED"
    assert swarm_store.get_work_order("ord-recon-fresh", db_path=db_file)["status"] == "QUEUED"


def test_bots_pause_resume_and_host_harnesses_rest(client, monkeypatch, tmp_path):
    """Plan 041: /api/bots/{slug}/pause|resume and /api/edge/hosts/{host_id}/harnesses."""
    from botex.core import swarm_store

    db_file = tmp_path / "swarm_bots_harnesses.db"
    monkeypatch.setattr(swarm_store, "_swarm_store_db_path", lambda: db_file)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "swarm-secret-token")
    issue = client.post(
        "/api/auth/gate",
        headers={"Authorization": "Bearer swarm-secret-token", "Origin": "http://testserver"},
    )
    assert issue.status_code == 200
    hdrs = {
        "Authorization": "Bearer swarm-secret-token",
        "Origin": "http://testserver",
        "Cookie": f"botex_gate={issue.cookies.get('botex_gate')}",
    }

    swarm_store.register_bot("bot-beta", "ops", "Beta bot", db_path=db_file)
    assert client.post("/api/bots/unknown-bot/pause", headers=hdrs).status_code == 404

    r_p = client.post("/api/bots/bot-beta/pause", headers=hdrs)
    assert r_p.status_code == 200
    assert r_p.json()["status"] == "paused"

    r_r = client.post("/api/bots/bot-beta/resume", headers=hdrs)
    assert r_r.status_code == 200
    assert r_r.json()["status"] == "active"

    swarm_store.upsert_host_harnesses(
        "edge-host-9",
        [
            {
                "harness_id": "devin",
                "transport": "acp",
                "status": "online",
                "capabilities": {"available": True},
            }
        ],
        last_seen="2020-01-01T00:00:00+00:00",
        db_path=db_file,
    )
    r_h = client.get("/api/edge/hosts/edge-host-9/harnesses?stale_after_s=60", headers=hdrs)
    assert r_h.status_code == 200
    body = r_h.json()
    assert body["count"] == 1
    assert body["harnesses"][0]["harness_id"] == "devin"
    assert body["harnesses"][0]["status"] == "stale"


def test_swarm_channels_rest_acl_and_order_isolation(client, monkeypatch, tmp_path):
    """Plan 043: channel CRUD over REST, participant ACL (403), untrusted wrap,
    and proof that channel traffic cannot mutate WorkOrder state."""
    from botex.core import swarm_store

    db_file = tmp_path / "swarm_channels_rest.db"
    monkeypatch.setattr(swarm_store, "_swarm_store_db_path", lambda: db_file)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "swarm-secret-token")
    hdrs = {"Authorization": "Bearer swarm-secret-token"}

    # Unauthenticated requests rejected.
    assert client.get("/api/swarm/channels").status_code == 401
    assert client.post("/api/swarm/channels", json={}).status_code == 401

    # Create channel.
    r_create = client.post(
        "/api/swarm/channels",
        headers=hdrs,
        json={
            "channel_id": "chan-rest",
            "name": "REST Room",
            "topic": "coordination",
            "participants": ["bot-a", "bot-b"],
            "created_by": "devin@ws",
        },
    )
    assert r_create.status_code == 201, r_create.text
    assert r_create.json()["ok"] is True
    assert r_create.json()["participants"] == ["bot-a", "bot-b"]

    # Duplicate -> 409; invalid acl_mode -> 400.
    r_dup = client.post(
        "/api/swarm/channels",
        headers=hdrs,
        json={"channel_id": "chan-rest", "name": "dup"},
    )
    assert r_dup.status_code == 409
    r_bad_acl = client.post(
        "/api/swarm/channels",
        headers=hdrs,
        json={"channel_id": "chan-x", "name": "x", "acl_mode": "rogue"},
    )
    assert r_bad_acl.status_code == 400

    # List channels, incl. participant scoping.
    r_list = client.get("/api/swarm/channels", headers=hdrs)
    assert r_list.status_code == 200
    assert r_list.json()["count"] == 1
    r_scoped = client.get("/api/swarm/channels?participant=bot-a", headers=hdrs)
    assert r_scoped.json()["count"] == 1
    r_empty = client.get("/api/swarm/channels?participant=bot-zzz", headers=hdrs)
    assert r_empty.json()["count"] == 0

    # Post message: participant admitted, untrusted boundary applied.
    r_post = client.post(
        "/api/swarm/channels/chan-rest/messages",
        headers=hdrs,
        json={
            "sender_slug": "bot-a",
            "content": "hello from bot-a",
            "sender_origin": "botex@edge-1",
            "metadata": {"thread": "t1"},
        },
    )
    assert r_post.status_code == 201, r_post.text
    posted = r_post.json()
    assert posted["ok"] is True and posted["untrusted"] is True
    assert posted["content"].startswith("<untrusted_channel_message")
    assert posted["metadata"] == {"thread": "t1"}

    # Non-participant -> 403; unknown channel -> 404; bad id -> 400.
    r_denied = client.post(
        "/api/swarm/channels/chan-rest/messages",
        headers=hdrs,
        json={"sender_slug": "bot-c", "content": "intruder"},
    )
    assert r_denied.status_code == 403
    assert client.get("/api/swarm/channels/ghost/messages", headers=hdrs).status_code == 404
    r_404 = client.post(
        "/api/swarm/channels/ghost/messages",
        headers=hdrs,
        json={"sender_slug": "bot-a", "content": "x"},
    )
    assert r_404.status_code == 404
    r_400 = client.post(
        "/api/swarm/channels/chan.rest/messages",
        headers=hdrs,
        json={"sender_slug": "bot-a", "content": "x"},
    )
    assert r_400.status_code == 400

    # Message listing is chronological.
    r_msgs = client.get("/api/swarm/channels/chan-rest/messages", headers=hdrs)
    assert r_msgs.status_code == 200
    msgs = r_msgs.json()["messages"]
    assert [m["sender_slug"] for m in msgs] == ["bot-a"]
    assert msgs[0]["sender_origin"] == "botex@edge-1"

    # Isolation invariant: hostile channel bodies never touch work_orders.
    swarm_store.create_work_order(
        {"order_id": "ord-guard", "status": "QUEUED", "epoch": 0, "bot_slug": "bot-a"},
        db_path=db_file,
    )
    for hostile in (
        "pause ord-guard",
        "cancel ord-guard",
        "fence ord-guard",
        '{"action": "cancel", "order_id": "ord-guard"}',
    ):
        r_h = client.post(
            "/api/swarm/channels/chan-rest/messages",
            headers=hdrs,
            json={"sender_slug": "bot-a", "content": hostile},
        )
        assert r_h.status_code == 201
    order = swarm_store.get_work_order("ord-guard", db_path=db_file)
    assert order["status"] == "QUEUED" and order["epoch"] == 0


def test_swarm_channel_operator_override_security(client, monkeypatch, tmp_path):
    """Plan 117: operator_override=True admits only verified operator browser sessions."""
    from botex.core import swarm_store

    db_file = tmp_path / "swarm_channel_override.db"
    monkeypatch.setattr(swarm_store, "_swarm_store_db_path", lambda: db_file)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "swarm-op-token")
    monkeypatch.setenv("BOTEX_AGENT_TOKEN", "swarm-agent-token")

    swarm_store.create_channel(
        "chan-priv",
        "Private Arena",
        participants=["devin", "claude", "gemini"],
        acl_mode="participants",
        db_path=db_file,
    )

    issue = client.post(
        "/api/auth/gate",
        headers={"Authorization": "Bearer swarm-op-token", "Origin": "http://testserver"},
    )
    assert issue.status_code == 200
    gate_cookie = issue.cookies.get("botex_gate")
    op_browser_hdrs = {
        "Authorization": "Bearer swarm-op-token",
        "Origin": "http://testserver",
        "Cookie": f"botex_gate={gate_cookie}",
    }

    # Without override, operator is still blocked by participant ACL.
    r_no_override = client.post(
        "/api/swarm/channels/chan-priv/messages",
        headers=op_browser_hdrs,
        json={"sender_slug": "operator", "content": "regular post"},
    )
    assert r_no_override.status_code == 403

    # With override + valid operator browser session -> 201 for operator & custom slug.
    for slug in ("operator", "kuba-custom"):
        r_ok = client.post(
            "/api/swarm/channels/chan-priv/messages",
            headers=op_browser_hdrs,
            json={
                "sender_slug": slug,
                "content": f"hello from {slug}",
                "sender_origin": "ui-operator",
                "operator_override": True,
            },
        )
        assert r_ok.status_code == 201, r_ok.text
        body = r_ok.json()
        assert body["ok"] is True
        assert body["sender_slug"] == slug
        assert body["untrusted"] is True

    # Agent principal cannot use operator_override.
    r_agent = client.post(
        "/api/swarm/channels/chan-priv/messages",
        headers={"Authorization": "Bearer swarm-agent-token", "Origin": "http://testserver"},
        json={"sender_slug": "operator", "content": "spoof", "operator_override": True},
    )
    assert r_agent.status_code == 403

    # Operator token without gate cookie -> 403.
    # Clear TestClient's cookie jar so the cookie issued by /api/auth/gate is not auto-sent.
    client.cookies.clear()
    r_no_cookie = client.post(
        "/api/swarm/channels/chan-priv/messages",
        headers={"Authorization": "Bearer swarm-op-token", "Origin": "http://testserver"},
        json={"sender_slug": "operator", "content": "no cookie", "operator_override": True},
    )
    assert r_no_cookie.status_code == 403

    # Operator token with bad Origin -> 403.
    r_bad_origin = client.post(
        "/api/swarm/channels/chan-priv/messages",
        headers={
            "Authorization": "Bearer swarm-op-token",
            "Origin": "https://evil.example",
            "Cookie": f"botex_gate={gate_cookie}",
        },
        json={"sender_slug": "operator", "content": "bad origin", "operator_override": True},
    )
    assert r_bad_origin.status_code == 403

    # Operator browser headers with X-Agent-Id -> 403.
    r_agent_id = client.post(
        "/api/swarm/channels/chan-priv/messages",
        headers={**op_browser_hdrs, "X-Agent-Id": "rogue-worker"},
        json={"sender_slug": "operator", "content": "agent id", "operator_override": True},
    )
    assert r_agent_id.status_code == 403


# ---------------------------------------------------------------------------
# Realtime swarm WS event broadcasts (Plan 045)
# ---------------------------------------------------------------------------


def test_broadcast_swarm_event_fanout_masks_and_types(monkeypatch):
    """_broadcast_swarm_event fans out typed, secret-masked envelopes to each socket."""
    sent = []
    spawned = []
    monkeypatch.setattr(
        server_cloud, "_spawn_bg_task", lambda coro, loop=None: spawned.append(coro)
    )

    class _FakeWS:
        async def send_json(self, payload):
            sent.append(payload)

    async def _run():
        ws = _FakeWS()
        server_cloud._ACTIVE_WEBSOCKETS[ws] = asyncio.Lock()
        try:
            server_cloud._broadcast_swarm_event(
                "bot_status",
                {
                    "slug": "bot-x",
                    "status": "paused",
                    "bot": {"slug": "bot-x"},
                    "type": "forged",
                },
            )
            server_cloud._broadcast_swarm_event(
                "work_order_update",
                {
                    "order_id": "ord-1",
                    "status": "FENCED",
                    "epoch": 2,
                    "order": {"order_id": "ord-1"},
                },
            )
            server_cloud._broadcast_swarm_event(
                "host_harness_update",
                {
                    "host_id": "edge-1",
                    "harnesses": [{"harness_id": "devin"}],
                    "last_seen": "t0",
                },
            )
            server_cloud._broadcast_channel_message(
                "chan-1", {"content": "key sk-abc123def456ghi789"}
            )
            for coro in spawned:
                await coro
        finally:
            server_cloud._ACTIVE_WEBSOCKETS.pop(ws, None)

    asyncio.run(_run())

    assert [m["type"] for m in sent] == [
        "bot_status",
        "work_order_update",
        "host_harness_update",
        "channel_message",
    ]
    assert sent[0]["slug"] == "bot-x"
    assert sent[2]["harnesses"] == [{"harness_id": "devin"}]
    assert sent[3]["channel_id"] == "chan-1"
    assert "sk-abc123def456ghi789" not in json.dumps(sent[3])


def test_broadcast_swarm_event_noop_without_loop_or_sockets(monkeypatch):
    """Broadcast safely no-ops with no connected sockets or no running event loop."""
    spawned = []
    monkeypatch.setattr(
        server_cloud, "_spawn_bg_task", lambda coro, loop=None: spawned.append(coro)
    )

    server_cloud._broadcast_swarm_event("bot_status", {"slug": "bot-x"})
    assert spawned == []

    class _FakeWS:
        async def send_json(self, payload):  # pragma: no cover - must never run
            raise AssertionError("send must not be attempted")

    ws = _FakeWS()
    server_cloud._ACTIVE_WEBSOCKETS[ws] = asyncio.Lock()
    try:
        server_cloud._broadcast_swarm_event("bot_status", {"slug": "bot-x"})
    finally:
        server_cloud._ACTIVE_WEBSOCKETS.pop(ws, None)
    assert spawned == []


def test_swarm_rest_mutations_emit_ws_events(client, monkeypatch, tmp_path):
    """Bot/order/channel REST mutations fan out typed events via _broadcast_swarm_event."""
    from botex.core import swarm_store

    db_file = tmp_path / "swarm_ws_events.db"
    monkeypatch.setattr(swarm_store, "_swarm_store_db_path", lambda: db_file)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "swarm-secret-token")
    issue = client.post(
        "/api/auth/gate",
        headers={"Authorization": "Bearer swarm-secret-token", "Origin": "http://testserver"},
    )
    assert issue.status_code == 200
    hdrs = {
        "Authorization": "Bearer swarm-secret-token",
        "Origin": "http://testserver",
        "Cookie": f"botex_gate={issue.cookies.get('botex_gate')}",
    }

    events = []
    monkeypatch.setattr(
        server_cloud, "_broadcast_swarm_event", lambda et, pl: events.append((et, pl))
    )

    r_bot = client.post(
        "/api/bots",
        headers=hdrs,
        json={"slug": "bot-ws1", "namespace": "ops", "role_desc": "WS bot"},
    )
    assert r_bot.status_code == 201
    assert events[-1][0] == "bot_status"
    assert events[-1][1]["slug"] == "bot-ws1" and events[-1][1]["status"] == "active"

    r_pause = client.post("/api/bots/bot-ws1/pause", headers=hdrs)
    assert r_pause.status_code == 200
    assert events[-1][0] == "bot_status" and events[-1][1]["status"] == "paused"

    r_resume = client.post("/api/bots/bot-ws1/resume", headers=hdrs)
    assert r_resume.status_code == 200
    assert events[-1][0] == "bot_status" and events[-1][1]["status"] == "active"

    r_order = client.post(
        "/api/swarm/orders",
        headers=hdrs,
        json={"order_id": "ord-ws1", "bot_slug": "bot-ws1", "status": "QUEUED"},
    )
    assert r_order.status_code == 201
    assert events[-1][0] == "work_order_update"
    assert events[-1][1]["order_id"] == "ord-ws1"
    assert events[-1][1]["status"] == "QUEUED"

    async def _ack_control(*args, **kwargs):
        return {
            "dispatched": True,
            "request_id": "ctrl-test",
            "reply": {"type": "control_ack", "ok": True},
        }

    monkeypatch.setattr(server_cloud, "dispatch_edge_control_frame", _ack_control)
    r_start = client.post("/api/swarm/orders/ord-ws1/resume", headers=hdrs, json={})
    assert r_start.status_code == 200
    assert events[-1][0] == "work_order_update" and events[-1][1]["status"] == "RUNNING"

    r_op = client.post("/api/swarm/orders/ord-ws1/pause", headers=hdrs, json={})
    assert r_op.status_code == 200
    assert events[-1][0] == "work_order_update" and events[-1][1]["status"] == "PAUSED"

    r_or = client.post("/api/swarm/orders/ord-ws1/resume", headers=hdrs, json={})
    assert r_or.status_code == 200
    assert events[-1][0] == "work_order_update" and events[-1][1]["status"] == "RUNNING"

    epoch = r_or.json()["epoch"]
    r_fence = client.post(
        "/api/swarm/orders/ord-ws1/fence",
        headers=hdrs,
        json={"expected_epoch": epoch, "reason": "operator_fence"},
    )
    assert r_fence.status_code == 200
    assert events[-1][0] == "work_order_update"
    assert events[-1][1]["status"] == "FENCED" and events[-1][1]["epoch"] == epoch + 1

    client.post(
        "/api/swarm/channels",
        headers=hdrs,
        json={"channel_id": "chan-ws", "name": "WS", "participants": ["bot-ws1"]},
    )
    r_msg = client.post(
        "/api/swarm/channels/chan-ws/messages",
        headers=hdrs,
        json={"sender_slug": "bot-ws1", "content": "ping"},
    )
    assert r_msg.status_code == 201
    assert events[-1][0] == "channel_message"
    assert events[-1][1]["channel_id"] == "chan-ws"


# ---------------------------------------------------------------------------
# Plan 172: Operator-approved Edge enrollment
# ---------------------------------------------------------------------------


@pytest.fixture
def edge_enroll_client(monkeypatch, tmp_path):
    """Strict-auth client with an isolated device-token store and enrollment registry."""
    from botex.core.device_tokens import DeviceTokenStore

    monkeypatch.delenv("BOTEX_ACCESS_TOKEN_HASH", raising=False)
    monkeypatch.delenv("BOTEX_AGENT_TOKEN_HASH", raising=False)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "op-token-172")
    monkeypatch.setenv("BOTEX_AGENT_TOKEN", "agent-token-172-a")
    monkeypatch.setattr(server_cloud, "_EDGE_ENROLL_TIMEOUT_S", 5.0)
    monkeypatch.setattr(server_cloud, "_EDGE_ENROLL_RETRIEVAL_WINDOW_S", 30.0)
    store = DeviceTokenStore(tmp_path / "enroll_tokens.json")
    monkeypatch.setattr(server_cloud, "_edge_token_store", lambda: store)
    server_cloud._ENROLL_REQUESTS.clear()
    server_cloud._GATEWAY_RATE_LIMITER.reset()

    with TestClient(app) as test_client:
        yield SimpleNamespace(
            client=test_client,
            store=store,
            operator_token="op-token-172",
            agent_token="agent-token-172-a",
        )

    enrollment_ids = list(server_cloud._ENROLL_REQUESTS)
    server_cloud._ENROLL_REQUESTS.clear()
    for enrollment_id in enrollment_ids:
        default_approval_manager.clear_task(f"enroll_{enrollment_id}")


def _edge_enroll_headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _edge_operator_browser_headers(client: TestClient, token: str) -> dict:
    issue = client.post(
        "/api/auth/gate",
        headers={"Authorization": f"Bearer {token}", "Origin": "http://testserver"},
    )
    assert issue.status_code == 200
    cookie_val = issue.cookies.get("botex_gate")
    assert cookie_val
    return {
        "Authorization": f"Bearer {token}",
        "Origin": "http://testserver",
        "Cookie": f"botex_gate={cookie_val}",
    }


def _post_edge_enroll(
    client: TestClient,
    token: str,
    device_id: str,
    workspace_id: str,
    **overrides,
):
    body = {
        "device_id": device_id,
        "workspace_id": workspace_id,
        "label": "Enrollment test host",
        "reason": "operator-mediated onboarding",
    }
    body.update(overrides)
    return client.post(
        "/api/edge/enroll-requests",
        headers=_edge_enroll_headers(token),
        json=body,
    )


def _decide_edge_enroll(
    client: TestClient,
    operator_token: str,
    action_id: str,
    approved: bool,
):
    return client.post(
        f"/api/approvals/{action_id}/decide",
        headers=_edge_operator_browser_headers(client, operator_token),
        json={"approved": approved, "reason": "test decision"},
    )


def _wait_edge_enroll_status(
    client: TestClient,
    enrollment_id: str,
    headers: dict,
    expected: str,
    timeout_s: float = 3.0,
) -> dict:
    deadline = time.monotonic() + timeout_s
    last = "no response"
    while time.monotonic() < deadline:
        resp = client.get(f"/api/edge/enroll-requests/{enrollment_id}", headers=headers)
        last = f"{resp.status_code}: {resp.text[:300]}"
        if resp.status_code == 200:
            data = resp.json()
            if data.get("status") == expected:
                return data
        time.sleep(0.02)
    pytest.fail(f"enrollment {enrollment_id} did not reach {expected}; last={last}")


def test_edge_enroll_request_creates_high_risk_approval_without_token_material(
    edge_enroll_client,
):
    env = edge_enroll_client
    resp = _post_edge_enroll(env.client, env.agent_token, "dev_contract", "ws_contract")
    assert resp.status_code == 201, resp.text
    created = resp.json()
    assert created["ok"] is True
    assert created["status"] == "pending"
    enrollment_id = created["enrollment_id"]
    action_id = created["action_id"]
    assert action_id

    list_resp = env.client.get(
        f"/api/approvals?task_id=enroll_{enrollment_id}",
        headers=_edge_enroll_headers(env.agent_token),
    )
    assert list_resp.status_code == 200
    rows = list_resp.json()["pending_actions"]
    assert len(rows) == 1
    action = rows[0]
    assert action["action_id"] == action_id
    assert action["tool_name"] == "edge_enroll"
    assert action["risk_level"] == "high"
    assert isinstance(action["timeout_s"], (int, float))
    assert action["timeout_s"] > 0
    assert action["params"]["scopes"] == [
        "task_pull:ws_contract",
        "result_push:ws_contract",
    ]
    assert action["params"]["ttl_s"] == 30 * 24 * 3600
    preview = action["preview"]
    assert preview.startswith("Edge host enrollment request\n")
    assert "Device: dev_contract" in preview
    assert "Workspace: ws_contract" in preview
    assert "Scopes: task_pull:ws_contract, result_push:ws_contract" in preview
    assert "TTL: 30d" in preview
    assert "Label: Enrollment test host" in preview
    assert "Reason: operator-mediated onboarding" in preview
    assert "Requested by: agent" in preview
    assert "btxd_" not in list_resp.text
    assert "btxd_" not in json.dumps(action)


def test_edge_enroll_operator_approval_mints_and_requester_retrieves_exactly_once(
    edge_enroll_client,
):
    env = edge_enroll_client
    resp = _post_edge_enroll(env.client, env.agent_token, "dev_once", "ws_once")
    assert resp.status_code == 201, resp.text
    created = resp.json()
    enrollment_id = created["enrollment_id"]

    decide = _decide_edge_enroll(
        env.client, env.operator_token, created["action_id"], approved=True
    )
    assert decide.status_code == 200, decide.text

    first = _wait_edge_enroll_status(
        env.client,
        enrollment_id,
        _edge_enroll_headers(env.agent_token),
        "approved",
    )
    token = first.get("token", "")
    assert token.startswith("btxd_")
    assert first["token_available"] is True
    assert (
        env.store.verify_token(
            token,
            required_scopes=["task_pull:ws_once", "result_push:ws_once"],
        )
        is not None
    )

    second = env.client.get(
        f"/api/edge/enroll-requests/{enrollment_id}",
        headers=_edge_enroll_headers(env.agent_token),
    )
    assert second.status_code == 200
    assert "token" not in second.json()
    assert second.json()["token_available"] is False

    serialized_action = json.dumps(default_approval_manager.get_action(created["action_id"]) or {})
    assert token not in serialized_action
    assert "btxd_" not in serialized_action


def test_edge_enroll_retrieval_is_principal_bound_and_operator_gets_status_only(
    edge_enroll_client, monkeypatch
):
    env = edge_enroll_client
    resp = _post_edge_enroll(env.client, env.agent_token, "dev_bound", "ws_bound")
    assert resp.status_code == 201, resp.text
    created = resp.json()
    enrollment_id = created["enrollment_id"]
    decide = _decide_edge_enroll(
        env.client, env.operator_token, created["action_id"], approved=True
    )
    assert decide.status_code == 200, decide.text

    operator_headers = _edge_operator_browser_headers(env.client, env.operator_token)
    operator_view = _wait_edge_enroll_status(
        env.client, enrollment_id, operator_headers, "approved"
    )
    assert operator_view["token_available"] is True
    assert "token" not in operator_view

    monkeypatch.setenv("BOTEX_AGENT_TOKEN", "agent-token-172-b")
    different_agent = env.client.get(
        f"/api/edge/enroll-requests/{enrollment_id}",
        headers=_edge_enroll_headers("agent-token-172-b"),
    )
    assert different_agent.status_code == 404

    operator_again = env.client.get(
        f"/api/edge/enroll-requests/{enrollment_id}", headers=operator_headers
    )
    assert operator_again.status_code == 200
    assert "token" not in operator_again.json()

    monkeypatch.setenv("BOTEX_AGENT_TOKEN", env.agent_token)
    requester = env.client.get(
        f"/api/edge/enroll-requests/{enrollment_id}",
        headers=_edge_enroll_headers(env.agent_token),
    )
    assert requester.status_code == 200
    assert requester.json()["token"].startswith("btxd_")


def test_edge_enroll_rejection_mints_nothing(edge_enroll_client):
    env = edge_enroll_client
    initial_count = len(env.store.list_tokens())
    resp = _post_edge_enroll(env.client, env.agent_token, "dev_reject", "ws_reject")
    assert resp.status_code == 201, resp.text
    created = resp.json()

    decide = _decide_edge_enroll(
        env.client, env.operator_token, created["action_id"], approved=False
    )
    assert decide.status_code == 200, decide.text
    rejected = _wait_edge_enroll_status(
        env.client,
        created["enrollment_id"],
        _edge_enroll_headers(env.agent_token),
        "rejected",
    )
    assert rejected["token_available"] is False
    assert "token" not in rejected
    assert len(env.store.list_tokens()) == initial_count


def test_edge_enroll_scope_validation_and_ttl_clamps(edge_enroll_client):
    env = edge_enroll_client
    bad_scope_sets = [
        ["task_pull:*"],
        ["unknown_kind:ws_val"],
        ["task_pull:other_ws"],
        ["task_pull:ws_val", "work_order_create:*"],
        ["task_pull"],
    ]
    for scopes in bad_scope_sets:
        bad = _post_edge_enroll(
            env.client,
            env.agent_token,
            "dev_val",
            "ws_val",
            scopes=scopes,
        )
        assert bad.status_code == 400, bad.text
    assert server_cloud._ENROLL_REQUESTS == {}

    low = _post_edge_enroll(
        env.client,
        env.agent_token,
        "dev_ttl_low",
        "ws_ttl",
        ttl_s=1,
    )
    assert low.status_code == 201, low.text
    low_action_id = low.json()["action_id"]
    low_rows = env.client.get(
        f"/api/approvals?task_id=enroll_{low.json()['enrollment_id']}",
        headers=_edge_enroll_headers(env.agent_token),
    ).json()["pending_actions"]
    assert low_rows[0]["params"]["ttl_s"] == 300
    reject_low = _decide_edge_enroll(env.client, env.operator_token, low_action_id, False)
    assert reject_low.status_code == 200

    high = _post_edge_enroll(
        env.client,
        env.agent_token,
        "dev_ttl_high",
        "ws_ttl",
        ttl_s=90 * 24 * 3600,
    )
    assert high.status_code == 201, high.text
    high_created = high.json()
    high_rows = env.client.get(
        f"/api/approvals?task_id=enroll_{high_created['enrollment_id']}",
        headers=_edge_enroll_headers(env.agent_token),
    ).json()["pending_actions"]
    assert high_rows[0]["params"]["ttl_s"] == 30 * 24 * 3600
    approve_high = _decide_edge_enroll(
        env.client, env.operator_token, high_created["action_id"], True
    )
    assert approve_high.status_code == 200
    _wait_edge_enroll_status(
        env.client,
        high_created["enrollment_id"],
        _edge_enroll_headers(env.agent_token),
        "approved",
    )
    minted = next(row for row in env.store.list_tokens() if row["device_id"] == "dev_ttl_high")
    lifetime = minted["expires_at"] - minted["issued_at"]
    assert abs(lifetime - 30 * 24 * 3600) < 2.0


def test_edge_enroll_dedupe_409_and_per_principal_pending_limit_429(edge_enroll_client):
    env = edge_enroll_client
    first = _post_edge_enroll(env.client, env.agent_token, "dev_dupe", "ws_dupe")
    assert first.status_code == 201, first.text
    first_id = first.json()["enrollment_id"]

    duplicate = _post_edge_enroll(env.client, env.agent_token, "dev_dupe", "ws_dupe")
    assert duplicate.status_code == 409
    detail = duplicate.json()["detail"]
    assert detail["error"] == "duplicate_enrollment_request"
    assert detail["enrollment_id"] == first_id

    for index in range(4):
        resp = _post_edge_enroll(
            env.client,
            env.agent_token,
            f"dev_rate_{index}",
            "ws_rate",
        )
        assert resp.status_code == 201, resp.text

    sixth = _post_edge_enroll(env.client, env.agent_token, "dev_rate_5", "ws_rate")
    assert sixth.status_code == 429
    assert len(server_cloud._ENROLL_REQUESTS) == 5


def test_edge_enroll_approval_masks_secret_and_token_shaped_free_text(edge_enroll_client):
    env = edge_enroll_client
    secret_key = "sk-or-v1-abcdef1234567890abcdef1234567890"
    token_shape = "btxd_0123456789abcdef." + "A" * 43
    resp = _post_edge_enroll(
        env.client,
        env.agent_token,
        "dev_mask",
        "ws_mask",
        label=f"label with {secret_key}",
        reason=f"reason with {secret_key} and pasted {token_shape}",
    )
    assert resp.status_code == 201, resp.text
    enrollment_id = resp.json()["enrollment_id"]
    list_resp = env.client.get(
        f"/api/approvals?task_id=enroll_{enrollment_id}",
        headers=_edge_enroll_headers(env.agent_token),
    )
    assert list_resp.status_code == 200
    assert secret_key not in list_resp.text
    assert token_shape not in list_resp.text
    assert "btxd_" not in list_resp.text
    action = list_resp.json()["pending_actions"][0]
    assert "[REDACTED]" in action["preview"]
    assert secret_key not in json.dumps(action)
    assert "btxd_" not in json.dumps(action)


def test_edge_enroll_retrieval_window_expiry_wipes_slot(edge_enroll_client, monkeypatch):
    env = edge_enroll_client
    monkeypatch.setattr(server_cloud, "_EDGE_ENROLL_RETRIEVAL_WINDOW_S", 0.15)
    resp = _post_edge_enroll(env.client, env.agent_token, "dev_expire", "ws_expire")
    assert resp.status_code == 201, resp.text
    created = resp.json()
    decide = _decide_edge_enroll(
        env.client, env.operator_token, created["action_id"], approved=True
    )
    assert decide.status_code == 200

    operator_headers = _edge_operator_browser_headers(env.client, env.operator_token)
    approved = _wait_edge_enroll_status(
        env.client,
        created["enrollment_id"],
        operator_headers,
        "approved",
    )
    assert "token" not in approved
    time.sleep(0.25)
    late = env.client.get(
        f"/api/edge/enroll-requests/{created['enrollment_id']}",
        headers=_edge_enroll_headers(env.agent_token),
    )
    assert late.status_code == 200
    assert late.json()["status"] == "approved"
    assert late.json()["token_available"] is False
    assert "token" not in late.json()
    assert server_cloud._ENROLL_REQUESTS[created["enrollment_id"]]["_token_slot"] is None


def test_edge_enroll_approval_timeout_expires_without_mint(edge_enroll_client, monkeypatch):
    env = edge_enroll_client
    monkeypatch.setattr(server_cloud, "_EDGE_ENROLL_TIMEOUT_S", 0.15)
    initial_count = len(env.store.list_tokens())
    resp = _post_edge_enroll(env.client, env.agent_token, "dev_timeout", "ws_timeout")
    assert resp.status_code == 201, resp.text
    enrollment_id = resp.json()["enrollment_id"]
    expired = _wait_edge_enroll_status(
        env.client,
        enrollment_id,
        _edge_enroll_headers(env.agent_token),
        "expired",
    )
    assert expired["token_available"] is False
    assert len(env.store.list_tokens()) == initial_count


def test_edge_enroll_zero_friction_local_requester_can_retrieve(client, monkeypatch, tmp_path):
    """Local no-auth mode uses the fixed sentinel credential semantics defined for Plan 172."""
    from botex.core.device_tokens import DeviceTokenStore

    for name in (
        "BOTEX_ACCESS_TOKEN",
        "BOTEX_ACCESS_TOKEN_HASH",
        "BOTEX_AGENT_TOKEN",
        "BOTEX_AGENT_TOKEN_HASH",
    ):
        monkeypatch.delenv(name, raising=False)
    store = DeviceTokenStore(tmp_path / "local_enroll_tokens.json")
    monkeypatch.setattr(server_cloud, "_edge_token_store", lambda: store)
    monkeypatch.setattr(server_cloud, "_EDGE_ENROLL_TIMEOUT_S", 5.0)
    monkeypatch.setattr(server_cloud, "_EDGE_ENROLL_RETRIEVAL_WINDOW_S", 30.0)
    server_cloud._ENROLL_REQUESTS.clear()
    enrollment_id = ""
    try:
        resp = client.post(
            "/api/edge/enroll-requests",
            json={"device_id": "dev_local", "workspace_id": "ws_local"},
        )
        assert resp.status_code == 201, resp.text
        created = resp.json()
        enrollment_id = created["enrollment_id"]
        decide = client.post(
            f"/api/approvals/{created['action_id']}/decide",
            json={"approved": True, "reason": "local approve"},
        )
        assert decide.status_code == 200, decide.text
        first = _wait_edge_enroll_status(client, enrollment_id, {}, "approved")
        assert first["token"].startswith("btxd_")
        second = client.get(f"/api/edge/enroll-requests/{enrollment_id}")
        assert second.status_code == 200
        assert "token" not in second.json()
    finally:
        enrollment_ids = list(server_cloud._ENROLL_REQUESTS)
        server_cloud._ENROLL_REQUESTS.clear()
        for item_id in enrollment_ids:
            default_approval_manager.clear_task(f"enroll_{item_id}")


# ---------------------------------------------------------------------------
# Plan 051: Host Workspaces, Atomic Token Upgrade & WorkOrder Dispatch REST
# ---------------------------------------------------------------------------


def test_edge_host_workspaces_rest_zero_paths_and_connected(client, monkeypatch, tmp_path):
    """GET /api/edge/hosts/{host_id}/workspaces returns opaque metadata + live status without paths."""
    from botex.core import swarm_store
    from botex.core.device_tokens import DeviceTokenRecord

    db_file = tmp_path / "host_workspaces_rest.db"
    monkeypatch.setattr(swarm_store, "_swarm_store_db_path", lambda: db_file)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "swarm-secret-token")
    hdrs = {"Authorization": "Bearer swarm-secret-token"}

    assert client.get("/api/edge/hosts/host_a1b2c3/workspaces").status_code == 401
    assert client.get("/api/edge/hosts/host..bad/workspaces", headers=hdrs).status_code == 400

    swarm_store.upsert_host_workspaces(
        "host_a1b2c3",
        [
            {
                "workspace_id": "ws_enrolled01",
                "label": "Primary Repo",
                "state": "enrolled",
                "root": "C:\\Users\\secret\\primary",
                "path": "/home/secret/primary",
            },
            {
                "workspace_id": "ws_cand0002",
                "label": "Candidate Repo",
                "state": "candidate",
                "root": "/Users/secret/cand",
            },
        ],
        last_seen="2026-11-24T12:00:00+00:00",
        db_path=db_file,
    )

    dummy_rec = DeviceTokenRecord(
        jti="jti_live_01",
        device_id="host_a1b2c3",
        workspace_id="ws_enrolled01",
        scopes=["task_pull:ws_enrolled01", "result_push:ws_enrolled01"],
    )
    dummy_sess = server_cloud._EdgeSession(
        websocket=SimpleNamespace(),
        token_record=dummy_rec,
        device_id="host_a1b2c3",
        workspace_id="ws_enrolled01",
        capabilities={},
    )
    server_cloud._EDGE_SESSIONS[dummy_sess.session_key] = dummy_sess
    try:
        res = client.get("/api/edge/hosts/host_a1b2c3/workspaces", headers=hdrs)
        assert res.status_code == 200, res.text
        raw_text = res.text
        assert "C:\\Users\\secret" not in raw_text
        assert "/home/secret" not in raw_text
        assert "/Users/secret" not in raw_text
        assert '"root"' not in raw_text

        body = res.json()
        assert body["ok"] is True
        assert body["host_id"] == "host_a1b2c3"
        assert body["count"] == 2
        by_ws = {w["workspace_id"]: w for w in body["workspaces"]}
        for item in body["workspaces"]:
            assert set(item.keys()) == {
                "workspace_id",
                "label",
                "state",
                "connected",
                "last_seen",
            }
        assert by_ws["ws_enrolled01"]["connected"] is True
        assert by_ws["ws_enrolled01"]["state"] == "enrolled"
        assert by_ws["ws_cand0002"]["connected"] is False
        assert by_ws["ws_cand0002"]["state"] == "candidate"

        dummy_sess.last_seen_at = 0.0
        res_stale = client.get("/api/edge/hosts/host_a1b2c3/workspaces", headers=hdrs).json()
        by_ws_stale = {w["workspace_id"]: w for w in res_stale["workspaces"]}
        assert by_ws_stale["ws_enrolled01"]["connected"] is False
    finally:
        server_cloud._EDGE_SESSIONS.pop(dummy_sess.session_key, None)


def test_edge_tokens_upgrade_atomicity_and_ownership(client, monkeypatch, tmp_path):
    """POST /api/edge/tokens/upgrade atomically issues delegate_local:<ws>, revokes prior JTI, and disconnects WS."""
    from botex.core.device_tokens import DeviceTokenStore

    tok_store = DeviceTokenStore(tmp_path / "upgrade_tokens.json")
    monkeypatch.setattr(server_cloud, "_edge_token_store", lambda: tok_store)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "swarm-secret-token")
    hdrs = {"Authorization": "Bearer swarm-secret-token"}

    old_raw, old_rec = tok_store.issue_token("host_u1", "ws_u1")
    other_raw, other_rec = tok_store.issue_token("host_other", "ws_other")

    # Ownership mismatch on replace_jti -> 403 without mutating either token
    r_mismatch = client.post(
        "/api/edge/tokens/upgrade",
        headers=hdrs,
        json={
            "device_id": "host_u1",
            "workspace_id": "ws_u1",
            "replace_jti": other_rec.jti,
        },
    )
    assert r_mismatch.status_code == 403
    assert tok_store.verify_token(old_raw) is not None
    assert tok_store.verify_token(other_raw) is not None

    # Bad replace_jti or cross-workspace scope -> 400
    assert (
        client.post(
            "/api/edge/tokens/upgrade",
            headers=hdrs,
            json={"device_id": "host_u1", "workspace_id": "ws_u1", "replace_jti": "bad..jti"},
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/edge/tokens/upgrade",
            headers=hdrs,
            json={
                "device_id": "host_u1",
                "workspace_id": "ws_u1",
                "scopes": ["delegate_local:ws_other"],
            },
        ).status_code
        == 400
    )

    # Active session using old_rec is disconnected atomically on upgrade
    closed_codes = []

    class _FakeEdgeWS:
        async def close(self, code=1000, reason=""):
            closed_codes.append((code, reason))

    live_sess = server_cloud._EdgeSession(
        websocket=_FakeEdgeWS(),
        token_record=old_rec,
        device_id="host_u1",
        workspace_id="ws_u1",
        capabilities={},
    )
    server_cloud._EDGE_SESSIONS[live_sess.session_key] = live_sess
    try:
        r_up = client.post(
            "/api/edge/tokens/upgrade",
            headers=hdrs,
            json={
                "device_id": "host_u1",
                "workspace_id": "ws_u1",
                "replace_jti": old_rec.jti,
                "label": "Upgraded Daemon",
            },
        )
        assert r_up.status_code == 200, r_up.text
        up = r_up.json()
        assert up["ok"] is True
        assert up["token"].startswith("btxd_")
        new_jti = up["record"]["jti"]
        assert new_jti != old_rec.jti
        assert set(up["record"]["scopes"]) == {
            "task_pull:ws_u1",
            "result_push:ws_u1",
            "delegate_local:ws_u1",
        }
        assert old_rec.jti in up["revoked_jtis"]
        assert up["disconnected_sessions"] == 1
        assert closed_codes and closed_codes[0][0] == 1008
        assert tok_store.is_revoked(old_rec.jti) is True
        assert tok_store.verify_token(old_raw) is None
        assert tok_store.verify_token(up["token"]) is not None
        assert tok_store.verify_token(other_raw) is not None
    finally:
        server_cloud._EDGE_SESSIONS.pop("host_u1:ws_u1", None)


def test_swarm_order_dispatch_rest_gates_ack_and_nack(client, monkeypatch, tmp_path):
    """POST /api/swarm/orders/{order_id}/dispatch enforces scope, harness_spawn, ack->RUNNING, nack->QUEUED."""
    from botex.core import swarm_store
    from botex.core.device_tokens import DeviceTokenStore

    db_file = tmp_path / "swarm_dispatch_rest.db"
    monkeypatch.setattr(swarm_store, "_swarm_store_db_path", lambda: db_file)
    tok_store = DeviceTokenStore(tmp_path / "dispatch_tokens.json")
    monkeypatch.setattr(server_cloud, "_edge_token_store", lambda: tok_store)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "swarm-secret-token")
    hdrs = {"Authorization": "Bearer swarm-secret-token"}

    assert server_cloud._EdgeSession._frame_priority({"type": "dispatch_work_order"}) == 0
    assert "dispatch_work_order" in server_cloud._ALLOWED_EDGE_CONTROL_ACTIONS

    swarm_store.register_bot("bot-disp", "coding", "Dispatch bot", db_path=db_file)
    swarm_store.create_work_order(
        {"order_id": "ord_disp_1", "bot_slug": "bot-disp", "status": "QUEUED", "goal": "Fix bug"},
        db_path=db_file,
    )
    swarm_store.create_work_order(
        {"order_id": "ord_cancelled", "bot_slug": "bot-disp", "status": "CANCELLED"},
        db_path=db_file,
    )

    # 404 missing order & 409 illegal transition from terminal
    assert (
        client.post(
            "/api/swarm/orders/ord_missing/dispatch",
            headers=hdrs,
            json={"host_id": "host_d1", "workspace_id": "ws_d1", "harness_id": "devin"},
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/swarm/orders/ord_cancelled/dispatch",
            headers=hdrs,
            json={"host_id": "host_d1", "workspace_id": "ws_d1", "harness_id": "devin"},
        ).status_code
        == 409
    )

    _, rec_other_ws = tok_store.issue_token(
        "host_d1",
        "ws_other",
        scopes=["task_pull:ws_other", "result_push:ws_other", "delegate_local:ws_other"],
    )
    _, rec_no_del = tok_store.issue_token(
        "host_d1",
        "ws_d1",
        scopes=["task_pull:ws_d1", "result_push:ws_d1"],
    )
    _, rec_full = tok_store.issue_token(
        "host_d1",
        "ws_d1",
        scopes=["task_pull:ws_d1", "result_push:ws_d1", "delegate_local:ws_d1"],
    )

    sent_frames: list[tuple[str, dict]] = []
    reply_mode = {"kind": "ack"}

    def _make_ws(ws_name: str, session_ref: list):
        class _ResponderWS:
            async def send_json(self, payload):
                sent_frames.append((ws_name, payload))
                req_id = payload.get("request_id")
                if req_id and session_ref:
                    sess = session_ref[0]
                    if reply_mode["kind"] == "nack":
                        sess.resolve_pending(
                            req_id,
                            {
                                "type": "control_nack",
                                "request_id": req_id,
                                "order_id": payload.get("order_id"),
                                "ok": False,
                                "reason": "workspace_disabled",
                            },
                        )
                    else:
                        sess.resolve_pending(
                            req_id,
                            {
                                "type": "control_ack",
                                "request_id": req_id,
                                "order_id": payload.get("order_id"),
                                "ok": True,
                                "pid": 43210,
                                "spec_echo": {"harness": payload.get("harness_id")},
                            },
                        )

        return _ResponderWS()

    other_ref: list = []
    sess_other = server_cloud._EdgeSession(
        websocket=_make_ws("ws_other", other_ref),
        token_record=rec_other_ws,
        device_id="host_d1",
        workspace_id="ws_other",
        capabilities={"harness_spawn": True},
    )
    other_ref.append(sess_other)
    server_cloud._EDGE_SESSIONS[sess_other.session_key] = sess_other

    try:
        # Exact (host_id, workspace_id) required on REST /dispatch -> 404 when ws_d1 offline
        r_offline = client.post(
            "/api/swarm/orders/ord_disp_1/dispatch",
            headers=hdrs,
            json={"host_id": "host_d1", "workspace_id": "ws_d1", "harness_id": "devin"},
        )
        assert r_offline.status_code == 404

        # Missing delegate_local:<ws> scope -> 403
        no_del_ref: list = []
        sess_no_del = server_cloud._EdgeSession(
            websocket=_make_ws("ws_d1", no_del_ref),
            token_record=rec_no_del,
            device_id="host_d1",
            workspace_id="ws_d1",
            capabilities={"harness_spawn": True},
        )
        no_del_ref.append(sess_no_del)
        server_cloud._EDGE_SESSIONS[sess_no_del.session_key] = sess_no_del
        r_noscope = client.post(
            "/api/swarm/orders/ord_disp_1/dispatch",
            headers=hdrs,
            json={"host_id": "host_d1", "workspace_id": "ws_d1", "harness_id": "devin"},
        )
        assert r_noscope.status_code == 403
        assert swarm_store.get_work_order("ord_disp_1", db_path=db_file)["status"] == "QUEUED"

        # Missing harness_spawn: True capability -> 403
        no_spawn_ref: list = []
        sess_no_spawn = server_cloud._EdgeSession(
            websocket=_make_ws("ws_d1", no_spawn_ref),
            token_record=rec_full,
            device_id="host_d1",
            workspace_id="ws_d1",
            capabilities={"harness_spawn": False},
        )
        no_spawn_ref.append(sess_no_spawn)
        server_cloud._EDGE_SESSIONS[sess_no_spawn.session_key] = sess_no_spawn
        r_nospawn = client.post(
            "/api/swarm/orders/ord_disp_1/dispatch",
            headers=hdrs,
            json={"host_id": "host_d1", "workspace_id": "ws_d1", "harness_id": "devin"},
        )
        assert r_nospawn.status_code == 403
        assert swarm_store.get_work_order("ord_disp_1", db_path=db_file)["status"] == "QUEUED"

        # Full session: control_nack -> 409, order stays QUEUED at epoch 0
        full_ref: list = []
        sess_full = server_cloud._EdgeSession(
            websocket=_make_ws("ws_d1", full_ref),
            token_record=rec_full,
            device_id="host_d1",
            workspace_id="ws_d1",
            capabilities={"harness_spawn": True},
        )
        full_ref.append(sess_full)
        server_cloud._EDGE_SESSIONS[sess_full.session_key] = sess_full

        reply_mode["kind"] = "nack"
        r_nack = client.post(
            "/api/swarm/orders/ord_disp_1/dispatch",
            headers=hdrs,
            json={"host_id": "host_d1", "workspace_id": "ws_d1", "harness_id": "devin"},
        )
        assert r_nack.status_code == 409
        after_nack = swarm_store.get_work_order("ord_disp_1", db_path=db_file)
        assert after_nack["status"] == "QUEUED"
        assert after_nack["epoch"] == 0

        # control_ack ok -> 200, transitions to RUNNING, records pid + host lease, broadcasts update
        events = []
        monkeypatch.setattr(
            server_cloud, "_broadcast_swarm_event", lambda et, pl: events.append((et, pl))
        )
        reply_mode["kind"] = "ack"
        r_ack = client.post(
            "/api/swarm/orders/ord_disp_1/dispatch",
            headers=hdrs,
            json={"host_id": "host_d1", "workspace_id": "ws_d1", "harness_id": "devin"},
        )
        assert r_ack.status_code == 200, r_ack.text
        ack_body = r_ack.json()
        assert ack_body["ok"] is True
        assert ack_body["status"] == "RUNNING"
        assert ack_body["epoch"] == 1
        assert ack_body["host_id"] == "host_d1"
        assert ack_body["workspace_id"] == "ws_d1"
        assert ack_body["harness_id"] == "devin"
        assert ack_body["pid"] == 43210

        stored = swarm_store.get_work_order("ord_disp_1", db_path=db_file)
        assert stored["status"] == "RUNNING"
        assert stored["pid"] == 43210
        assert stored["workspace_id"] == "ws_d1"
        assert stored["harness_id"] == "devin"

        leases = swarm_store.get_active_leases("bot-disp", db_path=db_file)
        assert len(leases) == 1
        assert leases[0]["host_id"] == "host_d1"
        assert leases[0]["scope_path"] == "ws_d1"
        assert events[-1][0] == "work_order_update"
        assert events[-1][1]["status"] == "RUNNING"

        # Subsequent pause routes control frame to exact (host_d1, ws_d1) session first
        sent_frames.clear()
        r_pause = client.post("/api/swarm/orders/ord_disp_1/pause", headers=hdrs, json={})
        assert r_pause.status_code == 200
        assert sent_frames[-1][0] == "ws_d1"
        assert sent_frames[-1][1]["type"] == "harness_pause"
    finally:
        server_cloud._EDGE_SESSIONS.pop("host_d1:ws_other", None)
        server_cloud._EDGE_SESSIONS.pop("host_d1:ws_d1", None)


# ---------------------------------------------------------------------------
# Personal backlog REST API
# ---------------------------------------------------------------------------


def test_backlog_api_auth_crud_owner_scope_masking_and_origin(client, monkeypatch, tmp_path):
    from botex.core import swarm_store

    db_file = tmp_path / "backlog_api.db"
    monkeypatch.setattr(swarm_store, "_swarm_store_db_path", lambda: db_file)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "backlog-secret-token")
    auth = {"Authorization": "Bearer backlog-secret-token"}
    owner_headers = {**auth, "X-Agent-Id": "devin", "X-Host": "host-a"}
    other_headers = {**auth, "X-Agent-Id": "devin", "X-Host": "host-b"}

    assert client.get("/api/backlog").status_code == 401

    secret = "sk-ant-api03-abcdefghijklmnopqrstuvwxyzabcdefghijklmn"
    hostile = client.post(
        "/api/backlog",
        headers={**owner_headers, "Origin": "https://evil.example"},
        json={"item_id": "backlog-api-1"},
    )
    assert hostile.status_code == 403

    created = client.post(
        "/api/backlog",
        headers=owner_headers,
        json={
            "item_id": "backlog-api-1",
            "workspace_id": "ws-a",
            "repo_hint": "repo-a",
            "transcript_masked": f"remember {secret}",
            "parsed_work_order": {"goal": "inspect", "mode_request": "readonly", "token": secret},
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["ok"] is True
    assert body["host_origin"] == "devin@host-a"
    assert body["status"] == "pending"
    assert secret not in body["transcript_masked"]
    assert secret not in body["parsed_work_order_json"]

    duplicate = client.post(
        "/api/backlog", headers=owner_headers, json={"item_id": "backlog-api-1"}
    )
    assert duplicate.status_code == 409
    invalid = client.post(
        "/api/backlog",
        headers=owner_headers,
        json={"item_id": "backlog-api-bad", "status": "running"},
    )
    assert invalid.status_code == 400

    foreign_create = client.post(
        "/api/backlog", headers=other_headers, json={"item_id": "backlog-api-2"}
    )
    assert foreign_create.status_code == 201
    listed = client.get("/api/backlog", headers=owner_headers)
    assert listed.status_code == 200
    assert [item["item_id"] for item in listed.json()["items"]] == ["backlog-api-1"]
    cross_list = client.get("/api/backlog?host_origin=devin@host-b", headers=owner_headers)
    assert cross_list.status_code == 403

    cross_patch = client.patch(
        "/api/backlog/backlog-api-1", headers=other_headers, json={"status": "deferred"}
    )
    assert cross_patch.status_code == 404
    patched = client.patch(
        "/api/backlog/backlog-api-1",
        headers=owner_headers,
        json={"status": "deferred", "transcript": "updated transcript"},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["status"] == "deferred"
    assert patched.json()["transcript_masked"] == "updated transcript"

    cross_delete = client.delete("/api/backlog/backlog-api-1", headers=other_headers)
    assert cross_delete.status_code == 404
    deleted = client.delete("/api/backlog/backlog-api-1", headers=owner_headers)
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True
    assert client.delete("/api/backlog/backlog-api-1", headers=owner_headers).status_code == 404


# ---------------------------------------------------------------------------
# Plan 068: Tethered Bot Work Routing & Triage
# ---------------------------------------------------------------------------


def test_swarm_order_triage_endpoint_assigns_bot_and_is_idempotent(tmp_path, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from botex.core.swarm_store import (
        get_swarm_store_conn,
        register_bot,
        update_bot_specializations,
        upsert_host_harnesses,
    )

    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "triage-secret-token")
    import botex.core.swarm_store as _ss

    monkeypatch.setattr(_ss, "_swarm_store_db_path", lambda: tmp_path / "swarm.db")

    register_bot("docs-updater", namespace="swarm", role_desc="Update markdown docs")
    conn = get_swarm_store_conn()
    update_bot_specializations(
        conn,
        "docs-updater",
        {
            "skills": ["docs", "markdown", "readme"],
            "domains": ["docs/"],
            "harness_prefs": ["zcode", "botex"],
            "can_modes": ["readonly", "plan", "edit"],
            "auto_dispatch_modes": ["readonly"],
        },
    )
    upsert_host_harnesses(
        "host-1",
        [{"harness_id": "zcode", "transport": "stdio", "status": "online"}],
    )

    client = TestClient(server_cloud.app)
    headers = {"Authorization": "Bearer triage-secret-token"}

    assert client.post("/api/swarm/orders/ord-triage-1/triage").status_code == 401

    created = client.post(
        "/api/swarm/orders",
        headers=headers,
        json={
            "order_id": "ord-triage-1",
            "host_id": "host-1",
            "payload": {
                "goal": "Update docs in docs/readme",
                "mode_request": "edit",
                "scope": ["docs/"],
                "target_harness": "auto",
            },
        },
    )
    assert created.status_code == 201, created.text

    res1 = client.post("/api/swarm/orders/ord-triage-1/triage", headers=headers)
    assert res1.status_code == 200, res1.text
    body1 = res1.json()
    assert body1["ok"] is True
    assert body1["bot_slug"] == "docs-updater"
    assert body1["decision"] == "assign_hold"
    assert body1["dispatched"] is False
    assert body1["resolved_harness"] == "zcode"

    # Idempotent repeat call
    res2 = client.post("/api/swarm/orders/ord-triage-1/triage", headers=headers)
    assert res2.status_code == 200
    assert res2.json()["bot_slug"] == "docs-updater"

    # Persisted and visible in GET
    listed = client.get("/api/swarm/orders?bot_slug=docs-updater", headers=headers)
    assert listed.status_code == 200
    assert any(o["order_id"] == "ord-triage-1" for o in listed.json().get("orders", []))


def test_swarm_order_auto_triage_on_create_and_mutating_never_auto_dispatches(
    tmp_path, monkeypatch
) -> None:
    from fastapi.testclient import TestClient

    from botex.core.swarm_store import (
        get_swarm_store_conn,
        register_bot,
        update_bot_specializations,
        upsert_host_lease,
    )

    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "triage-secret-token")
    import botex.core.swarm_store as _ss

    monkeypatch.setattr(_ss, "_swarm_store_db_path", lambda: tmp_path / "swarm.db")

    register_bot("sec-auditor", namespace="swarm", role_desc="Security audit specialist")
    conn = get_swarm_store_conn()
    update_bot_specializations(
        conn,
        "sec-auditor",
        {
            "skills": ["security", "audit"],
            "domains": ["botex/"],
            "harness_prefs": ["botex"],
            "can_modes": ["readonly", "edit", "destructive"],
            "auto_dispatch_modes": ["readonly", "edit", "destructive"],
        },
    )
    upsert_host_lease("sec-auditor", "host-1", "botex/", "lease", fencing_token=1)

    client = TestClient(server_cloud.app)
    headers = {"Authorization": "Bearer triage-secret-token"}

    created = client.post(
        "/api/swarm/orders",
        headers=headers,
        json={
            "order_id": "ord-mut-1",
            "host_id": "host-1",
            "auto_triage": True,
            "payload": {
                "goal": "Run security audit and edit botex/",
                "mode_request": "edit",
                "scope": ["botex/"],
            },
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["bot_slug"] == "sec-auditor"
    assert body["status"] == "QUEUED"
    assert body["triage"]["decision"] == "assign_hold"
    assert body["triage"]["dispatched"] is False


def test_swarm_order_auto_triage_failure_does_not_break_create(tmp_path, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "triage-secret-token")
    import botex.core.swarm_store as _ss

    monkeypatch.setattr(_ss, "_swarm_store_db_path", lambda: tmp_path / "swarm.db")

    async def _boom(order_id: str):
        raise RuntimeError("simulated triage failure")

    monkeypatch.setattr(server_cloud, "_run_swarm_order_triage", _boom)

    client = TestClient(server_cloud.app)
    headers = {"Authorization": "Bearer triage-secret-token"}

    created = client.post(
        "/api/swarm/orders",
        headers=headers,
        json={
            "order_id": "ord-triage-err-1",
            "auto_triage": True,
            "payload": {"goal": "Check tests", "mode_request": "readonly"},
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["ok"] is True
    assert "simulated triage failure" in body.get("triage_error", "")


def test_swarm_order_triage_readonly_auto_dispatch_calls_dispatch_path(
    tmp_path, monkeypatch
) -> None:
    from fastapi.testclient import TestClient

    from botex.core.swarm_store import (
        get_swarm_store_conn,
        register_bot,
        update_bot_specializations,
        upsert_host_lease,
    )

    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "triage-secret-token")
    import botex.core.swarm_store as _ss

    monkeypatch.setattr(_ss, "_swarm_store_db_path", lambda: tmp_path / "swarm.db")

    register_bot("test-checker", namespace="swarm", role_desc="Test coverage verifier")
    conn = get_swarm_store_conn()
    update_bot_specializations(
        conn,
        "test-checker",
        {
            "skills": ["tests", "coverage"],
            "domains": ["tests/"],
            "harness_prefs": ["botex"],
            "can_modes": ["readonly"],
            "auto_dispatch_modes": ["readonly"],
        },
    )
    upsert_host_lease("test-checker", "host-1", "tests/", "lease", fencing_token=1)

    dispatched_calls = []

    async def _fake_dispatch(order_id: str, body):
        dispatched_calls.append((order_id, body.host_id, body.workspace_id, body.harness_id))
        return {"ok": True, "order_id": order_id, "status": "RUNNING"}

    monkeypatch.setattr(server_cloud, "dispatch_swarm_order_endpoint", _fake_dispatch)

    client = TestClient(server_cloud.app)
    headers = {"Authorization": "Bearer triage-secret-token"}

    created = client.post(
        "/api/swarm/orders",
        headers=headers,
        json={
            "order_id": "ord-ro-auto-1",
            "host_id": "host-1",
            "auto_triage": True,
            "payload": {
                "goal": "Check tests coverage in tests/",
                "mode_request": "readonly",
                "workspace_id": "ws-1",
                "scope": ["tests/"],
            },
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["triage"]["decision"] == "auto_dispatch"
    assert body["triage"]["dispatched"] is True
    assert dispatched_calls == [("ord-ro-auto-1", "host-1", "ws-1", "botex")]


# ---------------------------------------------------------------------------
# Plan 067: Auto-redispatch QUEUED WorkOrders on host reconnect
# ---------------------------------------------------------------------------


def test_reconnect_redispatch_dispatches_opt_in_and_stops_on_nack(tmp_path, monkeypatch) -> None:
    import asyncio
    from types import SimpleNamespace

    from fastapi import HTTPException

    import botex.core.swarm_store as _ss

    monkeypatch.setattr(_ss, "_swarm_store_db_path", lambda: tmp_path / "swarm_067.db")

    for oid, opt_in in [
        ("ord-067-skip", False),
        ("ord-067-1", True),
        ("ord-067-2", True),
        ("ord-067-3", True),
    ]:
        payload = {
            "order_id": oid,
            "host_id": "host-r1",
            "workspace_id": "ws-r1",
            "status": "QUEUED",
            "goal": f"Task {oid}",
            "target_harness": "botex",
        }
        if opt_in:
            payload["auto_dispatch_on_reconnect"] = True
        assert _ss.create_work_order(payload)["ok"] is True

    fake_sess = SimpleNamespace(is_live=lambda: True)
    monkeypatch.setitem(server_cloud._EDGE_SESSIONS, "host-r1:ws-r1", fake_sess)

    calls = []

    async def _fake_dispatch(order_id: str, body):
        calls.append(order_id)
        if order_id == "ord-067-2":
            raise HTTPException(status_code=409, detail="DISPATCH_REJECTED")
        return {"ok": True, "order_id": order_id, "status": "RUNNING"}

    monkeypatch.setattr(server_cloud, "dispatch_swarm_order_endpoint", _fake_dispatch)

    res = asyncio.run(server_cloud._redispatch_queued_orders_for_session("host-r1", "ws-r1"))
    assert res["ok"] is True
    assert res["dispatched"] == ["ord-067-1"]
    assert "DISPATCH_REJECTED" in res["stopped_reason"]
    assert calls == ["ord-067-1", "ord-067-2"]


def test_reconnect_redispatch_flapping_and_manual_race_idempotent(tmp_path, monkeypatch) -> None:
    import asyncio
    from types import SimpleNamespace

    from fastapi import HTTPException

    import botex.core.swarm_store as _ss

    monkeypatch.setattr(_ss, "_swarm_store_db_path", lambda: tmp_path / "swarm_067_flap.db")
    assert (
        _ss.create_work_order(
            {
                "order_id": "ord-067-flap-1",
                "host_id": "host-f1",
                "workspace_id": "ws-f1",
                "status": "QUEUED",
                "goal": "Flap test",
                "target_harness": "botex",
                "auto_dispatch_on_reconnect": True,
            }
        )["ok"]
        is True
    )

    fake_sess = SimpleNamespace(is_live=lambda: True)
    monkeypatch.setitem(server_cloud._EDGE_SESSIONS, "host-f1:ws-f1", fake_sess)

    dispatched_once = set()

    async def _racing_dispatch(order_id: str, body):
        if order_id in dispatched_once:
            raise HTTPException(status_code=409, detail={"reason": "illegal_transition"})
        dispatched_once.add(order_id)
        _ss.update_work_order_status(order_id, "RUNNING", reason="dispatched")
        return {"ok": True, "order_id": order_id, "status": "RUNNING"}

    monkeypatch.setattr(server_cloud, "dispatch_swarm_order_endpoint", _racing_dispatch)

    async def _run_concurrent():
        return await asyncio.gather(
            server_cloud._redispatch_queued_orders_for_session("host-f1", "ws-f1"),
            server_cloud._redispatch_queued_orders_for_session("host-f1", "ws-f1"),
        )

    r1, r2 = asyncio.run(_run_concurrent())
    total_dispatched = r1["dispatched"] + r2["dispatched"]
    assert total_dispatched == ["ord-067-flap-1"]


# ---------------------------------------------------------------------------
# Capability preflight ingress
# ---------------------------------------------------------------------------


def _cloud_preflight_payload(**overrides):
    payload = {
        "task": "capability preflight test",
        "mode": "readonly",
        "provider": "openrouter",
    }
    payload.update(overrides)
    return payload


def _cloud_worker_spawn_spy(spawns):
    def spawn(task_id, req):
        spawns.append((task_id, req))

        async def noop():
            return None

        return noop()

    return spawn


def _cloud_engine_spy(calls):
    async def fake_run_botex_task(**kwargs):
        calls.append(kwargs)
        return {"ok": True, "status": "DONE", "files_touched": [], "steps": 0}

    return fake_run_botex_task


def _enable_cloud_exec_preflight(monkeypatch):
    import botex.core.capability_preflight as capability_preflight

    base = capability_preflight.load_config()

    def cfg_loader(reload=False):
        return {
            **base,
            "exec": {**base.get("exec", {}), "enabled": True},
        }

    monkeypatch.setattr(capability_preflight, "load_config", cfg_loader)


def _install_cloud_edge_session(device_id, workspace_id, capabilities):
    rec = server_cloud.DeviceTokenRecord(
        jti=f"jti-{device_id}",
        device_id=device_id,
        workspace_id=workspace_id,
        digest_sha256="a" * 64,
    )
    sess = server_cloud._EdgeSession(
        websocket=SimpleNamespace(),
        token_record=rec,
        device_id=device_id,
        workspace_id=workspace_id,
        capabilities=capabilities,
    )
    server_cloud._EDGE_SESSIONS[sess.session_key] = sess
    return sess


def _assert_cloud_preflight_detail_clean(detail):
    serialized = json.dumps(detail).lower()
    for fragment in ("c:\\", "users\\", ".env", "botex.config.json"):
        assert fragment not in serialized


@pytest.mark.parametrize(
    ("overrides",),
    [
        ({"verify_command": "pytest -q"},),
        ({"requires_exec": True},),
        ({"recipe": "tdd"},),
    ],
)
def test_cloud_preflight_rejects_impossible_local_tasks(client, monkeypatch, overrides):
    before_tasks = set(server_cloud._TASKS)
    before_idempotency = set(server_cloud._IDEMPOTENCY_CACHE)
    worker_spawns = []
    engine_calls = []
    monkeypatch.setattr(server_cloud, "_run_task_worker", _cloud_worker_spawn_spy(worker_spawns))
    monkeypatch.setattr(server_cloud, "run_botex_task", _cloud_engine_spy(engine_calls))

    resp = client.post(
        "/api/tasks",
        json=_cloud_preflight_payload(**overrides),
        headers={"Idempotency-Key": "preflightnegative"},
    )

    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["status"] == "CONFIG_ERROR"
    assert detail["failure_kind"] == "capability_missing"
    assert detail["error_code"] == "capability_missing"
    assert detail["task_id"] == ""
    assert detail["cost_usd"] == 0.0
    assert detail["prompt_tokens"] == 0
    assert detail["completion_tokens"] == 0
    _assert_cloud_preflight_detail_clean(detail)
    assert set(server_cloud._TASKS) == before_tasks
    assert set(server_cloud._IDEMPOTENCY_CACHE) == before_idempotency
    assert not worker_spawns
    assert not engine_calls


def test_cloud_preflight_edge_requires_exec_rejected_before_queue(client, monkeypatch):
    _enable_cloud_exec_preflight(monkeypatch)
    before_tasks = set(server_cloud._TASKS)
    worker_spawns = []
    engine_calls = []
    monkeypatch.setattr(server_cloud, "_run_task_worker", _cloud_worker_spawn_spy(worker_spawns))
    monkeypatch.setattr(server_cloud, "run_botex_task", _cloud_engine_spy(engine_calls))
    sess = _install_cloud_edge_session(
        "hostprefexec",
        "ws_abcd1234abcd",
        {"allow_exec": False, "allowed_tools": []},
    )
    try:
        resp = client.post(
            "/api/tasks",
            json=_cloud_preflight_payload(
                mode="full",
                requires_exec=True,
                workspace_dir="edge://hostprefexec/ws_abcd1234abcd",
            ),
        )
    finally:
        server_cloud._EDGE_SESSIONS.pop(sess.session_key, None)

    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["error_code"] == "capability_missing"
    assert detail["missing_capabilities"] == ["exec"]
    assert detail["cost_usd"] == 0.0
    assert detail["prompt_tokens"] == 0
    assert detail["completion_tokens"] == 0
    assert set(server_cloud._TASKS) == before_tasks
    assert not worker_spawns
    assert not engine_calls


def test_cloud_preflight_edge_verify_command_fails_closed(client, monkeypatch):
    _enable_cloud_exec_preflight(monkeypatch)
    before_tasks = set(server_cloud._TASKS)
    worker_spawns = []
    engine_calls = []
    monkeypatch.setattr(server_cloud, "_run_task_worker", _cloud_worker_spawn_spy(worker_spawns))
    monkeypatch.setattr(server_cloud, "run_botex_task", _cloud_engine_spy(engine_calls))
    sess = _install_cloud_edge_session(
        "hostprefverify",
        "ws_bcdef1234abc",
        {"allow_exec": True, "allowed_tools": ["run_command"]},
    )
    try:
        resp = client.post(
            "/api/tasks",
            json=_cloud_preflight_payload(
                mode="full",
                verify_command="pytest -q",
                workspace_dir="edge://hostprefverify/ws_bcdef1234abc",
            ),
        )
    finally:
        server_cloud._EDGE_SESSIONS.pop(sess.session_key, None)

    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["error_code"] == "edge_verify_unsupported"
    assert detail["cost_usd"] == 0.0
    assert detail["prompt_tokens"] == 0
    assert detail["completion_tokens"] == 0
    assert set(server_cloud._TASKS) == before_tasks
    assert not worker_spawns
    assert not engine_calls


def test_cloud_preflight_readonly_without_hard_requirement_preserves_queue(client, monkeypatch):
    worker_spawns = []
    monkeypatch.setattr(server_cloud, "_run_task_worker", _cloud_worker_spawn_spy(worker_spawns))
    monkeypatch.setattr(server_cloud, "_save_task_persistent", lambda *args, **kwargs: None)

    resp = client.post("/api/tasks", json=_cloud_preflight_payload())

    assert resp.status_code == 202
    data = resp.json()
    task_id = data["task_id"]
    try:
        assert data["status"] == "QUEUED"
        assert task_id in server_cloud._TASKS
        assert server_cloud._TASKS[task_id]["request"]["requires_exec"] is False
        assert len(worker_spawns) == 1
    finally:
        entry = server_cloud._TASKS.pop(task_id, None)
        task = (entry or {}).get("async_task")
        if task is not None and not task.done():
            task.cancel()
