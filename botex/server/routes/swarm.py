# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Swarm coordination routes."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import math
import os
import re
import threading
import time
import uuid
from collections import OrderedDict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

import server as botex_server
from botex.core import work_orders
from botex.core.arena_runner import ArenaRunner
from botex.core.bot_router import AUTO_DISPATCH_ALLOWED_MODES, auto_dispatch_decision, triage_order
from botex.core.swarm_store import (
    _SWARM_LOCK,
    SWARM_SCHEMA_VERSION,
    create_arena_session,
    create_backlog_item,
    create_channel,
    delete_backlog_item,
    extend_arena_session,
    get_active_leases,
    get_backlog_item,
    get_bot,
    get_bot_brief,
    get_bot_specializations,
    get_channel,
    get_latest_arena_for_channel,
    get_swarm_store_conn,
    get_workspace_drift_state,
    list_arena_turns,
    list_backlog_items,
    list_bots,
    list_channels,
    list_host_harnesses,
    list_host_workspaces,
    list_stale_queued_orders,
    list_work_order_events,
    list_work_orders,
    pause_bot,
    post_channel_message,
    record_work_order_event,
    register_bot,
    resume_bot,
    sweep_expired_backlog_items,
    update_arena_session,
    update_backlog_item,
    update_work_order_status,
    upsert_bot_brief,
    upsert_host_lease,
    upsert_workspace_drift_state,
)
from botex.memory import read_memory
from botex.security import coerce_text, mask_secrets, sanitize_identifier, sanitize_origin_claim
from botex.server import server_cloud as sc
from botex.server._scrub import mask_secrets_recursive
from botex.server.arena_routing import (
    build_routing_input,
    clamp_turn_budget,
    classify_execution_failure,
    validate_arena_resume,
)

if TYPE_CHECKING:
    from botex.server.server_cloud import _EdgeSession

router = APIRouter()


class BotCreateRequest(BaseModel):
    slug: str = Field(..., min_length=1, max_length=128)
    namespace: str = Field(..., min_length=1, max_length=128)
    role_desc: str = Field(default="", max_length=500)
    instructions_path: str = Field(default="", max_length=512)
    status: str = "active"
    brief_budget_tokens: int = Field(default=250, ge=32, le=2000)


class BotBriefUpdateRequest(BaseModel):
    content: str = Field(..., max_length=16000)
    pinned: Optional[bool] = None


class SwarmLeaseRenewRequest(BaseModel):
    bot_slug: str = Field(..., min_length=1, max_length=128)
    host_id: str = Field(..., min_length=1, max_length=128)
    scope_path: str = Field(..., min_length=1, max_length=512)
    summary: str = Field(default="", max_length=1000)
    fencing_token: int = Field(default=0, ge=0)
    ttl_s: Optional[int] = Field(default=None, ge=1, le=86400)


class SwarmOrderFenceRequest(BaseModel):
    local_epoch: Optional[int] = Field(default=None, ge=0)
    expected_epoch: Optional[int] = Field(default=None, ge=0)
    bot_slug: str = Field(default="", max_length=128)
    host_id: str = Field(default="", max_length=128)
    scope_path: str = Field(default="", max_length=512)
    reason: str = Field(default="", max_length=500)
    status: str = Field(default="FENCED", max_length=64)


# ---------------------------------------------------------------------------
# REST Endpoints: Tethered Bots (Cloud Soul Registry & Briefs)
# ---------------------------------------------------------------------------


def _if_none_match_hits(header_val: Optional[str], etag: str) -> bool:
    """Return True when an ``If-None-Match`` header matches ``etag`` or ``*``."""
    if not header_val or not etag:
        return False
    target = etag.strip()
    for raw_part in header_val.split(","):
        token = raw_part.strip()
        if not token:
            continue
        if token == "*":
            return True
        if token.startswith("W/"):
            token = token[2:].strip()
        token = token.strip('"')
        if token == target:
            return True
    return False


def _parse_if_match(header_val: Optional[str]) -> Optional[str]:
    """Extract first entity-tag from ``If-Match`` (``None`` when absent or ``*``)."""
    raw = str(header_val or "").strip()
    if not raw or raw == "*":
        return None
    first = raw.split(",")[0].strip()
    if first == "*":
        return None
    if first.startswith("W/"):
        first = first[2:].strip()
    token = first.strip('"').strip()
    return token or None


async def _send_edge_brief_sync_safe(sess: sc._EdgeSession, payloads: List[Dict[str, Any]]) -> None:
    try:
        if sess.is_live():
            await sess.send_frame({"type": "brief_sync", "bots": payloads})
    except Exception:
        sc.logger.debug("Failed broadcasting brief_sync to edge session", exc_info=True)


def _fanout_edge_brief_sync(payloads: List[Dict[str, Any]]) -> None:
    if not sc._EDGE_SESSIONS or not payloads:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    for sess in list(sc._EDGE_SESSIONS.values()):
        if sess.is_live():
            sc._spawn_bg_task(sc._send_edge_brief_sync_safe(sess, payloads), loop=loop)


@router.get("/api/bots")
async def list_registered_bots(
    namespace: str = Query(default=""),
    status_filter: str = Query(default="", alias="status"),
) -> Dict[str, Any]:
    """List registered Tethered Bots and active lease count."""
    bots = await asyncio.to_thread(list_bots, namespace=namespace, status=status_filter)
    leases = await asyncio.to_thread(get_active_leases)
    return mask_secrets_recursive(
        {
            "ok": True,
            "schema_version": SWARM_SCHEMA_VERSION,
            "bots": bots,
            "active_leases_count": len(leases),
        }
    )


@router.post("/api/bots", status_code=status.HTTP_201_CREATED)
async def create_or_update_bot(body: BotCreateRequest) -> Dict[str, Any]:
    """Register or update a Tethered Bot identity in Cloud Soul store."""
    clean_slug = sanitize_identifier(body.slug)
    if not clean_slug:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid bot slug format.",
        )
    res = await asyncio.to_thread(
        register_bot,
        slug=clean_slug,
        namespace=body.namespace,
        role_desc=body.role_desc,
        instructions_path=body.instructions_path,
        status=body.status,
        brief_budget_tokens=body.brief_budget_tokens,
    )
    if not res.get("ok"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(res.get("error") or "Failed to register bot."),
        )
    if res.get("status") != "active":
        sc._fanout_edge_brief_sync([{"slug": res["slug"], "status": res["status"]}])
    sc._broadcast_swarm_event(
        "bot_status", {"slug": res.get("slug"), "status": res.get("status"), "bot": res}
    )
    return mask_secrets_recursive(res)


@router.get("/api/bots/{slug}")
async def get_bot_detail(slug: str) -> Dict[str, Any]:
    """Return a single bot definition along with active host leases."""
    clean_slug = sanitize_identifier(slug)
    if not clean_slug:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid bot slug format.",
        )
    bot = await asyncio.to_thread(get_bot, clean_slug)
    if bot is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Bot '{clean_slug}' not found.",
        )
    leases = await asyncio.to_thread(get_active_leases, bot_slug=clean_slug)
    return mask_secrets_recursive({"ok": True, "bot": bot, "leases": leases})


@router.get("/api/bots/{slug}/brief")
async def get_bot_brief_endpoint(
    slug: str,
    if_none_match: Optional[str] = Header(default=None, alias="If-None-Match"),
) -> Response:
    """Return cached domain brief for ``slug``, honoring ``If-None-Match`` -> 304."""
    clean_slug = sanitize_identifier(slug)
    if not clean_slug:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid bot slug format.",
        )
    bot = await asyncio.to_thread(get_bot, clean_slug)
    if bot is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Bot '{clean_slug}' not found.",
        )
    brief = await asyncio.to_thread(get_bot_brief, clean_slug)
    if brief is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Brief for bot '{clean_slug}' not found.",
        )
    etag = str(brief.get("etag") or "")
    etag_hdr = f'"{etag}"' if etag else ""
    if etag and sc._if_none_match_hits(if_none_match, etag):
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers={"ETag": etag_hdr})
    payload = mask_secrets_recursive(
        {
            "ok": True,
            "namespace": bot["namespace"],
            "role_desc": bot.get("role_desc", ""),
            **brief,
        }
    )
    return JSONResponse(content=payload, headers={"ETag": etag_hdr} if etag_hdr else {})


def _fanout_brief_result(res: Dict[str, Any]) -> None:
    """Broadcast updated active brief payload or tombstone to connected edge hosts."""
    bot_status = str(res.get("status") or "active").strip().lower()
    if bot_status == "active":
        sc._fanout_edge_brief_sync(
            [
                {
                    "slug": res["slug"],
                    "namespace": res["namespace"],
                    "role_desc": res.get("role_desc", ""),
                    "status": "active",
                    "etag": str(res.get("etag") or ""),
                    "fencing_epoch": res["fencing_epoch"],
                    "content": res["content"],
                    "updated_at": res["updated_at"],
                }
            ]
        )
    else:
        sc._fanout_edge_brief_sync([{"slug": res["slug"], "status": bot_status}])


class SwarmWatchPolicyUpdateRequest(BaseModel):
    enabled: Optional[bool] = None
    dnd: Optional[bool] = None
    delivery_mode: Optional[str] = None
    bystander_privacy: Optional[bool] = None
    quiet_hours_start: Optional[str] = None
    quiet_hours_end: Optional[str] = None
    rate_limit_seconds: Optional[int] = None
    allowed_kinds: Optional[List[str]] = None


@router.get("/api/swarm/watch/policy")
async def get_swarm_watch_policy_endpoint() -> Dict[str, Any]:
    """Return the shared Swarm Watch notification policy."""
    return {"ok": True, "policy": sc.get_swarm_watch_policy()}


@router.put("/api/swarm/watch/policy")
async def put_swarm_watch_policy_endpoint(
    body: SwarmWatchPolicyUpdateRequest,
) -> Dict[str, Any]:
    """Update the shared Swarm Watch notification policy and push to live Edge Daemons."""
    patch = body.model_dump(exclude_unset=True)
    policy = sc.save_swarm_watch_policy(patch)
    return {"ok": True, "policy": policy}


@router.put("/api/bots/{slug}/brief")
async def put_bot_brief_endpoint(
    slug: str,
    body: BotBriefUpdateRequest,
    if_match: Optional[str] = Header(default=None, alias="If-Match"),
) -> Response:
    """Validate, store, and push an updated domain brief for ``slug``."""
    clean_slug = sanitize_identifier(slug)
    if not clean_slug:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid bot slug format.",
        )
    res = await asyncio.to_thread(
        upsert_bot_brief,
        clean_slug,
        body.content,
        expected_etag=sc._parse_if_match(if_match),
        pinned=body.pinned,
        author="human",
    )
    if not res.get("ok"):
        err = str(res.get("error") or "")
        if err == "BOT_NOT_FOUND":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Bot '{clean_slug}' not found.",
            )
        if err in ("ETAG_MISMATCH", "CURATOR_SKIPPED_PINNED"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=mask_secrets_recursive(res),
            )
        if err in ("INJECTION_DETECTED", "BRIEF_TOO_LARGE"):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=mask_secrets_recursive(res),
            )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=err or "Failed to update brief.",
        )
    etag = str(res.get("etag") or "")
    etag_hdr = f'"{etag}"' if etag else ""
    sc._fanout_brief_result(res)
    return JSONResponse(
        content=mask_secrets_recursive(res),
        headers={"ETag": etag_hdr} if etag_hdr else {},
    )


@router.post("/api/bots/{slug}/brief/refresh")
async def refresh_bot_brief_endpoint(
    slug: str,
    force: bool = Query(default=False),
) -> Response:
    """Trigger immediate Background Brief Curator synthesis for ``slug``."""
    from botex.ops.curator import brief_curator

    clean_slug = sanitize_identifier(slug)
    if not clean_slug:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid bot slug format.",
        )
    if brief_curator.is_brief_curator_inflight(clean_slug):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"ok": False, "status": "already_running", "slug": clean_slug},
        )
    try:
        res = await brief_curator.refresh_bot_brief(clean_slug, force=force)
    except Exception:
        sc.logger.exception("brief refresh failed for bot %s", clean_slug)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Brief synthesis failed.",
        ) from None
    if res.get("ok"):
        etag = str(res.get("etag") or "")
        etag_hdr = f'"{etag}"' if etag else ""
        sc._fanout_brief_result(res)
        return JSONResponse(
            content=mask_secrets_recursive(res),
            headers={"ETag": etag_hdr} if etag_hdr else {},
        )
    err_code = str(res.get("error") or res.get("status") or "")
    if err_code == "BOT_NOT_FOUND":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Bot '{clean_slug}' not found.",
        )
    if err_code in ("BOT_INACTIVE", "CURATOR_SKIPPED_PINNED", "ETAG_MISMATCH", "already_running"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=mask_secrets_recursive(res),
        )
    if err_code == "llm_unavailable":
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=mask_secrets_recursive(res),
        )
    if err_code in ("INJECTION_DETECTED", "EMPTY_BRIEF", "INVALID_BRIEF", "BRIEF_TOO_LARGE"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=mask_secrets_recursive(res),
        )
    return JSONResponse(content=mask_secrets_recursive(res))


_VALID_FENCE_STATUSES: Dict[str, str] = {
    "FENCED": "FENCED",
    "HANDOFF": "HANDOFF",
    "STUCK": "STUCK",
    "BLOCKED": "BLOCKED",
}


