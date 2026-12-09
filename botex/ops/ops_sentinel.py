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
import json
import logging
import subprocess
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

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
    "domains": ["ops", "vps", "providers", "deploy", "health"],
    "preferred_harness": "botex",
    "mode": "readonly",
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
        status = str(rec.get("status") or "").upper()
        if status in {"API_ERROR", "REQUEST_TIMEOUT", "ERROR"}:
            prov = str(rec.get("provider") or "unknown")
            error_counts[prov] += 1
            fkind = str(rec.get("failure_kind") or status)
            failure_kinds[f"{prov}:{fkind}"] += 1

    return {
        "configured_providers": sorted(configured),
        "missing_auth_providers": sorted(missing_auth),
        "window_hours": window_hours,
        "recent_runs": total_recent_runs,
        "recent_errors_by_provider": dict(error_counts),
        "recent_failure_kinds": dict(failure_kinds),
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


_JOURNAL_ERROR_MARKERS = (
    "Traceback (most recent call last):",
    "ValidationError",
    "UnexpectedToolError",
    "CRITICAL:",
    "ERROR:",
)


def check_journal_errors(
    service_name: str = "botex-cloud.service",
    *,
    window_hours: int = 12,
    max_samples: int = 5,
) -> Dict[str, Any]:
    """Scan recent systemd journal lines for tracebacks/errors (read-only, masked)."""
    from botex.tools.security import mask_secrets

    try:
        proc = subprocess.run(
            [
                "journalctl",
                "-u",
                service_name,
                "--since",
                f"{int(window_hours)} hours ago",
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
        return {"available": False, "error_count": 0, "samples": []}

    if proc.returncode != 0:
        return {"available": False, "error_count": 0, "samples": []}

    matched: List[str] = []
    seen: set[str] = set()
    total_matches = 0
    for raw_line in proc.stdout.splitlines():
        if not any(marker in raw_line for marker in _JOURNAL_ERROR_MARKERS):
            continue
        total_matches += 1
        cleaned = mask_secrets(raw_line.strip())[:160]
        if cleaned and cleaned not in seen and len(matched) < max_samples:
            seen.add(cleaned)
            matched.append(cleaned)

    return {
        "available": True,
        "error_count": total_matches,
        "samples": matched,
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
            ]
        )
        for sample in journal.get("samples") or []:
            lines.append(f"  - `{sample}`")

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

    degraded: List[str] = []
    if not drift.get("in_sync"):
        degraded.append("deploy_drift")
    if providers.get("recent_errors_by_provider"):
        degraded.append("provider_errors")
    if journal.get("available") and int(journal.get("error_count") or 0) > 0:
        degraded.append("journal_errors")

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
                project="swarm",
                workspace_dir=str(workspace_dir),
                memory_id=OPS_SENTINEL_MEMORY_ID,
            )
            report["memory_id"] = save_res.get("memory_id") or OPS_SENTINEL_MEMORY_ID
        except Exception as exc:
            logger.warning("ops-sentinel vault save failed: %s", type(exc).__name__)
            report["vault_error"] = type(exc).__name__

    if refresh_brief:
        brief_text = (
            f"Ops Sentinel ({overall_status} @ {now.strftime('%Y-%m-%d %H:%M UTC')}). "
            f"HEAD={drift.get('head') or '?'} (in_sync={drift.get('in_sync')}); "
            f"providers_ok={len(providers.get('configured_providers') or [])}; "
            f"recent_12h_errors={sum((providers.get('recent_errors_by_provider') or {}).values())}; "
            f"journal_errors={journal.get('error_count', 0)}. "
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
