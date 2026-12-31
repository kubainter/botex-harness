# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Task, approval, and workspace-freeze routes."""

from __future__ import annotations

import asyncio
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Header, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

import server as botex_server
from botex.approval import default_approval_manager
from botex.config import workspace_unmappable_reason, workspace_unmappable_result
from botex.core.capability_preflight import preflight_result_payload, preflight_task_capabilities
from botex.core.review_preflight import preflight_review_scope, review_preflight_payload
from botex.core.swarm_store import list_workspace_freezes, unfreeze_workspace
from botex.core.tool_executor import (
    ToolExecutor,
    edge_executor_capability_ceiling,
    execution_host_metadata,
)
from botex.engine import _workspace_frozen_result
from botex.events import EventKind, emitter_or_none, get_emitter
from botex.security import mask_secrets, sanitize_identifier
from botex.server import server_cloud as sc
from botex.server._scrub import mask_secrets_recursive
from botex.server.pwa_gate import gate_cookie_from_headers, verify_gate_cookie
from botex.server.task_store import load_task_persistent

router = APIRouter()


class TaskCreateRequest(BaseModel):
    task: str
    files: List[str] = Field(default_factory=list)
    workspace_dir: str = ""
    model: str = ""
    profile: str = ""
    provider: str = ""
    mode: str = ""
    max_turns: int = 0
    max_tokens: int = 0
    max_duration_s: int = 0
    budget_limit_usd: float = -1.0
    allow_destructive: bool = False
    allow_exec: bool = False
    allow_net: bool = False
    net_allowed_hosts: List[str] = Field(default_factory=list)
    net_allowed_urls: List[str] = Field(default_factory=list)
    output_path: str = ""
    verify_command: str = ""
    requires_exec: bool = False
    recipe: str = ""
    allow_non_zdr: bool = False
    allow_expensive_model: bool = False
    approval_policy: str = ""
    executor: str = "botex"
    agent_type: str = "default"
    channel_id: str = ""
    channel_sender_slug: str = ""


class ApprovalDecisionRequest(BaseModel):
    approved: bool
    reason: str = ""
    remember: bool = False


class SentinelUnfreezeVerifyRequest(BaseModel):
    freeze_id: str = Field(..., min_length=1, max_length=128)
    justification: str = Field(..., min_length=8, max_length=500)
    requester_task_id: str = Field(default="", max_length=128)


# ---------------------------------------------------------------------------
# REST Endpoints: Tasks Management
# ---------------------------------------------------------------------------


def _update_task_progress(task_id: str, ev: Dict[str, Any]) -> None:
    """Fold one task event into the entry's live `progress` snapshot."""
    entry = sc._TASKS.get(task_id)
    if entry is None:
        return
    prog = entry.setdefault(
        "progress",
        {"turn": None, "max_turns": None, "cost_usd": None, "waiting_for": None},
    )
    kind, data = ev.get("kind"), ev.get("data") or {}
    if kind == EventKind.USAGE:
        prog["turn"] = data.get("turn", prog["turn"])
        prog["max_turns"] = data.get("max_turns", prog["max_turns"])
        prog["cost_usd"] = data.get("cost_usd", prog["cost_usd"])
        prog["waiting_for"] = None
    elif kind == EventKind.RETRY_WAIT:
        prog["waiting_for"] = "retry"
    elif kind == EventKind.APPROVAL_WAIT:
        prog["waiting_for"] = "approval"
    elif kind == EventKind.WAITING_FOR_INPUT:
        prog["waiting_for"] = "input"
    elif kind == EventKind.ATTEMPT_START:
        prog["waiting_for"] = "model"
    elif kind in (
        EventKind.ATTEMPT_END,
        EventKind.COMPLETION_PARSE,
        EventKind.TASK_STATE,
        EventKind.TOOL_CALL,
        EventKind.ERROR,
    ):
        prog["waiting_for"] = None