def _fence_swarm_order_sync(
    order_id: str,
    req_epoch: int,
    *,
    bot_slug: str = "",
    host_id: str = "",
    scope_path: str = "",
    reason: str = "",
    next_status: str = "FENCED",
) -> Dict[str, Any]:
    clean_bot = sanitize_identifier(bot_slug) if bot_slug else ""
    clean_reason = coerce_text(mask_secrets(reason)).strip()
    clean_host = coerce_text(mask_secrets(host_id)).strip()
    clean_scope = coerce_text(mask_secrets(scope_path)).strip()
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = get_swarm_store_conn()
    with _SWARM_LOCK:
        if conn.in_transaction:
            conn.rollback()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            row = conn.execute(
                "SELECT order_id, bot_slug, epoch, status, payload_json"
                " FROM work_orders WHERE order_id = ?;",
                (order_id,),
            ).fetchone()
            remote_epoch = int(row["epoch"] or 0) if row is not None else 0
            if remote_epoch != req_epoch:
                conn.rollback()
                return {
                    "ok": False,
                    "error": "EPOCH_MISMATCH",
                    "status": "stale_epoch",
                    "order_id": order_id,
                    "remote_epoch": remote_epoch,
                    "local_epoch": req_epoch,
                }
            new_epoch = remote_epoch + 1
            effective_bot = clean_bot or (str(row["bot_slug"] or "") if row is not None else "")
            payload: Dict[str, Any] = {}
            if row is not None and row["payload_json"]:
                try:
                    parsed = json.loads(str(row["payload_json"]))
                    if isinstance(parsed, dict):
                        payload = parsed
                except json.JSONDecodeError:
                    payload = {}
            if clean_reason:
                payload["fence_reason"] = clean_reason
            if clean_host:
                payload["fenced_by_host"] = clean_host
            if clean_scope:
                payload["scope_path"] = clean_scope
            payload["fenced_at"] = now_iso
            payload_str = coerce_text(mask_secrets(json.dumps(payload, ensure_ascii=False)))

            if row is None:
                conn.execute(
                    "INSERT INTO work_orders"
                    " (order_id, bot_slug, epoch, status, payload_json, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?);",
                    (
                        order_id,
                        effective_bot,
                        new_epoch,
                        next_status,
                        payload_str,
                        now_iso,
                        now_iso,
                    ),
                )
            else:
                conn.execute(
                    "UPDATE work_orders"
                    " SET bot_slug = ?, epoch = ?, status = ?, payload_json = ?, updated_at = ?"
                    " WHERE order_id = ?;",
                    (effective_bot, new_epoch, next_status, payload_str, now_iso, order_id),
                )
            if effective_bot:
                conn.execute(
                    "UPDATE host_leases SET fencing_token = ?"
                    " WHERE bot_slug = ? AND fencing_token < ?;",
                    (new_epoch, effective_bot, new_epoch),
                )
            if clean_host and clean_scope:
                conn.execute(
                    "UPDATE host_leases SET fencing_token = ?"
                    " WHERE host_id = ? AND scope_path = ? AND fencing_token < ?;",
                    (new_epoch, clean_host, clean_scope, new_epoch),
                )
            elif clean_host and not effective_bot:
                conn.execute(
                    "UPDATE host_leases SET fencing_token = ?"
                    " WHERE host_id = ? AND fencing_token < ?;",
                    (new_epoch, clean_host, new_epoch),
                )
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
    return {
        "ok": True,
        "order_id": order_id,
        "bot_slug": effective_bot,
        "previous_epoch": remote_epoch,
        "fencing_epoch": new_epoch,
        "epoch": new_epoch,
        "status": next_status,
        "updated_at": now_iso,
    }


@router.post("/api/swarm/leases/renew")
async def renew_swarm_lease_endpoint(body: SwarmLeaseRenewRequest) -> Dict[str, Any]:
    """Acquire or renew a fenced host lease in ``swarm_store.db``."""
    res = await asyncio.to_thread(
        upsert_host_lease,
        body.bot_slug,
        body.host_id,
        body.scope_path,
        body.summary,
        fencing_token=body.fencing_token,
        ttl_s=body.ttl_s,
    )
    if not res.get("ok"):
        err_code = str(res.get("error") or res.get("status") or "")
        if err_code in ("stale_epoch", "lease_held", "bot_inactive"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=mask_secrets_recursive(res),
            )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=mask_secrets_recursive(res),
        )
    return mask_secrets_recursive(res)


@router.post("/api/swarm/orders/{order_id}/fence")
async def fence_swarm_order_endpoint(
    order_id: str,
    body: SwarmOrderFenceRequest,
) -> Dict[str, Any]:
    """Atomically increment work-order epoch after ``remote_epoch == local_epoch`` check."""
    clean_order = sanitize_identifier(order_id)
    if not clean_order or clean_order != str(order_id).strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid order_id format.",
        )
    if body.local_epoch is not None and body.expected_epoch is not None:
        if body.local_epoch != body.expected_epoch:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Conflicting local_epoch and expected_epoch values.",
            )
    if body.local_epoch is not None:
        req_epoch = body.local_epoch
    elif body.expected_epoch is not None:
        req_epoch = body.expected_epoch
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="local_epoch or expected_epoch is required.",
        )
    norm_status = sc._VALID_FENCE_STATUSES.get(str(body.status or "FENCED").strip().upper())
    if norm_status is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid fence status.",
        )

    res = await asyncio.to_thread(
        sc._fence_swarm_order_sync,
        clean_order,
        req_epoch,
        bot_slug=body.bot_slug,
        host_id=body.host_id,
        scope_path=body.scope_path,
        reason=body.reason,
        next_status=norm_status,
    )
    if not res.get("ok"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=mask_secrets_recursive(res),
        )
    sc._broadcast_swarm_event(
        "work_order_update",
        {
            "order_id": res.get("order_id"),
            "status": res.get("status"),
            "epoch": res.get("epoch"),
            "order": res,
        },
    )
    return mask_secrets_recursive(res)


_ALLOWED_EDGE_CONTROL_ACTIONS = frozenset(
    {"harness_pause", "harness_resume", "harness_cancel_task", "dispatch_work_order"}
)
_EDGE_CONTROL_ACTION_MAP: Dict[str, str] = {a: a for a in _ALLOWED_EDGE_CONTROL_ACTIONS}


def _sanitize_harness_spec(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if ":" in text:
        head, sep, tail = text.partition(":")
        if not sep or ":" in tail:
            return ""
        clean_head = sanitize_identifier(head)
        clean_tail = sanitize_identifier(tail)
        if (
            not clean_head
            or clean_head != head.strip()
            or not clean_tail
            or clean_tail != tail.strip()
        ):
            return ""
        return f"{clean_head}:{clean_tail}"
    clean = sanitize_identifier(text)
    return clean if clean == text else ""


_INITIAL_ORDER_STATUS_MAP: Dict[str, str] = {"QUEUED": "QUEUED"}


class SwarmOrderCreateRequest(BaseModel):
    order_id: str = Field(..., min_length=1, max_length=128)
    bot_slug: str = Field(default="", max_length=96)
    status: str = Field(default="QUEUED", max_length=32)
    host_id: str = Field(default="", max_length=128)
    fencing_token: str = Field(default="", max_length=256)
    auto_triage: bool = Field(default=False)
    payload: Dict[str, Any] = Field(default_factory=dict)


class SwarmOrderActionRequest(BaseModel):
    reason: str = Field(default="", max_length=512)
    fencing_epoch: Optional[int] = Field(default=None, ge=0)
    host_id: str = Field(default="", max_length=128)
    fencing_token: str = Field(default="", max_length=256)


class SwarmOrderDispatchRequest(BaseModel):
    host_id: str = Field(..., min_length=1, max_length=128)
    workspace_id: str = Field(..., min_length=1, max_length=160)
    harness_id: str = Field(..., min_length=1, max_length=96)
    fencing_token: str = Field(default="", max_length=256)


class SwarmOrderReconcileRequest(BaseModel):
    older_than_minutes: int = Field(default=60, ge=0)
    dry_run: bool = True
    include_all: bool = False


_BACKLOG_STATUS_MAP: Dict[str, str] = {
    "pending": "pending",
    "deferred": "deferred",
    "dispatched": "dispatched",
    "dismissed": "dismissed",
}


class BacklogItemCreateRequest(BaseModel):
    item_id: str = Field(default="", max_length=128)
    workspace_id: str = Field(default="", max_length=160)
    repo_hint: str = Field(default="", max_length=512)
    transcript_masked: str = Field(default="", max_length=8000)
    transcript: str = Field(default="", max_length=8000)
    parsed_work_order: Dict[str, Any] = Field(default_factory=dict)
    parsed_work_order_json: Optional[str] = Field(default=None, max_length=8192)
    status: str = Field(default="pending", max_length=32)
    expires_at: Optional[str] = Field(default=None, max_length=80)


class BacklogItemPatchRequest(BaseModel):
    workspace_id: Optional[str] = Field(default=None, max_length=160)
    repo_hint: Optional[str] = Field(default=None, max_length=512)
    transcript_masked: Optional[str] = Field(default=None, max_length=8000)
    transcript: Optional[str] = Field(default=None, max_length=8000)
    parsed_work_order: Optional[Dict[str, Any]] = None
    parsed_work_order_json: Optional[str] = Field(default=None, max_length=8192)
    status: Optional[str] = Field(default=None, max_length=32)
    expires_at: Optional[str] = Field(default=None, max_length=80)


async def dispatch_edge_control_frame(
    host_id: str,
    action: str,
    *,
    order_id: str,
    fencing_token: str,
    fencing_epoch: Optional[int] = None,
    workspace_id: Optional[str] = None,
    timeout_s: float = 5.0,
) -> Dict[str, Any]:
    """Dispatch an allowlisted typed control frame to an active Edge session."""
    clean_action = sc._EDGE_CONTROL_ACTION_MAP.get(str(action or "").strip().lower(), "")
    if not clean_action:
        return {"dispatched": False, "reason": "forbidden_control_action"}
    clean_host = coerce_text(mask_secrets(str(host_id or ""))).strip()
    if not clean_host:
        return {"dispatched": False, "reason": "no_host_assigned"}
    clean_ws = sanitize_identifier(str(workspace_id or "")) if workspace_id else ""
    session = sc._resolve_target_edge_session(clean_host, clean_ws) if clean_ws else None
    if session is None:
        session = sc._resolve_target_edge_session(clean_host, "")
    if session is None:
        return {"dispatched": False, "reason": "host_offline"}

    req_id = f"ctrl_{uuid.uuid4().hex[:12]}"
    frame: Dict[str, Any] = {
        "type": clean_action,
        "request_id": req_id,
        "order_id": order_id,
        "fencing_token": fencing_token,
    }
    if clean_ws:
        frame["workspace_id"] = clean_ws
    if fencing_epoch is not None:
        frame["fencing_epoch"] = int(fencing_epoch)

    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()
    session._pending[req_id] = fut
    try:
        await session.send_frame(frame, priority=0)
        reply = await asyncio.wait_for(fut, timeout=timeout_s)
        return {
            "dispatched": True,
            "request_id": req_id,
            "reply": mask_secrets_recursive(reply),
        }
    except asyncio.TimeoutError:
        return {"dispatched": True, "request_id": req_id, "reason": "ack_timeout"}
    except Exception as exc:
        return {"dispatched": False, "request_id": req_id, "reason": type(exc).__name__}
    finally:
        session._pending.pop(req_id, None)


async def dispatch_work_order_frame(
    host_id: str,
    *,
    workspace_id: str,
    order_id: str,
    fencing_token: str,
    fencing_epoch: Optional[int] = None,
    order_payload: Dict[str, Any],
    timeout_s: float = 5.0,
) -> Dict[str, Any]:
    """Send a downward ``dispatch_work_order`` control frame and await ``control_ack``/``control_nack``."""
    clean_host = coerce_text(mask_secrets(str(host_id or ""))).strip()
    if not clean_host:
        return {"dispatched": False, "ok": False, "reason": "no_host_assigned"}
    clean_ws = sanitize_identifier(str(workspace_id or ""))
    clean_order = sanitize_identifier(str(order_id or ""))
    if not clean_order:
        return {"dispatched": False, "ok": False, "reason": "invalid_order_id"}

    if not clean_ws:
        return {"dispatched": False, "ok": False, "reason": "workspace_id_required"}
    session = sc._resolve_target_edge_session(clean_host, clean_ws)
    if (
        session is None
        or not session.is_live()
        or sc._edge_token_store().is_revoked(session.token_record.jti)
    ):
        return {"dispatched": False, "ok": False, "reason": "host_offline"}

    masked_order = mask_secrets_recursive(dict(order_payload or {}))
    if isinstance(masked_order, dict):
        masked_order.pop("root", None)
    clean_token = coerce_text(mask_secrets(str(fencing_token or ""))).strip()
    req_id = f"ctrl_{uuid.uuid4().hex[:12]}"
    frame: Dict[str, Any] = {
        "type": "dispatch_work_order",
        "request_id": req_id,
        "order_id": clean_order,
        "workspace_id": clean_ws or session.workspace_id,
        "fencing_token": clean_token,
        "order": masked_order,
    }
    if fencing_epoch is not None:
        frame["fencing_epoch"] = int(fencing_epoch)
    if isinstance(masked_order, dict) and masked_order.get("harness_id"):
        frame["harness_id"] = masked_order["harness_id"]

    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()
    session._pending[req_id] = fut
    try:
        await session.send_frame(frame, priority=0)
        reply = await asyncio.wait_for(fut, timeout=timeout_s)
        masked_reply = mask_secrets_recursive(reply) if isinstance(reply, dict) else {}
        ack_ok = bool(
            isinstance(masked_reply, dict)
            and masked_reply.get("type") == "control_ack"
            and masked_reply.get("ok") is not False
        )
        return {
            "dispatched": True,
            "ok": ack_ok,
            "request_id": req_id,
            "reply": masked_reply,
        }
    except asyncio.TimeoutError:
        return {
            "dispatched": True,
            "ok": False,
            "request_id": req_id,
            "reason": "ack_timeout",
        }
    except Exception as exc:
        return {
            "dispatched": False,
            "ok": False,
            "request_id": req_id,
            "reason": type(exc).__name__,
        }
    finally:
        session._pending.pop(req_id, None)


def _raise_for_order_mutation_error(res: Dict[str, Any]) -> None:
    err_code = str(res.get("error") or res.get("reason") or "")
    if err_code == "ORDER_NOT_FOUND":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=mask_secrets_recursive(res),
        )
    if err_code in (
        "EPOCH_MISMATCH",
        "ORDER_EXISTS",
        "illegal_transition",
        "order_terminal",
        "paused_lease_frozen",
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=mask_secrets_recursive(res),
        )
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=mask_secrets_recursive(res),
    )


