# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""
BoteX FastAPI Cloud Gateway & Remote MCP SSE Server
===================================================
Production-ready cloud gateway exposing BoteX harness capabilities:
1. Zero Friction Local / Strict Cloud Bearer Token authentication.
2. Remote Model Context Protocol (MCP): StreamableHTTP at /mcp/http, legacy SSE at /mcp/sse and /mcp/messages.
3. RESTful endpoints for health probes, OpenRouter wallet balance, autonomous task delegation,
   operator human-in-the-loop approvals, and workspace Memory Vault operations.
4. Real-time streaming chat over Server-Sent Events (POST /api/chat) and bidirectional WebSockets
   (WS /api/chat/ws) with a 15-second ping heartbeat and push notifications.

Invariant: Single-worker process (workers=1) for in-memory state consistency.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import hmac
import json
import logging
import math
import os
import re
import sqlite3
import sys
import threading
import time
import unicodedata
import uuid
from collections import Counter, OrderedDict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple

from botex import __version__ as _BOTEX_VERSION

# Ensure repository root is on sys.path
try:
    from botex.config import PROJECT_ROOT as _PROJECT_ROOT

    _root_dir = str(_PROJECT_ROOT)
except Exception:
    _current_dir = os.path.dirname(os.path.abspath(__file__))
    _root_dir = (
        os.path.dirname(os.path.dirname(_current_dir))
        if os.path.basename(_current_dir) in ("server", "core")
        else os.path.dirname(_current_dir)
    )

if _root_dir not in sys.path:
    sys.path.insert(0, _root_dir)

from urllib.parse import parse_qs, urlparse

from fastapi import (
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse, ServerSentEvent
from starlette.types import ASGIApp, Receive, Scope, Send

import server as botex_server
from botex.analytics import aggregate_stats, load_analytics
from botex.approval import (
    PendingAction,
    TaskAbortedError,
    _mask_edge_enrollment_text,
    default_approval_manager,
    format_action_preview,
)
from botex.catalog import (
    DEFAULT_TTL_HOURS,
    get_consolidated_models,
)
from botex.chat import (
    compact_session,
    default_chat_manager,
    stream_chat_turn,
    stream_voice_chat_turn,
)
from botex.config import (
    MCP_CLIENT_ORIGIN,
    WorkspaceOutOfBounds,
    analytics_setting,
    catalog_cache_file,
    get_bots_config,
    resolve_provider,
    resolve_workspace,
    workspace_unmappable_reason,
    workspace_unmappable_result,
)
from botex.core import blackbox, work_orders
from botex.core.arena_runner import ArenaRunner
from botex.core.blackbox import get_blackbox_stats
from botex.core.bot_router import (
    AUTO_DISPATCH_ALLOWED_MODES,
    auto_dispatch_decision,
    triage_order,
)
from botex.core.capability_preflight import preflight_result_payload, preflight_task_capabilities
from botex.core.context_guard import read_scratchpad
from botex.core.device_tokens import (
    _VALID_SCOPE_PREFIXES,
    DeviceTokenRecord,
    DeviceTokenStore,
    _normalize_scope,
    default_device_token_store,
)
from botex.core.review_preflight import preflight_review_scope, review_preflight_payload
from botex.core.swarm_store import (
    _SWARM_LOCK,
    SWARM_SCHEMA_VERSION,
    create_arena_session,
    create_backlog_item,
    create_channel,
    create_work_order,
    delete_backlog_item,
    extend_arena_session,
    get_active_leases,
    get_arena_session,
    get_backlog_item,
    get_bot,
    get_bot_brief,
    get_bot_specializations,
    get_channel,
    get_channels_brief_summary,
    get_latest_arena_for_channel,
    get_swarm_store_conn,
    get_work_order,
    get_workspace_drift_state,
    list_active_arena_sessions,
    list_active_brief_payloads,
    list_arena_turns,
    list_backlog_items,
    list_bots,
    list_bots_due_for_brief_review,
    list_channel_messages,
    list_channels,
    list_host_harnesses,
    list_host_workspaces,
    list_stale_queued_orders,
    list_work_order_events,
    list_work_orders,
    list_workspace_freezes,
    pause_bot,
    post_channel_message,
    record_bot_domain_turn,
    record_work_order_event,
    register_bot,
    resume_bot,
    sweep_expired_backlog_items,
    unfreeze_workspace,
    update_arena_session,
    update_backlog_item,
    update_work_order_status,
    upsert_bot_brief,
    upsert_host_harnesses,
    upsert_host_lease,
    upsert_host_workspaces,
    upsert_workspace_drift_state,
)
from botex.core.tool_executor import (
    ToolExecutor,
    edge_executor_capability_ceiling,
    execution_host_metadata,
    is_edge_workspace_reference,
    register_edge_executor_resolver,
    register_edge_workspace_registry,
)
from botex.engine import _active_workspace_freeze, _workspace_frozen_result, run_botex_task
from botex.events import EventKind, emitter_or_none, get_emitter
from botex.memory import (
    _get_index_db,
    _is_ledger_node,
    _resolve_scope_dirs,
    _sanitize_fts_query,
    delete_memory,
    find_graph_health,
    get_backlinks,
    list_memories,
    list_memory_projects,
    merge_memory_project,
    read_memory,
    save_memory,
    search_memory,
)
from botex.plugins import PluginVaultManager
from botex.rate_limiter import get_rate_limiter
from botex.security import (
    RESERVED_ORIGIN_AGENTS,
    coerce_text,
    filter_reserved_tags,
    mask_secrets,
    sanitize_identifier,
    sanitize_origin_claim,
)
from botex.server._scrub import mask_secrets_recursive, mask_stream_chunk
from botex.server.arena_routing import (
    build_routing_input,
    clamp_turn_budget,
    classify_execution_failure,
    resolve_speaker_route,
    validate_arena_resume,
    validate_arena_routing,
)
from botex.server.pwa_gate import (
    GATE_COOKIE,
    GATE_PAGE_HTML,
    GATE_PATH,
    GATE_TTL_SECONDS,
    gate_cookie_from_headers,
    issue_gate_cookie,
    verify_gate_cookie,
)
from botex.server.task_store import (
    load_task_persistent,
    load_tasks_persistent,
    save_task_persistent,
)
from botex.skills import delete_skill, get_skill, install_skill_async, list_skills
from botex.state import load_inflight_checkpoints
from botex.wallet import default_wallet_service

logger = logging.getLogger(__name__)

# Single-worker invariant for in-process state consistency
WORKERS_INVARIANT: int = 1
START_TIME: float = time.time()

# Shared reference to task repository in server
_TASKS: Dict[str, Dict[str, Any]] = botex_server._TASKS
_TERMINAL_TASK_STATUSES = botex_server._TERMINAL_TASK_STATUSES


def _save_task_persistent(task_id: str, entry: Dict[str, Any], workspace_dir: str = "") -> None:
    """Persist task metadata and receipt to .botex/tasks/<task_id>.json across server restarts."""
    save_task_persistent(task_id, entry, workspace_dir)


def _load_tasks_persistent(workspace_dir: str = "") -> Dict[str, Dict[str, Any]]:
    """Disk scan only — returns a fresh dict; callers merge into _TASKS
    on the event loop so worker threads never mutate shared state."""
    return load_tasks_persistent(workspace_dir)


# WAN Reliability: Idempotency Cache & SSE Event Replay Buffer
_IDEMPOTENCY_CACHE: Dict[str, Dict[str, Any]] = {}
_SSE_REPLAY_BUFFER: Dict[str, List[Dict[str, Any]]] = {}
_MAX_REPLAY_EVENTS_PER_SESSION: int = 100
_IDEMPOTENCY_TTL_SECONDS: float = 86400.0
# Remote MCP SSE: GET /mcp/sse binds session_id to its client IP, so a
# session id lifted from logs cannot be driven from a different peer.
_SSE_SESSION_BINDINGS: Dict[str, Dict[str, Any]] = {}
_SSE_SESSION_BINDINGS_CAP: int = 10_000


def _bind_sse_session(session_id: str, client_ip: str, principal: str = "operator") -> None:
    while len(_SSE_SESSION_BINDINGS) >= _SSE_SESSION_BINDINGS_CAP:
        _SSE_SESSION_BINDINGS.pop(next(iter(_SSE_SESSION_BINDINGS)), None)
    _SSE_SESSION_BINDINGS[session_id] = {
        "ip": client_ip,
        "created": time.time(),
        "principal": str(principal or "operator"),
    }


def _cleanup_idempotency_cache() -> None:
    """Evict expired idempotency keys older than TTL."""
    now = time.time()
    expired = [
        k
        for k, v in _IDEMPOTENCY_CACHE.items()
        if now - v.get("created_at", 0) > _IDEMPOTENCY_TTL_SECONDS
    ]
    for k in expired:
        _IDEMPOTENCY_CACHE.pop(k, None)


def _record_sse_event(
    session_id: str, event_id: str, event_type: str, data: Dict[str, Any]
) -> None:
    """Store SSE event in session replay ring buffer."""
    buf = _SSE_REPLAY_BUFFER.setdefault(session_id, [])
    buf.append(
        {
            "id": event_id,
            "event": event_type,
            "data": data,
            "timestamp": time.time(),
        }
    )
    if len(buf) > _MAX_REPLAY_EVENTS_PER_SESSION:
        _SSE_REPLAY_BUFFER[session_id] = buf[-_MAX_REPLAY_EVENTS_PER_SESSION:]


def _get_sse_replay_events(session_id: str, last_event_id: Optional[str]) -> List[Dict[str, Any]]:
    """Return missed SSE events occurring after last_event_id."""
    buf = _SSE_REPLAY_BUFFER.get(session_id, [])
    if not buf or not last_event_id:
        return []
    # Find index of last_event_id
    idx = -1
    for i, ev in enumerate(buf):
        if ev["id"] == last_event_id:
            idx = i
            break
    if idx != -1 and idx + 1 < len(buf):
        return buf[idx + 1 :]
    return []


# Connected WebSockets for real-time push notifications with serialization locks
_ACTIVE_WEBSOCKETS: Dict[WebSocket, asyncio.Lock] = {}

# Per-socket task-event subscriptions (server-side filter — task telemetry is
# pushed only to clients that subscribed to that specific task_id).
_WS_TASK_SUBS: Dict[WebSocket, set] = {}


_active_chat_tasks: dict[str, asyncio.Task] = {}


def _unload_ollama_model_sync(model_name: str = "") -> None:
    """Best-effort async/sync unload of an Ollama model from VRAM."""
    import urllib.request

    try:
        cfg = botex_server.load_config().get("providers", {}).get("ollama", {})
        base_url = cfg.get("base_url", "http://127.0.0.1:11434/v1")
        clean_base = base_url.rstrip("/").removesuffix("/v1")
        endpoint = f"{clean_base}/api/generate"
        payload = json.dumps(
            {"model": model_name or "Bielik-4.5B-v3.0-Instruct.Q4_K_M", "keep_alive": 0}
        ).encode("utf-8")
        req = urllib.request.Request(
            endpoint, data=payload, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=3):
            pass
    except Exception:
        pass


def _load_and_aggregate_analytics_sync(days: Optional[int]) -> Dict[str, Any]:
    return aggregate_stats(load_analytics(), days)


async def _send_ws_json_safe(ws: WebSocket, payload: Dict[str, Any]) -> bool:
    """Send JSON payload to a WebSocket connection serialized under its mutex lock."""
    lock = _ACTIVE_WEBSOCKETS.get(ws)
    if lock is None:
        return False
    try:
        async with lock:
            await ws.send_json(payload)
        return True
    except Exception:
        _ACTIVE_WEBSOCKETS.pop(ws, None)
        return False


_BG_TASKS: set[asyncio.Task[Any]] = set()


def _spawn_bg_task(
    coro: Any, loop: Optional[asyncio.AbstractEventLoop] = None
) -> asyncio.Task[Any]:
    task = loop.create_task(coro) if loop is not None else asyncio.ensure_future(coro)
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)
    return task


def _broadcast_approval_request(action: PendingAction) -> None:
    """Notify connected WebSockets and live Edge Daemons when an action requires approval."""
    # Zero Data Retention: mask secrets in approval preview and params (CWE-312)
    masked_action = mask_secrets_recursive(action.to_dict())
    action_id = str(masked_action.get("id") or masked_action.get("action_id") or "").strip()
    tool_name = str(
        masked_action.get("tool_name")
        or masked_action.get("tool")
        or masked_action.get("name")
        or "akcja"
    ).strip()
    params = masked_action.get("params") if isinstance(masked_action.get("params"), dict) else {}
    summary_source = (
        masked_action.get("description")
        or masked_action.get("reason")
        or masked_action.get("preview")
        or (params.get("command") if tool_name in {"run_command", "exec_command"} else "")
    )
    summary = " ".join(str(summary_source or "").split())[:240]
    _emit_swarm_watch_to_edge(
        kind="approval_required",
        severity="action",
        title=f"Wymagane zatwierdzenie: {tool_name}",
        summary=summary,
        deep_link_hash=f"#approvals?id={action_id}" if action_id else "#approvals",
        order_id=action_id,
    )
    if not _ACTIVE_WEBSOCKETS:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.debug("No active event loop to broadcast approval request")
        return

    payload = {
        "type": "approval_required",
        "action": masked_action,
    }
    for ws in list(_ACTIVE_WEBSOCKETS.keys()):
        _spawn_bg_task(_send_ws_json_safe(ws, payload), loop=loop)


default_approval_manager.add_listener(_broadcast_approval_request)


def _broadcast_swarm_event(event_type: str, payload: Dict[str, Any]) -> None:
    """Best-effort fan-out of a realtime swarm event to connected PWA WebSockets and Edge Watch."""
    masked = mask_secrets_recursive(payload)
    _maybe_emit_swarm_watch_from_broadcast(event_type, masked if isinstance(masked, dict) else {})
    if not _ACTIVE_WEBSOCKETS:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.debug("No active event loop to broadcast swarm event")
        return
    # ``type`` is the envelope discriminator; payload keys may never shadow it.
    envelope: Dict[str, Any] = {"type": event_type}
    if isinstance(masked, dict):
        envelope.update({k: v for k, v in masked.items() if k != "type"})
    for ws in list(_ACTIVE_WEBSOCKETS.keys()):
        _spawn_bg_task(_send_ws_json_safe(ws, envelope), loop=loop)


def _broadcast_channel_message(channel_id: str, message: Dict[str, Any]) -> None:
    """Best-effort fan-out of a posted channel message to connected PWA WebSockets."""
    _broadcast_swarm_event("channel_message", {"channel_id": channel_id, "message": message})


def _broadcast_arena_update(session: Dict[str, Any]) -> None:
    """Best-effort WS fan-out of an arena session state change to PWA sockets."""
    if not isinstance(session, dict):
        return
    _broadcast_swarm_event(
        "arena_update",
        {
            "channel_id": str(session.get("channel_id") or ""),
            "arena": _public_arena(session),
        },
    )


def _spawn_arena_tick(channel_id: str) -> None:
    """Non-blocking arena tick: a posted channel message may wake the runner.

    Best-effort — the DB probe + stateless advance run as a detached asyncio
    task, so callers stay synchronous and SQLite work stays off the loop.
    """
    clean_chan = sanitize_identifier(str(channel_id or ""))
    if not clean_chan:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _spawn_bg_task(_arena_tick_for_channel(clean_chan), loop=loop)


async def _arena_tick_for_channel(channel_id: str) -> None:
    """Advance the channel's running arena session, if any (coalesced)."""
    try:
        session = await asyncio.to_thread(get_latest_arena_for_channel, channel_id)
        if session is None or str(session.get("status") or "") != "running":
            return
        await _get_arena_runner().advance_session(str(session.get("arena_id") or ""))
    except Exception:
        logger.debug("arena tick failed for channel %s", channel_id, exc_info=True)


async def _arena_poll_loop(interval_s: float = 15.0) -> None:
    """Lightweight SQLite poll fallback while any arena session is running."""
    while True:
        await asyncio.sleep(interval_s)
        try:
            active = await asyncio.to_thread(list_active_arena_sessions)
            for sess in active:
                aid = str(sess.get("arena_id") or "")
                if aid:
                    await _get_arena_runner().advance_session(aid)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("arena poll loop iteration failed", exc_info=True)


def _on_channel_message_ingest(channel_id: str, message: Dict[str, Any]) -> None:
    """Channel-message ingress: WS fan-out + non-blocking arena wake."""
    _broadcast_channel_message(channel_id, message)
    _spawn_arena_tick(channel_id)


# ---------------------------------------------------------------------------
# Pydantic Request Models
# ---------------------------------------------------------------------------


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


class BlackboxIncidentRequest(BaseModel):
    session_id: Optional[str] = Field(default=None, max_length=128)
    workspace_dir: Optional[str] = Field(default=None, max_length=1024)
    message_timestamp: Optional[int] = None
    offender: Optional[str] = Field(default=None, max_length=128)
    violation_code: str = Field(..., min_length=1, max_length=16)
    severity: str = Field(default="REJECT", max_length=16)
    enforcement_action: str = Field(default="PENALTY_LOGGED", max_length=32)
    evidence_snippet: str = Field(default="", max_length=2000)
    skill_recipe: str = Field(default="botex-chat-mode", max_length=64)


_ALLOWED_CALLER_MEMORY_STATUS: Dict[str, str] = {
    "active": "active",
    "candidate": "candidate",
}


class MemorySaveRequest(BaseModel):
    title: str
    content: str
    kind: str = "context"
    tags: List[str] = Field(default_factory=list)
    memory_id: Optional[str] = None
    origin: str = "cloud_api"
    scope: str = "local"
    workspace_dir: str = "."
    project: Optional[str] = None
    status: str = "active"


class ChatRequest(BaseModel):
    message: str
    session_id: Optional[str] = None
    workspace_dir: str = ""
    model: str = ""
    provider: str = ""
    profile: str = ""
    system_prompt: Optional[str] = None


class SaveChatToMemoryRequest(BaseModel):
    workspace_dir: str = ""
    title: Optional[str] = None
    kind: str = "context"
    scope: str = "local"
    content: Optional[str] = None
    tags: Optional[List[str]] = None


class SkillInstallRequest(BaseModel):
    name: str = ""
    content: str = ""
    source_url: str = ""
    origin_repo: str = ""
    version: str = ""
    commit_sha: str = ""
    description: str = ""
    taxonomy: Optional[List[str]] = None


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


class PluginResolveRequest(BaseModel):
    name: str
    action: str
    workspace_dir: str = "."


class VisionInspectRequest(BaseModel):
    image_base64: str
    prompt_hint: str = ""
    reference_hash: Optional[int] = None
    task_id: Optional[str] = None
    workspace_dir: str = "."


class EdgeTokenIssueRequest(BaseModel):
    device_id: str
    workspace_id: str
    scopes: Optional[List[str]] = None
    ttl_s: Optional[int] = None
    label: str = ""


class EdgeTokenUpgradeRequest(BaseModel):
    device_id: str
    workspace_id: str
    replace_jti: Optional[str] = None
    scopes: Optional[List[str]] = None
    ttl_s: Optional[int] = None
    label: str = "Workstation"


class EdgeEnrollRequest(BaseModel):
    device_id: str
    workspace_id: str
    scopes: Optional[List[str]] = None
    ttl_s: Optional[int] = None
    label: str = ""
    reason: str = ""


class EdgeDelegateRequest(BaseModel):
    device_id: str = ""
    workspace_id: str = ""
    skill: str
    sha256: str = ""
    params: Dict[str, Any] = Field(default_factory=dict)
    task: str = ""
    require_approval: Optional[bool] = None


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


_DELEGATE_FORBIDDEN_PARAM_KEYS = frozenset(
    {
        "command",
        "cmd",
        "shell",
        "script",
        "code",
        "eval",
        "exec",
        "argv",
        "args",
        "powershell",
        "pwsh",
        "bash",
    }
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _find_forbidden_delegate_key(obj: Any, _depth: int = 0) -> Optional[str]:
    if _depth > 8:
        return "nesting_depth_exceeded"
    if isinstance(obj, dict):
        for k, v in obj.items():
            norm_k = unicodedata.normalize("NFKC", str(k)).strip().lower()
            if norm_k in _DELEGATE_FORBIDDEN_PARAM_KEYS:
                return norm_k
            nested = _find_forbidden_delegate_key(v, _depth + 1)
            if nested:
                return nested
    elif isinstance(obj, list):
        for item in obj:
            nested = _find_forbidden_delegate_key(item, _depth + 1)
            if nested:
                return nested
    return None


def _validate_delegate_params_safe(params: Any) -> Dict[str, Any]:
    if params is None:
        return {}
    if not isinstance(params, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Delegation params must be a JSON object.",
        )
    forbidden = _find_forbidden_delegate_key(params)
    if forbidden:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Forbidden delegation parameter key '{forbidden}'. Raw shell/command execution is disallowed.",
        )
    try:
        encoded = json.dumps(params, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Delegation params must be JSON-serializable.",
        ) from exc
    if len(encoded) > 32768:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Delegation params exceed 32 KiB limit.",
        )
    return dict(params)


from contextlib import asynccontextmanager, suppress

# ---------------------------------------------------------------------------
# FastAPI Application & Middlewares
# ---------------------------------------------------------------------------


_WARMUP_COMPLETED = False
_MAX_TASK_CACHE_BYTES = 8 * 1024 * 1024
_EDGE_PING_INTERVAL_S = 30.0
_TRUSTED_PROXY_HOSTS = frozenset({"127.0.0.1", "::1"})
_INTERRUPTED_INFLIGHT_TASKS: List[Dict[str, Any]] = []