async def _task_event_pump(task_id: str, em) -> None:
    """Fan task events out to WS clients subscribed to this task, and fold
    each into the entry's live progress snapshot."""
    q = em.subscribe()
    try:
        while True:
            ev = await q.get()
            sc._update_task_progress(task_id, ev)
            for ws, subs in list(sc._WS_TASK_SUBS.items()):
                if task_id in subs:
                    sc._spawn_bg_task(
                        sc._send_ws_json_safe(
                            ws, {"type": "task_event", "task_id": task_id, "event": ev}
                        )
                    )
    except asyncio.CancelledError:
        pass
    finally:
        em.unsubscribe(q)


_RETRY_HINT_RE = re.compile(r"retry in ([0-9]+(?:\.[0-9]+)?)\s*s", re.IGNORECASE)


def _extract_retry_hint_s(res: Dict[str, Any]) -> Optional[float]:
    """Pull the provider's own retry hint out of a finished task result.

    The ``Retry-After`` header dies inside the retry layer, but providers
    also embed "Please retry in Xs" in the error text that survives into
    ``res["message"]`` / ``attempts[].message``. The hint is clamped to
    300s so a malformed body cannot park the provider for an hour.
    """
    texts = [res.get("message") or ""]
    for att in res.get("attempts") or []:
        if isinstance(att, dict):
            texts.append(str(att.get("message") or att.get("error") or ""))
    best: Optional[float] = None
    for text in texts:
        m = sc._RETRY_HINT_RE.search(str(text))
        if m:
            val = float(m.group(1))
            best = val if best is None else max(best, val)
    return None if best is None else min(best, 300.0)


def _note_provider_result(provider_name: str, res: Dict[str, Any]) -> None:
    """Feed a finished task's failure telemetry back into the rate limiter.

    A provider_rate_limited outcome opens the provider's cooldown window so
    queued tasks wait out the upstream reset instead of stampeding the same
    limit on the very next admission.
    """
    if not provider_name or not isinstance(res, dict):
        return
    kinds = {res.get("failure_kind")}
    for att in res.get("attempts") or []:
        if isinstance(att, dict):
            kinds.add(att.get("failure_kind"))
    if "provider_rate_limited" in kinds:
        cooldown_s = sc.get_rate_limiter().report_limited(
            provider_name, retry_after_s=sc._extract_retry_hint_s(res)
        )
        if cooldown_s > 0:
            sc.logger.info(
                "provider '%s' reported rate-limited; %.1fs cooldown applied",
                provider_name,
                cooldown_s,
            )