async def _transition_order_and_dispatch(
    order_id: str,
    target_status: str,
    control_action: str,
    body: Optional[SwarmOrderActionRequest],
) -> Dict[str, Any]:
    clean_order = sanitize_identifier(order_id)
    if not clean_order or clean_order != str(order_id).strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid order_id format.",
        )
    req = body or sc.SwarmOrderActionRequest()

    if target_status == "RUNNING":
        stored_order = await asyncio.to_thread(sc.get_work_order, clean_order)
        if not isinstance(stored_order, dict):
            sc._raise_for_order_mutation_error(
                {"ok": False, "error": "ORDER_NOT_FOUND", "order_id": clean_order}
            )
        current_status = str(stored_order.get("status") or "")
        try:
            current_epoch = int(stored_order.get("epoch") or 0)
        except (TypeError, ValueError):
            current_epoch = 0
        if req.fencing_epoch is not None and int(req.fencing_epoch) != current_epoch:
            sc._raise_for_order_mutation_error(
                {
                    "ok": False,
                    "error": "EPOCH_MISMATCH",
                    "order_id": clean_order,
                    "current_epoch": current_epoch,
                }
            )
        if current_status in work_orders.TERMINAL_STATUSES:
            sc._raise_for_order_mutation_error(
                {
                    "ok": False,
                    "status": current_status,
                    "reason": "order_terminal",
                    "order_id": clean_order,
                }
            )
        if not work_orders.can_transition(current_status, "RUNNING"):
            sc._raise_for_order_mutation_error(
                {
                    "ok": False,
                    "status": current_status,
                    "reason": "illegal_transition",
                    "from": current_status,
                    "to": "RUNNING",
                    "order_id": clean_order,
                }
            )

        target_host = str(
            req.host_id or stored_order.get("host_id") or stored_order.get("assigned_host") or ""
        ).strip()
        target_ws = str(stored_order.get("workspace_id") or "").strip()
        fencing_token = str(
            req.fencing_token
            or stored_order.get("fencing_token")
            or stored_order.get("fence_id")
            or str(stored_order.get("epoch") or "")
        ).strip()
        control_dispatch = await sc.dispatch_edge_control_frame(
            target_host,
            control_action,
            order_id=clean_order,
            fencing_token=fencing_token,
            fencing_epoch=current_epoch,
            workspace_id=target_ws or None,
        )
        if control_dispatch.get("reason") == "ack_timeout":
            return mask_secrets_recursive(
                {
                    "ok": True,
                    "dispatch": "unconfirmed",
                    "order_id": clean_order,
                    "status": current_status,
                    "epoch": current_epoch,
                    "control_dispatch": control_dispatch,
                }
            )

        reply = (
            control_dispatch.get("reply") if isinstance(control_dispatch.get("reply"), dict) else {}
        )
        ack_ok = bool(reply.get("type") == "control_ack" and reply.get("ok") is not False)
        if not control_dispatch.get("dispatched") or not ack_ok:
            is_nack = bool(reply.get("type") == "control_nack" or reply.get("ok") is False)
            raise HTTPException(
                status_code=(status.HTTP_409_CONFLICT if is_nack else status.HTTP_502_BAD_GATEWAY),
                detail=mask_secrets_recursive(
                    {
                        "ok": False,
                        "error": "CONTROL_REJECTED" if is_nack else "CONTROL_DISPATCH_FAILED",
                        "order_id": clean_order,
                        "control_dispatch": control_dispatch,
                    }
                ),
            )

        res = await asyncio.to_thread(
            update_work_order_status,
            clean_order,
            "RUNNING",
            reason=req.reason,
            fencing_epoch=current_epoch,
        )
        if not res.get("ok"):
            sc._raise_for_order_mutation_error(res)
        res["control_dispatch"] = control_dispatch
        updated_order = await asyncio.to_thread(sc.get_work_order, clean_order)
        sc._broadcast_swarm_event(
            "work_order_update",
            {
                "order_id": res.get("order_id"),
                "status": res.get("status"),
                "epoch": res.get("epoch"),
                "order": updated_order if isinstance(updated_order, dict) else res,
            },
        )
        return mask_secrets_recursive(res)

    res = await asyncio.to_thread(
        update_work_order_status,
        clean_order,
        target_status,
        reason=req.reason,
        fencing_epoch=req.fencing_epoch,
    )
    if not res.get("ok"):
        sc._raise_for_order_mutation_error(res)

    stored_order = await asyncio.to_thread(sc.get_work_order, clean_order)
    order_meta = stored_order if isinstance(stored_order, dict) else {}
    order_obj = res.get("order") if isinstance(res.get("order"), dict) else res
    target_host = str(
        req.host_id or order_obj.get("host_id") or order_meta.get("host_id") or ""
    ).strip()
    target_ws = str(order_obj.get("workspace_id") or order_meta.get("workspace_id") or "").strip()
    fencing_token = str(
        req.fencing_token
        or order_obj.get("fencing_token")
        or order_obj.get("fence_id")
        or order_meta.get("fence_id")
        or order_meta.get("fencing_token")
        or str(order_obj.get("epoch") or "")
    ).strip()
    if target_host and fencing_token:
        res["control_dispatch"] = await sc.dispatch_edge_control_frame(
            target_host,
            control_action,
            order_id=clean_order,
            fencing_token=fencing_token,
            fencing_epoch=order_obj.get("epoch"),
            workspace_id=target_ws or None,
        )
    sc._broadcast_swarm_event(
        "work_order_update",
        {
            "order_id": res.get("order_id"),
            "status": res.get("status"),
            "epoch": res.get("epoch"),
            "order": order_obj,
        },
    )
    return mask_secrets_recursive(res)


def _finalize_dispatched_work_order_sync(
    order_id: str,
    *,
    expected_epoch: int,
    host_id: str,
    workspace_id: str,
    harness_id: str,
    fencing_token: str,
    pid: Optional[int],
    bot_slug: str,
) -> Dict[str, Any]:
    res = update_work_order_status(
        order_id,
        "RUNNING",
        reason=f"dispatched:{harness_id}",
        fencing_epoch=expected_epoch,
    )
    if not res.get("ok"):
        return res
    new_epoch = int(res["epoch"])
    conn = get_swarm_store_conn()
    with _SWARM_LOCK:
        if conn.in_transaction:
            conn.rollback()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            row = conn.execute(
                "SELECT payload_json FROM work_orders WHERE order_id = ?;",
                (order_id,),
            ).fetchone()
            payload: Dict[str, Any] = {}
            if row is not None and row["payload_json"]:
                try:
                    parsed = json.loads(str(row["payload_json"]))
                    if isinstance(parsed, dict):
                        payload = parsed
                except json.JSONDecodeError:
                    payload = {}
            payload.pop("root", None)
            payload.pop("fencing_token", None)
            payload["host_id"] = host_id
            payload["assigned_host"] = host_id
            payload["workspace_id"] = workspace_id
            payload["harness_id"] = harness_id
            payload["fence_id"] = fencing_token
            payload["pid"] = pid
            masked_payload = mask_secrets_recursive(payload)
            conn.execute(
                "UPDATE work_orders SET payload_json = ? WHERE order_id = ?;",
                (
                    coerce_text(json.dumps(masked_payload, ensure_ascii=False)),
                    order_id,
                ),
            )
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise

    lease_slug = (
        sanitize_identifier(bot_slug)
        or sanitize_identifier(harness_id.partition(":")[0])
        or "dispatcher"
    )
    lease_res = upsert_host_lease(
        lease_slug,
        host_id,
        workspace_id,
        f"WorkOrder {order_id} ({harness_id})",
        fencing_token=new_epoch,
    )
    updated_order = sc.get_work_order(order_id) or {}
    return {
        "ok": True,
        "order_id": order_id,
        "status": res["status"],
        "previous_status": res.get("previous_status"),
        "epoch": new_epoch,
        "fencing_epoch": new_epoch,
        "fencing_token": fencing_token,
        "host_id": host_id,
        "workspace_id": workspace_id,
        "harness_id": harness_id,
        "pid": pid,
        "order": updated_order,
        "lease": lease_res,
    }


def _raise_backlog_mutation_error(res: Dict[str, Any]) -> None:
    error = str(res.get("error") or "mutation_failed")
    if error == "ITEM_EXISTS":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"ok": False, "error": "item_exists"},
        )
    if error == "ITEM_NOT_FOUND":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"ok": False, "error": "item_not_found"},
        )
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={"ok": False, "error": error.lower()},
    )


def _is_operator_backlog_scope(request: Request) -> bool:
    return request.scope.get("botex_principal") == "operator" and not bool(
        request.headers.get("x-agent-id")
    )


async def _owned_backlog_item_or_404(
    item_id: str,
    owner: str,
    *,
    allow_any_owner: bool = False,
) -> Dict[str, Any]:
    item = await asyncio.to_thread(get_backlog_item, item_id)
    if item is None or (not allow_any_owner and str(item.get("host_origin") or "") != owner):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"ok": False, "error": "item_not_found"},
        )
    return item


@router.get("/api/backlog")
async def list_backlog_endpoint(
    request: Request,
    status_filter: Optional[str] = Query(default=None, alias="status"),
    workspace_id: Optional[str] = Query(default=None),
    host_origin: Optional[str] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
) -> Dict[str, Any]:
    operator_scope = sc._is_operator_backlog_scope(request)
    if operator_scope:
        if host_origin is not None and str(host_origin).strip():
            requested_owner = sanitize_origin_claim(str(host_origin))
            if not requested_owner:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={"ok": False, "error": "invalid_host_origin"},
                )
        else:
            requested_owner = ""
    else:
        owner = sc._request_origin(request)
        requested_owner = owner
        if host_origin is not None and str(host_origin).strip():
            requested_owner = sanitize_origin_claim(str(host_origin))
            if requested_owner != owner:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={"ok": False, "error": "forbidden_owner_scope"},
                )
    clean_status = ""
    if status_filter is not None and str(status_filter).strip():
        mapped = sc._BACKLOG_STATUS_MAP.get(str(status_filter).strip().lower())
        if mapped is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"ok": False, "error": "invalid_status"},
            )
        clean_status = mapped
    await asyncio.to_thread(sweep_expired_backlog_items)
    items = await asyncio.to_thread(
        list_backlog_items,
        host_origin=requested_owner,
        workspace_id=str(workspace_id or ""),
        status=clean_status,
        limit=limit,
    )
    return mask_secrets_recursive({"ok": True, "items": items, "count": len(items)})


@router.post("/api/backlog", status_code=status.HTTP_201_CREATED)
async def create_backlog_endpoint(
    body: BacklogItemCreateRequest,
    request: Request,
) -> Dict[str, Any]:
    owner = sc._request_origin(request)
    status_key = str(body.status or "pending").strip().lower()
    clean_status = sc._BACKLOG_STATUS_MAP.get(status_key)
    if clean_status is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"ok": False, "error": "invalid_status"},
        )
    payload: Any = body.parsed_work_order
    if not payload and body.parsed_work_order_json is not None:
        payload = body.parsed_work_order_json
    transcript = body.transcript_masked or body.transcript
    res = await asyncio.to_thread(
        create_backlog_item,
        {
            "item_id": body.item_id,
            "host_origin": owner,
            "workspace_id": body.workspace_id,
            "repo_hint": body.repo_hint,
            "transcript_masked": transcript,
            "parsed_work_order_json": payload,
            "status": clean_status,
            "expires_at": body.expires_at,
        },
    )
    if not res.get("ok"):
        sc._raise_backlog_mutation_error(res)
    return mask_secrets_recursive(res)


@router.patch("/api/backlog/{item_id}")
async def patch_backlog_endpoint(
    item_id: str,
    body: BacklogItemPatchRequest,
    request: Request,
) -> Dict[str, Any]:
    owner = sc._request_origin(request)
    await sc._owned_backlog_item_or_404(
        item_id,
        owner,
        allow_any_owner=sc._is_operator_backlog_scope(request),
    )
    updates = body.model_dump(exclude_unset=True)
    if "transcript" in updates and "transcript_masked" not in updates:
        updates["transcript_masked"] = updates.pop("transcript")
    else:
        updates.pop("transcript", None)
    if "status" in updates:
        clean_status = sc._BACKLOG_STATUS_MAP.get(str(updates.get("status") or "").strip().lower())
        if clean_status is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"ok": False, "error": "invalid_status"},
            )
        updates["status"] = clean_status
    res = await asyncio.to_thread(update_backlog_item, item_id, updates)
    if not res.get("ok"):
        sc._raise_backlog_mutation_error(res)
    return mask_secrets_recursive(res)


@router.delete("/api/backlog/{item_id}")
async def delete_backlog_endpoint(item_id: str, request: Request) -> Dict[str, Any]:
    owner = sc._request_origin(request)
    await sc._owned_backlog_item_or_404(
        item_id,
        owner,
        allow_any_owner=sc._is_operator_backlog_scope(request),
    )
    res = await asyncio.to_thread(delete_backlog_item, item_id)
    if not res.get("ok"):
        sc._raise_backlog_mutation_error(res)
    return mask_secrets_recursive(res)


@router.get("/api/swarm/orders")
async def list_swarm_orders_endpoint(
    status_filter: Optional[str] = Query(default=None, alias="status"),
    bot_slug: Optional[str] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
) -> Dict[str, Any]:
    orders = await asyncio.to_thread(
        list_work_orders,
        status=status_filter,
        bot_slug=bot_slug,
        limit=limit,
    )
    return mask_secrets_recursive({"ok": True, "orders": orders, "count": len(orders)})


@router.post("/api/swarm/orders", status_code=status.HTTP_201_CREATED)
async def create_swarm_order_endpoint(body: SwarmOrderCreateRequest) -> Dict[str, Any]:
    clean_order = sanitize_identifier(body.order_id)
    if not clean_order or clean_order != str(body.order_id).strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid order_id format.",
        )
    initial_status = sc._INITIAL_ORDER_STATUS_MAP.get(str(body.status or "").strip().upper(), "")
    if not initial_status:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"ok": False, "error": "invalid_initial_status"},
        )
    order_payload: Dict[str, Any] = dict(body.payload or {})
    order_payload["order_id"] = clean_order
    if body.bot_slug:
        order_payload["bot_slug"] = body.bot_slug
    if body.host_id:
        order_payload["host_id"] = body.host_id
    if body.fencing_token:
        order_payload["fencing_token"] = body.fencing_token
    order_payload["status"] = initial_status

    res = await asyncio.to_thread(sc.create_work_order, order_payload)
    if not res.get("ok"):
        sc._raise_for_order_mutation_error(res)
    sc._broadcast_swarm_event(
        "work_order_update",
        {
            "order_id": res.get("order_id"),
            "status": res.get("status"),
            "epoch": res.get("epoch"),
            "order": res,
        },
    )
    if body.auto_triage and str(res.get("status") or "").upper() == "QUEUED":
        try:
            triage_res = await sc._run_swarm_order_triage(clean_order)
            res = dict(res)
            res["triage"] = triage_res
            if triage_res.get("bot_slug"):
                res["bot_slug"] = triage_res["bot_slug"]
        except Exception as exc:
            res = dict(res)
            res["triage_error"] = coerce_text(mask_secrets(str(exc)))
    return mask_secrets_recursive(res)


