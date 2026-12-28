# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Ops Sentinel — read-only Tethered Bot for 12h Cloud & provider health checks.

Runs inside ``botex-maintenance.timer`` (via ``botex.ops.curator.tasks``) every
12 hours and optionally right after deploy. Persists a single canonical status
note in the Cloud Memory Vault and refreshes its Cloud Soul brief so local Edge
Daemons sync ``~/.ai/.swarm/bot_briefs/ops-sentinel.md`` automatically.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import subprocess
import time
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

OPS_SENTINEL_SLUG = "ops-sentinel"
OPS_SENTINEL_NAMESPACE = "ops"
OPS_SENTINEL_INTERVAL_S = 12 * 3600.0
OPS_SENTINEL_MEMORY_ID = "ops_sentinel_status"
OPS_SENTINEL_ROLE = (
    "Read-only Cloud & provider health sentinel: tracks deploy drift, provider "
    "readiness, recent API_ERROR bursts, and swarm lease hygiene every 12h."
)
OPS_SENTINEL_SPECIALIZATIONS: Dict[str, Any] = {
    "domains": ["ops", "vps", "providers", "deploy", "health", "edge"],
    "preferred_harness": "botex",
    "mode": "readonly",
    "guarded_capabilities": ["edge_unfreeze_verify"],
}


def ensure_ops_sentinel_registered(db_path: Optional[Path] = None) -> Dict[str, Any]:
    """Idempotently register ``ops-sentinel`` and its specializations."""
    from botex.core.swarm_store import register_bot, update_bot_specializations

    reg = register_bot(
        slug=OPS_SENTINEL_SLUG,
        namespace=OPS_SENTINEL_NAMESPACE,
        role_desc=OPS_SENTINEL_ROLE,
        status="active",
        brief_budget_tokens=250,
        db_path=db_path,
    )
    if not reg.get("ok"):
        return reg
    try:
        update_bot_specializations(
            OPS_SENTINEL_SLUG,
            OPS_SENTINEL_SPECIALIZATIONS,
            db_path=db_path,
        )
    except Exception as exc:
        logger.debug("ops-sentinel specializations update skipped: %s", type(exc).__name__)
    return reg


_WORKSPACE_UNFREEZE_LOCKS: Dict[str, asyncio.Lock] = {}


def workspace_unfreeze_lock(workspace_key: str) -> asyncio.Lock:
    key = str(workspace_key or "").strip() or "unknown"
    lock = _WORKSPACE_UNFREEZE_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _WORKSPACE_UNFREEZE_LOCKS[key] = lock
    return lock


def _sentinel_hitl_action(
    *,
    freeze: Dict[str, Any],
    reason: str,
    requester_origin: str,
    justification: str,
    mismatched_files: Optional[List[str]] = None,
) -> str:
    """Register a non-blocking operator approval for a fail-closed unfreeze decision."""
    try:
        from botex.core.approval import PendingAction, default_approval_manager
    except (ImportError, ValueError):
        return ""
    params = {
        "freeze_id": str(freeze.get("freeze_id") or ""),
        "workspace_key": str(freeze.get("workspace_key") or ""),
        "workspace_ref": str(freeze.get("workspace_ref") or ""),
        "reason": str(reason or ""),
        "requester_origin": str(requester_origin or ""),
        "justification": str(justification or "")[:500],
        "mismatched_files": list(mismatched_files or []),
    }
    preview = (
        f"Workspace unfreeze requires operator review: {params['workspace_ref'] or params['workspace_key']}\n"
        f"Freeze: {params['freeze_id']} | gate: {reason}\n"
        f"Requester: {requester_origin}\n"
        f"Justification: {str(justification or '')[:300]}"
    )
    action = PendingAction(
        action_id=f"unfreeze-{uuid.uuid4().hex[:10]}",
        task_id=str(freeze.get("task_id") or "ops-sentinel"),
        tool_name="workspace_unfreeze",
        params=params,
        preview=preview,
        _future=None,
    )
    try:
        with default_approval_manager._lock:
            default_approval_manager._actions[action.action_id] = action
            listeners = list(default_approval_manager._listeners)
        for listener in listeners:
            try:
                listener(action)
            except Exception:
                pass
        return action.action_id
    except Exception:
        return ""


def _sentinel_telegram(message: str) -> None:
    try:
        from botex.ops.curator.telegram import send_telegram_notification

        send_telegram_notification(message)
    except Exception:
        pass


def _cooldown_active(conn: Any, workspace_key: str, cooldown_s: float = 3600.0) -> float:
    try:
        row = conn.execute(
            "SELECT last_unfrozen_at FROM sentinel_unfreeze_cooldowns WHERE workspace_key = ?;",
            (str(workspace_key or ""),),
        ).fetchone()
    except Exception:
        return 0.0
    if row is None:
        return 0.0
    try:
        last = float(row["last_unfrozen_at"] if hasattr(row, "keys") else row[0])
    except (TypeError, ValueError, IndexError, KeyError):
        return 0.0
    return max(0.0, float(cooldown_s) - (time.time() - last))


def _probe_mismatches(manifest: Dict[str, Any], results: Dict[str, Any]) -> List[str]:
    mismatched: List[str] = []
    for rel, raw_expected in manifest.items():
        expected = raw_expected if isinstance(raw_expected, dict) else {}
        probe = results.get(rel)
        if not isinstance(probe, dict):
            mismatched.append(str(rel))
            continue
        if not bool(expected.get("existed")):
            if bool(probe.get("exists")):
                mismatched.append(str(rel))
            continue
        expected_sha = str(expected.get("sha256") or "").strip().lower()
        if (
            not bool(probe.get("exists"))
            or not bool(probe.get("is_regular"))
            or bool(probe.get("reparse_or_link"))
            or not expected_sha
            or str(probe.get("sha256") or "").strip().lower() != expected_sha
        ):
            mismatched.append(str(rel))
    return sorted(mismatched)


