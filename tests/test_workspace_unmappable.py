# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Fail-fast on unmappable workspaces (advisor plan 001, WS6).

An explicitly requested ``workspace_dir`` this host cannot map is rejected at
submission with a structured ``workspace_unmappable`` error, before any
provider call. Empty input stays valid (default workspace) and Edge
references keep their distinct ``edge_offline`` error.
"""

from __future__ import annotations

import asyncio
import os
import re

import pytest
from fastapi.testclient import TestClient

import botex.core.engine as engine
import server as botex_server
from botex.server import server_cloud
from botex.server import config as server_config
from botex.server.server_cloud import app

WINDOWS_PATH_VARIANTS = [
    r"G:\unmapped\ws",  # drive, backslash
    "G:/unmapped/ws",  # drive, forward slash
    r"\\host\share\ws",  # UNC, backslash
    "//host/share/ws",  # UNC, forward slash
]

_OPAQUE_EDGE_ID = re.compile(r"^ws_[0-9a-f]{8,12}$")


@pytest.fixture
def posix_host(monkeypatch):
    """Present the host as POSIX so Windows paths count as cross-host."""
    monkeypatch.setattr("botex.server.config.os.name", "posix")


@pytest.fixture
def client(monkeypatch):
    """Unauthenticated TestClient (Zero Friction Local mode)."""
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN_HASH", raising=False)
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def _block_lifespan_project_migration(monkeypatch):
    """Stub the warmup backfill so TestClient lifespan never migrates the real vault."""
    monkeypatch.setattr(
        "botex.ops.migrate_projects.ensure_projects_migrated",
        lambda *args, **kwargs: {"ok": True, "roots": [], "total_updated": 0},
    )


def _edge_ref_only(reference):
    """Edge recognition by syntax only, so no token store is touched under a faked host."""
    raw = str(reference or "").strip()
    return (
        raw.startswith("edge://")
        or (raw.startswith("edge:") and raw.count(":") >= 2)
        or bool(_OPAQUE_EDGE_ID.fullmatch(raw))
    )


def _forbidden_engine(calls):
    async def forbidden(**kwargs):
        calls.append(kwargs)
        raise AssertionError("engine must not run for an unmappable workspace")

    return forbidden


# ---------------------------------------------------------------------------
# Classifier
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("variant", WINDOWS_PATH_VARIANTS)
def test_windows_path_variants_are_foreign_on_posix_host(posix_host, variant):
    assert server_config.is_cross_host_windows_path(variant) is True
    assert server_config.workspace_unmappable_reason(variant) == "foreign_os_path"


def test_default_and_existing_workspaces_stay_admissible(tmp_path):
    assert server_config.workspace_unmappable_reason("") is None
    assert server_config.workspace_unmappable_reason(None) is None
    assert server_config.workspace_unmappable_reason(".") is None
    assert server_config.workspace_unmappable_reason(str(tmp_path)) is None


def test_missing_local_directory_is_unmappable(tmp_path):
    missing = tmp_path / "missing_ws"
    assert server_config.workspace_unmappable_reason(str(missing)) == "not_found"


def test_plain_file_is_not_a_mappable_workspace(tmp_path):
    plain = tmp_path / "notes.txt"
    plain.write_text("x", encoding="utf-8")
    assert server_config.workspace_unmappable_reason(str(plain)) == "not_a_directory"


@pytest.mark.skipif(os.name != "nt", reason="POSIX path syntax is only foreign on Windows")
def test_posix_absolute_path_is_foreign_on_windows_host():
    assert server_config.workspace_unmappable_reason("/opt/__botex_no_such_root__/ws") == (
        "foreign_os_path"
    )


@pytest.mark.parametrize("reference", ["edge://dev/ws", "edge:dev:ws", "ws_1234abcd"])
def test_edge_references_are_never_reported_unmappable(posix_host, reference):
    assert server_config.workspace_unmappable_reason(reference) is None


def test_workspace_unmappable_result_is_structured():
    res = server_config.workspace_unmappable_result(r"G:\unmapped\ws", "foreign_os_path")
    assert res["ok"] is False
    assert res["status"] == "WORKSPACE_UNMAPPABLE"
    assert res["failure_kind"] == "workspace_unmappable"
    assert res["error_code"] == "workspace_unmappable"
    assert res["reason"] == "foreign_os_path"
    assert "edge://<device_id>/<workspace_id>" in res["message"]


# ---------------------------------------------------------------------------
# Engine entry (last line of defense for CLI and every other caller)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("variant", WINDOWS_PATH_VARIANTS)
def test_engine_rejects_foreign_workspace_before_provider_call(posix_host, monkeypatch, variant):
    def forbidden_client(**kwargs):
        raise AssertionError("no provider client may be built for an unmappable workspace")

    monkeypatch.setattr(engine, "AsyncOpenAI", forbidden_client)

    res = asyncio.run(
        engine.run_botex_task(task="t", workspace_dir=variant, provider="openrouter", api_key="x")
    )

    assert res["status"] == "WORKSPACE_UNMAPPABLE"
    assert res["failure_kind"] == "workspace_unmappable"
    assert res["reason"] == "foreign_os_path"
    assert res["attempts"] == []
    assert res["cost_usd"] == 0.0


def test_engine_rejects_missing_workspace_before_provider_call(monkeypatch, tmp_path):
    def forbidden_client(**kwargs):
        raise AssertionError("no provider client may be built for an unmappable workspace")

    monkeypatch.setattr(engine, "AsyncOpenAI", forbidden_client)

    res = asyncio.run(
        engine.run_botex_task(
            task="t", workspace_dir=str(tmp_path / "missing_ws"), provider="openrouter", api_key="x"
        )
    )

    assert res["status"] == "WORKSPACE_UNMAPPABLE"
    assert res["reason"] == "not_found"


# ---------------------------------------------------------------------------
# MCP tools: run_subagent / start_task
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("variant", WINDOWS_PATH_VARIANTS)
def test_run_subagent_rejects_unmappable_workspace_without_running_engine(
    posix_host, monkeypatch, variant
):
    monkeypatch.setattr(botex_server, "resolve_edge_executor", lambda wid: None)
    monkeypatch.setattr(botex_server, "is_edge_workspace_reference", _edge_ref_only)
    calls: list = []
    monkeypatch.setattr(botex_server, "run_botex_task", _forbidden_engine(calls))

    result = asyncio.run(
        botex_server.run_subagent(task="t", workspace_dir=variant, provider="openrouter")
    )

    payload = result.structured_content
    assert payload["status"] == "WORKSPACE_UNMAPPABLE"
    assert payload["failure_kind"] == "workspace_unmappable"
    assert payload["error_code"] == "workspace_unmappable"
    assert payload["execution_host"] == {"type": "unexecuted", "reason": "workspace_unmappable"}
    assert calls == []


def test_start_task_rejects_unmappable_workspace_without_queueing(posix_host, monkeypatch):
    monkeypatch.setattr(botex_server, "resolve_edge_executor", lambda wid: None)
    monkeypatch.setattr(botex_server, "is_edge_workspace_reference", _edge_ref_only)
    monkeypatch.setattr(botex_server, "run_botex_task", _forbidden_engine([]))
    persisted: list = []

    async def fake_persist(task_id, entry):
        persisted.append(task_id)

    monkeypatch.setattr(botex_server, "_persist_task_entry", fake_persist)
    before = set(botex_server._TASKS)

    res = asyncio.run(
        botex_server.start_task(task="t", workspace_dir=r"G:\unmapped\ws", provider="openrouter")
    )

    assert res["status"] == "WORKSPACE_UNMAPPABLE"
    assert res["error_code"] == "workspace_unmappable"
    assert res["task_id"] not in botex_server._TASKS
    assert set(botex_server._TASKS) == before
    assert persisted == []


@pytest.mark.parametrize("workspace", ["", None])
def test_empty_workspace_still_reaches_the_engine(monkeypatch, workspace):
    async def fake_engine(**kwargs):
        return {
            "ok": True,
            "status": "DONE",
            "summary": "done",
            "files_touched": [],
            "task_id": "t1",
        }

    monkeypatch.setattr(botex_server, "run_botex_task", fake_engine)

    result = asyncio.run(
        botex_server.run_subagent(task="t", workspace_dir=workspace, provider="openrouter")
    )

    assert result.structured_content["status"] == "DONE"


@pytest.mark.parametrize("reference", ["edge://dev-missing/ws_1234abcd", "ws_1234abcd"])
def test_offline_edge_reference_is_edge_offline_not_unmappable(posix_host, monkeypatch, reference):
    monkeypatch.setattr(botex_server, "resolve_edge_executor", lambda wid: None)
    monkeypatch.setattr(botex_server, "is_edge_workspace_reference", _edge_ref_only)
    monkeypatch.setattr(botex_server, "run_botex_task", _forbidden_engine([]))

    result = asyncio.run(
        botex_server.run_subagent(task="t", workspace_dir=reference, provider="openrouter")
    )
    queued = asyncio.run(
        botex_server.start_task(task="t", workspace_dir=reference, provider="openrouter")
    )

    payload = result.structured_content
    assert payload["status"] == "EDGE_SESSION_UNAVAILABLE"
    assert payload["error_code"] == "edge_offline"
    assert payload["failure_kind"] != "workspace_unmappable"
    assert queued["status"] == "EDGE_SESSION_UNAVAILABLE"
    assert queued["error_code"] == "edge_offline"
    assert queued["task_id"] not in botex_server._TASKS


def test_live_custom_edge_workspace_is_a_valid_mapping(monkeypatch):
    """A non-opaque edge id with a live session is neither local nor unmappable."""
    sentinel = type("Exec", (), {"_session": None})()

    async def fake_engine(**kwargs):
        return {
            "ok": True,
            "status": "DONE",
            "summary": "done",
            "files_touched": [],
            "task_id": "t1",
        }

    monkeypatch.setattr(botex_server, "resolve_edge_executor", lambda wid: sentinel)
    monkeypatch.setattr(botex_server, "run_botex_task", fake_engine)

    result = asyncio.run(
        botex_server.run_subagent(task="t", workspace_dir="edge-ws-9", provider="openrouter")
    )

    assert result.structured_content["status"] == "DONE"


def test_engine_skips_mapping_check_when_executor_is_supplied(monkeypatch):
    def forbidden_check(value):
        raise AssertionError("local mappability must not be evaluated for delegated execution")

    monkeypatch.setattr(engine, "workspace_unmappable_reason", forbidden_check)

    res = asyncio.run(
        engine.run_botex_task(
            task="t", workspace_dir="edge-ws-9", provider="__nope__", tool_executor=object()
        )
    )

    assert res["status"] != "WORKSPACE_UNMAPPABLE"


# ---------------------------------------------------------------------------
# Cloud REST: POST /api/tasks and its background worker
# ---------------------------------------------------------------------------


def test_create_task_rejects_unmappable_workspace(client, tmp_path):
    before = set(server_cloud._TASKS)

    resp = client.post(
        "/api/tasks",
        json={
            "task": "t",
            "mode": "readonly",
            "provider": "openrouter",
            "workspace_dir": str(tmp_path / "missing_ws"),
        },
    )

    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert detail["status"] == "WORKSPACE_UNMAPPABLE"
    assert detail["error_code"] == "workspace_unmappable"
    assert set(server_cloud._TASKS) == before


@pytest.mark.parametrize("variant", WINDOWS_PATH_VARIANTS)
def test_create_task_rejects_windows_path_on_posix_host(client, posix_host, monkeypatch, variant):
    monkeypatch.setattr(server_cloud, "is_edge_workspace_reference", _edge_ref_only)
    before = set(server_cloud._TASKS)

    resp = client.post(
        "/api/tasks",
        json={"task": "t", "mode": "readonly", "provider": "openrouter", "workspace_dir": variant},
    )

    assert resp.status_code == 400
    assert resp.json()["detail"]["reason"] == "foreign_os_path"
    assert set(server_cloud._TASKS) == before


def test_create_task_reports_edge_offline_for_offline_edge_reference(client):
    server_cloud._EDGE_SESSIONS.pop("host_missing:ws_1234abcd", None)
    before = set(server_cloud._TASKS)

    resp = client.post(
        "/api/tasks",
        json={
            "task": "t",
            "mode": "readonly",
            "provider": "openrouter",
            "workspace_dir": "edge://host_missing/ws_1234abcd",
        },
    )

    assert resp.status_code == 503
    detail = resp.json()["detail"]
    assert detail["status"] == "EDGE_SESSION_UNAVAILABLE"
    assert detail["error_code"] == "edge_offline"
    assert detail.get("failure_kind") != "workspace_unmappable"
    assert set(server_cloud._TASKS) == before


def test_run_task_worker_rejects_unmappable_workspace_without_running_engine(monkeypatch, tmp_path):
    task_id = "unmapped01"
    req = server_cloud.TaskCreateRequest(
        task="t",
        mode="readonly",
        provider="openrouter",
        workspace_dir=str(tmp_path / "missing_ws"),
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
    monkeypatch.setattr(server_cloud, "run_botex_task", _forbidden_engine([]))

    try:
        asyncio.run(server_cloud._run_task_worker(task_id, req))
        entry = server_cloud._TASKS[task_id]
        assert entry["status"] == "FAILED"
        assert entry["result_data"]["status"] == "WORKSPACE_UNMAPPABLE"
        assert entry["result_data"]["failure_kind"] == "workspace_unmappable"
        assert entry["result_data"]["execution_host"] == {
            "type": "unexecuted",
            "reason": "workspace_unmappable",
        }
    finally:
        server_cloud._TASKS.pop(task_id, None)