async def _run_task_worker(task_id: str, req: TaskCreateRequest) -> None:
    """Asynchronous background worker executing run_botex_task under semaphore control."""
    entry = sc._TASKS[task_id]
    entry["status"] = "QUEUED"
    em = get_emitter(task_id)
    pump = asyncio.create_task(sc._task_event_pump(task_id, em))
    executor = (getattr(req, "executor", "") or "botex").lower()
    if executor == "devin":
        # Retired executor (removed with the ACP bridge): clamp to the botex
        # engine so audit telemetry doesn't claim a devin run that never ran.
        executor = "botex"
    entry["executor"] = executor
    provider_name = ""
    edge_exec: Optional[ToolExecutor] = None
    persist_ws = req.workspace_dir
    try:
        # Provider admission throttle: wait on the provider's RPM budget
        # BEFORE taking a concurrency slot — a task parked on a provider
        # cooldown must not starve other providers' queue slots.
        provider_name, _ = sc.resolve_provider(req.provider or "")
        limiter = sc.get_rate_limiter()
        est_wait = limiter.wait_estimate(provider_name)
        if est_wait > 0:
            em.emit(
                EventKind.RETRY_WAIT,
                delay_s=round(est_wait, 2),
                reason="provider_rate_limit",
                provider=provider_name,
            )
        from botex.providers.rate_limiter import mark_admission_acquired

        waited_s = await limiter.acquire(provider_name)
        mark_admission_acquired(provider_name)
        if waited_s > 0:
            sc.logger.info(
                "task %s waited %.2fs on provider '%s' rate budget",
                task_id,
                waited_s,
                provider_name,
            )
        # Bounded concurrency: enforce engine semaphore
        edge_exec = sc._resolve_active_edge_executor(req.workspace_dir)
        if edge_exec is None and sc.is_edge_workspace_reference(req.workspace_dir):
            edge_miss = sc._emit_edge_resolution_miss(task_id, req.workspace_dir)
            persist_ws = ""
            entry["status"] = "FAILED"
            entry["result"] = edge_miss
            entry["result_data"] = {
                "ok": False,
                "status": "EDGE_SESSION_UNAVAILABLE",
                "failure_kind": "workspace_or_security",
                "error_code": "edge_offline",
                "message": edge_miss,
                "execution_host": {
                    "type": "unexecuted",
                    "reason": "edge_session_unavailable",
                },
            }
            return
        unmappable_reason = (
            None if edge_exec is not None else workspace_unmappable_reason(req.workspace_dir)
        )
        if unmappable_reason is not None:
            persist_ws = ""
            entry["status"] = "FAILED"
            failure = workspace_unmappable_result(req.workspace_dir, unmappable_reason)
            entry["result"] = failure["message"]
            entry["result_data"] = {
                **failure,
                "execution_host": {"type": "unexecuted", "reason": "workspace_unmappable"},
            }
            return
        effective_ws = (
            sc.resolve_workspace("")
            if edge_exec is not None
            else sc.resolve_workspace(req.workspace_dir)
        )
        persist_ws = "" if edge_exec is not None else req.workspace_dir
        async with botex_server._TASK_SEMAPHORE:
            ws_lock_ctx = (
                sc._get_edge_workspace_lock(edge_exec.session_key)
                if edge_exec is not None
                else None
            )
            if ws_lock_ctx is not None:
                await ws_lock_ctx.acquire()
            try:
                entry["status"] = "RUNNING"
                em.emit(EventKind.TASK_STATE, state="RUNNING", executor=executor)
                res = await sc.run_botex_task(
                    task=req.task,
                    files=req.files or None,
                    workspace_dir=effective_ws,
                    model=req.model,
                    profile=req.profile,
                    provider=req.provider,
                    mode=req.mode,
                    max_turns=req.max_turns or None,
                    max_tokens=req.max_tokens or None,
                    max_duration_s=req.max_duration_s or None,
                    budget_limit_usd=req.budget_limit_usd if req.budget_limit_usd >= 0 else None,
                    allow_destructive=True if req.allow_destructive else None,
                    allow_exec=True if req.allow_exec else None,
                    allow_net=True if req.allow_net else None,
                    net_allowed_hosts=req.net_allowed_hosts or None,
                    net_allowed_urls=req.net_allowed_urls or None,
                    output_path=req.output_path,
                    verify_command=req.verify_command,
                    requires_exec=req.requires_exec,
                    recipe=req.recipe,
                    allow_non_zdr=True if req.allow_non_zdr else None,
                    allow_expensive_model=True if req.allow_expensive_model else None,
                    approval_policy=req.approval_policy or None,
                    progress_cb=lambda kind, **data: em.emit(kind, **data),
                    tool_executor=edge_exec,
                    channel_id=req.channel_id,
                    channel_sender_slug=req.channel_sender_slug,
                    on_channel_message=sc._on_channel_message_ingest,
                )
            finally:
                if ws_lock_ctx is not None:
                    ws_lock_ctx.release()
            res["execution_host"] = execution_host_metadata(edge_exec, host_kind="cloud")
            entry["result_data"] = mask_secrets_recursive(res)
            entry["result"] = mask_secrets(res.get("summary") or res.get("message") or "")
            if res.get("ok"):
                entry["status"] = "DONE"
            elif res.get("status") == "CANCELLED":
                entry["status"] = "CANCELLED"
            else:
                entry["status"] = "FAILED"
            sc._note_provider_result(provider_name, res)
    except asyncio.CancelledError:
        entry["status"] = "CANCELLED"
        if not entry.get("result"):
            entry["result"] = "Task cancelled by operator."
        if not entry.get("result_data"):
            entry["result_data"] = {
                "ok": False,
                "status": "CANCELLED",
                "message": "Task cancelled by operator.",
            }
        raise
    except Exception as exc:
        masked_err = mask_secrets(str(exc))
        entry["status"] = "FAILED"
        entry["result"] = f"Task execution failed: {masked_err}"
        entry["result_data"] = {
            "ok": False,
            "status": "ERROR",
            "error": masked_err,
            "execution_host": execution_host_metadata(edge_exec, host_kind="cloud"),
        }
    finally:
        if isinstance(edge_exec, sc.RemoteWssToolExecutor):
            edge_exec.clear_task_cache(task_id)
        entry["finished_at"] = time.time()
        em.emit(EventKind.TASK_STATE, state=entry.get("status") or "DONE")
        await asyncio.to_thread(sc._save_task_persistent, task_id, entry, persist_ws)
        # Let the pump deliver the final task_state frame before teardown.
        await asyncio.sleep(0.1)
        pump.cancel()


