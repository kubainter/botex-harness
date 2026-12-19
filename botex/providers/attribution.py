"""Read-only, provider-neutral normalization for run attribution telemetry.

Stdlib-only: never imports provider clients, rate limiter singletons, or
networking modules. Missing/malformed fields normalize to safe defaults and
input records are never mutated.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any, Dict, List, Optional, Tuple

SCHEMA_VERSION = 1

_ERROR_CLASS_MAP: Dict[str, str] = {
    "provider_rate_limited": "rate_limit",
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

_SUCCESS_STATUSES = frozenset({"DONE", "OK", "SUCCESS"})


def _safe_str(value: Any, *, max_len: int = 128) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if not isinstance(value, (str, int, float)):
        return ""
    text = str(value).strip()
    if max_len > 0 and len(text) > max_len:
        return text[:max_len]
    return text


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_optional_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _safe_float(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if parsed != parsed:  # NaN guard
        return default
    return parsed


def _derive_error_class(failure_kind: str, status: str) -> str:
    if failure_kind in _ERROR_CLASS_MAP:
        return _ERROR_CLASS_MAP[failure_kind]
    if status.upper() in _SUCCESS_STATUSES and not failure_kind:
        return "none"
    return "unknown"


def _derive_quota_state(failure_kind: str) -> str:
    # Only direct contemporaneous evidence upgrades quota_state out of unknown.
    # Never synthesize provider_reported_exhausted from aggregate limiter state.
    if failure_kind == "provider_rate_limited":
        return "throttle_observed"
    return "unknown"


def normalize_record(record: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize one analytics attempt record into a defensive copy."""
    if not isinstance(record, dict):
        record = {}

    model = _safe_str(record.get("model"))
    raw_actual = _safe_str(record.get("actual_model"))
    actual_model = raw_actual if raw_actual else model

    status = _safe_str(record.get("status"), max_len=64) or "UNKNOWN"
    failure_kind = _safe_str(record.get("failure_kind"), max_len=64).lower()

    prompt_tokens = max(0, _safe_int(record.get("prompt_tokens"), 0))
    completion_tokens = max(0, _safe_int(record.get("completion_tokens"), 0))
    raw_total = _safe_optional_int(record.get("total_tokens"))
    total_tokens = max(0, raw_total) if raw_total is not None else prompt_tokens + completion_tokens

    raw_cost = record.get("estimated_cost_usd")
    if raw_cost is None:
        raw_cost = record.get("cost_usd")
    estimated_cost_usd = round(max(0.0, _safe_float(raw_cost, 0.0)), 6)

    cost_source = _safe_str(record.get("cost_source"), max_len=64).lower() or "offline"
    duration_s = round(max(0.0, _safe_float(record.get("duration_s"), 0.0)), 4)

    chain_attempt_index = _safe_optional_int(record.get("chain_attempt_index"))

    return {
        "schema_version": SCHEMA_VERSION,
        "timestamp": _safe_str(record.get("timestamp"), max_len=64),
        "task_id": _safe_str(record.get("task_id"), max_len=64),
        "chain_id": _safe_str(record.get("chain_id"), max_len=64),
        "chain_attempt_index": chain_attempt_index,
        "provider": _safe_str(record.get("provider"), max_len=64) or "unknown",
        "model": model,
        "actual_model": actual_model,
        "candidate_source": _safe_str(record.get("candidate_source"), max_len=64),
        "fallback_from": _safe_str(record.get("fallback_from"), max_len=128),
        "status": status,
        "error_class": _derive_error_class(failure_kind, status),
        "failure_kind": failure_kind,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "estimated_cost_usd": estimated_cost_usd,
        "cost_source": cost_source,
        "duration_s": duration_s,
        "rollback_count": max(0, _safe_int(record.get("rollback_count"), 0)),
        "syntax_rejections": max(0, _safe_int(record.get("syntax_rejections"), 0)),
        "recipe": _safe_str(record.get("recipe"), max_len=64),
        "taxonomy": _safe_str(record.get("taxonomy"), max_len=64),
        "routed_tier": _safe_str(record.get("routed_tier"), max_len=64),
        "mode": _safe_str(record.get("mode"), max_len=64),
        "quota_state": _derive_quota_state(failure_kind),
    }