class _GatewayRateLimiter:
    """Sliding-window per-client HTTP/WSS limiter for the cloud gateway."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: Dict[str, List[float]] = {}

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()

    def check_allow(self, client_key: str) -> tuple[bool, float]:
        raw_rpm = os.environ.get("BOTEX_GATEWAY_RPM", "240").strip()
        try:
            limit = int(raw_rpm)
        except ValueError:
            limit = 240
        if limit <= 0:
            return True, 0.0
        now = time.monotonic()
        cutoff = now - 60.0
        key = (client_key or "unknown")[:64]
        with self._lock:
            if len(self._hits) > 4096 and key not in self._hits:
                stale = [
                    k for k, ts_list in self._hits.items() if not ts_list or ts_list[-1] < cutoff
                ]
                for k in stale[:1024]:
                    self._hits.pop(k, None)
                if len(self._hits) > 4096:
                    self._hits.pop(next(iter(self._hits)), None)
            timestamps = [t for t in self._hits.get(key, []) if t >= cutoff]
            if len(timestamps) >= limit:
                retry_after = max(0.1, 60.0 - (now - timestamps[0]))
                self._hits[key] = timestamps
                return False, retry_after
            timestamps.append(now)
            self._hits[key] = timestamps
            return True, 0.0


_GATEWAY_RATE_LIMITER = _GatewayRateLimiter()


def _extract_client_ip_from_scope(scope: Dict[str, Any]) -> str:
    """Return peer IP, honoring X-Forwarded-For only from trusted local reverse proxy."""
    client = scope.get("client")
    peer_host = str(client[0]) if client and len(client) > 0 else ""
    if peer_host in _TRUSTED_PROXY_HOSTS:
        headers = dict(scope.get("headers") or [])
        xff = headers.get(b"x-forwarded-for", b"").decode("latin1", errors="ignore").strip()
        if xff:
            # The rightmost entry is the address our trusted proxy actually
            # observed (proxies append). The leftmost entries are client-
            # controlled: trusting them would let one remote client forge a
            # fresh rate-limit key per request ("spoofed, real" lists).
            entries = [e.strip() for e in xff.split(",") if e.strip()]
            if entries:
                return entries[-1][:64]
    return peer_host or "unknown"


class RemoteWssToolExecutor(ToolExecutor):
    """Dispatches workspace tool calls over an authenticated outbound edge WebSocket."""

    is_remote_edge = True

    def __init__(self, session: "_EdgeSession", timeout_s: float = 120.0) -> None:
        self._session = session
        self._session_key = str(
            getattr(session, "session_key", "")
            or f"{getattr(session, 'device_id', '')}:{getattr(session, 'workspace_id', '')}"
        )
        self._timeout_s = float(timeout_s)
        self._cache_lock = threading.RLock()
        self._task_caches: Dict[str, OrderedDict[str, Dict[str, Any]]] = {}
        self._task_cache_bytes: Dict[str, int] = {}

    @property
    def session_key(self) -> str:
        return self._session_key

    def _live_session(self) -> Optional["_EdgeSession"]:
        """Resolve the latest active ``_EdgeSession`` (handles reconnect transparently)."""
        if self._session_key and self._session_key != ":":
            live = _EDGE_SESSIONS.get(self._session_key)
            if live is not None:
                self._session = live
                return live
        return self._session

    def _cache_key(self, tool_name: str, args: Dict[str, Any]) -> Optional[str]:
        path = str(args.get("path") or "").strip()
        if not path:
            return None
        if tool_name == "read_file":
            return f"read_file:{path}"
        if tool_name == "read_file_lines":
            return f"read_file_lines:{path}:{args.get('start', 1)}:{args.get('end', 50)}"
        return None

    def _get_cached(self, task_id: str, key: Optional[str]) -> Optional[Dict[str, Any]]:
        if not key:
            return None
        with self._cache_lock:
            lru = self._task_caches.get(task_id)
            if not lru or key not in lru:
                return None
            lru.move_to_end(key)
            return dict(lru[key])

    def _put_cached(self, task_id: str, key: str, sha256: str, result: Dict[str, Any]) -> None:
        try:
            size_bytes = len(json.dumps(result, ensure_ascii=False).encode("utf-8"))
        except Exception:
            return
        if size_bytes <= 0 or size_bytes > _MAX_TASK_CACHE_BYTES:
            return
        with self._cache_lock:
            lru = self._task_caches.setdefault(task_id, OrderedDict())
            cur_bytes = self._task_cache_bytes.get(task_id, 0)
            old = lru.pop(key, None)
            if old is not None:
                cur_bytes -= int(old.get("size_bytes") or 0)
            while lru and (cur_bytes + size_bytes > _MAX_TASK_CACHE_BYTES):
                _, evicted = lru.popitem(last=False)
                cur_bytes -= int(evicted.get("size_bytes") or 0)
            lru[key] = {
                "sha256": sha256,
                "result": dict(result),
                "size_bytes": size_bytes,
            }
            self._task_cache_bytes[task_id] = max(0, cur_bytes) + size_bytes

    def _invalidate_path(self, task_id: str, path: str) -> None:
        clean = str(path or "").strip()
        if not clean:
            return
        with self._cache_lock:
            lru = self._task_caches.get(task_id)
            if not lru:
                return
            cur_bytes = self._task_cache_bytes.get(task_id, 0)
            drop_keys = [
                k
                for k in lru
                if k == f"read_file:{clean}" or k.startswith(f"read_file_lines:{clean}:")
            ]
            for k in drop_keys:
                old = lru.pop(k, None)
                if old is not None:
                    cur_bytes -= int(old.get("size_bytes") or 0)
            self._task_cache_bytes[task_id] = max(0, cur_bytes)

    def clear_task_cache(self, task_id: str) -> None:
        with self._cache_lock:
            self._task_caches.pop(task_id, None)
            self._task_cache_bytes.pop(task_id, None)

    async def execute(
        self,
        tool_name: str,
        args: Dict[str, Any],
        workspace_root: Path,
        task_id: str = "default",
        call_id: str = "",
    ) -> Dict[str, Any]:
        if tool_name == "read_scratchpad":
            # The scratchpad vault lives on the cloud host, not on the edge
            # device — serve it locally so engine offloads keep working.
            return read_scratchpad(str(args.get("memory_id") or ""), cwd=workspace_root)

        # Memory Vault reads are cloud-host vaults too (plan 052): serve them
        # here so swarm notes never cross the edge wire, and flag the edge
        # workspace so the bridge never falls back to the cloud checkout's
        # own local vault.
        if tool_name == "read_memory":
            from botex.memory.worker_bridge import worker_read_memory

            return await asyncio.to_thread(
                worker_read_memory,
                str(args.get("memory_id") or ""),
                scope=str(args.get("scope") or "all"),
                workspace_dir=workspace_root,
                is_edge_workspace=True,
            )

        if tool_name == "recall_memory":
            from botex.memory.worker_bridge import worker_recall_memory

            return await worker_recall_memory(
                str(args.get("query") or ""),
                topic=args.get("topic") or None,
                scope=str(args.get("scope") or "all"),
                project=args.get("project") or None,
                workspace_dir=workspace_root,
                is_edge_workspace=True,
                use_llm_synthesis=bool(args.get("_use_llm_synthesis", True)),
            )

        del workspace_root
        cache_key = self._cache_key(tool_name, args)
        cached_entry = self._get_cached(task_id, cache_key)
        cached_sha = str(cached_entry.get("sha256") or "") if cached_entry else None

        sess = self._live_session()
        if sess is None:
            return {"ok": False, "error": "Edge connection closed"}

        call_timeout = self._timeout_s
        if tool_name == "edge_verify":
            raw_t = (args or {}).get("timeout_s")
            if raw_t is not None and not isinstance(raw_t, bool):
                try:
                    call_timeout = max(1.0, min(900.0, float(raw_t)))
                except (TypeError, ValueError):
                    pass

        res = await sess.dispatch_tool_call(
            tool_name=tool_name,
            args=dict(args or {}),
            task_id=task_id,
            call_id=call_id or uuid.uuid4().hex[:12],
            cached_sha256=cached_sha or None,
            timeout_s=call_timeout,
        )
        if not isinstance(res, dict):
            return {"ok": False, "error": "Invalid response payload from edge device."}

        if res.get("status") == "unchanged" and cached_entry is not None:
            return dict(cached_entry["result"])

        if cache_key and res.get("ok") and res.get("file_sha256"):
            self._put_cached(task_id, cache_key, str(res["file_sha256"]), res)
        elif tool_name in {"apply_patch", "create_file", "delete_file"} and res.get("ok"):
            self._invalidate_path(task_id, str(args.get("path") or ""))
        elif tool_name == "move_file" and res.get("ok"):
            self._invalidate_path(task_id, str(args.get("src_path") or ""))
            self._invalidate_path(task_id, str(args.get("dst_path") or ""))
        elif tool_name in {"run_command", "edge_rollback", "edge_verify"}:
            # Commands, verify runs (RCE-equivalent), or rollbacks may mutate
            # arbitrary files on the edge — clear cached file digests.
            self.clear_task_cache(task_id)
        return res


class _EdgeSession:
    """Active authenticated WebSocket session to a remote edge runner."""

    def __init__(
        self,
        *,
        websocket: WebSocket,
        token_record: DeviceTokenRecord,
        device_id: str,
        workspace_id: str,
        capabilities: Dict[str, Any],
        protocol_version: str = "1.0",
        client_version: str = "",
    ) -> None:
        self.websocket = websocket
        self.token_record = token_record
        self.device_id = device_id
        self.workspace_id = workspace_id
        self.capabilities = dict(capabilities or {})
        self.protocol_version = protocol_version
        self.client_version = client_version
        self.connected_at = time.time()
        self.last_seen_at = self.connected_at
        self._send_lock = asyncio.Lock()
        self._outbox: asyncio.PriorityQueue = asyncio.PriorityQueue()
        self._outbox_seq = 0
        self._sender_task: Optional[asyncio.Task] = None
        self._pending: Dict[str, asyncio.Future] = {}
        self._verify_progress_at: Dict[str, float] = {}
        self._approval_task_ids: set[str] = set()
        self.registered_workspaces: set[str] = {workspace_id}
        self.workspace_projects: Dict[str, str] = {}
        self._drift_lock = asyncio.Lock()
        self.assistant_chat_tasks: set[asyncio.Task] = set()
        self.executor = RemoteWssToolExecutor(self)

    @property
    def session_key(self) -> str:
        return f"{self.device_id}:{self.workspace_id}"

    @staticmethod
    def _frame_priority(payload: Dict[str, Any]) -> int:
        ftype = str((payload or {}).get("type") or "").strip().lower()
        if ftype in (
            "fence_epoch",
            "fence_ack",
            "heartbeat",
            "ping",
            "pong",
            "brief_sync",
            "hello",
            "hello_ack",
            "harness_pause",
            "harness_resume",
            "harness_cancel_task",
            "dispatch_work_order",
            "control_ack",
            "control_nack",
            "workspace_drift",
            "workspace_drift_ack",
        ):
            return 0
        return 1

    def enqueue_frame(
        self,
        payload: Dict[str, Any],
        *,
        priority: Optional[int] = None,
    ) -> asyncio.Future:
        loop = asyncio.get_running_loop()
        prio = int(priority) if priority is not None else self._frame_priority(payload)
        self._outbox_seq += 1
        fut: asyncio.Future = loop.create_future()
        self._outbox.put_nowait((prio, self._outbox_seq, payload, fut))
        return fut

    async def flush_outbox(self) -> List[Dict[str, Any]]:
        sent: List[Dict[str, Any]] = []
        while not self._outbox.empty():
            _prio, _seq, payload, fut = self._outbox.get_nowait()
            try:
                async with self._send_lock:
                    await self.websocket.send_json(payload)
                sent.append(payload)
                if fut is not None and not fut.done():
                    fut.set_result(True)
            except Exception as exc:
                if fut is not None and not fut.done():
                    fut.set_exception(exc)
                raise
            finally:
                self._outbox.task_done()
        return sent

    async def _qos_sender_loop(self) -> None:
        while True:
            _prio, _seq, payload, fut = await self._outbox.get()
            try:
                async with self._send_lock:
                    await self.websocket.send_json(payload)
                if fut is not None and not fut.done():
                    fut.set_result(True)
            except Exception as exc:
                if fut is not None and not fut.done():
                    fut.set_exception(exc)
            finally:
                self._outbox.task_done()

    def start_qos_sender(self) -> None:
        if self._sender_task is None or self._sender_task.done():
            self._sender_task = asyncio.create_task(self._qos_sender_loop())

    def _drain_outbox(self, exc: BaseException) -> int:
        drained = 0
        while not self._outbox.empty():
            try:
                _prio, _seq, _payload, fut = self._outbox.get_nowait()
            except asyncio.QueueEmpty:
                break
            if fut is not None and not fut.done():
                fut.set_exception(exc)
            self._outbox.task_done()
            drained += 1
        return drained

    async def stop_qos_sender(self) -> None:
        if self._sender_task is not None:
            self._sender_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._sender_task
            self._sender_task = None
        self._drain_outbox(ConnectionError("edge session closed"))

    async def send_frame(
        self,
        payload: Dict[str, Any],
        *,
        priority: Optional[int] = None,
    ) -> None:
        if self._sender_task is not None and not self._sender_task.done():
            fut = self.enqueue_frame(payload, priority=priority)
            await fut
            return
        async with self._send_lock:
            await self.websocket.send_json(payload)

    def note_verify_progress(self, verify_id: str) -> None:
        clean = str(verify_id or "").strip()
        if clean:
            self._verify_progress_at[clean] = time.monotonic()
            self.last_seen_at = time.time()

    async def dispatch_tool_call(
        self,
        *,
        tool_name: str,
        args: Dict[str, Any],
        task_id: str,
        call_id: str,
        cached_sha256: Optional[str] = None,
        timeout_s: float = 120.0,
    ) -> Dict[str, Any]:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._pending[call_id] = fut
        frame: Dict[str, Any] = {
            "type": "tool_call",
            "call_id": call_id,
            "task_id": task_id,
            "tool_name": tool_name,
            "args": args,
        }
        if cached_sha256:
            frame["cached_sha256"] = cached_sha256
        verify_id = (
            str((args or {}).get("verify_id") or "").strip() if tool_name == "edge_verify" else ""
        )
        if verify_id:
            self._verify_progress_at[verify_id] = time.monotonic()
        try:
            await self.send_frame(frame)
            if tool_name == "edge_verify" and verify_id:
                hard_cap_s = min(900.0, max(1.0, float(timeout_s) + 5.0))
                idle_cap_s = min(hard_cap_s, max(5.0, min(float(timeout_s) + 5.0, 90.0)))
                hard_deadline = time.monotonic() + hard_cap_s
                while True:
                    now = time.monotonic()
                    last_prog = self._verify_progress_at.get(verify_id, now)
                    idle_deadline = last_prog + idle_cap_s
                    next_deadline = min(hard_deadline, idle_deadline)
                    wait_s = next_deadline - now
                    if wait_s <= 0:
                        raise asyncio.TimeoutError()
                    try:
                        return await asyncio.wait_for(asyncio.shield(fut), timeout=wait_s)
                    except asyncio.TimeoutError:
                        # If progress arrived while awaiting, loop until hard_deadline
                        if time.monotonic() >= hard_deadline:
                            raise
                        if (
                            time.monotonic()
                            >= self._verify_progress_at.get(verify_id, 0.0) + idle_cap_s
                        ):
                            raise
                        continue
            return await asyncio.wait_for(fut, timeout=timeout_s)
        except asyncio.TimeoutError:
            return {
                "ok": False,
                "error": f"Edge tool '{tool_name}' timed out after {timeout_s:.0f}s.",
            }
        except Exception as exc:
            return {"ok": False, "error": f"Edge dispatch error: {mask_secrets(str(exc))}"}
        finally:
            self._pending.pop(call_id, None)
            if verify_id:
                self._verify_progress_at.pop(verify_id, None)

    async def dispatch_delegation(
        self,
        *,
        skill: str,
        sha256: str,
        params: Dict[str, Any],
        task_id: str,
        call_id: str = "",
        timeout_s: float = 120.0,
    ) -> Dict[str, Any]:
        cid = call_id or uuid.uuid4().hex[:12]
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._pending[cid] = fut
        frame: Dict[str, Any] = {
            "type": "delegate_skill",
            "call_id": cid,
            "task_id": task_id,
            "skill": skill,
            "sha256": sha256,
            "params": params,
        }
        try:
            await self.send_frame(frame)
            return await asyncio.wait_for(fut, timeout=timeout_s)
        except asyncio.TimeoutError:
            return {
                "ok": False,
                "error": f"Remote skill '{skill}' timed out after {timeout_s:.0f}s.",
            }
        except Exception as exc:
            return {"ok": False, "error": f"Edge delegation error: {mask_secrets(str(exc))}"}
        finally:
            self._pending.pop(cid, None)

    def resolve_pending(self, call_id: str, result: Dict[str, Any]) -> None:
        fut = self._pending.get(call_id)
        if fut is not None and not fut.done():
            fut.set_result(result)

    def fail_all_pending(self, reason: str) -> None:
        for cid, fut in list(self._pending.items()):
            if not fut.done():
                fut.set_result({"ok": False, "error": reason})
            self._pending.pop(cid, None)
        for tid in list(self._approval_task_ids):
            try:
                default_approval_manager.abort_task(tid)
            except Exception:
                pass
            self._approval_task_ids.discard(tid)

    def is_live(self) -> bool:
        return (
            _EDGE_SESSIONS.get(self.session_key) is self
            and (time.time() - self.last_seen_at) <= 2.0 * _EDGE_PING_INTERVAL_S
        )

    def to_public_dict(self) -> Dict[str, Any]:
        del_caps = self.capabilities.get("delegation")
        del_enabled = isinstance(del_caps, dict) and bool(del_caps.get("enabled"))
        can_delegate = bool(
            self.token_record.has_scope(f"delegate_local:{self.workspace_id}") and del_enabled
        )
        return {
            "device_id": self.device_id,
            "workspace_id": self.workspace_id,
            "jti": self.token_record.jti,
            "capabilities": dict(self.capabilities),
            "protocol_version": self.protocol_version,
            "client_version": self.client_version,
            "connected_at": self.connected_at,
            "last_seen_at": self.last_seen_at,
            "pending_calls": len(self._pending),
            "healthy": self.is_live(),
            "can_delegate": can_delegate,
        }


_EDGE_SESSIONS: Dict[str, _EdgeSession] = {}
_EDGE_WORKSPACE_LOCKS: Dict[str, asyncio.Lock] = {}


def _get_edge_workspace_lock(session_key: str) -> asyncio.Lock:
    """Return the per-``(device_id, workspace_id)`` single-flight serialization lock."""
    lock = _EDGE_WORKSPACE_LOCKS.get(session_key)
    if lock is None:
        lock = asyncio.Lock()
        _EDGE_WORKSPACE_LOCKS[session_key] = lock
    return lock


_SWARM_WATCH_POLICY_LOCK = threading.Lock()
_SWARM_WATCH_POLICY_CACHE: Optional[Dict[str, Any]] = None
_SWARM_WATCH_ORDER_STATUS_MAP: Dict[str, tuple[str, str, str]] = {
    "DONE": ("order_done", "info", "Zlecenie ukończone"),
    "BLOCKED": ("order_blocked", "warning", "Zlecenie zablokowane"),
    "NEEDS_HUMAN": ("approval_required", "action", "Zlecenie wymaga zatwierdzenia"),
}


def _swarm_watch_policy_path() -> Path:
    override = str(os.environ.get("BOTEX_SWARM_WATCH_POLICY_PATH") or "").strip()
    if override:
        return Path(override)
    return Path.home() / ".botex" / "swarm_watch_policy.json"


def get_swarm_watch_policy() -> Dict[str, Any]:
    """Return the normalized Swarm Watch policy (cached, backed by local JSON)."""
    from botex.voice.swarm_watch import SwarmWatchPolicy

    global _SWARM_WATCH_POLICY_CACHE
    with _SWARM_WATCH_POLICY_LOCK:
        path = _swarm_watch_policy_path()
        if _SWARM_WATCH_POLICY_CACHE is not None and not os.environ.get(
            "BOTEX_SWARM_WATCH_POLICY_PATH"
        ):
            return dict(_SWARM_WATCH_POLICY_CACHE)
        raw: Dict[str, Any] = {}
        try:
            if path.is_file():
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw = loaded
        except Exception:
            raw = {}
        policy = SwarmWatchPolicy.from_dict(raw).to_dict()
        _SWARM_WATCH_POLICY_CACHE = dict(policy)
        return dict(policy)


def save_swarm_watch_policy(data: Dict[str, Any]) -> Dict[str, Any]:
    """Validate, atomically persist, and push an updated Swarm Watch policy to Edge sessions."""
    from botex.voice.swarm_watch import SwarmWatchPolicy

    global _SWARM_WATCH_POLICY_CACHE
    merged = get_swarm_watch_policy()
    if isinstance(data, dict):
        merged.update(
            {k: v for k, v in data.items() if v is not None or k.startswith("quiet_hours_")}
        )
    policy = SwarmWatchPolicy.from_dict(merged).to_dict()
    with _SWARM_WATCH_POLICY_LOCK:
        path = _swarm_watch_policy_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(policy, indent=2, sort_keys=True), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
        _SWARM_WATCH_POLICY_CACHE = dict(policy)
    _push_frame_to_edge_devices({"type": "swarm_watch_policy", "policy": policy})
    return dict(policy)


def _push_frame_to_edge_devices(frame: Dict[str, Any]) -> int:
    """Fan out a compact frame to live Edge Daemon sessions (deduped per device_id)."""
    if not _EDGE_SESSIONS:
        return 0
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return 0
    sent_devices: set[str] = set()
    sent_count = 0
    for session in list(_EDGE_SESSIONS.values()):
        if not session.is_live() or session.device_id in sent_devices:
            continue
        sent_devices.add(session.device_id)
        try:
            session.enqueue_frame(dict(frame), priority=1)
            sent_count += 1
        except Exception:
            logger.debug("Failed to enqueue Swarm Watch frame for %s", session.device_id)
    return sent_count


def _emit_swarm_watch_to_edge(
    *,
    kind: str,
    severity: str,
    title: str,
    summary: str = "",
    deep_link_hash: str = "",
    order_id: str = "",
) -> bool:
    """Filter, mask, and push a compact ``swarm_watch_event`` to connected Edge Daemons."""
    from botex.voice.swarm_watch import SwarmWatchEvent

    policy = get_swarm_watch_policy()
    if not policy.get("enabled", True):
        return False
    allowed = policy.get("allowed_kinds") or []
    if kind not in allowed:
        return False
    now = time.time()
    event = SwarmWatchEvent.from_dict(
        {
            "event_id": f"sw_{uuid.uuid4().hex[:12]}",
            "kind": kind,
            "severity": severity,
            "title": title,
            "summary": summary,
            "deep_link_hash": deep_link_hash,
            "order_id": order_id,
            "created_at": now,
        }
    )
    if event is None:
        return False
    return _push_frame_to_edge_devices(event.to_dict()) > 0


def _maybe_emit_swarm_watch_from_broadcast(event_type: str, payload: Dict[str, Any]) -> None:
    if event_type not in ("work_order_update", "order_update"):
        return
    status_norm = str(payload.get("status") or "").strip().upper()
    spec = _SWARM_WATCH_ORDER_STATUS_MAP.get(status_norm)
    if spec is None:
        return
    kind, severity, label = spec
    order_id = sanitize_identifier(str(payload.get("order_id") or ""))
    order_obj = payload.get("order") if isinstance(payload.get("order"), dict) else {}
    reason = str(order_obj.get("status_reason") or payload.get("reason") or "").strip()
    title = f"{label}: {order_id}" if order_id else label
    deep_link = f"#tasks?order={order_id}" if order_id else "#tasks"
    _emit_swarm_watch_to_edge(
        kind=kind,
        severity=severity,
        title=title,
        summary=reason,
        deep_link_hash=deep_link,
        order_id=order_id,
    )


_EDGE_TOKEN_STORE_SINGLETON: Optional[DeviceTokenStore] = None


def _edge_token_store() -> DeviceTokenStore:
    """Process-wide store: REST revocations must be visible to live WSS loops.

    A fresh store per call would leave long-lived websocket sessions pinned to
    a stale snapshot, so their periodic ``is_revoked`` heartbeat check could
    never observe a revocation written by another request's store instance.
    """
    global _EDGE_TOKEN_STORE_SINGLETON
    if _EDGE_TOKEN_STORE_SINGLETON is None:
        _EDGE_TOKEN_STORE_SINGLETON = default_device_token_store(resolve_workspace(""))
    return _EDGE_TOKEN_STORE_SINGLETON


def _resolve_edge_session(workspace_ref: str) -> Optional[_EdgeSession]:
    raw = str(workspace_ref or "").strip()
    if not raw:
        return None
    if raw.startswith("edge://"):
        body = raw[len("edge://") :].strip("/")
        if "/" in body:
            dev, ws = body.split("/", 1)
            return _EDGE_SESSIONS.get(f"{dev}:{ws}")
    if raw.startswith("edge:") and raw.count(":") >= 2:
        _, dev, ws = raw.split(":", 2)
        return _EDGE_SESSIONS.get(f"{dev}:{ws}")
    if raw in _EDGE_SESSIONS:
        return _EDGE_SESSIONS[raw]
    matches = [s for s in _EDGE_SESSIONS.values() if s.workspace_id == raw]
    if not matches:
        return None
    matches.sort(key=lambda s: s.connected_at, reverse=True)
    return matches[0]


def _registered_edge_workspace_ref(workspace_ref: str) -> bool:
    raw = str(workspace_ref or "").strip()
    if not raw:
        return False
    if raw in _EDGE_SESSIONS or any(s.workspace_id == raw for s in _EDGE_SESSIONS.values()):
        return True
    try:
        tokens = _edge_token_store().list_tokens(include_revoked=True)
    except Exception:
        return False
    if any(str(tok.get("workspace_id") or "") == raw for tok in tokens):
        return True
    if ":" in raw:
        dev, ws = raw.split(":", 1)
        return any(
            str(tok.get("device_id") or "") == dev and str(tok.get("workspace_id") or "") == ws
            for tok in tokens
        )
    return False


def _resolve_active_edge_executor(workspace_ref: str) -> Optional[ToolExecutor]:
    sess = _resolve_edge_session(workspace_ref)
    if sess is None or not sess.is_live():
        return None
    return sess.executor


def _edge_unavailable_message(workspace_ref: str) -> str:
    raw = str(workspace_ref or "").strip()
    return (
        f"Edge workspace '{raw}' has no live edge session; refusing cloud fallback. "
        "Reconnect the edge runner or pass a local workspace path explicitly."
    )


def _emit_edge_resolution_miss(task_id: str, workspace_ref: str) -> str:
    message = _edge_unavailable_message(workspace_ref)
    logger.warning("edge resolution missed; refusing cloud fallback")
    get_emitter(task_id).emit(
        EventKind.ERROR,
        reason="edge_session_unavailable",
        workspace_ref=str(workspace_ref or "").strip(),
        message=message,
    )
    return message


async def _close_sessions_for_jti(jti: str) -> int:
    closed = 0
    for key, sess in list(_EDGE_SESSIONS.items()):
        if sess.token_record.jti == jti:
            sess.fail_all_pending("Device token revoked")
            with suppress(Exception):
                await sess.websocket.close(
                    code=status.WS_1008_POLICY_VIOLATION, reason="Token revoked"
                )
            _EDGE_SESSIONS.pop(key, None)
            closed += 1
    return closed


async def _warmup_caches() -> None:
    global _WARMUP_COMPLETED
    if _WARMUP_COMPLETED:
        return
    _WARMUP_COMPLETED = True

    # Under pytest/test harness avoid starting asynchronous background SQLite migrations
    # across threads to prevent cross-thread SQLite connection teardown races.
    in_test = bool(
        os.environ.get("PYTEST_CURRENT_TEST")
        or os.environ.get("BOTEX_DISABLE_PROJECT_MIGRATION")
        or "pytest" in sys.modules
    )
    if not in_test:
        try:
            from botex.ops.migrate_projects import ensure_projects_migrated

            ws = resolve_workspace("")
            await asyncio.to_thread(ensure_projects_migrated, ws)
        except Exception:
            pass
    try:
        from botex.benchmarks import fetch_openrouter_benchmarks

        await asyncio.to_thread(fetch_openrouter_benchmarks)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Analytics digest (optional local-LLM, e.g. Bielik via Ollama)
# ---------------------------------------------------------------------------

_DIGEST_FILENAME = "analytics_digest.json"
_digest_lock = asyncio.Lock()


def _digest_cache_path(workspace_dir: str) -> Path:
    ws_root = Path(workspace_dir or ".").resolve()
    botex_dir = ws_root / ".botex"
    botex_dir.mkdir(parents=True, exist_ok=True)
    return botex_dir / _DIGEST_FILENAME


def _find_latest_digest(workspace_dir: str) -> Optional[Dict[str, Any]]:
    try:
        p = _digest_cache_path(workspace_dir)
        if not p.is_file():
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not data.get("content"):
            return None
        return {
            "id": data.get("id") or "latest_digest",
            "title": data.get("title") or "Analytics Digest",
            "timestamp": data.get("timestamp") or "",
            "content": data.get("content") or "",
        }
    except Exception:
        return None


async def _generate_analytics_digest(
    workspace_dir: str,
    provider: str = "",
    model: str = "",
    days: int = 1,
) -> Dict[str, Any]:
    """Summarize recent run telemetry with a small local model.

    The prompt carries only a pre-aggregated compact JSON (<500 tokens) —
    small ARM-class local models cannot process large payloads.
    """
    if _digest_lock.locked():
        return {"ok": False, "error": "digest already running"}
    async with _digest_lock:
        return await _run_analytics_digest(workspace_dir, provider, model, days)


# Local LLM serving stacks seen in the wild: llama-server (Bielik/Qwen on the
# VPS) listens on :8080, Ollama defaults to :11434. Re-exported from
# botex.providers.providers so catalog, chat, and digest share one probe cache.
from botex.providers.providers import (
    _LOCAL_LLM_BASE_URL_RESOLVED as _LOCAL_LLM_BASE_URL_RESOLVED,
)
from botex.providers.providers import (
    resolve_local_llm_base_url as _resolve_local_llm_base_url,
)
from botex.providers.providers import (
    resolve_model_for_openai_client as _resolve_model_for_openai_client,
)


async def _run_analytics_digest(
    workspace_dir: str,
    provider: str,
    model: str,
    days: int,
) -> Dict[str, Any]:
    from botex.providers import build_async_client, sanitize_provider_error

    cfg = botex_server.load_config()
    prov_name = (provider or analytics_setting("digest_provider") or "").strip()
    model_id = (model or analytics_setting("digest_model") or "").strip()
    if not prov_name or not model_id:
        return {"ok": False, "error": "digest provider/model not configured"}
    prov_cfg = (cfg.get("providers") or {}).get(prov_name) or {}
    prov_cfg = await asyncio.to_thread(_resolve_local_llm_base_url, prov_name, prov_cfg)

    stats = await asyncio.to_thread(_load_and_aggregate_analytics_sync, days)
    compact = {
        "days": days,
        "runs": stats["runs"],
        "done_pct": stats["done_pct"],
        "cost_usd": stats["cost_usd"],
        "cache_hit_pct": stats["cache_hit_pct"],
        "avg_duration_s": stats["avg_duration_s"],
        "failures": {k: v for k, v in stats["status_counts"].items() if k != "DONE"},
        "top_models": [
            {
                "model": m["model"],
                "runs": m["runs"],
                "cost": m["cost_usd"],
                "fail": m["top_failure"],
            }
            for m in stats["by_model"][:5]
        ],
        "daily_last7": [
            {"d": d["date"], "runs": d["runs"], "usd": d["cost_usd"]} for d in stats["daily"][-7:]
        ],
    }
    stats_json = json.dumps(compact, ensure_ascii=False, separators=(",", ":"))[:1500]

    messages = [
        {
            "role": "system",
            "content": "Jesteś asystentem telemetrycznym BoteX. Odpowiadasz po polsku, maksymalnie 6 zwięzłych punktów. Bez wstępów.",
        },
        {
            "role": "user",
            "content": f"Agregat uruchomień agenta ({days}d): {stats_json}\nStreść: koszt, awarie, najdroższy model, trend.",
        },
    ]
    try:
        client = build_async_client(prov_name, prov_cfg)
        resolved_url = str(prov_cfg.get("base_url") or "")
        effective_model = (
            "bielik:latest"
            if (":8080" in resolved_url and model_id == "bielik-direct:latest")
            else model_id
        )
        if (
            prov_name in ("ollama", "bielik", "local")
            or ":8080" in resolved_url
            or ":11434" in resolved_url
        ):
            effective_model = await _resolve_model_for_openai_client(client, effective_model)
        eff_low = effective_model.lower()
        if "qwen" in eff_low:
            extra_body: Optional[Dict[str, Any]] = {
                "chat_template_kwargs": {"enable_thinking": False}
            }
        elif "bielik" in eff_low:
            extra_body = {
                "chat_template_kwargs": {"decision_mode": True, "reasoning_effort": "none"}
            }
        else:
            extra_body = None
        limiter = get_rate_limiter()
        await limiter.acquire(prov_name)
        resp = await asyncio.wait_for(
            client.chat.completions.create(
                model=effective_model,
                messages=messages,
                max_tokens=int(analytics_setting("digest_max_tokens") or 320),
                temperature=0.3,
                stream=False,
                extra_body=extra_body,
            ),
            timeout=float(analytics_setting("digest_timeout_s") or 180),
        )
        limiter.record_usage(prov_name, getattr(resp, "usage", None))
        text = (resp.choices[0].message.content or "").strip()
    except Exception as exc:
        return {"ok": False, "error": sanitize_provider_error(exc)}
    if not text:
        return {"ok": False, "error": "empty digest"}

    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    digest_payload = {
        "id": "latest_digest",
        "title": f"Analytics Digest {ts[:10]} {ts[11:16]} UTC",
        "timestamp": ts,
        "content": f"Model: {prov_name}/{model_id} | window: {days}d | generated: {ts}\n\n{text}",
        "model": f"{prov_name}/{model_id}",
        "days": days,
    }
    try:
        cache_file = _digest_cache_path(workspace_dir)
        await asyncio.to_thread(
            cache_file.write_text,
            json.dumps(digest_payload, ensure_ascii=False, indent=2),
            "utf-8",
        )
        err = None
    except Exception as exc:
        err = str(exc)
    return {
        "ok": not err,
        "text": text,
        "memory_id": None,
        "error": err,
    }


_BREAKER_PROBE_URLS = {
    # Only providers with a public, unauthenticated health endpoint —
    # a 401 probe would be scored as a failure and re-trip the breaker.
    "openrouter": "https://openrouter.ai/api/v1/models",
    "openrouter-free": "https://openrouter.ai/api/v1/models",
}
_BREAKER_PROBE_INTERVAL_S = 60.0


async def _breaker_probe_tick(breaker: Any) -> None:
    """One probe round: HALF_OPEN providers get a synthetic health ping so
    recovery does not wait for the next real request to act as the probe."""
    from botex.providers.http_pool import get_async_client

    for name, url in _BREAKER_PROBE_URLS.items():
        if breaker.get_state(name) != breaker.HALF_OPEN:
            continue
        try:
            breaker.can_execute(name)
        except Exception:
            continue
        try:
            client = get_async_client()
            resp = await client.get(url, timeout=10.0)
            if 200 <= resp.status_code < 300:
                breaker.record_success(name)
            else:
                breaker.record_failure(name)
        except Exception:
            breaker.release_probe(name)


async def _breaker_prober_loop() -> None:
    from botex.providers.retry import get_circuit_breaker

    breaker = get_circuit_breaker()
    await asyncio.sleep(_BREAKER_PROBE_INTERVAL_S)
    while True:
        try:
            await _breaker_probe_tick(breaker)
        except Exception:
            logger.exception("breaker probe tick failed")
        await asyncio.sleep(_BREAKER_PROBE_INTERVAL_S)


_BRIEF_CURATOR_INTERVAL_S = 60.0


async def _brief_curator_tick(
    *,
    now: Optional[float] = None,
    max_per_tick: Optional[int] = None,
    workspace_dir: str = "",
    db_path: Optional[Path] = None,
    llm_fn: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """Run one background brief-curator sweep for due bots."""
    from botex.ops.curator import brief_curator

    cap = (
        max(1, int(max_per_tick))
        if max_per_tick is not None
        else max(1, int(get_bots_config().get("brief_review_max_per_tick") or 3))
    )
    due = await asyncio.to_thread(
        list_bots_due_for_brief_review, now=now, limit=cap, db_path=db_path
    )
    results: List[Dict[str, Any]] = []
    for entry in due:
        slug = str(entry.get("slug") or "")
        if not slug:
            continue
        try:
            res = await brief_curator.refresh_bot_brief(
                slug, now=now, workspace_dir=workspace_dir, db_path=db_path, llm_fn=llm_fn
            )
        except Exception:
            logger.exception("brief curator refresh failed for bot %s", slug)
            results.append({"ok": False, "error": "REFRESH_FAILED", "slug": slug})
            continue
        results.append(res)
        if res.get("ok"):
            _fanout_brief_result(res)
    return results


async def _brief_curator_loop() -> None:
    await asyncio.sleep(_BRIEF_CURATOR_INTERVAL_S)
    while True:
        try:
            await _brief_curator_tick()
        except Exception:
            logger.exception("brief curator tick failed")
        await asyncio.sleep(_BRIEF_CURATOR_INTERVAL_S)


async def _analytics_digest_loop() -> None:
    """Periodic digest writer — runs only when analytics.digest_enabled=true."""
    interval = float(analytics_setting("digest_interval_s") or 3600)
    await asyncio.sleep(60)
    while True:
        try:
            ws = resolve_workspace("")
            res = await _generate_analytics_digest(ws)
            if not res.get("ok"):
                logger.warning("analytics digest skipped: %s", res.get("error"))
        except Exception:
            logger.exception("analytics digest tick failed")
        await asyncio.sleep(max(300.0, interval))


@asynccontextmanager
async def _base_lifespan(app: FastAPI):
    register_edge_executor_resolver(_resolve_active_edge_executor)
    register_edge_workspace_registry(_registered_edge_workspace_ref)
    _INTERRUPTED_INFLIGHT_TASKS.clear()
    try:
        checkpoints = load_inflight_checkpoints(resolve_workspace(""))
        for ckpt in checkpoints:
            _INTERRUPTED_INFLIGHT_TASKS.append(
                {
                    "task_id": ckpt.task_id,
                    "goal": coerce_text(mask_secrets(ckpt.goal))[:160],
                    "created_at": ckpt.created_at,
                    "failed_attempts": len(ckpt.failed_attempts),
                    "recovery_status": "interrupted_on_restart",
                }
            )
        if _INTERRUPTED_INFLIGHT_TASKS:
            logger.info(
                "Detected %d interrupted in-flight checkpoint(s) on startup.",
                len(_INTERRUPTED_INFLIGHT_TASKS),
            )
    except Exception:
        logger.debug("Inflight checkpoint scan skipped during startup", exc_info=True)
    app.state.interrupted_tasks = list(_INTERRUPTED_INFLIGHT_TASKS)
    # Non-blocking background warmup
    warmup_task = asyncio.create_task(_warmup_caches())
    digest_task: Optional[asyncio.Task] = None
    if analytics_setting("digest_enabled"):
        digest_task = asyncio.create_task(_analytics_digest_loop())
    prober_task = asyncio.create_task(_breaker_prober_loop())
    brief_curator_task: Optional[asyncio.Task] = None
    if get_bots_config().get("brief_curator_enabled", True):
        brief_curator_task = asyncio.create_task(_brief_curator_loop())
    lease_sweeper_task = asyncio.create_task(_host_lease_sweeper_loop())
    arena_poll_task = asyncio.create_task(_arena_poll_loop())
    try:
        yield
    finally:
        register_edge_executor_resolver(None)
        register_edge_workspace_registry(None)
        await _cancel_edge_enroll_workers()
        if not warmup_task.done():
            try:
                # Allow a short grace period for in-flight tasks to finish safely
                await asyncio.wait_for(asyncio.shield(warmup_task), timeout=1.5)
            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                warmup_task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await warmup_task
        if digest_task is not None:
            digest_task.cancel()
            with suppress(asyncio.CancelledError):
                await digest_task
        prober_task.cancel()
        with suppress(asyncio.CancelledError):
            await prober_task
        if brief_curator_task is not None:
            brief_curator_task.cancel()
            with suppress(asyncio.CancelledError):
                await brief_curator_task
        lease_sweeper_task.cancel()
        with suppress(asyncio.CancelledError):
            await lease_sweeper_task
        arena_poll_task.cancel()
        with suppress(asyncio.CancelledError):
            await arena_poll_task
        try:
            from botex.providers.http_pool import close_http_pool

            await close_http_pool()
        except Exception:
            logger.exception("Failed closing http pool on shutdown")
        try:
            from botex.memory.memory import close_index_dbs

            close_index_dbs()
        except Exception:
            logger.exception("Failed closing memory index dbs on shutdown")


def _build_mcp_http_app() -> Any:
    return botex_server.mcp.streamable_http_app(
        streamable_http_path="/",
        transport_security=_mcp_transport_security(),
    )


def _no_buffer_headers(message: dict[str, Any]) -> dict[str, Any]:
    """Return the ``http.response.start`` message with ``x-accel-buffering: no``."""
    hdrs = list(message.get("headers") or [])
    if not any(k.lower() == b"x-accel-buffering" for k, _ in hdrs):
        hdrs.append((b"x-accel-buffering", b"no"))
    return {**message, "headers": hdrs}


def _suppress_duplicate_starts(send: Send) -> Send:
    """Guard ``send`` against the shutdown double-start: ServerErrorMiddleware
    re-emits ``http.response.start`` (+ its error body) on an already-started
    response, which crashes uvicorn's ASGI state machine. The duplicate start
    and its trailing error body are swallowed; the live stream is unaffected."""
    started = False
    swallow_body = False

    async def _wrapped(message: dict[str, Any]) -> None:
        nonlocal started, swallow_body
        mtype = message.get("type")
        if mtype == "http.response.start":
            if started:
                swallow_body = True
                logger.info("swallowed duplicate http.response.start during shutdown")
                return
            started = True
        elif swallow_body and mtype == "http.response.body":
            swallow_body = False
            return
        await send(message)

    return _wrapped


class _MCPHttpHolder:
    """ASGI indirection so the StreamableHTTP app can be rebuilt per lifespan."""

    def __init__(self) -> None:
        self.app: Optional[ASGIApp] = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self.app is None:
            resp = JSONResponse(status_code=503, content={"detail": "MCP transport not ready"})
            await resp(scope, receive, send)
            return
        if scope.get("type") == "http" and not scope.get("path"):
            scope = {**scope, "path": "/"}

        async def _send_with_no_buffer(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                hdrs = list(message.get("headers") or [])
                is_sse_resp = any(
                    k.lower() == b"content-type" and b"text/event-stream" in v.lower()
                    for k, v in hdrs
                )
                if is_sse_resp:
                    message = _no_buffer_headers(message)
            await send(message)

        await self.app(scope, receive, _suppress_duplicate_starts(_send_with_no_buffer))


_mcp_http_holder = _MCPHttpHolder()


@asynccontextmanager
async def lifespan(app: FastAPI):
    from botex.core.tracing import init_tracing

    init_tracing()
    # Mounted sub-apps do not receive lifespan events, and a session manager
    # can run only once, so each app lifetime builds a fresh StreamableHTTP app.
    http_app = _build_mcp_http_app()
    _mcp_http_holder.app = http_app
    try:
        async with http_app.router.lifespan_context(http_app):
            async with _base_lifespan(app):
                yield
    finally:
        _mcp_http_holder.app = None


app = FastAPI(
    title="BoteX Cloud Gateway & Remote MCP",
    description="FastAPI service for autonomous code harness, Remote MCP SSE, and interactive chat.",
    version=_BOTEX_VERSION,
    lifespan=lifespan,
    docs_url="/api/docs",
    redoc_url="/api/redoc",
    openapi_url="/api/openapi.json",
)


@app.exception_handler(WorkspaceOutOfBounds)
async def _workspace_out_of_bounds_handler(
    request: Request,  # noqa: ARG001 - FastAPI handler signature
    exc: WorkspaceOutOfBounds,  # noqa: ARG001 - FastAPI handler signature
) -> JSONResponse:
    """Any route resolving an out-of-allowlist workspace_dir -> 403."""
    # Rejected path is request-tainted: static log text only (CodeQL).
    logging.getLogger(__name__).warning(
        "workspace containment: rejected out-of-allowlist workspace_dir"
    )
    return JSONResponse(
        status_code=403,
        content={
            "ok": False,
            "error": "WORKSPACE_OUT_OF_BOUNDS",
            "detail": "workspace_dir is outside cloud.allowed_workspaces",
        },
    )


def _is_auth_configured() -> bool:
    """Return True when any operator or agent bearer credential is configured."""
    return bool(
        os.environ.get("BOTEX_ACCESS_TOKEN_HASH", "").strip()
        or os.environ.get("BOTEX_ACCESS_TOKEN", "").strip()
        or os.environ.get("BOTEX_AGENT_TOKEN_HASH", "").strip()
        or os.environ.get("BOTEX_AGENT_TOKEN", "").strip()
    )


def _verify_token_against_config(
    candidate_token: Optional[str],
    *,
    token_env: str,
    hash_env: str,
) -> bool:
    """Verify a bearer token against one configured plain/hash credential pair."""
    if not candidate_token:
        return False
    candidate_bytes = candidate_token.encode("utf-8")
    raw_hash = hashlib.sha256(candidate_bytes).hexdigest().lower()
    prefixed_hash = f"sha256:{raw_hash}"

    expected_hash = os.environ.get(hash_env, "").strip().strip('"').strip("'")
    if expected_hash:
        target_hash = expected_hash.lower()
        if target_hash.startswith("sha256:"):
            if hmac.compare_digest(prefixed_hash, target_hash):
                return True
        elif hmac.compare_digest(raw_hash, target_hash):
            return True

    expected_token = os.environ.get(token_env, "").strip().strip('"').strip("'")
    if expected_token:
        target_token = expected_token.lower()
        if target_token.startswith("sha256:"):
            if hmac.compare_digest(prefixed_hash, target_token):
                return True
        elif len(target_token) == 64 and all(c in "0123456789abcdef" for c in target_token):
            if hmac.compare_digest(raw_hash, target_token):
                return True
        elif hmac.compare_digest(candidate_bytes, expected_token.encode("utf-8")):
            return True

    return False


def _verify_access_token(candidate_token: Optional[str]) -> bool:
    return _verify_token_against_config(
        candidate_token,
        token_env="BOTEX_ACCESS_TOKEN",
        hash_env="BOTEX_ACCESS_TOKEN_HASH",
    )


def _verify_agent_token(candidate_token: Optional[str]) -> bool:
    return _verify_token_against_config(
        candidate_token,
        token_env="BOTEX_AGENT_TOKEN",
        hash_env="BOTEX_AGENT_TOKEN_HASH",
    )


def _principal_for_token(candidate_token: Optional[str]) -> str:
    if _verify_access_token(candidate_token):
        return "operator"
    if _verify_agent_token(candidate_token):
        return "agent"
    return ""


def _extract_mcp_origin_from_headers(headers: dict[bytes, bytes]) -> str:
    """Extract and sanitize '<agent>@<host>' provenance from X-Agent-Id / X-Host headers."""
    raw_agent = headers.get(b"x-agent-id", b"").decode("latin1", errors="ignore").strip()
    raw_host = headers.get(b"x-host", b"").decode("latin1", errors="ignore").strip()
    agent = re.sub(r"[^a-zA-Z0-9_.-]", "", raw_agent)[:32]
    host = re.sub(r"[^a-zA-Z0-9_.-]", "", raw_host)[:32]
    if agent and host:
        return f"{agent}@{host}"
    if agent:
        return agent
    if host:
        return f"botex@{host}"
    return ""


# Identity claims that must never be accepted from client-controlled
# headers/payloads: they freeze or impersonate privileged vault provenance.
# Canonical vocabulary lives in botex.tools.security (shared with server.py).
_RESERVED_ORIGIN_AGENTS = RESERVED_ORIGIN_AGENTS


def _normalize_origin_claim(raw: str) -> str:
    """NFKC-normalize and strictly sanitize a provenance agent claim.

    Unicode homoglyphs and full-width lookalikes are folded to their ASCII
    compatibles before the allowlist strip, so ``ｈｕｍａｎ``-style spoofing of
    reserved identity claims cannot survive normalization.
    """
    norm = unicodedata.normalize("NFKC", str(raw or "")).strip()
    return re.sub(r"[^a-zA-Z0-9_.-]", "", norm.split("@", 1)[0])[:32]


def _sanitize_mcp_client_origin(raw: str) -> str:
    """Guard reserved identity claims in client-supplied provenance."""
    if not raw:
        return ""
    return sanitize_origin_claim(raw) or "cloud_api"


def _request_origin(request: Request) -> str:
    """Sanitized '<agent>@<host>' provenance for the calling HTTP request."""
    headers = {
        key.encode("latin1", errors="ignore"): value.encode("latin1", errors="ignore")
        for key, value in request.headers.items()
    }
    return sanitize_origin_claim(_extract_mcp_origin_from_headers(headers)) or "cloud_api"


_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _security_allowed_origins() -> List[str]:
    """``security.allowed_origins`` normalized for exact-match comparison."""
    raw = botex_server.load_config().get("security", {}).get("allowed_origins", [])
    if isinstance(raw, str):
        raw = [p.strip() for p in raw.split(",") if p.strip()]
    return [str(v).strip().rstrip("/").lower() for v in raw if str(v).strip()]


def _is_allowed_origin(origin: str, host: str) -> bool:
    """Same-host/allowlist gate applied only when an Origin header is present.

    Browsers always send Origin on cross-origin mutations and WebSocket
    handshakes; headless clients (curl/agents) omit it. Allowed when the
    Origin exactly matches a ``security.allowed_origins`` entry (``["*"]``
    disables the check) or when the Origin host equals the request Host
    host — the PWA served by this gateway or a same-host dev server on a
    different port. Missing or malformed hosts fail closed.
    """
    allowed = _security_allowed_origins()
    if "*" in allowed or origin.strip().rstrip("/").lower() in allowed:
        return True
    try:
        origin_host = (urlparse(origin.strip()).hostname or "").lower()
        host_host = (urlparse(f"//{host.strip()}").hostname or "").lower()
    except ValueError:
        return False
    return bool(origin_host) and bool(host_host) and origin_host == host_host


_HEALTH_AGENT_FORBIDDEN_DETAIL = (
    "External health probes are disabled for agents; "
    "use ops-sentinel brief or bot_consult('ops-sentinel', ...)."
)


def _is_direct_loopback_probe(scope: Scope, headers: dict) -> bool:
    """True only for a probe that reached the app without a reverse proxy in front.

    Proxies stamp forwarding headers on Internet traffic, so their presence marks
    the request as external even though the peer address is the proxy's loopback.
    """
    client = scope.get("client")
    client_host = client[0] if client else ""
    if client_host not in ("127.0.0.1", "::1", "localhost", "testclient"):
        return False
    return not any(headers.get(name) for name in (b"x-forwarded-for", b"x-real-ip", b"forwarded"))


class CloudAuthMiddleware:
    """ASGI Authentication middleware supporting Zero Friction Local and Strict Cloud modes.

    - CORS preflight (OPTIONS) requests pass through unhindered.
    - /api/health is anonymous only for direct loopback probes; elsewhere it needs an operator session.
    - If BOTEX_ACCESS_TOKEN / BOTEX_ACCESS_TOKEN_HASH is not configured or empty: allow local unauthenticated requests with a log note.
    - If configured: strictly verify Bearer token via constant-time comparison against token or SHA-256 hash.
    - Normalizes /mcp/messages path to /mcp/messages/ to prevent 307 Temporary Redirects.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def _authorize_health_probe(self, scope: Scope, receive: Receive, send: Send) -> None:
        headers = dict(scope.get("headers", []))
        auth_header = headers.get(b"authorization", b"").decode("latin1", errors="ignore")
        token = auth_header[7:].strip() if auth_header.startswith("Bearer ") else None
        principal = _principal_for_token(token) if token else ""
        if headers.get(b"x-agent-id") or principal == "agent":
            resp = JSONResponse(
                status_code=status.HTTP_403_FORBIDDEN,
                content={"detail": _HEALTH_AGENT_FORBIDDEN_DETAIL},
            )
            await resp(scope, receive, send)
            return
        if (
            _is_direct_loopback_probe(scope, headers)
            or not _is_auth_configured()
            or verify_gate_cookie(gate_cookie_from_headers(headers))
            or principal == "operator"
        ):
            scope["botex_principal"] = principal or "operator"
            await self.app(scope, receive, send)
            return
        resp = JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"detail": "Unauthorized: Invalid or missing bearer token"},
            headers={"WWW-Authenticate": "Bearer"},
        )
        await resp(scope, receive, send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET")
        if method == "OPTIONS":
            await self.app(scope, receive, send)
            return

        raw_path = scope.get("path", "")
        path = raw_path.rstrip("/")

        # The gate page and (when configured) cookie-gated PWA assets bypass
        # Bearer auth; anonymous static requests redirect to /gate.
        if path == GATE_PATH:
            await self.app(scope, receive, send)
            return

        if path == "/api/health":
            await self._authorize_health_probe(scope, receive, send)
            return

        is_static_surface = not path.startswith("/api") and not path.startswith("/mcp")
        if is_static_surface:
            headers = dict(scope.get("headers", []))
            cookie_ok = verify_gate_cookie(gate_cookie_from_headers(headers))
            if not _is_auth_configured() or cookie_ok:
                await self.app(scope, receive, send)
                return
            if method in ("GET", "HEAD"):
                resp = RedirectResponse(url=GATE_PATH, status_code=303)
                await resp(scope, receive, send)
                return
            resp = JSONResponse(
                status_code=status.HTTP_403_FORBIDDEN,
                content={"detail": "Forbidden: authentication required"},
            )
            await resp(scope, receive, send)
            return

        allowed, retry_after = _GATEWAY_RATE_LIMITER.check_allow(
            _extract_client_ip_from_scope(scope)
        )
        if not allowed:
            resp = JSONResponse(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                content={"detail": "Rate limit exceeded. Slow down and retry."},
                headers={"Retry-After": str(max(1, int(retry_after) + 1))},
            )
            await resp(scope, receive, send)
            return

        # Normalize /mcp/messages and /mcp/http to prevent Starlette Mount 307/404 on POST
        if path in ("/mcp/messages", "/mcp/http"):
            normalized = f"{path}/"
            scope["path"] = normalized
            if "raw_path" in scope:
                scope["raw_path"] = normalized.encode("ascii")

        # Reject payloads exceeding 25 MiB to prevent memory exhaustion / OOM on constrained VPS
        headers = dict(scope.get("headers", []))
        # X-Agent-Id/X-Host provenance is honored on MCP and REST API paths
        # alike, but reserved identity claims (human/operator/curator) are
        # rejected so headers can never spoof privileged vault origins.
        mcp_origin = ""
        if path.startswith("/mcp") or path.startswith("/api"):
            mcp_origin = _sanitize_mcp_client_origin(_extract_mcp_origin_from_headers(headers))
        content_length_raw = (
            headers.get(b"content-length", b"").decode("latin1", errors="ignore").strip()
        )
        if content_length_raw.isdigit() and int(content_length_raw) > 25 * 1024 * 1024:
            resp = JSONResponse(
                status_code=getattr(status, "HTTP_413_CONTENT_TOO_LARGE", 413),
                content={"detail": "Payload too large. Maximum request body size is 25 MiB."},
            )
            await resp(scope, receive, send)
            return

        # Browser drive-by guard: a present Origin header means a web page
        # issued this mutation; require same-host or an allowlisted origin.
        if method in _MUTATING_METHODS and path.startswith("/api") and b"origin" in headers:
            origin = headers[b"origin"].decode("latin1", errors="ignore")
            host = headers.get(b"host", b"").decode("latin1", errors="ignore")
            if not _is_allowed_origin(origin, host):
                resp = JSONResponse(
                    status_code=status.HTTP_403_FORBIDDEN,
                    content={"detail": "Forbidden: cross-origin request"},
                )
                await resp(scope, receive, send)
                return

        if not _is_auth_configured():
            # Check strict auth env or non-loopback remote origin
            client = scope.get("client")
            client_host = client[0] if client and len(client) > 0 else ""
            forwarded_for = (
                headers.get(b"x-forwarded-for", b"").decode("latin1", errors="ignore").strip()
            )

            # If BOTEX_STRICT_AUTH=1 is set, or request originates from non-loopback host -> Fail-Closed
            strict_auth = os.environ.get("BOTEX_STRICT_AUTH", "").lower() in ("1", "true", "yes")
            is_loopback = bool(
                client_host
                and client_host in ("127.0.0.1", "localhost", "::1", "testclient")
                and not forwarded_for
            )

            if strict_auth or not is_loopback:
                resp = JSONResponse(
                    status_code=status.HTTP_403_FORBIDDEN,
                    content={
                        "detail": "Forbidden: Remote VPS access requires BOTEX_ACCESS_TOKEN or BOTEX_ACCESS_TOKEN_HASH to be configured."
                    },
                )
                await resp(scope, receive, send)
                return

            logger.info("Zero Friction Local mode: allowing unauthenticated request to %s", path)
            scope["botex_principal"] = "operator"
            tok = MCP_CLIENT_ORIGIN.set(mcp_origin) if mcp_origin else None
            try:
                await self.app(scope, receive, send)
            finally:
                if tok is not None:
                    MCP_CLIENT_ORIGIN.reset(tok)
            return

        # Extract token from the Authorization header only: query-string
        # credentials are persisted by access/proxy logs, so no route may
        # accept them.
        headers = dict(scope.get("headers", []))
        auth_header = headers.get(b"authorization", b"").decode("latin1", errors="ignore")
        token: Optional[str] = None
        if auth_header.startswith("Bearer "):
            token = auth_header[7:].strip()

        # Session-aware MCP authentication: if session was established on authenticated /mcp/sse
        if not token and path.startswith("/mcp/messages") and _mcp_transport is not None:
            qs = parse_qs(scope.get("query_string", b"").decode("latin1", errors="ignore"))
            session_id = qs.get("session_id", [""])[0].strip()
            if session_id:
                active_sessions = {
                    sid.hex for sid in getattr(_mcp_transport, "_read_stream_writers", {}).keys()
                }
                # Sweep bindings of closed streams: dead session ids can never
                # authenticate, so their bindings must not linger.
                for dead_sid in [s for s in _SSE_SESSION_BINDINGS if s not in active_sessions]:
                    _SSE_SESSION_BINDINGS.pop(dead_sid, None)
                if session_id in active_sessions:
                    client_ip = _extract_client_ip_from_scope(scope)
                    binding = _SSE_SESSION_BINDINGS.get(session_id)
                    if binding is None or binding["ip"] != client_ip:
                        resp = JSONResponse(
                            status_code=status.HTTP_401_UNAUTHORIZED,
                            content={"detail": "Unauthorized: Invalid or missing bearer token"},
                            headers={"WWW-Authenticate": "Bearer"},
                        )
                        await resp(scope, receive, send)
                        return
                    scope["botex_principal"] = str(binding.get("principal") or "operator")
                    tok = MCP_CLIENT_ORIGIN.set(mcp_origin) if mcp_origin else None
                    try:
                        await self.app(scope, receive, send)
                    finally:
                        if tok is not None:
                            MCP_CLIENT_ORIGIN.reset(tok)
                    return

        # Constant-time token verification (supports plain token and SHA-256 hash)
        principal = _principal_for_token(token)

        if not principal:
            resp = JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"detail": "Unauthorized: Invalid or missing bearer token"},
                headers={"WWW-Authenticate": "Bearer"},
            )
            await resp(scope, receive, send)
            return

        scope["botex_principal"] = principal
        tok = MCP_CLIENT_ORIGIN.set(mcp_origin) if mcp_origin else None
        try:
            await self.app(scope, receive, send)
        finally:
            if tok is not None:
                MCP_CLIENT_ORIGIN.reset(tok)