@router.post("/api/tasks", status_code=status.HTTP_202_ACCEPTED)
async def create_task(
    req: TaskCreateRequest,
    request: Request,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
) -> Dict[str, Any]:
    """Delegate autonomous code editing task in the background with WAN idempotency protection."""
    botex_server._cleanup_tasks()
    sc._cleanup_idempotency_cache()

    clean_idem_key = sanitize_identifier(idempotency_key) if idempotency_key else ""
    if clean_idem_key and clean_idem_key in sc._IDEMPOTENCY_CACHE:
        cached = sc._IDEMPOTENCY_CACHE[clean_idem_key]
        existing_tid = cached.get("task_id")
        if existing_tid and existing_tid in sc._TASKS:
            existing_entry = sc._TASKS[existing_tid]
            return {
                "task_id": existing_tid,
                "status": existing_entry.get("status", "QUEUED"),
                "idempotent_replay": True,
            }

    # Task queue bounding
    max_queued = int(botex_server.load_config().get("engine", {}).get("max_queued_tasks", 32))
    active_count = sum(entry.get("status") in {"QUEUED", "RUNNING"} for entry in sc._TASKS.values())
    if active_count >= max_queued:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Task queue limit reached ({max_queued}).",
        )
    if req.task and len(req.task) > 65536:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Task prompt exceeds maximum allowed length (65536 characters).",
        )
    effective_prov = (req.provider or "").strip() or os.environ.get("BOTEX_PROVIDER", "").strip()
    avail_provs = ", ".join((botex_server.load_config().get("providers") or {}).keys())
    if not effective_prov:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Explicit 'provider' is required — delegation without one "
                f"silently routes to paid 'openrouter'. Specify one of: {avail_provs}."
            ),
        )
    resolved_prov, prov_cfg = sc.resolve_provider(effective_prov)
    if not prov_cfg:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown provider '{effective_prov}'. Available providers: {avail_provs}.",
        )
    req.provider = resolved_prov
    if req.max_turns and req.max_turns > 100:
        req.max_turns = 100
    if req.max_tokens and req.max_tokens > 32768:
        req.max_tokens = 32768
    if req.max_duration_s and req.max_duration_s > 7200:
        req.max_duration_s = 7200
    if req.budget_limit_usd > 25.0:
        req.budget_limit_usd = 25.0
    if req.files and len(req.files) > 200:
        req.files = req.files[:200]

    edge_exec = sc._resolve_active_edge_executor(req.workspace_dir)
    if edge_exec is None and sc.is_edge_workspace_reference(req.workspace_dir):
        edge_miss = sc._emit_edge_resolution_miss(uuid.uuid4().hex[:12], req.workspace_dir)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "ok": False,
                "status": "EDGE_SESSION_UNAVAILABLE",
                "error_code": "edge_offline",
                "message": edge_miss,
            },
        )
    # A live edge session is a valid mapping; only a non-edge request can be unmappable.
    unmappable_reason = (
        None if edge_exec is not None else workspace_unmappable_reason(req.workspace_dir)
    )
    if unmappable_reason is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=workspace_unmappable_result(req.workspace_dir, unmappable_reason),
        )
    freeze_target_ws = (
        req.workspace_dir if edge_exec is not None else sc.resolve_workspace(req.workspace_dir)
    )
    freeze_rec = sc._active_workspace_freeze(freeze_target_ws, tool_executor=edge_exec)
    if freeze_rec is not None:
        raise HTTPException(
            status_code=status.HTTP_423_LOCKED,
            detail=_workspace_frozen_result(freeze_rec),
        )

    preflight = preflight_task_capabilities(
        mode=req.mode,
        allow_destructive=True if req.allow_destructive else None,
        allow_exec=True if req.allow_exec else None,
        allow_net=True if req.allow_net else None,
        verify_command=req.verify_command,
        output_path=req.output_path,
        recipe=req.recipe,
        requires_exec=req.requires_exec,
        edge_capabilities=edge_executor_capability_ceiling(edge_exec),
    )
    if not preflight.ok:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=preflight_result_payload(preflight, task_id=""),
        )
    review_pf = preflight_review_scope(
        recipe=req.recipe,
        files=req.files,
        workspace_dir=freeze_target_ws,
        allow_git_read=bool(getattr(req, "allow_git_read", False)),
        allow_exec=bool(req.allow_exec),
    )
    if not review_pf.ok:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=review_preflight_payload(review_pf, task_id=""),
        )
    if review_pf.warnings:
        sc.logger.warning(
            "review_preflight warning files=%d shards=%d diff_first_hint=%s",
            review_pf.file_count,
            len(review_pf.suggested_shards),
            review_pf.diff_first_hint,
        )

    task_id = uuid.uuid4().hex[:12]
    entry = {
        "task_id": task_id,
        "task": mask_secrets(req.task),  # ZDR: scrub sensitive tokens
        "origin": sc._request_origin(request),
        # Original request params (masked) — enables retry/clone from the PWA.
        "request": mask_secrets_recursive(req.model_dump(exclude_none=True)),
        "status": "QUEUED",
        "created_at": time.time(),
        "finished_at": None,
        "result": None,
        "result_data": None,
        "async_task": None,
    }
    sc._TASKS[task_id] = entry
    persist_ws = (
        "" if sc._resolve_active_edge_executor(req.workspace_dir) is not None else req.workspace_dir
    )
    # Reserve the key before the first await: a concurrent retry must replay,
    # not slip past the check above and spawn a duplicate worker.
    if clean_idem_key:
        sc._IDEMPOTENCY_CACHE[clean_idem_key] = {
            "task_id": task_id,
            "created_at": time.time(),
            "response": {"task_id": task_id, "status": "QUEUED"},
        }
    try:
        await asyncio.to_thread(sc._save_task_persistent, task_id, entry, persist_ws)
    except BaseException:
        if clean_idem_key:
            sc._IDEMPOTENCY_CACHE.pop(clean_idem_key, None)
        sc._TASKS.pop(task_id, None)
        raise
    worker = asyncio.create_task(sc._run_task_worker(task_id, req))
    entry["async_task"] = worker
    res_dict = {"task_id": task_id, "status": "QUEUED"}
    return res_dict