def _triage_and_assign_order_sync(
    order_id: str,
    *,
    allow_unleased_auto: bool = False,
) -> Dict[str, Any]:
    order = sc.get_work_order(order_id)
    if order is None:
        return {"ok": False, "error": "not_found", "order_id": order_id}

    conn = get_swarm_store_conn()
    triage = triage_order(conn, order_id)
    best_slug = str(triage.get("best") or "").strip()
    resolved_harness = str(triage.get("resolved_harness") or "").strip()
    bot_spec = get_bot_specializations(conn, best_slug) if best_slug else {}
    mode_request = str(order.get("mode_request") or "edit").strip().lower()
    decision = auto_dispatch_decision(
        triage,
        mode_request,
        bot_spec,
        allow_unleased_auto=allow_unleased_auto,
    )
    action = str(decision.get("action") or "skip")
    reason = str(decision.get("reason") or "")

    if best_slug and action in ("auto_dispatch", "assign_hold"):
        with _SWARM_LOCK:
            if conn.in_transaction:
                conn.rollback()
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    "SELECT payload_json FROM work_orders WHERE order_id = ?;",
                    (order_id,),
                ).fetchone()
                payload: Dict[str, Any] = {}
                if row is not None and row["payload_json"]:
                    try:
                        parsed = json.loads(str(row["payload_json"]))
                        if isinstance(parsed, dict):
                            payload = parsed
                    except json.JSONDecodeError:
                        payload = {}
                payload["bot_slug"] = best_slug
                existing_harness = str(payload.get("target_harness") or "").strip().lower()
                if resolved_harness and (not existing_harness or existing_harness == "auto"):
                    payload["target_harness"] = resolved_harness
                masked_payload = mask_secrets_recursive(payload)
                conn.execute(
                    "UPDATE work_orders SET bot_slug = ?, payload_json = ? WHERE order_id = ?;",
                    (
                        best_slug,
                        coerce_text(json.dumps(masked_payload, ensure_ascii=False)),
                        order_id,
                    ),
                )
                conn.commit()
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise
        record_work_order_event(
            order_id,
            workspace_id=str(order.get("workspace_id") or ""),
            seq=int(order.get("epoch") or 0),
            kind="triage",
            data={"bot_slug": best_slug, "action": action, "reason": reason},
        )

    updated_order = sc.get_work_order(order_id) or order
    return {
        "ok": True,
        "order_id": order_id,
        "bot_slug": str(updated_order.get("bot_slug") or best_slug),
        "matches": triage.get("matches", []),
        "decision": action,
        "reason": reason,
        "resolved_harness": resolved_harness,
        "order": updated_order,
    }


async def _run_swarm_order_triage(order_id: str) -> Dict[str, Any]:
    allow_unleased = False
    try:
        cfg = botex_server.load_config() if hasattr(botex_server, "load_config") else {}
        if isinstance(cfg, dict):
            br_cfg = cfg.get("bot_router")
            if isinstance(br_cfg, dict):
                allow_unleased = bool(br_cfg.get("allow_unleased_auto", False))
    except Exception:
        allow_unleased = False

    res = await asyncio.to_thread(
        sc._triage_and_assign_order_sync,
        order_id,
        allow_unleased_auto=allow_unleased,
    )
    if not res.get("ok"):
        if res.get("error") == "not_found":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"WorkOrder '{order_id}' not found.",
            )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=res.get("error") or "triage_failed",
        )

    order = res.get("order") if isinstance(res.get("order"), dict) else {}
    sc._broadcast_swarm_event(
        "work_order_update",
        {
            "order_id": order_id,
            "status": order.get("status"),
            "epoch": order.get("epoch"),
            "bot_slug": res.get("bot_slug"),
            "order": order,
        },
    )

    mode_request = str(order.get("mode_request") or "edit").strip().lower()
    if res.get("decision") == "auto_dispatch" and mode_request in AUTO_DISPATCH_ALLOWED_MODES:
        host_id = str(order.get("host_id") or "").strip()
        workspace_id = str(order.get("workspace_id") or "").strip()
        harness_id = str(
            res.get("resolved_harness") or order.get("target_harness") or "botex"
        ).strip()
        if host_id and workspace_id and harness_id:
            try:
                dispatch_res = await sc.dispatch_swarm_order_endpoint(
                    order_id,
                    sc.SwarmOrderDispatchRequest(
                        host_id=host_id,
                        workspace_id=workspace_id,
                        harness_id=harness_id,
                    ),
                )
                res["dispatched"] = True
                res["dispatch_result"] = dispatch_res
            except HTTPException as exc:
                res["dispatched"] = False
                res["dispatch_error"] = coerce_text(mask_secrets(str(exc.detail)))
        else:
            res["dispatched"] = False
            res["dispatch_error"] = "missing_host_or_workspace"

    return {
        "ok": True,
        "order_id": res["order_id"],
        "bot_slug": res["bot_slug"],
        "matches": res["matches"],
        "decision": res["decision"],
        "reason": res["reason"],
        "resolved_harness": res.get("resolved_harness", ""),
        "dispatched": bool(res.get("dispatched", False)),
        **({"dispatch_error": res["dispatch_error"]} if "dispatch_error" in res else {}),
    }


_REDISPATCH_LOCKS: Dict[str, asyncio.Lock] = {}
_REDISPATCH_TASKS: set[asyncio.Task[Any]] = set()


def _redispatch_config() -> tuple[float, int]:
    ttl_hours = 24.0
    max_count = 3
    try:
        cfg = botex_server.load_config() if hasattr(botex_server, "load_config") else {}
        if isinstance(cfg, dict):
            swarm_cfg = cfg.get("swarm")
            if isinstance(swarm_cfg, dict):
                if swarm_cfg.get("redispatch_ttl_hours") is not None:
                    ttl_hours = float(swarm_cfg["redispatch_ttl_hours"])
                if swarm_cfg.get("redispatch_max_per_reconnect") is not None:
                    max_count = int(swarm_cfg["redispatch_max_per_reconnect"])
    except Exception:
        pass
    return max(0.0, ttl_hours), max(0, max_count)


async def _redispatch_queued_orders_for_session(
    host_id: str,
    workspace_id: str,
) -> Dict[str, Any]:
    """Serialized, rate-limited auto-redispatch of opt-in QUEUED orders on host reconnect."""
    session_key = f"{host_id}:{workspace_id}"
    lock = sc._REDISPATCH_LOCKS.setdefault(session_key, asyncio.Lock())
    dispatched: List[str] = []
    stopped_reason = ""
    async with lock:
        ttl_hours, max_count = sc._redispatch_config()
        if max_count <= 0:
            return {
                "ok": True,
                "host_id": host_id,
                "workspace_id": workspace_id,
                "dispatched": dispatched,
                "stopped_reason": "disabled_by_cap",
            }
        queued_orders = await asyncio.to_thread(list_work_orders, status="QUEUED")
        candidates = work_orders.select_redispatch_candidates(
            queued_orders,
            host_id,
            {workspace_id},
            ttl_hours=ttl_hours,
            max_count=max_count,
        )
        for cand in candidates:
            sess = sc._EDGE_SESSIONS.get(session_key)
            if sess is None or not sess.is_live():
                stopped_reason = "host_offline"
                break
            order_id = str(cand.get("order_id") or "").strip()
            if not order_id:
                continue
            harness_id = (
                str(cand.get("target_harness") or cand.get("harness_id") or "botex").strip()
                or "botex"
            )
            if harness_id.lower() == "auto":
                harness_id = "botex"
            try:
                await sc.dispatch_swarm_order_endpoint(
                    order_id,
                    sc.SwarmOrderDispatchRequest(
                        host_id=host_id,
                        workspace_id=workspace_id,
                        harness_id=harness_id,
                    ),
                )
                dispatched.append(order_id)
            except HTTPException as exc:
                detail_str = coerce_text(mask_secrets(str(exc.detail)))
                if (
                    exc.status_code == status.HTTP_409_CONFLICT
                    and "illegal_transition" in detail_str
                ):
                    # Another caller (e.g. manual /dispatch) already transitioned this order.
                    continue
                stopped_reason = detail_str or f"http_{exc.status_code}"
                sc.logger.info(
                    "Reconnect redispatch stopped for %s on order %s: %s",
                    session_key,
                    order_id,
                    stopped_reason,
                )
                break
            except Exception as exc:
                stopped_reason = coerce_text(mask_secrets(str(exc)))
                sc.logger.warning(
                    "Reconnect redispatch error for %s on order %s: %s",
                    session_key,
                    order_id,
                    stopped_reason,
                )
                break
    return {
        "ok": True,
        "host_id": host_id,
        "workspace_id": workspace_id,
        "dispatched": dispatched,
        "stopped_reason": stopped_reason,
    }


def _schedule_reconnect_redispatch(
    host_id: str,
    workspace_id: str,
) -> Optional[asyncio.Task[Any]]:
    try:
        task = asyncio.create_task(sc._redispatch_queued_orders_for_session(host_id, workspace_id))
    except RuntimeError:
        return None
    sc._REDISPATCH_TASKS.add(task)
    task.add_done_callback(sc._REDISPATCH_TASKS.discard)
    return task


@router.post("/api/swarm/orders/{order_id}/triage")
async def triage_swarm_order_endpoint(order_id: str) -> Dict[str, Any]:
    """Deterministically match a WorkOrder to a specialized bot and apply dispatch policy."""
    clean_order = sanitize_identifier(order_id)
    if not clean_order or clean_order != str(order_id).strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid order_id format.",
        )
    res = await sc._run_swarm_order_triage(clean_order)
    return mask_secrets_recursive(res)


@router.post("/api/swarm/orders/reconcile")
async def reconcile_swarm_orders_endpoint(
    body: Optional[SwarmOrderReconcileRequest] = None,
) -> Dict[str, Any]:
    """Operator-invoked stale QUEUED hygiene; dry-run unless explicitly disabled."""
    req = body or sc.SwarmOrderReconcileRequest()
    candidates = await asyncio.to_thread(
        list_stale_queued_orders,
        older_than_minutes=req.older_than_minutes,
        include_all=req.include_all,
    )
    candidate_ids = [
        str(order.get("order_id") or "") for order in candidates if str(order.get("order_id") or "")
    ]
    cancelled: List[str] = []
    errors: List[Dict[str, str]] = []
    if not req.dry_run:
        for clean_order in candidate_ids:
            res = await asyncio.to_thread(
                update_work_order_status,
                clean_order,
                "CANCELLED",
                reason="stale_queued_reconcile",
            )
            if res.get("ok"):
                cancelled.append(clean_order)
                sc._broadcast_swarm_event(
                    "work_order_update",
                    {
                        "order_id": clean_order,
                        "status": res.get("status"),
                        "epoch": res.get("epoch"),
                        "order": res,
                    },
                )
            else:
                errors.append(
                    {
                        "order_id": clean_order,
                        "error": str(res.get("error") or res.get("reason") or "update_failed"),
                    }
                )
    return mask_secrets_recursive(
        {
            "ok": not errors,
            "scanned": len(candidate_ids),
            "candidates": candidate_ids,
            "cancelled": cancelled,
            "errors": errors,
            "dry_run": req.dry_run,
            "include_all": req.include_all,
        }
    )


_WORK_ORDER_EVENT_BACKFILL_LIMIT = 200


def _load_order_with_events(
    order_id: str,
) -> tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """Load one order with the newest persisted lifecycle events (ring-buffer tail)."""
    order = sc.get_work_order(order_id)
    if order is None:
        return None, []
    # A plain limit reads the OLDEST window; ask for the newest tail directly.
    events = list_work_order_events(
        order_id, limit=sc._WORK_ORDER_EVENT_BACKFILL_LIMIT, newest_first=True
    )
    # Mirror the realtime frame shape: parsed `data` only, without the raw column.
    for event in events:
        event.pop("data_json", None)
    return order, events


@router.get("/api/swarm/orders/{order_id}")
async def get_swarm_order_endpoint(order_id: str) -> Dict[str, Any]:
    """Return one WorkOrder plus its newest lifecycle events for the live inspector."""
    clean_order = sanitize_identifier(order_id)
    if not clean_order or clean_order != str(order_id).strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid order_id format.",
        )
    order, events = await asyncio.to_thread(sc._load_order_with_events, clean_order)
    if order is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"WorkOrder '{clean_order}' not found.",
        )
    return mask_secrets_recursive({"ok": True, "order": order, "events": events})


@router.post("/api/swarm/orders/{order_id}/pause")
async def pause_swarm_order_endpoint(
    order_id: str,
    body: Optional[SwarmOrderActionRequest] = None,
) -> Dict[str, Any]:
    return await sc._transition_order_and_dispatch(order_id, "PAUSED", "harness_pause", body)


@router.post("/api/swarm/orders/{order_id}/resume")
async def resume_swarm_order_endpoint(
    order_id: str,
    body: Optional[SwarmOrderActionRequest] = None,
) -> Dict[str, Any]:
    return await sc._transition_order_and_dispatch(order_id, "RUNNING", "harness_resume", body)


@router.post("/api/swarm/orders/{order_id}/cancel")
async def cancel_swarm_order_endpoint(
    order_id: str,
    body: Optional[SwarmOrderActionRequest] = None,
) -> Dict[str, Any]:
    return await sc._transition_order_and_dispatch(
        order_id, "CANCELLED", "harness_cancel_task", body
    )