# ---------------------------------------------------------------------------
# Mount Remote MCP via SSE
# ---------------------------------------------------------------------------


def _mcp_transport_security() -> TransportSecuritySettings:
    """DNS-rebinding guard for the MCP mount.

    Without BOTEX_ACCESS_TOKEN or BOTEX_ACCESS_TOKEN_HASH (Zero Friction Local) network locality is the only barrier, so
    Host/Origin are validated against loopback names. With a token set, Bearer auth is the
    barrier and public hostnames (VPS / reverse proxy) must keep working.
    """
    if (
        os.environ.get("BOTEX_ACCESS_TOKEN", "").strip()
        or os.environ.get("BOTEX_ACCESS_TOKEN_HASH", "").strip()
    ):
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*", "testserver", "testserver:*"],
        allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"],
    )


# Expose the exact 12 existing BoteX MCP tools by wrapping server.mcp directly
_mcp_subapp = botex_server.mcp.sse_app(
    sse_path="/sse",
    message_path="/messages",
    transport_security=_mcp_transport_security(),
)


class _MCPSseErrorGuard:
    """Catch MCP SDK validation errors raised *after* the error response was sent,
    and attach ``X-Accel-Buffering: no`` on ``/mcp/sse`` responses so reverse
    proxies (nginx / Cloudflare) do not buffer SSE frames or drop idle streams.

    ``connect_sse`` emits its error_response and then raises
    ``ValueError("Request validation failed")`` (mcp sse.py:145-148). Without
    this guard the escape surfaces as an unhandled ASGI traceback (500); a
    naive catch-and-respond would double-send, since the response is already
    started at raise time — so we only log and stop.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        is_sse = scope.get("path", "").rstrip("/").endswith("/sse")

        # Bind the session_id to this peer IP at handshake time (TOFU removal):
        # /mcp/messages posts are then only accepted from the bound IP.
        client_ip = _extract_client_ip_from_scope(scope) if is_sse else ""
        bound_sse = False
        known_sids = (
            {sid.hex for sid in getattr(_mcp_transport, "_read_stream_writers", {}).keys()}
            if is_sse and _mcp_transport is not None
            else set()
        )

        async def _send_with_no_buffer(message: dict[str, Any]) -> None:
            nonlocal bound_sse
            if not is_sse:
                await send(message)
                return
            msg_type = message.get("type")
            if msg_type == "http.response.start":
                message = _no_buffer_headers(message)
                if not bound_sse and _mcp_transport is not None:
                    new_sids = {
                        sid.hex
                        for sid in getattr(_mcp_transport, "_read_stream_writers", {}).keys()
                    } - known_sids
                    if len(new_sids) == 1:
                        _bind_sse_session(
                            next(iter(new_sids)),
                            client_ip,
                            str(scope.get("botex_principal") or "operator"),
                        )
                        bound_sse = True
            elif not bound_sse and msg_type == "http.response.body":
                match = re.search(rb"session_id=([0-9a-fA-F]{32})", message.get("body") or b"")
                if match:
                    _bind_sse_session(
                        match.group(1).decode("ascii").lower(),
                        client_ip,
                        str(scope.get("botex_principal") or "operator"),
                    )
                    bound_sse = True
            await send(message)

        try:
            await self.app(
                scope,
                receive,
                _suppress_duplicate_starts(_send_with_no_buffer if is_sse else send),
            )
        except ValueError as exc:
            logger.warning("MCP SSE transport rejected request: %s", exc)


_mcp_transport = next(
    (r.app.__self__ for r in _mcp_subapp.routes if hasattr(getattr(r, "app", None), "__self__")),
    None,
)
# StreamableHTTP transport (current MCP spec) at /mcp/http; SSE stays for older clients.
# Bearer auth is enforced per request by the auth middleware (any /mcp/* path).
app.mount("/mcp/http", _mcp_http_holder)
app.mount("/mcp", _MCPSseErrorGuard(_mcp_subapp))


# ---------------------------------------------------------------------------
# Middlewares Configuration
# ---------------------------------------------------------------------------

# CORS middleware: if specific origins are configured, enable allow_credentials=True;
# otherwise default to local dev origins only with allow_credentials=False.
_cfg = botex_server.load_config()
_configured_origins: List[str] = _cfg.get("cloud", {}).get("cors_origins", [])
if _configured_origins:
    _cors_origins = _configured_origins
    _allow_credentials = "*" not in _configured_origins
else:
    # Safe default: local dev origins only (Vite dev server + gateway itself).
    _cors_origins = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
    ]
    _allow_credentials = False

# Middleware stack in Starlette is LIFO: CORSMiddleware is outer (runs first),
# CloudAuthMiddleware is inner (runs second).
app.add_middleware(CloudAuthMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=_allow_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# REST Endpoints: Health & Wallet
# ---------------------------------------------------------------------------


# Test hook: when None the default <project>/.botex/catalog_drift.json is used.
_CATALOG_DRIFT_REPORT_PATH: Optional[Path] = None

# Reports older than this are treated as absent — Night-Pulse is expected to
# refresh the drift report at least daily.
_CATALOG_DRIFT_STALE_S = 48 * 3600.0


def _catalog_drift_report_file() -> Path:
    if _CATALOG_DRIFT_REPORT_PATH is not None:
        return Path(_CATALOG_DRIFT_REPORT_PATH)
    try:
        from botex.ops import maintenance as _maintenance

        return _maintenance.catalog_drift_report_path()
    except Exception:
        return Path(_root_dir) / ".botex" / "catalog_drift.json"


def _catalog_drift_health() -> Dict[str, Any]:
    """Compact bounded summary of the persisted Night-Pulse drift report. Never raises."""
    try:
        path = _catalog_drift_report_file()
        if not path.exists():
            return {"status": "unknown"}
        report = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(report, dict):
            return {"status": "error"}
        generated_at = float(report.get("generated_at") or 0.0)
        if generated_at <= 0.0 or (time.time() - generated_at) > _CATALOG_DRIFT_STALE_S:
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


@app.get("/api/health")
async def get_health() -> Dict[str, Any]:
    """Health check for container probes (anonymous only for direct loopback; see CloudAuthMiddleware)."""
    now = time.time()
    return {
        "status": "healthy",
        "version": _BOTEX_VERSION,
        "uptime_s": round(now - START_TIME, 2),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "catalog_drift": _catalog_drift_health(),
    }


@app.get("/api/wallet")
async def get_wallet(
    provider: str = Query(default="openrouter"),
    force_refresh: bool = Query(default=False),
) -> Dict[str, Any]:
    """Unified balance, credit quota, and usage endpoint."""
    info = await default_wallet_service.get_credits_async(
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


@app.get("/api/key/status")
async def get_key_status(
    provider: str = Query(default="openrouter"),
    force_refresh: bool = Query(default=False),
) -> Dict[str, Any]:
    """Detailed live API key status and budget telemetry endpoint."""
    return await default_wallet_service.get_key_status_async(
        provider=provider, force_refresh=force_refresh
    )


@app.get("/api/rate_limits")
async def get_rate_limits() -> Dict[str, Any]:
    """Live provider rate limits, available bucket tokens, and cooldowns."""
    return get_rate_limiter().stats()


@app.get("/api/analytics")
async def get_analytics(
    period: str = Query(default="week"),
    workspace_dir: str = Query(default=""),
) -> Dict[str, Any]:
    """Aggregated run telemetry: totals, per-model stats, daily series, recent runs."""
    days = {"week": 7, "month": 30, "all": None}.get(period, 7)
    ws = resolve_workspace(workspace_dir)
    stats = await asyncio.to_thread(_load_and_aggregate_analytics_sync, days)
    digest = await asyncio.to_thread(_find_latest_digest, ws)
    return {"period": period, "days": days, **stats, "latest_digest": digest}


@app.post("/api/analytics/digest")
async def trigger_analytics_digest(
    provider: str = Query(default=""),
    model: str = Query(default=""),
    days: int = Query(default=1, ge=1, le=30),
    workspace_dir: str = Query(default=""),
) -> Dict[str, Any]:
    """Manually generate a local-LLM analytics digest and persist it to Memory."""
    ws = resolve_workspace(workspace_dir)
    return await _generate_analytics_digest(ws, provider=provider, model=model, days=days)


@app.get("/api/models")
async def get_models(
    response: Response,
    provider: Optional[str] = Query(default=None),
    force_refresh: bool = Query(default=False),
) -> List[Dict[str, Any]]:
    """Return consolidated model catalog across configured providers (openrouter, openrouter-free, nvidia, ollama, google, groq, cloudflare)."""
    if provider and provider.strip():
        norm_prov, _ = resolve_provider(provider.strip())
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
    cfg = botex_server.load_config() if force_refresh else _cfg
    models = await asyncio.to_thread(
        get_consolidated_models,
        providers=providers_seq,
        config=cfg,
        force_refresh=force_refresh,
    )
    # Freshness signal for the PWA: the persistent provider-metadata cache
    # (shared by the model catalog and the pricing guardrail) is the truthful
    # "last successful fetch". Stale means both the idle warmup and the lazy
    # request-time refresh failed — a real egress degradation.
    try:
        catalog_path = catalog_cache_file()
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


@app.get("/api/recipes")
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


@app.get("/api/models/recommended")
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


# ---------------------------------------------------------------------------
# REST Endpoints: Tasks Management
# ---------------------------------------------------------------------------


def _update_task_progress(task_id: str, ev: Dict[str, Any]) -> None:
    """Fold one task event into the entry's live `progress` snapshot."""
    entry = _TASKS.get(task_id)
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
            _update_task_progress(task_id, ev)
            for ws, subs in list(_WS_TASK_SUBS.items()):
                if task_id in subs:
                    _spawn_bg_task(
                        _send_ws_json_safe(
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
        m = _RETRY_HINT_RE.search(str(text))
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
        cooldown_s = get_rate_limiter().report_limited(
            provider_name, retry_after_s=_extract_retry_hint_s(res)
        )
        if cooldown_s > 0:
            logger.info(
                "provider '%s' reported rate-limited; %.1fs cooldown applied",
                provider_name,
                cooldown_s,
            )


async def _run_task_worker(task_id: str, req: TaskCreateRequest) -> None:
    """Asynchronous background worker executing run_botex_task under semaphore control."""
    entry = _TASKS[task_id]
    entry["status"] = "QUEUED"
    em = get_emitter(task_id)
    pump = asyncio.create_task(_task_event_pump(task_id, em))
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
        provider_name, _ = resolve_provider(req.provider or "")
        limiter = get_rate_limiter()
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
            logger.info(
                "task %s waited %.2fs on provider '%s' rate budget",
                task_id,
                waited_s,
                provider_name,
            )
        # Bounded concurrency: enforce engine semaphore
        edge_exec = _resolve_active_edge_executor(req.workspace_dir)
        if edge_exec is None and is_edge_workspace_reference(req.workspace_dir):
            edge_miss = _emit_edge_resolution_miss(task_id, req.workspace_dir)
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
            resolve_workspace("") if edge_exec is not None else resolve_workspace(req.workspace_dir)
        )
        persist_ws = "" if edge_exec is not None else req.workspace_dir
        async with botex_server._TASK_SEMAPHORE:
            ws_lock_ctx = (
                _get_edge_workspace_lock(edge_exec.session_key) if edge_exec is not None else None
            )
            if ws_lock_ctx is not None:
                await ws_lock_ctx.acquire()
            try:
                entry["status"] = "RUNNING"
                em.emit(EventKind.TASK_STATE, state="RUNNING", executor=executor)
                res = await run_botex_task(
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
                    on_channel_message=_on_channel_message_ingest,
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
            _note_provider_result(provider_name, res)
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
        if isinstance(edge_exec, RemoteWssToolExecutor):
            edge_exec.clear_task_cache(task_id)
        entry["finished_at"] = time.time()
        em.emit(EventKind.TASK_STATE, state=entry.get("status") or "DONE")
        await asyncio.to_thread(_save_task_persistent, task_id, entry, persist_ws)
        # Let the pump deliver the final task_state frame before teardown.
        await asyncio.sleep(0.1)
        pump.cancel()


@app.post("/api/tasks", status_code=status.HTTP_202_ACCEPTED)
async def create_task(
    req: TaskCreateRequest,
    request: Request,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
) -> Dict[str, Any]:
    """Delegate autonomous code editing task in the background with WAN idempotency protection."""
    botex_server._cleanup_tasks()
    _cleanup_idempotency_cache()

    clean_idem_key = sanitize_identifier(idempotency_key) if idempotency_key else ""
    if clean_idem_key and clean_idem_key in _IDEMPOTENCY_CACHE:
        cached = _IDEMPOTENCY_CACHE[clean_idem_key]
        existing_tid = cached.get("task_id")
        if existing_tid and existing_tid in _TASKS:
            existing_entry = _TASKS[existing_tid]
            return {
                "task_id": existing_tid,
                "status": existing_entry.get("status", "QUEUED"),
                "idempotent_replay": True,
            }

    # Task queue bounding
    max_queued = int(botex_server.load_config().get("engine", {}).get("max_queued_tasks", 32))
    active_count = sum(entry.get("status") in {"QUEUED", "RUNNING"} for entry in _TASKS.values())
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
    resolved_prov, prov_cfg = resolve_provider(effective_prov)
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

    edge_exec = _resolve_active_edge_executor(req.workspace_dir)
    if edge_exec is None and is_edge_workspace_reference(req.workspace_dir):
        edge_miss = _emit_edge_resolution_miss(uuid.uuid4().hex[:12], req.workspace_dir)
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
        req.workspace_dir if edge_exec is not None else resolve_workspace(req.workspace_dir)
    )
    freeze_rec = _active_workspace_freeze(freeze_target_ws, tool_executor=edge_exec)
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
        logger.warning(
            "review_preflight warning files=%d shards=%d diff_first_hint=%s",
            review_pf.file_count,
            len(review_pf.suggested_shards),
            review_pf.diff_first_hint,
        )

    task_id = uuid.uuid4().hex[:12]
    entry = {
        "task_id": task_id,
        "task": mask_secrets(req.task),  # ZDR: scrub sensitive tokens
        "origin": _request_origin(request),
        # Original request params (masked) — enables retry/clone from the PWA.
        "request": mask_secrets_recursive(req.model_dump(exclude_none=True)),
        "status": "QUEUED",
        "created_at": time.time(),
        "finished_at": None,
        "result": None,
        "result_data": None,
        "async_task": None,
    }
    _TASKS[task_id] = entry
    persist_ws = (
        "" if _resolve_active_edge_executor(req.workspace_dir) is not None else req.workspace_dir
    )
    # Reserve the key before the first await: a concurrent retry must replay,
    # not slip past the check above and spawn a duplicate worker.
    if clean_idem_key:
        _IDEMPOTENCY_CACHE[clean_idem_key] = {
            "task_id": task_id,
            "created_at": time.time(),
            "response": {"task_id": task_id, "status": "QUEUED"},
        }
    try:
        await asyncio.to_thread(_save_task_persistent, task_id, entry, persist_ws)
    except BaseException:
        if clean_idem_key:
            _IDEMPOTENCY_CACHE.pop(clean_idem_key, None)
        _TASKS.pop(task_id, None)
        raise
    worker = asyncio.create_task(_run_task_worker(task_id, req))
    entry["async_task"] = worker
    res_dict = {"task_id": task_id, "status": "QUEUED"}
    return res_dict


@app.get("/api/tasks")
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
    restored = await asyncio.to_thread(_load_tasks_persistent)
    merged: Dict[str, Dict[str, Any]] = dict(restored)
    merged.update(_TASKS)  # live in-memory entries win over stale disk copies
    tasks = []
    for tid, entry in list(merged.items()):
        status = entry.get("status")
        terminal = status in _TERMINAL_TASK_STATUSES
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


@app.get("/api/tasks/{task_id}")
async def get_task(task_id: str, request: Request) -> Dict[str, Any]:
    """Get status and structured result of a background task.

    DCP: returning a terminal payload marks the task `collected`
    (accounting-only; never gates access) and best-effort persists the
    flag so it survives restarts.
    """
    clean_tid = sanitize_identifier(task_id)
    if not clean_tid:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    if clean_tid not in _TASKS:
        # TTL evicts terminal entries from memory while their persisted
        # copy still exists — O(1) restore of this task only, merged on
        # the event loop so worker threads never mutate _TASKS.
        restored = await asyncio.to_thread(load_task_persistent, clean_tid)
        if restored is not None:
            restored["restored_at"] = time.time()
            _TASKS.setdefault(clean_tid, restored)
    if clean_tid not in _TASKS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    entry = _TASKS[clean_tid]
    if entry.get("status") in _TERMINAL_TASK_STATUSES and entry.get("collected") is not True:
        # Mark only as the terminal payload is actually returned.
        entry["collected"] = True
        entry["collected_at"] = time.time()
        entry["collected_by"] = _request_origin(request)
        # Re-persist so the flag survives restarts (the worker's finally-save
        # ran before collection). Edge-dispatched tasks persist to the
        # default tasks dir, mirroring the worker's persist_ws decision.
        persist_ws = (entry.get("request") or {}).get("workspace_dir") or ""
        if _resolve_active_edge_executor(persist_ws) is not None:
            persist_ws = ""
        await asyncio.to_thread(_save_task_persistent, clean_tid, entry, persist_ws)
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


@app.get("/api/tasks/{task_id}/events")
async def get_task_events(task_id: str, since: int = Query(default=0, ge=0)) -> Dict[str, Any]:
    """Gap-aware tail of the task's event buffer (WS is the push path)."""
    clean_tid = sanitize_identifier(task_id)
    if not clean_tid or clean_tid not in _TASKS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    em = emitter_or_none(clean_tid)
    if em is None:
        return {"events": [], "min_seq": 0, "dropped": 0}
    events, min_seq, dropped = em.events_since(int(since))
    return {"events": events, "min_seq": min_seq, "dropped": dropped}


@app.post("/api/tasks/{task_id}/cancel")
async def cancel_task(task_id: str) -> Dict[str, Any]:
    """Abort a running background task and cancel any pending operator approvals."""
    clean_tid = sanitize_identifier(task_id)
    if not clean_tid or clean_tid not in _TASKS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    entry = _TASKS[clean_tid]

    current_status = entry.get("status")
    if current_status in _TERMINAL_TASK_STATUSES:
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
        await asyncio.to_thread(_unload_ollama_model_sync, mod)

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
    if not _is_auth_configured():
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
    if not origin or not _is_allowed_origin(origin, host):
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


@app.get("/api/edge/freezes")
async def list_edge_workspace_freezes() -> Dict[str, Any]:
    freezes = await asyncio.to_thread(list_workspace_freezes)
    public = [mask_secrets_recursive(_public_workspace_freeze(rec)) for rec in freezes]
    return {"freezes": public, "count": len(public)}


@app.post("/api/edge/freezes/{freeze_id}/unfreeze")
async def operator_unfreeze_edge_workspace(freeze_id: str, request: Request) -> Dict[str, Any]:
    """Operator-only emergency clearance; deliberately bypasses the sentinel cooldown."""
    _require_operator_browser_session(request)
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
    logger.warning(
        "operator_pwa cleared workspace freeze %s for %s",
        clean_id,
        rec.get("workspace_key") or "",
    )
    return {
        "ok": True,
        "cleared_by": "operator_pwa",
        "unfrozen": mask_secrets_recursive(_public_workspace_freeze(rec)),
    }


def _resolve_edge_session_for_freeze_key(workspace_key: str) -> Optional[_EdgeSession]:
    raw = str(workspace_key or "").strip()
    if raw.startswith("edge:") and "/" in raw:
        body = raw[len("edge:") :].strip("/")
        dev, ws = body.split("/", 1)
        return _EDGE_SESSIONS.get(f"{dev}:{ws}")
    return _resolve_edge_session(raw)


async def _edge_stat_probe_for_freeze(workspace_key: str, paths: List[str]) -> Dict[str, Any]:
    session = _resolve_edge_session_for_freeze_key(workspace_key)
    if session is None or not session.is_live():
        return {"ok": False, "error": "edge session offline"}
    return await session.executor.execute(
        "edge_stat_and_hash",
        {"paths": list(paths or [])},
        Path("."),
        task_id="steward:ops-sentinel",
    )


@app.post("/api/bots/ops-sentinel/unfreeze-verify")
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
        requester_origin=_request_origin(request),
        requester_task_id=requester_task_id,
        justification=body.justification,
        edge_probe_fn=_edge_stat_probe_for_freeze,
    )
    return mask_secrets_recursive(res)


