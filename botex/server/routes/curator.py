# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Curator, truth-proposal, and learning routes."""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel

from botex.config import MCP_CLIENT_ORIGIN
from botex.memory import list_memories
from botex.server import server_cloud as sc
from botex.server._scrub import mask_secrets_recursive

router = APIRouter()


class CuratorRunRequest(BaseModel):
    workspace_dir: str = "."
    scope: str = "all"
    force: bool = False
    model_override: Optional[str] = None
    notify_telegram: Optional[bool] = None


class TruthProposalDecideRequest(BaseModel):
    decision: Literal["accept", "reject"]
    workspace_dir: str = "."


class TruthProposalSeedRequest(BaseModel):
    workspace_dir: str = "."
    scope: str = "all"


# ---------------------------------------------------------------------------
# Knowledge Graph Curator Endpoints (Option A, Zero Recipe Pollution)
# ---------------------------------------------------------------------------


@router.get("/api/curator/status")
async def get_curator_status_endpoint(
    workspace_dir: str = Query(default="."),
) -> Dict[str, Any]:
    """Retrieve the latest knowledge graph curator audit status and beacon health."""
    from botex.curator import get_curator_status

    ws = sc.resolve_workspace(workspace_dir)
    res = get_curator_status(workspace_dir=ws)
    return mask_secrets_recursive(res)


@router.post("/api/curator/run")
async def trigger_curator_run_endpoint(
    req: Optional[CuratorRunRequest] = None,
) -> Dict[str, Any]:
    """Trigger an autonomous knowledge graph curation cycle with multi-tier LLM fallback."""
    from botex.curator import run_curation_async

    body = req or sc.CuratorRunRequest()
    ws = sc.resolve_workspace(body.workspace_dir)
    res = await run_curation_async(
        workspace_dir=ws,
        scope=body.scope,
        force=body.force,
        model_override=body.model_override,
        notify_telegram=body.notify_telegram,
        max_batches=1,
    )
    return mask_secrets_recursive(res)


# ---------------------------------------------------------------------------
# Compiled-Truth Review Queue (human-in-the-loop proposals)
# ---------------------------------------------------------------------------


@router.get("/api/truth-proposals")
async def list_truth_proposals_endpoint(
    status: str = Query(default="pending"),
    scope: str = Query(default="all"),
    workspace_dir: str = Query(default="."),
    limit: int = Query(default=200),
) -> Dict[str, Any]:
    """List compiled-truth review proposals (pending by default) across scopes."""
    from botex.memory import truth_proposals

    ws = sc.resolve_workspace(workspace_dir)
    res = await asyncio.to_thread(
        truth_proposals.list_proposals,
        workspace_dir=ws,
        scope=scope,
        status=status,
        limit=limit,
    )
    return mask_secrets_recursive(res)


@router.get("/api/truth-proposals/stats")
async def truth_proposals_stats_endpoint(
    scope: str = Query(default="all"),
    workspace_dir: str = Query(default="."),
) -> Dict[str, Any]:
    """Per-prompt-version accept/reject aggregation plus the autonomy gate state."""
    from botex.config import load_config
    from botex.memory import truth_proposals
    from botex.ops.curator.prompts import COMPILED_TRUTH_PROMPT_VERSION

    ws = sc.resolve_workspace(workspace_dir)
    stats = await asyncio.to_thread(truth_proposals.version_stats, workspace_dir=ws, scope=scope)
    try:
        curator_cfg = load_config().get("curator") or {}
    except Exception:
        curator_cfg = {}
    gate = await asyncio.to_thread(
        truth_proposals.evaluate_auto_gate,
        ws,
        scope,
        COMPILED_TRUTH_PROMPT_VERSION,
        int(curator_cfg.get("truth_auto_min_reviews", 10) or 10),
        float(curator_cfg.get("truth_auto_accept_rate", 0.8) or 0.8),
        float(curator_cfg.get("truth_auto_revoke_rate", 0.5) or 0.5),
    )
    stats["gate"] = gate
    return mask_secrets_recursive(stats)


@router.post("/api/truth-proposals/seed-legacy")
async def seed_legacy_truth_proposals_endpoint(body: TruthProposalSeedRequest) -> Dict[str, Any]:
    """Retro-seed review rows for notes already carrying curator-applied CT sections."""
    from botex.memory import truth_proposals

    ws = sc.resolve_workspace(body.workspace_dir)
    res = await asyncio.to_thread(truth_proposals.seed_legacy, workspace_dir=ws, scope=body.scope)
    return mask_secrets_recursive(res)