@router.post("/api/swarm/orders/{order_id}/dispatch")
async def dispatch_swarm_order_endpoint(
    order_id: str,
    body: SwarmOrderDispatchRequest,
) -> Dict[str, Any]:
    """Dispatch a queued/handoff WorkOrder to an exact ``(host_id, workspace_id)`` Edge session."""
    clean_order = sanitize_identifier(order_id)
    if not clean_order or clean_order != str(order_id).strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid order_id format.",
        )
    clean_host = sanitize_identifier(body.host_id)
    if not clean_host or clean_host != str(body.host_id).strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid host_id format.",
        )
    clean_ws = sanitize_identifier(body.workspace_id)
    if not clean_ws or clean_ws != str(body.workspace_id).strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid workspace_id format.",
        )
    clean_harness = sc._sanitize_harness_spec(body.harness_id)
    if not clean_harness:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid harness_id format.",
        )

    order = await asyncio.to_thread(sc.get_work_order, clean_order)
    if order is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"WorkOrder '{clean_order}' not found.",
        )
    cur_status = str(order.get("status") or "")
    if not work_orders.can_transition(cur_status, "RUNNING"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=mask_secrets_recursive(
                {
                    "ok": False,
                    "reason": "illegal_transition",
                    "order_id": clean_order,
                    "from": cur_status,
                    "to": "RUNNING",
                }
            ),
        )

    sess = sc._EDGE_SESSIONS.get(f"{clean_host}:{clean_ws}")
    if sess is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Target edge host/workspace session not connected.",
        )
    store = sc._edge_token_store()
    if store.is_revoked(sess.token_record.jti):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Target edge session token is revoked.",
        )
    if not sess.is_live():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Target edge session liveness lease expired.",
        )
    if not sess.token_record.has_scope(f"delegate_local:{clean_ws}"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Device token lacks 'delegate_local:{clean_ws}' scope.",
        )
    if not bool(sess.capabilities.get("harness_spawn") is True):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Target edge session does not advertise 'harness_spawn: true' capability.",
        )

    cur_epoch = int(order.get("epoch") or 0)
    next_epoch = cur_epoch + 1
    wire_fencing_token = coerce_text(
        mask_secrets(
            str(
                body.fencing_token
                or order.get("fencing_token")
                or f"ft_{clean_order}_{next_epoch}_{uuid.uuid4().hex[:8]}"
            )
        )
    ).strip()
    dispatch_payload: Dict[str, Any] = dict(order)
    dispatch_payload.pop("root", None)
    dispatch_payload["order_id"] = clean_order
    dispatch_payload["host_id"] = clean_host
    dispatch_payload["workspace_id"] = clean_ws
    dispatch_payload["harness_id"] = clean_harness
    dispatch_payload["target_harness"] = clean_harness

    dispatch_res = await sc.dispatch_work_order_frame(
        clean_host,
        workspace_id=clean_ws,
        order_id=clean_order,
        fencing_token=wire_fencing_token,
        fencing_epoch=next_epoch,
        order_payload=dispatch_payload,
    )
    if not dispatch_res.get("ok"):
        reply = dispatch_res.get("reply")
        is_nack = isinstance(reply, dict) and (
            reply.get("type") == "control_nack" or reply.get("ok") is False
        )
        err_status = status.HTTP_409_CONFLICT if is_nack else status.HTTP_502_BAD_GATEWAY
        raise HTTPException(
            status_code=err_status,
            detail=mask_secrets_recursive(
                {
                    "ok": False,
                    "error": "DISPATCH_REJECTED" if is_nack else "DISPATCH_GATEWAY_FAILURE",
                    "order_id": clean_order,
                    "control_dispatch": dispatch_res,
                }
            ),
        )

    reply_dict = dispatch_res.get("reply") if isinstance(dispatch_res.get("reply"), dict) else {}
    raw_pid = reply_dict.get("pid")
    if raw_pid is None and isinstance(reply_dict.get("result"), dict):
        raw_pid = reply_dict["result"].get("pid")
    pid_val: Optional[int] = None
    if raw_pid is not None and not isinstance(raw_pid, bool):
        try:
            pid_val = int(raw_pid)
        except (TypeError, ValueError):
            pid_val = None

    final_res = await asyncio.to_thread(
        sc._finalize_dispatched_work_order_sync,
        clean_order,
        expected_epoch=cur_epoch,
        host_id=clean_host,
        workspace_id=clean_ws,
        harness_id=clean_harness,
        fencing_token=wire_fencing_token,
        pid=pid_val,
        bot_slug=str(order.get("bot_slug") or ""),
    )
    if not final_res.get("ok"):
        sc._raise_for_order_mutation_error(final_res)

    final_res["control_dispatch"] = dispatch_res
    sc._broadcast_swarm_event(
        "work_order_update",
        {
            "order_id": clean_order,
            "status": final_res["status"],
            "epoch": final_res["epoch"],
            "host_id": clean_host,
            "workspace_id": clean_ws,
            "harness_id": clean_harness,
            "pid": pid_val,
            "order": final_res.get("order"),
        },
    )
    return mask_secrets_recursive(final_res)


# ---------------------------------------------------------------------------
# Agent-to-agent channels (isolated data-only bus — Plan 043)
#
# Channel endpoints are strictly read/write against ``channels`` /
# ``channel_messages``: message bodies are never parsed into WorkOrder state
# transitions or Edge control frames.
# ---------------------------------------------------------------------------


class SwarmChannelCreateRequest(BaseModel):
    channel_id: str = Field(..., min_length=1, max_length=128)
    name: str = Field(..., min_length=1, max_length=128)
    topic: str = Field(default="", max_length=512)
    participants: List[str] = Field(default_factory=list, max_length=256)
    acl_mode: str = Field(default="participants", max_length=32)
    created_by: str = Field(default="", max_length=128)


class SwarmChannelMessageRequest(BaseModel):
    sender_slug: str = Field(..., min_length=1, max_length=128)
    content: str = Field(..., min_length=1, max_length=8000)
    sender_origin: str = Field(default="", max_length=128)
    untrusted: bool = True
    metadata: Dict[str, Any] = Field(default_factory=dict)
    operator_override: bool = False


def _sanitize_channel_path_id(channel_id: str) -> str:
    clean_chan = sanitize_identifier(channel_id)
    if not clean_chan or clean_chan != str(channel_id).strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid channel_id format.",
        )
    return clean_chan


# Static PreToolUse hard-ban identifiers mirrored from ~/.ai/scripts/swarm_guard.py
_SWARM_HARD_BANS: Tuple[str, ...] = ("ZERO_ENV_ACCESS", "BOTEX_OOB_BYPASS")
_SWARM_BRIEF_CACHE_TTL_S = 60.0
_SWARM_BRIEF_CACHE_LOCK = threading.Lock()
_SWARM_BRIEF_CACHE: Optional[Tuple[Tuple[str, str, str], float, Dict[str, Any]]] = None


def _reset_swarm_brief_cache() -> None:
    global _SWARM_BRIEF_CACHE
    with sc._SWARM_BRIEF_CACHE_LOCK:
        sc._SWARM_BRIEF_CACHE = None


def _build_swarm_brief_payload() -> Dict[str, Any]:
    """Assemble and TTL-cache the day-one Swarm Brief payload (60s TTL)."""
    global _SWARM_BRIEF_CACHE
    ws_dir = str(sc.resolve_workspace(""))
    cache_env_key = (
        os.environ.get("BOTEX_SWARM_STORE_DB", ""),
        os.environ.get("BOTEX_PENAL_DB_PATH", ""),
        ws_dir,
    )
    now_mono = time.monotonic()
    with sc._SWARM_BRIEF_CACHE_LOCK:
        if (
            sc._SWARM_BRIEF_CACHE is not None
            and sc._SWARM_BRIEF_CACHE[0] == cache_env_key
            and (now_mono - sc._SWARM_BRIEF_CACHE[1]) < sc._SWARM_BRIEF_CACHE_TTL_S
        ):
            return copy.deepcopy(sc._SWARM_BRIEF_CACHE[2])

    degraded = False
    guardians: List[Dict[str, Any]] = []
    try:
        bots = sc.list_bots(status="active") or []
    except Exception as exc:
        degraded = True
        sc.logger.warning("swarm_brief list_bots degraded: %s", type(exc).__name__)
        bots = []
    for b in bots:
        if not isinstance(b, dict):
            continue
        slug = str(b.get("slug") or "")
        if not slug:
            continue
        guardians.append(
            {
                "slug": slug,
                "namespace": str(b.get("namespace") or ""),
                "role_desc": str(b.get("role_desc") or "")[:80],
            }
        )

    note_id = ""
    const_digest = ""
    pinned_const_id = os.environ.get("BOTEX_SWARM_CONSTITUTION_ID", "").strip()
    try:
        res = sc.search_memory(
            workspace_dir=ws_dir,
            tag="swarm-constitution",
            scope="global",
            project="swarm",
        )
        memories = res.get("memories") if isinstance(res, dict) else None
        for cand in memories or []:
            if not isinstance(cand, dict):
                continue
            cand_id = str(cand.get("id") or "")
            if not cand_id or (pinned_const_id and cand_id != pinned_const_id):
                continue
            src = str(cand.get("source") or cand.get("origin") or "").strip().lower()
            if not src:
                note = read_memory(
                    workspace_dir=ws_dir,
                    memory_id=cand_id,
                    scope=str(cand.get("scope") or "global"),
                )
                meta = note.get("metadata") if isinstance(note, dict) and note.get("ok") else {}
                src = str((meta or {}).get("source") or "").strip().lower()
            if src not in sc._TRUSTED_CONSTITUTION_ORIGINS:
                continue
            note_id = cand_id
            raw_text = str(
                cand.get("compiled_truth") or cand.get("content") or cand.get("preview") or ""
            ).strip()
            const_digest = coerce_text(mask_secrets(raw_text))[:600]
            break
    except Exception as exc:
        degraded = True
        sc.logger.warning("swarm_brief constitution degraded: %s", type(exc).__name__)
        note_id = ""
        const_digest = ""

    bb_window_days = 30
    counts_by_code: Dict[str, Any] = {}
    counts_by_severity: Dict[str, Any] = {}
    try:
        bb_stats = sc.get_blackbox_stats(workspace_id="", window_days=30)
        if not isinstance(bb_stats, dict):
            raise TypeError("get_blackbox_stats returned non-dict")
        bb_window_days = int(bb_stats.get("window_days", 30))
        counts_by_code = dict(bb_stats.get("counts_by_code") or {})
        counts_by_severity = dict(bb_stats.get("counts_by_severity") or {})
    except Exception as exc:
        degraded = True
        sc.logger.warning("swarm_brief blackbox degraded: %s", type(exc).__name__)
        bb_window_days = 30
        counts_by_code = {}
        counts_by_severity = {}

    total_channels = 0
    open_channels = 0
    recent_channels: List[Any] = []
    try:
        ch_summary = sc.get_channels_brief_summary(recent_limit=5)
        if not isinstance(ch_summary, dict):
            raise TypeError("get_channels_brief_summary returned non-dict")
        total_channels = int(ch_summary.get("total") or 0)
        open_channels = int(ch_summary.get("open") or 0)
        recent_channels = list(ch_summary.get("recent") or [])
    except Exception as exc:
        degraded = True
        sc.logger.warning("swarm_brief channels degraded: %s", type(exc).__name__)
        total_channels = 0
        open_channels = 0
        recent_channels = []

    body_for_hash: Dict[str, Any] = mask_secrets_recursive(
        {
            "ok": True,
            "swarm": {"host_hint": "", "vault": "scope=global project=swarm (cloud)"},
            "guardians": guardians,
            "constitution": {"note_id": note_id, "digest": const_digest},
            "blackbox": {
                "window_days": bb_window_days,
                "counts_by_code": counts_by_code,
                "counts_by_severity": counts_by_severity,
                "hard_bans": list(sc._SWARM_HARD_BANS),
            },
            "channels": {
                "total": total_channels,
                "open": open_channels,
                "recent": recent_channels,
            },
        }
    )
    canonical = json.dumps(body_for_hash, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    # Degraded payloads (any DB section failed) get no trusted etag and are
    # never cached, so the next request retries the store instead of serving
    # a cacheable empty brief that would clobber healthy client caches.
    etag = "" if degraded else hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    payload: Dict[str, Any] = {
        "ok": True,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "etag": etag,
        "swarm": body_for_hash["swarm"],
        "guardians": body_for_hash["guardians"],
        "constitution": body_for_hash["constitution"],
        "blackbox": body_for_hash["blackbox"],
        "channels": body_for_hash["channels"],
    }
    if degraded:
        payload["degraded"] = True
    else:
        with sc._SWARM_BRIEF_CACHE_LOCK:
            sc._SWARM_BRIEF_CACHE = (cache_env_key, time.monotonic(), copy.deepcopy(payload))
    return payload


@router.get("/api/swarm/brief")
async def get_swarm_brief_endpoint() -> Dict[str, Any]:
    """Return the cached day-one Swarm Brief (guardians, constitution, BlackBox, channels)."""
    payload = await asyncio.to_thread(sc._build_swarm_brief_payload)
    return mask_secrets_recursive(payload)


@router.get("/api/swarm/channels")
async def list_swarm_channels_endpoint(
    participant: Optional[str] = Query(default=None),
    status: Optional[str] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
) -> Dict[str, Any]:
    """List data-only coordination channels, optionally scoped to a participant
    or filtered by lifecycle ``status`` (open/closed)."""
    channels = await asyncio.to_thread(
        list_channels, participant=participant, status=status, limit=limit
    )
    return mask_secrets_recursive({"ok": True, "channels": channels, "count": len(channels)})


async def _swarm_vault_recall(topic: str) -> List[Dict[str, Any]]:
    """Recall prior channel conclusions / arena decisions from the vault.

    Fail-open to an empty list: vault unavailability must never block channel
    discovery or creation. Hits are projected to id/title/kind/snippet only —
    note content is never surfaced through this surface.
    """
    try:
        conclusions, decisions = await asyncio.gather(
            asyncio.to_thread(
                sc.search_memory,
                query=topic,
                tag="channel-conclusion",
                scope="global",
                project="swarm",
            ),
            asyncio.to_thread(
                sc.search_memory,
                query=topic,
                kind="decision",
                scope="global",
                project="swarm",
            ),
        )
    except Exception:
        return []
    seen: set = set()
    out: List[Dict[str, Any]] = []
    for res in (conclusions, decisions):
        if not isinstance(res, dict):
            continue
        for mem in res.get("memories") or []:
            if not isinstance(mem, dict):
                continue
            mid = str(mem.get("id") or "")
            if not mid or mid in seen:
                continue
            seen.add(mid)
            out.append(
                {
                    "memory_id": mid,
                    "title": str(mem.get("title") or ""),
                    "kind": str(mem.get("kind") or ""),
                    "snippet": str(mem.get("preview") or ""),
                }
            )
            if len(out) >= 10:
                return out
    return out


# Declared before the parameterized ``{channel_id}`` routes so the literal
# path can never be shadowed if a bare channel GET is added later.
@router.get("/api/swarm/channels/related")
async def related_swarm_channels_endpoint(
    topic: str = Query(..., min_length=3, max_length=256),
) -> Dict[str, Any]:
    """Find existing channels and vault memories overlapping a topic, so
    callers can warn instead of silently spawning duplicate rooms."""
    norm = " ".join(str(topic).split())
    channels = await asyncio.to_thread(list_channels, topic=norm, limit=10)
    vault = await sc._swarm_vault_recall(norm)
    return mask_secrets_recursive(
        {
            "ok": True,
            "topic": norm,
            "channels": channels,
            "vault": vault,
            "count": len(channels) + len(vault),
        }
    )


@router.post("/api/swarm/channels", status_code=status.HTTP_201_CREATED)
async def create_swarm_channel_endpoint(body: SwarmChannelCreateRequest) -> Dict[str, Any]:
    """Create a channel; 409 on duplicate ``channel_id``, 400 on invalid fields.

    The 201 response carries an additive ``related`` block with overlapping
    channels/vault memories so callers can surface a dedup warning."""
    res = await asyncio.to_thread(
        create_channel,
        body.channel_id,
        body.name,
        topic=body.topic,
        participants=body.participants,
        acl_mode=body.acl_mode,
        created_by=body.created_by,
    )
    if not res.get("ok"):
        code = (
            status.HTTP_409_CONFLICT
            if res.get("error") == "CHANNEL_EXISTS"
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=code, detail=mask_secrets_recursive(res))
    rel_topic = str(body.topic or "") or str(body.name or "")
    rel_channels = await asyncio.to_thread(list_channels, topic=rel_topic, limit=5)
    rel_channels = [c for c in rel_channels if c.get("channel_id") != res.get("channel_id")]
    rel_vault = await sc._swarm_vault_recall(rel_topic)
    res["related"] = {
        "channels": rel_channels,
        "vault": rel_vault,
        "count": len(rel_channels) + len(rel_vault),
    }
    return mask_secrets_recursive(res)


@router.get("/api/swarm/channels/{channel_id}/messages")
async def list_swarm_channel_messages_endpoint(
    channel_id: str,
    limit: int = Query(default=50, ge=1, le=500),
    before: Optional[str] = Query(default=None),
    after: Optional[str] = Query(default=None),
) -> Dict[str, Any]:
    """List a channel's messages in chronological order (created_at cursor paging)."""
    clean_chan = sc._sanitize_channel_path_id(channel_id)
    channel = await asyncio.to_thread(get_channel, clean_chan)
    if channel is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Channel '{clean_chan}' not found.",
        )
    messages = await asyncio.to_thread(
        sc.list_channel_messages,
        clean_chan,
        limit=limit,
        before=before,
        after=after,
    )
    return mask_secrets_recursive(
        {"ok": True, "channel_id": clean_chan, "messages": messages, "count": len(messages)}
    )