# ---------------------------------------------------------------------------
# REST Endpoints: Operator Approvals
# ---------------------------------------------------------------------------


@app.get("/api/approvals")
async def list_approvals(task_id: Optional[str] = Query(default=None)) -> Dict[str, Any]:
    """List pending actions awaiting human operator decision."""
    clean_tid = sanitize_identifier(task_id) if task_id else None
    actions = default_approval_manager.get_pending_actions(task_id=clean_tid)
    masked_actions = [mask_secrets_recursive(a) for a in actions]
    return {"pending_actions": masked_actions, "count": len(masked_actions)}


@app.post("/api/approvals/{action_id}/decide")
async def decide_approval(
    action_id: str, body: ApprovalDecisionRequest, request: Request
) -> Dict[str, Any]:
    """Submit operator decision for a pending action."""
    _require_operator_browser_session(request)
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


# ---------------------------------------------------------------------------
# REST Endpoints: Memory Vault
# ---------------------------------------------------------------------------


class MemoryProjectMergeRequest(BaseModel):
    source_project: str = Field(..., min_length=1, max_length=64)
    target_project: str = Field(default="", max_length=64)
    scope: str = Field(default="all")
    workspace_dir: str = Field(default=".")


@app.get("/api/memory/projects")
async def get_memory_projects_endpoint(
    request: Request,
    scope: str = Query(default="all"),
    workspace_dir: str = Query(default="."),
    status_filter: str = Query(default="active", alias="status"),
) -> Dict[str, Any]:
    """List distinct projects and note counts across the requested memory scopes."""
    ws = resolve_workspace(workspace_dir)
    is_op = request.scope.get("botex_principal") == "operator"
    res = await asyncio.to_thread(
        list_memory_projects,
        workspace_dir=ws,
        scope=scope,
        status=status_filter,
        caller_workspace=workspace_dir,
        allow_restricted=is_op,
    )
    if not res.get("ok"):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to list memory projects.",
        )
    return mask_secrets_recursive(res)


@app.post("/api/memory/projects/merge")
async def merge_memory_project_endpoint(
    request: Request,
    body: MemoryProjectMergeRequest,
) -> Dict[str, Any]:
    """Operator-only bulk re-assignment of all notes from one project slug to another."""
    _require_operator_browser_session(request)
    ws = resolve_workspace(body.workspace_dir)
    res = await asyncio.to_thread(
        merge_memory_project,
        workspace_dir=ws,
        source_project=body.source_project,
        target_project=body.target_project,
        scope=body.scope,
    )
    if not res.get("ok"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(res.get("error") or "Failed to merge memory project."),
        )
    return mask_secrets_recursive(res)


@app.get("/api/memory")
async def get_memory(
    request: Request,
    query: str = Query(default=""),
    tag: str = Query(default=""),
    kind: str = Query(default=""),
    scope: str = Query(default="local"),
    project: str = Query(default=""),
    workspace_dir: str = Query(default="."),
    memory_id: Optional[str] = Query(default=None),
    limit: Optional[int] = Query(default=None, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    include_content: bool = Query(default=True),
    exclude_receipts: bool = Query(default=False),
    status_filter: str = Query(default="active", alias="status"),
) -> Dict[str, Any]:
    """Search or read entries from the Memory Vault across local, global, or all scopes."""
    ws = resolve_workspace(workspace_dir)
    is_op = request.scope.get("botex_principal") == "operator"
    if memory_id:
        clean_mid = sanitize_identifier(memory_id)
        if not clean_mid:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid memory_id format.",
            )
        res = await asyncio.to_thread(
            read_memory,
            workspace_dir=ws,
            memory_id=clean_mid,
            scope=scope,
            caller_workspace=workspace_dir,
            allow_restricted=is_op,
        )
        if not res.get("ok"):
            logger.warning("Memory read failed: entry not found or inaccessible.")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Memory entry '{clean_mid}' not found.",
            )
        return mask_secrets_recursive(res)

    res = await asyncio.to_thread(
        search_memory,
        workspace_dir=ws,
        query=query,
        tag=tag,
        kind=kind,
        scope=scope,
        project=project or None,
        status=status_filter,
        caller_workspace=workspace_dir,
        allow_restricted=is_op,
        limit=limit,
        offset=offset,
        include_content=include_content,
        exclude_receipts=exclude_receipts,
    )
    if not res.get("ok"):
        logger.warning("Memory search failed.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to search memory entries.",
        )
    return mask_secrets_recursive(res)


_TRUSTED_CONSTITUTION_ORIGINS = frozenset({"human", "human-curated", "operator"})


def _has_constitution_tag(tags: Optional[List[str]]) -> bool:
    if not tags:
        return False
    return any(
        unicodedata.normalize("NFKC", str(t)).strip().lower().lstrip("#") == "swarm-constitution"
        for t in tags
    )


def _is_protected_constitution_note(ws: str, memory_id: Optional[str]) -> bool:
    mid = str(memory_id or "").strip()
    if not mid:
        return False
    pinned = os.environ.get("BOTEX_SWARM_CONSTITUTION_ID", "").strip()
    if pinned and mid == pinned:
        return True
    for sc in ("global", "local"):
        try:
            note = read_memory(workspace_dir=ws, memory_id=mid, scope=sc)
        except Exception:
            continue
        if not isinstance(note, dict) or not note.get("ok"):
            continue
        meta = note.get("metadata") if isinstance(note.get("metadata"), dict) else {}
        if _has_constitution_tag(meta.get("tags")):
            return True
    return False


def _is_direct_operator_request(request: Request) -> bool:
    return request.scope.get("botex_principal") == "operator" and not request.headers.get(
        "x-agent-id"
    )


def _require_operator_api_principal(request: Request) -> None:
    if not _is_direct_operator_request(request):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: operator credential required",
        )


@app.post("/api/memory")
async def post_memory(body: MemorySaveRequest, request: Request) -> Dict[str, Any]:
    """Save an entry to the Memory Vault.

    Provenance is taken strictly from server-side context (X-Agent-Id /
    X-Host headers validated by CloudAuthMiddleware); the client-supplied
    ``body.origin`` is ignored — an unauthenticated claim like ``human``
    must never freeze or impersonate privileged vault origins.
    """
    ws = resolve_workspace(body.workspace_dir)
    clean_mid = sanitize_identifier(body.memory_id) if body.memory_id else None
    if body.memory_id and not clean_mid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid memory_id format.",
        )
    is_operator = _is_direct_operator_request(request)
    wants_constitution = _has_constitution_tag(body.tags)
    targets_constitution = await asyncio.to_thread(_is_protected_constitution_note, ws, clean_mid)
    if targets_constitution and not is_operator:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: swarm-constitution note is operator-only.",
        )
    origin = _sanitize_mcp_client_origin(MCP_CLIENT_ORIGIN.get("")) or "cloud_api"
    if _normalize_origin_claim(body.origin).lower() in _RESERVED_ORIGIN_AGENTS:
        # Static message only (CWE-117): never echo untrusted origin text into logs.
        logger.warning(
            "Rejected reserved origin claim on POST /api/memory; using server provenance."
        )
    effective_tags = filter_reserved_tags(body.tags)
    if is_operator and (wants_constitution or targets_constitution):
        origin = "operator"
        effective_tags = list(effective_tags or [])
        if "swarm-constitution" not in effective_tags:
            effective_tags.append("swarm-constitution")
    effective_status = _ALLOWED_CALLER_MEMORY_STATUS.get(
        str(body.status or "active").strip().lower(), "active"
    )
    res = await asyncio.to_thread(
        save_memory,
        workspace_dir=ws,
        title=body.title,
        content=body.content,
        kind=body.kind,
        tags=effective_tags,
        memory_id=clean_mid,
        origin=origin,
        scope=body.scope,
        project=body.project,
        status=effective_status,
    )
    if not res.get("ok"):
        logger.warning("Memory save failed.")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Failed to save memory entry.",
        )
    norm_proj = str(res.get("project") or body.project or "").strip()
    if (
        norm_proj
        and norm_proj != "_unassigned"
        and str(res.get("status") or "active").strip().lower() == "active"
    ):
        try:
            await asyncio.to_thread(record_bot_domain_turn, norm_proj)
        except Exception:
            logger.debug("record_bot_domain_turn skipped for project", exc_info=True)
    return mask_secrets_recursive(res)


@app.delete("/api/memory/{memory_id}")
async def delete_memory_endpoint(
    memory_id: str,
    request: Request,
    scope: str = Query(default="local"),
    workspace_dir: str = Query(default="."),
) -> Dict[str, Any]:
    """Delete a memory entry by ID from local or global Memory Vault."""
    clean_mid = sanitize_identifier(memory_id)
    if not clean_mid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid memory_id format.",
        )
    ws = resolve_workspace(workspace_dir)
    if not _is_direct_operator_request(request) and await asyncio.to_thread(
        _is_protected_constitution_note, ws, clean_mid
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: swarm-constitution note is operator-only.",
        )
    res = await asyncio.to_thread(delete_memory, workspace_dir=ws, memory_id=clean_mid, scope=scope)
    if not res.get("ok"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Memory entry '{clean_mid}' not found.",
        )
    return mask_secrets_recursive(res)


# ---------------------------------------------------------------------------
# REST Endpoints: Server-Side Skills Catalog (Skill Vault)
# ---------------------------------------------------------------------------


@app.get("/api/skills")
async def get_skills_catalog() -> Dict[str, Any]:
    """List all installed server-side skills in the BoteX Skill Vault."""
    res = await asyncio.to_thread(list_skills)
    return mask_secrets_recursive(res)


@app.get("/api/skills/{skill_name}")
async def get_skill_detail(skill_name: str) -> Dict[str, Any]:
    """Retrieve full metadata and SKILL.md content for an installed skill."""
    clean_name = sanitize_identifier(skill_name)
    if not clean_name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid skill name format.",
        )
    res = await asyncio.to_thread(get_skill, clean_name)
    if not res.get("ok"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Skill '{clean_name}' not found.",
        )
    return mask_secrets_recursive(res)


@app.post("/api/skills")
async def post_install_skill(body: SkillInstallRequest) -> Dict[str, Any]:
    """Install or update a server-side skill from raw Markdown or a public URL/repo."""
    res = await install_skill_async(
        name=body.name,
        content=body.content,
        source_url=body.source_url,
        origin_repo=body.origin_repo,
        version=body.version,
        commit_sha=body.commit_sha,
        description=body.description,
        taxonomy=body.taxonomy,
    )
    if not res.get("ok"):
        audit_status = res.get("audit_status")
        if audit_status == "REJECT":
            masked_detail = mask_secrets_recursive(
                {"error": res.get("error"), "audit": res.get("audit")}
            )
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=masked_detail,
            )
        if audit_status == "SCANNER_ERROR":
            masked_detail = mask_secrets_recursive(
                {
                    "error": res.get("error")
                    or "Skill security scanner failed or timed out. Installation aborted."
                }
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=masked_detail,
            )
        err_msg = coerce_text(mask_secrets(str(res.get("error") or "Failed to install skill.")))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=err_msg,
        )
    return mask_secrets_recursive(res)


@app.delete("/api/skills/{skill_name}")
async def delete_skill_endpoint(skill_name: str) -> Dict[str, Any]:
    """Delete an installed skill from the server-side Skill Vault."""
    clean_name = sanitize_identifier(skill_name)
    if not clean_name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid skill name format.",
        )
    res = await asyncio.to_thread(delete_skill, clean_name)
    if not res.get("ok"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Skill '{clean_name}' not found.",
        )
    return mask_secrets_recursive(res)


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


async def _send_edge_brief_sync_safe(sess: _EdgeSession, payloads: List[Dict[str, Any]]) -> None:
    try:
        if sess.is_live():
            await sess.send_frame({"type": "brief_sync", "bots": payloads})
    except Exception:
        logger.debug("Failed broadcasting brief_sync to edge session", exc_info=True)


def _fanout_edge_brief_sync(payloads: List[Dict[str, Any]]) -> None:
    if not _EDGE_SESSIONS or not payloads:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    for sess in list(_EDGE_SESSIONS.values()):
        if sess.is_live():
            _spawn_bg_task(_send_edge_brief_sync_safe(sess, payloads), loop=loop)


@app.get("/api/bots")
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


@app.post("/api/bots", status_code=status.HTTP_201_CREATED)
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
        _fanout_edge_brief_sync([{"slug": res["slug"], "status": res["status"]}])
    _broadcast_swarm_event(
        "bot_status", {"slug": res.get("slug"), "status": res.get("status"), "bot": res}
    )
    return mask_secrets_recursive(res)


@app.get("/api/bots/{slug}")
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


@app.get("/api/bots/{slug}/brief")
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
    if etag and _if_none_match_hits(if_none_match, etag):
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
        _fanout_edge_brief_sync(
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
        _fanout_edge_brief_sync([{"slug": res["slug"], "status": bot_status}])


class SwarmWatchPolicyUpdateRequest(BaseModel):
    enabled: Optional[bool] = None
    dnd: Optional[bool] = None
    delivery_mode: Optional[str] = None
    bystander_privacy: Optional[bool] = None
    quiet_hours_start: Optional[str] = None
    quiet_hours_end: Optional[str] = None
    rate_limit_seconds: Optional[int] = None
    allowed_kinds: Optional[List[str]] = None


@app.get("/api/swarm/watch/policy")
async def get_swarm_watch_policy_endpoint() -> Dict[str, Any]:
    """Return the shared Swarm Watch notification policy."""
    return {"ok": True, "policy": get_swarm_watch_policy()}


@app.put("/api/swarm/watch/policy")
async def put_swarm_watch_policy_endpoint(
    body: SwarmWatchPolicyUpdateRequest,
) -> Dict[str, Any]:
    """Update the shared Swarm Watch notification policy and push to live Edge Daemons."""
    patch = body.model_dump(exclude_unset=True)
    policy = save_swarm_watch_policy(patch)
    return {"ok": True, "policy": policy}


@app.put("/api/bots/{slug}/brief")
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
        expected_etag=_parse_if_match(if_match),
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
    _fanout_brief_result(res)
    return JSONResponse(
        content=mask_secrets_recursive(res),
        headers={"ETag": etag_hdr} if etag_hdr else {},
    )


@app.post("/api/bots/{slug}/brief/refresh")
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
        logger.exception("brief refresh failed for bot %s", clean_slug)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Brief synthesis failed.",
        ) from None
    if res.get("ok"):
        etag = str(res.get("etag") or "")
        etag_hdr = f'"{etag}"' if etag else ""
        _fanout_brief_result(res)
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


@app.post("/api/swarm/leases/renew")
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


