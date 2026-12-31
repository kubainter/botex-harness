# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""System, telemetry, and catalog routes."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Query, Response

import server as botex_server
from botex import __version__ as _BOTEX_VERSION
from botex.catalog import DEFAULT_TTL_HOURS
from botex.server import server_cloud as sc

router = APIRouter()


# ---------------------------------------------------------------------------
# REST Endpoints: Health & Wallet
# ---------------------------------------------------------------------------


# Test hook: when None the default <project>/.botex/catalog_drift.json is used.
_CATALOG_DRIFT_REPORT_PATH: Optional[Path] = None

# Reports older than this are treated as absent — Night-Pulse is expected to
# refresh the drift report at least daily.
_CATALOG_DRIFT_STALE_S = 48 * 3600.0


def _catalog_drift_report_file() -> Path:
    if sc._CATALOG_DRIFT_REPORT_PATH is not None:
        return Path(sc._CATALOG_DRIFT_REPORT_PATH)
    try:
        from botex.ops import maintenance as _maintenance

        return _maintenance.catalog_drift_report_path()
    except Exception:
        return Path(sc._root_dir) / ".botex" / "catalog_drift.json"


def _catalog_drift_health() -> Dict[str, Any]:
    """Compact bounded summary of the persisted Night-Pulse drift report. Never raises."""
    try:
        path = sc._catalog_drift_report_file()
        if not path.exists():
            return {"status": "unknown"}
        report = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(report, dict):
            return {"status": "error"}
        generated_at = float(report.get("generated_at") or 0.0)
        if generated_at <= 0.0 or (time.time() - generated_at) > sc._CATALOG_DRIFT_STALE_S:
            return {"status": "unknown"}

        per_provider: Dict[str, int] = {}
        drifted_ids: List[str] = []
        drift_entries = report.get("drift")
        if isinstance(drift_entries, list):
            for entry in drift_entries:
                if not isinstance(entry, dict) or entry.get("present_in_catalog") is not False:
                    continue
                prov = str(entry.get("provider") or "")
                mid = str(entry.get("model_id") or "")
                per_provider[prov] = per_provider.get(prov, 0) + 1
                if len(drifted_ids) < 10:
                    drifted_ids.append(f"{prov}:{mid}")

        sync_results = report.get("sync")
        try:
            from botex.ops import maintenance as _maintenance

            providers_ok, sync_errors = _maintenance.count_provider_evidence(sync_results)
        except Exception:
            sync_errors = 0
            providers_ok = 0
            if isinstance(sync_results, dict):
                for s in sync_results.values():
                    if not isinstance(s, dict):
                        continue
                    if s.get("status") == "error":
                        sync_errors += 1
                    elif s.get("status") == "ok":
                        providers_ok += 1

        # Positive-evidence surfacing: a report whose sync section carries no
        # successful provider must be distinguishable from a healthy one — a
        # bare status=ok with sync_errors=0 is false green otherwise. Count-only.
        return {
            "status": "ok",
            "generated_at": generated_at,
            "drifted": sum(per_provider.values()),
            "per_provider": per_provider,
            "drifted_ids": drifted_ids,
            "sync_errors": sync_errors,
            "providers_ok": providers_ok,
            "no_evidence": providers_ok == 0,
        }
    except Exception:
        return {"status": "unknown"}


@router.get("/api/health")
async def get_health() -> Dict[str, Any]:
    """Health check for container probes (anonymous only for direct loopback; see CloudAuthMiddleware)."""
    now = time.time()
    return {
        "status": "healthy",
        "version": _BOTEX_VERSION,
        "uptime_s": round(now - sc.START_TIME, 2),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "catalog_drift": sc._catalog_drift_health(),
    }


@router.get("/api/wallet")
async def get_wallet(
    provider: str = Query(default="openrouter"),
    force_refresh: bool = Query(default=False),
) -> Dict[str, Any]:
    """Unified balance, credit quota, and usage endpoint."""
    info = await sc.default_wallet_service.get_credits_async(
        provider=provider, force_refresh=force_refresh
    )
    return {
        "supported": info.supported,
        "provider": info.provider,
        "balance_usd": info.balance_usd,
        "usage_usd": info.usage_usd,
        "spend_usd": info.spend_usd if info.spend_usd is not None else info.usage_usd,
        "limit_usd": info.limit_usd,
        "limit_remaining_usd": info.limit_remaining_usd,
        "remaining_usd": (
            info.limit_remaining_usd if info.limit_remaining_usd is not None else info.balance_usd
        ),
        "resets_at": info.resets_at,
        "free_model_daily_requests": info.free_model_daily_requests,
        "is_free_tier": info.is_free_tier,
        "label": info.label,
        "error": info.error,
        "units": getattr(info, "units", "usd") or "usd",
        "quota_windows": list(getattr(info, "quota_windows", ())) or [],
    }


