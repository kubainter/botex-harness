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
    _fake_snapshot_manager(monkeypatch, verify_rollback=True)
    calls = []
    monkeypatch.setattr(
        swarm_store,
        "freeze_workspace",
        lambda key, task_id, **kw: calls.append((key, task_id, kw)) or {"freeze_id": "f1"},
    )
    monkeypatch.setattr(
        "botex.ops.curator.telegram.send_telegram_notification",
        lambda *a, **kw: {"ok": True},
        raising=False,
    )
    ws = str(tmp_path)
    result = engine._rollback_attempt("task-1", ["a.txt"], ws)
    assert result is False
    assert len(calls) == 1
    key, task_id, kw = calls[0]
    assert key == os.path.realpath(os.path.abspath(ws))
    assert task_id == "task-1"
    assert kw["reason"] == "unverified_rollback"


def test_verified_rollback_does_not_freeze(monkeypatch, tmp_path):
    _fake_snapshot_manager(monkeypatch, verify_rollback=False)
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
    }
    monkeypatch.setattr(swarm_store, "get_workspace_freeze", lambda key, db_path=None: freeze)
    out = asyncio.run(engine.run_botex_task("do thing", workspace_dir=str(tmp_path)))
    assert out["ok"] is False
    assert out["status"] == "WORKSPACE_FROZEN"
    assert out["exec_ran"] is False
    assert out["cost_usd"] == 0.0


def test_active_workspace_freeze_fail_open(monkeypatch):
    def _boom(key, db_path=None):
        raise RuntimeError("db gone")

    monkeypatch.setattr(swarm_store, "get_workspace_freeze", _boom)
    assert engine._active_workspace_freeze(str(Path.cwd())) is None