@router.post("/api/swarm/channels/{channel_id}/messages", status_code=status.HTTP_201_CREATED)
async def post_swarm_channel_message_endpoint(
    channel_id: str,
    body: SwarmChannelMessageRequest,
    request: Request,
) -> Dict[str, Any]:
    """Append a data-only message; 404 unknown channel, 403 participant-ACL denied."""
    clean_chan = sc._sanitize_channel_path_id(channel_id)
    bypass_acl = False
    if body.operator_override:
        sc._require_operator_browser_session(request)
        bypass_acl = True
    res = await asyncio.to_thread(
        post_channel_message,
        clean_chan,
        body.sender_slug,
        body.content,
        sender_origin=body.sender_origin,
        untrusted=body.untrusted,
        metadata=body.metadata,
        bypass_acl=bypass_acl,
    )
    if not res.get("ok"):
        err = res.get("error")
        if err == "CHANNEL_NOT_FOUND":
            code = status.HTTP_404_NOT_FOUND
        elif err == "ACL_DENIED":
            code = status.HTTP_403_FORBIDDEN
        else:
            code = status.HTTP_400_BAD_REQUEST
        raise HTTPException(status_code=code, detail=mask_secrets_recursive(res))
    sc._on_channel_message_ingest(clean_chan, res)
    return mask_secrets_recursive(res)


# ---------------------------------------------------------------------------
# Channel Arena lifecycle (Plan 152 — schema v12, Hybrid D stateless runner)
# ---------------------------------------------------------------------------


class SwarmArenaCreateRequest(BaseModel):
    objective: str = Field(..., min_length=1, max_length=4000)
    participants: List[str] = Field(default_factory=list, max_length=64)
    max_rounds: Optional[int] = Field(default=None)
    max_turns_per_agent: Optional[int] = Field(default=None)
    cooldown_s: Optional[float] = Field(default=None)
    wake_mode: str = Field(default="round_robin", max_length=32)
    budget_usd: Optional[float] = Field(default=None)
    created_by: str = Field(default="", max_length=128)
    provider: str = Field(default="", max_length=128)
    model: str = Field(default="", max_length=128)
    allow_non_zdr: bool = Field(default=False)
    routing: Optional[Dict[str, Any]] = Field(default=None)


class SwarmArenaExtendRequest(BaseModel):
    delta_rounds: Optional[int] = Field(default=None)


_ARENA_RUNNER: Optional[ArenaRunner] = None


def _get_arena_runner() -> ArenaRunner:
    """Lazy singleton — the runner itself is stateless; all state is schema v12."""
    global _ARENA_RUNNER
    if sc._ARENA_RUNNER is None:
        sc._ARENA_RUNNER = ArenaRunner(
            dispatch_turn_fn=sc._arena_dispatch_turn,
            broadcast_fn=sc._broadcast_arena_update,
        )
    return sc._ARENA_RUNNER


def _public_arena(session: Dict[str, Any]) -> Dict[str, Any]:
    """WS/REST projection of an arena session row."""
    participants = session.get("participants")
    return {
        "arena_id": str(session.get("arena_id") or ""),
        "channel_id": str(session.get("channel_id") or ""),
        "objective": str(session.get("objective") or ""),
        "status": str(session.get("status") or ""),
        "current_round": int(session.get("current_round") or 0),
        "max_rounds": int(session.get("max_rounds") or 0),
        "max_turns_per_agent": int(session.get("max_turns_per_agent") or 0),
        "cooldown_s": float(session.get("cooldown_s") or 0.0),
        "wake_mode": str(session.get("wake_mode") or ""),
        "budget_usd": float(session.get("budget_usd") or 0.0),
        "spent_usd": float(session.get("spent_usd") or 0.0),
        "stop_reason": str(session.get("stop_reason") or "none"),
        "consecutive_failures": int(session.get("consecutive_failures") or 0),
        "participants": [str(p) for p in participants] if isinstance(participants, list) else [],
        "created_by": str(session.get("created_by") or ""),
        "created_at": str(session.get("created_at") or ""),
        "updated_at": str(session.get("updated_at") or ""),
    }


async def _arena_dispatch_turn(turn_ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Enqueue one short stateless arena turn through the normal task worker.

    Routed-Preflight: the speaker's ``(provider, model)`` resolves from the
    session's schema-v13 routing payload (participant override > routing
    default > server arena config — never ``BOTEX_PROVIDER``), validation is
    re-evaluated fail-closed on every dispatch (mid-arena free-tier yanks halt
    the arena), and validation/config/policy faults carry ``error_class`` so
    the runner stops them on the first strike instead of burning three
    instant-fail turns. The task inherits provider admission +
    ``_TASK_SEMAPHORE`` bounding and releases its slot as soon as the one-shot
    turn ends — no slot is ever held waiting on channel messages. The posted
    ``message_id`` is recovered from the monotonic channel cursor afterwards.
    """
    sender = sanitize_identifier(str(turn_ctx.get("sender_slug") or ""))
    chan = sanitize_identifier(str(turn_ctx.get("channel_id") or ""))
    prompt = str(turn_ctx.get("prompt") or "")
    if not sender or not chan or not prompt.strip():
        return {
            "ok": False,
            "status": "INVALID_TURN",
            "error_class": "config",
            "task_id": "",
            "message_id": "",
        }
    arena_cfg = botex_server.load_config().get("arena") or {}
    session = None
    arena_id = sanitize_identifier(str(turn_ctx.get("arena_id") or ""))
    if arena_id:
        try:
            session = await asyncio.to_thread(sc.get_arena_session, arena_id)
        except Exception:
            session = None
    if session is None:
        return {
            "ok": False,
            "status": "ARENA_NOT_FOUND",
            "error_class": "transient",
            "task_id": "",
            "message_id": "",
        }
    routing = session.get("routing") if isinstance(session.get("routing"), dict) else {}
    session_budget = float(session.get("budget_usd") or 0.0)
    session_spent = float(session.get("spent_usd") or 0.0)

    verdict = sc.validate_arena_routing(
        routing,
        [str(p) for p in (session.get("participants") or [])],
        budget_usd=session_budget,
        arena_cfg=arena_cfg,
        speaker=sender,
    )
    if not verdict.get("ok"):
        return {
            "ok": False,
            "status": str(verdict.get("error") or "ARENA_NO_PROVIDER"),
            "error_class": str(verdict.get("error_class") or "transient"),
            "detail": str(verdict.get("detail") or ""),
            "task_id": "",
            "message_id": "",
        }
    provider, model = sc.resolve_speaker_route(routing, sender, arena_cfg)
    if not provider:
        return {
            "ok": False,
            "status": "NO_PROVIDER",
            "error_class": "config",
            "detail": f"speaker '{sender}': no provider resolved from routing or server config",
            "task_id": "",
            "message_id": "",
        }
    try:
        turn_steps = max(1, min(int(arena_cfg.get("turn_max_steps") or 4), 12))
    except (TypeError, ValueError):
        turn_steps = 4
    turn_budget = clamp_turn_budget(
        session_budget_usd=session_budget,
        session_spent_usd=session_spent,
        cfg_turn_budget_usd=arena_cfg.get("turn_budget_usd") or 0.10,
    )
    if turn_budget is None:
        # Runner-level budget checks finish the arena on the next advance;
        # this branch only fires on a spent/budget race and must not burn a
        # consecutive-failure strike.
        return {
            "ok": False,
            "status": "BUDGET_EXHAUSTED",
            "error_class": "transient",
            "task_id": "",
            "message_id": "",
        }
    req = sc.TaskCreateRequest(
        task=prompt[:65536],
        provider=provider,
        model=model,
        mode=str(arena_cfg.get("mode") or "readonly"),
        max_turns=turn_steps,
        budget_limit_usd=turn_budget,
        allow_expensive_model=session_budget > 0.0,
        allow_non_zdr=routing.get("allow_non_zdr") is True,
        channel_id=chan,
        channel_sender_slug=sender,
    )
    task_id = uuid.uuid4().hex[:12]
    entry = {
        "task_id": task_id,
        "task": mask_secrets(req.task),
        "origin": "botex-arena-runner",
        "request": mask_secrets_recursive(req.model_dump(exclude_none=True)),
        "status": "QUEUED",
        "created_at": time.time(),
        "finished_at": None,
        "result": None,
        "result_data": None,
        "async_task": None,
    }
    sc._TASKS[task_id] = entry
    try:
        await asyncio.to_thread(sc._save_task_persistent, task_id, entry, "")
        await sc._run_task_worker(task_id, req)
    except Exception as exc:
        sc.logger.warning("arena turn dispatch failed: %s", type(exc).__name__)
        return {
            "ok": False,
            "status": "DISPATCH_ERROR",
            "error_class": "transient",
            "task_id": task_id,
            "message_id": "",
            "cost_usd": 0.0,
        }
    finally:
        try:
            await asyncio.to_thread(sc._save_task_persistent, task_id, entry, "")
        except Exception:
            pass
        sc._TASKS.pop(task_id, None)
    result_data = entry.get("result_data") if isinstance(entry.get("result_data"), dict) else {}
    msgs = await asyncio.to_thread(
        sc.list_channel_messages,
        chan,
        limit=10,
        after_seq=max(0, int(turn_ctx.get("cursor_seq") or 0)),
    )
    message_id = ""
    for m in reversed(msgs):
        if str(m.get("sender_slug") or "") == sender:
            message_id = str(m.get("message_id") or "")
            break
    try:
        cost = max(0.0, float(result_data.get("cost_usd") or 0.0))
    except (TypeError, ValueError):
        cost = 0.0
    ok_turn = bool(result_data.get("ok")) and bool(message_id)
    out: Dict[str, Any] = {
        "ok": ok_turn,
        "task_id": task_id,
        "message_id": message_id,
        "cost_usd": cost,
        "status": str(result_data.get("status") or "FAILED"),
    }
    if not ok_turn:
        out["error_class"] = classify_execution_failure(
            result_data if isinstance(result_data, dict) else {}
        )
        exec_summary = ""
        if isinstance(result_data, dict):
            for key in ("summary", "error", "failure_reason", "message"):
                val = result_data.get(key)
                if isinstance(val, str) and val.strip():
                    # Mask at composition, not only at the persistence
                    # boundary — provider diagnostics are untrusted text and
                    # the detail leaves this function on every consumer path.
                    exec_summary = mask_secrets(val.strip())[:300]
                    break
        if not message_id and bool(result_data.get("ok")):
            out["detail"] = "turn executed but no channel message was posted"
        elif exec_summary:
            out["detail"] = exec_summary
        else:
            out["detail"] = "turn execution failed without a provider diagnostic"
    return out


@router.post("/api/swarm/channels/{channel_id}/arena", status_code=status.HTTP_201_CREATED)
async def create_swarm_channel_arena_endpoint(
    channel_id: str,
    body: SwarmArenaCreateRequest,
    request: Request,
) -> Dict[str, Any]:
    """Create and start a running arena session on an open channel.

    404 unknown channel, 409 on a closed channel or a duplicate ``running``
    session, 400 on invalid config. The runner's first tick is spawned
    non-blocking — turns chain off the channel-message ingress hook.
    """
    clean_chan = sc._sanitize_channel_path_id(channel_id)
    channel = await asyncio.to_thread(get_channel, clean_chan)
    if channel is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Channel '{clean_chan}' not found.",
        )
    if str(channel.get("status") or "") != "open":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"ok": False, "error": "CHANNEL_CLOSED", "channel_id": clean_chan},
        )
    routing, routing_err = build_routing_input(
        routing=body.routing,
        provider=body.provider,
        model=body.model,
        allow_non_zdr=body.allow_non_zdr,
    )
    if routing_err is not None or routing is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"ok": False, "error": routing_err or "ARENA_ROUTING_CONFLICT"},
        )
    arena_cfg = botex_server.load_config().get("arena") or {}
    clean_participants = [str(p) for p in (body.participants or [])]
    if body.budget_usd is None:
        eff_budget = 0.5  # mirrors _ARENA_DEFAULT_BUDGET_USD in swarm_store
    elif not math.isfinite(float(body.budget_usd)) or float(body.budget_usd) < 0.0:
        eff_budget = 0.0
    else:
        eff_budget = float(body.budget_usd)
    verdict = await asyncio.to_thread(
        sc.validate_arena_routing,
        routing,
        clean_participants,
        budget_usd=eff_budget,
        arena_cfg=arena_cfg,
    )
    if not verdict.get("ok"):
        # Validation-execution faults (transient) are infrastructure, not bad
        # input — 503; validated routing/policy violations are the caller's
        # problem — 400.
        code = (
            status.HTTP_503_SERVICE_UNAVAILABLE
            if str(verdict.get("error_class") or "") == "transient"
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=code, detail=mask_secrets_recursive(verdict))
    res = await asyncio.to_thread(
        create_arena_session,
        clean_chan,
        body.objective,
        participants=body.participants,
        max_rounds=body.max_rounds,
        max_turns_per_agent=body.max_turns_per_agent,
        cooldown_s=body.cooldown_s,
        wake_mode=body.wake_mode,
        budget_usd=body.budget_usd,
        created_by=body.created_by or sc._request_origin(request),
        routing_json=json.dumps(routing, ensure_ascii=False),
    )
    if not res.get("ok"):
        err = res.get("error")
        if err == "ARENA_ALREADY_RUNNING":
            code = status.HTTP_409_CONFLICT
        elif err == "CHANNEL_NOT_FOUND":
            code = status.HTTP_404_NOT_FOUND
        else:
            code = status.HTTP_400_BAD_REQUEST
        raise HTTPException(status_code=code, detail=mask_secrets_recursive(res))
    sc._spawn_arena_tick(clean_chan)
    sc._broadcast_arena_update(res)
    return mask_secrets_recursive(res)


@router.get("/api/swarm/channels/{channel_id}/arena")
async def get_swarm_channel_arena_endpoint(channel_id: str) -> Dict[str, Any]:
    """Return the channel's latest arena session plus its deterministic turn ledger."""
    clean_chan = sc._sanitize_channel_path_id(channel_id)
    channel = await asyncio.to_thread(get_channel, clean_chan)
    if channel is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Channel '{clean_chan}' not found.",
        )
    session = await asyncio.to_thread(get_latest_arena_for_channel, clean_chan)
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"ok": False, "error": "ARENA_NOT_FOUND", "channel_id": clean_chan},
        )
    turns = await asyncio.to_thread(list_arena_turns, str(session.get("arena_id") or ""))
    return mask_secrets_recursive(
        {
            "ok": True,
            "channel_id": clean_chan,
            "arena": sc._public_arena(session),
            "turns": turns,
            "count": len(turns),
        }
    )


