# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Security contracts for Cloud-anchored workspace freeze/unfreeze."""

from __future__ import annotations

import asyncio
import hashlib
import os
import stat
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from botex.core import swarm_store
from botex.edge.runner import _stat_one_workspace_path
from botex.ops.ops_sentinel import (
    OPS_SENTINEL_SLUG,
    ensure_ops_sentinel_registered,
    verify_and_unfreeze_via_sentinel,
)
from botex.server import server_cloud
from botex.server.server_cloud import app


@pytest.fixture(autouse=True)
def _isolated_swarm_db(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "botex.ops.migrate_projects.ensure_projects_migrated",
        lambda *args, **kwargs: {"ok": True, "roots": [], "total_updated": 0},
    )
    db_path = tmp_path / "swarm_store.db"
    monkeypatch.setattr(swarm_store, "_swarm_store_db_path", lambda: db_path)
    yield db_path
    swarm_store.close_swarm_store_dbs()


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN_HASH", raising=False)
    monkeypatch.delenv("BOTEX_AGENT_TOKEN", raising=False)
    monkeypatch.delenv("BOTEX_AGENT_TOKEN_HASH", raising=False)
    with TestClient(app) as test_client:
        yield test_client


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _clean_probe(expected_sha: str):
    async def _probe(workspace_key: str, paths: list[str]) -> dict:
        return {
            "ok": True,
            "results": {
                rel: {
                    "exists": True,
                    "is_regular": True,
                    "reparse_or_link": False,
                    "sha256": expected_sha,
                }
                for rel in paths
            },
        }

    return _probe


def _mismatch_probe():
    async def _probe(workspace_key: str, paths: list[str]) -> dict:
        return {
            "ok": True,
            "results": {
                rel: {
                    "exists": True,
                    "is_regular": True,
                    "reparse_or_link": False,
                    "sha256": "0" * 64,
                }
                for rel in paths
            },
        }

    return _probe


def test_agent_token_lockdown(client, monkeypatch):
    operator_token = "operator-token-123"
    agent_token = "agent-token-456"
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", operator_token)
    monkeypatch.setenv("BOTEX_AGENT_TOKEN", agent_token)
    headers = {"Authorization": f"Bearer {agent_token}", "Origin": "http://testserver"}

    assert client.post("/api/auth/gate", headers=headers).status_code == 403
    assert client.post("/api/edge/freezes/f123/unfreeze", headers=headers).status_code == 403
    assert (
        client.post(
            "/api/approvals/a123/decide",
            headers=headers,
            json={"approved": True},
        ).status_code
        == 403
    )
    assert client.post("/api/bots/ops-sentinel/pause", headers=headers).status_code == 403

    verify = client.post(
        "/api/bots/ops-sentinel/unfreeze-verify",
        headers={**headers, "X-Agent-Id": "reviewer", "X-Host": "edgehost"},
        json={"freeze_id": "missing", "justification": "verify clean workspace"},
    )
    assert verify.status_code == 200
    assert verify.json()["status"] == "FREEZE_NOT_FOUND"