@router.post("/api/truth-proposals/{proposal_id}/decide")
async def decide_truth_proposal_endpoint(
    proposal_id: str, body: TruthProposalDecideRequest
) -> Dict[str, Any]:
    """Apply a human accept/reject decision; provenance comes from server context."""
    from botex.memory import truth_proposals

    ws = sc.resolve_workspace(body.workspace_dir)
    origin = sc._sanitize_mcp_client_origin(MCP_CLIENT_ORIGIN.get("")) or "cloud_api"
    res = await asyncio.to_thread(
        truth_proposals.decide_proposal,
        workspace_dir=ws,
        proposal_id=proposal_id,
        decision=body.decision,
        origin=origin,
    )
    if not res.get("ok"):
        detail = str(res.get("error") or "decision_failed")
        code = (
            status.HTTP_404_NOT_FOUND
            if "not found" in detail.lower()
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=code, detail="Truth proposal decision failed.")
    return mask_secrets_recursive(res)


# ---------------------------------------------------------------------------
# Self-Improvement Loop Telemetry (Layers A-C)
# ---------------------------------------------------------------------------


def _collect_learning_status_sync(ws: str) -> Dict[str, Any]:
    """Gather deterministic learning-loop telemetry for the resolved workspace."""
    from botex.curator import get_curator_status

    lessons_by_id: Dict[str, Dict[str, Any]] = {}
    for scope in ("local", "global"):
        res = list_memories(workspace_dir=ws, scope=scope, kind="lesson", status="all")
        for item in res.get("memories") or []:
            mid = str(item.get("id") or "")
            if mid and mid not in lessons_by_id:
                lessons_by_id[mid] = item

    counts = {"candidate": 0, "active": 0, "deprecated": 0, "superseded": 0}
    confidences: List[float] = []
    for item in lessons_by_id.values():
        status_key = str(item.get("status") or "").lower()
        if status_key in counts:
            counts[status_key] += 1
        conf_val = item.get("confidence")
        if isinstance(conf_val, (int, float)) and not isinstance(conf_val, bool):
            confidences.append(float(conf_val))
    counts["total"] = len(lessons_by_id)
    avg_confidence = round(sum(confidences) / len(confidences), 3) if confidences else None

    recent = sorted(
        lessons_by_id.values(),
        key=lambda it: (str(it.get("timestamp") or ""), str(it.get("id") or "")),
        reverse=True,
    )[:20]
    lesson_items = [
        {
            "memory_id": item.get("id"),
            "title": item.get("title"),
            "status": item.get("status"),
            "confidence": item.get("confidence"),
            "tags": item.get("tags") or [],
            "scope": item.get("scope"),
            "updated_at": item.get("timestamp") or "",
        }
        for item in recent
    ]

    proposals: List[Dict[str, Any]] = []
    proposals_root = Path(ws).resolve() / ".botex" / "proposals"
    if proposals_root.is_dir():
        seen_names: set = set()
        for sub in sorted(proposals_root.rglob("*")):
            if not sub.is_dir() or sub.name in seen_names:
                continue
            files = sorted(f.name for f in sub.iterdir() if f.is_file())
            if not files:
                continue
            seen_names.add(sub.name)
            latest_mtime = max(f.stat().st_mtime for f in sub.iterdir() if f.is_file())
            proposals.append(
                {
                    "name": sub.name,
                    "files": files,
                    "updated_at": datetime.fromtimestamp(latest_mtime, tz=timezone.utc).isoformat(),
                }
            )

    records = sc.load_analytics()
    shadow_counter: Counter = Counter()
    for rec in records:
        model = rec.get("shadow_recommended_model")
        if model:
            shadow_counter[
                (
                    str(rec.get("recipe") or ""),
                    str(rec.get("taxonomy") or ""),
                    str(model),
                )
            ] += 1
    shadow_recommendations = [
        {"recipe": recipe, "taxonomy": taxonomy, "model": model, "count": cnt}
        for (recipe, taxonomy, model), cnt in shadow_counter.most_common(10)
    ]

    curator_res = get_curator_status(workspace_dir=ws)

    return {
        "ok": True,
        "lessons": {
            "counts": counts,
            "avg_confidence": avg_confidence,
            "items": lesson_items,
        },
        "proposals": proposals,
        "ledger": {
            "runs_total": len(records),
            "runs_with_applied_lessons": sum(1 for r in records if r.get("applied_lessons")),
            "runs_with_applied_skills": sum(1 for r in records if r.get("applied_skills")),
            "runs_with_shadow_advice": sum(1 for r in records if r.get("shadow_recommended_model")),
            "shadow_recommendations": shadow_recommendations,
        },
        "curator": {
            "is_healthy": curator_res.get("is_healthy"),
            "last_run_timestamp": curator_res.get("last_run_timestamp"),
        },
    }


@router.get("/api/learning/status")
async def get_learning_status_endpoint(
    workspace_dir: str = Query(default="."),
) -> Dict[str, Any]:
    """Expose real self-improvement loop telemetry: lessons, proposals, ledger, curator."""
    ws = sc.resolve_workspace(workspace_dir)
    res = await asyncio.to_thread(sc._collect_learning_status_sync, ws)
    return mask_secrets_recursive(res)
