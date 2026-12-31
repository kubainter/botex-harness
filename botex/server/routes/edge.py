# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Edge bridge enrollment, token, delegation, and websocket routes."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import os
import re
import threading
import time
import unicodedata
import uuid
from contextlib import suppress
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query, Request, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel, Field

import server as botex_server
from botex import __version__ as _BOTEX_VERSION
from botex.approval import (
    TaskAbortedError,
    _mask_edge_enrollment_text,
    default_approval_manager,
    format_action_preview,
)
from botex.chat import stream_voice_chat_turn
from botex.core import work_orders
from botex.core.device_tokens import _VALID_SCOPE_PREFIXES, _normalize_scope
from botex.core.swarm_store import (
    get_workspace_drift_state,
    list_active_brief_payloads,
    list_bots,
    record_work_order_event,
    upsert_host_harnesses,
    upsert_host_workspaces,
)
from botex.events import EventKind, get_emitter
from botex.security import coerce_text, mask_secrets, sanitize_identifier
from botex.server import server_cloud as sc
from botex.server._scrub import mask_secrets_recursive

router = APIRouter()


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
            if norm_k in sc._DELEGATE_FORBIDDEN_PARAM_KEYS:
                return norm_k
            nested = sc._find_forbidden_delegate_key(v, _depth + 1)
            if nested:
                return nested
    elif isinstance(obj, list):
        for item in obj:
            nested = sc._find_forbidden_delegate_key(item, _depth + 1)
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
    forbidden = sc._find_forbidden_delegate_key(params)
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
    return sc._bounded_positive_float(
        sc._EDGE_ENROLL_TIMEOUT_S, 43200.0, sc._EDGE_ENROLL_MAX_TIMEOUT_S
    )


