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
import hashlib
import hmac
import json
import logging
import os
import re
import sys
import threading
import time
import unicodedata
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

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
    Request,
    Response,
    WebSocket,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import ASGIApp, Receive, Scope, Send

import server as botex_server
from botex.analytics import aggregate_stats, load_analytics
from botex.approval import (
    PendingAction,
    default_approval_manager,
)
from botex.catalog import (
    get_consolidated_models as get_consolidated_models,
)
from botex.chat import (
    default_chat_manager as default_chat_manager,
)
from botex.chat import (
    stream_chat_turn as stream_chat_turn,
)
from botex.config import (
    MCP_CLIENT_ORIGIN,
    WorkspaceOutOfBounds,
    analytics_setting,
    get_bots_config,
    resolve_workspace,
)
from botex.config import (
    catalog_cache_file as catalog_cache_file,
)
from botex.config import (
    resolve_provider as resolve_provider,
)
from botex.core.blackbox import get_blackbox_stats as get_blackbox_stats
from botex.core.context_guard import read_scratchpad
from botex.core.device_tokens import (
    DeviceTokenRecord,
    DeviceTokenStore,
    default_device_token_store,
)
from botex.core.swarm_store import (
    create_work_order as create_work_order,
)
from botex.core.swarm_store import (
    get_arena_session as get_arena_session,
)
from botex.core.swarm_store import (
    get_channels_brief_summary as get_channels_brief_summary,
)
from botex.core.swarm_store import (
    get_latest_arena_for_channel,
    list_active_arena_sessions,
    list_bots_due_for_brief_review,
)
from botex.core.swarm_store import (
    get_work_order as get_work_order,
)
from botex.core.swarm_store import (
    list_bots as list_bots,
)
from botex.core.swarm_store import (
    list_channel_messages as list_channel_messages,
)
from botex.core.tool_executor import (
    ToolExecutor,
    register_edge_executor_resolver,
    register_edge_workspace_registry,
)
from botex.core.tool_executor import (
    is_edge_workspace_reference as is_edge_workspace_reference,
)
from botex.engine import _active_workspace_freeze as _active_workspace_freeze
from botex.engine import run_botex_task as run_botex_task
from botex.events import EventKind, get_emitter
from botex.memory import (
    _get_index_db as _get_index_db,
)
from botex.memory import (
    _resolve_scope_dirs as _resolve_scope_dirs,
)
from botex.memory import (
    search_memory as search_memory,
)
from botex.rate_limiter import get_rate_limiter
from botex.security import (
    RESERVED_ORIGIN_AGENTS,
    coerce_text,
    mask_secrets,
    sanitize_identifier,
    sanitize_origin_claim,
)
from botex.server._scrub import mask_secrets_recursive
from botex.server.arena_routing import (
    resolve_speaker_route as resolve_speaker_route,
)
from botex.server.arena_routing import (
    validate_arena_routing as validate_arena_routing,
)
from botex.server.pwa_gate import (
    GATE_PATH,
    gate_cookie_from_headers,
    verify_gate_cookie,
)
from botex.server.task_store import (
    load_tasks_persistent,
    save_task_persistent,
)
from botex.state import load_inflight_checkpoints
from botex.wallet import default_wallet_service as default_wallet_service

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