@router.get("/api/tasks")
async def list_tasks(
    uncollected_only: bool = Query(default=False),
    origin: str = Query(default=""),
) -> Dict[str, Any]:
    """List registered background tasks (DCP sweep surface).

    `uncollected_only` narrows to terminal tasks whose result payload was
    never delivered (collected != true); `origin` filters by exact stored
    dispatch origin.
    """
    # Merge persisted + in-memory entries into a LOCAL view only — restoring
    # every historical file into _TASKS on each poll regrows RAM without bound.
    restored = await asyncio.to_thread(sc._load_tasks_persistent)
    merged: Dict[str, Dict[str, Any]] = dict(restored)
    merged.update(sc._TASKS)  # live in-memory entries win over stale disk copies
    tasks = []
    for tid, entry in list(merged.items()):
        status = entry.get("status")
        terminal = status in sc._TERMINAL_TASK_STATUSES
        if uncollected_only and (not terminal or entry.get("collected") is True):
            continue
        if origin and entry.get("origin") != origin:
            continue
        tasks.append(
            {
                "task_id": tid,
                "status": status,
                "created_at": entry.get("created_at"),
                "finished_at": entry.get("finished_at"),
                "origin": entry.get("origin", ""),
                "collected": entry.get("collected") is True,
            }
        )
    return {"tasks": tasks, "count": len(tasks)}