def _edge_enroll_retrieval_window_s() -> float:
    return sc._bounded_positive_float(
        sc._EDGE_ENROLL_RETRIEVAL_WINDOW_S, 900.0, sc._EDGE_ENROLL_MAX_RETRIEVAL_WINDOW_S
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
    credential = sc._presented_bearer_credential(request)
    if not credential:
        return sc._EDGE_ENROLL_LOCAL_REQUESTER_KEY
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
            scope_kind = sc._EDGE_ENROLL_SCOPE_KINDS.get(raw_kind.strip())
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

    ttl_raw = body.ttl_s if body.ttl_s is not None else sc._EDGE_ENROLL_MAX_TTL_S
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
    ttl_val = min(max(ttl_int, 300), sc._EDGE_ENROLL_MAX_TTL_S)

    return {
        "device_id": clean_dev,
        "workspace_id": clean_ws,
        "scopes": effective_scopes,
        "ttl_s": ttl_val,
        "label": _mask_edge_enrollment_text(coerce_text(body.label or ""), 120),
        "reason": _mask_edge_enrollment_text(coerce_text(body.reason or ""), 500),
    }


def _spawn_edge_enroll_task(coro: Any) -> asyncio.Task[Any]:
    task = sc._spawn_bg_task(coro)
    sc._EDGE_ENROLL_WORKER_TASKS.add(task)
    task.add_done_callback(sc._EDGE_ENROLL_WORKER_TASKS.discard)
    return task


def _spawn_edge_enroll_worker(enrollment_id: str) -> asyncio.Task[Any]:
    return sc._spawn_edge_enroll_task(sc._run_edge_enroll_worker(enrollment_id))


async def _expire_edge_enroll_token_slot(enrollment_id: str, expires_at: float) -> None:
    await asyncio.sleep(max(0.0, expires_at - time.time()))
    with sc._ENROLL_REQUESTS_LOCK:
        rec = sc._ENROLL_REQUESTS.get(enrollment_id)
        slot = rec.get("_token_slot") if rec is not None else None
        if (
            rec is not None
            and isinstance(slot, dict)
            and float(slot.get("expires_at") or 0.0) <= time.time()
        ):
            rec["_token_slot"] = None


async def _cancel_edge_enroll_workers() -> None:
    tasks = [task for task in list(sc._EDGE_ENROLL_WORKER_TASKS) if not task.done()]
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
    with sc._ENROLL_REQUESTS_LOCK:
        rec = sc._ENROLL_REQUESTS.get(enrollment_id)
        if rec is None or rec.get("status") != "pending":
            return
        rec["status"] = terminal_status
        rec["resolved_at"] = time.time()
        if error:
            rec["error"] = error


async def _run_edge_enroll_worker(enrollment_id: str) -> None:
    task_id = f"enroll_{enrollment_id}"
    try:
        with sc._ENROLL_REQUESTS_LOCK:
            rec = sc._ENROLL_REQUESTS.get(enrollment_id)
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
                timeout=sc._edge_enroll_timeout_s(),
            )
        except TaskAbortedError:
            sc._mark_edge_enrollment_terminal(enrollment_id, "failed")
            return

        if not approved:
            action_id = ""
            with sc._ENROLL_REQUESTS_LOCK:
                current = sc._ENROLL_REQUESTS.get(enrollment_id)
                if current is not None:
                    action_id = str(current.get("action_id") or "")
            if not action_id:
                actions = default_approval_manager.get_actions_for_task(task_id)
                action_id = str(actions[0].get("action_id") or "") if actions else ""
            action = default_approval_manager.get_action(action_id) if action_id else None
            decision_reason = str((action or {}).get("decision_reason") or "").lower()
            terminal = "expired" if "timed out" in decision_reason else "rejected"
            sc._mark_edge_enrollment_terminal(enrollment_id, terminal)
            return

        try:
            raw_credential, _token_record = await asyncio.to_thread(
                lambda: sc._edge_token_store().issue_token(
                    device_id,
                    workspace_id,
                    scopes=scopes,
                    ttl_s=ttl_s,
                    label=label,
                )
            )
        except ValueError as exc:
            sc._mark_edge_enrollment_terminal(
                enrollment_id,
                "failed",
                error=_mask_edge_enrollment_text(coerce_text(str(exc)), 200),
            )
            return
        except Exception:
            sc.logger.warning("edge enrollment token mint failed")
            sc._mark_edge_enrollment_terminal(enrollment_id, "failed", error="token mint failed")
            return

        expires_at = time.time() + sc._edge_enroll_retrieval_window_s()
        slot_installed = False
        with sc._ENROLL_REQUESTS_LOCK:
            current = sc._ENROLL_REQUESTS.get(enrollment_id)
            if current is not None and current.get("status") == "pending":
                # The minted credential is confined to this volatile one-time slot: it must
                # never enter logs, exceptions, vault/memory writes, broadcasts, or approvals.
                current["_token_slot"] = {"token": raw_credential, "expires_at": expires_at}
                current["status"] = "approved"
                current["resolved_at"] = time.time()
                slot_installed = True
        if slot_installed:
            sc._spawn_edge_enroll_task(sc._expire_edge_enroll_token_slot(enrollment_id, expires_at))
    except asyncio.CancelledError:
        sc._mark_edge_enrollment_terminal(enrollment_id, "failed")
        raise
    except Exception:
        sc.logger.warning("edge enrollment worker failed")
        sc._mark_edge_enrollment_terminal(enrollment_id, "failed")