@router.post("/api/swarm/channels/{channel_id}/arena/cancel")
async def cancel_swarm_channel_arena_endpoint(channel_id: str) -> Dict[str, Any]:
    """Immediately cancel a running arena session (server-side, deterministic)."""
    clean_chan = sc._sanitize_channel_path_id(channel_id)
    channel = await asyncio.to_thread(get_channel, clean_chan)
    if channel is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Channel '{clean_chan}' not found.",
        )
    session = await asyncio.to_thread(get_latest_arena_for_channel, clean_chan)
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"ok": False, "error": "ARENA_NOT_FOUND", "channel_id": clean_chan},
        )
    if str(session.get("status") or "") != "running":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "ok": False,
                "error": "ARENA_NOT_RUNNING",
                "arena_id": str(session.get("arena_id") or ""),
                "status": str(session.get("status") or ""),
            },
        )
    updated = await asyncio.to_thread(
        update_arena_session,
        str(session.get("arena_id") or ""),
        status="cancelled",
        stop_reason="operator_cancelled",
    )
    sc._broadcast_arena_update(updated if isinstance(updated, dict) else session)
    return mask_secrets_recursive(
        {"ok": True, "arena": sc._public_arena(updated if isinstance(updated, dict) else session)}
    )


@router.post("/api/swarm/channels/{channel_id}/arena/extend")
async def extend_swarm_channel_arena_endpoint(
    channel_id: str,
    body: Optional[SwarmArenaExtendRequest] = None,
) -> Dict[str, Any]:
    """Extend ``max_rounds`` (default +1, hard-capped); resumes a session that
    terminated at its round cap."""
    clean_chan = sc._sanitize_channel_path_id(channel_id)
    channel = await asyncio.to_thread(get_channel, clean_chan)
    if channel is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Channel '{clean_chan}' not found.",
        )
    session = await asyncio.to_thread(get_latest_arena_for_channel, clean_chan)
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"ok": False, "error": "ARENA_NOT_FOUND", "channel_id": clean_chan},
        )
    if str(session.get("status") or "").strip().lower() == "completed":
        # Resume preflight: re-validate the persisted routing BEFORE flipping
        # the session back to running — otherwise an arena whose free-tier
        # models were yanked since creation resurrects for milliseconds and
        # dies on the first resumed turn (zombie-death echo, one level up).
        preflight = await asyncio.to_thread(validate_arena_resume, session)
        if not preflight.get("ok"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=mask_secrets_recursive(
                    {
                        "ok": False,
                        "error": str(preflight.get("error") or "ARENA_RESUME_INVALID"),
                        "error_class": str(preflight.get("error_class") or ""),
                        "detail": str(preflight.get("detail") or ""),
                        "arena_id": str(session.get("arena_id") or ""),
                        "resumed": False,
                    }
                ),
            )
    res = await asyncio.to_thread(
        extend_arena_session,
        str(session.get("arena_id") or ""),
        delta_rounds=(body.delta_rounds if body is not None else None),
    )
    if not res.get("ok"):
        err = res.get("error")
        code = status.HTTP_404_NOT_FOUND if err == "ARENA_NOT_FOUND" else status.HTTP_409_CONFLICT
        raise HTTPException(status_code=code, detail=mask_secrets_recursive(res))
    updated = await asyncio.to_thread(sc.get_arena_session, str(session.get("arena_id") or ""))
    if isinstance(updated, dict) and str(updated.get("status") or "") == "running":
        sc._spawn_arena_tick(clean_chan)
    sc._broadcast_arena_update(updated if isinstance(updated, dict) else session)
    return mask_secrets_recursive(
        {
            "ok": True,
            "arena": sc._public_arena(updated if isinstance(updated, dict) else session),
            "max_rounds": res.get("max_rounds"),
            "resumed": bool(res.get("resumed")),
        }
    )


@router.post("/api/swarm/channels/{channel_id}/finalize")
async def finalize_swarm_channel_endpoint(channel_id: str) -> Dict[str, Any]:
    """Synthesize a channel's transcript into the Memory Vault and close it.

    Idempotent: an already-closed channel returns ``already: True``. The
    synthesis itself is sync (private event loop for provider calls), so it
    runs in a worker thread.
    """
    from botex.ops.curator.channel_synthesis import synthesize_channel

    clean_chan = sc._sanitize_channel_path_id(channel_id)
    channel = await asyncio.to_thread(get_channel, clean_chan)
    if channel is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Channel '{clean_chan}' not found.",
        )
    if channel.get("status") == "closed" and channel.get("memory_id"):
        return mask_secrets_recursive(
            {
                "ok": True,
                "already": True,
                "channel_id": clean_chan,
                "memory_id": str(channel.get("memory_id") or ""),
                "status": "closed",
            }
        )
    res = await asyncio.to_thread(synthesize_channel, clean_chan)
    if not res.get("ok"):
        err = res.get("error")
        if err == "CHANNEL_NOT_FOUND":
            code = status.HTTP_404_NOT_FOUND
        elif err == "SAVE_FAILED":
            code = status.HTTP_503_SERVICE_UNAVAILABLE
        else:
            code = status.HTTP_400_BAD_REQUEST
        raise HTTPException(status_code=code, detail=mask_secrets_recursive(res))
    updated = await asyncio.to_thread(get_channel, clean_chan)
    sc._broadcast_swarm_event(
        "channel_update", {"channel_id": clean_chan, "channel": updated or {}}
    )
    return mask_secrets_recursive(res)


@router.post("/api/bots/{slug}/pause")
async def pause_bot_endpoint(slug: str, request: Request) -> Dict[str, Any]:
    sc._require_operator_browser_session(request)
    clean_slug = sanitize_identifier(slug)
    if not clean_slug or clean_slug != str(slug).strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid bot slug.",
        )
    res = await asyncio.to_thread(pause_bot, clean_slug)
    if not res.get("ok"):
        code = (
            status.HTTP_404_NOT_FOUND
            if res.get("error") == "BOT_NOT_FOUND"
            else status.HTTP_409_CONFLICT
        )
        raise HTTPException(status_code=code, detail=mask_secrets_recursive(res))
    sc._broadcast_swarm_event(
        "bot_status", {"slug": res.get("slug"), "status": res.get("status"), "bot": res}
    )
    return mask_secrets_recursive(res)


@router.post("/api/bots/{slug}/resume")
async def resume_bot_endpoint(slug: str, request: Request) -> Dict[str, Any]:
    sc._require_operator_browser_session(request)
    clean_slug = sanitize_identifier(slug)
    if not clean_slug or clean_slug != str(slug).strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid bot slug.",
        )
    res = await asyncio.to_thread(resume_bot, clean_slug)
    if not res.get("ok"):
        code = (
            status.HTTP_404_NOT_FOUND
            if res.get("error") == "BOT_NOT_FOUND"
            else status.HTTP_409_CONFLICT
        )
        raise HTTPException(status_code=code, detail=mask_secrets_recursive(res))
    sc._broadcast_swarm_event(
        "bot_status", {"slug": res.get("slug"), "status": res.get("status"), "bot": res}
    )
    return mask_secrets_recursive(res)


_VALID_EDGE_WORKSPACE_STATES: Dict[str, str] = {
    "enrolled": "enrolled",
    "candidate": "candidate",
    "disabled": "disabled",
}


_EDGE_DRIFT_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_EDGE_DRIFT_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_EDGE_DRIFT_MAX_FILES = 200
_VALID_EDGE_DRIFT_STATUSES: Dict[str, str] = {
    "ok": "ok",
    "baseline": "baseline",
    "no_git": "no_git",
    "history_rewritten": "history_rewritten",
}


def _normalize_edge_project_slug(raw: Any) -> str:
    """Normalize an edge-reported project slug to a safe bounded identifier."""
    text = str(raw or "").strip().lower()
    if not text:
        return ""
    cleaned = re.sub(r"[^a-z0-9._-]+", "-", text).strip(".-_")
    return cleaned[:64]


def _validate_edge_drift_changed_files(raw_files: Any) -> Optional[List[str]]:
    """Fail-closed validator for Edge-reported relative POSIX ``changed_files``."""
    if raw_files is None:
        return []
    if not isinstance(raw_files, list) or len(raw_files) > sc._EDGE_DRIFT_MAX_FILES:
        return None
    out: List[str] = []
    seen: set[str] = set()
    for item in raw_files:
        if not isinstance(item, str):
            return None
        if "\x00" in item or "\\" in item or any(ord(ch) < 32 for ch in item):
            return None
        s = item.strip()
        if not s or s.startswith("/") or sc._EDGE_DRIFT_WIN_DRIVE_RE.match(s):
            return None
        parts = s.split("/")
        if any(p in ("", ".", "..") for p in parts):
            return None
        clean = "/".join(parts)
        if clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


_EDGE_DRIFT_MAX_COMMIT_SUBJECTS = 20
_EDGE_DRIFT_MAX_SUBJECT_CHARS = 120
_EDGE_DRIFT_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