@router.get("/api/tasks/{task_id}")
async def get_task(task_id: str, request: Request) -> Dict[str, Any]:
    """Get status and structured result of a background task.

    DCP: returning a terminal payload marks the task `collected`
    (accounting-only; never gates access) and best-effort persists the
    flag so it survives restarts.
    """
    clean_tid = sanitize_identifier(task_id)
    if not clean_tid:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    if clean_tid not in sc._TASKS:
        # TTL evicts terminal entries from memory while their persisted
        # copy still exists — O(1) restore of this task only, merged on
        # the event loop so worker threads never mutate _TASKS.
        restored = await asyncio.to_thread(load_task_persistent, clean_tid)
        if restored is not None:
            restored["restored_at"] = time.time()
            sc._TASKS.setdefault(clean_tid, restored)
    if clean_tid not in sc._TASKS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    entry = sc._TASKS[clean_tid]
    if entry.get("status") in sc._TERMINAL_TASK_STATUSES and entry.get("collected") is not True:
        # Mark only as the terminal payload is actually returned.
        entry["collected"] = True
        entry["collected_at"] = time.time()
        entry["collected_by"] = sc._request_origin(request)
        # Re-persist so the flag survives restarts (the worker's finally-save
        # ran before collection). Edge-dispatched tasks persist to the
        # default tasks dir, mirroring the worker's persist_ws decision.
        persist_ws = (entry.get("request") or {}).get("workspace_dir") or ""
        if sc._resolve_active_edge_executor(persist_ws) is not None:
            persist_ws = ""
        await asyncio.to_thread(sc._save_task_persistent, clean_tid, entry, persist_ws)
    return {
        "task_id": clean_tid,
        "status": entry.get("status"),
        "created_at": entry.get("created_at"),
        "finished_at": entry.get("finished_at"),
        "result": entry.get("result"),
        "result_data": entry.get("result_data"),
        "task": entry.get("task"),
        "request": entry.get("request"),
        "executor": entry.get("executor"),
        "progress": entry.get("progress"),
        "session_id": entry.get("session_id") or (entry.get("result_data") or {}).get("session_id"),
        "turns": entry.get("turns") or [],
        "origin": entry.get("origin", ""),
        "collected": entry.get("collected") is True,
        "collected_at": entry.get("collected_at"),
        "collected_by": entry.get("collected_by", ""),
    }


@router.get("/api/tasks/{task_id}/events")
async def get_task_events(task_id: str, since: int = Query(default=0, ge=0)) -> Dict[str, Any]:
    """Gap-aware tail of the task's event buffer (WS is the push path)."""
    clean_tid = sanitize_identifier(task_id)
    if not clean_tid or clean_tid not in sc._TASKS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    em = emitter_or_none(clean_tid)
    if em is None:
        return {"events": [], "min_seq": 0, "dropped": 0}
    events, min_seq, dropped = em.events_since(int(since))
    return {"events": events, "min_seq": min_seq, "dropped": dropped}


