# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Chat and BlackBox routes."""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any, Dict, List, Optional

from fastapi import (
    APIRouter,
    Header,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse, ServerSentEvent

import server as botex_server
from botex.chat import compact_session
from botex.core import blackbox
from botex.security import filter_reserved_tags, sanitize_identifier
from botex.server import server_cloud as sc
from botex.server._scrub import mask_secrets_recursive, mask_stream_chunk

router = APIRouter()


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


# ---------------------------------------------------------------------------
# Chat Session Management & Memory Export
# ---------------------------------------------------------------------------


@router.post("/api/chat/abort")
async def abort_chat(
    session_id: str = Query(default=""),
    model: str = Query(default=""),
    provider: str = Query(default=""),
) -> Dict[str, Any]:
    """Abort in-flight chat generation and release Ollama VRAM if active."""
    # 1. Cancel in-flight asyncio task immediately to sever HTTP socket to Ollama
    active_task = sc._active_chat_tasks.get(session_id)
    if active_task and not active_task.done():
        active_task.cancel()

    # 2. If local provider, unload model from VRAM immediately
    prov_norm = provider.lower()
    if prov_norm == "ollama" or any(
        k in model.lower() for k in ("bielik", "nemo", "hermes", "qwen", "llama")
    ):
        await asyncio.to_thread(sc._unload_ollama_model_sync, model)
    return {"ok": True, "session_id": session_id, "status": "ABORTED"}


@router.get("/api/chat/sessions")
async def list_chat_sessions(workspace_dir: str = Query("")) -> Dict[str, Any]:
    """List historical multi-turn chat sessions stored in memory and on disk."""
    ws = sc.resolve_workspace(workspace_dir)
    sessions = await asyncio.to_thread(sc.default_chat_manager.list_sessions, workspace_dir=ws)
    return {"sessions": sessions, "count": len(sessions)}


@router.get("/api/chat/sessions/{session_id}")
async def get_chat_session(session_id: str, workspace_dir: str = Query("")) -> Dict[str, Any]:
    """Retrieve full transcript and metadata for a specific chat session."""
    clean_sid = sanitize_identifier(session_id)
    if not clean_sid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid session_id format.",
        )
    ws = sc.resolve_workspace(workspace_dir)
    sess = await asyncio.to_thread(sc.default_chat_manager.get_session, clean_sid, workspace_dir=ws)
    if not sess:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Chat session '{clean_sid}' not found.",
        )
    return sess.to_dict()


@router.delete("/api/chat/sessions/{session_id}")
async def delete_chat_session(session_id: str, workspace_dir: str = Query("")) -> Dict[str, Any]:
    """Delete a chat session from memory and disk."""
    clean_sid = sanitize_identifier(session_id)
    if not clean_sid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid session_id format.",
        )
    ws = sc.resolve_workspace(workspace_dir)
    ok = sc.default_chat_manager.delete_session(clean_sid, workspace_dir=ws)
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Chat session '{clean_sid}' not found.",
        )
    return {"ok": True, "session_id": clean_sid}


@router.post("/api/chat/sessions/{session_id}/compact")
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
    ws = sc.resolve_workspace(workspace_dir)
    sess = sc.default_chat_manager.get_session(clean_sid, workspace_dir=ws)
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


@router.post("/api/chat/sessions/{session_id}/save_to_memory")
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
    ws = sc.resolve_workspace(body.workspace_dir)
    res = sc.default_chat_manager.save_chat_to_memory(
        session_id=clean_sid,
        workspace_dir=ws,
        title=body.title,
        kind=body.kind,
        scope=body.scope,
        content=body.content,
        tags=filter_reserved_tags(body.tags),
    )
    if not res.get("ok"):
        sc.logger.warning("Save chat to memory failed.")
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


@router.post("/api/blackbox/incidents", status_code=status.HTTP_201_CREATED)
async def report_blackbox_incident(
    body: BlackboxIncidentRequest, request: Request
) -> Dict[str, Any]:
    """Flag a chat answer in the BlackBox ledger; the offender is resolved server-side."""
    if request.headers.get("x-agent-id"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: agent provenance cannot report incidents.",
        )
    sc._require_operator_browser_session(request)

    provider = ""
    model = ""
    if body.session_id is not None and body.session_id.strip():
        clean_sid = sanitize_identifier(body.session_id)
        if not clean_sid:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid session_id format.",
            )
        sess = sc.default_chat_manager.get_session(
            clean_sid, workspace_dir=sc.resolve_workspace(body.workspace_dir or "")
        )
        if sess is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Chat session '{clean_sid}' not found.",
            )
        provider, model = sess.provider, sess.model
        if body.message_timestamp is not None:
            match = sc._assistant_message_at(sess.messages, body.message_timestamp)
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
    sc.logger.warning(
        "operator_pwa flagged chat incident %s for %s (%s)",
        rec.get("incident_id"),
        rec.get("actor_agent"),
        rec.get("violation_code"),
    )
    return mask_secrets_recursive({"ok": True, **rec})


@router.get("/api/blackbox/rap-sheet")
async def get_blackbox_rap_sheet(
    request: Request,
    actor_agent: str = Query(default=""),
    workspace_dir: str = Query(default=""),
    limit: int = Query(default=20, ge=1, le=200),
    window_days: int = Query(default=30, ge=1, le=365),
) -> Dict[str, Any]:
    """Read the BlackBox ledger; an empty workspace_dir or '*' spans all workspaces."""
    sc._require_operator_browser_session(request)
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


