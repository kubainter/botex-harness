"""Tests for botex.providers.attribution normalization, chains, and safety."""

from __future__ import annotations

import ast
import copy
from pathlib import Path

from botex.providers.attribution import (
    SCHEMA_VERSION,
    normalize_record,
    normalize_records,
    reconstruct_fallback_chains,
    summarize_attribution,
)


def test_normalize_record_missing_and_malformed_fields():
    assert normalize_record(None)["schema_version"] == SCHEMA_VERSION
    assert normalize_record("bad")["quota_state"] == "unknown"  # type: ignore[arg-type]
    assert normalize_record({})["error_class"] == "unknown"

    row = normalize_record(
        {
            "prompt_tokens": "not-an-int",
            "completion_tokens": True,
            "duration_s": float("nan"),
            "cost_usd": "oops",
            "chain_attempt_index": False,
        }
    )
    assert row["prompt_tokens"] == 0
    assert row["completion_tokens"] == 0
    assert row["total_tokens"] == 0
    assert row["duration_s"] == 0.0
    assert row["estimated_cost_usd"] == 0.0
    assert row["chain_attempt_index"] is None
    assert row["provider"] == "unknown"
    assert row["cost_source"] == "offline"


def test_normalize_record_does_not_mutate_input():
    raw = {
        "task_id": "t1",
        "provider": "alpha",
        "model": "alpha/req",
        "actual_model": "alpha/act",
        "status": "DONE",
        "prompt_tokens": 120,
        "completion_tokens": 30,
        "cost_usd": 0.01,
        "cost_source": "api_inline",
        "duration_s": 1.25,
        "chain_id": "c1",
        "chain_attempt_index": 0,
    }
    snapshot = copy.deepcopy(raw)
    out = normalize_record(raw)
    assert raw == snapshot
    assert out["actual_model"] == "alpha/act"
    assert out["total_tokens"] == 150
    assert out["estimated_cost_usd"] == 0.01
    assert out["error_class"] == "none"
    assert out["quota_state"] == "unknown"


def test_actual_model_fallback_only_when_absent():
    with_actual = normalize_record({"model": "req/m1", "actual_model": "act/m2", "status": "DONE"})
    assert with_actual["actual_model"] == "act/m2"

    without_actual = normalize_record({"model": "req/m1", "status": "DONE"})
    assert without_actual["actual_model"] == "req/m1"

    empty_actual = normalize_record({"model": "req/m1", "actual_model": "  ", "status": "DONE"})
    assert empty_actual["actual_model"] == "req/m1"


def test_error_class_and_quota_state_mapping():
    rl = normalize_record(
        {
            "provider": "alpha",
            "model": "m1",
            "status": "API_ERROR",
            "failure_kind": "provider_rate_limited",
        }
    )
    assert rl["error_class"] == "rate_limit"
    assert rl["quota_state"] == "throttle_observed"

    mapping = {
        "provider_unavailable": "availability",
        "provider_policy_denied": "policy",
        "provider_error": "provider",
        "workspace_or_security": "workspace",
        "capability_missing": "capability",
        "model_tool_misuse": "capability",
        "no_progress": "quality",
        "quality_failure": "quality",
        "model_refusal": "quality",
        "rollback_unverified": "rollback",
    }
    for fkind, expected in mapping.items():
        row = normalize_record({"status": "FAILED", "failure_kind": fkind})
        assert row["error_class"] == expected
        assert row["quota_state"] == "unknown"