@app.post("/api/swarm/orders/{order_id}/fence")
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
    norm_status = _VALID_FENCE_STATUSES.get(str(body.status or "FENCED").strip().upper())
    if norm_status is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid fence status.",
        )

    res = await asyncio.to_thread(
        _fence_swarm_order_sync,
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
    _broadcast_swarm_event(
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
    clean_action = _EDGE_CONTROL_ACTION_MAP.get(str(action or "").strip().lower(), "")
    if not clean_action:
        return {"dispatched": False, "reason": "forbidden_control_action"}
    clean_host = coerce_text(mask_secrets(str(host_id or ""))).strip()
    if not clean_host:
        return {"dispatched": False, "reason": "no_host_assigned"}
    clean_ws = sanitize_identifier(str(workspace_id or "")) if workspace_id else ""
    session = _resolve_target_edge_session(clean_host, clean_ws) if clean_ws else None
    if session is None:
        session = _resolve_target_edge_session(clean_host, "")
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
    session = _resolve_target_edge_session(clean_host, clean_ws)
    if (
        session is None
        or not session.is_live()
        or _edge_token_store().is_revoked(session.token_record.jti)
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
    req = body or SwarmOrderActionRequest()

    if target_status == "RUNNING":
        stored_order = await asyncio.to_thread(get_work_order, clean_order)
        if not isinstance(stored_order, dict):
            _raise_for_order_mutation_error(
                {"ok": False, "error": "ORDER_NOT_FOUND", "order_id": clean_order}
            )
        current_status = str(stored_order.get("status") or "")
        try:
            current_epoch = int(stored_order.get("epoch") or 0)
        except (TypeError, ValueError):
            current_epoch = 0
        if req.fencing_epoch is not None and int(req.fencing_epoch) != current_epoch:
            _raise_for_order_mutation_error(
                {
                    "ok": False,
                    "error": "EPOCH_MISMATCH",
                    "order_id": clean_order,
                    "current_epoch": current_epoch,
                }
            )
        if current_status in work_orders.TERMINAL_STATUSES:
            _raise_for_order_mutation_error(
                {
                    "ok": False,
                    "status": current_status,
                    "reason": "order_terminal",
                    "order_id": clean_order,
                }
            )
        if not work_orders.can_transition(current_status, "RUNNING"):
            _raise_for_order_mutation_error(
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
        control_dispatch = await dispatch_edge_control_frame(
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
            _raise_for_order_mutation_error(res)
        res["control_dispatch"] = control_dispatch
        updated_order = await asyncio.to_thread(get_work_order, clean_order)
        _broadcast_swarm_event(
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
        _raise_for_order_mutation_error(res)

    stored_order = await asyncio.to_thread(get_work_order, clean_order)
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
        res["control_dispatch"] = await dispatch_edge_control_frame(
            target_host,
            control_action,
            order_id=clean_order,
            fencing_token=fencing_token,
            fencing_epoch=order_obj.get("epoch"),
            workspace_id=target_ws or None,
        )
    _broadcast_swarm_event(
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
    updated_order = get_work_order(order_id) or {}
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


@app.get("/api/backlog")
async def list_backlog_endpoint(
    request: Request,
    status_filter: Optional[str] = Query(default=None, alias="status"),
    workspace_id: Optional[str] = Query(default=None),
    host_origin: Optional[str] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
) -> Dict[str, Any]:
    operator_scope = _is_operator_backlog_scope(request)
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
        owner = _request_origin(request)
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
        mapped = _BACKLOG_STATUS_MAP.get(str(status_filter).strip().lower())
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


@app.post("/api/backlog", status_code=status.HTTP_201_CREATED)
async def create_backlog_endpoint(
    body: BacklogItemCreateRequest,
    request: Request,
) -> Dict[str, Any]:
    owner = _request_origin(request)
    status_key = str(body.status or "pending").strip().lower()
    clean_status = _BACKLOG_STATUS_MAP.get(status_key)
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
        _raise_backlog_mutation_error(res)
    return mask_secrets_recursive(res)


@app.patch("/api/backlog/{item_id}")
async def patch_backlog_endpoint(
    item_id: str,
    body: BacklogItemPatchRequest,
    request: Request,
) -> Dict[str, Any]:
    owner = _request_origin(request)
    await _owned_backlog_item_or_404(
        item_id,
        owner,
        allow_any_owner=_is_operator_backlog_scope(request),
    )
    updates = body.model_dump(exclude_unset=True)
    if "transcript" in updates and "transcript_masked" not in updates:
        updates["transcript_masked"] = updates.pop("transcript")
    else:
        updates.pop("transcript", None)
    if "status" in updates:
        clean_status = _BACKLOG_STATUS_MAP.get(str(updates.get("status") or "").strip().lower())
        if clean_status is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"ok": False, "error": "invalid_status"},
            )
        updates["status"] = clean_status
    res = await asyncio.to_thread(update_backlog_item, item_id, updates)
    if not res.get("ok"):
        _raise_backlog_mutation_error(res)
    return mask_secrets_recursive(res)


@app.delete("/api/backlog/{item_id}")
async def delete_backlog_endpoint(item_id: str, request: Request) -> Dict[str, Any]:
    owner = _request_origin(request)
    await _owned_backlog_item_or_404(
        item_id,
        owner,
        allow_any_owner=_is_operator_backlog_scope(request),
    )
    res = await asyncio.to_thread(delete_backlog_item, item_id)
    if not res.get("ok"):
        _raise_backlog_mutation_error(res)
    return mask_secrets_recursive(res)


@app.get("/api/swarm/orders")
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


@app.post("/api/swarm/orders", status_code=status.HTTP_201_CREATED)
async def create_swarm_order_endpoint(body: SwarmOrderCreateRequest) -> Dict[str, Any]:
    clean_order = sanitize_identifier(body.order_id)
    if not clean_order or clean_order != str(body.order_id).strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid order_id format.",
        )
    initial_status = _INITIAL_ORDER_STATUS_MAP.get(str(body.status or "").strip().upper(), "")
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

    res = await asyncio.to_thread(create_work_order, order_payload)
    if not res.get("ok"):
        _raise_for_order_mutation_error(res)
    _broadcast_swarm_event(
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
            triage_res = await _run_swarm_order_triage(clean_order)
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
    order = get_work_order(order_id)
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

    updated_order = get_work_order(order_id) or order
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
        _triage_and_assign_order_sync,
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
    _broadcast_swarm_event(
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
                dispatch_res = await dispatch_swarm_order_endpoint(
                    order_id,
                    SwarmOrderDispatchRequest(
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
    lock = _REDISPATCH_LOCKS.setdefault(session_key, asyncio.Lock())
    dispatched: List[str] = []
    stopped_reason = ""
    async with lock:
        ttl_hours, max_count = _redispatch_config()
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
            sess = _EDGE_SESSIONS.get(session_key)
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
                await dispatch_swarm_order_endpoint(
                    order_id,
                    SwarmOrderDispatchRequest(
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
                logger.info(
                    "Reconnect redispatch stopped for %s on order %s: %s",
                    session_key,
                    order_id,
                    stopped_reason,
                )
                break
            except Exception as exc:
                stopped_reason = coerce_text(mask_secrets(str(exc)))
                logger.warning(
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
        task = asyncio.create_task(_redispatch_queued_orders_for_session(host_id, workspace_id))
    except RuntimeError:
        return None
    _REDISPATCH_TASKS.add(task)
    task.add_done_callback(_REDISPATCH_TASKS.discard)
    return task


@app.post("/api/swarm/orders/{order_id}/triage")
async def triage_swarm_order_endpoint(order_id: str) -> Dict[str, Any]:
    """Deterministically match a WorkOrder to a specialized bot and apply dispatch policy."""
    clean_order = sanitize_identifier(order_id)
    if not clean_order or clean_order != str(order_id).strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid order_id format.",
        )
    res = await _run_swarm_order_triage(clean_order)
    return mask_secrets_recursive(res)


@app.post("/api/swarm/orders/reconcile")
async def reconcile_swarm_orders_endpoint(
    body: Optional[SwarmOrderReconcileRequest] = None,
) -> Dict[str, Any]:
    """Operator-invoked stale QUEUED hygiene; dry-run unless explicitly disabled."""
    req = body or SwarmOrderReconcileRequest()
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
                _broadcast_swarm_event(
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
    order = get_work_order(order_id)
    if order is None:
        return None, []
    # A plain limit reads the OLDEST window; ask for the newest tail directly.
    events = list_work_order_events(
        order_id, limit=_WORK_ORDER_EVENT_BACKFILL_LIMIT, newest_first=True
    )
    # Mirror the realtime frame shape: parsed `data` only, without the raw column.
    for event in events:
        event.pop("data_json", None)
    return order, events


@app.get("/api/swarm/orders/{order_id}")
async def get_swarm_order_endpoint(order_id: str) -> Dict[str, Any]:
    """Return one WorkOrder plus its newest lifecycle events for the live inspector."""
    clean_order = sanitize_identifier(order_id)
    if not clean_order or clean_order != str(order_id).strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid order_id format.",
        )
    order, events = await asyncio.to_thread(_load_order_with_events, clean_order)
    if order is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"WorkOrder '{clean_order}' not found.",
        )
    return mask_secrets_recursive({"ok": True, "order": order, "events": events})


@app.post("/api/swarm/orders/{order_id}/pause")
async def pause_swarm_order_endpoint(
    order_id: str,
    body: Optional[SwarmOrderActionRequest] = None,
) -> Dict[str, Any]:
    return await _transition_order_and_dispatch(order_id, "PAUSED", "harness_pause", body)


@app.post("/api/swarm/orders/{order_id}/resume")
async def resume_swarm_order_endpoint(
    order_id: str,
    body: Optional[SwarmOrderActionRequest] = None,
) -> Dict[str, Any]:
    return await _transition_order_and_dispatch(order_id, "RUNNING", "harness_resume", body)


@app.post("/api/swarm/orders/{order_id}/cancel")
async def cancel_swarm_order_endpoint(
    order_id: str,
    body: Optional[SwarmOrderActionRequest] = None,
) -> Dict[str, Any]:
    return await _transition_order_and_dispatch(order_id, "CANCELLED", "harness_cancel_task", body)


@app.post("/api/swarm/orders/{order_id}/dispatch")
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
    clean_harness = _sanitize_harness_spec(body.harness_id)
    if not clean_harness:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid harness_id format.",
        )

    order = await asyncio.to_thread(get_work_order, clean_order)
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

    sess = _EDGE_SESSIONS.get(f"{clean_host}:{clean_ws}")
    if sess is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Target edge host/workspace session not connected.",
        )
    store = _edge_token_store()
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

    dispatch_res = await dispatch_work_order_frame(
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
        _finalize_dispatched_work_order_sync,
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
        _raise_for_order_mutation_error(final_res)

    final_res["control_dispatch"] = dispatch_res
    _broadcast_swarm_event(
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
    with _SWARM_BRIEF_CACHE_LOCK:
        _SWARM_BRIEF_CACHE = None


def _build_swarm_brief_payload() -> Dict[str, Any]:
    """Assemble and TTL-cache the day-one Swarm Brief payload (60s TTL)."""
    global _SWARM_BRIEF_CACHE
    ws_dir = str(resolve_workspace(""))
    cache_env_key = (
        os.environ.get("BOTEX_SWARM_STORE_DB", ""),
        os.environ.get("BOTEX_PENAL_DB_PATH", ""),
        ws_dir,
    )
    now_mono = time.monotonic()
    with _SWARM_BRIEF_CACHE_LOCK:
        if (
            _SWARM_BRIEF_CACHE is not None
            and _SWARM_BRIEF_CACHE[0] == cache_env_key
            and (now_mono - _SWARM_BRIEF_CACHE[1]) < _SWARM_BRIEF_CACHE_TTL_S
        ):
            return copy.deepcopy(_SWARM_BRIEF_CACHE[2])

    degraded = False
    guardians: List[Dict[str, Any]] = []
    try:
        bots = list_bots(status="active") or []
    except Exception as exc:
        degraded = True
        logger.warning("swarm_brief list_bots degraded: %s", type(exc).__name__)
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
        res = search_memory(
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
            if src not in _TRUSTED_CONSTITUTION_ORIGINS:
                continue
            note_id = cand_id
            raw_text = str(
                cand.get("compiled_truth") or cand.get("content") or cand.get("preview") or ""
            ).strip()
            const_digest = coerce_text(mask_secrets(raw_text))[:600]
            break
    except Exception as exc:
        degraded = True
        logger.warning("swarm_brief constitution degraded: %s", type(exc).__name__)
        note_id = ""
        const_digest = ""

    bb_window_days = 30
    counts_by_code: Dict[str, Any] = {}
    counts_by_severity: Dict[str, Any] = {}
    try:
        bb_stats = get_blackbox_stats(workspace_id="", window_days=30)
        if not isinstance(bb_stats, dict):
            raise TypeError("get_blackbox_stats returned non-dict")
        bb_window_days = int(bb_stats.get("window_days", 30))
        counts_by_code = dict(bb_stats.get("counts_by_code") or {})
        counts_by_severity = dict(bb_stats.get("counts_by_severity") or {})
    except Exception as exc:
        degraded = True
        logger.warning("swarm_brief blackbox degraded: %s", type(exc).__name__)
        bb_window_days = 30
        counts_by_code = {}
        counts_by_severity = {}

    total_channels = 0
    open_channels = 0
    recent_channels: List[Any] = []
    try:
        ch_summary = get_channels_brief_summary(recent_limit=5)
        if not isinstance(ch_summary, dict):
            raise TypeError("get_channels_brief_summary returned non-dict")
        total_channels = int(ch_summary.get("total") or 0)
        open_channels = int(ch_summary.get("open") or 0)
        recent_channels = list(ch_summary.get("recent") or [])
    except Exception as exc:
        degraded = True
        logger.warning("swarm_brief channels degraded: %s", type(exc).__name__)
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
                "hard_bans": list(_SWARM_HARD_BANS),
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
        with _SWARM_BRIEF_CACHE_LOCK:
            _SWARM_BRIEF_CACHE = (cache_env_key, time.monotonic(), copy.deepcopy(payload))
    return payload


@app.get("/api/swarm/brief")
async def get_swarm_brief_endpoint() -> Dict[str, Any]:
    """Return the cached day-one Swarm Brief (guardians, constitution, BlackBox, channels)."""
    payload = await asyncio.to_thread(_build_swarm_brief_payload)
    return mask_secrets_recursive(payload)


@app.get("/api/swarm/channels")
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
                search_memory,
                query=topic,
                tag="channel-conclusion",
                scope="global",
                project="swarm",
            ),
            asyncio.to_thread(
                search_memory,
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
@app.get("/api/swarm/channels/related")
async def related_swarm_channels_endpoint(
    topic: str = Query(..., min_length=3, max_length=256),
) -> Dict[str, Any]:
    """Find existing channels and vault memories overlapping a topic, so
    callers can warn instead of silently spawning duplicate rooms."""
    norm = " ".join(str(topic).split())
    channels = await asyncio.to_thread(list_channels, topic=norm, limit=10)
    vault = await _swarm_vault_recall(norm)
    return mask_secrets_recursive(
        {
            "ok": True,
            "topic": norm,
            "channels": channels,
            "vault": vault,
            "count": len(channels) + len(vault),
        }
    )


@app.post("/api/swarm/channels", status_code=status.HTTP_201_CREATED)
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
    rel_vault = await _swarm_vault_recall(rel_topic)
    res["related"] = {
        "channels": rel_channels,
        "vault": rel_vault,
        "count": len(rel_channels) + len(rel_vault),
    }
    return mask_secrets_recursive(res)


@app.get("/api/swarm/channels/{channel_id}/messages")
async def list_swarm_channel_messages_endpoint(
    channel_id: str,
    limit: int = Query(default=50, ge=1, le=500),
    before: Optional[str] = Query(default=None),
    after: Optional[str] = Query(default=None),
) -> Dict[str, Any]:
    """List a channel's messages in chronological order (created_at cursor paging)."""
    clean_chan = _sanitize_channel_path_id(channel_id)
    channel = await asyncio.to_thread(get_channel, clean_chan)
    if channel is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Channel '{clean_chan}' not found.",
        )
    messages = await asyncio.to_thread(
        list_channel_messages,
        clean_chan,
        limit=limit,
        before=before,
        after=after,
    )
    return mask_secrets_recursive(
        {"ok": True, "channel_id": clean_chan, "messages": messages, "count": len(messages)}
    )


@app.post("/api/swarm/channels/{channel_id}/messages", status_code=status.HTTP_201_CREATED)
async def post_swarm_channel_message_endpoint(
    channel_id: str,
    body: SwarmChannelMessageRequest,
    request: Request,
) -> Dict[str, Any]:
    """Append a data-only message; 404 unknown channel, 403 participant-ACL denied."""
    clean_chan = _sanitize_channel_path_id(channel_id)
    bypass_acl = False
    if body.operator_override:
        _require_operator_browser_session(request)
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
    _on_channel_message_ingest(clean_chan, res)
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
    if _ARENA_RUNNER is None:
        _ARENA_RUNNER = ArenaRunner(
            dispatch_turn_fn=_arena_dispatch_turn,
            broadcast_fn=_broadcast_arena_update,
        )
    return _ARENA_RUNNER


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
            session = await asyncio.to_thread(get_arena_session, arena_id)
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

    verdict = validate_arena_routing(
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
    provider, model = resolve_speaker_route(routing, sender, arena_cfg)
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
    req = TaskCreateRequest(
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
    _TASKS[task_id] = entry
    try:
        await asyncio.to_thread(_save_task_persistent, task_id, entry, "")
        await _run_task_worker(task_id, req)
    except Exception as exc:
        logger.warning("arena turn dispatch failed: %s", type(exc).__name__)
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
            await asyncio.to_thread(_save_task_persistent, task_id, entry, "")
        except Exception:
            pass
        _TASKS.pop(task_id, None)
    result_data = entry.get("result_data") if isinstance(entry.get("result_data"), dict) else {}
    msgs = await asyncio.to_thread(
        list_channel_messages,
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


@app.post("/api/swarm/channels/{channel_id}/arena", status_code=status.HTTP_201_CREATED)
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
    clean_chan = _sanitize_channel_path_id(channel_id)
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
        validate_arena_routing,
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
        created_by=body.created_by or _request_origin(request),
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
    _spawn_arena_tick(clean_chan)
    _broadcast_arena_update(res)
    return mask_secrets_recursive(res)


@app.get("/api/swarm/channels/{channel_id}/arena")
async def get_swarm_channel_arena_endpoint(channel_id: str) -> Dict[str, Any]:
    """Return the channel's latest arena session plus its deterministic turn ledger."""
    clean_chan = _sanitize_channel_path_id(channel_id)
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
            "arena": _public_arena(session),
            "turns": turns,
            "count": len(turns),
        }
    )


@app.post("/api/swarm/channels/{channel_id}/arena/cancel")
async def cancel_swarm_channel_arena_endpoint(channel_id: str) -> Dict[str, Any]:
    """Immediately cancel a running arena session (server-side, deterministic)."""
    clean_chan = _sanitize_channel_path_id(channel_id)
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
    _broadcast_arena_update(updated if isinstance(updated, dict) else session)
    return mask_secrets_recursive(
        {"ok": True, "arena": _public_arena(updated if isinstance(updated, dict) else session)}
    )


@app.post("/api/swarm/channels/{channel_id}/arena/extend")
async def extend_swarm_channel_arena_endpoint(
    channel_id: str,
    body: Optional[SwarmArenaExtendRequest] = None,
) -> Dict[str, Any]:
    """Extend ``max_rounds`` (default +1, hard-capped); resumes a session that
    terminated at its round cap."""
    clean_chan = _sanitize_channel_path_id(channel_id)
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
    updated = await asyncio.to_thread(get_arena_session, str(session.get("arena_id") or ""))
    if isinstance(updated, dict) and str(updated.get("status") or "") == "running":
        _spawn_arena_tick(clean_chan)
    _broadcast_arena_update(updated if isinstance(updated, dict) else session)
    return mask_secrets_recursive(
        {
            "ok": True,
            "arena": _public_arena(updated if isinstance(updated, dict) else session),
            "max_rounds": res.get("max_rounds"),
            "resumed": bool(res.get("resumed")),
        }
    )


@app.post("/api/swarm/channels/{channel_id}/finalize")
async def finalize_swarm_channel_endpoint(channel_id: str) -> Dict[str, Any]:
    """Synthesize a channel's transcript into the Memory Vault and close it.

    Idempotent: an already-closed channel returns ``already: True``. The
    synthesis itself is sync (private event loop for provider calls), so it
    runs in a worker thread.
    """
    from botex.ops.curator.channel_synthesis import synthesize_channel

    clean_chan = _sanitize_channel_path_id(channel_id)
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
    _broadcast_swarm_event("channel_update", {"channel_id": clean_chan, "channel": updated or {}})
    return mask_secrets_recursive(res)


@app.post("/api/bots/{slug}/pause")
async def pause_bot_endpoint(slug: str, request: Request) -> Dict[str, Any]:
    _require_operator_browser_session(request)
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
    _broadcast_swarm_event(
        "bot_status", {"slug": res.get("slug"), "status": res.get("status"), "bot": res}
    )
    return mask_secrets_recursive(res)


@app.post("/api/bots/{slug}/resume")
async def resume_bot_endpoint(slug: str, request: Request) -> Dict[str, Any]:
    _require_operator_browser_session(request)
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
    _broadcast_swarm_event(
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
    if not isinstance(raw_files, list) or len(raw_files) > _EDGE_DRIFT_MAX_FILES:
        return None
    out: List[str] = []
    seen: set[str] = set()
    for item in raw_files:
        if not isinstance(item, str):
            return None
        if "\x00" in item or "\\" in item or any(ord(ch) < 32 for ch in item):
            return None
        s = item.strip()
        if not s or s.startswith("/") or _EDGE_DRIFT_WIN_DRIVE_RE.match(s):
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
    for item in raw[:_EDGE_DRIFT_MAX_COMMIT_SUBJECTS]:
        if not isinstance(item, str):
            continue
        s = _EDGE_DRIFT_CTRL_RE.sub(" ", item).strip()
        if not s:
            continue
        s = mask_secrets(s)[:_EDGE_DRIFT_MAX_SUBJECT_CHARS]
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

    project = _normalize_edge_project_slug(frame.get("project")) or session.workspace_projects.get(
        ws_id, ""
    )
    if not project:
        return {
            "type": "workspace_drift_ack",
            "ok": False,
            "workspace_id": ws_id,
            "error": "missing_project",
        }

    raw_status = str(frame.get("status") or "").strip().lower()
    clean_status = _VALID_EDGE_DRIFT_STATUSES.get(raw_status)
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
        if (base_sha and not _EDGE_DRIFT_SHA_RE.match(base_sha)) or (
            head_sha and not _EDGE_DRIFT_SHA_RE.match(head_sha)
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
        if not _EDGE_DRIFT_SHA_RE.match(head_sha):
            return {
                "type": "workspace_drift_ack",
                "ok": False,
                "workspace_id": ws_id,
                "error": "invalid_sha",
            }
        if base_sha and not _EDGE_DRIFT_SHA_RE.match(base_sha):
            return {
                "type": "workspace_drift_ack",
                "ok": False,
                "workspace_id": ws_id,
                "error": "invalid_sha",
            }
    else:
        if not _EDGE_DRIFT_SHA_RE.match(base_sha) or not _EDGE_DRIFT_SHA_RE.match(head_sha):
            return {
                "type": "workspace_drift_ack",
                "ok": False,
                "workspace_id": ws_id,
                "error": "invalid_sha",
            }

    validated_files = _validate_edge_drift_changed_files(frame.get("changed_files"))
    if validated_files is None:
        return {
            "type": "workspace_drift_ack",
            "ok": False,
            "workspace_id": ws_id,
            "error": "invalid_changed_files",
        }

    validated_subjects = _validate_edge_drift_commit_subjects(frame.get("commit_subjects"))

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
        state_val = _VALID_EDGE_WORKSPACE_STATES.get(
            str(entry.get("state") or "").strip().lower(),
            "enrolled",
        )
        label_val = coerce_text(mask_secrets(str(entry.get("label") or ""))).strip()[:128]
        item: Dict[str, str] = {
            "workspace_id": ws_id,
            "label": label_val,
            "state": state_val,
        }
        proj_val = _normalize_edge_project_slug(entry.get("project"))
        if proj_val:
            item["project"] = proj_val
        cleaned.append(item)
    return cleaned


@app.get("/api/edge/hosts/{host_id}/harnesses")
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


@app.get("/api/edge/hosts/{host_id}/workspaces")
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
        state_val = _VALID_EDGE_WORKSPACE_STATES.get(
            str(row.get("state") or "").strip().lower(),
            "enrolled",
        )
        connected = bool((sess := _EDGE_SESSIONS.get(f"{clean_host}:{ws_id}")) and sess.is_live())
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
    bucket = _PENDING_HOST_FENCES.get(clean_host)
    if bucket is None:
        while len(_PENDING_HOST_FENCES) >= _MAX_PENDING_FENCE_HOSTS:
            _PENDING_HOST_FENCES.popitem(last=False)
        bucket = deque(maxlen=_MAX_PENDING_FENCES_PER_HOST)
        _PENDING_HOST_FENCES[clean_host] = bucket
    else:
        _PENDING_HOST_FENCES.move_to_end(clean_host)
    bucket.append(dict(fence_frame))


async def deliver_pending_host_fences(session: _EdgeSession) -> List[Dict[str, Any]]:
    """Flush any pending Control Lane ``fence_epoch`` frames queued for ``session.device_id``."""
    pending = list(_PENDING_HOST_FENCES.pop(session.device_id, ()))
    delivered: List[Dict[str, Any]] = []
    for frame in pending:
        try:
            await session.send_frame(frame, priority=0)
            delivered.append(frame)
        except Exception:
            queue_pending_host_fence(session.device_id, frame)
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
                            now_ts + _HOST_LEASE_TTL_S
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
                            now_ts + _HOST_LEASE_TTL_S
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
        candidate_hosts = [s.device_id for s in _EDGE_SESSIONS.values() if s.is_live()]
    failovers = await asyncio.to_thread(
        _sweep_expired_host_leases_sync,
        now=now,
        candidate_hosts=candidate_hosts,
        db_path=db_path,
    )
    for event in failovers:
        stale_host = str(event.get("stale_host") or "")
        if not stale_host:
            continue
        matching_sessions = [s for s in _EDGE_SESSIONS.values() if s.device_id == stale_host]
        if matching_sessions:
            for sess in matching_sessions:
                try:
                    await sess.send_frame(event, priority=0)
                except Exception:
                    queue_pending_host_fence(stale_host, event)
        else:
            queue_pending_host_fence(stale_host, event)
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
                parsed = _HOST_LEASE_SWEEP_DEFAULT_INTERVAL_S
            if not math.isfinite(parsed):
                parsed = _HOST_LEASE_SWEEP_DEFAULT_INTERVAL_S
        else:
            parsed = _HOST_LEASE_SWEEP_DEFAULT_INTERVAL_S
        if parsed <= 0:
            return
        sleep_s = max(_HOST_LEASE_SWEEP_MIN_INTERVAL_S, parsed)
    else:
        if not math.isfinite(interval_s) or interval_s <= 0:
            return
        sleep_s = float(interval_s)

    while True:
        await asyncio.sleep(sleep_s)
        try:
            failovers = await sweep_expired_host_leases()
            if failovers:
                logger.info(
                    "Host lease sweeper fenced %d expired lease(s).",
                    len(failovers),
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Host lease sweeper tick failed: %s", type(exc).__name__)


# SQLite error families that mean "this vault index cannot be read right now"
# (missing, locked, unreadable or damaged file). Anything else — schema drift,
# SQL mistakes — is a bug and must stay loud. Matched by family because sqlite3
# reports extended codes (e.g. SQLITE_CANTOPEN_ISDIR).
_UNREADABLE_INDEX_SQLITE_ERRORS = (
    "SQLITE_CANTOPEN",
    "SQLITE_BUSY",
    "SQLITE_LOCKED",
    "SQLITE_IOERR",
    "SQLITE_CORRUPT",
    "SQLITE_NOTADB",
    "SQLITE_PERM",
    "SQLITE_READONLY",
)


def _is_unreadable_index_error(exc: BaseException) -> bool:
    if isinstance(exc, OSError):
        return True
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    name = getattr(exc, "sqlite_errorname", "") or ""
    return any(name == fam or name.startswith(fam + "_") for fam in _UNREADABLE_INDEX_SQLITE_ERRORS)


def _read_vault_graph(
    mem_dir: Path, sc: str
) -> tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    """Read one vault's nodes and edges. Raises without side effects, so a vault
    that fails midway is never partially included in the graph."""
    conn = _get_index_db(mem_dir)
    try:
        m_rows = conn.execute(
            "SELECT id, title, kind, tags, status, compiled_truth, timestamp, project FROM memories_meta;"
        ).fetchall()
        nodes: Dict[str, Dict[str, Any]] = {}
        for r in m_rows:
            mid = r["id"]
            raw_tags = r["tags"].split() if r["tags"] else []
            nodes[mid] = {
                "id": mid,
                "title": r["title"] or mid,
                "kind": r["kind"] or "context",
                "tags": raw_tags,
                "status": r["status"] or "active",
                "compiled_truth": bool(r["compiled_truth"]),
                "timestamp": r["timestamp"] or "",
                "project": r["project"] or "",
                "scope": sc,
                "in_degree": 0,
                "out_degree": 0,
            }

        e_rows = conn.execute("SELECT source_id, target_id, kind FROM memories_edges;").fetchall()
        edges: List[Dict[str, Any]] = [
            {
                "source": er["source_id"],
                "target": er["target_id"],
                "kind": er["kind"] or "wikilink",
            }
            for er in e_rows
        ]
    finally:
        conn.close()
    return nodes, edges


def _degraded_graph_health(
    nodes: List[Dict[str, Any]], edges: List[Dict[str, Any]]
) -> Dict[str, Any]:
    """Health payload in the published shape for a graph that could not be fully
    read: bare counts only, since link/orphan diagnostics over a partial graph
    would be misleading."""
    return {
        "total_nodes": len(nodes),
        "total_edges": len(edges),
        "broken_count": 0,
        "orphan_count": 0,
        "cycle_count": 0,
        "is_healthy": False,
    }


def _fetch_memory_graph_sync(ws: Path, scope: str) -> Dict[str, Any]:
    health = find_graph_health(workspace_dir=ws, scope=scope)

    search_dirs = _resolve_scope_dirs(ws, scope)
    nodes_map: Dict[str, Dict[str, Any]] = {}
    edges_list: List[Dict[str, Any]] = []
    skipped_dirs: List[str] = []

    for mem_dir, sc in search_dirs:
        if not mem_dir.exists() or not mem_dir.is_dir():
            continue
        try:
            dir_nodes, dir_edges = _read_vault_graph(mem_dir, sc)
        except (sqlite3.DatabaseError, OSError) as exc:
            if not _is_unreadable_index_error(exc):
                raise
            # An existing-but-unreadable index degrades to a skipped scope dir,
            # never a whole-response 500. Scope-qualified because local and
            # global vaults are both usually named "memory"; never a path.
            skipped_dirs.append(f"{sc}:{mem_dir.name}")
            logger.warning(
                "Memory graph: skipping unreadable vault index (scope=%s, name=%s, error=%s)",
                sc,
                mem_dir.name,
                getattr(exc, "sqlite_errorname", None) or type(exc).__name__,
            )
            continue
        for mid, node in dir_nodes.items():
            nodes_map.setdefault(mid, node)
        edges_list.extend(dir_edges)

    for e in edges_list:
        s, t = e["source"], e["target"]
        if s in nodes_map:
            nodes_map[s]["out_degree"] += 1
        if t in nodes_map:
            nodes_map[t]["in_degree"] += 1

    nodes = list(nodes_map.values())
    # The health audit reports its own failure as {"ok": False, "error": "..."}:
    # that breaks the published health shape and carries raw exception text.
    if not isinstance(health, dict) or "total_nodes" not in health:
        health = _degraded_graph_health(nodes, edges_list)

    payload: Dict[str, Any] = {
        "ok": True,
        "nodes": nodes,
        "edges": edges_list,
        "health": health,
    }
    if skipped_dirs:
        payload["skipped_dirs"] = skipped_dirs
    return payload


@app.get("/api/memory/graph")
async def get_memory_graph(
    scope: str = Query(default="all"),
    workspace_dir: str = Query(default="."),
) -> Dict[str, Any]:
    """Retrieve full knowledge graph nodes, wikilink edges, and health integrity report."""
    ws = resolve_workspace(workspace_dir)
    res = await asyncio.to_thread(_fetch_memory_graph_sync, ws, scope)
    return mask_secrets_recursive(res)


def _canvas_side(dx: float, dy: float) -> str:
    if abs(dx) >= abs(dy):
        return "right" if dx >= 0 else "left"
    return "bottom" if dy >= 0 else "top"


_CANVAS_OPPOSITE_SIDE = {"top": "bottom", "bottom": "top", "left": "right", "right": "left"}


def _canvas_is_stale(timestamp: str, now_ts: float, stale_after_s: float = 180 * 86400) -> bool:
    if not timestamp:
        return False
    try:
        dt = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (now_ts - dt.timestamp()) > stale_after_s
    except (ValueError, TypeError, OverflowError, OSError):
        return False


def _fetch_memory_canvas_sync(ws: Path, scope: str, memory_id: str) -> Dict[str, Any]:
    """Build a JSON Canvas 1.0 document for one note's hard-link neighborhood
    plus deterministic FTS-based suggested (not-yet-linked) neighbors."""
    search_dirs = _resolve_scope_dirs(ws, scope)

    meta_cols = "id, title, kind, tags, status, compiled_truth, timestamp, project"

    def _row_to_node(r: sqlite3.Row, sc: str) -> Dict[str, Any]:
        mid = r["id"]
        return {
            "id": mid,
            "title": r["title"] or mid,
            "kind": r["kind"] or "context",
            "tags": r["tags"].split() if r["tags"] else [],
            "status": r["status"] or "active",
            "compiled_truth": bool(r["compiled_truth"]),
            "timestamp": r["timestamp"] or "",
            "project": r["project"] or "",
            "scope": sc,
            "in_degree": 0,
            "out_degree": 0,
        }

    # Targeted reads only — the canvas needs the center note plus its
    # incident-edge neighborhood, never whole-vault scans. Each vault's reads
    # stay all-or-nothing: an index that fails midway contributes nothing,
    # matching the _read_vault_graph skip semantics.
    vault_reads: List[Tuple[Path, str, Optional[sqlite3.Row], List[sqlite3.Row]]] = []
    for mem_dir, sc in search_dirs:
        if not mem_dir.exists() or not mem_dir.is_dir():
            continue
        try:
            conn = _get_index_db(mem_dir)
            try:
                center_row = conn.execute(
                    f"SELECT {meta_cols} FROM memories_meta WHERE id = ?;",
                    (memory_id,),
                ).fetchone()
                incident = conn.execute(
                    "SELECT source_id, target_id FROM memories_edges"
                    " WHERE source_id = ? OR target_id = ?;",
                    (memory_id, memory_id),
                ).fetchall()
            finally:
                conn.close()
        except (sqlite3.DatabaseError, OSError) as exc:
            if not _is_unreadable_index_error(exc):
                raise
            continue
        vault_reads.append((mem_dir, sc, center_row, incident))

    # Hard-link candidates are the far endpoints of the center's incident
    # edges, unioned across scopes: a cross-vault edge's far node may live in
    # another scope's index, so metadata and degree counts resolve per vault
    # over the shared candidate id set. The self-link is dropped — the center
    # is already emitted once and must not duplicate as its own ring node.
    candidates = {
        (r["source_id"] if r["target_id"] == memory_id else r["target_id"])
        for _dir, _sc, _center, e_rows in vault_reads
        for r in e_rows
    }
    candidates.discard(memory_id)

    nodes_map: Dict[str, Dict[str, Any]] = {}
    if candidates:
        ph = ", ".join("?" for _ in candidates)
        params = sorted(candidates)
        in_deg: Dict[str, int] = {}
        out_deg: Dict[str, int] = {}
        alive: List[Tuple[Path, str, Optional[sqlite3.Row], List[sqlite3.Row]]] = []
        for mem_dir, sc, center_row, incident in vault_reads:
            try:
                conn = _get_index_db(mem_dir)
                try:
                    m_rows = conn.execute(
                        f"SELECT {meta_cols} FROM memories_meta WHERE id IN ({ph});",
                        params,
                    ).fetchall()
                    o_rows = conn.execute(
                        "SELECT source_id AS mid, COUNT(*) AS c FROM memories_edges"
                        f" WHERE source_id IN ({ph}) GROUP BY source_id;",
                        params,
                    ).fetchall()
                    i_rows = conn.execute(
                        "SELECT target_id AS mid, COUNT(*) AS c FROM memories_edges"
                        f" WHERE target_id IN ({ph}) GROUP BY target_id;",
                        params,
                    ).fetchall()
                finally:
                    conn.close()
            except (sqlite3.DatabaseError, OSError) as exc:
                if not _is_unreadable_index_error(exc):
                    raise
                continue
            for r in m_rows:
                nodes_map.setdefault(r["id"], _row_to_node(r, sc))
            for r in o_rows:
                out_deg[r["mid"]] = out_deg.get(r["mid"], 0) + r["c"]
            for r in i_rows:
                in_deg[r["mid"]] = in_deg.get(r["mid"], 0) + r["c"]
            alive.append((mem_dir, sc, center_row, incident))
        vault_reads = alive
        for mid, node in nodes_map.items():
            node["in_degree"] = in_deg.get(mid, 0)
            node["out_degree"] = out_deg.get(mid, 0)

    readable_dirs: List[Tuple[Path, str]] = [(d, sc) for d, sc, _c, _e in vault_reads]
    center = next(
        (_row_to_node(c_row, sc) for _d, sc, c_row, _e in vault_reads if c_row is not None),
        None,
    )
    if center is None:
        return {"ok": False, "error": "memory_not_found"}

    hard_ids = sorted(
        (mid for mid in candidates if mid in nodes_map),
        key=lambda mid: (-(nodes_map[mid]["in_degree"] + nodes_map[mid]["out_degree"]), mid),
    )[:12]
    hard_set = set(hard_ids)

    # Suggested neighbors: FTS5 coverage over the center's own title+tags,
    # never user input — memory_id is a lookup key only. FTS syntax or index
    # errors degrade to zero suggestions, never a 500 (council amendment 2).
    suggested_ids: List[str] = []
    fts_q = _sanitize_fts_query(" ".join([center["title"], *center["tags"][:5]]))
    if fts_q:
        best_rank: Dict[str, float] = {}
        for mem_dir, _sc in readable_dirs:
            try:
                conn = _get_index_db(mem_dir)
                try:
                    rows = conn.execute(
                        "SELECT id, rank FROM memories_fts WHERE memories_fts MATCH ? ORDER BY rank LIMIT 20",
                        (fts_q,),
                    ).fetchall()
                finally:
                    conn.close()
            except sqlite3.Error:
                continue
            for row in rows:
                rid = row["id"]
                if rid not in best_rank or row["rank"] < best_rank[rid]:
                    best_rank[rid] = row["rank"]
        missing = sorted(rid for rid in best_rank if rid not in nodes_map)
        if missing:
            ph = ", ".join("?" for _ in missing)
            for mem_dir, sc in readable_dirs:
                try:
                    conn = _get_index_db(mem_dir)
                    try:
                        s_rows = conn.execute(
                            f"SELECT {meta_cols} FROM memories_meta WHERE id IN ({ph});",
                            missing,
                        ).fetchall()
                    finally:
                        conn.close()
                except sqlite3.Error:
                    continue
                for r in s_rows:
                    nodes_map.setdefault(r["id"], _row_to_node(r, sc))
        for rid in sorted(best_rank, key=lambda r: (best_rank[r], r)):
            node = nodes_map.get(rid)
            if (
                node is None
                or rid == memory_id
                or rid in hard_set
                or rid in suggested_ids
                or node.get("status") != "active"
                or _is_ledger_node(node)
            ):
                continue
            suggested_ids.append(rid)
            if len(suggested_ids) >= 6:
                break

    now_ts = datetime.now(tz=timezone.utc).timestamp()
    canvas_nodes: List[Dict[str, Any]] = []
    canvas_edges: List[Dict[str, Any]] = []

    def _node_text(node: Dict[str, Any], suggested: bool) -> str:
        text = (
            f"### {node['title']}\n"
            f"**kind:** {node['kind']} · **status:** {node['status']} · "
            f"**project:** {node.get('project') or '—'}"
        )
        if suggested:
            text += "\n*suggested — no [[link]] yet*"
        return text

    def _emit_node(
        node: Dict[str, Any], x: float, y: float, w: int, h: int, suggested: bool
    ) -> None:
        out: Dict[str, Any] = {
            "id": node["id"],
            "type": "text",
            "x": int(round(x - w / 2)),
            "y": int(round(y - h / 2)),
            "width": w,
            "height": h,
            "text": _node_text(node, suggested),
        }
        if suggested:
            out["color"] = "6"
        elif _canvas_is_stale(str(node.get("timestamp") or ""), now_ts):
            out["color"] = "5"
        canvas_nodes.append(out)

    _emit_node(center, 0.0, 0.0, 280, 140, suggested=False)

    def _emit_ring(ids: List[str], radius: float, w: int, h: int, suggested: bool) -> None:
        count = len(ids)
        for idx, mid in enumerate(ids):
            angle = -math.pi / 2 + (2 * math.pi * idx / count)
            x = radius * math.cos(angle)
            y = radius * math.sin(angle)
            node = nodes_map[mid]
            _emit_node(node, x, y, w, h, suggested)
            side_center = _canvas_side(x, y)
            edge: Dict[str, Any] = {
                "id": f"e-{memory_id}-{mid}",
                "fromNode": memory_id,
                "fromSide": side_center,
                "toNode": mid,
                "toSide": _CANVAS_OPPOSITE_SIDE[side_center],
                "label": "suggested" if suggested else "[[link]]",
            }
            if suggested:
                edge["color"] = "6"
            canvas_edges.append(edge)

    _emit_ring(hard_ids, 280.0, 280, 140, suggested=False)
    _emit_ring(suggested_ids, 460.0, 260, 120, suggested=True)

    return {
        "ok": True,
        "canvas": {"nodes": canvas_nodes, "edges": canvas_edges},
        "center": memory_id,
        "hard_neighbors": len(hard_ids),
        "suggested_neighbors": len(suggested_ids),
    }


@app.get("/api/memory/canvas")
async def get_memory_canvas(
    memory_id: str = Query(...),
    scope: str = Query(default="all"),
    workspace_dir: str = Query(default="."),
) -> Dict[str, Any]:
    """Export one note's link neighborhood as an Obsidian JSON Canvas document."""
    clean_mid = sanitize_identifier(memory_id)
    if not clean_mid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid memory_id format.",
        )
    ws = resolve_workspace(workspace_dir)
    res = await asyncio.to_thread(_fetch_memory_canvas_sync, ws, scope, clean_mid)
    return mask_secrets_recursive(res)


@app.get("/api/memory/backlinks")
async def get_memory_backlinks_endpoint(
    request: Request,
    memory_id: str = Query(...),
    scope: str = Query(default="all"),
    workspace_dir: str = Query(default="."),
) -> Dict[str, Any]:
    """Retrieve all memory notes referencing the specified memory_id via [[wikilinks]]."""
    clean_mid = sanitize_identifier(memory_id)
    if not clean_mid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid memory_id format.",
        )
    ws = resolve_workspace(workspace_dir)
    is_op = request.scope.get("botex_principal") == "operator"
    res = await asyncio.to_thread(
        get_backlinks,
        workspace_dir=ws,
        memory_id=clean_mid,
        scope=scope,
        caller_workspace=workspace_dir,
        allow_restricted=is_op,
    )
    return mask_secrets_recursive(res)


# ---------------------------------------------------------------------------
# Knowledge Graph Curator Endpoints (Option A, Zero Recipe Pollution)
# ---------------------------------------------------------------------------


@app.get("/api/curator/status")
async def get_curator_status_endpoint(
    workspace_dir: str = Query(default="."),
) -> Dict[str, Any]:
    """Retrieve the latest knowledge graph curator audit status and beacon health."""
    from botex.curator import get_curator_status

    ws = resolve_workspace(workspace_dir)
    res = get_curator_status(workspace_dir=ws)
    return mask_secrets_recursive(res)


@app.post("/api/curator/run")
async def trigger_curator_run_endpoint(
    req: Optional[CuratorRunRequest] = None,
) -> Dict[str, Any]:
    """Trigger an autonomous knowledge graph curation cycle with multi-tier LLM fallback."""
    from botex.curator import run_curation_async

    body = req or CuratorRunRequest()
    ws = resolve_workspace(body.workspace_dir)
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


@app.get("/api/truth-proposals")
async def list_truth_proposals_endpoint(
    status: str = Query(default="pending"),
    scope: str = Query(default="all"),
    workspace_dir: str = Query(default="."),
    limit: int = Query(default=200),
) -> Dict[str, Any]:
    """List compiled-truth review proposals (pending by default) across scopes."""
    from botex.memory import truth_proposals

    ws = resolve_workspace(workspace_dir)
    res = await asyncio.to_thread(
        truth_proposals.list_proposals,
        workspace_dir=ws,
        scope=scope,
        status=status,
        limit=limit,
    )
    return mask_secrets_recursive(res)


@app.get("/api/truth-proposals/stats")
async def truth_proposals_stats_endpoint(
    scope: str = Query(default="all"),
    workspace_dir: str = Query(default="."),
) -> Dict[str, Any]:
    """Per-prompt-version accept/reject aggregation plus the autonomy gate state."""
    from botex.config import load_config
    from botex.memory import truth_proposals
    from botex.ops.curator.prompts import COMPILED_TRUTH_PROMPT_VERSION

    ws = resolve_workspace(workspace_dir)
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


@app.post("/api/truth-proposals/seed-legacy")
async def seed_legacy_truth_proposals_endpoint(body: TruthProposalSeedRequest) -> Dict[str, Any]:
    """Retro-seed review rows for notes already carrying curator-applied CT sections."""
    from botex.memory import truth_proposals

    ws = resolve_workspace(body.workspace_dir)
    res = await asyncio.to_thread(truth_proposals.seed_legacy, workspace_dir=ws, scope=body.scope)
    return mask_secrets_recursive(res)


@app.post("/api/truth-proposals/{proposal_id}/decide")
async def decide_truth_proposal_endpoint(
    proposal_id: str, body: TruthProposalDecideRequest
) -> Dict[str, Any]:
    """Apply a human accept/reject decision; provenance comes from server context."""
    from botex.memory import truth_proposals

    ws = resolve_workspace(body.workspace_dir)
    origin = _sanitize_mcp_client_origin(MCP_CLIENT_ORIGIN.get("")) or "cloud_api"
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

    records = load_analytics()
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


@app.get("/api/learning/status")
async def get_learning_status_endpoint(
    workspace_dir: str = Query(default="."),
) -> Dict[str, Any]:
    """Expose real self-improvement loop telemetry: lessons, proposals, ledger, curator."""
    ws = resolve_workspace(workspace_dir)
    res = await asyncio.to_thread(_collect_learning_status_sync, ws)
    return mask_secrets_recursive(res)


# ---------------------------------------------------------------------------
# Chat Session Management & Memory Export
# ---------------------------------------------------------------------------


@app.post("/api/chat/abort")
async def abort_chat(
    session_id: str = Query(default=""),
    model: str = Query(default=""),
    provider: str = Query(default=""),
) -> Dict[str, Any]:
    """Abort in-flight chat generation and release Ollama VRAM if active."""
    # 1. Cancel in-flight asyncio task immediately to sever HTTP socket to Ollama
    active_task = _active_chat_tasks.get(session_id)
    if active_task and not active_task.done():
        active_task.cancel()

    # 2. If local provider, unload model from VRAM immediately
    prov_norm = provider.lower()
    if prov_norm == "ollama" or any(
        k in model.lower() for k in ("bielik", "nemo", "hermes", "qwen", "llama")
    ):
        await asyncio.to_thread(_unload_ollama_model_sync, model)
    return {"ok": True, "session_id": session_id, "status": "ABORTED"}


@app.get("/api/chat/sessions")
async def list_chat_sessions(workspace_dir: str = Query("")) -> Dict[str, Any]:
    """List historical multi-turn chat sessions stored in memory and on disk."""
    ws = resolve_workspace(workspace_dir)
    sessions = await asyncio.to_thread(default_chat_manager.list_sessions, workspace_dir=ws)
    return {"sessions": sessions, "count": len(sessions)}


@app.get("/api/chat/sessions/{session_id}")
async def get_chat_session(session_id: str, workspace_dir: str = Query("")) -> Dict[str, Any]:
    """Retrieve full transcript and metadata for a specific chat session."""
    clean_sid = sanitize_identifier(session_id)
    if not clean_sid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid session_id format.",
        )
    ws = resolve_workspace(workspace_dir)
    sess = await asyncio.to_thread(default_chat_manager.get_session, clean_sid, workspace_dir=ws)
    if not sess:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Chat session '{clean_sid}' not found.",
        )
    return sess.to_dict()


@app.delete("/api/chat/sessions/{session_id}")
async def delete_chat_session(session_id: str, workspace_dir: str = Query("")) -> Dict[str, Any]:
    """Delete a chat session from memory and disk."""
    clean_sid = sanitize_identifier(session_id)
    if not clean_sid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid session_id format.",
        )
    ws = resolve_workspace(workspace_dir)
    ok = default_chat_manager.delete_session(clean_sid, workspace_dir=ws)
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Chat session '{clean_sid}' not found.",
        )
    return {"ok": True, "session_id": clean_sid}


@app.post("/api/chat/sessions/{session_id}/compact")
async def compact_chat_session(
    session_id: str,
    workspace_dir: str = Query(""),
) -> Dict[str, Any]:
    """Manually compact older turns into the session compaction sidecar without mutating history."""
    clean_sid = sanitize_identifier(session_id)
    if not clean_sid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid session_id format.",
        )
    ws = resolve_workspace(workspace_dir)
    sess = default_chat_manager.get_session(clean_sid, workspace_dir=ws)
    if not sess:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Chat session '{clean_sid}' not found.",
        )
    if sess.lock.locked():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Chat session is currently streaming a turn.",
        )
    async with sess.lock:
        res = await compact_session(sess, manual=True)
    return mask_secrets_recursive(res)


@app.post("/api/chat/sessions/{session_id}/save_to_memory")
async def save_chat_session_to_memory(
    session_id: str, body: SaveChatToMemoryRequest
) -> Dict[str, Any]:
    """Export and store conversation transcript or summary into Workspace Memory Vault (.botex/memory/)."""
    clean_sid = sanitize_identifier(session_id)
    if not clean_sid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid session_id format.",
        )
    ws = resolve_workspace(body.workspace_dir)
    res = default_chat_manager.save_chat_to_memory(
        session_id=clean_sid,
        workspace_dir=ws,
        title=body.title,
        kind=body.kind,
        scope=body.scope,
        content=body.content,
        tags=filter_reserved_tags(body.tags),
    )
    if not res.get("ok"):
        logger.warning("Save chat to memory failed.")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Failed to save chat transcript to memory vault.",
        )
    return mask_secrets_recursive(res)


# ---------------------------------------------------------------------------
# REST Endpoints: BlackBox Incident Reporting (operator)
# ---------------------------------------------------------------------------


def _assistant_message_at(messages: List[Any], message_timestamp: int) -> Optional[Any]:
    """Closest assistant message within 1 s of the UI-reported timestamp, if any."""
    best: Optional[Any] = None
    best_delta = 1001
    for msg in messages:
        if msg.role != "assistant":
            continue
        delta = abs(int(msg.timestamp * 1000) - message_timestamp)
        if delta < best_delta:
            best, best_delta = msg, delta
    return best


@app.post("/api/blackbox/incidents", status_code=status.HTTP_201_CREATED)
async def report_blackbox_incident(
    body: BlackboxIncidentRequest, request: Request
) -> Dict[str, Any]:
    """Flag a chat answer in the BlackBox ledger; the offender is resolved server-side."""
    if request.headers.get("x-agent-id"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: agent provenance cannot report incidents.",
        )
    _require_operator_browser_session(request)

    provider = ""
    model = ""
    if body.session_id is not None and body.session_id.strip():
        clean_sid = sanitize_identifier(body.session_id)
        if not clean_sid:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid session_id format.",
            )
        sess = default_chat_manager.get_session(
            clean_sid, workspace_dir=resolve_workspace(body.workspace_dir or "")
        )
        if sess is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Chat session '{clean_sid}' not found.",
            )
        provider, model = sess.provider, sess.model
        if body.message_timestamp is not None:
            match = _assistant_message_at(sess.messages, body.message_timestamp)
            if match is not None:
                provider = match.provider or provider
                model = match.model or model
    elif body.offender is not None and body.offender.strip():
        model = body.offender.strip()
    resolved_actor = f"{provider}/{model}".strip("/")
    if not resolved_actor:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Could not resolve the model behind this message.",
        )
    try:
        rec = await asyncio.to_thread(
            blackbox.record_incident,
            actor_agent=resolved_actor,
            reported_by="operator_pwa",
            violation_code=body.violation_code,
            severity=body.severity,
            evidence_snippet=body.evidence_snippet[:500],
            enforcement_action=body.enforcement_action,
            skill_recipe=body.skill_recipe,
            source="operator",
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    logger.warning(
        "operator_pwa flagged chat incident %s for %s (%s)",
        rec.get("incident_id"),
        rec.get("actor_agent"),
        rec.get("violation_code"),
    )
    return mask_secrets_recursive({"ok": True, **rec})


@app.get("/api/blackbox/rap-sheet")
async def get_blackbox_rap_sheet(
    request: Request,
    actor_agent: str = Query(default=""),
    workspace_dir: str = Query(default=""),
    limit: int = Query(default=20, ge=1, le=200),
    window_days: int = Query(default=30, ge=1, le=365),
) -> Dict[str, Any]:
    """Read the BlackBox ledger; an empty workspace_dir or '*' spans all workspaces."""
    _require_operator_browser_session(request)
    try:
        ws_key = botex_server._resolve_blackbox_workspace(workspace_dir, allow_all=True)
        sheet = await asyncio.to_thread(
            blackbox.get_rap_sheet,
            actor_agent=actor_agent,
            workspace_id=ws_key,
            limit=limit,
            window_days=window_days,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    return mask_secrets_recursive(sheet)


# ---------------------------------------------------------------------------
# Streaming Chat Endpoints: SSE & WebSocket
# ---------------------------------------------------------------------------


@app.post("/api/chat")
async def post_chat(
    body: ChatRequest,
    last_event_id: Optional[str] = Header(default=None, alias="Last-Event-ID"),
) -> EventSourceResponse:
    """Stream conversational chat turns using Server-Sent Events with WAN replay and keepalives."""
    clean_sid = sanitize_identifier(body.session_id) if body.session_id else None
    if body.session_id and not clean_sid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid session_id format.",
        )
    if body.message and len(body.message) > 32768:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Chat message exceeds maximum allowed length (32768 characters).",
        )
    if body.system_prompt and len(body.system_prompt) > 32768:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="System prompt exceeds maximum allowed length (32768 characters).",
        )
    session = default_chat_manager.get_or_create_session(
        session_id=clean_sid,
        workspace_dir=body.workspace_dir,
        model=body.model,
        provider=body.provider,
        profile=body.profile,
        system_prompt=body.system_prompt,
    )

    async def event_generator():
        curr_t = asyncio.current_task()
        if curr_t and session.session_id:
            _active_chat_tasks[session.session_id] = curr_t
        try:
            async with session.lock:
                # 1. Replay missed events if client reconnected with Last-Event-ID
                if last_event_id:
                    missed = _get_sse_replay_events(session.session_id, last_event_id)
                    for ev in missed:
                        yield ServerSentEvent(
                            data=json.dumps(ev["data"]),
                            event=ev["event"],
                            id=ev["id"],
                        )

                # 2. Stream new turn chunks
                seq_num = 0
                carry = ""
                async for chunk in stream_chat_turn(session, user_input=body.message):
                    seq_num += 1
                    ev_id = f"{session.session_id}_{int(time.time() * 1000)}_{seq_num}"
                    masked_chunk, carry = mask_stream_chunk(chunk, carry)
                    ev_type = masked_chunk.get("type", "message")
                    _record_sse_event(session.session_id, ev_id, ev_type, masked_chunk)
                    yield ServerSentEvent(
                        data=json.dumps(masked_chunk),
                        event=ev_type,
                        id=ev_id,
                    )
        except asyncio.CancelledError:
            # Client aborted or explicitly requested abort
            pass
        finally:
            if session.session_id:
                _active_chat_tasks.pop(session.session_id, None)

    return EventSourceResponse(
        event_generator(),
        ping=15,
        ping_message_factory=lambda: ServerSentEvent(comment="keepalive"),
    )