@router.post("/api/edge/enroll-requests", status_code=status.HTTP_201_CREATED)
async def create_edge_enroll_request(body: EdgeEnrollRequest, request: Request) -> Dict[str, Any]:
    """Create an operator-mediated enrollment request without blocking on the decision."""
    principal = str(request.scope.get("botex_principal") or "")
    if principal not in {"agent", "operator"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Bearer principal required.",
        )
    validated = sc._validate_enroll_request(body)
    requester_key = sc._edge_enroll_requester_key(request)
    origin = sc._request_origin(request)
    requested_by = _mask_edge_enrollment_text(origin if origin != "cloud_api" else principal, 96)
    enrollment_id = uuid.uuid4().hex[:12]
    now = time.time()

    with sc._ENROLL_REQUESTS_LOCK:
        existing_id = ""
        pending_count = 0
        for existing in sc._ENROLL_REQUESTS.values():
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
        if pending_count >= sc._EDGE_ENROLL_MAX_PENDING_PER_PRINCIPAL:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many pending Edge enrollment requests for this principal.",
            )
        sc._ENROLL_REQUESTS[enrollment_id] = {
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
    worker = sc._spawn_edge_enroll_worker(enrollment_id)
    action_id = await sc._wait_for_edge_enroll_action_id(task_id)
    if not action_id:
        worker.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await worker
        sc._mark_edge_enrollment_terminal(enrollment_id, "failed")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to register Edge enrollment approval.",
        )
    with sc._ENROLL_REQUESTS_LOCK:
        current = sc._ENROLL_REQUESTS.get(enrollment_id)
        if current is not None:
            current["action_id"] = action_id
            current["_worker_task"] = worker
    return {
        "ok": True,
        "enrollment_id": enrollment_id,
        "action_id": action_id,
        "status": "pending",
    }


@router.get("/api/edge/enroll-requests/{enrollment_id}")
async def get_edge_enroll_request(enrollment_id: str, request: Request) -> Dict[str, Any]:
    """Read enrollment status; the requester alone can retrieve the one-time token slot."""
    clean_id = sanitize_identifier(enrollment_id)
    if not clean_id or clean_id != str(enrollment_id or "").strip():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Enrollment not found.")
    principal = str(request.scope.get("botex_principal") or "")
    if principal not in {"agent", "operator"}:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Enrollment not found.")

    credential = sc._presented_bearer_credential(request)
    requester_key = sc._edge_enroll_requester_key(request)
    operator_bearer = principal == "operator" and bool(credential)
    now = time.time()
    token_value = ""
    token_available = False

    with sc._ENROLL_REQUESTS_LOCK:
        rec = sc._ENROLL_REQUESTS.get(clean_id)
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


@router.post("/api/edge/tokens", status_code=status.HTTP_201_CREATED)
async def issue_edge_token(body: EdgeTokenIssueRequest, request: Request) -> Dict[str, Any]:
    """Issue a scoped per-device bearer token; only the SHA-256 hash is persisted."""
    sc._require_operator_api_principal(request)
    store = sc._edge_token_store()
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


@router.post("/api/edge/tokens/upgrade")
async def upgrade_edge_token(body: EdgeTokenUpgradeRequest, request: Request) -> Dict[str, Any]:
    """Atomically issue an upgraded token (incl. ``delegate_local:<ws>``) and revoke prior JTIs."""
    sc._require_operator_api_principal(request)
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

    store = sc._edge_token_store()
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
        disconnected += await sc._close_sessions_for_jti(old_jti)

    return {
        "ok": True,
        "token": raw_credential,
        "record": rec.to_public_dict(),
        "revoked_jtis": revoked_jtis,
        "disconnected_sessions": disconnected,
    }


@router.get("/api/edge/tokens")
async def list_edge_tokens(
    request: Request, include_revoked: bool = Query(default=True)
) -> Dict[str, Any]:
    """List per-device tokens without exposing hashes or secrets."""
    sc._require_operator_api_principal(request)
    store = sc._edge_token_store()
    return {"ok": True, "tokens": store.list_tokens(include_revoked=include_revoked)}


@router.delete("/api/edge/tokens/{jti}")
async def revoke_edge_token(jti: str, request: Request) -> Dict[str, Any]:
    """Revoke a device token by JTI and disconnect matching active WSS edge sessions."""
    sc._require_operator_api_principal(request)
    clean_jti = sanitize_identifier(jti)
    if not clean_jti:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid token jti format.",
        )
    store = sc._edge_token_store()
    existed = store.revoke_token(clean_jti)
    disconnected = await sc._close_sessions_for_jti(clean_jti)
    return {
        "ok": True,
        "jti": clean_jti,
        "revoked": True,
        "existed": existed,
        "disconnected_sessions": disconnected,
    }