def test_operator_unfreeze_requires_cookie_origin_and_bypasses_cooldown(
    client, monkeypatch, tmp_path
):
    token = "operator-token-123"
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", token)
    key = "edge:dev/ws"
    rec = swarm_store.freeze_workspace(
        key,
        "task-op",
        reason="unverified_rollback",
        workspace_ref=key,
        pre_mutation_manifest={"a.txt": {"existed": True, "sha256": _sha(b"old")}},
    )
    conn = swarm_store.get_swarm_store_conn()
    conn.execute(
        "INSERT INTO sentinel_unfreeze_cooldowns"
        " (workspace_key, last_unfrozen_at, last_freeze_id, requester_origin)"
        " VALUES (?, ?, ?, ?);",
        (key, 9999999999.0, "prior", "ops-sentinel"),
    )
    conn.commit()

    bare = client.post(
        f"/api/edge/freezes/{rec['freeze_id']}/unfreeze",
        headers={"Authorization": f"Bearer {token}", "Origin": "http://testserver"},
    )
    assert bare.status_code == 403

    issue = client.post(
        "/api/auth/gate",
        headers={"Authorization": f"Bearer {token}", "Origin": "http://testserver"},
    )
    assert issue.status_code == 200
    cookie = issue.cookies.get("botex_gate")
    assert cookie

    no_origin = client.post(
        f"/api/edge/freezes/{rec['freeze_id']}/unfreeze",
        headers={"Authorization": f"Bearer {token}", "Cookie": f"botex_gate={cookie}"},
    )
    assert no_origin.status_code == 403

    ok = client.post(
        f"/api/edge/freezes/{rec['freeze_id']}/unfreeze",
        headers={
            "Authorization": f"Bearer {token}",
            "Cookie": f"botex_gate={cookie}",
            "Origin": "http://testserver",
        },
    )
    assert ok.status_code == 200
    body = ok.json()
    assert body["ok"] is True
    assert body["cleared_by"] == "operator_pwa"
    assert swarm_store.get_workspace_freeze(key) is None


def test_sentinel_clean_cryptographic_proof_unfreezes():
    ensure_ops_sentinel_registered()
    sha = _sha(b"original-bytes")
    rec = swarm_store.freeze_workspace(
        "edge:dev/ws",
        "task-clean",
        reason="unverified_rollback",
        pre_mutation_manifest={"src/a.txt": {"existed": True, "sha256": sha}},
    )
    res = asyncio.run(
        verify_and_unfreeze_via_sentinel(
            rec["freeze_id"],
            requester_origin="agent@edge",
            justification="rollback restored original bytes",
            edge_probe_fn=_clean_probe(sha),
        )
    )
    assert res["ok"] is True
    assert res["status"] == "UNFROZEN_VERIFIED"
    assert res["sha256_attestation"] == {"src/a.txt": sha}
    assert swarm_store.get_workspace_freeze("edge:dev/ws") is None


