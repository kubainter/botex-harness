"""WS4: durable workspace freeze on unverified rollback + submission gate."""

import asyncio
import os
from pathlib import Path

from botex.core import engine, swarm_store


def _fake_snapshot_manager(monkeypatch, verify_rollback):
    class _SM:
        @staticmethod
        def mutated_paths(task_id):
            return ["mutated.txt"]

        @staticmethod
        def rollback_task(task_id):
            return None

        @staticmethod
        def verify_rollback(task_id, expect_entries=True):
            return verify_rollback

    monkeypatch.setattr(engine, "snapshot_manager", _SM)


def test_unverified_rollback_freezes_workspace(monkeypatch, tmp_path):
    _fake_snapshot_manager(monkeypatch, verify_rollback=["mutated.txt", "extra.py"])
    calls = []
    monkeypatch.setattr(swarm_store, "get_workspace_freeze", lambda key, db_path=None: None)
    monkeypatch.setattr(
        swarm_store,
        "freeze_workspace",
        lambda key, task_id, **kw: (
            calls.append((key, task_id, kw)) or {"freeze_id": "f1", "created": True}
        ),
    )
    tg_calls = []
    monkeypatch.setattr(
        "botex.ops.curator.telegram.send_telegram_notification",
        lambda msg, *a, **kw: tg_calls.append(msg) or {"ok": True},
        raising=False,
    )
    ws = str(tmp_path)
    unconfirmed_out = []
    result = engine._rollback_attempt("task-1", ["a.txt"], ws, unconfirmed_out=unconfirmed_out)
    assert result is False
    assert unconfirmed_out == ["mutated.txt", "extra.py"]
    assert len(calls) == 1
    key, task_id, kw = calls[0]
    assert key == os.path.realpath(os.path.abspath(ws))
    assert task_id == "task-1"
    assert kw["reason"] == "unverified_rollback"
    assert kw["unconfirmed"] == ["mutated.txt", "extra.py"]
    assert len(tg_calls) == 1


def test_unverified_rollback_edge_key_and_telegram_dedup(monkeypatch, tmp_path):
    _fake_snapshot_manager(monkeypatch, verify_rollback=["dirty.py"])
    db_path = tmp_path / "swarm.db"
    orig_freeze = swarm_store.freeze_workspace
    orig_get = swarm_store.get_workspace_freeze
    monkeypatch.setattr(
        swarm_store,
        "freeze_workspace",
        lambda key, task_id, **kw: orig_freeze(key, task_id, db_path=db_path, **kw),
    )
    monkeypatch.setattr(
        swarm_store,
        "get_workspace_freeze",
        lambda key, db_path=None: orig_get(key, db_path=tmp_path / "swarm.db"),
    )
    tg_calls = []
    monkeypatch.setattr(
        "botex.ops.curator.telegram.send_telegram_notification",
        lambda msg, *a, **kw: tg_calls.append(msg) or {"ok": True},
        raising=False,
    )

    class _EdgeSess:
        device_id = "dev-win"
        workspace_id = "my-proj"

    class _EdgeExec:
        _session = _EdgeSess()

    edge_exec = _EdgeExec()
    assert (
        engine._rollback_attempt("task-e1", ["dirty.py"], "/opt/botex", tool_executor=edge_exec)
        is False
    )
    assert (
        engine._rollback_attempt("task-e2", ["dirty.py"], "/opt/botex", tool_executor=edge_exec)
        is False
    )
    rec = orig_get("edge:dev-win/my-proj", db_path=db_path)
    assert rec is not None
    assert rec["task_id"] == "task-e1"
    assert rec["unconfirmed_files"] == ["dirty.py"]
    assert orig_get(os.path.realpath(os.path.abspath("/opt/botex")), db_path=db_path) is None
    assert len(tg_calls) == 1


def test_verified_rollback_does_not_freeze(monkeypatch, tmp_path):
    _fake_snapshot_manager(monkeypatch, verify_rollback=[])
    calls = []
    monkeypatch.setattr(swarm_store, "freeze_workspace", lambda *a, **kw: calls.append(a))
    result = engine._rollback_attempt("task-2", ["a.txt"], str(tmp_path))
    assert result is True
    assert calls == []


def test_no_mutations_skips_freeze(monkeypatch):
    class _SM:
        @staticmethod
        def mutated_paths(task_id):
            return []

    monkeypatch.setattr(engine, "snapshot_manager", _SM)
    calls = []
    monkeypatch.setattr(swarm_store, "freeze_workspace", lambda *a, **kw: calls.append(a))
    assert engine._rollback_attempt("task-3", [], "") is None
    assert calls == []