# Domain routers are imported late: their handlers intentionally resolve
# gateway state through the partially initialized server_cloud facade at
# import time and through the completed monkeypatchable facade at runtime.
from botex.server.routes.chat import (
    BlackboxIncidentRequest as BlackboxIncidentRequest,
)
from botex.server.routes.chat import (
    ChatRequest as ChatRequest,
)
from botex.server.routes.chat import (
    SaveChatToMemoryRequest as SaveChatToMemoryRequest,
)
from botex.server.routes.chat import (
    _assistant_message_at as _assistant_message_at,
)
from botex.server.routes.chat import (
    abort_chat as abort_chat,
)
from botex.server.routes.chat import (
    chat_websocket as chat_websocket,
)
from botex.server.routes.chat import (
    compact_chat_session as compact_chat_session,
)
from botex.server.routes.chat import (
    delete_chat_session as delete_chat_session,
)
from botex.server.routes.chat import (
    get_blackbox_rap_sheet as get_blackbox_rap_sheet,
)
from botex.server.routes.chat import (
    get_chat_session as get_chat_session,
)
from botex.server.routes.chat import (
    list_chat_sessions as list_chat_sessions,
)
from botex.server.routes.chat import (
    post_chat as post_chat,
)
from botex.server.routes.chat import (
    report_blackbox_incident as report_blackbox_incident,
)
from botex.server.routes.chat import (
    router as _chat_router,
)
from botex.server.routes.chat import (
    save_chat_session_to_memory as save_chat_session_to_memory,
)
from botex.server.routes.curator import (
    CuratorRunRequest as CuratorRunRequest,
)
from botex.server.routes.curator import (
    TruthProposalDecideRequest as TruthProposalDecideRequest,
)
from botex.server.routes.curator import (
    TruthProposalSeedRequest as TruthProposalSeedRequest,
)
from botex.server.routes.curator import (
    _collect_learning_status_sync as _collect_learning_status_sync,
)
from botex.server.routes.curator import (
    decide_truth_proposal_endpoint as decide_truth_proposal_endpoint,
)
from botex.server.routes.curator import (
    get_curator_status_endpoint as get_curator_status_endpoint,
)
from botex.server.routes.curator import (
    get_learning_status_endpoint as get_learning_status_endpoint,
)
from botex.server.routes.curator import (
    list_truth_proposals_endpoint as list_truth_proposals_endpoint,
)
from botex.server.routes.curator import (
    router as _curator_router,
)
from botex.server.routes.curator import (
    seed_legacy_truth_proposals_endpoint as seed_legacy_truth_proposals_endpoint,
)
from botex.server.routes.curator import (
    trigger_curator_run_endpoint as trigger_curator_run_endpoint,
)
from botex.server.routes.curator import (
    truth_proposals_stats_endpoint as truth_proposals_stats_endpoint,
)
from botex.server.routes.edge import (
    _DELEGATE_FORBIDDEN_PARAM_KEYS as _DELEGATE_FORBIDDEN_PARAM_KEYS,
)
from botex.server.routes.edge import (
    _EDGE_ENROLL_LOCAL_REQUESTER_KEY as _EDGE_ENROLL_LOCAL_REQUESTER_KEY,
)
from botex.server.routes.edge import (
    _EDGE_ENROLL_MAX_PENDING_PER_PRINCIPAL as _EDGE_ENROLL_MAX_PENDING_PER_PRINCIPAL,
)
from botex.server.routes.edge import (
    _EDGE_ENROLL_MAX_RETRIEVAL_WINDOW_S as _EDGE_ENROLL_MAX_RETRIEVAL_WINDOW_S,
)
from botex.server.routes.edge import (
    _EDGE_ENROLL_MAX_TIMEOUT_S as _EDGE_ENROLL_MAX_TIMEOUT_S,
)
from botex.server.routes.edge import (
    _EDGE_ENROLL_MAX_TTL_S as _EDGE_ENROLL_MAX_TTL_S,
)
from botex.server.routes.edge import (
    _EDGE_ENROLL_RETRIEVAL_WINDOW_S as _EDGE_ENROLL_RETRIEVAL_WINDOW_S,
)
from botex.server.routes.edge import (
    _EDGE_ENROLL_SCOPE_KINDS as _EDGE_ENROLL_SCOPE_KINDS,
)
from botex.server.routes.edge import (
    _EDGE_ENROLL_TIMEOUT_S as _EDGE_ENROLL_TIMEOUT_S,
)
from botex.server.routes.edge import (
    _EDGE_ENROLL_WORKER_TASKS as _EDGE_ENROLL_WORKER_TASKS,
)
from botex.server.routes.edge import (
    _EDGE_ORDER_BASE_REF_MAX_CHARS as _EDGE_ORDER_BASE_REF_MAX_CHARS,
)
from botex.server.routes.edge import (
    _EDGE_ORDER_BOT_SLUG_MAX_CHARS as _EDGE_ORDER_BOT_SLUG_MAX_CHARS,
)
from botex.server.routes.edge import (
    _EDGE_ORDER_GOAL_MAX_CHARS as _EDGE_ORDER_GOAL_MAX_CHARS,
)
from botex.server.routes.edge import (
    _EDGE_ORDER_HARNESSES as _EDGE_ORDER_HARNESSES,
)
from botex.server.routes.edge import (
    _EDGE_ORDER_MODES as _EDGE_ORDER_MODES,
)
from botex.server.routes.edge import (
    _EDGE_ORDER_POLICY_MAX_CHARS as _EDGE_ORDER_POLICY_MAX_CHARS,
)
from botex.server.routes.edge import (
    _EDGE_ORDER_SCOPE_ITEM_MAX_CHARS as _EDGE_ORDER_SCOPE_ITEM_MAX_CHARS,
)
from botex.server.routes.edge import (
    _EDGE_ORDER_SCOPE_MAX_ITEMS as _EDGE_ORDER_SCOPE_MAX_ITEMS,
)
from botex.server.routes.edge import (
    _EDGE_ORDER_VERIFY_MAX_CHARS as _EDGE_ORDER_VERIFY_MAX_CHARS,
)
from botex.server.routes.edge import (
    _EDGE_REGISTER_ACTION as _EDGE_REGISTER_ACTION,
)
from botex.server.routes.edge import (
    _ENROLL_REQUESTS as _ENROLL_REQUESTS,
)
from botex.server.routes.edge import (
    _ENROLL_REQUESTS_LOCK as _ENROLL_REQUESTS_LOCK,
)
from botex.server.routes.edge import (
    _SHA256_HEX_RE as _SHA256_HEX_RE,
)
from botex.server.routes.edge import (
    EdgeDelegateRequest as EdgeDelegateRequest,
)
from botex.server.routes.edge import (
    EdgeEnrollRequest as EdgeEnrollRequest,
)
from botex.server.routes.edge import (
    EdgeTokenIssueRequest as EdgeTokenIssueRequest,
)
from botex.server.routes.edge import (
    EdgeTokenUpgradeRequest as EdgeTokenUpgradeRequest,
)
from botex.server.routes.edge import (
    _bounded_positive_float as _bounded_positive_float,
)
from botex.server.routes.edge import (
    _cancel_edge_enroll_workers as _cancel_edge_enroll_workers,
)
from botex.server.routes.edge import (
    _edge_enroll_env_float as _edge_enroll_env_float,
)
from botex.server.routes.edge import (
    _edge_enroll_requester_key as _edge_enroll_requester_key,
)
from botex.server.routes.edge import (
    _edge_enroll_retrieval_window_s as _edge_enroll_retrieval_window_s,
)
from botex.server.routes.edge import (
    _edge_enroll_timeout_s as _edge_enroll_timeout_s,
)
from botex.server.routes.edge import (
    _edge_session_workspace_ids as _edge_session_workspace_ids,
)
from botex.server.routes.edge import (
    _expire_edge_enroll_token_slot as _expire_edge_enroll_token_slot,
)
from botex.server.routes.edge import (
    _find_forbidden_delegate_key as _find_forbidden_delegate_key,
)
from botex.server.routes.edge import (
    _handle_edge_assistant_chat_frame as _handle_edge_assistant_chat_frame,
)
from botex.server.routes.edge import (
    _mark_edge_enrollment_terminal as _mark_edge_enrollment_terminal,
)
from botex.server.routes.edge import (
    _presented_bearer_credential as _presented_bearer_credential,
)
from botex.server.routes.edge import (
    _register_edge_work_order as _register_edge_work_order,
)
from botex.server.routes.edge import (
    _resolve_target_edge_session as _resolve_target_edge_session,
)
from botex.server.routes.edge import (
    _run_edge_delegate_worker as _run_edge_delegate_worker,
)
from botex.server.routes.edge import (
    _run_edge_enroll_worker as _run_edge_enroll_worker,
)
from botex.server.routes.edge import (
    _sanitize_edge_git_ref as _sanitize_edge_git_ref,
)
from botex.server.routes.edge import (
    _send_edge_assistant_chat_error as _send_edge_assistant_chat_error,
)
from botex.server.routes.edge import (
    _spawn_edge_enroll_task as _spawn_edge_enroll_task,
)
from botex.server.routes.edge import (
    _spawn_edge_enroll_worker as _spawn_edge_enroll_worker,
)
from botex.server.routes.edge import (
    _validate_delegate_params_safe as _validate_delegate_params_safe,
)
from botex.server.routes.edge import (
    _validate_enroll_request as _validate_enroll_request,
)
from botex.server.routes.edge import (
    _wait_for_edge_enroll_action_id as _wait_for_edge_enroll_action_id,
)
from botex.server.routes.edge import (
    create_edge_enroll_request as create_edge_enroll_request,
)
from botex.server.routes.edge import (
    delegate_to_edge_device as delegate_to_edge_device,
)
from botex.server.routes.edge import (
    edge_bridge_websocket as edge_bridge_websocket,
)
from botex.server.routes.edge import (
    get_edge_enroll_request as get_edge_enroll_request,
)
from botex.server.routes.edge import (
    issue_edge_token as issue_edge_token,
)
from botex.server.routes.edge import (
    list_edge_devices as list_edge_devices,
)
from botex.server.routes.edge import (
    list_edge_tokens as list_edge_tokens,
)
from botex.server.routes.edge import (
    revoke_edge_token as revoke_edge_token,
)
from botex.server.routes.edge import (
    router as _edge_router,
)
from botex.server.routes.edge import (
    upgrade_edge_token as upgrade_edge_token,
)
from botex.server.routes.gate import (
    pwa_gate_issue as pwa_gate_issue,
)
from botex.server.routes.gate import (
    pwa_gate_page as pwa_gate_page,
)
from botex.server.routes.gate import (
    router as _gate_router,
)
from botex.server.routes.memory import (
    _ALLOWED_CALLER_MEMORY_STATUS as _ALLOWED_CALLER_MEMORY_STATUS,
)
from botex.server.routes.memory import (
    _CANVAS_OPPOSITE_SIDE as _CANVAS_OPPOSITE_SIDE,
)
from botex.server.routes.memory import (
    _TRUSTED_CONSTITUTION_ORIGINS as _TRUSTED_CONSTITUTION_ORIGINS,
)
from botex.server.routes.memory import (
    _UNREADABLE_INDEX_SQLITE_ERRORS as _UNREADABLE_INDEX_SQLITE_ERRORS,
)
from botex.server.routes.memory import (
    MemoryProjectMergeRequest as MemoryProjectMergeRequest,
)
from botex.server.routes.memory import (
    MemorySaveRequest as MemorySaveRequest,
)
from botex.server.routes.memory import (
    _canvas_is_stale as _canvas_is_stale,
)
from botex.server.routes.memory import (
    _canvas_side as _canvas_side,
)
from botex.server.routes.memory import (
    _degraded_graph_health as _degraded_graph_health,
)
from botex.server.routes.memory import (
    _fetch_memory_canvas_sync as _fetch_memory_canvas_sync,
)
from botex.server.routes.memory import (
    _fetch_memory_graph_sync as _fetch_memory_graph_sync,
)
from botex.server.routes.memory import (
    _has_constitution_tag as _has_constitution_tag,
)
from botex.server.routes.memory import (
    _is_direct_operator_request as _is_direct_operator_request,
)
from botex.server.routes.memory import (
    _is_protected_constitution_note as _is_protected_constitution_note,
)
from botex.server.routes.memory import (
    _is_unreadable_index_error as _is_unreadable_index_error,
)
from botex.server.routes.memory import (
    _read_vault_graph as _read_vault_graph,
)
from botex.server.routes.memory import (
    _require_operator_api_principal as _require_operator_api_principal,
)
from botex.server.routes.memory import (
    delete_memory_endpoint as delete_memory_endpoint,
)
from botex.server.routes.memory import (
    get_memory as get_memory,
)
from botex.server.routes.memory import (
    get_memory_backlinks_endpoint as get_memory_backlinks_endpoint,
)
from botex.server.routes.memory import (
    get_memory_canvas as get_memory_canvas,
)
from botex.server.routes.memory import (
    get_memory_graph as get_memory_graph,
)
from botex.server.routes.memory import (
    get_memory_projects_endpoint as get_memory_projects_endpoint,
)
from botex.server.routes.memory import (
    merge_memory_project_endpoint as merge_memory_project_endpoint,
)
from botex.server.routes.memory import (
    post_memory as post_memory,
)
from botex.server.routes.memory import (
    router as _memory_router,
)
from botex.server.routes.skills import (
    PluginResolveRequest as PluginResolveRequest,
)
from botex.server.routes.skills import (
    SkillInstallRequest as SkillInstallRequest,
)
from botex.server.routes.skills import (
    VisionInspectRequest as VisionInspectRequest,
)
from botex.server.routes.skills import (
    delete_skill_endpoint as delete_skill_endpoint,
)
from botex.server.routes.skills import (
    get_skill_detail as get_skill_detail,
)
from botex.server.routes.skills import (
    get_skills_catalog as get_skills_catalog,
)
from botex.server.routes.skills import (
    list_plugins_endpoint as list_plugins_endpoint,
)
from botex.server.routes.skills import (
    post_install_skill as post_install_skill,
)
from botex.server.routes.skills import (
    resolve_plugin_endpoint as resolve_plugin_endpoint,
)
from botex.server.routes.skills import (
    router as _skills_router,
)
from botex.server.routes.skills import (
    vision_inspect_endpoint as vision_inspect_endpoint,
)
from botex.server.routes.swarm import (
    _ALLOWED_EDGE_CONTROL_ACTIONS as _ALLOWED_EDGE_CONTROL_ACTIONS,
)
from botex.server.routes.swarm import (
    _ARENA_RUNNER as _ARENA_RUNNER,
)
from botex.server.routes.swarm import (
    _BACKLOG_STATUS_MAP as _BACKLOG_STATUS_MAP,
)
from botex.server.routes.swarm import (
    _EDGE_CONTROL_ACTION_MAP as _EDGE_CONTROL_ACTION_MAP,
)
from botex.server.routes.swarm import (
    _EDGE_DRIFT_CTRL_RE as _EDGE_DRIFT_CTRL_RE,
)
from botex.server.routes.swarm import (
    _EDGE_DRIFT_MAX_COMMIT_SUBJECTS as _EDGE_DRIFT_MAX_COMMIT_SUBJECTS,
)
from botex.server.routes.swarm import (
    _EDGE_DRIFT_MAX_FILES as _EDGE_DRIFT_MAX_FILES,
)
from botex.server.routes.swarm import (
    _EDGE_DRIFT_MAX_SUBJECT_CHARS as _EDGE_DRIFT_MAX_SUBJECT_CHARS,
)
from botex.server.routes.swarm import (
    _EDGE_DRIFT_SHA_RE as _EDGE_DRIFT_SHA_RE,
)
from botex.server.routes.swarm import (
    _EDGE_DRIFT_WIN_DRIVE_RE as _EDGE_DRIFT_WIN_DRIVE_RE,
)
from botex.server.routes.swarm import (
    _HOST_LEASE_SWEEP_DEFAULT_INTERVAL_S as _HOST_LEASE_SWEEP_DEFAULT_INTERVAL_S,
)
from botex.server.routes.swarm import (
    _HOST_LEASE_SWEEP_MIN_INTERVAL_S as _HOST_LEASE_SWEEP_MIN_INTERVAL_S,
)
from botex.server.routes.swarm import (
    _HOST_LEASE_TTL_S as _HOST_LEASE_TTL_S,
)
from botex.server.routes.swarm import (
    _INITIAL_ORDER_STATUS_MAP as _INITIAL_ORDER_STATUS_MAP,
)
from botex.server.routes.swarm import (
    _MAX_PENDING_FENCE_HOSTS as _MAX_PENDING_FENCE_HOSTS,
)
from botex.server.routes.swarm import (
    _MAX_PENDING_FENCES_PER_HOST as _MAX_PENDING_FENCES_PER_HOST,
)
from botex.server.routes.swarm import (
    _PENDING_HOST_FENCES as _PENDING_HOST_FENCES,
)
from botex.server.routes.swarm import (
    _REDISPATCH_LOCKS as _REDISPATCH_LOCKS,
)
from botex.server.routes.swarm import (
    _REDISPATCH_TASKS as _REDISPATCH_TASKS,
)
from botex.server.routes.swarm import (
    _SWARM_BRIEF_CACHE as _SWARM_BRIEF_CACHE,
)
from botex.server.routes.swarm import (
    _SWARM_BRIEF_CACHE_LOCK as _SWARM_BRIEF_CACHE_LOCK,
)
from botex.server.routes.swarm import (
    _SWARM_BRIEF_CACHE_TTL_S as _SWARM_BRIEF_CACHE_TTL_S,
)
from botex.server.routes.swarm import (
    _SWARM_HARD_BANS as _SWARM_HARD_BANS,
)
from botex.server.routes.swarm import (
    _VALID_EDGE_DRIFT_STATUSES as _VALID_EDGE_DRIFT_STATUSES,
)
from botex.server.routes.swarm import (
    _VALID_EDGE_WORKSPACE_STATES as _VALID_EDGE_WORKSPACE_STATES,
)
from botex.server.routes.swarm import (
    _VALID_FENCE_STATUSES as _VALID_FENCE_STATUSES,
)
from botex.server.routes.swarm import (
    _WORK_ORDER_EVENT_BACKFILL_LIMIT as _WORK_ORDER_EVENT_BACKFILL_LIMIT,
)
from botex.server.routes.swarm import (
    BacklogItemCreateRequest as BacklogItemCreateRequest,
)
from botex.server.routes.swarm import (
    BacklogItemPatchRequest as BacklogItemPatchRequest,
)
from botex.server.routes.swarm import (
    BotBriefUpdateRequest as BotBriefUpdateRequest,
)
from botex.server.routes.swarm import (
    BotCreateRequest as BotCreateRequest,
)
from botex.server.routes.swarm import (
    SwarmArenaCreateRequest as SwarmArenaCreateRequest,
)
from botex.server.routes.swarm import (
    SwarmArenaExtendRequest as SwarmArenaExtendRequest,
)
from botex.server.routes.swarm import (
    SwarmChannelCreateRequest as SwarmChannelCreateRequest,
)
from botex.server.routes.swarm import (
    SwarmChannelMessageRequest as SwarmChannelMessageRequest,
)
from botex.server.routes.swarm import (
    SwarmLeaseRenewRequest as SwarmLeaseRenewRequest,
)
from botex.server.routes.swarm import (
    SwarmOrderActionRequest as SwarmOrderActionRequest,
)
from botex.server.routes.swarm import (
    SwarmOrderCreateRequest as SwarmOrderCreateRequest,
)
from botex.server.routes.swarm import (
    SwarmOrderDispatchRequest as SwarmOrderDispatchRequest,
)
from botex.server.routes.swarm import (
    SwarmOrderFenceRequest as SwarmOrderFenceRequest,
)
from botex.server.routes.swarm import (
    SwarmOrderReconcileRequest as SwarmOrderReconcileRequest,
)
from botex.server.routes.swarm import (
    SwarmWatchPolicyUpdateRequest as SwarmWatchPolicyUpdateRequest,
)
from botex.server.routes.swarm import (
    _arena_dispatch_turn as _arena_dispatch_turn,
)
from botex.server.routes.swarm import (
    _build_swarm_brief_payload as _build_swarm_brief_payload,
)
from botex.server.routes.swarm import (
    _fanout_brief_result as _fanout_brief_result,
)
from botex.server.routes.swarm import (
    _fanout_edge_brief_sync as _fanout_edge_brief_sync,
)
from botex.server.routes.swarm import (
    _fence_swarm_order_sync as _fence_swarm_order_sync,
)
from botex.server.routes.swarm import (
    _finalize_dispatched_work_order_sync as _finalize_dispatched_work_order_sync,
)
from botex.server.routes.swarm import (
    _get_arena_runner as _get_arena_runner,
)
from botex.server.routes.swarm import (
    _handle_edge_workspace_drift_frame as _handle_edge_workspace_drift_frame,
)
from botex.server.routes.swarm import (
    _host_lease_sweeper_loop as _host_lease_sweeper_loop,
)
from botex.server.routes.swarm import (
    _if_none_match_hits as _if_none_match_hits,
)
from botex.server.routes.swarm import (
    _is_operator_backlog_scope as _is_operator_backlog_scope,
)
from botex.server.routes.swarm import (
    _load_order_with_events as _load_order_with_events,
)
from botex.server.routes.swarm import (
    _normalize_edge_project_slug as _normalize_edge_project_slug,
)
from botex.server.routes.swarm import (
    _owned_backlog_item_or_404 as _owned_backlog_item_or_404,
)
from botex.server.routes.swarm import (
    _parse_if_match as _parse_if_match,
)
from botex.server.routes.swarm import (
    _public_arena as _public_arena,
)
from botex.server.routes.swarm import (
    _raise_backlog_mutation_error as _raise_backlog_mutation_error,
)
from botex.server.routes.swarm import (
    _raise_for_order_mutation_error as _raise_for_order_mutation_error,
)
from botex.server.routes.swarm import (
    _redispatch_config as _redispatch_config,
)
from botex.server.routes.swarm import (
    _redispatch_queued_orders_for_session as _redispatch_queued_orders_for_session,
)
from botex.server.routes.swarm import (
    _reset_swarm_brief_cache as _reset_swarm_brief_cache,
)
from botex.server.routes.swarm import (
    _run_swarm_order_triage as _run_swarm_order_triage,
)
from botex.server.routes.swarm import (
    _sanitize_channel_path_id as _sanitize_channel_path_id,
)
from botex.server.routes.swarm import (
    _sanitize_harness_spec as _sanitize_harness_spec,
)
from botex.server.routes.swarm import (
    _sanitize_workspaces_manifest as _sanitize_workspaces_manifest,
)
from botex.server.routes.swarm import (
    _schedule_reconnect_redispatch as _schedule_reconnect_redispatch,
)
from botex.server.routes.swarm import (
    _send_edge_brief_sync_safe as _send_edge_brief_sync_safe,
)
from botex.server.routes.swarm import (
    _swarm_vault_recall as _swarm_vault_recall,
)
from botex.server.routes.swarm import (
    _sweep_expired_host_leases_sync as _sweep_expired_host_leases_sync,
)
from botex.server.routes.swarm import (
    _transition_order_and_dispatch as _transition_order_and_dispatch,
)
from botex.server.routes.swarm import (
    _triage_and_assign_order_sync as _triage_and_assign_order_sync,
)
from botex.server.routes.swarm import (
    _validate_edge_drift_changed_files as _validate_edge_drift_changed_files,
)
from botex.server.routes.swarm import (
    _validate_edge_drift_commit_subjects as _validate_edge_drift_commit_subjects,
)
from botex.server.routes.swarm import (
    cancel_swarm_channel_arena_endpoint as cancel_swarm_channel_arena_endpoint,
)
from botex.server.routes.swarm import (
    cancel_swarm_order_endpoint as cancel_swarm_order_endpoint,
)
from botex.server.routes.swarm import (
    create_backlog_endpoint as create_backlog_endpoint,
)
from botex.server.routes.swarm import (
    create_or_update_bot as create_or_update_bot,
)
from botex.server.routes.swarm import (
    create_swarm_channel_arena_endpoint as create_swarm_channel_arena_endpoint,
)
from botex.server.routes.swarm import (
    create_swarm_channel_endpoint as create_swarm_channel_endpoint,
)
from botex.server.routes.swarm import (
    create_swarm_order_endpoint as create_swarm_order_endpoint,
)
from botex.server.routes.swarm import (
    delete_backlog_endpoint as delete_backlog_endpoint,
)
from botex.server.routes.swarm import (
    deliver_pending_host_fences as deliver_pending_host_fences,
)
from botex.server.routes.swarm import (
    dispatch_edge_control_frame as dispatch_edge_control_frame,
)
from botex.server.routes.swarm import (
    dispatch_swarm_order_endpoint as dispatch_swarm_order_endpoint,
)
from botex.server.routes.swarm import (
    dispatch_work_order_frame as dispatch_work_order_frame,
)
from botex.server.routes.swarm import (
    extend_swarm_channel_arena_endpoint as extend_swarm_channel_arena_endpoint,
)
from botex.server.routes.swarm import (
    fence_swarm_order_endpoint as fence_swarm_order_endpoint,
)
from botex.server.routes.swarm import (
    finalize_swarm_channel_endpoint as finalize_swarm_channel_endpoint,
)
from botex.server.routes.swarm import (
    get_bot_brief_endpoint as get_bot_brief_endpoint,
)
from botex.server.routes.swarm import (
    get_bot_detail as get_bot_detail,
)
from botex.server.routes.swarm import (
    get_swarm_brief_endpoint as get_swarm_brief_endpoint,
)
from botex.server.routes.swarm import (
    get_swarm_channel_arena_endpoint as get_swarm_channel_arena_endpoint,
)
from botex.server.routes.swarm import (
    get_swarm_order_endpoint as get_swarm_order_endpoint,
)
from botex.server.routes.swarm import (
    get_swarm_watch_policy_endpoint as get_swarm_watch_policy_endpoint,
)
from botex.server.routes.swarm import (
    list_backlog_endpoint as list_backlog_endpoint,
)
from botex.server.routes.swarm import (
    list_edge_host_harnesses_endpoint as list_edge_host_harnesses_endpoint,
)
from botex.server.routes.swarm import (
    list_edge_host_workspaces_endpoint as list_edge_host_workspaces_endpoint,
)
from botex.server.routes.swarm import (
    list_registered_bots as list_registered_bots,
)
from botex.server.routes.swarm import (
    list_swarm_channel_messages_endpoint as list_swarm_channel_messages_endpoint,
)
from botex.server.routes.swarm import (
    list_swarm_channels_endpoint as list_swarm_channels_endpoint,
)
from botex.server.routes.swarm import (
    list_swarm_orders_endpoint as list_swarm_orders_endpoint,
)
from botex.server.routes.swarm import (
    patch_backlog_endpoint as patch_backlog_endpoint,
)
from botex.server.routes.swarm import (
    pause_bot_endpoint as pause_bot_endpoint,
)
from botex.server.routes.swarm import (
    pause_swarm_order_endpoint as pause_swarm_order_endpoint,
)
from botex.server.routes.swarm import (
    post_swarm_channel_message_endpoint as post_swarm_channel_message_endpoint,
)
from botex.server.routes.swarm import (
    put_bot_brief_endpoint as put_bot_brief_endpoint,
)
from botex.server.routes.swarm import (
    put_swarm_watch_policy_endpoint as put_swarm_watch_policy_endpoint,
)
from botex.server.routes.swarm import (
    queue_pending_host_fence as queue_pending_host_fence,
)
from botex.server.routes.swarm import (
    reconcile_swarm_orders_endpoint as reconcile_swarm_orders_endpoint,
)
from botex.server.routes.swarm import (
    refresh_bot_brief_endpoint as refresh_bot_brief_endpoint,
)
from botex.server.routes.swarm import (
    related_swarm_channels_endpoint as related_swarm_channels_endpoint,
)
from botex.server.routes.swarm import (
    renew_swarm_lease_endpoint as renew_swarm_lease_endpoint,
)
from botex.server.routes.swarm import (
    resume_bot_endpoint as resume_bot_endpoint,
)
from botex.server.routes.swarm import (
    resume_swarm_order_endpoint as resume_swarm_order_endpoint,
)
from botex.server.routes.swarm import (
    router as _swarm_router,
)
from botex.server.routes.swarm import (
    sweep_expired_host_leases as sweep_expired_host_leases,
)
from botex.server.routes.swarm import (
    triage_swarm_order_endpoint as triage_swarm_order_endpoint,
)
from botex.server.routes.system import (
    _CATALOG_DRIFT_REPORT_PATH as _CATALOG_DRIFT_REPORT_PATH,
)
from botex.server.routes.system import (
    _CATALOG_DRIFT_STALE_S as _CATALOG_DRIFT_STALE_S,
)
from botex.server.routes.system import (
    _catalog_drift_health as _catalog_drift_health,
)
from botex.server.routes.system import (
    _catalog_drift_report_file as _catalog_drift_report_file,
)
from botex.server.routes.system import (
    get_analytics as get_analytics,
)
from botex.server.routes.system import (
    get_health as get_health,
)
from botex.server.routes.system import (
    get_key_status as get_key_status,
)
from botex.server.routes.system import (
    get_models as get_models,
)
from botex.server.routes.system import (
    get_rate_limits as get_rate_limits,
)
from botex.server.routes.system import (
    get_recipes as get_recipes,
)
from botex.server.routes.system import (
    get_recommended_models_endpoint as get_recommended_models_endpoint,
)
from botex.server.routes.system import (
    get_wallet as get_wallet,
)
from botex.server.routes.system import (
    router as _system_router,
)
from botex.server.routes.system import (
    trigger_analytics_digest as trigger_analytics_digest,
)
from botex.server.routes.tasks import (
    _RETRY_HINT_RE as _RETRY_HINT_RE,
)
from botex.server.routes.tasks import (
    ApprovalDecisionRequest as ApprovalDecisionRequest,
)
from botex.server.routes.tasks import (
    SentinelUnfreezeVerifyRequest as SentinelUnfreezeVerifyRequest,
)
from botex.server.routes.tasks import (
    TaskCreateRequest as TaskCreateRequest,
)
from botex.server.routes.tasks import (
    _edge_stat_probe_for_freeze as _edge_stat_probe_for_freeze,
)
from botex.server.routes.tasks import (
    _extract_retry_hint_s as _extract_retry_hint_s,
)
from botex.server.routes.tasks import (
    _note_provider_result as _note_provider_result,
)
from botex.server.routes.tasks import (
    _public_workspace_freeze as _public_workspace_freeze,
)
from botex.server.routes.tasks import (
    _require_operator_browser_session as _require_operator_browser_session,
)
from botex.server.routes.tasks import (
    _resolve_edge_session_for_freeze_key as _resolve_edge_session_for_freeze_key,
)
from botex.server.routes.tasks import (
    _run_task_worker as _run_task_worker,
)
from botex.server.routes.tasks import (
    _task_event_pump as _task_event_pump,
)
from botex.server.routes.tasks import (
    _update_task_progress as _update_task_progress,
)
from botex.server.routes.tasks import (
    cancel_task as cancel_task,
)
from botex.server.routes.tasks import (
    create_task as create_task,
)
from botex.server.routes.tasks import (
    decide_approval as decide_approval,
)
from botex.server.routes.tasks import (
    get_task as get_task,
)
from botex.server.routes.tasks import (
    get_task_events as get_task_events,
)
from botex.server.routes.tasks import (
    list_approvals as list_approvals,
)
from botex.server.routes.tasks import (
    list_edge_workspace_freezes as list_edge_workspace_freezes,
)
from botex.server.routes.tasks import (
    list_tasks as list_tasks,
)
from botex.server.routes.tasks import (
    operator_unfreeze_edge_workspace as operator_unfreeze_edge_workspace,
)
from botex.server.routes.tasks import (
    router as _tasks_router,
)
from botex.server.routes.tasks import (
    sentinel_unfreeze_verify as sentinel_unfreeze_verify,
)


# Router order follows the pre-split domain order; the static catch-all remains last.
# FastAPI 0.143+ include_router() stores lazy _IncludedRouter wrappers rather
# than concrete routes. Materialize them here so legacy app.routes inventory
# and ordering remain byte-for-byte compatible with the pre-split gateway.
def _include_router_materialized(router):
    app.router.routes.extend(router.routes)
    app.router._mark_routes_changed()


_include_router_materialized(_system_router)
_include_router_materialized(_tasks_router)
_include_router_materialized(_memory_router)
_include_router_materialized(_skills_router)
_include_router_materialized(_swarm_router)
_include_router_materialized(_curator_router)
_include_router_materialized(_chat_router)
_include_router_materialized(_edge_router)
_include_router_materialized(_gate_router)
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


if os.path.isdir(_web_dist_dir):
    app.mount("/", _NoCacheStaticFiles(directory=_web_dist_dir, html=True), name="web_pwa")