@router.post("/api/chat")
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
    session = sc.default_chat_manager.get_or_create_session(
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
            sc._active_chat_tasks[session.session_id] = curr_t
        try:
            async with session.lock:
                # 1. Replay missed events if client reconnected with Last-Event-ID
                if last_event_id:
                    missed = sc._get_sse_replay_events(session.session_id, last_event_id)
                    for ev in missed:
                        yield ServerSentEvent(
                            data=json.dumps(ev["data"]),
                            event=ev["event"],
                            id=ev["id"],
                        )

                # 2. Stream new turn chunks
                seq_num = 0
                carry = ""
                async for chunk in sc.stream_chat_turn(session, user_input=body.message):
                    seq_num += 1
                    ev_id = f"{session.session_id}_{int(time.time() * 1000)}_{seq_num}"
                    masked_chunk, carry = mask_stream_chunk(chunk, carry)
                    ev_type = masked_chunk.get("type", "message")
                    sc._record_sse_event(session.session_id, ev_id, ev_type, masked_chunk)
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
                sc._active_chat_tasks.pop(session.session_id, None)

    return EventSourceResponse(
        event_generator(),
        ping=15,
        ping_message_factory=lambda: ServerSentEvent(comment="keepalive"),
    )


@router.websocket("/api/chat/ws")
async def chat_websocket(websocket: WebSocket) -> None:
    """Bidirectional WebSocket chat endpoint with 15s ping heartbeat and auth support."""
    allowed, _ = sc._GATEWAY_RATE_LIMITER.check_allow(
        sc._extract_client_ip_from_scope(websocket.scope)
    )
    if not allowed or len(sc._ACTIVE_WEBSOCKETS) >= 32:
        await websocket.close(
            code=status.WS_1008_POLICY_VIOLATION,
            reason="Rate or connection limit exceeded",
        )
        return

    ws_origin = websocket.headers.get("origin", "")
    if ws_origin.strip() and not sc._is_allowed_origin(
        ws_origin, websocket.headers.get("host", "")
    ):
        await websocket.close(
            code=status.WS_1008_POLICY_VIOLATION,
            reason="Forbidden: cross-origin request",
        )
        return

    await websocket.accept()

    if not sc._is_auth_configured():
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

        authenticated = sc._verify_access_token(token)
        if not authenticated:
            # Allow auth via first message: {"type": "auth", "token": "..."}
            try:
                auth_msg = await asyncio.wait_for(websocket.receive_json(), timeout=5.0)
                if (
                    isinstance(auth_msg, dict)
                    and auth_msg.get("type") == "auth"
                    and sc._verify_access_token(str(auth_msg.get("token", "")))
                ):
                    authenticated = True
                    await websocket.send_json({"type": "auth_ok"})
            except Exception:
                authenticated = False

        if not authenticated:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Unauthorized")
            return

    ws_lock = asyncio.Lock()
    sc._ACTIVE_WEBSOCKETS[websocket] = ws_lock

    # Periodic 15s ping heartbeat task to keep connections alive through proxies
    async def heartbeat_loop() -> None:
        try:
            while True:
                await asyncio.sleep(15)
                await sc._send_ws_json_safe(websocket, {"type": "ping", "timestamp": time.time()})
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
                await sc._send_ws_json_safe(websocket, {"type": "pong", "timestamp": time.time()})
                continue
            elif msg_type == "task_subscribe":
                tid = sanitize_identifier(str(data.get("task_id") or ""))
                if tid:
                    sc._WS_TASK_SUBS.setdefault(websocket, set()).add(tid)
                continue
            elif msg_type == "task_unsubscribe":
                subs = sc._WS_TASK_SUBS.get(websocket)
                if subs:
                    subs.discard(str(data.get("task_id") or ""))
                continue
            elif msg_type == "abort" or msg_type == "cancel":
                abort_mod = data.get("model", "")
                abort_prov = (data.get("provider") or "").lower()
                if abort_prov == "ollama" or "bielik" in abort_mod.lower():
                    await asyncio.to_thread(sc._unload_ollama_model_sync, abort_mod)
                await sc._send_ws_json_safe(
                    websocket, {"type": "done", "finish_reason": "aborted", "content": ""}
                )
                continue
            elif msg_type == "message" or "message" in data or "content" in data:
                content = data.get("content") or data.get("message") or ""
                if len(str(content)) > 32768:
                    await sc._send_ws_json_safe(
                        websocket,
                        {
                            "type": "error",
                            "error": "Chat message exceeds maximum allowed length (32768 characters).",
                        },
                    )
                    continue
                sys_prompt = data.get("system_prompt")
                if sys_prompt and len(str(sys_prompt)) > 32768:
                    await sc._send_ws_json_safe(
                        websocket,
                        {
                            "type": "error",
                            "error": "System prompt exceeds maximum allowed length (32768 characters).",
                        },
                    )
                    continue
                session = sc.default_chat_manager.get_or_create_session(
                    session_id=data.get("session_id"),
                    workspace_dir=data.get("workspace_dir", ""),
                    model=data.get("model", ""),
                    provider=data.get("provider", ""),
                    profile=data.get("profile", ""),
                    system_prompt=data.get("system_prompt"),
                )
                async with session.lock:
                    carry = ""
                    async for chunk in sc.stream_chat_turn(session, user_input=content):
                        masked_chunk, carry = mask_stream_chunk(chunk, carry)
                        await sc._send_ws_json_safe(websocket, masked_chunk)
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        sc.logger.warning("WebSocket session terminated: %s", type(exc).__name__)
    finally:
        heartbeat_task.cancel()
        sc._ACTIVE_WEBSOCKETS.pop(websocket, None)
        sc._WS_TASK_SUBS.pop(websocket, None)