@router.post("/api/tasks/{task_id}/cancel")
async def cancel_task(task_id: str) -> Dict[str, Any]:
    """Abort a running background task and cancel any pending operator approvals."""
    clean_tid = sanitize_identifier(task_id)
    if not clean_tid or clean_tid not in sc._TASKS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    entry = sc._TASKS[clean_tid]

    current_status = entry.get("status")
    if current_status in sc._TERMINAL_TASK_STATUSES:
        return {
            "ok": False,
            "task_id": clean_tid,
            "status": current_status,
            "message": f"Task already in terminal state '{current_status}'.",
        }

    # Abort pending approval actions for this task
    default_approval_manager.abort_task(clean_tid, reason="Task cancelled via API")

    # Cancel background worker task if active
    worker = entry.get("async_task")
    if worker and not worker.done():
        worker.cancel()

    req_data = entry.get("request", {})
    prov = (req_data.get("provider") or "").lower()
    mod = req_data.get("model") or ""
    if prov == "ollama" or "bielik" in mod.lower() or "ollama" in mod.lower():
        await asyncio.to_thread(sc._unload_ollama_model_sync, mod)

    entry["status"] = "CANCELLED"
    entry["result"] = "Task cancelled by operator."
    entry["result_data"] = {
        "ok": False,
        "status": "CANCELLED",
        "message": "Task cancelled by operator.",
    }
    entry["finished_at"] = time.time()
    return {"ok": True, "task_id": clean_tid, "status": "CANCELLED"}


def _require_operator_browser_session(request: Request) -> None:
    """Fail closed unless the caller is a human operator driving the cookie-gated PWA."""
    if request.scope.get("botex_principal") != "operator":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: operator browser session required",
        )
    if not sc._is_auth_configured():
        return
    headers = {
        key.encode("latin1", errors="ignore"): value.encode("latin1", errors="ignore")
        for key, value in request.headers.items()
    }
    if not verify_gate_cookie(gate_cookie_from_headers(headers)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: valid operator gate cookie required",
        )
    origin = request.headers.get("origin", "")
    host = request.headers.get("host", "")
    if not origin or not sc._is_allowed_origin(origin, host):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: allowlisted browser origin required",
        )
    if request.headers.get("x-agent-id"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: agent provenance cannot use operator endpoints",
        )


# ---------------------------------------------------------------------------
# REST Endpoints: Edge Workspace Freezes
# ---------------------------------------------------------------------------


def _public_workspace_freeze(rec: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "freeze_id": str(rec.get("freeze_id") or ""),
        "workspace_key": str(rec.get("workspace_key") or ""),
        "workspace_ref": str(rec.get("workspace_ref") or ""),
        "task_id": str(rec.get("task_id") or ""),
        "reason": str(rec.get("reason") or ""),
        "unconfirmed_files": list(rec.get("unconfirmed_files") or []),
        "exec_dirty": bool(rec.get("exec_dirty")),
        "escalated_hitl_only": bool(rec.get("escalated_hitl_only")),
        "probe_failures": int(rec.get("probe_failures") or 0),
        "created_at": str(rec.get("created_at") or ""),
    }


@router.get("/api/edge/freezes")
async def list_edge_workspace_freezes() -> Dict[str, Any]:
    freezes = await asyncio.to_thread(list_workspace_freezes)
    public = [mask_secrets_recursive(sc._public_workspace_freeze(rec)) for rec in freezes]
    return {"freezes": public, "count": len(public)}


