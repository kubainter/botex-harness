# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""
BoteX Result Contracts
======================
Semantic failure classification shared by the engine loop, the fallback
policy and (later) the MCP result layer. A run's public ``status`` stays
stable for consumers; ``failure_kind`` explains *why* it ended that way and
drives the fallback decision.
"""

from dataclasses import dataclass
from typing import Any, Dict, Optional

from openai import APIConnectionError, APITimeoutError

# Public status -> default failure kind. Sites that can disambiguate further
# (tool-call preflight, prose-refusal strikes, provider exceptions) set
# ``failure_kind`` explicitly on the result dict; everything else falls back
# to this map.
STATUS_FAILURE_KIND: Dict[str, Optional[str]] = {
    "DONE": None,
    "BLOCKED": "fail_stop_blocked",
    "FAILED": "contract_failed",
    "INCOMPLETE": "no_progress",
    "UNSUPPORTED": "capability_missing",
    "API_ERROR": "provider_error",
    "REQUEST_TIMEOUT": "request_timeout",
    "TOKEN_LIMIT": "token_exhausted",
    "TIME_LIMIT": "time_exhausted",
    "MAX_TURNS_REACHED": "turns_exhausted",
    "STAGNANT_ROLLBACK": "no_progress",
    "PRICE_EXCEEDED": "budget_or_price_block",
    "BUDGET_EXCEEDED": "budget_or_price_block",
    "ZDR_VIOLATION": "security_or_policy_block",
    "DONE_WITHOUT_WRITE": "contract_failed",
    "VERIFICATION_FAILED": "contract_failed",
    "CONFIG_ERROR": "config_error",
    "ABORTED": "task_aborted",
    "ERROR": "workspace_or_security",
}

ENGINE_STATUSES = frozenset(STATUS_FAILURE_KIND)
TASK_LIFECYCLE_STATUSES = frozenset(
    {"QUEUED", "RUNNING", "DONE", "FAILED", "CANCELLED", "NOT_FOUND", "TOO_MANY_QUEUED"}
)

# Kinds that justify trying the next model candidate — resource limits,
# provider-side failures, semantic refusals and tool-call misuse (a
# stronger candidate forms valid calls). Caller/config/workspace
# errors can never be fixed by a different model.
FALLBACKABLE_KINDS = frozenset(
    {
        "capability_missing",
        "tool_call_unsupported",
        "model_tool_misuse",
        "model_refusal",
        "no_progress",
        "token_exhausted",
        "request_timeout",
        "time_exhausted",
        "turns_exhausted",
        "provider_policy_denied",
        "provider_rate_limited",
        "provider_unavailable",
        "provider_error",
        "budget_or_price_block",
        "security_or_policy_block",
        "contract_failed",
        "candidate_skipped",
    }
)

# Statuses that must never fall back regardless of their kind — the kind
# alone cannot distinguish them (BUDGET_EXCEEDED shares budget_or_price_block
# with PRICE_EXCEEDED; VERIFICATION_FAILED shares contract_failed).
NEVER_FALLBACK_STATUSES = frozenset(
    {
        "BLOCKED",
        "BUDGET_EXCEEDED",
        "VERIFICATION_FAILED",
        "CONFIG_ERROR",
        "ERROR",
    }
)


def classify_api_error(exc: BaseException) -> str:
    """Map a provider exception to a semantic failure kind.

    401 is an auth problem — retrying another candidate with the same key
    cannot help. 403/404 are policy/availability decisions that another
    model may pass. 429 and 5xx mean provider-side pressure.
    """
    if "CircuitBreakerOpenError" in type(exc).__name__ or "circuit breaker" in str(exc).lower():
        return "provider_unavailable"
    if isinstance(exc, APITimeoutError):
        return "request_timeout"
    status = getattr(exc, "status_code", None)
    if status is None:
        # Some SDKs nest the code on the wrapped HTTP response.
        status = getattr(getattr(exc, "response", None), "status_code", None)
    try:
        status = int(status) if status is not None else None
    except (TypeError, ValueError):
        status = None
    if status == 401:
        return "provider_auth_error"
    if status in (403, 404):
        return "provider_policy_denied"
    if status == 429:
        return "provider_rate_limited"
    if isinstance(status, int) and status >= 500:
        return "provider_unavailable"
    if isinstance(exc, APIConnectionError):
        return "provider_unavailable"
    return "provider_error"


def should_fallback(result: Dict[str, Any], has_mutations: bool = False) -> bool:
    """Whether the next model candidate should be attempted.

    A workspace that may have been mutated (file writes or executed
    commands) is never handed to another model until its rollback is
    confirmed — that confirmation lands in the fallback-policy stage.
    """
    if has_mutations:
        return False
    if result.get("status") in NEVER_FALLBACK_STATUSES:
        return False
    return result.get("failure_kind") in FALLBACKABLE_KINDS


# An analysis task must end with a non-empty report. The bar is deliberately
# just "non-empty" — terse but correct findings ("no issues found") are
# valid, and a higher threshold would only reject honest short answers.
ANALYSIS_MIN_SUMMARY_CHARS = 1


@dataclass(frozen=True)
class TaskContract:
    """Acceptance criteria a DONE result must satisfy.

    ``kind`` drives what the harness verifies locally — never what the
    model claims to have done:
    - ``analysis``    — a non-empty final report;
    - ``edit``        — a workspace change, or a confirmed no-change result
                        (the single confirm-nudge in the DONE path);
    - ``file_output`` — ``required_output_path`` exists on disk as a
                        non-empty, syntax-valid file.
    """

    kind: str  # "analysis" | "edit" | "file_output"
    required_output_path: str = ""
    min_summary_chars: int = 0


def resolve_task_contract(
    output_path: str = "",
    resolved_mode: str = "",
) -> TaskContract:
    """Derive the task contract from caller intent — no extra param needed.

    ``output_path`` always wins (mutating capability is enforced by the
    capability preflight); an explicit readonly mode means analysis;
    everything else is an edit contract.
    """
    if output_path:
        return TaskContract(kind="file_output", required_output_path=output_path)
    if resolved_mode in ("readonly", "chat"):
        return TaskContract(kind="analysis", min_summary_chars=ANALYSIS_MIN_SUMMARY_CHARS)
    return TaskContract(kind="edit")


# Canonical status mapping for structured JSON outputs (CodeQL CWE-312 compliant)
_VALID_STRUCTURED_STATUS_MAP: Dict[str, str] = {
    "done": "DONE",
    "incomplete": "INCOMPLETE",
    "unsupported": "UNSUPPORTED",
    "blocked": "BLOCKED",
    "failed": "FAILED",
}

TASK_COMPLETION_JSON_SCHEMA: Dict[str, Any] = {
    "type": "json_schema",
    "json_schema": {
        "name": "botex_task_completion",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["DONE", "INCOMPLETE", "UNSUPPORTED", "BLOCKED", "FAILED"],
                },
                "summary": {
                    "type": "string",
                },
                "artifact_refs": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "memory_keys": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "blocking_reason": {
                    "type": ["string", "null"],
                },
                "files_modified": {
                    "type": "array",
                    "items": {"type": "string"},
                },
            },
            "required": ["status", "summary"],
            "additionalProperties": False,
        },
    },
}


def parse_structured_completion(text: str) -> Optional[Dict[str, Any]]:
    """Parse a structured JSON task completion response if present.

    Accepts raw JSON objects or ```json fenced payloads containing a valid
    ``status`` ("DONE", "INCOMPLETE", "UNSUPPORTED", "BLOCKED") and a
    ``summary`` (or ``plan`` / ``findings`` / ``result``) field.
    Returns ``{"status": str, "summary": str, "data": dict}`` or ``None``.
    """
    import json
    import re

    if not text or not isinstance(text, str):
        return None
    raw = text.strip()
    if not raw:
        return None

    candidates = [raw]
    fenced = re.search(r"```(?:json)?\s*\n(.*?)```", raw, re.DOTALL | re.IGNORECASE)
    if fenced:
        candidates.insert(0, fenced.group(1).strip())

    parsed: Optional[Dict[str, Any]] = None
    for cand in candidates:
        if not (cand.startswith("{") and cand.endswith("}")):
            continue
        try:
            obj = json.loads(cand)
            if isinstance(obj, dict):
                parsed = obj
                break
        except Exception:
            continue

    if parsed is None:
        return None

    raw_status = parsed.get("status")
    if not isinstance(raw_status, str):
        return None
    mapped_status = _VALID_STRUCTURED_STATUS_MAP.get(raw_status.strip().lower())
    if mapped_status is None:
        return None

    summary_val = (
        parsed.get("summary")
        if parsed.get("summary") is not None
        else parsed.get("plan")
        if parsed.get("plan") is not None
        else parsed.get("findings")
        if parsed.get("findings") is not None
        else parsed.get("result")
    )
    if isinstance(summary_val, (list, dict)):
        summary_str = json.dumps(summary_val, ensure_ascii=False)
    elif summary_val is not None:
        summary_str = str(summary_val).strip()
    else:
        summary_str = ""

    artifact_refs_val = parsed.get("artifact_refs")
    if isinstance(artifact_refs_val, list):
        artifact_refs = [str(r) for r in artifact_refs_val if r is not None]
    else:
        artifact_refs = []

    memory_keys_val = parsed.get("memory_keys")
    if isinstance(memory_keys_val, list):
        memory_keys = [str(k) for k in memory_keys_val if k is not None]
    else:
        memory_keys = []

    blocking_reason_val = parsed.get("blocking_reason")
    blocking_reason = str(blocking_reason_val).strip() if blocking_reason_val is not None else None

    return {
        "version": str(parsed.get("version") or "1.0"),
        "status": mapped_status,
        "summary": summary_str,
        "artifact_refs": artifact_refs,
        "memory_keys": memory_keys,
        "blocking_reason": blocking_reason,
        "trace_id": str(parsed.get("trace_id")).strip() if parsed.get("trace_id") else None,
        "data": parsed,
    }


CANONICAL_HANDOFF_SCHEMA_V1: Dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "CanonicalHandoffV1",
    "type": "object",
    "properties": {
        "version": {"type": "string", "enum": ["1.0"]},
        "status": {
            "type": "string",
            "enum": ["DONE", "FAILED", "BLOCKED", "INCOMPLETE", "UNSUPPORTED"],
        },
        "summary": {"type": "string"},
        "artifact_refs": {
            "type": "array",
            "items": {"type": "string"},
        },
        "memory_keys": {
            "type": "array",
            "items": {"type": "string"},
        },
        "blocking_reason": {"type": ["string", "null"]},
        "trace_id": {"type": ["string", "null"]},
    },
    "required": ["version", "status", "summary", "artifact_refs", "memory_keys"],
    "additionalProperties": True,
}


def format_handoff_response(
    status: str,
    summary: str,
    artifact_refs: Optional[list[str]] = None,
    memory_keys: Optional[list[str]] = None,
    blocking_reason: Optional[str] = None,
    trace_id: Optional[str] = None,
    data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Format a response dictionary compliant with CANONICAL_HANDOFF_SCHEMA_V1."""
    norm_status = _VALID_STRUCTURED_STATUS_MAP.get(str(status).strip().lower(), "FAILED")
    payload: Dict[str, Any] = {
        "version": "1.0",
        "status": norm_status,
        "summary": str(summary or "").strip(),
        "artifact_refs": [str(r) for r in (artifact_refs or []) if r],
        "memory_keys": [str(k) for k in (memory_keys or []) if k],
        "blocking_reason": str(blocking_reason).strip() if blocking_reason else None,
        "trace_id": str(trace_id).strip() if trace_id else None,
    }
    if data:
        payload["data"] = data
    return payload