@app.websocket("/api/chat/ws")
async def chat_websocket(websocket: WebSocket) -> None:
    """Bidirectional WebSocket chat endpoint with 15s ping heartbeat and auth support."""
    allowed, _ = _GATEWAY_RATE_LIMITER.check_allow(_extract_client_ip_from_scope(websocket.scope))
    if not allowed or len(_ACTIVE_WEBSOCKETS) >= 32:
        await websocket.close(
            code=status.WS_1008_POLICY_VIOLATION,
            reason="Rate or connection limit exceeded",
        )
        return

    ws_origin = websocket.headers.get("origin", "")
    if ws_origin.strip() and not _is_allowed_origin(ws_origin, websocket.headers.get("host", "")):
        await websocket.close(
            code=status.WS_1008_POLICY_VIOLATION,
            reason="Forbidden: cross-origin request",
        )
        return

    await websocket.accept()

    if not _is_auth_configured():
        client_host = websocket.client.host if websocket.client else ""
        forwarded_for = websocket.headers.get("x-forwarded-for", "").strip()
        strict_auth = os.environ.get("BOTEX_STRICT_AUTH", "").lower() in ("1", "true", "yes")
        is_loopback = bool(
            client_host
            and client_host in ("127.0.0.1", "localhost", "::1", "testclient")
            and not forwarded_for
        )
        if strict_auth or not is_loopback:
            await websocket.close(
                code=status.WS_1008_POLICY_VIOLATION,
                reason="Forbidden: Remote access requires BOTEX_ACCESS_TOKEN or BOTEX_ACCESS_TOKEN_HASH",
            )
            return
    else:
        # Bearer header or first auth frame only: query-string credentials are
        # persisted by access/proxy logs, so no route may accept them.
        token = ""
        auth_header = websocket.headers.get("authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[7:].strip()

        authenticated = _verify_access_token(token)
        if not authenticated:
            # Allow auth via first message: {"type": "auth", "token": "..."}
            try:
                auth_msg = await asyncio.wait_for(websocket.receive_json(), timeout=5.0)
                if (
                    isinstance(auth_msg, dict)
                    and auth_msg.get("type") == "auth"
                    and _verify_access_token(str(auth_msg.get("token", "")))
                ):
                    authenticated = True
                    await websocket.send_json({"type": "auth_ok"})
            except Exception:
                authenticated = False

        if not authenticated:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Unauthorized")
            return

    ws_lock = asyncio.Lock()
    _ACTIVE_WEBSOCKETS[websocket] = ws_lock

    # Periodic 15s ping heartbeat task to keep connections alive through proxies
    async def heartbeat_loop() -> None:
        try:
            while True:
                await asyncio.sleep(15)
                await _send_ws_json_safe(websocket, {"type": "ping", "timestamp": time.time()})
        except (asyncio.CancelledError, Exception):
            pass

    heartbeat_task = asyncio.create_task(heartbeat_loop())

    try:
        while True:
            data = await websocket.receive_json()
            if not isinstance(data, dict):
                continue
            msg_type = data.get("type")
            if msg_type == "pong":
                continue
            elif msg_type == "ping":
                await _send_ws_json_safe(websocket, {"type": "pong", "timestamp": time.time()})
                continue
            elif msg_type == "task_subscribe":
                tid = sanitize_identifier(str(data.get("task_id") or ""))
                if tid:
                    _WS_TASK_SUBS.setdefault(websocket, set()).add(tid)
                continue
            elif msg_type == "task_unsubscribe":
                subs = _WS_TASK_SUBS.get(websocket)
                if subs:
                    subs.discard(str(data.get("task_id") or ""))
                continue
            elif msg_type == "abort" or msg_type == "cancel":
                abort_mod = data.get("model", "")
                abort_prov = (data.get("provider") or "").lower()
                if abort_prov == "ollama" or "bielik" in abort_mod.lower():
                    await asyncio.to_thread(_unload_ollama_model_sync, abort_mod)
                await _send_ws_json_safe(
                    websocket, {"type": "done", "finish_reason": "aborted", "content": ""}
                )
                continue
            elif msg_type == "message" or "message" in data or "content" in data:
                content = data.get("content") or data.get("message") or ""
                if len(str(content)) > 32768:
                    await _send_ws_json_safe(
                        websocket,
                        {
                            "type": "error",
                            "error": "Chat message exceeds maximum allowed length (32768 characters).",
                        },
                    )
                    continue
                sys_prompt = data.get("system_prompt")
                if sys_prompt and len(str(sys_prompt)) > 32768:
                    await _send_ws_json_safe(
                        websocket,
                        {
                            "type": "error",
                            "error": "System prompt exceeds maximum allowed length (32768 characters).",
                        },
                    )
                    continue
                session = default_chat_manager.get_or_create_session(
                    session_id=data.get("session_id"),
                    workspace_dir=data.get("workspace_dir", ""),
                    model=data.get("model", ""),
                    provider=data.get("provider", ""),
                    profile=data.get("profile", ""),
                    system_prompt=data.get("system_prompt"),
                )
                async with session.lock:
                    carry = ""
                    async for chunk in stream_chat_turn(session, user_input=content):
                        masked_chunk, carry = mask_stream_chunk(chunk, carry)
                        await _send_ws_json_safe(websocket, masked_chunk)
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.warning("WebSocket session terminated: %s", type(exc).__name__)
    finally:
        heartbeat_task.cancel()
        _ACTIVE_WEBSOCKETS.pop(websocket, None)
        _WS_TASK_SUBS.pop(websocket, None)


# ---------------------------------------------------------------------------
# REST Endpoints: Creator Mode Plugin Vault & Vision Inspection
# ---------------------------------------------------------------------------


@app.get("/api/plugins")
async def list_plugins_endpoint(
    workspace_dir: str = Query(default="."),
) -> Dict[str, Any]:
    """List Creator Mode plugins across local/global vaults and the staging area."""
    ws = resolve_workspace(workspace_dir)
    vault = PluginVaultManager(Path(ws))
    local_plugins = [p.to_dict() for p in vault.load_vault_plugins(scope="local")]
    global_plugins = [p.to_dict() for p in vault.load_vault_plugins(scope="global")]
    staged_plugins = [p.to_dict() for p in vault.list_staged_plugins()]
    return mask_secrets_recursive(
        {
            "ok": True,
            "plugins": {
                "local": local_plugins,
                "global": global_plugins,
                "staging": staged_plugins,
            },
            "index_markdown": {
                "local": vault.get_index_markdown("local"),
                "global": vault.get_index_markdown("global"),
            },
        }
    )


@app.post("/api/plugins/resolve")
async def resolve_plugin_endpoint(body: PluginResolveRequest) -> Dict[str, Any]:
    """Promote a staged plugin to the local/global vault or discard it."""
    clean_name = sanitize_identifier(body.name)
    if not clean_name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid plugin name format.",
        )
    action = (body.action or "").strip().lower()
    if action not in ("local", "global", "discard"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid action — expected 'local', 'global' or 'discard'.",
        )
    ws = resolve_workspace(body.workspace_dir)
    res = PluginVaultManager(Path(ws)).resolve_staged_plugin(clean_name, action)
    if not res.get("ok"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=coerce_text(mask_secrets(str(res.get("error") or "Resolve failed."))),
        )
    return mask_secrets_recursive(res)


@app.post("/api/vision/inspect")
async def vision_inspect_endpoint(body: VisionInspectRequest) -> Dict[str, Any]:
    """Triage a visual defect screenshot through the vision pipeline."""
    try:
        from botex.vision import triage_visual_defect
    except ImportError as exc:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="Vision pipeline is not available in this build.",
        ) from exc
    import base64
    import binascii
    import inspect as _inspect

    try:
        image_bytes = base64.b64decode(body.image_base64 or "", validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="image_base64 is not valid base64 data.",
        ) from exc
    if not image_bytes or len(image_bytes) > 20 * 1024 * 1024:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Decoded image payload must be 1 byte to 20 MiB.",
        )
    ws = resolve_workspace(body.workspace_dir)
    res = triage_visual_defect(
        image_bytes=image_bytes,
        prompt_hint=body.prompt_hint,
        reference_hash=body.reference_hash,
        workspace_dir=Path(ws),
    )
    if _inspect.isawaitable(res):
        res = await res
    if isinstance(res, dict):
        clean_tid = sanitize_identifier(body.task_id) if body.task_id else ""
        if clean_tid:
            res.setdefault("task_id", clean_tid)
        return mask_secrets_recursive(res)
    return {"ok": True, "result": coerce_text(mask_secrets(str(res)))}


# ---------------------------------------------------------------------------
# Edge Bridge: Device Tokens & Outbound Compressed WSS Tunnel
# ---------------------------------------------------------------------------


def _edge_enroll_env_float(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) else default


_EDGE_ENROLL_TIMEOUT_S = _edge_enroll_env_float("BOTEX_EDGE_ENROLL_TIMEOUT_S", 43200.0)
_EDGE_ENROLL_RETRIEVAL_WINDOW_S = _edge_enroll_env_float(
    "BOTEX_EDGE_ENROLL_RETRIEVAL_WINDOW_S", 900.0
)
_EDGE_ENROLL_MAX_TIMEOUT_S = 72 * 3600.0
_EDGE_ENROLL_MAX_RETRIEVAL_WINDOW_S = 3600.0
_EDGE_ENROLL_MAX_TTL_S = 30 * 24 * 3600
_EDGE_ENROLL_MAX_PENDING_PER_PRINCIPAL = 5
_EDGE_ENROLL_SCOPE_KINDS: Dict[str, str] = {kind: kind for kind in _VALID_SCOPE_PREFIXES}


def _bounded_positive_float(value: Any, default: float, maximum: float) -> float:
    if isinstance(value, bool):
        return min(default, maximum)
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = default
    if not math.isfinite(number) or number <= 0:
        number = default
    return min(number, maximum)


def _edge_enroll_timeout_s() -> float:
    return _bounded_positive_float(_EDGE_ENROLL_TIMEOUT_S, 43200.0, _EDGE_ENROLL_MAX_TIMEOUT_S)


def _edge_enroll_retrieval_window_s() -> float:
    return _bounded_positive_float(
        _EDGE_ENROLL_RETRIEVAL_WINDOW_S, 900.0, _EDGE_ENROLL_MAX_RETRIEVAL_WINDOW_S
    )


# Enrollment mirrors the approval registry's in-memory semantics: after a restart the
# designed recovery is a fresh operator-approved request, never persistence of raw tokens.
_ENROLL_REQUESTS_LOCK = threading.RLock()
_ENROLL_REQUESTS: Dict[str, Dict[str, Any]] = {}
_EDGE_ENROLL_WORKER_TASKS: set[asyncio.Task[Any]] = set()
_EDGE_ENROLL_LOCAL_REQUESTER_KEY = hashlib.sha256(b"botex-edge-enroll-local-requester").hexdigest()


