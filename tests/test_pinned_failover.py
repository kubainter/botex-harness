# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""WS1: pinned-model failover to same-provider, cost-class siblings."""

import asyncio
import json

from botex.core import engine, swarm_store
from botex.server import config as srv_config

PROVIDER = "openrouter-free"
PINNED = "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"


def _result(task_id, model, **over):
    base = {
        "ok": False,
        "task_id": task_id,
        "status": "API_ERROR",
        "failure_kind": "provider_error",
        "message": "upstream",
        "files_touched": [],
        "exec_ran": False,
        "steps": 1,
        "duration_s": 0.1,
        "cost_usd": 0.0,
    }
    base.update(over)
    return base


def _patch_catalog_class(monkeypatch, classes):
    """classes: callable(provider, model) -> 'free'|'paid'|None or dict lookup."""
    if isinstance(classes, dict):
        table = {k.lower(): v for k, v in classes.items()}

        def _fake(provider, model):
            return table.get(str(model).strip().lower())

    else:
        _fake = classes
    monkeypatch.setattr(srv_config, "_catalog_cost_class", _fake)


def test_siblings_free_pinned_only_free(monkeypatch):
    _patch_catalog_class(
        monkeypatch,
        lambda p, m: "free",
    )
    out = srv_config.resolve_pinned_fallback_candidates(PROVIDER, "default", PINNED)
    assert out == [
        "nvidia/nemotron-3.5-lightning:free",
        "nvidia/nemotron-3.5-super-vl:free",
        "openrouter/free",
    ]


def test_siblings_free_pinned_excludes_paid(monkeypatch):
    def _cls(provider, model):
        m = str(model).lower()
        if "nano-omni" in m or "lightning" in m:
            return "free"
        return "paid"

    _patch_catalog_class(monkeypatch, _cls)
    out = srv_config.resolve_pinned_fallback_candidates(PROVIDER, "default", PINNED)
    assert out == ["nvidia/nemotron-3.5-lightning:free"]


def test_siblings_paid_pinned_allows_free_and_paid(monkeypatch):
    def _cls(provider, model):
        m = str(model).lower()
        if "nano-omni" in m:
            return "paid"
        if "super-vl" in m:
            return None  # unknown -> fail closed
        return "free"

    _patch_catalog_class(monkeypatch, _cls)
    out = srv_config.resolve_pinned_fallback_candidates(PROVIDER, "default", PINNED)
    assert out == ["nvidia/nemotron-3.5-lightning:free", "openrouter/free"]


def test_siblings_unknown_pinned_class_fails_closed(monkeypatch):
    _patch_catalog_class(monkeypatch, lambda p, m: None)
    assert srv_config.resolve_pinned_fallback_candidates(PROVIDER, "default", PINNED) == []


def test_siblings_gate_off_returns_empty(monkeypatch):
    _patch_catalog_class(monkeypatch, lambda p, m: "free")
    monkeypatch.setattr(srv_config, "pinned_failover_mode", lambda: "off")
    assert srv_config.resolve_pinned_fallback_candidates(PROVIDER, "default", PINNED) == []


def test_catalog_cost_class_reads_provider_scoped_cache(monkeypatch, tmp_path):
    cache = {
        "catalogs": {
            "https://openrouter.ai/api/v1": {
                "catalog": {
                    "vendor/free-model:free": {"input": 0, "output": 0},
                    "vendor/paid-model": {"input": 1.5, "output": 3.0},
                }
            }
        }
    }
    cache_file = tmp_path / "pricing.json"
    cache_file.write_text(json.dumps(cache), encoding="utf-8")
    monkeypatch.setattr(srv_config, "catalog_cache_file", lambda: cache_file)
    assert srv_config._catalog_cost_class("openrouter-free", "vendor/free-model:free") == "free"
    assert srv_config._catalog_cost_class("openrouter-free", "vendor/paid-model") == "paid"
    assert srv_config._catalog_cost_class("openrouter-free", "vendor/missing") is None
    # A provider with no catalog entry fails closed.
    assert srv_config._catalog_cost_class("groq", "vendor/free-model:free") is None


def _run_pinned(monkeypatch, tmp_path, handler):
    monkeypatch.setattr(swarm_store, "get_workspace_freeze", lambda key, db_path=None: None)
    _patch_catalog_class(monkeypatch, lambda p, m: "free")
    calls = []

    async def _fake_once(*args, **kwargs):
        model = kwargs.get("model") or (args[1] if len(args) > 1 else "")
        calls.append(model)
        return handler(model, kwargs.get("task_id") or "t-pin")

    monkeypatch.setattr(engine, "_run_botex_task_once", _fake_once)
    out = asyncio.run(
        engine.run_botex_task(
            "review the module",
            model=PINNED,
            provider=PROVIDER,
            workspace_dir=str(tmp_path),
        )
    )
    return out, calls


def test_pinned_provider_denied_fails_over_to_sibling(monkeypatch, tmp_path):
    def handler(model, tid):
        if "nano-omni" in model:
            return _result(tid, model, failure_kind="provider_policy_denied", status="API_ERROR")
        return _result(tid, model, ok=True, status="DONE", message="done", summary="done")

    out, calls = _run_pinned(monkeypatch, tmp_path, handler)
    assert calls == [PINNED, "nvidia/nemotron-3.5-lightning:free"]
    assert out["ok"] is True
    assert out["attempts"][1].get("pinned_fallback") is True
    assert out["attempts"][1].get("candidate_source") == "pinned_fallback"


def test_pinned_quality_failure_never_fails_over(monkeypatch, tmp_path):
    def handler(model, tid):
        return _result(tid, model, failure_kind="turns_exhausted", status="MAX_TURNS_REACHED")

    out, calls = _run_pinned(monkeypatch, tmp_path, handler)
    assert calls == [PINNED]
    assert out["ok"] is False


def test_pinned_unverified_write_never_fails_over(monkeypatch, tmp_path):
    def handler(model, tid):
        return _result(
            tid,
            model,
            failure_kind="provider_policy_denied",
            status="API_ERROR",
            files_touched=["dirty.py"],
            rollback_verified=False,
            unconfirmed_files=["dirty.py"],
        )

    out, calls = _run_pinned(monkeypatch, tmp_path, handler)
    assert calls == [PINNED]
    assert out["ok"] is False
    assert out["failure_kind"] == "rollback_unverified"


def test_pinned_gate_off_single_candidate(monkeypatch, tmp_path):
    monkeypatch.setattr(swarm_store, "get_workspace_freeze", lambda key, db_path=None: None)
    monkeypatch.setattr(srv_config, "pinned_failover_mode", lambda: "off")
    calls = []

    async def _fake_once(*args, **kwargs):
        model = kwargs.get("model") or ""
        calls.append(model)
        return _result("t", model, failure_kind="provider_unavailable")

    monkeypatch.setattr(engine, "_run_botex_task_once", _fake_once)
    out = asyncio.run(
        engine.run_botex_task(
            "review the module",
            model=PINNED,
            provider=PROVIDER,
            workspace_dir=str(tmp_path),
        )
    )
    assert calls == [PINNED]
    assert out["ok"] is False