def normalize_records(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Normalize a list of records, skipping non-dict entries safely."""
    if not isinstance(records, (list, tuple)):
        return []
    return [normalize_record(rec) for rec in records if isinstance(rec, dict)]


def _chain_sort_key(row: Dict[str, Any]) -> Tuple[int, int, str]:
    idx = row.get("chain_attempt_index")
    ts = str(row.get("timestamp") or "")
    if idx is None:
        return (1, 0, ts)
    return (0, int(idx), ts)


def reconstruct_fallback_chains(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Reconstruct ordered fallback chains from explicit chain_id metadata only.

    Records without ``chain_id`` remain standalone chains; no heuristic grouping
    by recipe, task text, timestamp proximity, or failure order is performed.
    """
    normalized = normalize_records(records)
    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    standalone_rows: List[Dict[str, Any]] = []

    for row in normalized:
        cid = row.get("chain_id") or ""
        if cid:
            grouped[cid].append(row)
        else:
            standalone_rows.append(row)

    chains: List[Dict[str, Any]] = []

    def _build_chain(
        chain_id: str, rows: List[Dict[str, Any]], *, standalone: bool
    ) -> Dict[str, Any]:
        ordered = sorted(rows, key=_chain_sort_key)
        compact_chain = [
            {
                "provider": r["provider"],
                "model": r["model"],
                "actual_model": r["actual_model"],
                "candidate_source": r["candidate_source"],
                "status": r["status"],
                "failure_kind": r["failure_kind"],
            }
            for r in ordered
        ]
        prompt_tokens = sum(r["prompt_tokens"] for r in ordered)
        completion_tokens = sum(r["completion_tokens"] for r in ordered)
        total_tokens = sum(r["total_tokens"] for r in ordered)
        estimated_cost_usd = round(sum(r["estimated_cost_usd"] for r in ordered), 6)
        duration_s = round(sum(r["duration_s"] for r in ordered), 4)
        rollback_count = sum(r["rollback_count"] for r in ordered)
        syntax_rejections = sum(r["syntax_rejections"] for r in ordered)
        return {
            "schema_version": SCHEMA_VERSION,
            "chain_id": chain_id,
            "is_standalone": standalone,
            "attempt_count": len(ordered),
            "final_status": ordered[-1]["status"] if ordered else "UNKNOWN",
            "fallback_chain": compact_chain,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "estimated_cost_usd": estimated_cost_usd,
            "duration_s": duration_s,
            "rollback_count": rollback_count,
            "syntax_rejections": syntax_rejections,
        }

    for cid in sorted(grouped.keys()):
        chains.append(_build_chain(cid, grouped[cid], standalone=False))

    for row in standalone_rows:
        chains.append(_build_chain(row.get("task_id") or "", [row], standalone=True))

    return chains


def summarize_attribution(
    records: List[Dict[str, Any]],
    *,
    max_provider_rows: int = 8,
) -> Dict[str, Any]:
    """Return a bounded, read-only attribution summary for Ops Sentinel and tooling."""
    limit = max(0, _safe_int(max_provider_rows, 8))
    normalized = normalize_records(records)
    chains = reconstruct_fallback_chains(records)

    runs = len(normalized)
    done_count = sum(1 for r in normalized if r["status"].upper() in _SUCCESS_STATUSES)
    done_rate = round(done_count / runs, 4) if runs else 0.0

    chain_count = len(chains)
    multi_attempt_chains = sum(1 for c in chains if c["attempt_count"] > 1)
    multi_attempt_rate = round(multi_attempt_chains / chain_count, 4) if chain_count else 0.0

    throttle_observed_count = sum(1 for r in normalized if r["quota_state"] == "throttle_observed")
    unknown_quota_count = sum(1 for r in normalized if r["quota_state"] == "unknown")
    quota_unknown_ratio = round(unknown_quota_count / runs, 4) if runs else 0.0

    cost_by_source: Dict[str, float] = defaultdict(float)
    tokens_by_source: Dict[str, int] = defaultdict(int)
    provider_stats: Dict[Tuple[str, str], Dict[str, Any]] = {}

    for r in normalized:
        cs = r["cost_source"] or "offline"
        cost_by_source[cs] += r["estimated_cost_usd"]
        tokens_by_source[cs] += r["total_tokens"]

        key = (r["provider"], r["model"])
        bucket = provider_stats.get(key)
        if bucket is None:
            bucket = {
                "provider": r["provider"],
                "model": r["model"],
                "runs": 0,
                "failure_count": 0,
                "rate_limit_count": 0,
                "error_classes": Counter(),
            }
            provider_stats[key] = bucket
        bucket["runs"] += 1
        if r["error_class"] != "none":
            bucket["failure_count"] += 1
            bucket["error_classes"][r["error_class"]] += 1
        if r["error_class"] == "rate_limit":
            bucket["rate_limit_count"] += 1

    sorted_buckets = sorted(
        provider_stats.values(),
        key=lambda b: (-b["failure_count"], -b["runs"], b["provider"], b["model"]),
    )
    top_provider_failures: List[Dict[str, Any]] = []
    for b in sorted_buckets[:limit]:
        top_provider_failures.append(
            {
                "provider": b["provider"],
                "model": b["model"],
                "runs": b["runs"],
                "failure_count": b["failure_count"],
                "rate_limit_count": b["rate_limit_count"],
                "error_classes": dict(sorted(b["error_classes"].items())),
            }
        )

    total_cost_usd = round(sum(cost_by_source.values()), 6)
    total_tokens = sum(tokens_by_source.values())

    return {
        "schema_version": SCHEMA_VERSION,
        "runs": runs,
        "done_rate": done_rate,
        "fallback_chains": chain_count,
        "multi_attempt_rate": multi_attempt_rate,
        "throttle_observed_count": throttle_observed_count,
        "quota_unknown_ratio": quota_unknown_ratio,
        "top_provider_failures": top_provider_failures,
        "cost_usd": total_cost_usd,
        "total_tokens": total_tokens,
        "cost_usd_by_source": {k: round(v, 6) for k, v in sorted(cost_by_source.items())},
        "tokens_by_source": {k: int(v) for k, v in sorted(tokens_by_source.items())},
    }