def _presented_bearer_credential(request: Request) -> str:
    auth_header = request.headers.get("authorization", "")
    if not auth_header.startswith("Bearer "):
        return ""
    return auth_header[7:].strip()


def _edge_enroll_requester_key(request: Request) -> str:
    credential = _presented_bearer_credential(request)
    if not credential:
        return _EDGE_ENROLL_LOCAL_REQUESTER_KEY
    return hashlib.sha256(credential.encode("utf-8")).hexdigest()


def _validate_enroll_request(body: EdgeEnrollRequest) -> Dict[str, Any]:
    clean_dev = sanitize_identifier(str(body.device_id or ""))
    clean_ws = sanitize_identifier(str(body.workspace_id or ""))
    if (
        not clean_dev
        or clean_dev != str(body.device_id or "").strip()
        or not clean_ws
        or clean_ws != str(body.workspace_id or "").strip()
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid device_id or workspace_id format.",
        )

    if body.scopes is None:
        effective_scopes = [f"task_pull:{clean_ws}", f"result_push:{clean_ws}"]
    else:
        if not body.scopes:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="At least one device token scope is required.",
            )
        effective_scopes = []
        for scope_entry in body.scopes:
            scope_text = str(scope_entry or "").strip()
            if ":" not in scope_text:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid device token scope format.",
                )
            raw_kind, raw_workspace = scope_text.split(":", 1)
            scope_kind = _EDGE_ENROLL_SCOPE_KINDS.get(raw_kind.strip())
            scope_workspace = raw_workspace.strip()
            if (
                scope_kind is None
                or not scope_workspace
                or "*" in scope_workspace
                or scope_workspace != clean_ws
            ):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Token scopes must be valid and bind strictly to workspace_id.",
                )
            canonical_scope = f"{scope_kind}:{clean_ws}"
            if _normalize_scope(scope_text) != canonical_scope:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid device token scope format.",
                )
            if canonical_scope not in effective_scopes:
                effective_scopes.append(canonical_scope)

    ttl_raw = body.ttl_s if body.ttl_s is not None else _EDGE_ENROLL_MAX_TTL_S
    if isinstance(ttl_raw, bool):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid ttl_s value.",
        )
    try:
        ttl_int = int(ttl_raw)
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid ttl_s value.",
        ) from exc
    ttl_val = min(max(ttl_int, 300), _EDGE_ENROLL_MAX_TTL_S)

    return {
        "device_id": clean_dev,
        "workspace_id": clean_ws,
        "scopes": effective_scopes,
        "ttl_s": ttl_val,
        "label": _mask_edge_enrollment_text(coerce_text(body.label or ""), 120),
        "reason": _mask_edge_enrollment_text(coerce_text(body.reason or ""), 500),
    }


def _spawn_edge_enroll_task(coro: Any) -> asyncio.Task[Any]:
    task = _spawn_bg_task(coro)
    _EDGE_ENROLL_WORKER_TASKS.add(task)
    task.add_done_callback(_EDGE_ENROLL_WORKER_TASKS.discard)
    return task


def _spawn_edge_enroll_worker(enrollment_id: str) -> asyncio.Task[Any]:
    return _spawn_edge_enroll_task(_run_edge_enroll_worker(enrollment_id))


async def _expire_edge_enroll_token_slot(enrollment_id: str, expires_at: float) -> None:
    await asyncio.sleep(max(0.0, expires_at - time.time()))
    with _ENROLL_REQUESTS_LOCK:
        rec = _ENROLL_REQUESTS.get(enrollment_id)
        slot = rec.get("_token_slot") if rec is not None else None
        if (
            rec is not None
            and isinstance(slot, dict)
            and float(slot.get("expires_at") or 0.0) <= time.time()
        ):
            rec["_token_slot"] = None


async def _cancel_edge_enroll_workers() -> None:
    tasks = [task for task in list(_EDGE_ENROLL_WORKER_TASKS) if not task.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def _wait_for_edge_enroll_action_id(task_id: str, timeout_s: float = 2.0) -> str:
    deadline = time.monotonic() + timeout_s
    while True:
        actions = default_approval_manager.get_actions_for_task(task_id)
        if actions:
            return str(actions[0].get("action_id") or "")
        if time.monotonic() >= deadline:
            return ""
        await asyncio.sleep(0.01)


def _mark_edge_enrollment_terminal(
    enrollment_id: str, terminal_status: str, error: str = ""
) -> None:
    with _ENROLL_REQUESTS_LOCK:
        rec = _ENROLL_REQUESTS.get(enrollment_id)
        if rec is None or rec.get("status") != "pending":
            return
        rec["status"] = terminal_status
        rec["resolved_at"] = time.time()
        if error:
            rec["error"] = error


async def _run_edge_enroll_worker(enrollment_id: str) -> None:
    task_id = f"enroll_{enrollment_id}"
    try:
        with _ENROLL_REQUESTS_LOCK:
            rec = _ENROLL_REQUESTS.get(enrollment_id)
            if rec is None:
                return
            device_id = str(rec["device_id"])
            workspace_id = str(rec["workspace_id"])
            scopes = list(rec["scopes"])
            ttl_s = int(rec["ttl_s"])
            label = str(rec["label"])
            reason = str(rec["reason"])
            requested_by = str(rec["requested_by"])

        params = {
            "device_id": device_id,
            "workspace_id": workspace_id,
            "label": label,
            "scopes": scopes,
            "ttl_s": ttl_s,
            "reason": reason,
        }
        preview = format_action_preview("edge_enroll", {**params, "requested_by": requested_by})
        try:
            approved = await default_approval_manager.request_approval(
                task_id=task_id,
                tool_name="edge_enroll",
                params=params,
                preview=preview,
                require_explicit=True,
                timeout=_edge_enroll_timeout_s(),
            )
        except TaskAbortedError:
            _mark_edge_enrollment_terminal(enrollment_id, "failed")
            return

        if not approved:
            action_id = ""
            with _ENROLL_REQUESTS_LOCK:
                current = _ENROLL_REQUESTS.get(enrollment_id)
                if current is not None:
                    action_id = str(current.get("action_id") or "")
            if not action_id:
                actions = default_approval_manager.get_actions_for_task(task_id)
                action_id = str(actions[0].get("action_id") or "") if actions else ""
            action = default_approval_manager.get_action(action_id) if action_id else None
            decision_reason = str((action or {}).get("decision_reason") or "").lower()
            terminal = "expired" if "timed out" in decision_reason else "rejected"
            _mark_edge_enrollment_terminal(enrollment_id, terminal)
            return

        try:
            raw_credential, _token_record = await asyncio.to_thread(
                lambda: _edge_token_store().issue_token(
                    device_id,
                    workspace_id,
                    scopes=scopes,
                    ttl_s=ttl_s,
                    label=label,
                )
            )
        except ValueError as exc:
            _mark_edge_enrollment_terminal(
                enrollment_id,
                "failed",
                error=_mask_edge_enrollment_text(coerce_text(str(exc)), 200),
            )
            return
        except Exception:
            logger.warning("edge enrollment token mint failed")
            _mark_edge_enrollment_terminal(enrollment_id, "failed", error="token mint failed")
            return

        expires_at = time.time() + _edge_enroll_retrieval_window_s()
        slot_installed = False
        with _ENROLL_REQUESTS_LOCK:
            current = _ENROLL_REQUESTS.get(enrollment_id)
            if current is not None and current.get("status") == "pending":
                # The minted credential is confined to this volatile one-time slot: it must
                # never enter logs, exceptions, vault/memory writes, broadcasts, or approvals.
                current["_token_slot"] = {"token": raw_credential, "expires_at": expires_at}
                current["status"] = "approved"
                current["resolved_at"] = time.time()
                slot_installed = True
        if slot_installed:
            _spawn_edge_enroll_task(_expire_edge_enroll_token_slot(enrollment_id, expires_at))
    except asyncio.CancelledError:
        _mark_edge_enrollment_terminal(enrollment_id, "failed")
        raise
    except Exception:
        logger.warning("edge enrollment worker failed")
        _mark_edge_enrollment_terminal(enrollment_id, "failed")


@app.post("/api/edge/enroll-requests", status_code=status.HTTP_201_CREATED)
async def create_edge_enroll_request(body: EdgeEnrollRequest, request: Request) -> Dict[str, Any]:
    """Create an operator-mediated enrollment request without blocking on the decision."""
    principal = str(request.scope.get("botex_principal") or "")
    if principal not in {"agent", "operator"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Bearer principal required.",
        )
    validated = _validate_enroll_request(body)
    requester_key = _edge_enroll_requester_key(request)
    origin = _request_origin(request)
    requested_by = _mask_edge_enrollment_text(origin if origin != "cloud_api" else principal, 96)
    enrollment_id = uuid.uuid4().hex[:12]
    now = time.time()

    with _ENROLL_REQUESTS_LOCK:
        existing_id = ""
        pending_count = 0
        for existing in _ENROLL_REQUESTS.values():
            if existing.get("status") != "pending":
                continue
            if (
                existing.get("device_id") == validated["device_id"]
                and existing.get("workspace_id") == validated["workspace_id"]
            ):
                existing_id = str(existing.get("enrollment_id") or "")
                break
            if existing.get("principal") == principal:
                pending_count += 1
        if existing_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": "duplicate_enrollment_request",
                    "enrollment_id": existing_id,
                },
            )
        if pending_count >= _EDGE_ENROLL_MAX_PENDING_PER_PRINCIPAL:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many pending Edge enrollment requests for this principal.",
            )
        _ENROLL_REQUESTS[enrollment_id] = {
            "enrollment_id": enrollment_id,
            "action_id": "",
            "device_id": validated["device_id"],
            "workspace_id": validated["workspace_id"],
            "scopes": list(validated["scopes"]),
            "ttl_s": validated["ttl_s"],
            "label": validated["label"],
            "reason": validated["reason"],
            "requester_key": requester_key,
            "principal": principal,
            "requested_by": requested_by,
            "status": "pending",
            "created_at": now,
            "resolved_at": None,
            "error": "",
            "_token_slot": None,
        }

    task_id = f"enroll_{enrollment_id}"
    worker = _spawn_edge_enroll_worker(enrollment_id)
    action_id = await _wait_for_edge_enroll_action_id(task_id)
    if not action_id:
        worker.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await worker
        _mark_edge_enrollment_terminal(enrollment_id, "failed")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to register Edge enrollment approval.",
        )
    with _ENROLL_REQUESTS_LOCK:
        current = _ENROLL_REQUESTS.get(enrollment_id)
        if current is not None:
            current["action_id"] = action_id
            current["_worker_task"] = worker
    return {
        "ok": True,
        "enrollment_id": enrollment_id,
        "action_id": action_id,
        "status": "pending",
    }


@app.get("/api/edge/enroll-requests/{enrollment_id}")
async def get_edge_enroll_request(enrollment_id: str, request: Request) -> Dict[str, Any]:
    """Read enrollment status; the requester alone can retrieve the one-time token slot."""
    clean_id = sanitize_identifier(enrollment_id)
    if not clean_id or clean_id != str(enrollment_id or "").strip():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Enrollment not found.")
    principal = str(request.scope.get("botex_principal") or "")
    if principal not in {"agent", "operator"}:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Enrollment not found.")

    credential = _presented_bearer_credential(request)
    requester_key = _edge_enroll_requester_key(request)
    operator_bearer = principal == "operator" and bool(credential)
    now = time.time()
    token_value = ""
    token_available = False

    with _ENROLL_REQUESTS_LOCK:
        rec = _ENROLL_REQUESTS.get(clean_id)
        if rec is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Enrollment not found."
            )
        key_match = hmac.compare_digest(str(rec.get("requester_key") or ""), requester_key)
        if not key_match and not operator_bearer:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Enrollment not found."
            )

        slot = rec.get("_token_slot")
        if isinstance(slot, dict):
            expires_at = float(slot.get("expires_at") or 0.0)
            if now >= expires_at:
                rec["_token_slot"] = None
            elif rec.get("status") == "approved":
                token_available = True
                if key_match and not operator_bearer:
                    token_value = str(slot.get("token") or "")
                    rec["_token_slot"] = None

        response = {
            "ok": True,
            "enrollment_id": str(rec.get("enrollment_id") or clean_id),
            "status": str(rec.get("status") or ""),
            "device_id": str(rec.get("device_id") or ""),
            "workspace_id": str(rec.get("workspace_id") or ""),
            "scopes": list(rec.get("scopes") or []),
            "ttl_s": int(rec.get("ttl_s") or 0),
            "created_at": rec.get("created_at"),
            "resolved_at": rec.get("resolved_at"),
            "token_available": token_available,
        }
        if rec.get("error"):
            response["error"] = str(rec["error"])
    if token_value:
        response["token"] = token_value
    return response


@app.post("/api/edge/tokens", status_code=status.HTTP_201_CREATED)
async def issue_edge_token(body: EdgeTokenIssueRequest, request: Request) -> Dict[str, Any]:
    """Issue a scoped per-device bearer token; only the SHA-256 hash is persisted."""
    _require_operator_api_principal(request)
    store = _edge_token_store()
    try:
        ttl_val = body.ttl_s if body.ttl_s is not None else 30 * 24 * 3600
        raw_credential, rec = store.issue_token(
            body.device_id,
            body.workspace_id,
            scopes=body.scopes,
            ttl_s=ttl_val,
            label=body.label,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=coerce_text(mask_secrets(str(exc))),
        ) from exc
    return {
        "ok": True,
        "token": raw_credential,
        "record": rec.to_public_dict(),
    }


@app.post("/api/edge/tokens/upgrade")
async def upgrade_edge_token(body: EdgeTokenUpgradeRequest, request: Request) -> Dict[str, Any]:
    """Atomically issue an upgraded token (incl. ``delegate_local:<ws>``) and revoke prior JTIs."""
    _require_operator_api_principal(request)
    clean_dev = sanitize_identifier(body.device_id)
    clean_ws = sanitize_identifier(body.workspace_id)
    if (
        not clean_dev
        or clean_dev != str(body.device_id or "").strip()
        or not clean_ws
        or clean_ws != str(body.workspace_id or "").strip()
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid device_id or workspace_id format.",
        )

    clean_replace_jti: Optional[str] = None
    if body.replace_jti is not None and str(body.replace_jti) != "":
        cand_jti = sanitize_identifier(body.replace_jti)
        if not cand_jti or cand_jti != str(body.replace_jti).strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid replace_jti format.",
            )
        clean_replace_jti = cand_jti

    default_scopes = [
        f"task_pull:{clean_ws}",
        f"result_push:{clean_ws}",
        f"delegate_local:{clean_ws}",
    ]
    effective_scopes = default_scopes if body.scopes is None else list(body.scopes)
    for scope_entry in effective_scopes:
        scope_text = str(scope_entry or "").strip()
        if ":" not in scope_text or scope_text.split(":", 1)[1].strip() != clean_ws:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Token scopes must bind strictly to the requested workspace_id.",
            )

    store = _edge_token_store()
    ttl_val = body.ttl_s if body.ttl_s is not None else 30 * 24 * 3600

    def _upgrade_token_sync() -> tuple[
        Optional[str], Optional[Any], List[str], Optional[tuple[int, str]]
    ]:
        with store._lock:
            all_tokens = store.list_tokens(include_revoked=True)
            by_jti = {str(t.get("jti") or ""): t for t in all_tokens if isinstance(t, dict)}
            if clean_replace_jti is not None:
                existing = by_jti.get(clean_replace_jti)
                if existing is not None and (
                    existing.get("device_id") != clean_dev
                    or existing.get("workspace_id") != clean_ws
                ):
                    return (
                        None,
                        None,
                        [],
                        (
                            status.HTTP_403_FORBIDDEN,
                            "replace_jti belongs to a different device_id or workspace_id.",
                        ),
                    )
            jtis_to_revoke: List[str] = []
            if clean_replace_jti is not None:
                jtis_to_revoke.append(clean_replace_jti)
            for tok in all_tokens:
                if not isinstance(tok, dict) or tok.get("revoked"):
                    continue
                t_jti = sanitize_identifier(str(tok.get("jti") or ""))
                if (
                    t_jti
                    and tok.get("device_id") == clean_dev
                    and tok.get("workspace_id") == clean_ws
                    and t_jti not in jtis_to_revoke
                ):
                    jtis_to_revoke.append(t_jti)
            try:
                raw_cred, token_rec = store.issue_token(
                    clean_dev,
                    clean_ws,
                    scopes=effective_scopes,
                    ttl_s=ttl_val,
                    label=body.label,
                )
            except ValueError as exc:
                return (
                    None,
                    None,
                    [],
                    (status.HTTP_400_BAD_REQUEST, coerce_text(mask_secrets(str(exc)))),
                )

            revoked: List[str] = []
            for old_jti in jtis_to_revoke:
                if old_jti != token_rec.jti:
                    store.revoke_token(old_jti)
                    revoked.append(old_jti)
            return raw_cred, token_rec, revoked, None

    raw_credential, rec, revoked_jtis, err_info = await asyncio.to_thread(_upgrade_token_sync)
    if err_info is not None:
        raise HTTPException(status_code=err_info[0], detail=err_info[1])

    disconnected = 0
    for old_jti in revoked_jtis:
        disconnected += await _close_sessions_for_jti(old_jti)

    return {
        "ok": True,
        "token": raw_credential,
        "record": rec.to_public_dict(),
        "revoked_jtis": revoked_jtis,
        "disconnected_sessions": disconnected,
    }


@app.get("/api/edge/tokens")
async def list_edge_tokens(
    request: Request, include_revoked: bool = Query(default=True)
) -> Dict[str, Any]:
    """List per-device tokens without exposing hashes or secrets."""
    _require_operator_api_principal(request)
    store = _edge_token_store()
    return {"ok": True, "tokens": store.list_tokens(include_revoked=include_revoked)}


@app.delete("/api/edge/tokens/{jti}")
async def revoke_edge_token(jti: str, request: Request) -> Dict[str, Any]:
    """Revoke a device token by JTI and disconnect matching active WSS edge sessions."""
    _require_operator_api_principal(request)
    clean_jti = sanitize_identifier(jti)
    if not clean_jti:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid token jti format.",
        )
    store = _edge_token_store()
    existed = store.revoke_token(clean_jti)
    disconnected = await _close_sessions_for_jti(clean_jti)
    return {
        "ok": True,
        "jti": clean_jti,
        "revoked": True,
        "existed": existed,
        "disconnected_sessions": disconnected,
    }


@app.get("/api/edge/devices")
async def list_edge_devices() -> Dict[str, Any]:
    """Return active edge devices and any interrupted checkpoints detected at startup."""
    return {
        "ok": True,
        "devices": [sess.to_public_dict() for sess in _EDGE_SESSIONS.values()],
        "interrupted_tasks": list(_INTERRUPTED_INFLIGHT_TASKS),
    }


def _resolve_target_edge_session(device_id: str, workspace_id: str) -> Optional[_EdgeSession]:
    dev = coerce_text(mask_secrets(str(device_id or ""))).strip()
    ws = coerce_text(mask_secrets(str(workspace_id or ""))).strip()
    if dev and ws:
        return _EDGE_SESSIONS.get(f"{dev}:{ws}")
    if ws:
        return _resolve_edge_session(ws)
    if dev:
        matches = [s for s in _EDGE_SESSIONS.values() if s.device_id == dev]
        matches.sort(key=lambda s: s.last_seen_at, reverse=True)
        return matches[0] if matches else None
    return None


async def _run_edge_delegate_worker(
    task_id: str,
    sess: _EdgeSession,
    skill_name: str,
    expected_sha: str,
    params: Dict[str, Any],
    needs_approval: bool,
    human_task: str,
) -> None:
    entry = _TASKS[task_id]
    em = get_emitter(task_id)
    pump = asyncio.create_task(_task_event_pump(task_id, em))
    try:
        if needs_approval:
            entry["status"] = "RUNNING"
            em.emit(
                EventKind.TASK_STATE,
                state="WAITING",
                waiting_for="approval",
                skill=skill_name,
                device_id=sess.device_id,
            )
            masked_params = mask_secrets_recursive(params)
            preview = (
                f"Remote Skill: {skill_name}\n"
                f"Device: {sess.device_id} ({sess.workspace_id})\n"
                f"Digest: {expected_sha[:16]}...\n"
                f"Params: {json.dumps(masked_params, ensure_ascii=False)}"
            )
            if human_task:
                preview = f"{coerce_text(mask_secrets(human_task))}\n\n{preview}"
            sess._approval_task_ids.add(task_id)
            try:
                approved = await default_approval_manager.request_approval(
                    task_id=task_id,
                    tool_name=f"edge_delegate:{skill_name}",
                    params={
                        "device_id": sess.device_id,
                        "workspace_id": sess.workspace_id,
                        "skill": skill_name,
                        "sha256": expected_sha,
                        "params": masked_params,
                    },
                    preview=preview,
                    require_explicit=True,
                    timeout=300.0,
                )
            finally:
                sess._approval_task_ids.discard(task_id)
            if not approved:
                entry["status"] = "FAILED"
                entry["result"] = "Remote skill delegation rejected or timed out."
                entry["result_data"] = {
                    "ok": False,
                    "status": "REJECTED",
                    "error": entry["result"],
                }
                return

        if not sess.is_live() or _edge_token_store().is_revoked(sess.token_record.jti):
            entry["status"] = "FAILED"
            entry["result"] = "Edge device disconnected or liveness lease expired."
            entry["result_data"] = {"ok": False, "status": "FAILED", "error": entry["result"]}
            return

        entry["status"] = "RUNNING"
        em.emit(
            EventKind.TASK_STATE,
            state="RUNNING",
            executor="edge_delegate",
            skill=skill_name,
            device_id=sess.device_id,
        )
        res = await sess.dispatch_delegation(
            skill=skill_name,
            sha256=expected_sha,
            params=params,
            task_id=task_id,
        )
        masked_res = (
            mask_secrets_recursive(res)
            if isinstance(res, dict)
            else {"ok": False, "error": "Invalid response from edge device."}
        )
        entry["result_data"] = masked_res
        if masked_res.get("ok"):
            entry["status"] = "DONE"
            entry["result"] = coerce_text(
                mask_secrets(
                    str(
                        masked_res.get("summary")
                        or masked_res.get("output")
                        or masked_res.get("content")
                        or "Remote skill completed."
                    )
                )
            )
        else:
            entry["status"] = "FAILED"
            entry["result"] = coerce_text(
                mask_secrets(str(masked_res.get("error") or "Remote skill failed."))
            )
    except TaskAbortedError:
        entry["status"] = "CANCELLED"
        entry["result"] = "Remote delegation aborted by operator."
        entry["result_data"] = {"ok": False, "status": "CANCELLED", "error": entry["result"]}
    except asyncio.CancelledError:
        entry["status"] = "CANCELLED"
        entry["result"] = "Remote delegation cancelled."
        entry["result_data"] = {"ok": False, "status": "CANCELLED", "error": entry["result"]}
        raise
    except Exception as exc:
        masked_err = coerce_text(mask_secrets(str(exc)))
        entry["status"] = "FAILED"
        entry["result"] = f"Remote delegation failed: {masked_err}"
        entry["result_data"] = {"ok": False, "status": "FAILED", "error": masked_err}
    finally:
        entry["finished_at"] = time.time()
        em.emit(EventKind.TASK_STATE, state=entry.get("status") or "DONE")
        await asyncio.to_thread(_save_task_persistent, task_id, entry, "")
        await asyncio.sleep(0.05)
        pump.cancel()


@app.post("/api/edge/delegate", status_code=status.HTTP_202_ACCEPTED)
async def delegate_to_edge_device(body: EdgeDelegateRequest) -> Dict[str, Any]:
    """Queue a digest-pinned, scope-checked skill delegation to a live edge device."""
    botex_server._cleanup_tasks()
    max_queued = int(botex_server.load_config().get("engine", {}).get("max_queued_tasks", 32))
    active_count = sum(entry.get("status") in {"QUEUED", "RUNNING"} for entry in _TASKS.values())
    if active_count >= max_queued:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Task queue limit reached ({max_queued}).",
        )

    clean_skill = sanitize_identifier(body.skill)
    if not clean_skill:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid skill identifier.",
        )
    safe_params = _validate_delegate_params_safe(body.params)

    sess = _resolve_target_edge_session(body.device_id, body.workspace_id)
    if sess is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Target edge device session not connected.",
        )
    if not sess.is_live() or _edge_token_store().is_revoked(sess.token_record.jti):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Target edge device liveness lease expired or disconnected.",
        )
    if not sess.token_record.has_scope(f"delegate_local:{sess.workspace_id}"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Device token lacks 'delegate_local:{sess.workspace_id}' scope.",
        )

    del_caps = sess.capabilities.get("delegation")
    if not isinstance(del_caps, dict) or not del_caps.get("enabled"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Remote skill delegation is disabled on target device (opt-in required).",
        )

    skill_meta: Optional[Dict[str, Any]] = None
    for candidate in del_caps.get("skills") or []:
        if isinstance(candidate, dict) and candidate.get("name") == clean_skill:
            skill_meta = candidate
            break
    if skill_meta is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Skill '{clean_skill}' is not in target device's digest allowlist.",
        )

    policy_sha = str(skill_meta.get("sha256") or "").strip().lower()
    if not _SHA256_HEX_RE.match(policy_sha):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Skill '{clean_skill}' lacks a valid SHA-256 digest pin.",
        )
    req_sha = str(body.sha256 or "").strip().lower()
    # Malformed (incl. non-ASCII) digests must fail as mismatches, not crash
    # compare_digest with TypeError -> 500.
    if req_sha and (
        not _SHA256_HEX_RE.fullmatch(req_sha) or not hmac.compare_digest(req_sha, policy_sha)
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Skill SHA-256 digest does not match target device allowlist.",
        )

    # Fail-closed default: require operator approval unless explicitly marked read_only=True
    is_read_only = bool(skill_meta.get("read_only") is True)
    needs_approval = (not is_read_only) or (body.require_approval is True)

    task_id = uuid.uuid4().hex[:12]
    prompt_label = coerce_text(
        mask_secrets(body.task.strip() or f"Delegate '{clean_skill}' to {sess.device_id}")
    )
    entry: Dict[str, Any] = {
        "task_id": task_id,
        "task": prompt_label,
        "executor": "edge_delegate",
        "device_id": sess.device_id,
        "workspace_id": sess.workspace_id,
        "skill": clean_skill,
        "sha256": policy_sha,
        "request": mask_secrets_recursive(body.model_dump(exclude_none=True)),
        "status": "QUEUED",
        "created_at": time.time(),
        "finished_at": None,
        "result": None,
        "result_data": None,
        "async_task": None,
    }
    _TASKS[task_id] = entry
    await asyncio.to_thread(_save_task_persistent, task_id, entry, "")
    worker = asyncio.create_task(
        _run_edge_delegate_worker(
            task_id=task_id,
            sess=sess,
            skill_name=clean_skill,
            expected_sha=policy_sha,
            params=safe_params,
            needs_approval=needs_approval,
            human_task=body.task.strip(),
        )
    )
    entry["async_task"] = worker
    return {
        "ok": True,
        "task_id": task_id,
        "status": "QUEUED",
        "device_id": sess.device_id,
        "workspace_id": sess.workspace_id,
        "skill": clean_skill,
        "sha256": policy_sha,
        "approval_required": needs_approval,
    }


_EDGE_REGISTER_ACTION = "register_work_order"
_EDGE_ORDER_GOAL_MAX_CHARS = 8000
_EDGE_ORDER_POLICY_MAX_CHARS = 4096
_EDGE_ORDER_VERIFY_MAX_CHARS = 512
_EDGE_ORDER_SCOPE_MAX_ITEMS = 16
_EDGE_ORDER_SCOPE_ITEM_MAX_CHARS = 64
_EDGE_ORDER_BOT_SLUG_MAX_CHARS = 96
_EDGE_ORDER_BASE_REF_MAX_CHARS = 128
# Mirrors ``RESTRICTIVENESS_RANK`` in ``botex/edge/adapters.py``. Kept as a literal
# so the gateway never imports edge code; drift fails closed (rejection), never open.
_EDGE_ORDER_MODES: Dict[str, str] = {
    mode: mode for mode in ("readonly", "plan", "edit", "fs_write", "destructive", "full", "yolo")
}
_EDGE_ORDER_HARNESSES: Dict[str, str] = {h: h for h in ("botex", "zcode", "devin")}