@router.get("/api/edge/devices")
async def list_edge_devices() -> Dict[str, Any]:
    """Return active edge devices and any interrupted checkpoints detected at startup."""
    return {
        "ok": True,
        "devices": [sess.to_public_dict() for sess in sc._EDGE_SESSIONS.values()],
        "interrupted_tasks": list(sc._INTERRUPTED_INFLIGHT_TASKS),
    }


def _resolve_target_edge_session(device_id: str, workspace_id: str) -> Optional[sc._EdgeSession]:
    dev = coerce_text(mask_secrets(str(device_id or ""))).strip()
    ws = coerce_text(mask_secrets(str(workspace_id or ""))).strip()
    if dev and ws:
        return sc._EDGE_SESSIONS.get(f"{dev}:{ws}")
    if ws:
        return sc._resolve_edge_session(ws)
    if dev:
        matches = [s for s in sc._EDGE_SESSIONS.values() if s.device_id == dev]
        matches.sort(key=lambda s: s.last_seen_at, reverse=True)
        return matches[0] if matches else None
    return None


async def _run_edge_delegate_worker(
    task_id: str,
    sess: sc._EdgeSession,
    skill_name: str,
    expected_sha: str,
    params: Dict[str, Any],
    needs_approval: bool,
    human_task: str,
) -> None:
    entry = sc._TASKS[task_id]
    em = get_emitter(task_id)
    pump = asyncio.create_task(sc._task_event_pump(task_id, em))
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

        if not sess.is_live() or sc._edge_token_store().is_revoked(sess.token_record.jti):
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
        await asyncio.to_thread(sc._save_task_persistent, task_id, entry, "")
        await asyncio.sleep(0.05)
        pump.cancel()


