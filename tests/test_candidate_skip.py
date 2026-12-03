# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""WS2/WS3-min: pre-flight candidate skips inside the fallback chain."""

import asyncio

from botex.core import engine, swarm_store


def _skip_result(task_id, model):
    return {
        "ok": False,
        "task_id": task_id,
        "status": "FAILED",
        "failure_kind": "candidate_skipped",
        "skip_reason": "budget",
        "skipped": True,
        "message": "Candidate skipped pre-flight (budget).",
        "files_touched": [],
        "files_read": [],
        "exec_ran": False,
        "steps": 0,
        "duration_s": 0.01,
        "cost_usd": 0.0,
    }


def _api_error_result(task_id, model):
    return {
        "ok": False,
        "task_id": task_id,
        "status": "API_ERROR",
        "failure_kind": "provider_error",
        "message": "upstream 500",
        "files_touched": [],
        "exec_ran": False,
        "steps": 1,
        "duration_s": 0.5,
        "cost_usd": 0.0,
    }


def _done_result(task_id, model):
    return {
        "ok": True,
        "task_id": task_id,
        "status": "DONE",
        "message": "done",
        "summary": "done",
        "files_touched": [],
        "exec_ran": False,
        "steps": 2,
        "duration_s": 1.0,
        "cost_usd": 0.0,
    }


def _run_with_fake_once(monkeypatch, tmp_path, handler):
    monkeypatch.setattr(swarm_store, "get_workspace_freeze", lambda key, db_path=None: None)
    monkeypatch.setattr(
        engine,
        "resolve_model_candidates",
        lambda model, profile, provider, **kw: ["m-a", "m-b"],
    )
    calls = []

    async def _fake_once(*args, **kwargs):
        model = kwargs.get("model") or (args[1] if len(args) > 1 else "")
        calls.append(model)
        return handler(model, kwargs.get("task_id") or "t-skip")

    monkeypatch.setattr(engine, "_run_botex_task_once", _fake_once)
    out = asyncio.run(
        engine.run_botex_task(
            "edit file",
            workspace_dir=str(tmp_path),
            provider="nvidia",
        )
    )
    return out, calls


def test_all_candidates_skipped_reports_terminal_kind(monkeypatch, tmp_path):
    out, calls = _run_with_fake_once(monkeypatch, tmp_path, lambda m, tid: _skip_result(tid, m))
    # Config may append provider fallbacks after the static pair.
    assert calls[:2] == ["m-a", "m-b"]
    assert len(calls) >= 2
    assert out["ok"] is False
    assert out["status"] == "FAILED"
    assert out["failure_kind"] == "all_candidates_skipped"
    assert out["skipped"] is True
    assert all(a.get("skipped") for a in out["attempts"])


def test_trailing_skip_restores_last_real_result(monkeypatch, tmp_path):
    def handler(model, tid):
        if model == "m-a":
            return _api_error_result(tid, model)
        return _skip_result(tid, model)

    out, calls = _run_with_fake_once(monkeypatch, tmp_path, handler)
    assert calls[:2] == ["m-a", "m-b"]
    assert out["failure_kind"] == "provider_error"
    assert out.get("skipped") is not True
    assert out["attempts"][-1]["skipped"] is True
    assert out["attempts"][0]["skipped"] is False


def test_leading_skip_still_reaches_real_candidate(monkeypatch, tmp_path):
    def handler(model, tid):
        if model == "m-a":
            return _skip_result(tid, model)
        return _done_result(tid, model)

    out, calls = _run_with_fake_once(monkeypatch, tmp_path, handler)
    assert calls[:2] == ["m-a", "m-b"]
    assert out["ok"] is True
    assert out["status"] == "DONE"
    # No real failure preceded the success — no fallback_from attribution.
    assert "fallback_from" not in out


def test_real_failure_then_skip_keeps_real_failure(monkeypatch, tmp_path):
    def handler(model, tid):
        if model == "m-a":
            return _api_error_result(tid, model)
        return _skip_result(tid, model)

    out, _ = _run_with_fake_once(monkeypatch, tmp_path, handler)
    assert out["ok"] is False
    assert out["failure_kind"] == "provider_error"
    assert out["status"] == "API_ERROR"