def _validate_edge_drift_commit_subjects(raw: Any) -> List[str]:
    """Sanitize Edge-reported one-line commit subjects (Plan 175 Step 2).

    Backward-compatible with older Edge daemons: ``None`` (key absent) yields
    ``[]``. Non-list input also yields ``[]``. Each string item is capped to
    the first 20 entries, stripped of ASCII control chars, run through
    ``mask_secrets`` and truncated to 120 chars; empty results are dropped.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        return []
    out: List[str] = []
    for item in raw[: sc._EDGE_DRIFT_MAX_COMMIT_SUBJECTS]:
        if not isinstance(item, str):
            continue
        s = sc._EDGE_DRIFT_CTRL_RE.sub(" ", item).strip()
        if not s:
            continue
        s = mask_secrets(s)[: sc._EDGE_DRIFT_MAX_SUBJECT_CHARS]
        if s:
            out.append(s)
    return out


async def _handle_edge_workspace_drift_frame(
    session: "_EdgeSession",
    frame: Dict[str, Any],
) -> Dict[str, Any]:
    """Validate an Edge ``workspace_drift`` frame, update SQLite, and queue reconciliation."""
    raw_ws = str(frame.get("workspace_id") or "").strip()
    ws_id = sanitize_identifier(raw_ws)
    if not ws_id or ws_id != raw_ws or ws_id not in session.registered_workspaces:
        return {
            "type": "workspace_drift_ack",
            "ok": False,
            "workspace_id": ws_id,
            "error": "unknown_workspace",
        }

    project = sc._normalize_edge_project_slug(
        frame.get("project")
    ) or session.workspace_projects.get(ws_id, "")
    if not project:
        return {
            "type": "workspace_drift_ack",
            "ok": False,
            "workspace_id": ws_id,
            "error": "missing_project",
        }

    raw_status = str(frame.get("status") or "").strip().lower()
    clean_status = sc._VALID_EDGE_DRIFT_STATUSES.get(raw_status)
    if clean_status is None:
        return {
            "type": "workspace_drift_ack",
            "ok": False,
            "workspace_id": ws_id,
            "error": "invalid_status",
        }

    base_sha = str(frame.get("base_sha") or "").strip().lower()
    head_sha = str(frame.get("head_sha") or "").strip().lower()
    if clean_status == "no_git":
        if (base_sha and not sc._EDGE_DRIFT_SHA_RE.match(base_sha)) or (
            head_sha and not sc._EDGE_DRIFT_SHA_RE.match(head_sha)
        ):
            return {
                "type": "workspace_drift_ack",
                "ok": False,
                "workspace_id": ws_id,
                "error": "invalid_sha",
            }
        base_sha = ""
        head_sha = ""
    elif clean_status == "baseline":
        if not sc._EDGE_DRIFT_SHA_RE.match(head_sha):
            return {
                "type": "workspace_drift_ack",
                "ok": False,
                "workspace_id": ws_id,
                "error": "invalid_sha",
            }
        if base_sha and not sc._EDGE_DRIFT_SHA_RE.match(base_sha):
            return {
                "type": "workspace_drift_ack",
                "ok": False,
                "workspace_id": ws_id,
                "error": "invalid_sha",
            }
    else:
        if not sc._EDGE_DRIFT_SHA_RE.match(base_sha) or not sc._EDGE_DRIFT_SHA_RE.match(head_sha):
            return {
                "type": "workspace_drift_ack",
                "ok": False,
                "workspace_id": ws_id,
                "error": "invalid_sha",
            }

    validated_files = sc._validate_edge_drift_changed_files(frame.get("changed_files"))
    if validated_files is None:
        return {
            "type": "workspace_drift_ack",
            "ok": False,
            "workspace_id": ws_id,
            "error": "invalid_changed_files",
        }

    validated_subjects = sc._validate_edge_drift_commit_subjects(frame.get("commit_subjects"))

    truncated = bool(frame.get("truncated", False))

    async with session._drift_lock:
        existing = await asyncio.to_thread(get_workspace_drift_state, session.device_id, ws_id)
        if head_sha and existing and str(existing.get("last_reconciled_sha") or "") == head_sha:
            return {
                "type": "workspace_drift_ack",
                "ok": True,
                "workspace_id": ws_id,
                "project": project,
                "head_sha": head_sha,
                "status": str(existing.get("status") or clean_status),
                "entries_added": 0,
                "entries_updated": 0,
                "duplicate": True,
                "truncated": truncated,
            }

        entries_added = 0
        entries_updated = 0
        if clean_status == "ok" and validated_files:
            from botex.ops.memory_reconciliation import reconcile_project_changes

            reconcile_ws_dir = os.environ.get("BOTEX_WORKSPACE_DIR") or os.getcwd()
            rec_res = await asyncio.to_thread(
                reconcile_project_changes,
                reconcile_ws_dir,
                project=project,
                base_sha=base_sha,
                head_sha=head_sha,
                changed_files=validated_files,
                truncated=truncated,
                commit_subjects=validated_subjects,
            )
            if not rec_res.get("ok"):
                return {
                    "type": "workspace_drift_ack",
                    "ok": False,
                    "workspace_id": ws_id,
                    "project": project,
                    "head_sha": head_sha,
                    "error": str(rec_res.get("error") or "reconciliation_failed"),
                }
            entries_added = int(rec_res.get("entries_added") or 0)
            entries_updated = int(rec_res.get("entries_updated") or 0)

        await asyncio.to_thread(
            upsert_workspace_drift_state,
            session.device_id,
            ws_id,
            project,
            head_sha,
            clean_status,
        )
    return {
        "type": "workspace_drift_ack",
        "ok": True,
        "workspace_id": ws_id,
        "project": project,
        "head_sha": head_sha,
        "status": clean_status,
        "entries_added": entries_added,
        "entries_updated": entries_updated,
        "duplicate": False,
        "truncated": truncated,
    }


def _sanitize_workspaces_manifest(raw_manifest: Any) -> List[Dict[str, str]]:
    """Strip paths/unexpected keys from an untrusted edge workspace manifest."""
    if not isinstance(raw_manifest, list):
        return []
    cleaned: List[Dict[str, str]] = []
    for entry in raw_manifest:
        if not isinstance(entry, dict):
            continue
        ws_id = sanitize_identifier(str(entry.get("workspace_id") or ""))
        if not ws_id:
            continue
        state_val = sc._VALID_EDGE_WORKSPACE_STATES.get(
            str(entry.get("state") or "").strip().lower(),
            "enrolled",
        )
        label_val = coerce_text(mask_secrets(str(entry.get("label") or ""))).strip()[:128]
        item: Dict[str, str] = {
            "workspace_id": ws_id,
            "label": label_val,
            "state": state_val,
        }
        proj_val = sc._normalize_edge_project_slug(entry.get("project"))
        if proj_val:
            item["project"] = proj_val
        cleaned.append(item)
    return cleaned


@router.get("/api/edge/hosts/{host_id}/harnesses")
async def list_edge_host_harnesses_endpoint(
    host_id: str,
    stale_after_s: int = Query(default=120, ge=1, le=86400),
) -> Dict[str, Any]:
    clean_host = coerce_text(mask_secrets(str(host_id or ""))).strip()[:96]
    if not clean_host:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid host_id.",
        )
    harnesses = await asyncio.to_thread(
        list_host_harnesses,
        host_id=clean_host,
        stale_after_s=stale_after_s,
    )
    return mask_secrets_recursive(
        {"ok": True, "host_id": clean_host, "harnesses": harnesses, "count": len(harnesses)}
    )


@router.get("/api/edge/hosts/{host_id}/workspaces")
async def list_edge_host_workspaces_endpoint(host_id: str) -> Dict[str, Any]:
    clean_host = sanitize_identifier(host_id)
    if not clean_host or clean_host != str(host_id or "").strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid host_id.",
        )
    rows = await asyncio.to_thread(list_host_workspaces, host_id=clean_host)
    workspaces: List[Dict[str, Any]] = []
    for row in rows:
        ws_id = sanitize_identifier(str(row.get("workspace_id") or ""))
        if not ws_id:
            continue
        state_val = sc._VALID_EDGE_WORKSPACE_STATES.get(
            str(row.get("state") or "").strip().lower(),
            "enrolled",
        )
        connected = bool(
            (sess := sc._EDGE_SESSIONS.get(f"{clean_host}:{ws_id}")) and sess.is_live()
        )
        workspaces.append(
            {
                "workspace_id": ws_id,
                "label": coerce_text(mask_secrets(str(row.get("label") or ""))).strip()[:128],
                "state": state_val,
                "connected": connected,
                "last_seen": coerce_text(mask_secrets(str(row.get("last_seen") or ""))).strip(),
            }
        )
    return mask_secrets_recursive(
        {"ok": True, "host_id": clean_host, "workspaces": workspaces, "count": len(workspaces)}
    )


_HOST_LEASE_TTL_S = 600.0
_MAX_PENDING_FENCE_HOSTS = 256
_MAX_PENDING_FENCES_PER_HOST = 64
_PENDING_HOST_FENCES: "OrderedDict[str, deque[Dict[str, Any]]]" = OrderedDict()


def queue_pending_host_fence(host_id: str, fence_frame: Dict[str, Any]) -> None:
    clean_host = coerce_text(mask_secrets(str(host_id or ""))).strip()
    if not clean_host:
        return
    bucket = sc._PENDING_HOST_FENCES.get(clean_host)
    if bucket is None:
        while len(sc._PENDING_HOST_FENCES) >= sc._MAX_PENDING_FENCE_HOSTS:
            sc._PENDING_HOST_FENCES.popitem(last=False)
        bucket = deque(maxlen=sc._MAX_PENDING_FENCES_PER_HOST)
        sc._PENDING_HOST_FENCES[clean_host] = bucket
    else:
        sc._PENDING_HOST_FENCES.move_to_end(clean_host)
    bucket.append(dict(fence_frame))


async def deliver_pending_host_fences(session: sc._EdgeSession) -> List[Dict[str, Any]]:
    """Flush any pending Control Lane ``fence_epoch`` frames queued for ``session.device_id``."""
    pending = list(sc._PENDING_HOST_FENCES.pop(session.device_id, ()))
    delivered: List[Dict[str, Any]] = []
    for frame in pending:
        try:
            await session.send_frame(frame, priority=0)
            delivered.append(frame)
        except Exception:
            sc.queue_pending_host_fence(session.device_id, frame)
            break
    return delivered


def _sweep_expired_host_leases_sync(
    *,
    now: Optional[float] = None,
    candidate_hosts: Optional[List[str]] = None,
    db_path: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    now_ts = float(now) if now is not None else time.time()
    now_iso = datetime.now(timezone.utc).isoformat()
    healthy_pool = [
        coerce_text(mask_secrets(str(h))).strip() for h in (candidate_hosts or []) if str(h).strip()
    ]
    conn = get_swarm_store_conn(db_path)
    failovers: List[Dict[str, Any]] = []
    with _SWARM_LOCK:
        if conn.in_transaction:
            conn.rollback()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            expired_rows = conn.execute(
                "SELECT lease_key, bot_slug, host_id, scope_path, fencing_token, expires_at, summary"
                " FROM host_leases WHERE expires_at <= ? ORDER BY lease_key;",
                (now_ts,),
            ).fetchall()
            for lrow in expired_rows:
                stale_host = str(lrow["host_id"] or "")
                bot_slug = str(lrow["bot_slug"] or "")
                scope_path = str(lrow["scope_path"] or "")
                old_token = int(lrow["fencing_token"] or 0)
                lease_key = str(lrow["lease_key"] or "")

                # Pick healthy replacement host Y != stale_host if available.
                target_host = ""
                for cand in healthy_pool:
                    if cand != stale_host:
                        target_host = cand
                        break

                order_rows = conn.execute(
                    "SELECT order_id, bot_slug, epoch, status, payload_json"
                    " FROM work_orders"
                    " WHERE bot_slug = ?"
                    " AND status NOT IN ("
                    "'DONE', 'FAILED', 'BLOCKED', 'NEEDS_HUMAN', 'FENCED', 'PAUSED', 'CANCELLED'"
                    ")"
                    " ORDER BY order_id;",
                    (bot_slug,),
                ).fetchall()

                matched_orders = []
                for orow in order_rows:
                    payload: Dict[str, Any] = {}
                    if orow["payload_json"]:
                        try:
                            parsed = json.loads(str(orow["payload_json"]))
                            if isinstance(parsed, dict):
                                payload = parsed
                        except json.JSONDecodeError:
                            payload = {}
                    assigned_host = str(
                        payload.get("assigned_host") or payload.get("host_id") or ""
                    ).strip()
                    if assigned_host and assigned_host != stale_host:
                        continue
                    order_scope = str(payload.get("scope_path") or "").strip()
                    if order_scope and scope_path and order_scope != scope_path:
                        continue
                    matched_orders.append((orow, payload))

                if not matched_orders:
                    paused_rows = conn.execute(
                        "SELECT payload_json FROM work_orders"
                        " WHERE bot_slug = ? AND status = 'PAUSED';",
                        (bot_slug,),
                    ).fetchall()
                    has_paused_on_host = False
                    for prow in paused_rows:
                        p_payload: Dict[str, Any] = {}
                        if prow["payload_json"]:
                            try:
                                parsed_p = json.loads(str(prow["payload_json"]))
                                if isinstance(parsed_p, dict):
                                    p_payload = parsed_p
                            except json.JSONDecodeError:
                                p_payload = {}
                        p_host = str(
                            p_payload.get("assigned_host") or p_payload.get("host_id") or ""
                        ).strip()
                        if not p_host or p_host == stale_host:
                            has_paused_on_host = True
                            break
                    if has_paused_on_host:
                        continue
                    lease_summary = str(lrow["summary"] or "")
                    if not target_host and "[fenced]" in lease_summary:
                        continue
                    new_epoch = old_token + 1
                    next_summary = (
                        lease_summary
                        if target_host or "[fenced]" in lease_summary
                        else (f"{lease_summary} [fenced]".strip())
                    )
                    conn.execute(
                        "UPDATE host_leases SET fencing_token = ?, host_id = ?, expires_at = ?, summary = ?"
                        " WHERE lease_key = ?;",
                        (
                            new_epoch,
                            target_host or stale_host,
                            now_ts + sc._HOST_LEASE_TTL_S
                            if target_host
                            else float(lrow["expires_at"]),
                            next_summary,
                            lease_key,
                        ),
                    )
                    fence_frame = {
                        "type": "fence_epoch",
                        "order_id": scope_path or lease_key,
                        "bot_slug": bot_slug,
                        "stale_host": stale_host,
                        "target_host": target_host,
                        "stale_epoch": old_token,
                        "fencing_epoch": new_epoch,
                        "reason": "lease_ttl_expired",
                    }
                    failovers.append(fence_frame)
                    continue

                for orow, payload in matched_orders:
                    order_id = str(orow["order_id"] or "")
                    prev_epoch = max(int(orow["epoch"] or 0), old_token)
                    new_epoch = prev_epoch + 1
                    last_checkpoint = str(
                        payload.get("last_checkpoint_ref") or f"swarm/wip/{order_id}/e{prev_epoch}"
                    )
                    payload["fenced_by_lease_expiry"] = True
                    payload["stale_host"] = stale_host
                    payload["assigned_host"] = target_host
                    payload["resume_from_checkpoint"] = last_checkpoint
                    payload["fenced_at"] = now_iso
                    next_status = "HANDOFF" if target_host else "FENCED"
                    conn.execute(
                        "UPDATE work_orders SET epoch = ?, status = ?, payload_json = ?, updated_at = ?"
                        " WHERE order_id = ?;",
                        (
                            new_epoch,
                            next_status,
                            coerce_text(mask_secrets(json.dumps(payload, ensure_ascii=False))),
                            now_iso,
                            order_id,
                        ),
                    )
                    lease_summary = str(lrow["summary"] or "")
                    next_summary = (
                        lease_summary
                        if next_status != "FENCED" or "[fenced]" in lease_summary
                        else (f"{lease_summary} [fenced]".strip())
                    )
                    conn.execute(
                        "UPDATE host_leases SET fencing_token = ?, host_id = ?, expires_at = ?, summary = ?"
                        " WHERE lease_key = ?;",
                        (
                            new_epoch,
                            target_host or stale_host,
                            now_ts + sc._HOST_LEASE_TTL_S
                            if target_host
                            else float(lrow["expires_at"]),
                            next_summary,
                            lease_key,
                        ),
                    )
                    fence_frame = {
                        "type": "fence_epoch",
                        "order_id": order_id,
                        "bot_slug": bot_slug,
                        "stale_host": stale_host,
                        "target_host": target_host,
                        "stale_epoch": prev_epoch,
                        "fencing_epoch": new_epoch,
                        "checkpoint_ref": last_checkpoint,
                        "status": next_status,
                        "reason": "lease_ttl_expired",
                    }
                    failovers.append(fence_frame)
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
    return failovers


async def sweep_expired_host_leases(
    *,
    now: Optional[float] = None,
    candidate_hosts: Optional[List[str]] = None,
    db_path: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Detect host leases expired past 10-min TTL, bump epoch ``e<N+1>``, failover to Host Y, and fence Host X."""
    if candidate_hosts is None:
        candidate_hosts = [s.device_id for s in sc._EDGE_SESSIONS.values() if s.is_live()]
    failovers = await asyncio.to_thread(
        sc._sweep_expired_host_leases_sync,
        now=now,
        candidate_hosts=candidate_hosts,
        db_path=db_path,
    )
    for event in failovers:
        stale_host = str(event.get("stale_host") or "")
        if not stale_host:
            continue
        matching_sessions = [s for s in sc._EDGE_SESSIONS.values() if s.device_id == stale_host]
        if matching_sessions:
            for sess in matching_sessions:
                try:
                    await sess.send_frame(event, priority=0)
                except Exception:
                    sc.queue_pending_host_fence(stale_host, event)
        else:
            sc.queue_pending_host_fence(stale_host, event)
    return failovers


_HOST_LEASE_SWEEP_DEFAULT_INTERVAL_S = 60.0
_HOST_LEASE_SWEEP_MIN_INTERVAL_S = 5.0


async def _host_lease_sweeper_loop(interval_s: Optional[float] = None) -> None:
    if interval_s is None:
        raw = os.environ.get("BOTEX_HOST_LEASE_SWEEP_INTERVAL_S", "").strip()
        if raw:
            try:
                parsed = float(raw)
            except ValueError:
                parsed = sc._HOST_LEASE_SWEEP_DEFAULT_INTERVAL_S
            if not math.isfinite(parsed):
                parsed = sc._HOST_LEASE_SWEEP_DEFAULT_INTERVAL_S
        else:
            parsed = sc._HOST_LEASE_SWEEP_DEFAULT_INTERVAL_S
        if parsed <= 0:
            return
        sleep_s = max(sc._HOST_LEASE_SWEEP_MIN_INTERVAL_S, parsed)
    else:
        if not math.isfinite(interval_s) or interval_s <= 0:
            return
        sleep_s = float(interval_s)

    while True:
        await asyncio.sleep(sleep_s)
        try:
            failovers = await sc.sweep_expired_host_leases()
            if failovers:
                sc.logger.info(
                    "Host lease sweeper fenced %d expired lease(s).",
                    len(failovers),
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            sc.logger.warning("Host lease sweeper tick failed: %s", type(exc).__name__)