@router.post("/api/edge/freezes/{freeze_id}/unfreeze")
async def operator_unfreeze_edge_workspace(freeze_id: str, request: Request) -> Dict[str, Any]:
    """Operator-only emergency clearance; deliberately bypasses the sentinel cooldown."""
    sc._require_operator_browser_session(request)
    clean_id = sanitize_identifier(freeze_id)
    if not clean_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid freeze_id format."
        )
    rec = await asyncio.to_thread(unfreeze_workspace, clean_id)
    if rec is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Workspace freeze not found."
        )
    sc.logger.warning(
        "operator_pwa cleared workspace freeze %s for %s",
        clean_id,
        rec.get("workspace_key") or "",
    )
    return {
        "ok": True,
        "cleared_by": "operator_pwa",
        "unfrozen": mask_secrets_recursive(sc._public_workspace_freeze(rec)),
    }


def _resolve_edge_session_for_freeze_key(workspace_key: str) -> Optional[sc._EdgeSession]:
    raw = str(workspace_key or "").strip()
    if raw.startswith("edge:") and "/" in raw:
        body = raw[len("edge:") :].strip("/")
        dev, ws = body.split("/", 1)
        return sc._EDGE_SESSIONS.get(f"{dev}:{ws}")
    return sc._resolve_edge_session(raw)


async def _edge_stat_probe_for_freeze(workspace_key: str, paths: List[str]) -> Dict[str, Any]:
    session = sc._resolve_edge_session_for_freeze_key(workspace_key)
    if session is None or not session.is_live():
        return {"ok": False, "error": "edge session offline"}
    return await session.executor.execute(
        "edge_stat_and_hash",
        {"paths": list(paths or [])},
        Path("."),
        task_id="steward:ops-sentinel",
    )


@router.post("/api/bots/ops-sentinel/unfreeze-verify")
async def sentinel_unfreeze_verify(
    body: SentinelUnfreezeVerifyRequest, request: Request
) -> Dict[str, Any]:
    principal = str(request.scope.get("botex_principal") or "")
    if principal not in {"agent", "operator"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Bearer principal required."
        )
    from botex.ops.ops_sentinel import verify_and_unfreeze_via_sentinel

    requester_task_id = sanitize_identifier(
        str(request.headers.get("x-task-id") or body.requester_task_id or "")
    )
    freeze_id = str(body.freeze_id or request.query_params.get("freeze_id") or "")
    res = await verify_and_unfreeze_via_sentinel(
        freeze_id,
        requester_origin=sc._request_origin(request),
        requester_task_id=requester_task_id,
        justification=body.justification,
        edge_probe_fn=sc._edge_stat_probe_for_freeze,
    )
    return mask_secrets_recursive(res)


# ---------------------------------------------------------------------------
# REST Endpoints: Operator Approvals
# ---------------------------------------------------------------------------


@router.get("/api/approvals")
async def list_approvals(task_id: Optional[str] = Query(default=None)) -> Dict[str, Any]:
    """List pending actions awaiting human operator decision."""
    clean_tid = sanitize_identifier(task_id) if task_id else None
    actions = default_approval_manager.get_pending_actions(task_id=clean_tid)
    masked_actions = [mask_secrets_recursive(a) for a in actions]
    return {"pending_actions": masked_actions, "count": len(masked_actions)}


@router.post("/api/approvals/{action_id}/decide")
async def decide_approval(
    action_id: str, body: ApprovalDecisionRequest, request: Request
) -> Dict[str, Any]:
    """Submit operator decision for a pending action."""
    sc._require_operator_browser_session(request)
    clean_aid = sanitize_identifier(action_id)
    if not clean_aid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid action_id format.",
        )
    resolved = default_approval_manager.resolve(
        action_id=clean_aid,
        approved=body.approved,
        reason=body.reason,
        remember=body.remember,
    )
    if not resolved:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Action not found or already resolved",
        )
    return {
        "ok": True,
        "action_id": clean_aid,
        "approved": body.approved,
        "reason": mask_secrets(body.reason),
    }