@router.post("/api/edge/delegate", status_code=status.HTTP_202_ACCEPTED)
async def delegate_to_edge_device(body: EdgeDelegateRequest) -> Dict[str, Any]:
    """Queue a digest-pinned, scope-checked skill delegation to a live edge device."""
    botex_server._cleanup_tasks()
    max_queued = int(botex_server.load_config().get("engine", {}).get("max_queued_tasks", 32))
    active_count = sum(entry.get("status") in {"QUEUED", "RUNNING"} for entry in sc._TASKS.values())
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
    safe_params = sc._validate_delegate_params_safe(body.params)

    sess = sc._resolve_target_edge_session(body.device_id, body.workspace_id)
    if sess is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Target edge device session not connected.",
        )
    if not sess.is_live() or sc._edge_token_store().is_revoked(sess.token_record.jti):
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
    if not sc._SHA256_HEX_RE.match(policy_sha):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Skill '{clean_skill}' lacks a valid SHA-256 digest pin.",
        )
    req_sha = str(body.sha256 or "").strip().lower()
    # Malformed (incl. non-ASCII) digests must fail as mismatches, not crash
    # compare_digest with TypeError -> 500.
    if req_sha and (
        not sc._SHA256_HEX_RE.fullmatch(req_sha) or not hmac.compare_digest(req_sha, policy_sha)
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
    sc._TASKS[task_id] = entry
    await asyncio.to_thread(sc._save_task_persistent, task_id, entry, "")
    worker = asyncio.create_task(
        sc._run_edge_delegate_worker(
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
        or len(clean) > sc._EDGE_ORDER_BASE_REF_MAX_CHARS
        or clean.startswith("-")
        or any(ch.isspace() or ord(ch) < 32 for ch in clean)
        or any(token in clean for token in forbidden)
    ):
        return ""
    return clean


def _edge_session_workspace_ids(session: sc._EdgeSession) -> set[str]:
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
    session: sc._EdgeSession,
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
    session: sc._EdgeSession,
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
        await sc._send_edge_assistant_chat_error(
            session, "", "invalid_scope", "request_id is required"
        )
        return None
    expected_scope = f"assistant:{workspace_id}"
    if (
        not workspace_id
        or scope != expected_scope
        or workspace_id not in sc._edge_session_workspace_ids(session)
    ):
        await sc._send_edge_assistant_chat_error(
            session,
            request_id,
            "invalid_scope",
            "scope must match assistant:<workspace_id> for a registered edge workspace",
        )
        return None
    if not text.strip():
        await sc._send_edge_assistant_chat_error(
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
                    await sc._send_edge_assistant_chat_error(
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
                await sc._send_edge_assistant_chat_error(
                    session,
                    request_id,
                    "voice_chat_failed",
                    "voice chat stream ended without a terminal event",
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            sc.logger.debug("edge assistant chat task failed", exc_info=True)
            detail = mask_secrets(str(exc))[:240] or "voice chat execution failed"
            try:
                await sc._send_edge_assistant_chat_error(
                    session, request_id, "voice_chat_failed", detail
                )
            except Exception:
                sc.logger.debug("edge assistant chat error delivery failed", exc_info=True)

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


async def _register_edge_work_order(
    session: sc._EdgeSession, frame: Dict[str, Any]
) -> Dict[str, Any]:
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
            "action": sc._EDGE_REGISTER_ACTION,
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
            or len(raw_goal) > sc._EDGE_ORDER_GOAL_MAX_CHARS
        ):
            return _reply(False, "invalid_goal")
        goal = coerce_text(mask_secrets(raw_goal)).strip()

        raw_mode = frame.get("mode_request")
        mode = (
            sc._EDGE_ORDER_MODES.get(raw_mode.strip().lower(), "")
            if isinstance(raw_mode, str)
            else ""
        )
        if not mode:
            return _reply(False, "invalid_mode_request")

        raw_harness = frame.get("target_harness")
        if raw_harness is None or raw_harness == "":
            target_harness = ""
        else:
            target_harness = (
                sc._sanitize_harness_spec(raw_harness) if isinstance(raw_harness, str) else ""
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
                mapped_h = sc._EDGE_ORDER_HARNESSES.get(str(h_name or "").strip().lower(), "")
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
            if policy_chars > sc._EDGE_ORDER_POLICY_MAX_CHARS:
                return _reply(False, "invalid_handoff_policy")

        verify_text: Optional[str] = None
        if "verify" in frame:
            raw_verify = frame.get("verify")
            if (
                not isinstance(raw_verify, str)
                or not raw_verify.strip()
                or len(raw_verify) > sc._EDGE_ORDER_VERIFY_MAX_CHARS
            ):
                return _reply(False, "invalid_verify")
            verify_text = coerce_text(mask_secrets(raw_verify)).strip()
            if not verify_text or len(verify_text) > sc._EDGE_ORDER_VERIFY_MAX_CHARS:
                return _reply(False, "invalid_verify")

        scope_values: Optional[List[str]] = None
        if "scope" in frame:
            raw_scope = frame.get("scope")
            if not isinstance(raw_scope, list) or len(raw_scope) > sc._EDGE_ORDER_SCOPE_MAX_ITEMS:
                return _reply(False, "invalid_scope")
            scope_values = []
            for item in raw_scope:
                text = item.strip() if isinstance(item, str) else ""
                clean_scope_item = sanitize_identifier(text)
                if (
                    not text
                    or len(text) > sc._EDGE_ORDER_SCOPE_ITEM_MAX_CHARS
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
                or len(text) > sc._EDGE_ORDER_BOT_SLUG_MAX_CHARS
                or not clean_bot_slug
                or clean_bot_slug != text
            ):
                return _reply(False, "invalid_bot_slug")
            bot_slug_value = clean_bot_slug

        base_ref_value: Optional[str] = None
        if "base_ref" in frame:
            base_ref_value = sc._sanitize_edge_git_ref(frame.get("base_ref"))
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
            res = await asyncio.to_thread(sc.create_work_order, order_payload)
        except Exception:
            sc.logger.warning("register_work_order failed order=%s", clean_order, exc_info=True)
            return _reply(False, "registration_failed")
        if not res.get("ok"):
            error = "order_exists" if res.get("error") == "ORDER_EXISTS" else "registration_failed"
            sc.logger.warning("register_work_order rejected order=%s error=%s", clean_order, error)
            return _reply(False, error)
    except Exception:
        # A registration bug must never take the long-lived edge session down.
        sc.logger.warning("register_work_order crashed order=%s", clean_order, exc_info=True)
        return _reply(False, "registration_failed")

    sc._broadcast_swarm_event(
        "work_order_update",
        {
            "order_id": res.get("order_id"),
            "status": res.get("status"),
            "epoch": res.get("epoch"),
            "order": res,
        },
    )
    return _reply(True, status=res.get("status"), epoch=res.get("epoch"))


@router.websocket("/api/edge/ws")
async def edge_bridge_websocket(websocket: WebSocket) -> None:
    """Bidirectional compressed WSS channel connecting outbound ``botex edge`` runners."""
    allowed, _ = sc._GATEWAY_RATE_LIMITER.check_allow(
        sc._extract_client_ip_from_scope(websocket.scope)
    )
    if not allowed:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Rate limit exceeded")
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
    store = sc._edge_token_store()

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

    session = sc._EdgeSession(
        websocket=websocket,
        token_record=rec,
        device_id=hello_dev,
        workspace_id=hello_ws,
        capabilities=dict(hello.get("capabilities") or {}),
        protocol_version=str(hello.get("protocol_version") or "1.0")[:16],
        client_version=str(hello.get("client_version") or "")[:32],
    )
    prev = sc._EDGE_SESSIONS.get(session.session_key)
    if prev is not None and prev is not session:
        prev.fail_all_pending("Superseded by newer edge connection")
        with suppress(Exception):
            await prev.websocket.close(code=1000, reason="Superseded")
    sc._EDGE_SESSIONS[session.session_key] = session
    session.start_qos_sender()
    sc._schedule_reconnect_redispatch(session.device_id, session.workspace_id)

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
                sc.logger.debug("Failed ingesting hello harness inventory", exc_info=True)
            else:
                sc._broadcast_swarm_event(
                    "host_harness_update",
                    {
                        "host_id": session.device_id,
                        "harnesses": stored_hello_harnesses,
                        "last_seen": hello.get("last_seen"),
                    },
                )
        hello_workspaces = hello.get("workspaces_manifest")
        if isinstance(hello_workspaces, list):
            cleaned_hello_ws = sc._sanitize_workspaces_manifest(hello_workspaces)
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
                sc.logger.debug("Failed ingesting hello workspaces manifest", exc_info=True)
            else:
                sc._broadcast_swarm_event(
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
            "heartbeat_s": int(sc._EDGE_PING_INTERVAL_S),
        }
        try:
            drift_state = await asyncio.to_thread(
                get_workspace_drift_state, session.device_id, session.workspace_id
            )
            if isinstance(drift_state, dict) and drift_state.get("last_reconciled_sha"):
                hello_ack_frame["drift_baseline_sha"] = str(drift_state["last_reconciled_sha"])
        except Exception:
            sc.logger.debug("Failed loading drift_baseline_sha for hello_ack", exc_info=True)
        preload_swarm_brief: Optional[Dict[str, Any]] = None
        try:
            preload_swarm_brief = await asyncio.to_thread(sc._build_swarm_brief_payload)
            if isinstance(preload_swarm_brief, dict):
                hello_ack_frame["swarm_brief"] = preload_swarm_brief
        except Exception:
            sc.logger.debug("Failed building swarm_brief preload for hello_ack", exc_info=True)
        await session.send_frame(hello_ack_frame)
        try:
            await sc.deliver_pending_host_fences(session)
        except Exception:
            sc.logger.debug("Failed delivering pending host fences after hello_ack", exc_info=True)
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
            sc.logger.debug("Failed sending initial brief_sync after hello_ack", exc_info=True)
        while True:
            if store.is_revoked(rec.jti):
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Token revoked")
                break
            try:
                frame = await asyncio.wait_for(
                    websocket.receive_json(), timeout=sc._EDGE_PING_INTERVAL_S
                )
            except asyncio.TimeoutError:
                # Liveness deadline: a silent-but-open connection (suspended
                # laptop, half-dead TCP) must not hold a session slot forever.
                # 1001 (not 1008) so a resuming edge reconnects instead of
                # treating this as a permanent token failure.
                if time.time() - session.last_seen_at > 2 * sc._EDGE_PING_INTERVAL_S:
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
                        sc.logger.debug(
                            "Failed ingesting heartbeat harness inventory", exc_info=True
                        )
                    else:
                        sc._broadcast_swarm_event(
                            "host_harness_update",
                            {
                                "host_id": session.device_id,
                                "harnesses": stored_hb_harnesses,
                                "last_seen": frame.get("last_seen"),
                            },
                        )
                hb_workspaces = frame.get("workspaces_manifest")
                if isinstance(hb_workspaces, list):
                    cleaned_hb_ws = sc._sanitize_workspaces_manifest(hb_workspaces)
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
                        sc.logger.debug(
                            "Failed ingesting heartbeat workspaces manifest", exc_info=True
                        )
                    else:
                        sc._broadcast_swarm_event(
                            "host_workspaces_update",
                            {
                                "host_id": session.device_id,
                                "workspaces": stored_hb_ws,
                                "last_seen": frame.get("last_seen"),
                            },
                        )
            elif ftype == "workspace_drift":
                drift_ack = await sc._handle_edge_workspace_drift_frame(session, frame)
                await session.send_frame(drift_ack, priority=0)
            elif ftype == "assistant_chat_req":
                await sc._handle_edge_assistant_chat_frame(session, frame)
            elif ftype == "swarm_watch_policy_req":
                req_id = str(frame.get("request_id") or "").strip()
                action = str(frame.get("action") or "get").strip().lower()
                patch = frame.get("policy") if isinstance(frame.get("policy"), dict) else {}
                if action == "set":
                    pol = sc.save_swarm_watch_policy(patch)
                else:
                    pol = sc.get_swarm_watch_policy()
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
                    await sc._register_edge_work_order(session, frame), priority=0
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
                        existing_order = await asyncio.to_thread(sc.get_work_order, ev_order_id)
                    except Exception:
                        sc.logger.warning(
                            "Failed loading work order for event order=%s",
                            ev_order_id,
                            exc_info=True,
                        )
                        continue
                    if not isinstance(existing_order, dict):
                        # Cloud is the lifecycle authority: an order absent from
                        # ``work_orders`` has no owner to fence, so its events are
                        # rejected instead of being persisted as unfenceable orphans.
                        sc.logger.warning(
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
                        sc.logger.warning(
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
                        sc.logger.debug("Failed recording work_order_event", exc_info=True)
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
                        sc._broadcast_swarm_event("work_order_event", masked_event)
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
        sc.logger.debug("Edge websocket disconnected unexpectedly", exc_info=True)
    finally:
        for assistant_task in list(getattr(session, "assistant_chat_tasks", set()) or set()):
            assistant_task.cancel()
        await session.stop_qos_sender()
        session.fail_all_pending("Edge connection closed")
        if sc._EDGE_SESSIONS.get(session.session_key) is session:
            sc._EDGE_SESSIONS.pop(session.session_key, None)