def test_reconstruct_fallback_chains_explicit_only():
    records = [
        {
            "task_id": "t-b",
            "chain_id": "ch-1",
            "chain_attempt_index": 2,
            "timestamp": "2026-12-14T18:00:02+00:00",
            "provider": "beta",
            "model": "beta/m2",
            "actual_model": "beta/m2-live",
            "candidate_source": "dynamic",
            "status": "DONE",
            "prompt_tokens": 50,
            "completion_tokens": 25,
            "cost_usd": 0.02,
            "duration_s": 1.5,
        },
        {
            "task_id": "t-a",
            "chain_id": "ch-1",
            "chain_attempt_index": 0,
            "timestamp": "2026-12-14T18:00:00+00:00",
            "provider": "alpha",
            "model": "alpha/m1",
            "candidate_source": "static",
            "status": "API_ERROR",
            "failure_kind": "provider_rate_limited",
            "prompt_tokens": 10,
            "completion_tokens": 0,
            "cost_usd": 0.0,
            "duration_s": 0.5,
            "rollback_count": 1,
            "syntax_rejections": 2,
        },
        {
            "task_id": "legacy-1",
            "timestamp": "2026-12-14T18:00:01+00:00",
            "provider": "alpha",
            "model": "alpha/m1",
            "recipe": "fix",
            "status": "API_ERROR",
            "failure_kind": "provider_unavailable",
        },
        {
            "task_id": "legacy-2",
            "timestamp": "2026-12-14T18:00:01+00:00",
            "provider": "beta",
            "model": "beta/m2",
            "recipe": "fix",
            "status": "DONE",
        },
        "not-a-dict",
    ]
    snapshot = copy.deepcopy(records)
    chains = reconstruct_fallback_chains(records)
    assert records == snapshot
    assert len(chains) == 3

    multi = [c for c in chains if c["chain_id"] == "ch-1"][0]
    assert multi["is_standalone"] is False
    assert multi["attempt_count"] == 2
    assert multi["final_status"] == "DONE"
    assert [step["provider"] for step in multi["fallback_chain"]] == ["alpha", "beta"]
    assert multi["fallback_chain"][1]["actual_model"] == "beta/m2-live"
    assert multi["prompt_tokens"] == 60
    assert multi["completion_tokens"] == 25
    assert multi["total_tokens"] == 85
    assert multi["estimated_cost_usd"] == 0.02
    assert multi["duration_s"] == 2.0
    assert multi["rollback_count"] == 1
    assert multi["syntax_rejections"] == 2

    standalones = [c for c in chains if c["is_standalone"]]
    assert len(standalones) == 2
    assert all(c["attempt_count"] == 1 for c in standalones)


def test_summarize_attribution_bounded_and_no_raw_errors():
    records = [
        {
            "task_id": f"t{i}",
            "provider": f"prov-{i}",
            "model": f"m-{i}",
            "status": "API_ERROR" if i % 2 == 0 else "DONE",
            "failure_kind": "provider_rate_limited"
            if i == 0
            else ("provider_error" if i % 2 == 0 else ""),
            "summary": "SECRET_RAW_ERROR_TEXT_DO_NOT_LEAK",
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "cost_usd": 0.01,
            "cost_source": "api_inline" if i % 2 == 0 else "free",
        }
        for i in range(12)
    ]
    records.append(123)  # type: ignore[arg-type]
    summary = summarize_attribution(records, max_provider_rows=4)
    assert summary["schema_version"] == SCHEMA_VERSION
    assert summary["runs"] == 12
    assert summary["done_rate"] == 0.5
    assert summary["fallback_chains"] == 12
    assert summary["multi_attempt_rate"] == 0.0
    assert summary["throttle_observed_count"] == 1
    assert summary["quota_unknown_ratio"] == round(11 / 12, 4)
    assert len(summary["top_provider_failures"]) == 4
    assert "SECRET_RAW_ERROR_TEXT_DO_NOT_LEAK" not in repr(summary)
    assert set(summary["cost_usd_by_source"].keys()) == {"api_inline", "free"}
    assert sum(summary["tokens_by_source"].values()) == 180


def test_normalize_records_skips_non_dicts():
    assert normalize_records("bad") == []  # type: ignore[arg-type]
    rows = normalize_records([None, 42, {"status": "DONE", "model": "m"}])  # type: ignore[list-item]
    assert len(rows) == 1
    assert rows[0]["model"] == "m"


def test_module_is_provider_neutral_and_stdlib_only():
    src_path = Path("botex/providers/attribution.py")
    source = src_path.read_text(encoding="utf-8")
    tree = ast.parse(source)

    forbidden_imports = {
        "openai",
        "httpx",
        "asyncio",
        "urllib",
        "requests",
        "rate_limiter",
        "get_rate_limiter",
        "providers",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root not in forbidden_imports, f"forbidden import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            root = mod.split(".")[0]
            assert root not in forbidden_imports, f"forbidden import from: {mod}"
            for alias in node.names:
                assert alias.name not in forbidden_imports, f"forbidden name: {alias.name}"

    lowered = source.lower()
    for provider_name in ("nvidia", "openrouter", "google", "groq", "cloudflare", "vps"):
        assert provider_name not in lowered, f"provider-specific token found: {provider_name}"