@router.get("/api/key/status")
async def get_key_status(
    provider: str = Query(default="openrouter"),
    force_refresh: bool = Query(default=False),
) -> Dict[str, Any]:
    """Detailed live API key status and budget telemetry endpoint."""
    return await sc.default_wallet_service.get_key_status_async(
        provider=provider, force_refresh=force_refresh
    )


@router.get("/api/rate_limits")
async def get_rate_limits() -> Dict[str, Any]:
    """Live provider rate limits, available bucket tokens, and cooldowns."""
    return sc.get_rate_limiter().stats()


@router.get("/api/analytics")
async def get_analytics(
    period: str = Query(default="week"),
    workspace_dir: str = Query(default=""),
) -> Dict[str, Any]:
    """Aggregated run telemetry: totals, per-model stats, daily series, recent runs."""
    days = {"week": 7, "month": 30, "all": None}.get(period, 7)
    ws = sc.resolve_workspace(workspace_dir)
    stats = await asyncio.to_thread(sc._load_and_aggregate_analytics_sync, days)
    digest = await asyncio.to_thread(sc._find_latest_digest, ws)
    return {"period": period, "days": days, **stats, "latest_digest": digest}


@router.post("/api/analytics/digest")
async def trigger_analytics_digest(
    provider: str = Query(default=""),
    model: str = Query(default=""),
    days: int = Query(default=1, ge=1, le=30),
    workspace_dir: str = Query(default=""),
) -> Dict[str, Any]:
    """Manually generate a local-LLM analytics digest and persist it to Memory."""
    ws = sc.resolve_workspace(workspace_dir)
    return await sc._generate_analytics_digest(ws, provider=provider, model=model, days=days)


@router.get("/api/models")
async def get_models(
    response: Response,
    provider: Optional[str] = Query(default=None),
    force_refresh: bool = Query(default=False),
) -> List[Dict[str, Any]]:
    """Return consolidated model catalog across configured providers (openrouter, openrouter-free, nvidia, ollama, google, groq, cloudflare)."""
    if provider and provider.strip():
        norm_prov, _ = sc.resolve_provider(provider.strip())
        providers_seq = (norm_prov.lower(),)
    else:
        providers_seq = (
            "openrouter",
            "openrouter-free",
            "nvidia",
            "ollama",
            "google",
            "groq",
            "cloudflare",
        )
    cfg = botex_server.load_config() if force_refresh else sc._cfg
    models = await asyncio.to_thread(
        sc.get_consolidated_models,
        providers=providers_seq,
        config=cfg,
        force_refresh=force_refresh,
    )
    # Freshness signal for the PWA: the persistent provider-metadata cache
    # (shared by the model catalog and the pricing guardrail) is the truthful
    # "last successful fetch". Stale means both the idle warmup and the lazy
    # request-time refresh failed — a real egress degradation.
    try:
        catalog_path = sc.catalog_cache_file()
        fetched_at = catalog_path.stat().st_mtime if catalog_path.exists() else 0.0
    except OSError:
        fetched_at = 0.0
    age_s = max(0.0, datetime.now(timezone.utc).timestamp() - fetched_at)
    response.headers["X-Catalog-Fetched-At"] = str(int(fetched_at))
    response.headers["X-Catalog-Age-Seconds"] = str(int(age_s))
    response.headers["X-Catalog-Stale"] = (
        "true" if fetched_at <= 0.0 or age_s > DEFAULT_TTL_HOURS * 3600.0 else "false"
    )
    return models


@router.get("/api/recipes")
async def get_recipes() -> List[Dict[str, Any]]:
    """Return available recipes with metadata."""
    from botex.recipes import list_recipes, load_recipe_metadata

    results = []
    for r in list_recipes():
        meta = load_recipe_metadata(r)
        results.append(
            {
                "name": r,
                "preferred_tier": meta.get("preferred_tier", "standard"),
                "weights": meta.get("weights", {}),
            }
        )
    return results


@router.get("/api/models/recommended")
async def get_recommended_models_endpoint(
    task_type: str = Query(default="coding"),
    limit: int = Query(default=5),
    tier: str = Query(default="auto"),
    recipe: Optional[str] = Query(default=None),
    include_free: bool = Query(default=False),
) -> List[Dict[str, Any]]:
    """Return dynamic model recommendations based on task, tier, recipe and benchmarks."""
    from botex.benchmarks import get_recommended_models

    return await asyncio.to_thread(
        get_recommended_models,
        task_type=task_type,
        limit=limit,
        tier=tier,
        recipe=recipe,
        include_free=include_free,
    )
