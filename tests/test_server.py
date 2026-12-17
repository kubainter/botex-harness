# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""MCP ingress capability-preflight tests."""

import asyncio
from types import SimpleNamespace

import pytest

import botex.core.capability_preflight as capability_preflight
import server


@pytest.fixture
def clean_task_entries():
    before = set(server._TASKS)
    yield
    for task_id in set(server._TASKS) - before:
        entry = server._TASKS.pop(task_id, None)
        task = (entry or {}).get("async_task")
        if task is not None and not task.done():
            task.cancel()


def _engine_spy(monkeypatch):
    calls = []

    async def fake_run_botex_task(**kwargs):
        calls.append(kwargs)
        return {
            "ok": True,
            "status": "DONE",
            "summary": "done",
            "files_touched": [],
            "steps": 0,
            "attempts": [],
            "duration_s": 0.0,
            "cost_usd": 0.0,
        }

    monkeypatch.setattr(server, "run_botex_task", fake_run_botex_task)
    monkeypatch.setattr(server, "save_task_persistent", lambda *args, **kwargs: None)
    return calls


def _enable_exec_preflight(monkeypatch):
    base = capability_preflight.load_config()

    def cfg_loader(reload=False):
        return {
            **base,
            "exec": {**base.get("exec", {}), "enabled": True},
        }

    monkeypatch.setattr(capability_preflight, "load_config", cfg_loader)


def _edge_executor(capabilities):
    return SimpleNamespace(
        _session=SimpleNamespace(
            device_id="edge-dev",
            workspace_id="edge-ws",
            capabilities=capabilities,
        )
    )


def test_start_task_verify_preflight_negative_end_to_end(monkeypatch, tmp_path, clean_task_entries):
    calls = _engine_spy(monkeypatch)
    before = set(server._TASKS)

    res = asyncio.run(
        server.start_task(
            task="verify impossible work",
            workspace_dir=str(tmp_path),
            provider="openrouter",
            mode="readonly",
            verify_command="pytest -q",
        )
    )

    assert res["status"] == "CONFIG_ERROR"
    assert res["failure_kind"] == "capability_missing"
    assert res["error_code"] == "capability_missing"
    assert res["queued"] is False
    assert res["preflight"] == "ingress"
    assert res["task_id"] == ""
    assert res["cost_usd"] == 0.0
    assert res["prompt_tokens"] == 0
    assert res["completion_tokens"] == 0
    assert set(server._TASKS) == before
    assert not calls


def test_run_subagent_requires_exec_preflight_negative_end_to_end(
    monkeypatch, tmp_path, clean_task_entries
):
    calls = _engine_spy(monkeypatch)

    result = asyncio.run(
        server.run_subagent(
            task="requires command execution",
            workspace_dir=str(tmp_path),
            provider="openrouter",
            mode="readonly",
            requires_exec=True,
        )
    )
    res = result.structured_content

    assert res["status"] == "CONFIG_ERROR"
    assert res["failure_kind"] == "capability_missing"
    assert res["error_code"] == "capability_missing"
    assert res["missing_capabilities"] == ["exec"]
    assert res["cost_usd"] == 0.0
    assert res["prompt_tokens"] == 0
    assert res["completion_tokens"] == 0
    assert not calls


def test_mcp_edge_requires_exec_rejected_before_queue(monkeypatch, tmp_path, clean_task_entries):
    calls = _engine_spy(monkeypatch)
    _enable_exec_preflight(monkeypatch)
    edge_exec = _edge_executor({"allow_exec": False, "allowed_tools": []})
    monkeypatch.setattr(server, "resolve_edge_executor", lambda workspace: edge_exec)
    before = set(server._TASKS)

    res = asyncio.run(
        server.start_task(
            task="edge exec work",
            workspace_dir="edge://edge-dev/edge-ws",
            provider="openrouter",
            mode="full",
            requires_exec=True,
        )
    )

    assert res["status"] == "CONFIG_ERROR"
    assert res["error_code"] == "capability_missing"
    assert res["missing_capabilities"] == ["exec"]
    assert res["queued"] is False
    assert set(server._TASKS) == before
    assert not calls


def test_mcp_edge_verify_command_fails_closed(monkeypatch, tmp_path, clean_task_entries):
    calls = _engine_spy(monkeypatch)
    _enable_exec_preflight(monkeypatch)
    edge_exec = _edge_executor({"allow_exec": True, "allowed_tools": ["run_command"]})
    monkeypatch.setattr(server, "resolve_edge_executor", lambda workspace: edge_exec)

    result = asyncio.run(
        server.run_subagent(
            task="edge verification work",
            workspace_dir="edge://edge-dev/edge-ws",
            provider="openrouter",
            mode="full",
            verify_command="pytest -q",
        )
    )
    res = result.structured_content

    assert res["status"] == "CONFIG_ERROR"
    assert res["error_code"] == "edge_verify_unsupported"
    assert res["cost_usd"] == 0.0
    assert res["prompt_tokens"] == 0
    assert res["completion_tokens"] == 0
    assert not calls


def test_mcp_readonly_without_hard_requirements_passes_preflight(
    monkeypatch, tmp_path, clean_task_entries
):
    calls = _engine_spy(monkeypatch)

    async def exercise():
        queued = await server.start_task(
            task="readonly analysis",
            workspace_dir=str(tmp_path),
            provider="openrouter",
            mode="readonly",
        )
        assert queued["status"] == "QUEUED"
        task_id = queued["task_id"]
        await server._TASKS[task_id]["async_task"]
        assert server._TASKS[task_id]["status"] == "DONE"

        sync_result = await server.run_subagent(
            task="readonly analysis",
            workspace_dir=str(tmp_path),
            provider="openrouter",
            mode="readonly",
        )
        assert sync_result.structured_content["status"] == "DONE"

    asyncio.run(exercise())
    assert len(calls) == 2
    assert all(call["requires_exec"] is False for call in calls)