def test_submission_gate_rejects_frozen_workspace(monkeypatch, tmp_path):
    freeze = {
        "freeze_id": "f9",
        "workspace_key": os.path.realpath(os.path.abspath(str(tmp_path))),
        "reason": "unverified_rollback",
        "unconfirmed_files": ["dirty.py"],
    }
    monkeypatch.setattr(swarm_store, "get_workspace_freeze", lambda key, db_path=None: freeze)
    out = asyncio.run(engine.run_botex_task("do thing", workspace_dir=str(tmp_path)))
    assert out["ok"] is False
    assert out["status"] == "WORKSPACE_FROZEN"
    assert out["failure_kind"] == "workspace_frozen"
    assert out["error_code"] == "workspace_frozen"
    assert out["freeze_id"] == "f9"
    assert out["unconfirmed_files"] == ["dirty.py"]
    assert "f9" in out["message"]
    assert out["exec_ran"] is False
    assert out["cost_usd"] == 0.0


def test_run_botex_task_hard_stops_on_unverified_rollback(monkeypatch, tmp_path):
    monkeypatch.setattr(swarm_store, "get_workspace_freeze", lambda key, db_path=None: None)
    once_calls = []

    async def _fake_once(*args, **kwargs):
        once_calls.append(kwargs.get("model") or (args[1] if len(args) > 1 else ""))
        return {
            "ok": False,
            "task_id": "t-unv",
            "status": "API_ERROR",
            "failure_kind": "provider_error",
            "message": "upstream 500",
            "files_touched": ["dirty.py"],
            "exec_ran": False,
            "steps": 1,
            "cost_usd": 0.0,
            "rollback_verified": False,
            "unconfirmed_files": ["dirty.py"],
        }

    monkeypatch.setattr(engine, "_run_botex_task_once", _fake_once)
    out = asyncio.run(
        engine.run_botex_task(
            "edit file",
            model="model-a",
            fallback_models=["model-b"],
            provider="nvidia",
            workspace_dir=str(tmp_path),
        )
    )
    assert len(once_calls) == 1
    assert out["ok"] is False
    assert out["status"] == "INCOMPLETE"
    assert out["failure_kind"] == "rollback_unverified"
    assert out["unconfirmed_files"] == ["dirty.py"]


def test_cloud_post_tasks_rejects_frozen_workspace(monkeypatch, tmp_path):
    import pytest
    from fastapi import HTTPException
    from starlette.requests import Request

    from botex.server import server_cloud

    freeze = {
        "freeze_id": "f423",
        "workspace_key": os.path.realpath(os.path.abspath(str(tmp_path))),
        "reason": "unverified_rollback",
        "unconfirmed_files": ["a.py"],
    }
    monkeypatch.setattr(
        server_cloud, "_active_workspace_freeze", lambda ws, tool_executor=None: freeze
    )
    monkeypatch.setattr(
        server_cloud,
        "resolve_provider",
        lambda prov: (prov, {"api_base": "https://example.invalid"}),
    )
    tasks_before = len(server_cloud._TASKS)
    req = server_cloud.TaskCreateRequest(
        task="noop",
        provider="nvidia",
        workspace_dir=str(tmp_path),
    )
    scope = {"type": "http", "method": "POST", "path": "/api/tasks", "headers": []}
    http_req = Request(scope)
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(server_cloud.create_task(req, http_req, idempotency_key=None))
    exc = exc_info.value
    assert exc.status_code == 423
    assert exc.detail["ok"] is False
    assert exc.detail["status"] == "WORKSPACE_FROZEN"
    assert exc.detail["failure_kind"] == "workspace_frozen"
    assert exc.detail["error_code"] == "workspace_frozen"
    assert exc.detail["freeze_id"] == "f423"
    assert exc.detail["unconfirmed_files"] == ["a.py"]
    assert "f423" in exc.detail["message"]
    assert len(server_cloud._TASKS) == tasks_before


def test_active_workspace_freeze_fail_open(monkeypatch):
    def _boom(key, db_path=None):
        raise RuntimeError("db gone")

    monkeypatch.setattr(swarm_store, "get_workspace_freeze", _boom)
    assert engine._active_workspace_freeze(str(Path.cwd())) is None