def test_sentinel_rest_endpoint_uses_server_side_origin_and_probe(client, monkeypatch):
    token = "agent-token-456"
    monkeypatch.setenv("BOTEX_AGENT_TOKEN", token)
    ensure_ops_sentinel_registered()
    sha = _sha(b"original-bytes")
    rec = swarm_store.freeze_workspace(
        "edge:dev/ws",
        "task-clean-rest",
        reason="unverified_rollback",
        pre_mutation_manifest={"src/a.txt": {"existed": True, "sha256": sha}},
    )
    monkeypatch.setattr(server_cloud, "_edge_stat_probe_for_freeze", _clean_probe(sha))
    resp = client.post(
        "/api/bots/ops-sentinel/unfreeze-verify",
        headers={
            "Authorization": f"Bearer {token}",
            "X-Agent-Id": "reviewer",
            "X-Host": "edgehost",
        },
        json={
            "freeze_id": rec["freeze_id"],
            "justification": "rollback restored original bytes",
            "origin": "spoofed@evil",
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "UNFROZEN_VERIFIED"


def test_sentinel_mismatch_strikes_escalate_to_hitl_only():
    ensure_ops_sentinel_registered()
    sha = _sha(b"original-bytes")
    rec = swarm_store.freeze_workspace(
        "edge:dev/ws",
        "task-dirty",
        reason="unverified_rollback",
        pre_mutation_manifest={"src/a.txt": {"existed": True, "sha256": sha}},
    )
    kwargs = {
        "requester_origin": "agent@edge",
        "justification": "rollback restored original bytes",
        "edge_probe_fn": _mismatch_probe(),
    }
    first = asyncio.run(verify_and_unfreeze_via_sentinel(rec["freeze_id"], **kwargs))
    assert first["status"] == "DIRTY_WORKSPACE_ESCALATED"
    assert first["probe_failures"] == 1
    assert first["escalated_hitl_only"] is False

    second = asyncio.run(verify_and_unfreeze_via_sentinel(rec["freeze_id"], **kwargs))
    assert second["status"] == "DIRTY_WORKSPACE_ESCALATED"
    assert second["probe_failures"] == 2
    assert second["escalated_hitl_only"] is True

    third = asyncio.run(verify_and_unfreeze_via_sentinel(rec["freeze_id"], **kwargs))
    assert third["status"] == "HITL_REQUIRED"
    assert third["reason"] == "escalated_hitl_only"


def test_sentinel_exec_dirty_never_auto_unfreezes():
    ensure_ops_sentinel_registered()
    sha = _sha(b"original-bytes")
    rec = swarm_store.freeze_workspace(
        "edge:dev/ws",
        "task-exec",
        reason="unverified_rollback",
        exec_dirty=True,
        pre_mutation_manifest={"src/a.txt": {"existed": True, "sha256": sha}},
    )
    res = asyncio.run(
        verify_and_unfreeze_via_sentinel(
            rec["freeze_id"],
            requester_origin="agent@edge",
            justification="rollback restored original bytes",
            edge_probe_fn=_clean_probe(sha),
        )
    )
    assert res["status"] == "HITL_REQUIRED"
    assert res["reason"] == "exec_dirty"
    assert swarm_store.get_workspace_freeze("edge:dev/ws") is not None


def test_sentinel_cooldown_and_self_unfreeze_fail_closed():
    ensure_ops_sentinel_registered()
    sha = _sha(b"original-bytes")
    key = "edge:dev/ws"
    first = swarm_store.freeze_workspace(
        key,
        "task-owner",
        reason="unverified_rollback",
        pre_mutation_manifest={"src/a.txt": {"existed": True, "sha256": sha}},
    )
    self_denial = asyncio.run(
        verify_and_unfreeze_via_sentinel(
            first["freeze_id"],
            requester_origin="agent@edge",
            requester_task_id="task-owner",
            justification="rollback restored original bytes",
            edge_probe_fn=_clean_probe(sha),
        )
    )
    assert self_denial["status"] == "SEPARATION_OF_DUTIES"

    ok = asyncio.run(
        verify_and_unfreeze_via_sentinel(
            first["freeze_id"],
            requester_origin="agent@edge",
            justification="rollback restored original bytes",
            edge_probe_fn=_clean_probe(sha),
        )
    )
    assert ok["status"] == "UNFROZEN_VERIFIED"

    second = swarm_store.freeze_workspace(
        key,
        "task-next",
        reason="unverified_rollback",
        pre_mutation_manifest={"src/a.txt": {"existed": True, "sha256": sha}},
    )
    cooldown = asyncio.run(
        verify_and_unfreeze_via_sentinel(
            second["freeze_id"],
            requester_origin="agent@edge",
            justification="rollback restored original bytes",
            edge_probe_fn=_clean_probe(sha),
        )
    )
    assert cooldown["status"] == "HITL_REQUIRED"
    assert cooldown["reason"] == "sentinel_cooldown_active"


def test_edge_stat_and_hash_rejects_symlink_mode(tmp_path):
    target = tmp_path / "linked.txt"
    target.write_bytes(b"abc")
    fake_stat = SimpleNamespace(st_mode=stat.S_IFLNK, st_file_attributes=0)
    with patch("botex.edge.runner.os.lstat", return_value=fake_stat):
        res = _stat_one_workspace_path(tmp_path, "linked.txt")
    assert res["exists"] is True
    assert res["is_regular"] is False
    assert res["reparse_or_link"] is True
    assert res["sha256"] is None


def test_edge_stat_and_hash_regular_file_sha256(tmp_path):
    (tmp_path / "plain.txt").write_bytes(b"abc")
    res = _stat_one_workspace_path(tmp_path, "plain.txt")
    assert res["exists"] is True
    assert res["is_regular"] is True
    assert res["reparse_or_link"] is False
    assert res["sha256"] == _sha(b"abc")
