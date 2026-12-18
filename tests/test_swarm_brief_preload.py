# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Tests for /api/edge/ws hello_ack swarm_brief preload resilience (Plan 114)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import botex  # noqa: F401  # install legacy alias graft first
import botex.server.server_cloud as server_cloud
import server as botex_server
from botex.core import swarm_store
from botex.core.device_tokens import DeviceTokenStore
from botex.edge import EdgeCapabilities, EdgeRunner
from botex.edge.runner import get_local_swarm_cache_dir
from botex.server import config as server_config
from botex.server.server_cloud import _EDGE_SESSIONS, _GATEWAY_RATE_LIMITER, app


@pytest.fixture(autouse=True)
def _isolated_preload_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    swarm_db = tmp_path / "swarm_preload.db"
    penal_db = tmp_path / "penal_preload.db"
    briefs_dir = tmp_path / "bot_briefs"
    briefs_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BOTEX_SWARM_STORE_DB", str(swarm_db))
    monkeypatch.setenv("BOTEX_PENAL_DB_PATH", str(penal_db))
    monkeypatch.setenv("BOTEX_SWARM_BRIEFS_DIR", str(briefs_dir))
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN_HASH", raising=False)
    monkeypatch.delenv("BOTEX_STRICT_AUTH", raising=False)
    monkeypatch.setenv("BOTEX_GATEWAY_RPM", "240")
    monkeypatch.setattr(
        "botex.ops.migrate_projects.ensure_projects_migrated",
        lambda *args, **kwargs: {"ok": True, "roots": [], "total_updated": 0},
    )
    monkeypatch.setattr(
        server_cloud,
        "search_memory",
        lambda **kwargs: {"ok": True, "count": 0, "memories": []},
    )
    ws_dir = tmp_path / "cloud_ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    store = DeviceTokenStore(ws_dir / ".botex" / "device_tokens.json")
    monkeypatch.setattr(server_cloud, "_edge_token_store", lambda: store)
    monkeypatch.setattr(server_cloud, "resolve_workspace", lambda value="": str(ws_dir))

    server_config.load_config(reload=True)
    server_cloud._reset_swarm_brief_cache()
    botex_server._reset_seen_brief_etags()
    _GATEWAY_RATE_LIMITER.reset()
    _EDGE_SESSIONS.clear()
    yield store
    _EDGE_SESSIONS.clear()
    _GATEWAY_RATE_LIMITER.reset()
    server_cloud._reset_swarm_brief_cache()
    botex_server._reset_seen_brief_etags()
    swarm_store.close_swarm_store_dbs()


def test_hello_ack_includes_swarm_brief_preload(_isolated_preload_env):
    store = _isolated_preload_env
    swarm_store.register_bot("ops-sentinel", "ops", role_desc="Cloud Health Watch")
    swarm_store.upsert_bot_brief("ops-sentinel", "All systems green.")
    swarm_store.create_channel("chan-1", "Ops Room", topic="Health checks")

    raw_token, _ = store.issue_token("edge-1", "ws1", scopes=["task_pull:ws1", "result_push:ws1"])
    with TestClient(app) as client:
        with client.websocket_connect(
            "/api/edge/ws", headers={"Authorization": f"Bearer {raw_token}"}
        ) as ws:
            ws.send_json(
                {
                    "type": "hello",
                    "device_id": "edge-1",
                    "workspace_id": "ws1",
                    "capabilities": {"allow_exec": False, "max_output_bytes": 8192},
                    "protocol_version": "1.0",
                    "client_version": "2.1.0",
                }
            )
            ack = ws.receive_json()
            assert ack["type"] == "hello_ack"
            assert ack["device_id"] == "edge-1"
            assert isinstance(ack.get("swarm_brief"), dict)
            assert ack["swarm_brief"]["ok"] is True
            assert ack["swarm_brief"]["etag"]
            assert ack["swarm_brief"]["channels"]["open"] == 1

            sync = ws.receive_json()
            assert sync["type"] == "brief_sync"
            assert isinstance(sync.get("swarm_brief"), dict)
            assert sync["swarm_brief"]["etag"] == ack["swarm_brief"]["etag"]

    # EdgeRunner._handle_hello_ack consumes the preloaded swarm_brief into local fast-cache
    runner = EdgeRunner(
        "wss://example.invalid/api/edge/ws",
        token="btxd_test.secret",
        device_id="edge-1",
        workspace_id="ws1",
        workspace_root=get_local_swarm_cache_dir(),
        caps=EdgeCapabilities(allow_exec=False),
    )
    runner._handle_hello_ack(ack)

    swarm_dir = get_local_swarm_cache_dir()
    md_path = swarm_dir / "swarm_brief.md"
    json_path = swarm_dir / "swarm_brief.json"
    bb_path = swarm_dir / "blackbox_stats.json"
    ch_path = swarm_dir / "channels_summary.json"
    assert md_path.is_file()
    assert json_path.is_file()
    assert bb_path.is_file()
    assert ch_path.is_file()
    persisted = json.loads(json_path.read_text(encoding="utf-8"))
    assert persisted["etag"] == ack["swarm_brief"]["etag"]
    assert persisted["channels"]["open"] == 1
    assert "ops-sentinel" in md_path.read_text(encoding="utf-8")


def test_hello_ack_succeeds_when_swarm_brief_builder_raises(
    monkeypatch: pytest.MonkeyPatch, _isolated_preload_env
):
    store = _isolated_preload_env

    def _fail_builder():
        raise RuntimeError("simulated brief assembly failure")

    monkeypatch.setattr(server_cloud, "_build_swarm_brief_payload", _fail_builder)
    raw_token, _ = store.issue_token("edge-2", "ws1", scopes=["task_pull:ws1", "result_push:ws1"])
    with TestClient(app) as client:
        with client.websocket_connect(
            "/api/edge/ws", headers={"Authorization": f"Bearer {raw_token}"}
        ) as ws:
            ws.send_json(
                {
                    "type": "hello",
                    "device_id": "edge-2",
                    "workspace_id": "ws1",
                    "capabilities": {"allow_exec": False, "max_output_bytes": 8192},
                    "protocol_version": "1.0",
                    "client_version": "2.1.0",
                }
            )
            ack = ws.receive_json()
            assert ack["type"] == "hello_ack"
            assert ack["device_id"] == "edge-2"
            assert "swarm_brief" not in ack

            ws.send_json({"type": "ping", "ts": 1.0})
            pong = ws.receive_json()
            assert pong["type"] == "pong"