def _sanitize_edge_git_ref(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    clean = raw.strip()
    forbidden = (":", "..", "~", "^", "@{", "\\")
    if (
        not clean
        or len(clean) > _EDGE_ORDER_BASE_REF_MAX_CHARS
        or clean.startswith("-")
        or any(ch.isspace() or ord(ch) < 32 for ch in clean)
        or any(token in clean for token in forbidden)
    ):
        return ""
    return clean


def _edge_session_workspace_ids(session: _EdgeSession) -> set[str]:
    ids: set[str] = set()
    own = str(getattr(session, "workspace_id", "") or "").strip()
    if own:
        ids.add(own)
    for attr in ("registered_workspaces", "workspace_ids"):
        raw = getattr(session, attr, None)
        if not isinstance(raw, (set, frozenset, list, tuple)):
            continue
        for item in raw:
            clean = str(item or "").strip()
            if clean:
                ids.add(clean)
    return ids


async def _send_edge_assistant_chat_error(
    session: _EdgeSession,
    request_id: str,
    error: str,
    detail: str,
) -> None:
    await session.send_frame(
        {
            "type": "assistant_chat_error",
            "request_id": request_id,
            "error": error,
            "detail": detail,
        }
    )


async def _handle_edge_assistant_chat_frame(
    session: _EdgeSession,
    frame: Dict[str, Any],
    *,
    stream_fn: Optional[Any] = None,
) -> Optional[asyncio.Task]:
    request_id = coerce_text(mask_secrets(str(frame.get("request_id") or ""))).strip()[:128]
    workspace_id = sanitize_identifier(str(frame.get("workspace_id") or ""))
    scope = coerce_text(mask_secrets(str(frame.get("scope") or ""))).strip()[:192]
    raw_text = frame.get("text")
    text = raw_text if isinstance(raw_text, str) else ""
    session_id = sanitize_identifier(str(frame.get("session_id") or ""))
    locale = coerce_text(mask_secrets(str(frame.get("locale") or ""))).strip()[:32]

    if not request_id:
        await _send_edge_assistant_chat_error(
            session, "", "invalid_scope", "request_id is required"
        )
        return None
    expected_scope = f"assistant:{workspace_id}"
    if (
        not workspace_id
        or scope != expected_scope
        or workspace_id not in _edge_session_workspace_ids(session)
    ):
        await _send_edge_assistant_chat_error(
            session,
            request_id,
            "invalid_scope",
            "scope must match assistant:<workspace_id> for a registered edge workspace",
        )
        return None
    if not text.strip():
        await _send_edge_assistant_chat_error(
            session, request_id, "empty_text", "text must be a non-empty string"
        )
        return None

    stream_impl = stream_fn if stream_fn is not None else stream_voice_chat_turn
    edge_device_id = sanitize_identifier(str(getattr(session, "device_id", "") or "")) or "edge"
    edge_ws_ref = f"edge://{edge_device_id}/{workspace_id}"
    edge_exec = getattr(session, "executor", None)
    stream_kwargs: Dict[str, Any] = {
        "user_input": text,
        "session_id": session_id or None,
        "workspace_id": workspace_id,
        "locale": locale,
        "persist_session": False,
    }
    try:
        import inspect

        sig = inspect.signature(stream_impl)
        params = sig.parameters
        accepts_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if accepts_varkw or "workspace_dir" in params:
            stream_kwargs["workspace_dir"] = edge_ws_ref
        if accepts_varkw or "edge_executor" in params:
            stream_kwargs["edge_executor"] = edge_exec
    except (TypeError, ValueError):
        pass

    async def _run_assistant_chat() -> None:
        partial_reply = ""
        terminal_sent = False
        try:
            async for event in stream_impl(**stream_kwargs):
                if not isinstance(event, dict):
                    continue
                event_type = event.get("type")
                if event_type == "content_chunk":
                    delta = mask_secrets(str(event.get("delta") or ""))
                    accumulated = mask_secrets(str(event.get("accumulated") or partial_reply))
                    if accumulated:
                        partial_reply = accumulated
                    if delta:
                        await session.send_frame(
                            {
                                "type": "assistant_chat_delta",
                                "request_id": request_id,
                                "delta": delta,
                            }
                        )
                elif event_type == "error":
                    detail = mask_secrets(str(event.get("error") or "voice chat failed"))[:240]
                    await _send_edge_assistant_chat_error(
                        session, request_id, "voice_chat_failed", detail
                    )
                    terminal_sent = True
                    return
                elif event_type in ("voice_done", "done"):
                    raw_reply = event.get("reply")
                    if raw_reply is None:
                        raw_reply = event.get("content") or partial_reply
                    reply_text = mask_secrets(str(raw_reply or ""))[:4000]
                    try:
                        cost_usd = float(event.get("cost_usd") or 0.0)
                    except (TypeError, ValueError):
                        cost_usd = 0.0
                    done_sid = sanitize_identifier(str(event.get("session_id") or "")) or session_id
                    done_frame: Dict[str, Any] = {
                        "type": "assistant_chat_done",
                        "request_id": request_id,
                        "session_id": done_sid,
                        "reply": reply_text,
                        "degraded": bool(event.get("degraded", False)),
                        "cost_usd": cost_usd,
                        "model": str(event.get("model") or "")[:160],
                        "provider": str(event.get("provider") or "")[:80],
                        "ephemeral": bool(event.get("ephemeral", True)),
                    }
                    raw_card = event.get("action_card")
                    if isinstance(raw_card, dict) and str(raw_card.get("goal") or "").strip():
                        raw_harness = sanitize_identifier(
                            str(raw_card.get("target_harness") or "botex")
                        ).lower()
                        done_frame["action_card"] = {
                            "goal": mask_secrets(str(raw_card.get("goal") or ""))[:400],
                            "mode": "edit"
                            if str(raw_card.get("mode") or "").lower() == "edit"
                            else "readonly",
                            "target_harness": raw_harness
                            if raw_harness in {"botex", "devin", "zcode", "claude", "codex"}
                            else "botex",
                            "repo_hint": mask_secrets(str(raw_card.get("repo_hint") or ""))[:80],
                            "workspace_id": sanitize_identifier(
                                str(raw_card.get("workspace_id") or workspace_id)
                            )
                            or workspace_id,
                            "cost_hint": mask_secrets(str(raw_card.get("cost_hint") or ""))[:40],
                            "hold": True,
                        }
                    await session.send_frame(done_frame)
                    terminal_sent = True
                    return
            if not terminal_sent:
                await _send_edge_assistant_chat_error(
                    session,
                    request_id,
                    "voice_chat_failed",
                    "voice chat stream ended without a terminal event",
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("edge assistant chat task failed", exc_info=True)
            detail = mask_secrets(str(exc))[:240] or "voice chat execution failed"
            try:
                await _send_edge_assistant_chat_error(
                    session, request_id, "voice_chat_failed", detail
                )
            except Exception:
                logger.debug("edge assistant chat error delivery failed", exc_info=True)

    task = asyncio.create_task(_run_assistant_chat())
    try:
        tasks = getattr(session, "assistant_chat_tasks", None)
        if not isinstance(tasks, set):
            tasks = set()
            session.assistant_chat_tasks = tasks
        tasks.add(task)
        task.add_done_callback(tasks.discard)
    except Exception:
        pass
    return task


async def _register_edge_work_order(session: _EdgeSession, frame: Dict[str, Any]) -> Dict[str, Any]:
    """Register a loopback-originated WorkOrder on behalf of an authenticated edge session.

    The order is owned by the session's ``(device_id, workspace_id)`` and enters the
    FSM at ``QUEUED``; only the existing REST/night-pulse paths move it forward.
    ``NEEDS_HUMAN`` is a supervisor-level WorkOrder status and stays separate from
    live in-task HITL (``/api/approvals``, ``botex/core/approval.py``).

    Replies use the typed-control ``control_ack``/``control_nack`` envelope; on
    rejection ``error`` carries the code and ``reason`` mirrors it for runners
    that follow the ``control_nack`` convention.
    """
    req_id = coerce_text(str(frame.get("request_id") or ""))[:128]
    raw_order_id = frame.get("order_id")
    clean_order = sanitize_identifier(raw_order_id) if isinstance(raw_order_id, str) else ""

    def _reply(ok: bool, error: str = "", **extra: Any) -> Dict[str, Any]:
        reply: Dict[str, Any] = {
            "type": "control_ack" if ok else "control_nack",
            "request_id": req_id,
            "action": _EDGE_REGISTER_ACTION,
            "order_id": clean_order,
            "ok": ok,
        }
        if not ok:
            reply["error"] = error
            reply["reason"] = error
        reply.update(extra)
        return reply

    try:
        if not clean_order:
            return _reply(False, "invalid_order_id")
        if not session.token_record.has_scope(f"work_order_create:{session.workspace_id}"):
            return _reply(False, "insufficient_scope")
        raw_ws = frame.get("workspace_id")
        if not isinstance(raw_ws, str) or not raw_ws.strip():
            return _reply(False, "invalid_workspace_id")
        if raw_ws.strip() != session.workspace_id:
            return _reply(False, "workspace_mismatch")

        raw_goal = frame.get("goal")
        if (
            not isinstance(raw_goal, str)
            or not raw_goal.strip()
            or len(raw_goal) > _EDGE_ORDER_GOAL_MAX_CHARS
        ):
            return _reply(False, "invalid_goal")
        goal = coerce_text(mask_secrets(raw_goal)).strip()

        raw_mode = frame.get("mode_request")
        mode = (
            _EDGE_ORDER_MODES.get(raw_mode.strip().lower(), "") if isinstance(raw_mode, str) else ""
        )
        if not mode:
            return _reply(False, "invalid_mode_request")

        raw_harness = frame.get("target_harness")
        if raw_harness is None or raw_harness == "":
            target_harness = ""
        else:
            target_harness = (
                _sanitize_harness_spec(raw_harness) if isinstance(raw_harness, str) else ""
            )
            if not target_harness:
                return _reply(False, "invalid_target_harness")

        handoff_policy: Optional[Dict[str, Any]] = None
        raw_policy = frame.get("handoff_policy")
        if raw_policy is not None:
            if not isinstance(raw_policy, dict):
                return _reply(False, "invalid_handoff_policy")
            if (
                str(raw_policy.get("signed_by") or "").strip()
                or bool(raw_policy.get("allow_paid", False))
                or bool(raw_policy.get("paid_allowlist"))
            ):
                return _reply(False, "invalid_handoff_policy")
            try:
                parsed_policy = work_orders.HandoffPolicy.from_dict(raw_policy).to_dict()
            except (TypeError, ValueError, AttributeError):
                return _reply(False, "invalid_handoff_policy")
            normalized_harnesses: List[str] = []
            for h_name in parsed_policy.get("allowed_harnesses") or []:
                mapped_h = _EDGE_ORDER_HARNESSES.get(str(h_name or "").strip().lower(), "")
                if not mapped_h:
                    return _reply(False, "invalid_handoff_policy")
                if mapped_h not in normalized_harnesses:
                    normalized_harnesses.append(mapped_h)
            parsed_policy["allowed_harnesses"] = normalized_harnesses
            parsed_policy["signed_by"] = ""
            parsed_policy["allow_paid"] = False
            parsed_policy["paid_allowlist"] = []
            handoff_policy = parsed_policy
            policy_chars = len(json.dumps(handoff_policy))
            if policy_chars > _EDGE_ORDER_POLICY_MAX_CHARS:
                return _reply(False, "invalid_handoff_policy")

        verify_text: Optional[str] = None
        if "verify" in frame:
            raw_verify = frame.get("verify")
            if (
                not isinstance(raw_verify, str)
                or not raw_verify.strip()
                or len(raw_verify) > _EDGE_ORDER_VERIFY_MAX_CHARS
            ):
                return _reply(False, "invalid_verify")
            verify_text = coerce_text(mask_secrets(raw_verify)).strip()
            if not verify_text or len(verify_text) > _EDGE_ORDER_VERIFY_MAX_CHARS:
                return _reply(False, "invalid_verify")

        scope_values: Optional[List[str]] = None
        if "scope" in frame:
            raw_scope = frame.get("scope")
            if not isinstance(raw_scope, list) or len(raw_scope) > _EDGE_ORDER_SCOPE_MAX_ITEMS:
                return _reply(False, "invalid_scope")
            scope_values = []
            for item in raw_scope:
                text = item.strip() if isinstance(item, str) else ""
                clean_scope_item = sanitize_identifier(text)
                if (
                    not text
                    or len(text) > _EDGE_ORDER_SCOPE_ITEM_MAX_CHARS
                    or not clean_scope_item
                    or clean_scope_item != text
                ):
                    return _reply(False, "invalid_scope")
                scope_values.append(clean_scope_item)

        bot_slug_value: Optional[str] = None
        if "bot_slug" in frame:
            raw_bot_slug = frame.get("bot_slug")
            text = raw_bot_slug.strip() if isinstance(raw_bot_slug, str) else ""
            clean_bot_slug = sanitize_identifier(text)
            if (
                not text
                or len(text) > _EDGE_ORDER_BOT_SLUG_MAX_CHARS
                or not clean_bot_slug
                or clean_bot_slug != text
            ):
                return _reply(False, "invalid_bot_slug")
            bot_slug_value = clean_bot_slug

        base_ref_value: Optional[str] = None
        if "base_ref" in frame:
            base_ref_value = _sanitize_edge_git_ref(frame.get("base_ref"))
            if not base_ref_value:
                return _reply(False, "invalid_base_ref")

        order_payload: Dict[str, Any] = {
            "order_id": clean_order,
            "status": work_orders.WorkOrderStatus.QUEUED,
            "origin": "edge_loopback",
            "goal": goal,
            "mode_request": mode,
            "workspace_id": session.workspace_id,
            "host_id": session.device_id,
            "assigned_host": session.device_id,
        }
        if target_harness:
            order_payload["target_harness"] = target_harness
        if handoff_policy is not None:
            order_payload["handoff_policy"] = handoff_policy
        if verify_text is not None:
            order_payload["verify"] = verify_text
        if scope_values is not None:
            order_payload["scope"] = scope_values
        if bot_slug_value is not None:
            order_payload["bot_slug"] = bot_slug_value
        if base_ref_value is not None:
            order_payload["base_ref"] = base_ref_value
        try:
            res = await asyncio.to_thread(create_work_order, order_payload)
        except Exception:
            logger.warning("register_work_order failed order=%s", clean_order, exc_info=True)
            return _reply(False, "registration_failed")
        if not res.get("ok"):
            error = "order_exists" if res.get("error") == "ORDER_EXISTS" else "registration_failed"
            logger.warning("register_work_order rejected order=%s error=%s", clean_order, error)
            return _reply(False, error)
    except Exception:
        # A registration bug must never take the long-lived edge session down.
        logger.warning("register_work_order crashed order=%s", clean_order, exc_info=True)
        return _reply(False, "registration_failed")

    _broadcast_swarm_event(
        "work_order_update",
        {
            "order_id": res.get("order_id"),
            "status": res.get("status"),
            "epoch": res.get("epoch"),
            "order": res,
        },
    )
    return _reply(True, status=res.get("status"), epoch=res.get("epoch"))


@app.websocket("/api/edge/ws")
async def edge_bridge_websocket(websocket: WebSocket) -> None:
    """Bidirectional compressed WSS channel connecting outbound ``botex edge`` runners."""
    allowed, _ = _GATEWAY_RATE_LIMITER.check_allow(_extract_client_ip_from_scope(websocket.scope))
    if not allowed:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Rate limit exceeded")
        return

    ws_origin = websocket.headers.get("origin", "")
    if ws_origin.strip() and not _is_allowed_origin(ws_origin, websocket.headers.get("host", "")):
        await websocket.close(
            code=status.WS_1008_POLICY_VIOLATION,
            reason="Forbidden: cross-origin request",
        )
        return

    await websocket.accept()
    store = _edge_token_store()

    # Extract Bearer token from the Authorization header or the initial auth frame.
    # (No query-string fallback: tokens in URLs leak into proxy access logs.)
    auth_header = websocket.headers.get("authorization", "")
    raw_cred = ""
    if auth_header.startswith("Bearer "):
        raw_cred = auth_header[7:].strip()
    if not raw_cred:
        try:
            first_msg = await asyncio.wait_for(websocket.receive_json(), timeout=5.0)
            if isinstance(first_msg, dict) and first_msg.get("type") == "auth":
                raw_cred = str(first_msg.get("token") or "").strip()
        except Exception:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Unauthorized")
            return

    rec = store.verify_token(raw_cred)
    if rec is None:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Unauthorized")
        return

    # Require explicit handshake declaring device_id, workspace_id, and capability ceilings.
    try:
        hello = await asyncio.wait_for(websocket.receive_json(), timeout=10.0)
    except Exception:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Handshake timeout")
        return
    if not isinstance(hello, dict) or hello.get("type") != "hello":
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Expected hello frame")
        return

    hello_dev = coerce_text(mask_secrets(str(hello.get("device_id") or ""))).strip()[:96]
    hello_ws = coerce_text(mask_secrets(str(hello.get("workspace_id") or ""))).strip()[:160]
    if not hello_dev or not hello_ws:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Missing identity")
        return
    if rec.device_id != "*" and hello_dev != rec.device_id:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Device mismatch")
        return
    if not (rec.has_scope(f"task_pull:{hello_ws}") and rec.has_scope(f"result_push:{hello_ws}")):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Insufficient scope")
        return

    session = _EdgeSession(
        websocket=websocket,
        token_record=rec,
        device_id=hello_dev,
        workspace_id=hello_ws,
        capabilities=dict(hello.get("capabilities") or {}),
        protocol_version=str(hello.get("protocol_version") or "1.0")[:16],
        client_version=str(hello.get("client_version") or "")[:32],
    )
    prev = _EDGE_SESSIONS.get(session.session_key)
    if prev is not None and prev is not session:
        prev.fail_all_pending("Superseded by newer edge connection")
        with suppress(Exception):
            await prev.websocket.close(code=1000, reason="Superseded")
    _EDGE_SESSIONS[session.session_key] = session
    session.start_qos_sender()
    _schedule_reconnect_redispatch(session.device_id, session.workspace_id)

    try:
        hello_harnesses = hello.get("harnesses")
        if isinstance(hello_harnesses, list) and hello_harnesses:
            try:
                stored_hello_harnesses = await asyncio.to_thread(
                    upsert_host_harnesses,
                    session.device_id,
                    hello_harnesses,
                    last_seen=hello.get("last_seen"),
                )
            except Exception:
                logger.debug("Failed ingesting hello harness inventory", exc_info=True)
            else:
                _broadcast_swarm_event(
                    "host_harness_update",
                    {
                        "host_id": session.device_id,
                        "harnesses": stored_hello_harnesses,
                        "last_seen": hello.get("last_seen"),
                    },
                )
        hello_workspaces = hello.get("workspaces_manifest")
        if isinstance(hello_workspaces, list):
            cleaned_hello_ws = _sanitize_workspaces_manifest(hello_workspaces)
            session.registered_workspaces.update(
                entry["workspace_id"] for entry in cleaned_hello_ws if entry.get("workspace_id")
            )
            for entry in cleaned_hello_ws:
                if entry.get("workspace_id") and entry.get("project"):
                    session.workspace_projects[entry["workspace_id"]] = entry["project"]
            try:
                stored_hello_ws = await asyncio.to_thread(
                    upsert_host_workspaces,
                    session.device_id,
                    cleaned_hello_ws,
                    last_seen=hello.get("last_seen"),
                )
            except Exception:
                logger.debug("Failed ingesting hello workspaces manifest", exc_info=True)
            else:
                _broadcast_swarm_event(
                    "host_workspaces_update",
                    {
                        "host_id": session.device_id,
                        "workspaces": stored_hello_ws,
                        "last_seen": hello.get("last_seen"),
                    },
                )
        hello_ack_frame: Dict[str, Any] = {
            "type": "hello_ack",
            "device_id": session.device_id,
            "workspace_id": session.workspace_id,
            "server_version": _BOTEX_VERSION,
            "min_client_version": "2.1.0",
            "heartbeat_s": int(_EDGE_PING_INTERVAL_S),
        }
        try:
            drift_state = await asyncio.to_thread(
                get_workspace_drift_state, session.device_id, session.workspace_id
            )
            if isinstance(drift_state, dict) and drift_state.get("last_reconciled_sha"):
                hello_ack_frame["drift_baseline_sha"] = str(drift_state["last_reconciled_sha"])
        except Exception:
            logger.debug("Failed loading drift_baseline_sha for hello_ack", exc_info=True)
        preload_swarm_brief: Optional[Dict[str, Any]] = None
        try:
            preload_swarm_brief = await asyncio.to_thread(_build_swarm_brief_payload)
            if isinstance(preload_swarm_brief, dict):
                hello_ack_frame["swarm_brief"] = preload_swarm_brief
        except Exception:
            logger.debug("Failed building swarm_brief preload for hello_ack", exc_info=True)
        await session.send_frame(hello_ack_frame)
        try:
            await deliver_pending_host_fences(session)
        except Exception:
            logger.debug("Failed delivering pending host fences after hello_ack", exc_info=True)
        try:
            initial_briefs = await asyncio.to_thread(list_active_brief_payloads)
            all_bots = await asyncio.to_thread(list_bots)
            tombstones = [
                {"slug": b["slug"], "status": b["status"]}
                for b in all_bots
                if str(b.get("status") or "active").strip().lower() != "active"
            ]
            initial_sync = [*initial_briefs, *tombstones]
            if initial_sync:
                sync_frame: Dict[str, Any] = {"type": "brief_sync", "bots": initial_sync}
                if isinstance(preload_swarm_brief, dict):
                    sync_frame["swarm_brief"] = preload_swarm_brief
                await session.send_frame(sync_frame)
        except Exception:
            logger.debug("Failed sending initial brief_sync after hello_ack", exc_info=True)
        while True:
            if store.is_revoked(rec.jti):
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Token revoked")
                break
            try:
                frame = await asyncio.wait_for(
                    websocket.receive_json(), timeout=_EDGE_PING_INTERVAL_S
                )
            except asyncio.TimeoutError:
                # Liveness deadline: a silent-but-open connection (suspended
                # laptop, half-dead TCP) must not hold a session slot forever.
                # 1001 (not 1008) so a resuming edge reconnects instead of
                # treating this as a permanent token failure.
                if time.time() - session.last_seen_at > 2 * _EDGE_PING_INTERVAL_S:
                    await websocket.close(
                        code=status.WS_1001_GOING_AWAY, reason="Heartbeat timeout"
                    )
                    break
                if store.is_revoked(rec.jti):
                    await websocket.close(
                        code=status.WS_1008_POLICY_VIOLATION, reason="Token revoked"
                    )
                    break
                await session.send_frame({"type": "ping", "ts": time.time()})
                continue

            session.last_seen_at = time.time()
            if not isinstance(frame, dict):
                continue
            ftype = frame.get("type")
            if ftype == "ping":
                await session.send_frame({"type": "pong", "ts": frame.get("ts") or time.time()})
            elif ftype == "pong":
                continue
            elif ftype == "heartbeat":
                hb_harnesses = frame.get("harnesses")
                if isinstance(hb_harnesses, list):
                    try:
                        stored_hb_harnesses = await asyncio.to_thread(
                            upsert_host_harnesses,
                            session.device_id,
                            hb_harnesses,
                            last_seen=frame.get("last_seen"),
                        )
                    except Exception:
                        logger.debug("Failed ingesting heartbeat harness inventory", exc_info=True)
                    else:
                        _broadcast_swarm_event(
                            "host_harness_update",
                            {
                                "host_id": session.device_id,
                                "harnesses": stored_hb_harnesses,
                                "last_seen": frame.get("last_seen"),
                            },
                        )
                hb_workspaces = frame.get("workspaces_manifest")
                if isinstance(hb_workspaces, list):
                    cleaned_hb_ws = _sanitize_workspaces_manifest(hb_workspaces)
                    session.registered_workspaces.update(
                        entry["workspace_id"]
                        for entry in cleaned_hb_ws
                        if entry.get("workspace_id")
                    )
                    for entry in cleaned_hb_ws:
                        if entry.get("workspace_id") and entry.get("project"):
                            session.workspace_projects[entry["workspace_id"]] = entry["project"]
                    try:
                        stored_hb_ws = await asyncio.to_thread(
                            upsert_host_workspaces,
                            session.device_id,
                            cleaned_hb_ws,
                            last_seen=frame.get("last_seen"),
                        )
                    except Exception:
                        logger.debug(
                            "Failed ingesting heartbeat workspaces manifest", exc_info=True
                        )
                    else:
                        _broadcast_swarm_event(
                            "host_workspaces_update",
                            {
                                "host_id": session.device_id,
                                "workspaces": stored_hb_ws,
                                "last_seen": frame.get("last_seen"),
                            },
                        )
            elif ftype == "workspace_drift":
                drift_ack = await _handle_edge_workspace_drift_frame(session, frame)
                await session.send_frame(drift_ack, priority=0)
            elif ftype == "assistant_chat_req":
                await _handle_edge_assistant_chat_frame(session, frame)
            elif ftype == "swarm_watch_policy_req":
                req_id = str(frame.get("request_id") or "").strip()
                action = str(frame.get("action") or "get").strip().lower()
                patch = frame.get("policy") if isinstance(frame.get("policy"), dict) else {}
                if action == "set":
                    pol = save_swarm_watch_policy(patch)
                else:
                    pol = get_swarm_watch_policy()
                await session.send_frame(
                    {
                        "type": "swarm_watch_policy_res",
                        "request_id": req_id,
                        "ok": True,
                        "policy": pol,
                    },
                    priority=0,
                )
            elif ftype == "register_work_order":
                await session.send_frame(
                    await _register_edge_work_order(session, frame), priority=0
                )
            elif ftype == "work_order_event":
                # Edge events record telemetry only and NEVER self-transition an order
                # to DONE (STOP #5 / no_self_report_done: only verify_gate sets DONE).
                ev_order_id = sanitize_identifier(str(frame.get("order_id") or ""))
                raw_seq = frame.get("seq")
                seq_val: Optional[int] = None
                if raw_seq is not None and not isinstance(raw_seq, bool):
                    try:
                        parsed_seq = int(raw_seq)
                        if parsed_seq >= 0:
                            seq_val = parsed_seq
                    except (TypeError, ValueError):
                        seq_val = None
                ev_kind = coerce_text(mask_secrets(str(frame.get("kind") or ""))).strip()[:64]
                ev_ts = coerce_text(mask_secrets(str(frame.get("ts") or ""))).strip()[:64] or None
                raw_data = frame.get("data")
                masked_data = mask_secrets_recursive(raw_data) if isinstance(raw_data, dict) else {}
                if isinstance(masked_data, dict):
                    masked_data.pop("root", None)
                if ev_order_id and ev_kind and seq_val is not None:
                    try:
                        existing_order = await asyncio.to_thread(get_work_order, ev_order_id)
                    except Exception:
                        logger.warning(
                            "Failed loading work order for event order=%s",
                            ev_order_id,
                            exc_info=True,
                        )
                        continue
                    if not isinstance(existing_order, dict):
                        # Cloud is the lifecycle authority: an order absent from
                        # ``work_orders`` has no owner to fence, so its events are
                        # rejected instead of being persisted as unfenceable orphans.
                        logger.warning(
                            "Rejecting work_order_event for unknown order=%s host=%s ws=%s",
                            ev_order_id,
                            session.device_id,
                            session.workspace_id,
                        )
                        await session.send_frame(
                            {
                                "type": "control_nack",
                                "action": "work_order_event",
                                "order_id": ev_order_id,
                                "seq": seq_val,
                                "ok": False,
                                "error": "unknown_order",
                                "reason": "unknown_order",
                            },
                            priority=0,
                        )
                        continue
                    exp_host = str(existing_order.get("host_id") or "").strip()
                    exp_ws = str(existing_order.get("workspace_id") or "").strip()
                    if (
                        not exp_host
                        or exp_host != session.device_id
                        or not exp_ws
                        or exp_ws != session.workspace_id
                    ):
                        logger.warning(
                            "Ignoring cross-owner work_order_event order=%s host=%s ws=%s",
                            ev_order_id,
                            session.device_id,
                            session.workspace_id,
                        )
                        continue
                    try:
                        ev_res = await asyncio.to_thread(
                            record_work_order_event,
                            ev_order_id,
                            workspace_id=session.workspace_id,
                            seq=seq_val,
                            kind=ev_kind,
                            ts=ev_ts,
                            data=masked_data,
                        )
                    except Exception:
                        logger.debug("Failed recording work_order_event", exc_info=True)
                        ev_res = {"ok": False}
                    if ev_res.get("ok") and ev_res.get("inserted"):
                        masked_event: Dict[str, Any] = {
                            "host_id": session.device_id,
                            "order_id": ev_res["order_id"],
                            "workspace_id": ev_res["workspace_id"],
                            "seq": ev_res["seq"],
                            "kind": ev_res["kind"],
                            "ts": ev_res["ts"],
                            "data": mask_secrets_recursive(ev_res.get("data") or {}),
                        }
                        if str(ev_res["kind"]).lower() in ("exited", "completed", "done"):
                            masked_event["verification_pending"] = True
                        _broadcast_swarm_event("work_order_event", masked_event)
            elif ftype == "verify_progress":
                vid = str(frame.get("verify_id") or "").strip()
                if vid:
                    session.note_verify_progress(vid)
            elif ftype in ("control_ack", "control_nack"):
                req_id = str(frame.get("request_id") or "")
                if req_id:
                    session.resolve_pending(req_id, frame)
            elif ftype in ("tool_result", "delegate_result"):
                cid = str(frame.get("call_id") or "")
                res_obj = frame.get("result")
                if cid:
                    session.resolve_pending(
                        cid,
                        res_obj
                        if isinstance(res_obj, dict)
                        else {"ok": False, "error": "Bad payload"},
                    )
            elif ftype in ("tool_error", "delegate_error"):
                cid = str(frame.get("call_id") or "")
                err_msg = coerce_text(mask_secrets(str(frame.get("error") or "Edge tool failed")))
                if cid:
                    session.resolve_pending(cid, {"ok": False, "error": err_msg})
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.debug("Edge websocket disconnected unexpectedly", exc_info=True)
    finally:
        for assistant_task in list(getattr(session, "assistant_chat_tasks", set()) or set()):
            assistant_task.cancel()
        await session.stop_qos_sender()
        session.fail_all_pending("Edge connection closed")
        if _EDGE_SESSIONS.get(session.session_key) is session:
            _EDGE_SESSIONS.pop(session.session_key, None)


# ---------------------------------------------------------------------------
# Static Web PWA Mounting (served when web/dist is built)
# ---------------------------------------------------------------------------
_web_dist_dir = os.path.join(_root_dir, "web", "dist")

# The pinned sha256 is the inline theme-hydration <script> in web/index.html;
# it must be updated in lockstep with any edit to that block (test enforces).
_PWA_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'sha256-p+tHzEcHFHDEELDmXpTaQ0BuVNK1d0x/N41rW5RlGJw='; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com data:; "
    "img-src 'self' data: blob:; "
    "connect-src 'self' https: wss: http://127.0.0.1:* ws://127.0.0.1:*; "
    "frame-ancestors 'none'; base-uri 'self'"
)


def _apply_pwa_security_headers(resp: Response) -> None:
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Content-Security-Policy"] = _PWA_CSP


class _NoCacheStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope) -> Response:
        resp = await super().get_response(path, scope)
        _apply_pwa_security_headers(resp)
        # Force re-validation of entrypoints, manifest and service worker to prevent stale PWA cache
        if (
            path.endswith(".html")
            or path.endswith("sw.js")
            or path.endswith(".webmanifest")
            or path.endswith("manifest.json")
            or not path
            or path == "."
        ):
            resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            resp.headers["Pragma"] = "no-cache"
            resp.headers["Expires"] = "0"
        return resp


@app.get(GATE_PATH, response_class=HTMLResponse)
def pwa_gate_page() -> HTMLResponse:
    return HTMLResponse(
        GATE_PAGE_HTML,
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
        },
    )


@app.post("/api/auth/gate")
def pwa_gate_issue(request: Request, response: Response) -> Dict[str, Any]:
    if request.scope.get("botex_principal") == "agent":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: agent credentials cannot mint operator browser sessions",
        )
    if _is_auth_configured():
        origin = request.headers.get("origin", "")
        host = request.headers.get("host", "")
        if not origin or not _is_allowed_origin(origin, host) or request.headers.get("x-agent-id"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: operator gate requires an allowlisted browser origin",
            )
    proto = (
        (request.headers.get("x-forwarded-proto") or request.url.scheme or "")
        .split(",")[0]
        .strip()
        .lower()
    )
    response.set_cookie(
        GATE_COOKIE,
        issue_gate_cookie(),
        max_age=GATE_TTL_SECONDS,
        httponly=True,
        secure=(proto == "https"),
        samesite="strict",
        path="/",
    )
    return {"ok": True}


if os.path.isdir(_web_dist_dir):
    app.mount("/", _NoCacheStaticFiles(directory=_web_dist_dir, html=True), name="web_pwa")