async def verify_and_unfreeze_via_sentinel(
    freeze_id: str,
    *,
    requester_origin: str,
    requester_task_id: str = "",
    justification: str,
    edge_probe_fn: Callable[[str, List[str]], Awaitable[Dict[str, Any]]],
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Verify a frozen Edge workspace against the Cloud-held pre-image, then unfreeze.

    The bot remains tool-less: the only privileged effect is mediated here after
    a cryptographic proof, separation-of-duties checks, and cooldown enforcement.
    """
    from botex.core.swarm_store import (
        check_and_record_sentinel_unfreeze,
        get_bot,
        get_swarm_store_conn,
        get_workspace_freeze,
        record_sentinel_probe_failure,
    )
    from botex.tools.security import mask_secrets, sanitize_identifier

    clean_id = sanitize_identifier(str(freeze_id or ""))
    clean_origin = mask_secrets(str(requester_origin or "")).strip()[:128] or "unknown"
    clean_justification = mask_secrets(str(justification or "")).strip()
    if not clean_id or not (8 <= len(clean_justification) <= 500):
        return {"ok": False, "status": "INVALID_REQUEST"}

    conn = get_swarm_store_conn(db_path)
    try:
        row = conn.execute(
            "SELECT workspace_key FROM workspace_freezes WHERE freeze_id = ?;",
            (clean_id,),
        ).fetchone()
        workspace_key = str(row["workspace_key"] if hasattr(row, "keys") else row[0]) if row else ""
    except Exception:
        workspace_key = ""
    if not workspace_key:
        return {"ok": False, "status": "FREEZE_NOT_FOUND"}

    async with workspace_unfreeze_lock(workspace_key):
        freeze = None
        try:
            # Re-read inside the workspace lock: the row may have changed while waiting.
            rows = conn.execute(
                "SELECT workspace_key FROM workspace_freezes WHERE freeze_id = ?;",
                (clean_id,),
            ).fetchone()
            if rows is not None:
                key = str(rows["workspace_key"] if hasattr(rows, "keys") else rows[0])
                freeze = get_workspace_freeze(key, db_path=db_path)
        except Exception:
            freeze = None
        if not freeze or str(freeze.get("freeze_id") or "") != clean_id:
            return {"ok": False, "status": "FREEZE_NOT_FOUND"}

        bot = get_bot(OPS_SENTINEL_SLUG, db_path=db_path)
        if not bot or str(bot.get("status") or "") != "active":
            return {"ok": False, "status": "BOT_INACTIVE"}

        if requester_task_id and str(freeze.get("task_id") or "") == str(requester_task_id):
            return {"ok": False, "status": "SEPARATION_OF_DUTIES"}

        def hitl(reason: str, mismatched: Optional[List[str]] = None) -> Dict[str, Any]:
            action_id = _sentinel_hitl_action(
                freeze=freeze,
                reason=reason,
                requester_origin=clean_origin,
                justification=clean_justification,
                mismatched_files=mismatched,
            )
            _sentinel_telegram(
                "BoteX ops-sentinel refused autonomous unfreeze `{}` ({}) - operator review required.".format(
                    clean_id, reason
                )
            )
            out: Dict[str, Any] = {
                "ok": False,
                "status": "HITL_REQUIRED",
                "reason": reason,
                "freeze_id": clean_id,
            }
            if action_id:
                out["approval_action_id"] = action_id
            if mismatched:
                out["mismatched_files"] = list(mismatched)
            return out

        if bool(freeze.get("escalated_hitl_only")):
            return hitl("escalated_hitl_only")
        if bool(freeze.get("exec_dirty")):
            return hitl("exec_dirty")
        manifest = freeze.get("pre_mutation_manifest")
        if not isinstance(manifest, dict) or not manifest:
            return hitl("missing_pre_mutation_manifest")
        retry_after = _cooldown_active(conn, workspace_key)
        if retry_after > 0:
            out = hitl("sentinel_cooldown_active")
            out["retry_after_s"] = retry_after
            return out

        try:
            probe_res = await edge_probe_fn(workspace_key, list(manifest.keys()))
        except Exception:
            return hitl("edge_offline_or_probe_unavailable")
        if not isinstance(probe_res, dict) or not probe_res.get("ok"):
            return hitl("edge_offline_or_probe_unavailable")
        results = probe_res.get("results")
        if not isinstance(results, dict):
            return hitl("edge_offline_or_probe_unavailable")

        mismatched = _probe_mismatches(manifest, results)
        if mismatched:
            updated = record_sentinel_probe_failure(clean_id, max_failures=2, db_path=db_path)
            reason = "dirty_workspace"
            if updated and bool(updated.get("escalated_hitl_only")):
                reason = "dirty_workspace_escalated_hitl_only"
            action_id = _sentinel_hitl_action(
                freeze=freeze,
                reason=reason,
                requester_origin=clean_origin,
                justification=clean_justification,
                mismatched_files=mismatched,
            )
            _sentinel_telegram(
                "BoteX ops-sentinel detected dirty frozen workspace `{}` ({} mismatched paths).".format(
                    workspace_key, len(mismatched)
                )
            )
            out = {
                "ok": False,
                "status": "DIRTY_WORKSPACE_ESCALATED",
                "freeze_id": clean_id,
                "mismatched_files": mismatched,
                "probe_failures": int((updated or {}).get("probe_failures") or 0),
                "escalated_hitl_only": bool((updated or {}).get("escalated_hitl_only")),
            }
            if action_id:
                out["approval_action_id"] = action_id
            return out

        cleared = check_and_record_sentinel_unfreeze(
            clean_id,
            workspace_key,
            clean_origin,
            cooldown_s=3600.0,
            db_path=db_path,
        )
        if not cleared.get("ok"):
            if cleared.get("status") == "COOLDOWN_ACTIVE":
                out = hitl("sentinel_cooldown_active")
                out["retry_after_s"] = cleared.get("retry_after_s")
                return out
            return {"ok": False, "status": str(cleared.get("status") or "FREEZE_NOT_FOUND")}

        attestation = {
            rel: str((manifest.get(rel) or {}).get("sha256") or "")
            for rel in sorted(manifest.keys())
        }
        try:
            from botex.core.swarm_store import record_bot_domain_turn, upsert_host_lease

            attest_summary = "sha256 attestation: " + json.dumps(attestation, sort_keys=True)
            upsert_host_lease(
                OPS_SENTINEL_SLUG,
                "ops-sentinel",
                workspace_key,
                attest_summary[:1000],
                fencing_token=int(time.time() * 1000),
                ttl_s=300,
                db_path=db_path,
            )
            record_bot_domain_turn(OPS_SENTINEL_SLUG, db_path=db_path)
        except Exception:
            pass
        _sentinel_telegram(
            "BoteX ops-sentinel verified SHA-256 pre-image and unfroze `{}`.".format(workspace_key)
        )
        return {
            "ok": True,
            "status": "UNFROZEN_VERIFIED",
            "cleared_by": OPS_SENTINEL_SLUG,
            "freeze_id": clean_id,
            "unfrozen": cleared.get("unfrozen"),
            "sha256_attestation": attestation,
        }


def _git_rev_parse(workspace_dir: str, ref: str) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(workspace_dir), "rev-parse", "--short=7", ref],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            val = proc.stdout.strip()
            return val or None
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def check_deploy_drift(workspace_dir: str) -> Dict[str, Any]:
    """Compare local HEAD against origin/main without network calls."""
    head = _git_rev_parse(workspace_dir, "HEAD")
    origin_main = _git_rev_parse(workspace_dir, "origin/main")
    if head is None:
        return {"ok": False, "in_sync": False, "head": None, "origin_main": origin_main}
    if origin_main is None:
        return {"ok": True, "in_sync": True, "head": head, "origin_main": None}
    return {
        "ok": True,
        "in_sync": head == origin_main,
        "head": head,
        "origin_main": origin_main,
    }


def check_providers_and_recent_errors(
    cfg: Optional[Dict[str, Any]] = None,
    *,
    window_hours: float = 12.0,
) -> Dict[str, Any]:
    """Inspect configured providers (credential readiness) and recent API errors.

    Never reads ``.env`` directly and never issues paid model calls.
    """
    from botex.providers.analytics import load_analytics
    from botex.providers.attribution import summarize_attribution
    from botex.providers.providers import resolve_api_key
    from botex.server.config import load_config

    effective_cfg = cfg if isinstance(cfg, dict) else load_config()
    providers_cfg = effective_cfg.get("providers") or {}
    secrets_map = effective_cfg.get("secrets") or {}

    configured: List[str] = []
    missing_auth: List[str] = []
    for pname, pcfg in providers_cfg.items():
        if not isinstance(pcfg, dict):
            continue
        if pcfg.get("local"):
            configured.append(pname)
            continue
        key = resolve_api_key(None, pname, pcfg, secrets_map)
        if key:
            configured.append(pname)
        else:
            missing_auth.append(pname)

    cutoff = datetime.now(timezone.utc) - timedelta(hours=window_hours)
    error_counts: Counter[str] = Counter()
    failure_kinds: Counter[str] = Counter()
    total_recent_runs = 0
    recent_records: List[Dict[str, Any]] = []

    try:
        records = load_analytics() or []
    except Exception:
        records = []

    for rec in records:
        if not isinstance(rec, dict):
            continue
        ts_raw = str(rec.get("timestamp") or "").strip()
        if not ts_raw:
            continue
        try:
            dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if dt < cutoff:
            continue
        total_recent_runs += 1
        recent_records.append(rec)
        status = str(rec.get("status") or "").upper()
        if status in {"API_ERROR", "REQUEST_TIMEOUT", "ERROR"}:
            prov = str(rec.get("provider") or "unknown")
            error_counts[prov] += 1
            fkind = str(rec.get("failure_kind") or status)
            failure_kinds[f"{prov}:{fkind}"] += 1

    raw_attr = summarize_attribution(recent_records, max_provider_rows=5)
    attribution = {
        "schema_version": raw_attr["schema_version"],
        "runs": raw_attr["runs"],
        "done_rate": raw_attr["done_rate"],
        "fallback_chains": raw_attr["fallback_chains"],
        "multi_attempt_rate": raw_attr["multi_attempt_rate"],
        "throttle_observed_count": raw_attr["throttle_observed_count"],
        "quota_unknown_ratio": raw_attr["quota_unknown_ratio"],
        "top_provider_failures": raw_attr["top_provider_failures"],
        "cost_usd": raw_attr["cost_usd"],
        "total_tokens": raw_attr["total_tokens"],
    }

    return {
        "configured_providers": sorted(configured),
        "missing_auth_providers": sorted(missing_auth),
        "window_hours": window_hours,
        "recent_runs": total_recent_runs,
        "recent_errors_by_provider": dict(error_counts),
        "recent_failure_kinds": dict(failure_kinds),
        "attribution": attribution,
    }


def check_swarm_hygiene(db_path: Optional[Path] = None) -> Dict[str, Any]:
    """Count registered bots and active host leases."""
    from botex.core.swarm_store import get_active_leases, list_bots

    try:
        bots = list_bots(db_path=db_path)
    except Exception:
        bots = []
    try:
        leases = get_active_leases(db_path=db_path)
    except Exception:
        leases = []
    return {
        "registered_bots": len(bots),
        "active_leases": len(leases),
    }


def check_catalog_drift(report_path: Optional[Path] = None) -> Dict[str, Any]:
    """Best-effort, zero-network read of the Night-Pulse catalog drift report.

    Parses ``.botex/catalog_drift.json`` when present and returns the count of
    configured model entries absent from the live catalog. Never raises and
    never touches the network; a missing/unreadable report yields
    ``{"available": False, "drifted": 0}``.
    """
    out: Dict[str, Any] = {"available": False, "drifted": 0, "generated_at": 0.0}
    try:
        if report_path is None:
            try:
                from botex.ops import maintenance as _maintenance

                report_path = _maintenance.catalog_drift_report_path()
            except Exception:
                report_path = Path(".botex") / "catalog_drift.json"
        path = Path(report_path)
        if not path.exists():
            return out
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return out
        drifted = 0
        drift_entries = data.get("drift")
        if isinstance(drift_entries, list):
            drifted = sum(
                1
                for e in drift_entries
                if isinstance(e, dict) and e.get("present_in_catalog") is False
            )
        else:
            summary = data.get("summary")
            if isinstance(summary, dict):
                try:
                    drifted = int(summary.get("drifted") or 0)
                except (TypeError, ValueError):
                    drifted = 0
        try:
            out["generated_at"] = float(data.get("generated_at") or 0.0)
        except (TypeError, ValueError):
            out["generated_at"] = 0.0
        out["available"] = True
        out["drifted"] = max(0, drifted)
    except Exception:
        pass
    return out


_JOURNAL_ERROR_MARKERS = (
    "Traceback (most recent call last):",
    "ValidationError",
    "UnexpectedToolError",
    "CRITICAL:",
    "ERROR:",
)

_JOURNAL_CHAT_ERROR_MARKERS = (
    "chat provider error:",
    "chat preflight error:",
)

_ALLOWED_JOURNAL_SERVICES: Dict[str, str] = {
    "botex-cloud": "botex-cloud.service",
    "botex-cloud.service": "botex-cloud.service",
    "bielik": "bielik.service",
    "bielik.service": "bielik.service",
}

# Matches uvicorn/Starlette access log lines while stripping query strings & fragments:
# e.g. '... INFO:     127.0.0.1:54321 - "POST /api/approvals/unfreeze-123/decide?foo=secret HTTP/1.1" 403 Forbidden'
_HTTP_ACCESS_RE = re.compile(
    r'"(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+([^\s"?#]{1,256})(?:[?#][^\s"]*)?\s+HTTP/1\.[01]"\s+(\d{3})\b'
)
_QUERY_STRING_IN_HTTP_RE = re.compile(
    r'((?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+[^\s"?#]{1,256})[?#][^\s"]*'
)
_CLIENT_ADDR_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}:\d{2,5}\b")
_ISO_TS_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:[+-]\d{2}:?\d{2}|Z))")


def _clamp_int(value: Any, default: int, lo: int, hi: int) -> int:
    """Safely convert a scalar to int (rejecting bool) and clamp to [lo, hi]."""
    if isinstance(value, bool):
        return default
    try:
        num = int(value)
    except (TypeError, ValueError):
        return default
    if num < lo:
        return lo
    if num > hi:
        return hi
    return num


def _scrub_journal_line(raw_line: str, *, max_len: int = 200) -> str:
    """Redact client IP:port, HTTP query strings, and secret patterns from a log line."""
    from botex.tools.security import mask_secrets

    scrubbed = _CLIENT_ADDR_RE.sub("[client]", raw_line.strip())
    scrubbed = _QUERY_STRING_IN_HTTP_RE.sub(r"\1", scrubbed)
    return mask_secrets(scrubbed)[:max_len]


def parse_journal_lines(
    lines: List[str],
    *,
    min_status: int = 400,
    path_prefix: str = "",
    contains: str = "",
    max_samples: int = 10,
    max_routes: int = 20,
    sample_max_len: int = 200,
) -> Dict[str, Any]:
    """Deterministically parse systemd journal lines into masked error & HTTP summaries."""
    from botex.tools.security import mask_secrets

    min_st = _clamp_int(min_status, 400, 100, 599)
    cap_samples = _clamp_int(max_samples, 10, 1, 20)
    cap_routes = _clamp_int(max_routes, 20, 1, 50)
    clean_prefix = str(path_prefix or "").strip()[:256]
    needle = str(contains or "").strip().lower()[:120]

    error_count = 0
    error_samples: List[str] = []
    error_seen: set[str] = set()

    chat_error_count = 0
    chat_error_samples: List[str] = []
    chat_seen: set[str] = set()

    matched_count = 0
    matched_lines: List[str] = []
    matched_seen: set[str] = set()

    http_4xx_count = 0
    http_5xx_count = 0
    auth_flow = {
        "gate_get": 0,
        "gate_post": 0,
        "http_401": 0,
        "http_403": 0,
    }
    route_buckets: Dict[tuple[str, str, int], Dict[str, Any]] = {}

    for raw_line in lines:
        ts_match = _ISO_TS_PREFIX_RE.match(raw_line)
        ts = ts_match.group(1) if ts_match else ""

        http_match = _HTTP_ACCESS_RE.search(raw_line)
        if http_match:
            method = http_match.group(1)
            path = http_match.group(2)
            status = int(http_match.group(3))

            if 400 <= status < 500:
                http_4xx_count += 1
            elif status >= 500:
                http_5xx_count += 1

            if method == "GET" and path == "/gate":
                auth_flow["gate_get"] += 1
            elif method == "POST" and path == "/api/auth/gate":
                auth_flow["gate_post"] += 1
            if status == 401:
                auth_flow["http_401"] += 1
            elif status == 403:
                auth_flow["http_403"] += 1

            if status >= min_st and (not clean_prefix or path.startswith(clean_prefix)):
                masked_path = mask_secrets(path)[:256]
                key = (method, masked_path, status)
                entry = route_buckets.get(key)
                if entry is None:
                    route_buckets[key] = {
                        "method": method,
                        "path": masked_path,
                        "status": status,
                        "count": 1,
                        "last_seen": ts,
                    }
                else:
                    entry["count"] += 1
                    if ts:
                        entry["last_seen"] = ts

        if any(marker in raw_line for marker in _JOURNAL_ERROR_MARKERS):
            error_count += 1
            cleaned = _scrub_journal_line(raw_line, max_len=sample_max_len)
            if cleaned and cleaned not in error_seen and len(error_samples) < cap_samples:
                error_seen.add(cleaned)
                error_samples.append(cleaned)

        if any(marker in raw_line for marker in _JOURNAL_CHAT_ERROR_MARKERS):
            chat_error_count += 1
            cleaned = _scrub_journal_line(raw_line, max_len=sample_max_len)
            if cleaned and cleaned not in chat_seen and len(chat_error_samples) < cap_samples:
                chat_seen.add(cleaned)
                chat_error_samples.append(cleaned)

        if needle and needle in raw_line.lower():
            matched_count += 1
            cleaned = _scrub_journal_line(raw_line, max_len=sample_max_len)
            if cleaned and cleaned not in matched_seen and len(matched_lines) < cap_samples:
                matched_seen.add(cleaned)
                matched_lines.append(cleaned)

    http_routes = sorted(
        route_buckets.values(),
        key=lambda r: (-int(r["count"]), int(r["status"]), str(r["path"])),
    )[:cap_routes]

    return {
        "error_count": error_count,
        "error_samples": error_samples,
        "chat_error_count": chat_error_count,
        "chat_error_samples": chat_error_samples,
        "http_4xx_count": http_4xx_count,
        "http_5xx_count": http_5xx_count,
        "auth_flow": auth_flow,
        "http_routes": http_routes,
        "matched_count": matched_count,
        "matched_lines": matched_lines,
    }


def collect_ops_log_digest(
    service: str = "botex-cloud",
    *,
    window_minutes: int = 30,
    min_status: int = 400,
    path_prefix: str = "",
    contains: str = "",
    max_samples: int = 10,
    max_scan_lines: int = 1000,
) -> Dict[str, Any]:
    """Read-only, secret-masked live systemd journal digest (HTTP routes + tracebacks)."""
    norm_service = str(service or "botex-cloud").strip().lower()
    unit = _ALLOWED_JOURNAL_SERVICES.get(norm_service)
    if unit is None:
        return {
            "ok": False,
            "error": "INVALID_SERVICE",
            "allowed_services": sorted(_ALLOWED_JOURNAL_SERVICES),
        }

    win_m = _clamp_int(window_minutes, 30, 1, 720)
    min_st = _clamp_int(min_status, 400, 100, 599)
    cap_samples = _clamp_int(max_samples, 10, 1, 20)
    cap_lines = _clamp_int(max_scan_lines, 1000, 50, 4000)

    unavailable: Dict[str, Any] = {
        "ok": True,
        "available": False,
        "service": unit,
        "window_minutes": win_m,
        "min_status": min_st,
        "lines_scanned": 0,
        "error_count": 0,
        "error_samples": [],
        "chat_error_count": 0,
        "chat_error_samples": [],
        "http_4xx_count": 0,
        "http_5xx_count": 0,
        "auth_flow": {"gate_get": 0, "gate_post": 0, "http_401": 0, "http_403": 0},
        "http_routes": [],
        "matched_count": 0,
        "matched_lines": [],
    }
    try:
        proc = subprocess.run(
            [
                "journalctl",
                "-u",
                unit,
                "--since",
                f"{win_m} minutes ago",
                "--output=short-iso",
                "--no-pager",
                "-n",
                str(cap_lines),
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return unavailable

    if proc.returncode != 0:
        return unavailable

    lines = proc.stdout.splitlines()
    parsed = parse_journal_lines(
        lines,
        min_status=min_st,
        path_prefix=path_prefix,
        contains=contains,
        max_samples=cap_samples,
        max_routes=20,
        sample_max_len=200,
    )
    return {
        "ok": True,
        "available": True,
        "service": unit,
        "window_minutes": win_m,
        "min_status": min_st,
        "lines_scanned": len(lines),
        **parsed,
    }


def check_journal_errors(
    service_name: str = "botex-cloud.service",
    *,
    window_hours: int = 12,
    max_samples: int = 5,
) -> Dict[str, Any]:
    """Scan recent systemd journal lines for tracebacks/errors (read-only, masked)."""
    norm_service = str(service_name or "botex-cloud.service").strip().lower()
    unit = _ALLOWED_JOURNAL_SERVICES.get(norm_service)
    win_h = _clamp_int(window_hours, 12, 1, 168)
    cap_samples = _clamp_int(max_samples, 5, 1, 20)

    _unavailable = {
        "available": False,
        "error_count": 0,
        "samples": [],
        "chat_error_count": 0,
        "chat_error_samples": [],
        "http_4xx_count": 0,
        "http_5xx_count": 0,
        "http_5xx_routes": [],
    }
    if unit is None:
        return dict(_unavailable)

    try:
        proc = subprocess.run(
            [
                "journalctl",
                "-u",
                unit,
                "--since",
                f"{win_h} hours ago",
                "--no-pager",
                "-n",
                "400",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return dict(_unavailable)

    if proc.returncode != 0:
        return dict(_unavailable)

    parsed = parse_journal_lines(
        proc.stdout.splitlines(),
        min_status=500,
        max_samples=cap_samples,
        max_routes=5,
        sample_max_len=160,
    )
    return {
        "available": True,
        "error_count": parsed["error_count"],
        "samples": parsed["error_samples"],
        "chat_error_count": parsed["chat_error_count"],
        "chat_error_samples": parsed["chat_error_samples"],
        "http_4xx_count": parsed["http_4xx_count"],
        "http_5xx_count": parsed["http_5xx_count"],
        "http_5xx_routes": parsed["http_routes"],
    }


def _collect_memory_reconciliation(workspace_dir: str) -> Dict[str, Any]:
    """Run deterministic post-deploy memory reconciliation when a deploy window is set."""
    prev_sha = os.environ.get("BOTEX_DEPLOY_PREV_SHA", "").strip()
    head_sha = os.environ.get("BOTEX_DEPLOY_HEAD_SHA", "").strip()
    if not prev_sha or not head_sha:
        pending_count = 0
        overdue_count = 0
        dropped_count = 0
        try:
            from botex.ops.memory_reconciliation import load_queue

            q = load_queue(workspace_dir)
            metrics = q.get("metrics") or {}
            pending_count = int(metrics.get("pending_count") or 0)
            overdue_count = int(metrics.get("overdue_count") or 0)
            dropped_count = int(metrics.get("dropped_count") or 0)
        except Exception as exc:
            logger.warning("ops-sentinel skipped-window queue read failed: %s", type(exc).__name__)
        return {
            "ok": False,
            "state": "skipped",
            "skipped": "no_deploy_window",
            "pending_count": pending_count,
            "added_count": 0,
            "overdue_count": overdue_count,
            "dropped_count": dropped_count,
            "items": [],
        }
    try:
        from botex.ops.memory_reconciliation import load_queue, reconcile_deploy_memory

        res = reconcile_deploy_memory(workspace_dir, prev_sha, head_sha, project="botex")
        if not res.get("ok"):
            return {
                "ok": False,
                "state": "error",
                "error": str(res.get("error") or "reconciliation_failed")[:200],
                "pending_count": int(res.get("pending_count") or 0),
                "added_count": int(res.get("entries_added") or 0),
                "overdue_count": int(res.get("overdue_count") or 0),
                "items": [],
            }
        items: List[Dict[str, str]] = []
        try:
            q = load_queue(workspace_dir)
            pending = [e for e in (q.get("entries") or []) if e.get("status") == "pending"]
            for e in pending[:5]:
                items.append(
                    {
                        "memory_id": str(e.get("memory_id") or ""),
                        "classification": str(e.get("classification") or ""),
                    }
                )
        except Exception:
            items = []
        return {
            "ok": True,
            "state": "ok",
            "pending_count": int(res.get("pending_count") or 0),
            "added_count": int(res.get("entries_added") or 0),
            "overdue_count": int(res.get("overdue_count") or 0),
            "items": items,
        }
    except Exception as exc:
        logger.warning("ops-sentinel memory reconciliation failed: %s", type(exc).__name__)
        return {
            "ok": False,
            "state": "error",
            "error": type(exc).__name__,
            "pending_count": 0,
            "added_count": 0,
            "overdue_count": 0,
            "items": [],
        }


def build_sentinel_status_markdown(report: Dict[str, Any]) -> str:
    """Render a compact, deterministic status report for the Memory Vault."""
    status = report.get("overall_status", "UNKNOWN")
    checked_at = report.get("checked_at_utc", "")
    stale_after = report.get("stale_after_utc", "")
    drift = report.get("deploy_drift") or {}
    prov = report.get("providers") or {}
    swarm = report.get("swarm") or {}
    degraded = report.get("degraded_checks") or []

    lines = [
        f"# Ops Sentinel Status: {status}",
        "",
        f"- **Checked at (UTC):** `{checked_at}`",
        f"- **Stale after (UTC):** `{stale_after}`",
        f"- **Degraded checks:** {', '.join(degraded) if degraded else 'none'}",
        "",
        "## Deploy Drift",
        f"- `HEAD`: `{drift.get('head') or 'unknown'}` | `origin/main`: `{drift.get('origin_main') or 'n/a'}` | in_sync: `{drift.get('in_sync')}`",
        "",
        "## Providers & Recent Runs (12h)",
        f"- Configured: {', '.join(prov.get('configured_providers') or []) or 'none'}",
        f"- Missing auth: {', '.join(prov.get('missing_auth_providers') or []) or 'none'}",
        f"- Recent runs: `{prov.get('recent_runs', 0)}`",
    ]
    err_map = prov.get("recent_errors_by_provider") or {}
    if err_map:
        err_str = ", ".join(f"{k}={v}" for k, v in sorted(err_map.items()))
        lines.append(f"- Recent API/timeout errors: `{err_str}`")
    else:
        lines.append("- Recent API/timeout errors: `0`")

    catalog_drift = report.get("catalog_drift") or {}
    try:
        drifted_models = int(catalog_drift.get("drifted") or 0)
    except (TypeError, ValueError):
        drifted_models = 0
    if drifted_models > 0:
        lines.append(
            f"- Catalog drift (configured models absent upstream): `drift={drifted_models}`"
        )

    attr = prov.get("attribution")
    if isinstance(attr, dict) and int(attr.get("runs") or 0) > 0:
        lines.extend(
            [
                "",
                "## Provider Attribution",
                f"- Runs: `{int(attr.get('runs') or 0)}` | DONE rate: `{attr.get('done_rate', 0.0)}`",
                f"- Chains: `{int(attr.get('fallback_chains') or 0)}` | multi-attempt rate: `{attr.get('multi_attempt_rate', 0.0)}`",
                f"- Throttle observed: `{int(attr.get('throttle_observed_count') or 0)}` | quota unknown ratio: `{attr.get('quota_unknown_ratio', 0.0)}`",
                f"- Estimated cost: `${attr.get('cost_usd', 0.0)}` | tokens: `{int(attr.get('total_tokens') or 0)}`",
            ]
        )
        for row in (attr.get("top_provider_failures") or [])[:3]:
            if int(row.get("failure_count") or 0) > 0:
                lines.append(
                    f"  - `{row.get('provider')}/{row.get('model')}`: fail={int(row.get('failure_count') or 0)}"
                )

    lines.extend(
        [
            "",
            "## Swarm Hygiene",
            f"- Registered bots: `{swarm.get('registered_bots', 0)}` | Active leases: `{swarm.get('active_leases', 0)}`",
        ]
    )

    journal = report.get("journal") or {}
    if journal.get("available"):
        lines.extend(
            [
                "",
                "## Journal Errors (12h)",
                f"- Matched error/traceback lines: `{journal.get('error_count', 0)}`",
                f"- HTTP status counts: `4xx={journal.get('http_4xx_count', 0)}` | `5xx={journal.get('http_5xx_count', 0)}`",
            ]
        )
        for sample in journal.get("samples") or []:
            lines.append(f"  - `{sample}`")
        for route in journal.get("http_5xx_routes") or []:
            lines.append(
                f"  - `HTTP {route.get('status')} {route.get('method')} {route.get('path')}` x{route.get('count', 1)}"
            )
        if int(journal.get("chat_error_count") or 0) > 0:
            lines.extend(
                [
                    "",
                    "## Chat Mode Errors (12h)",
                    f"- Matched chat error lines: `{journal.get('chat_error_count', 0)}`",
                ]
            )
            for sample in journal.get("chat_error_samples") or []:
                lines.append(f"  - `{sample}`")

    rec = report.get("memory_reconciliation")
    if isinstance(rec, dict):
        rec_state = str(rec.get("state") or "skipped")
        lines.extend(
            [
                "",
                "## Memory Reconciliation",
                f"- `memory_reconciliation: pending={int(rec.get('pending_count') or 0)} "
                f"added={int(rec.get('added_count') or 0)} "
                f"overdue={int(rec.get('overdue_count') or 0)} state={rec_state}`",
            ]
        )
        for item in (rec.get("items") or [])[:5]:
            lines.append(f"  - `{item.get('memory_id')}` [{item.get('classification')}]")

    return "\n".join(lines) + "\n"


def run_ops_sentinel(
    workspace_dir: str = ".",
    *,
    db_path: Optional[Path] = None,
    cfg: Optional[Dict[str, Any]] = None,
    save_to_vault: bool = True,
    refresh_brief: bool = True,
) -> Dict[str, Any]:
    """Execute one Ops Sentinel health cycle (idempotent, read-only on repo)."""
    from botex import memory as _memory
    from botex.core.swarm_store import upsert_bot_brief
    from botex.tools.security import mask_secrets

    now = datetime.now(timezone.utc)
    stale_after = now + timedelta(seconds=OPS_SENTINEL_INTERVAL_S)

    reg = ensure_ops_sentinel_registered(db_path=db_path)
    drift = check_deploy_drift(workspace_dir)
    providers = check_providers_and_recent_errors(cfg=cfg)
    swarm = check_swarm_hygiene(db_path=db_path)
    journal = check_journal_errors()
    catalog_drift = check_catalog_drift()
    try:
        memory_reconciliation = _collect_memory_reconciliation(workspace_dir)
    except Exception as exc:
        logger.warning("ops-sentinel memory reconciliation error: %s", type(exc).__name__)
        memory_reconciliation = {
            "ok": False,
            "state": "error",
            "error": type(exc).__name__,
            "pending_count": 0,
            "added_count": 0,
            "overdue_count": 0,
            "items": [],
        }

    degraded: List[str] = []
    if not drift.get("in_sync"):
        degraded.append("deploy_drift")
    if providers.get("recent_errors_by_provider"):
        degraded.append("provider_errors")
    if journal.get("available") and int(journal.get("error_count") or 0) > 0:
        degraded.append("journal_errors")
    if journal.get("available") and int(journal.get("http_5xx_count") or 0) > 0:
        degraded.append("journal_http_5xx")
    if memory_reconciliation.get("state") == "error":
        degraded.append("memory_reconciliation_error")

    overall_status = "DEGRADED" if degraded else "HEALTHY"
    report: Dict[str, Any] = {
        "ok": True,
        "bot_slug": OPS_SENTINEL_SLUG,
        "overall_status": overall_status,
        "degraded_checks": degraded,
        "checked_at_utc": now.isoformat(),
        "stale_after_utc": stale_after.isoformat(),
        "deploy_drift": drift,
        "providers": providers,
        "swarm": swarm,
        "journal": journal,
        "catalog_drift": catalog_drift,
        "memory_reconciliation": memory_reconciliation,
        "registered": bool(reg.get("ok")),
    }

    body = mask_secrets(build_sentinel_status_markdown(report))
    if save_to_vault:
        try:
            save_res = _memory.save_memory(
                title="Ops Sentinel Status",
                content=body,
                kind="fact",
                tags=["ops", OPS_SENTINEL_SLUG, "health", "providers"],
                scope="global",
                project=OPS_SENTINEL_NAMESPACE,
                workspace_dir=str(workspace_dir),
                memory_id=OPS_SENTINEL_MEMORY_ID,
            )
            report["memory_id"] = save_res.get("memory_id") or OPS_SENTINEL_MEMORY_ID
        except Exception as exc:
            logger.warning("ops-sentinel vault save failed: %s", type(exc).__name__)
            report["vault_error"] = type(exc).__name__
        if memory_reconciliation.get("state") == "ok":
            try:
                from botex.ops.memory_reconciliation import (
                    QUEUE_VAULT_MEMORY_ID,
                    QUEUE_VAULT_PROJECT,
                    QUEUE_VAULT_SCOPE,
                    QUEUE_VAULT_TAGS,
                    QUEUE_VAULT_TITLE,
                    load_queue,
                    render_queue_vault_markdown,
                )

                queue_body = mask_secrets(render_queue_vault_markdown(load_queue(workspace_dir)))
                _memory.save_memory(
                    title=QUEUE_VAULT_TITLE,
                    content=queue_body,
                    kind="context",
                    tags=list(QUEUE_VAULT_TAGS),
                    scope=QUEUE_VAULT_SCOPE,
                    project=QUEUE_VAULT_PROJECT,
                    workspace_dir=str(workspace_dir),
                    memory_id=QUEUE_VAULT_MEMORY_ID,
                )
            except Exception as exc:
                logger.warning(
                    "ops-sentinel reconciliation vault save failed: %s", type(exc).__name__
                )

    if refresh_brief:
        try:
            drifted_models = int((catalog_drift or {}).get("drifted") or 0)
        except (TypeError, ValueError):
            drifted_models = 0
        drift_seg = f"drifted_models={drifted_models}; " if drifted_models > 0 else ""
        brief_text = (
            f"Ops Sentinel ({overall_status} @ {now.strftime('%Y-%m-%d %H:%M UTC')}). "
            f"HEAD={drift.get('head') or '?'} (in_sync={drift.get('in_sync')}); "
            f"providers_ok={len(providers.get('configured_providers') or [])}; "
            f"recent_12h_errors={sum((providers.get('recent_errors_by_provider') or {}).values())}; "
            f"{drift_seg}"
            f"journal_errors={journal.get('error_count', 0)}; "
            f"chat_errors={journal.get('chat_error_count', 0)}; "
            f"http_4xx={journal.get('http_4xx_count', 0)}; "
            f"http_5xx={journal.get('http_5xx_count', 0)}; "
            f"memory_reconciliation: pending={int(memory_reconciliation.get('pending_count') or 0)} "
            f"added={int(memory_reconciliation.get('added_count') or 0)} "
            f"overdue={int(memory_reconciliation.get('overdue_count') or 0)} "
            f"state={memory_reconciliation.get('state') or 'skipped'}. "
            f"Consult bot_consult('ops-sentinel', ...) or read vault note '{OPS_SENTINEL_MEMORY_ID}'."
        )
        try:
            upsert_bot_brief(
                slug=OPS_SENTINEL_SLUG,
                content=mask_secrets(brief_text),
                author="curator",
                db_path=db_path,
            )
        except Exception as exc:
            logger.warning("ops-sentinel brief upsert failed: %s", type(exc).__name__)

    return report


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run BoteX Ops Sentinel health check.")
    parser.add_argument("--workspace", default=".", help="Workspace directory")
    parser.add_argument("--no-vault", action="store_true", help="Skip saving to Memory Vault")
    args = parser.parse_args(argv)

    result = run_ops_sentinel(
        workspace_dir=args.workspace,
        save_to_vault=not args.no_vault,
    )
    status_map = {"HEALTHY": "HEALTHY", "DEGRADED": "DEGRADED"}
    safe_summary = {
        "ok": bool(result.get("ok")),
        "bot_slug": OPS_SENTINEL_SLUG,
        "overall_status": status_map.get(str(result.get("overall_status") or ""), "UNKNOWN"),
        "degraded_count": len(result.get("degraded_checks") or []),
        "registered": bool(result.get("registered")),
    }
    print(json.dumps(safe_summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
