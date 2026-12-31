# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""
BoteX Edge Runner
=================
Thin outbound WSS bridge: the edge dials out to the Cloud Gateway
(``wss://…/api/edge/ws``) and executes workspace tool calls on its own
filesystem — no inbound listener, no file sync, no provider keys.

Security posture (fail-closed):
- ``edge_caps`` is the local ceiling: cloud frames can narrow it, never widen it.
- Every path argument is jailed inside ``workspace_root`` via
  ``resolve_safe_path`` (``..`` traversal and symlink escapes are rejected
  before any tool runs).
- All outbound strings pass ``mask_secrets``/``coerce_text`` before
  ``json.dumps``; the bearer token never reaches logs or result payloads.
- Duplicate ``call_id`` deliveries after reconnect are answered from the
  idempotency ring so mutations never execute twice.
- ``delegate_skill`` frames run only operator-pinned skills from the opt-in
  ``delegation`` section of ``edge_caps.json`` (disabled by default).
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import os
import random
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from botex import __version__
from botex.edge.delegation import EdgeDelegationHandler, EdgeDelegationPolicy
from botex.edge.host_os_driver import (
    WindowsJobGuard,
    cancel_process_tree,
    default_swarm_home,
    fence_local_epoch,
    kill_posix_process_group,
    pdeathsig_preexec,
)
from botex.edge.verify_gate import (
    build_isolated_verify_env,
    collect_host_diff_for_taint,
    match_verify_allowlist,
    parse_verify_command,
    redact_host_paths,
    resolve_pinned_executable,
    scan_test_taint,
)
from botex.tools.exec_tools import GIT_READ_LIFTED_DENY_ARGS, git_only_allowlist, run_command
from botex.tools.file_tools import (
    create_file,
    delete_file,
    get_file_outline,
    list_dir,
    move_file,
    read_file,
    read_file_lines,
)
from botex.tools.patch_engine import apply_patch, snapshot_manager
from botex.tools.security import (
    SecurityError,
    coerce_text,
    mask_secrets,
    resolve_safe_path,
    sanitize_identifier,
)

try:
    from botex.server.config import load_config as _load_config
except (ImportError, ValueError):  # standalone edge installs may lack server cfg
    _load_config = None

_LOG = logging.getLogger("botex.edge")

# Extracted submodules (Plan 142): every moved symbol is rebound here so
# imports and monkeypatching on ``botex.edge.runner`` keep working.
from botex.edge import brief_cache as _brief_cache
from botex.edge import host_daemon as _host_daemon
from botex.edge import loopback as _loopback
from botex.edge import output_ring as _output_ring

_atomic_write_swarm_cache_file = _brief_cache._atomic_write_swarm_cache_file
_brief_meta_field = _brief_cache._brief_meta_field
_parse_local_bot_brief = _brief_cache._parse_local_bot_brief
_render_local_swarm_brief_md = _brief_cache._render_local_swarm_brief_md
_swarm_brief_has_state = _brief_cache._swarm_brief_has_state
get_local_bot_briefs_dir = _brief_cache.get_local_bot_briefs_dir
get_local_swarm_cache_dir = _brief_cache.get_local_swarm_cache_dir
read_local_bot_briefs = _brief_cache.read_local_bot_briefs
write_local_bot_brief = _brief_cache.write_local_bot_brief
write_local_swarm_brief = _brief_cache.write_local_swarm_brief

EdgeHostDaemon = _host_daemon.EdgeHostDaemon

EdgeOutboxBuffer = _loopback.EdgeOutboxBuffer
_OUTBOX_MAX_LINES = _loopback._OUTBOX_MAX_LINES
_PENDING_LOOPBACK_SPOOL_MAX_ENTRIES = _loopback._PENDING_LOOPBACK_SPOOL_MAX_ENTRIES
_PENDING_LOOPBACK_SPOOL_TTL_S = _loopback._PENDING_LOOPBACK_SPOOL_TTL_S
_PID_CTIME_TOLERANCE_S = _loopback._PID_CTIME_TOLERANCE_S
_PROCESS_QUERY_LIMITED_INFORMATION = _loopback._PROCESS_QUERY_LIMITED_INFORMATION
_SCRUB_ENV_EXACT = _loopback._SCRUB_ENV_EXACT
_SCRUB_ENV_PREFIXES = _loopback._SCRUB_ENV_PREFIXES
_loopback_host_allowed = _loopback._loopback_host_allowed
_pending_loopback_expired = _loopback._pending_loopback_expired
_pending_loopback_spool = _loopback._pending_loopback_spool
_pid_create_time = _loopback._pid_create_time
_probe_loopback_state_file = _loopback._probe_loopback_state_file
_procfs_pid_create_time = _loopback._procfs_pid_create_time
_read_and_auth_loopback_request = _loopback._read_and_auth_loopback_request
_read_pending_loopback_orders = _loopback._read_pending_loopback_orders
_scrubbed_child_env = _loopback._scrubbed_child_env
_spool_pending_loopback_order = _loopback._spool_pending_loopback_order
_win_pid_create_time = _loopback._win_pid_create_time
_write_loopback_http_response = _loopback._write_loopback_http_response
async_probe_edge_daemon_loopback = _loopback.async_probe_edge_daemon_loopback
attach_or_spawn_edge_daemon = _loopback.attach_or_spawn_edge_daemon
probe_edge_daemon_loopback = _loopback.probe_edge_daemon_loopback

EdgeActiveOrdersStore = _output_ring.EdgeActiveOrdersStore
_OUTPUT_RING_MAX_BYTES = _output_ring._OUTPUT_RING_MAX_BYTES
_OUTPUT_TAIL_MAX_BYTES = _output_ring._OUTPUT_TAIL_MAX_BYTES
_OUTPUT_TAIL_MAX_LINES = _output_ring._OUTPUT_TAIL_MAX_LINES
_OutputRing = _output_ring._OutputRing
_atomic_write_json_0600 = _output_ring._atomic_write_json_0600
_cleanup_order_worktree = _output_ring._cleanup_order_worktree
_drain_stream = _output_ring._drain_stream
_join_drainers = _output_ring._join_drainers
_reconcile_orphan_worktrees = _output_ring._reconcile_orphan_worktrees
_tail_from_rings = _output_ring._tail_from_rings
_worktree_is_dirty = _output_ring._worktree_is_dirty


PROTOCOL_VERSION = "1.0"

DEFAULT_ALLOWED_TOOLS = frozenset(
    {
        "get_file_outline",
        "read_file_lines",
        "read_file",
        "list_dir",
        "apply_patch",
        "create_file",
    }
)

# Tools the runner can dispatch at all — the allowed_tools ceiling can only
# select a subset of these.
EDGE_TOOL_NAMES = frozenset(
    {
        "get_file_outline",
        "read_file_lines",
        "read_file",
        "list_dir",
        "apply_patch",
        "create_file",
        "delete_file",
        "move_file",
        "run_command",
        "edge_stat_and_hash",
        "edge_verify",
        "edge_rollback",
    }
)

# Network tools are never executed on the edge, even if a crafted
# edge_caps.json whitelists them — the edge only has an outbound control
# channel, so a fetched page would become an uncontrolled exfil path.
EDGE_NEVER_TOOLS = frozenset({"read_url", "fetch_url"})

_DESTRUCTIVE_TOOLS = frozenset({"delete_file", "move_file"})
_DIGEST_TOOLS = frozenset({"read_file", "read_file_lines"})
_PATH_ARG_KEYS = ("path", "src_path", "dst_path")
_TRUNCATED_MARKER = "\n[truncated on edge]"
_EDGE_HASH_CHUNK_BYTES = 64 * 1024
_EDGE_HASH_MAX_BYTES = 64 * 1024 * 1024


def _is_link_or_reparse(st: os.stat_result) -> bool:
    return bool(
        stat.S_ISLNK(st.st_mode)
        or (
            getattr(st, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        )
    )


def _stat_one_workspace_path(workspace_root: str | Path, rel_path: str) -> Dict[str, Any]:
    root_real = os.path.realpath(str(workspace_root))
    raw_rel = str(rel_path or "").replace("\\", "/")
    if not raw_rel or raw_rel in (".", "./"):
        parts: list[str] = []
    else:
        parts = [part for part in raw_rel.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        return {
            "exists": False,
            "is_regular": False,
            "reparse_or_link": True,
            "sha256": None,
            "error": "path traversal",
        }

    current = root_real
    try:
        for part in parts:
            current = os.path.join(current, part)
            st = os.lstat(current)
            if _is_link_or_reparse(st):
                return {
                    "exists": True,
                    "is_regular": False,
                    "reparse_or_link": True,
                    "sha256": None,
                }
            if part != parts[-1] and not stat.S_ISDIR(st.st_mode):
                return {
                    "exists": True,
                    "is_regular": False,
                    "reparse_or_link": False,
                    "sha256": None,
                }
    except FileNotFoundError:
        return {"exists": False, "is_regular": False, "reparse_or_link": False, "sha256": None}
    except OSError as exc:
        return {
            "exists": False,
            "is_regular": False,
            "reparse_or_link": False,
            "sha256": None,
            "error": type(exc).__name__,
        }

    if not parts:
        return {"exists": True, "is_regular": False, "reparse_or_link": False, "sha256": None}
    try:
        st = os.lstat(current)
    except FileNotFoundError:
        return {"exists": False, "is_regular": False, "reparse_or_link": False, "sha256": None}
    if not stat.S_ISREG(st.st_mode):
        return {"exists": True, "is_regular": False, "reparse_or_link": False, "sha256": None}
    if int(st.st_size) > _EDGE_HASH_MAX_BYTES:
        return {
            "exists": True,
            "is_regular": True,
            "reparse_or_link": False,
            "sha256": None,
            "oversize": True,
            "size": int(st.st_size),
        }
    digest = hashlib.sha256()
    try:
        with open(current, "rb") as fh:
            while True:
                chunk = fh.read(_EDGE_HASH_CHUNK_BYTES)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError as exc:
        return {
            "exists": True,
            "is_regular": True,
            "reparse_or_link": False,
            "sha256": None,
            "error": type(exc).__name__,
        }
    return {
        "exists": True,
        "is_regular": True,
        "reparse_or_link": False,
        "sha256": digest.hexdigest(),
        "size": int(st.st_size),
    }


def edge_stat_and_hash_workspace_paths(
    workspace_root: str | Path, paths: list[str]
) -> Dict[str, Any]:
    """Read-only lstat+SHA-256 probe used for Cloud-anchored rollback attestation."""
    if not isinstance(paths, list) or len(paths) > 512:
        return {"ok": False, "error": "paths must be a list of at most 512 relative paths"}
    cleaned: list[str] = []
    for raw in paths:
        rel = str(raw or "").replace("\\", "/").strip()
        if not rel or len(rel) > 512:
            return {"ok": False, "error": "invalid relative path"}
        cleaned.append(rel)
    results = {rel: _stat_one_workspace_path(workspace_root, rel) for rel in cleaned}
    out: Dict[str, Any] = {"ok": True, "results": results}
    if len(cleaned) == 1:
        out.update(results[cleaned[0]])
    return out


def _validate_edge_server_url(server_url: str) -> str:
    """Reject plaintext ws:// for any non-loopback host (fail-closed)."""
    url = str(server_url or "").strip()
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "wss" and parsed.hostname:
        return url
    if parsed.scheme == "ws" and parsed.hostname in ("127.0.0.1", "localhost", "::1"):
        return url
    raise ValueError(
        "Edge server URL must be wss://<host>/api/edge/ws "
        "(ws:// is allowed only for loopback hosts)."
    )


_IDEM_MAXLEN = 256
_IDEM_TTL_S = 600.0

QOS_PRIORITY_CONTROL = 0
QOS_PRIORITY_DATA = 1

TYPED_CONTROL_FRAME_TYPES = frozenset(
    {
        "harness_pause",
        "harness_resume",
        "harness_cancel_task",
        "dispatch_work_order",
    }
)
CLOUD_CONTROL_FRAME_TYPES = TYPED_CONTROL_FRAME_TYPES

LOOPBACK_CONTROL_ALLOWLIST = frozenset(
    {
        "lease_heartbeat",
        "fence_ack",
        "ping",
        "harness_pause",
        "harness_resume",
        "harness_cancel_task",
    }
)

CONTROL_LANE_FRAME_TYPES = frozenset(
    {
        "fence_epoch",
        "fence_ack",
        "heartbeat",
        "ping",
        "pong",
        "brief_sync",
        "hello",
        "hello_ack",
        "control_ack",
        "control_nack",
        "work_order_event",
        "verify_progress",
        "workspace_drift",
        "workspace_drift_ack",
        *TYPED_CONTROL_FRAME_TYPES,
    }
)


MAX_ENROLLED_WORKSPACES = 8

_DISPATCH_WORK_ORDER_TYPE = "dispatch_work_order"
_WORK_ORDER_EVENT_TYPE = "work_order_event"


# Loopback POST /orders ceiling for non-local_admin workspaces (F7).
_ORDERS_ALLOWED_MODES = frozenset({"readonly", "plan"})
_ORDERS_PAID_KEYS = frozenset({"allow_expensive", "paid", "provider"})
# Bound on per-key asyncio.Lock entries for concurrent /orders idempotency.
_ORDERS_IDEM_LOCK_MAX = 256

# Voice Conversation Lane (Plan 070): chat turns ride the Control Lane of the
# live WSS session and are never spooled — a down tunnel fails the turn now.
_ASSISTANT_CHAT_REQ_TYPE = "assistant_chat_req"
_ASSISTANT_CHAT_FRAME_TYPES = frozenset(
    {
        "assistant_chat_delta",
        "assistant_chat_done",
        "assistant_chat_error",
        "swarm_watch_event",
        "swarm_watch_policy",
        "swarm_watch_policy_res",
    }
)
_SWARM_WATCH_QUEUE_MAX = 64
_SWARM_WATCH_SSE_HEARTBEAT_S = 15.0
_SWARM_WATCH_POLICY_TIMEOUT_S = 10.0
_ASSISTANT_PROFILE = "voice_readonly"
_ASSISTANT_DEFAULT_LOCALE = "pl-PL"
_ASSISTANT_LOCALE_RE = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*")
_ASSISTANT_CHAT_TIMEOUT_S = 25.0
_ASSISTANT_OFFLINE_REPLY: Dict[str, Any] = {
    "ok": False,
    "error": "offline",
    "offline": True,
    "detail": "Edge WSS tunnel is disconnected; voice conversation turns are not queued offline.",
}
_VOICE_TURN_AUDIT_FILENAME = "voice_chat_turns.jsonl"


def frame_qos_priority(frame: Dict[str, Any]) -> int:
    """Return QoS lane priority: 0 for Control Lane, 1 for Data Plane."""
    ftype = str((frame or {}).get("type") or "").strip().lower()
    if ftype in CONTROL_LANE_FRAME_TYPES:
        return QOS_PRIORITY_CONTROL
    return QOS_PRIORITY_DATA


def _version_tuple(value: Any) -> Tuple[int, ...]:
    parts = [int(p) for p in re.findall(r"\d+", str(value))[:4]]
    return tuple(parts)


def _connect_headers_kwargs(connect_fn: Any, headers: Dict[str, str]) -> Dict[str, Any]:
    """websockets>=14 renamed ``extra_headers`` to ``additional_headers``;
    the declared floor is websockets>=12, so pick whichever kwarg exists."""
    try:
        params = inspect.signature(connect_fn).parameters
    except (TypeError, ValueError):
        params = {}
    key = "additional_headers" if "additional_headers" in params else "extra_headers"
    return {key: headers}


def _err(message: str) -> Dict[str, Any]:
    return {"ok": False, "error": message}


def _mask_recursive(value: Any) -> Any:
    if isinstance(value, str):
        return coerce_text(mask_secrets(value))
    if isinstance(value, dict):
        return {k: _mask_recursive(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_mask_recursive(v) for v in value]
    return value


_EDGE_VERIFY_SCHEMA_VERSION = 1
_EDGE_VERIFY_CMD_MAX_CHARS = 1024
_EDGE_VERIFY_TIMEOUT_MAX_S = 900
_EDGE_VERIFY_OUTPUT_MIN_BYTES = 1024
_EDGE_VERIFY_OUTPUT_MAX_BYTES = 262_144
_EDGE_VERIFY_RECONNECT_GRACE_S = 300.0
_EDGE_VERIFY_MIN_CACHE_TTL_S = 1200.0
_UUID4_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


class _VerifyStateStore:
    """Single-flight, lease-bound state machine + extended-TTL terminal cache."""

    def __init__(self) -> None:
        self._active_key: Optional[Tuple[str, str]] = None
        self._active_lease: str = ""
        self._active_future: Optional[asyncio.Future[Dict[str, Any]]] = None
        self._terminal: "OrderedDict[Tuple[str, str], Tuple[float, str, Dict[str, Any]]]" = (
            OrderedDict()
        )
        self._task_leases: "OrderedDict[str, str]" = OrderedDict()

    def _evict_expired(self, now: float) -> None:
        expired = [k for k, (exp, _lease, _res) in self._terminal.items() if exp <= now]
        for k in expired:
            self._terminal.pop(k, None)

    def has_active_verify(self) -> bool:
        return self._active_key is not None

    def validate_task_lease(self, task_id: str, lease_token: str) -> bool:
        expected = self._task_leases.get(task_id)
        if expected is None:
            return True
        return secrets.compare_digest(expected, lease_token)

    def get_terminal(
        self, task_id: str, verify_id: str, lease_token: str
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        now = time.monotonic()
        self._evict_expired(now)
        entry = self._terminal.get((task_id, verify_id))
        if entry is None:
            return "miss", None
        _exp, stored_lease, res = entry
        if not secrets.compare_digest(stored_lease, lease_token):
            return "lease_mismatch", None
        return "hit", dict(res)

    def begin(
        self, task_id: str, verify_id: str, lease_token: str
    ) -> Tuple[str, Optional[asyncio.Future[Dict[str, Any]]]]:
        key = (task_id, verify_id)
        if self._active_key is not None:
            if self._active_key == key and self._active_future is not None:
                if not secrets.compare_digest(self._active_lease, lease_token):
                    return "lease_mismatch", None
                return "attach", self._active_future
            return "busy", None
        if not self.validate_task_lease(task_id, lease_token):
            return "lease_mismatch", None
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Dict[str, Any]] = loop.create_future()
        self._active_key = key
        self._active_lease = lease_token
        self._active_future = fut
        self._task_leases[task_id] = lease_token
        self._task_leases.move_to_end(task_id)
        while len(self._task_leases) > 128:
            self._task_leases.popitem(last=False)
        return "new", fut

    def finish(
        self,
        task_id: str,
        verify_id: str,
        lease_token: str,
        result: Dict[str, Any],
        *,
        ttl_s: float = _EDGE_VERIFY_MIN_CACHE_TTL_S,
    ) -> None:
        key = (task_id, verify_id)
        now = time.monotonic()
        self._evict_expired(now)
        eff_ttl = max(_EDGE_VERIFY_MIN_CACHE_TTL_S, float(ttl_s))
        self._terminal[key] = (now + eff_ttl, lease_token, dict(result))
        self._terminal.move_to_end(key)
        while len(self._terminal) > 64:
            self._terminal.popitem(last=False)
        if self._active_key == key:
            fut = self._active_future
            self._active_key = None
            self._active_lease = ""
            self._active_future = None
            if fut is not None and not fut.done():
                fut.set_result(dict(result))


@dataclass
class EdgeCapabilities:
    """Local capability ceiling advertised to and enforced against the cloud."""

    allow_exec: bool = False
    allow_destructive: bool = False
    allow_edge_verify: bool = False
    harness_spawn: bool = False
    max_output_bytes: int = 65536
    allowed_tools: frozenset = field(default_factory=lambda: DEFAULT_ALLOWED_TOOLS)
    exec_allowlist: List[str] = field(default_factory=list)
    exec_deny_args: List[str] = field(default_factory=list)
    exec_timeout_s: int = 120
    verify_allowlist: List[str] = field(default_factory=list)
    verify_timeout_ceiling_s: int = 120

    def to_dict(self) -> Dict[str, Any]:
        return {
            "allow_exec": bool(self.allow_exec),
            "allow_destructive": bool(self.allow_destructive),
            "allow_edge_verify": bool(self.allow_edge_verify),
            "verify_timeout_ceiling_s": int(self.verify_timeout_ceiling_s),
            "harness_spawn": bool(self.harness_spawn),
            "max_output_bytes": int(self.max_output_bytes),
            "allowed_tools": sorted(self.allowed_tools),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "EdgeCapabilities":
        cfg_exec = (_load_config() or {}).get("exec", {}) if _load_config else {}
        caps = cls()
        if not isinstance(data, dict):
            return caps
        caps.allow_exec = bool(data.get("allow_exec", caps.allow_exec))
        caps.allow_destructive = bool(data.get("allow_destructive", caps.allow_destructive))
        caps.allow_edge_verify = bool(data.get("allow_edge_verify", caps.allow_edge_verify))
        caps.harness_spawn = bool(data.get("harness_spawn", caps.harness_spawn))
        try:
            caps.max_output_bytes = max(1, int(data.get("max_output_bytes", caps.max_output_bytes)))
        except (TypeError, ValueError):
            pass
        tools = data.get("allowed_tools")
        if isinstance(tools, (list, tuple, set)):
            caps.allowed_tools = frozenset(str(t) for t in tools) & EDGE_TOOL_NAMES
        elif caps.allow_edge_verify:
            caps.allowed_tools = caps.allowed_tools | {"edge_verify", "edge_rollback"}
        caps.exec_allowlist = [
            str(x) for x in (data.get("exec_allowlist", cfg_exec.get("allowlist", [])) or [])
        ]
        caps.exec_deny_args = [
            str(x) for x in (data.get("exec_deny_args", cfg_exec.get("deny_args", [])) or [])
        ]
        raw_vallow = data.get("verify_allowlist")
        if isinstance(raw_vallow, (list, tuple)):
            caps.verify_allowlist = [str(x).strip() for x in raw_vallow if str(x or "").strip()]
        try:
            caps.exec_timeout_s = max(
                1, int(data.get("exec_timeout_s", cfg_exec.get("timeout_s", caps.exec_timeout_s)))
            )
        except (TypeError, ValueError):
            pass
        raw_vceil = data.get("verify_timeout_ceiling_s")
        if raw_vceil is not None and not isinstance(raw_vceil, bool):
            try:
                caps.verify_timeout_ceiling_s = max(
                    1, min(_EDGE_VERIFY_TIMEOUT_MAX_S, int(raw_vceil))
                )
            except (TypeError, ValueError):
                pass
        return caps

    @classmethod
    def load(
        cls,
        workspace_root: Optional[str | Path] = None,
        explicit: Optional["EdgeCapabilities | Dict[str, Any]"] = None,
    ) -> "EdgeCapabilities":
        """Resolve the capability ceiling: explicit object > workspace
        ``.botex/edge_caps.json`` > ``~/.botex/edge_caps.json`` > defaults."""
        if isinstance(explicit, EdgeCapabilities):
            return explicit
        if isinstance(explicit, dict):
            return cls.from_dict(explicit)
        candidates: List[Path] = []
        if workspace_root is not None:
            candidates.append(Path(workspace_root) / ".botex" / "edge_caps.json")
        candidates.append(Path.home() / ".botex" / "edge_caps.json")
        for candidate in candidates:
            try:
                if candidate.is_file():
                    return cls.from_dict(json.loads(candidate.read_text(encoding="utf-8")))
            except Exception as exc:
                _LOG.warning(
                    "ignoring unreadable %s (%s)",
                    candidate.name,
                    type(exc).__name__,
                )
        return cls()


class _IdemCache:
    """Bounded FIFO idempotency ring keyed by ``(task_id, call_id)``."""

    def __init__(self, maxlen: int = _IDEM_MAXLEN, ttl_s: float = _IDEM_TTL_S) -> None:
        self._maxlen = int(maxlen)
        self._ttl_s = float(ttl_s)
        self._items: "OrderedDict[Tuple[str, str], Tuple[float, Dict[str, Any]]]" = OrderedDict()

    def _prune(self) -> None:
        cutoff = time.monotonic() - self._ttl_s
        for key in list(self._items):
            if self._items[key][0] < cutoff:
                del self._items[key]
            else:
                break  # FIFO insertion order — the rest are newer

    def get(self, key: Tuple[str, str]) -> Optional[Dict[str, Any]]:
        self._prune()
        entry = self._items.get(key)
        return entry[1] if entry is not None else None

    def put(self, key: Tuple[str, str], value: Dict[str, Any]) -> None:
        self._prune()
        self._items[key] = (time.monotonic(), value)
        while len(self._items) > self._maxlen:
            self._items.popitem(last=False)


_WORKSPACE_DRIFT_MAX_FILES = 200
_WORKSPACE_DRIFT_GIT_TIMEOUT_S = 5.0
_WORKSPACE_DRIFT_MAX_COMMITS = 20
_WORKSPACE_DRIFT_MAX_SUBJECT_CHARS = 120
_WORKSPACE_DRIFT_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_WORKSPACE_DRIFT_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_WORKSPACE_DRIFT_NOISE_PREFIXES = (
    ".git/",
    ".botex/",
    ".snapshots/",
    "node_modules/",
    "__pycache__/",
    ".pytest_cache/",
    "dist/",
    "build/",
)


def _normalize_drift_rel_path(raw: str) -> Optional[str]:
    """Validate and normalize a git-reported path to a safe relative POSIX path."""
    if not isinstance(raw, str):
        return None
    s = raw.strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    if not s or "\x00" in s or s.startswith("/") or _WORKSPACE_DRIFT_WIN_DRIVE_RE.match(s):
        return None
    if any(ord(ch) < 32 for ch in s):
        return None
    parts = [p for p in s.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return None
    clean = "/".join(parts)
    if any(clean.startswith(pref) for pref in _WORKSPACE_DRIFT_NOISE_PREFIXES):
        return None
    return clean


def _collect_workspace_drift(
    ws_entry: Dict[str, Any],
    last_sha: str = "",
) -> Optional[Dict[str, Any]]:
    """Collect read-only git HEAD/diff metadata for one enrolled workspace.

    Never returns file contents or absolute host paths.
    """
    root_raw = str((ws_entry or {}).get("root") or "").strip()
    if not root_raw:
        return None
    root_path = Path(root_raw)
    if not (root_path / ".git").exists():
        return {
            "status": "no_git",
            "base_sha": "",
            "head_sha": "",
            "changed_files": [],
            "truncated": False,
            "commit_subjects": [],
        }

    def _git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(root_path), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_WORKSPACE_DRIFT_GIT_TIMEOUT_S,
            check=False,
        )

    try:
        head_proc = _git("rev-parse", "HEAD")
    except (OSError, subprocess.SubprocessError):
        return None
    if head_proc.returncode != 0:
        return None
    head_sha = (head_proc.stdout or "").strip().lower()
    if not _WORKSPACE_DRIFT_SHA_RE.match(head_sha):
        return None

    clean_last = str(last_sha or "").strip().lower()
    if clean_last and not _WORKSPACE_DRIFT_SHA_RE.match(clean_last):
        clean_last = ""

    if clean_last and head_sha == clean_last:
        return None

    if not clean_last:
        return {
            "status": "baseline",
            "base_sha": "",
            "head_sha": head_sha,
            "changed_files": [],
            "truncated": False,
            "commit_subjects": [],
        }

    try:
        anc_proc = _git("merge-base", "--is-ancestor", clean_last, head_sha)
    except (OSError, subprocess.SubprocessError):
        return None
    if anc_proc.returncode != 0:
        return {
            "status": "history_rewritten",
            "base_sha": clean_last,
            "head_sha": head_sha,
            "changed_files": [],
            "truncated": False,
            "commit_subjects": [],
        }

    try:
        diff_proc = _git("diff", "--name-only", clean_last, head_sha)
    except (OSError, subprocess.SubprocessError):
        return None
    if diff_proc.returncode != 0:
        return None

    files: List[str] = []
    seen: set[str] = set()
    for raw_line in (diff_proc.stdout or "").splitlines():
        norm = _normalize_drift_rel_path(raw_line)
        if norm and norm not in seen:
            seen.add(norm)
            files.append(norm)
    truncated = len(files) > _WORKSPACE_DRIFT_MAX_FILES
    commit_subjects: List[str] = []
    if files:
        try:
            log_proc = _git(
                "log",
                "--format=%h %s",
                f"-n{_WORKSPACE_DRIFT_MAX_COMMITS}",
                f"{clean_last}..{head_sha}",
            )
            if log_proc.returncode == 0:
                for raw_subj in (log_proc.stdout or "").splitlines():
                    cleaned = re.sub(r"[\x00-\x1f\x7f-\x9f]+", " ", raw_subj).strip()
                    if not cleaned:
                        continue
                    masked = mask_secrets(cleaned)[:_WORKSPACE_DRIFT_MAX_SUBJECT_CHARS]
                    if masked:
                        commit_subjects.append(masked)
                    if len(commit_subjects) >= _WORKSPACE_DRIFT_MAX_COMMITS:
                        break
        except (OSError, subprocess.SubprocessError):
            commit_subjects = []
    return {
        "status": "ok",
        "base_sha": clean_last,
        "head_sha": head_sha,
        "changed_files": files[:_WORKSPACE_DRIFT_MAX_FILES],
        "truncated": truncated,
        "commit_subjects": commit_subjects,
    }


class EdgeRunner:
    """Outbound WSS client executing cloud tool calls inside ROOT_JAIL."""

    def __init__(
        self,
        server_url: str,
        *,
        token: str = "",
        device_id: str = "",
        workspace_id: str = "",
        workspace_root: str | Path = ".",
        caps: Optional[EdgeCapabilities | Dict[str, Any]] = None,
        ping_interval_s: float = 30.0,
        ping_timeout_s: float = 15.0,
        max_backoff_s: float = 30.0,
        logger: Optional[logging.Logger] = None,
        delegation_policy: Optional[EdgeDelegationPolicy] = None,
        delegation_handler: Optional[EdgeDelegationHandler] = None,
        heartbeat_interval_s: float = 0.0,
        project: str = "",
        drift_interval_s: float = 1800.0,
        enable_workspace_drift: bool = True,
        discover_harnesses_fn: Optional[Callable[[], Any]] = None,
        os_driver: Optional[Any] = None,
        workspaces_file: Optional[str | Path] = None,
        credentials_dir: Optional[str | Path] = None,
        swarm_home: Optional[str | Path] = None,
        active_orders_path: Optional[str | Path] = None,
        outbox_path: Optional[str | Path] = None,
        daemon_salt: str = "",
        daemon_gen_id: str = "",
        inventory_service: Optional[Any] = None,
        host_driver: Optional[Any] = None,
        spawn_fn: Optional[Callable[..., Any]] = None,
        translate_order_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        check_eligible_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        resolve_token_fn: Optional[Callable[..., Any]] = None,
        prepare_worktree_fn: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.server_url = _validate_edge_server_url(server_url)
        self._token = token or os.environ.get("BOTEX_EDGE_TOKEN", "")
        self.workspace_root = Path(os.path.realpath(str(workspace_root)))
        self.device_id = str(device_id) or socket.gethostname()
        self.workspace_id = str(workspace_id) or self.workspace_root.name
        self.caps = (
            caps
            if isinstance(caps, EdgeCapabilities)
            else EdgeCapabilities.load(self.workspace_root, caps)
        )
        self.ping_interval_s = float(ping_interval_s)
        self.ping_timeout_s = float(ping_timeout_s)
        self.max_backoff_s = float(max_backoff_s)
        self._log = logger or _LOG
        if delegation_policy is not None:
            self._delegation_policy = delegation_policy
        elif delegation_handler is not None:
            self._delegation_policy = delegation_handler.policy
        else:
            self._delegation_policy = EdgeDelegationPolicy.load(self.workspace_root)
        self._delegation_handler = delegation_handler or EdgeDelegationHandler(
            self._delegation_policy,
            self.workspace_root,
            max_output_bytes=self.caps.max_output_bytes,
        )
        self._idem = _IdemCache()
        self._verify_state = _VerifyStateStore()
        self._verify_progress_interval_s = 20.0
        self._stop = asyncio.Event()
        self._pending: set[asyncio.Task] = set()
        self._ws: Any = None
        # Rebound per connection in run_once(): asyncio primitives must not
        # cross event-loop boundaries when run_once is re-invoked.
        self._send_lock = asyncio.Lock()
        self._outbox: Optional[asyncio.PriorityQueue] = None
        self._sender_task: Optional[asyncio.Task] = None
        self._outbox_seq = 0
        self.hello_ack: Optional[Dict[str, Any]] = None
        self._session_established = False
        self.fenced_epochs: List[Dict[str, Any]] = []
        self._checkpoint_managers: Dict[str, Any] = {}
        self._checkpoint_min_turns = 5
        self._checkpoint_max_turns = 8
        self._loopback_server: Optional[asyncio.AbstractServer] = None
        self._loopback_port: Optional[int] = None
        self._loopback_token: str = ""
        self.heartbeat_interval_s = max(0.0, float(heartbeat_interval_s))
        self.project = re.sub(r"[^a-z0-9._-]+", "-", str(project or "").strip().lower()).strip(
            ".-_"
        )[:64]
        self.drift_interval_s = max(0.0, float(drift_interval_s))
        self._enable_workspace_drift = bool(enable_workspace_drift)
        self._last_drift_sha: str = ""
        self._drift_no_git_sent: bool = False
        self._discover_harnesses_fn = discover_harnesses_fn
        self._os_driver = os_driver
        self._active_order_controls: Dict[str, Dict[str, Any]] = {}
        self._control_lock: Optional[asyncio.Lock] = None
        # Multi-workspace daemon plumbing (inert for single-workspace mode).
        self._workspaces_file = Path(workspaces_file) if workspaces_file is not None else None
        self._credentials_dir = Path(credentials_dir) if credentials_dir is not None else None
        self._swarm_home = Path(swarm_home) if swarm_home is not None else None
        self._active_orders_path = (
            Path(active_orders_path) if active_orders_path is not None else None
        )
        self._outbox_path = Path(outbox_path) if outbox_path is not None else None
        self._daemon_salt = str(daemon_salt or "")
        self.daemon_gen_id = str(daemon_gen_id or "")
        self._inventory_service = inventory_service
        self._host_driver = host_driver
        self._spawn_fn = spawn_fn
        self._translate_order_fn = translate_order_fn
        self._check_eligible_fn = check_eligible_fn
        self._resolve_token_fn = resolve_token_fn
        self._prepare_worktree_fn = prepare_worktree_fn
        self._store = (
            EdgeActiveOrdersStore(self._active_orders_path)
            if self._active_orders_path is not None
            else None
        )
        self._outbox_buffer = (
            EdgeOutboxBuffer(self._outbox_path) if self._outbox_path is not None else None
        )
        self._order_seqs: Dict[str, int] = {}
        self._order_procs: Dict[str, Any] = {}
        self._pending_cloud_acks: Dict[str, asyncio.Future[Dict[str, Any]]] = {}
        # Daemon-owned sink for Voice Conversation Lane frames (Plan 070);
        # ``None`` keeps the single-workspace runner inert.
        self._assistant_frame_sink: Optional[Callable[[Any, Optional[Dict[str, Any]]], None]] = None
        self._last_argv_error: str = ""
        self._draining = False

    # -- active order control registry & harness discovery -------------------

    @staticmethod
    def _proc_live_or_unknown(proc: Any) -> bool:
        if proc is None:
            return True
        poll = getattr(proc, "poll", None)
        if not callable(poll):
            return True
        try:
            return poll() is None
        except Exception:
            return False

    def register_active_order(
        self,
        order_id: str,
        *,
        pid: int = 0,
        job_guard: Any = None,
        fencing_token: str = "",
        fencing_epoch: int = 0,
        pid_create_time: Optional[float] = None,
        workspace_id: str = "",
        worktree_path: Optional[Path] = None,
        real_root: Optional[Path] = None,
    ) -> None:
        key = str(order_id or "").strip()
        if not key:
            return
        pid_int = int(pid or 0)
        previous = self._active_order_controls.get(key)
        if (
            previous is not None
            and int(previous.get("pid") or 0) > 0
            and self._proc_live_or_unknown(self._order_procs.get(key))
        ):
            order_fp = hashlib.sha256(key.encode("utf-8", errors="replace")).hexdigest()[:12]
            self._log.warning("active order overwritten with live pid order_fp=%s", order_fp)
        # F5: capture the OS create time once so later signals can detect PID
        # reuse; ``None`` stays ``None`` (legacy callers, gone/unsupported).
        if pid_int > 0 and pid_create_time is None:
            pid_create_time = _pid_create_time(pid_int)
        entry = {
            "pid": pid_int,
            "pid_create_time": pid_create_time,
            "job_guard": job_guard,
            "fencing_token": str(fencing_token or ""),
            "fencing_epoch": int(fencing_epoch or 0),
            "workspace_id": str(workspace_id or self.workspace_id),
            "worktree_path": str(worktree_path) if worktree_path is not None else "",
            "real_root": str(real_root) if real_root is not None else "",
            "stale": False,
        }
        self._active_order_controls[key] = entry
        if self._store is not None:
            self._store.upsert(
                {
                    "order_id": key,
                    "workspace_id": entry["workspace_id"],
                    "pid": pid_int,
                    "pid_create_time": pid_create_time,
                    "daemon_gen_id": self.daemon_gen_id,
                    "fencing_token": entry["fencing_token"],
                    "fencing_epoch": entry["fencing_epoch"],
                    "last_seq": int(self._order_seqs.get(key, 0)),
                }
            )

    def unregister_active_order(self, order_id: str) -> None:
        key = str(order_id or "").strip()
        if key:
            self._active_order_controls.pop(key, None)
            self._order_procs.pop(key, None)
            if self._store is not None:
                self._store.remove(key)

    def _mark_order_stale(self, order_id: str, entry: Dict[str, Any]) -> None:
        entry["stale"] = True
        if self._store is not None:
            self._store.update_fields(order_id, stale=True)

    @staticmethod
    def _utc_now_iso() -> str:
        return datetime.now(timezone.utc).isoformat()

    async def _collect_harness_inventory(self) -> List[Dict[str, Any]]:
        fn = self._discover_harnesses_fn
        if fn is None:
            try:
                from botex.edge.adapters import discover_local_harnesses

                fn = discover_local_harnesses
            except Exception:
                return []
        try:
            res = fn()
            if inspect.isawaitable(res):
                res = await asyncio.wait_for(res, timeout=3.0)
            if isinstance(res, list):
                return [item for item in res if isinstance(item, dict)]
        except Exception as exc:
            self._log.debug("harness discovery skipped (%s)", type(exc).__name__)
        return []

    async def build_hello_frame(self) -> Dict[str, Any]:
        frame = self._hello_frame()
        frame["last_seen"] = self._utc_now_iso()
        frame["harnesses"] = await self._collect_harness_inventory()
        return frame

    async def build_heartbeat_frame(self) -> Dict[str, Any]:
        return {
            "type": "heartbeat",
            "device_id": self.device_id,
            "workspace_id": self.workspace_id,
            "last_seen": self._utc_now_iso(),
            "harnesses": await self._collect_harness_inventory(),
        }

    async def handle_control_frame(self, frame: Dict[str, Any]) -> Dict[str, Any]:
        """Validate fencing token and execute an allowlisted typed control frame."""
        if self._control_lock is None:
            self._control_lock = asyncio.Lock()
        async with self._control_lock:
            return await self._handle_control_frame_locked(frame)

    async def _handle_control_frame_locked(self, frame: Dict[str, Any]) -> Dict[str, Any]:
        ftype = str((frame or {}).get("type") or "").strip().lower()
        req_id = str((frame or {}).get("request_id") or "").strip()
        order_id = str((frame or {}).get("order_id") or "").strip()

        def _nack(reason: str, **extra: Any) -> Dict[str, Any]:
            out: Dict[str, Any] = {
                "type": "control_nack",
                "request_id": req_id,
                "order_id": order_id,
                "action": ftype,
                "ok": False,
                "reason": reason,
            }
            out.update(extra)
            return out

        if ftype not in TYPED_CONTROL_FRAME_TYPES:
            return _nack("unsupported_control_frame")
        if not order_id:
            return _nack("missing_order_id")

        provided_token = str(frame.get("fencing_token") or "").strip()
        if not provided_token:
            return _nack("missing_fencing_token")

        if ftype == _DISPATCH_WORK_ORDER_TYPE:
            return await self._handle_dispatch_work_order(frame, _nack)

        entry = self._active_order_controls.get(order_id)
        if entry is None:
            return _nack("order_not_active")

        expected_token = str(entry.get("fencing_token") or "")
        if not expected_token or not secrets.compare_digest(provided_token, expected_token):
            return _nack("fencing_token_mismatch")

        if "fencing_epoch" in frame and frame.get("fencing_epoch") is not None:
            try:
                provided_epoch = int(frame["fencing_epoch"])
            except (TypeError, ValueError):
                return _nack("invalid_fencing_epoch")
            if provided_epoch < int(entry.get("fencing_epoch") or 0):
                return _nack("stale_fencing_epoch")

        pid = int(entry.get("pid") or 0)
        # F5: refuse to signal a reused/gone PID — the recorded create time must
        # still match the live process before pause/resume/cancel goes out.
        stored_ct = entry.get("pid_create_time")
        if stored_ct is not None and pid > 0:
            live_ct = _pid_create_time(pid)
            try:
                ctime_ok = live_ct is not None and (
                    abs(live_ct - float(stored_ct)) <= _PID_CTIME_TOLERANCE_S
                )
            except (TypeError, ValueError):
                ctime_ok = False
            if not ctime_ok:
                self._mark_order_stale(order_id, entry)
                return _nack("stale_pid")

        job_guard = entry.get("job_guard")

        driver = self._os_driver
        if driver is None:
            from botex.edge import host_os_driver as driver

        method_map = {
            "harness_pause": "pause_process_tree",
            "harness_resume": "resume_process_tree",
            "harness_cancel_task": "cancel_process_tree",
        }
        helper = getattr(driver, method_map[ftype], None)
        if helper is None:
            return _nack("os_driver_method_unavailable")

        try:
            res = await asyncio.to_thread(helper, pid, job_guard=job_guard)
        except Exception as exc:
            return _nack("os_driver_error", error=type(exc).__name__)

        if not isinstance(res, dict) or not res.get("ok"):
            return _nack(
                str((res or {}).get("detail") or "control_action_failed")
                if isinstance(res, dict)
                else "control_action_failed",
                result=res if isinstance(res, dict) else {},
            )

        if ftype == "harness_cancel_task":
            self.unregister_active_order(order_id)

        return {
            "type": "control_ack",
            "request_id": req_id,
            "order_id": order_id,
            "action": ftype,
            "fencing_token_verified": True,
            "ok": True,
            "result": res,
        }

    # -- downward work-order dispatch ----------------------------------------

    async def _handle_dispatch_work_order(
        self,
        frame: Dict[str, Any],
        _nack: Callable[..., Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Re-verify, preflight, and spawn a work order for an enrolled workspace."""
        req_id = str((frame or {}).get("request_id") or "").strip()
        order_id = str((frame or {}).get("order_id") or "").strip()
        if self._draining:
            return _nack("draining")
        if not bool(getattr(self.caps, "harness_spawn", False)):
            return _nack("harness_spawn_disabled")

        existing_entry = self._active_order_controls.get(order_id)
        if (
            existing_entry is not None
            and not existing_entry.get("stale")
            and self._proc_live_or_unknown(self._order_procs.get(order_id))
        ):
            return {
                "type": "control_ack",
                "request_id": req_id,
                "order_id": order_id,
                "ok": True,
                "duplicate": True,
                "pid": existing_entry.get("pid"),
            }

        workspace_id = str(frame.get("workspace_id") or self.workspace_id).strip()
        fencing_token = str(frame.get("fencing_token") or "").strip()
        try:
            fencing_epoch = int(frame.get("fencing_epoch") or 0)
        except (TypeError, ValueError):
            fencing_epoch = 0

        try:
            from botex.edge.workspaces import (
                get_workspace,
                validate_workspace_root_realpath,
            )
        except ImportError:
            return _nack("workspaces_module_unavailable")

        # Re-verified immediately before spawn: enrolled state + token + root.
        ws_entry = get_workspace(workspace_id, path=self._workspaces_file)
        if ws_entry is None or str(ws_entry.get("state") or "") != "enrolled":
            return _nack("workspace_not_enrolled")

        resolve_fn = self._resolve_token_fn
        if resolve_fn is None:
            try:
                from botex.edge.credentials import resolve_edge_token as resolve_fn
            except ImportError:
                resolve_fn = None
        token = ""
        if resolve_fn is not None:
            try:
                resolved = resolve_fn(self.device_id, workspace_id, base_dir=self._credentials_dir)
                token = str(resolved[0] if isinstance(resolved, (list, tuple)) else resolved)
            except Exception:
                token = ""
        if not token:
            return _nack("missing_edge_token")

        try:
            real_root = validate_workspace_root_realpath(ws_entry.get("root") or "")
        except Exception:
            return _nack("invalid_workspace_root")

        order = frame.get("order") if isinstance(frame.get("order"), dict) else {}
        target_harness = (
            str(
                frame.get("target_harness")
                or frame.get("harness")
                or order.get("target_harness")
                or "botex"
            ).strip()
            or "botex"
        )

        eligible_fn = self._check_eligible_fn
        if eligible_fn is None:
            from botex.edge.adapters import check_harness_eligible as eligible_fn
        try:
            elig = eligible_fn(target_harness)
        except Exception as exc:
            return _nack("harness_ineligible", error=type(exc).__name__)
        if not (isinstance(elig, dict) and elig.get("ok")):
            detail = (
                str(elig.get("reason") or "ineligible") if isinstance(elig, dict) else "ineligible"
            )
            return _nack("harness_ineligible", detail=detail)

        translate_fn = self._translate_order_fn
        if translate_fn is None:
            from botex.edge.adapters import translate_work_order as translate_fn
        try:
            if frame.get("mode_default") is not None and self._translate_order_fn is None:
                spec = translate_fn(
                    order, target_harness, mode_default=str(frame.get("mode_default"))
                )
            else:
                spec = translate_fn(order, target_harness)
        except Exception as exc:
            return _nack("translate_failed", error=type(exc).__name__)
        if not (isinstance(spec, dict) and spec.get("ok")):
            detail = (
                str(spec.get("reason") or "translate_failed")
                if isinstance(spec, dict)
                else "translate_failed"
            )
            return _nack("translate_failed", detail=detail)

        driver = self._host_driver
        if driver is None:
            from botex.edge.host_os_driver import HostOSDriver

            driver = self._host_driver = HostOSDriver()
        try:
            pre = await asyncio.to_thread(
                driver.preflight_runtime, str(spec.get("harness") or target_harness)
            )
        except Exception as exc:
            return _nack("preflight_error", error=type(exc).__name__)
        if not (isinstance(pre, dict) and pre.get("ok")):
            detail = (
                str(pre.get("reason") or "runtime_blocked")
                if isinstance(pre, dict)
                else "runtime_blocked"
            )
            return _nack("runtime_blocked", detail=detail)

        spec_mode = str(spec.get("mode") or "").strip().lower()
        req_mode = str(spec.get("mode_request") or "").strip().lower()
        has_git = (Path(real_root) / ".git").exists()
        is_read_only = spec_mode in {"readonly", "plan"} or req_mode in {"readonly", "plan"}
        # Fail closed for every mutating mode (edit / destructive / full / yolo):
        # without git there is no epoch worktree, no diff review, no rollback.
        if not is_read_only and not has_git:
            return _nack("non_git_edit_unsupported")

        wt_path = Path(real_root)
        try:
            epoch = int(spec.get("epoch") or fencing_epoch or 0)
        except (TypeError, ValueError):
            epoch = 0
        if not is_read_only and has_git and epoch > 0:
            prep_fn = self._prepare_worktree_fn or driver.prepare_epoch_worktree
            try:
                prepared = await asyncio.to_thread(
                    prep_fn,
                    Path(real_root),
                    order_id,
                    epoch,
                    base_ref=str(spec.get("base_ref") or "HEAD"),
                    swarm_remote="swarm",
                )
                if prepared:
                    wt_path = Path(prepared)
            except Exception as exc:
                return _nack("worktree_failed", error=type(exc).__name__)

        argv = self._build_spawn_argv(spec, order, token)
        if not argv:
            return _nack(self._last_argv_error or "invalid_spawn_argv")
        env = _scrubbed_child_env()

        guard: Any = None
        proc: Any = None
        pid = 0
        try:
            if self._spawn_fn is not None:
                spawned = self._spawn_fn(argv=argv, cwd=wt_path, env=env)
                proc, pid, guard = self._coerce_spawn_result(spawned)
            else:
                proc, guard = self._spawn_child(argv, wt_path, env)
                pid = int(proc.pid) if proc is not None else 0
        except Exception as exc:
            if guard is not None:
                try:
                    guard.kill_all()
                except Exception:
                    pass
            return _nack("spawn_failed", error=type(exc).__name__)
        if pid <= 0:
            return _nack("spawn_failed")

        self.register_active_order(
            order_id,
            pid=pid,
            job_guard=guard,
            fencing_token=fencing_token,
            fencing_epoch=fencing_epoch,
            workspace_id=workspace_id,
            worktree_path=wt_path if wt_path != Path(real_root) else None,
            real_root=Path(real_root),
        )
        if proc is not None:
            self._order_procs[order_id] = proc
            watcher = asyncio.create_task(self._watch_order_process(order_id, proc))
            self._pending.add(watcher)
            watcher.add_done_callback(self._pending.discard)

        self.emit_work_order_event(
            order_id,
            "started",
            {
                "pid": pid,
                "harness": str(spec.get("harness") or target_harness),
                "branch": str(spec.get("branch") or ""),
                "worktree": str(spec.get("worktree") or ""),
            },
        )
        return {
            "type": "control_ack",
            "request_id": req_id,
            "order_id": order_id,
            "ok": True,
            "pid": pid,
            "spec_echo": _mask_recursive(spec),
        }

    def _build_spawn_argv(
        self,
        spec: Dict[str, Any],
        order: Dict[str, Any],
        token: str,
    ) -> List[str]:
        self._last_argv_error = ""
        harness = str((spec or {}).get("harness") or "").strip() or "botex"
        raw: Optional[List[Any]] = None
        for cand in (
            spec.get("argv") if isinstance(spec, dict) else None,
            order.get("argv") if isinstance(order, dict) else None,
        ):
            if isinstance(cand, (list, tuple)) and cand:
                raw = list(cand)
                break
        if raw is None:
            try:
                from botex.edge.adapters import (
                    DEFAULT_DISCOVERY_CLI_ALLOWLIST,
                    build_harness_argv,
                )

                cli = DEFAULT_DISCOVERY_CLI_ALLOWLIST.get(harness, harness)
                if (
                    self._translate_order_fn is not None
                    and not str(spec.get("prompt") or "").strip()
                ):
                    raw = [cli]
                else:
                    resolved_cli = shutil.which(str(cli))
                    if not resolved_cli:
                        self._last_argv_error = "cli_not_found"
                        return []
                    raw = build_harness_argv(spec, cli=resolved_cli)
            except ValueError:
                raw = None
            except Exception:
                raw = None
        if not raw:
            self._last_argv_error = "invalid_spawn_argv"
            return []
        argv = [str(a) for a in raw if str(a).strip()]
        # F6: credential material must never reach argv.
        if token:
            argv = [a for a in argv if token not in a]
        return argv

    @staticmethod
    def _coerce_spawn_result(spawned: Any) -> Tuple[Any, int, Any]:
        """Normalize ``_spawn_fn`` returns to ``(proc, pid, job_guard)``."""
        if isinstance(spawned, dict):
            proc = spawned.get("proc")
            pid = int(spawned.get("pid") or getattr(proc, "pid", 0) or 0)
            return proc, pid, spawned.get("job_guard")
        if spawned is None:
            return None, 0, None
        pid = int(getattr(spawned, "pid", 0) or (spawned if isinstance(spawned, int) else 0))
        proc = spawned if hasattr(spawned, "wait") else None
        return proc, pid, None

    def _spawn_child(
        self,
        argv: List[str],
        cwd: Path,
        env: Dict[str, str],
        *,
        capture: bool = True,
    ) -> Tuple[Any, Any]:
        """Spawn the harness child in a new POSIX session / Win32 process group."""
        use_capture = bool(capture)
        kwargs: Dict[str, Any] = {
            "cwd": str(cwd),
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE if use_capture else subprocess.DEVNULL,
            "stderr": subprocess.PIPE if use_capture else subprocess.DEVNULL,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            kwargs["start_new_session"] = True
            preexec = pdeathsig_preexec()
            if preexec is not None:
                kwargs["preexec_fn"] = preexec
        proc = subprocess.Popen(argv, **kwargs)
        if use_capture:
            stdout_ring = _OutputRing()
            stderr_ring = _OutputRing()
            threads = []
            for stream, ring in ((proc.stdout, stdout_ring), (proc.stderr, stderr_ring)):
                thread = threading.Thread(target=_drain_stream, args=(stream, ring), daemon=True)
                thread.start()
                threads.append(thread)
            try:
                proc._botex_output_rings = (stdout_ring, stderr_ring)  # type: ignore[attr-defined]
                proc._botex_drainer_threads = tuple(threads)  # type: ignore[attr-defined]
            except Exception:
                pass
        guard = None
        try:
            from botex.edge.host_os_driver import WindowsJobGuard

            candidate = WindowsJobGuard()
            try:
                candidate.assign(int(proc.pid))
                guard = candidate
            except Exception:
                try:
                    candidate.kill_all()
                except Exception:
                    pass
        except Exception:
            guard = None
        return proc, guard

    async def _watch_order_process(self, order_id: str, proc: Any) -> None:
        try:
            rc = await asyncio.to_thread(proc.wait)
        except Exception:
            rc = None
        rings = getattr(proc, "_botex_output_rings", ())
        drainers = getattr(proc, "_botex_drainer_threads", ())
        summary = ""
        if rings:
            await asyncio.to_thread(_join_drainers, drainers)
            summary = await asyncio.to_thread(_tail_from_rings, rings)
            if self._store is not None and summary:
                self._store.update_fields(order_id, output_summary=summary)
        entry = self._active_order_controls.get(order_id) or {}
        wt_str = str(entry.get("worktree_path") or "").strip()
        root_str = str(entry.get("real_root") or "").strip()
        term_status = str(entry.get("terminal_status") or "").strip().upper()
        if wt_str and root_str:
            dirty = await asyncio.to_thread(_worktree_is_dirty, Path(wt_str))
            # Destroy the worktree only for explicitly verified terminal
            # statuses or when nothing uncommitted remains; dirty state after a
            # failed run stays for Supervisor checkpointing / recovery.
            if term_status in {"DONE", "CANCELLED"} or not dirty:
                await asyncio.to_thread(_cleanup_order_worktree, Path(root_str), Path(wt_str))
        if self._stop.is_set() or self._draining:
            return
        if order_id in self._active_order_controls:
            ev_data: Dict[str, Any] = {"returncode": rc}
            if summary:
                ev_data["summary"] = summary
            self.emit_work_order_event(order_id, "exited", ev_data)
            self.unregister_active_order(order_id)

    async def register_work_order_with_cloud(
        self,
        payload: Dict[str, Any],
        *,
        timeout_s: float = 10.0,
    ) -> Dict[str, Any]:
        """Register a loopback-originated WorkOrder with Cloud before local dispatch."""
        if self._ws is None:
            return {"ok": False, "error": "registration_unavailable"}
        req_id = str(payload.get("request_id") or f"reg-{secrets.token_hex(4)}").strip()
        frame = {
            "type": "register_work_order",
            "request_id": req_id,
            "order_id": str(payload.get("order_id") or "").strip(),
            "workspace_id": str(payload.get("workspace_id") or self.workspace_id).strip(),
            "goal": str(payload.get("goal") or "").strip(),
            "mode_request": str(payload.get("mode_request") or "readonly").strip(),
        }
        if payload.get("target_harness"):
            frame["target_harness"] = str(payload["target_harness"]).strip()
        if isinstance(payload.get("handoff_policy"), dict):
            frame["handoff_policy"] = payload["handoff_policy"]
        for optional_key in ("verify", "scope", "bot_slug", "base_ref"):
            if optional_key in payload:
                frame[optional_key] = payload[optional_key]
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Dict[str, Any]] = loop.create_future()
        self._pending_cloud_acks[req_id] = fut
        try:
            await self._send_json(self._ws, frame, priority=QOS_PRIORITY_CONTROL)
            reply = await asyncio.wait_for(fut, timeout=max(0.1, float(timeout_s)))
            return (
                dict(reply)
                if isinstance(reply, dict)
                else {"ok": False, "error": "registration_unavailable"}
            )
        except Exception:
            return {"ok": False, "error": "registration_unavailable"}
        finally:
            self._pending_cloud_acks.pop(req_id, None)

    # -- work_order_event sequence & durable outbox --------------------------

    def _next_order_seq(self, order_id: str) -> int:
        seq = int(self._order_seqs.get(order_id, 0)) + 1
        self._order_seqs[order_id] = seq
        if self._store is not None:
            self._store.update_fields(order_id, last_seq=seq)
        return seq

    def emit_work_order_event(
        self,
        order_id: str,
        kind: str,
        data: Any = None,
    ) -> Dict[str, Any]:
        """Emit a masked ``work_order_event``; buffer to disk while offline."""
        seq = self._next_order_seq(order_id)
        payload = (
            data if isinstance(data, (dict, list)) else ({} if data is None else {"value": data})
        )
        frame: Dict[str, Any] = {
            "type": _WORK_ORDER_EVENT_TYPE,
            "order_id": str(order_id),
            "workspace_id": self.workspace_id,
            "seq": seq,
            "kind": str(kind or ""),
            "ts": self._utc_now_iso(),
            "data": _mask_recursive(payload),
        }
        if self._ws is not None and self._session_established:
            try:
                fut = self.enqueue_frame(frame, priority=QOS_PRIORITY_CONTROL)
                fut.add_done_callback(lambda f: f.cancelled() or f.exception())
                return frame
            except Exception:
                pass
        if self._outbox_buffer is not None:
            self._outbox_buffer.append(frame)
        return frame

    async def _emit_workspace_drift(self, ws: Any) -> bool:
        """Emit a lightweight ``workspace_drift`` frame when project tracking is enabled."""
        if not self._enable_workspace_drift or not self.project:
            return False
        ws_entry = {
            "root": str(self.workspace_root),
            "workspace_id": self.workspace_id,
            "project": self.project,
        }
        try:
            drift = await asyncio.to_thread(
                _collect_workspace_drift, ws_entry, self._last_drift_sha
            )
        except Exception:
            return False
        if not drift:
            return False
        status_val = str(drift.get("status") or "")
        if status_val == "no_git":
            if self._drift_no_git_sent:
                return False
            self._drift_no_git_sent = True
        frame = {
            "type": "workspace_drift",
            "workspace_id": self.workspace_id,
            "project": self.project,
            "base_sha": str(drift.get("base_sha") or ""),
            "head_sha": str(drift.get("head_sha") or ""),
            "status": status_val,
            "changed_files": list(drift.get("changed_files") or []),
            "truncated": bool(drift.get("truncated", False)),
            "commit_subjects": list(drift.get("commit_subjects") or []),
        }
        await self._send_json(ws, frame, priority=QOS_PRIORITY_CONTROL)
        head_sha = frame["head_sha"]
        if head_sha and _WORKSPACE_DRIFT_SHA_RE.match(head_sha):
            self._last_drift_sha = head_sha
        return True

    async def _drift_loop(self, ws: Any) -> None:
        while (
            not self._stop.is_set()
            and self._enable_workspace_drift
            and bool(self.project)
            and self.drift_interval_s > 0
        ):
            await asyncio.sleep(self.drift_interval_s)
            if self._stop.is_set():
                break
            await self._emit_workspace_drift(ws)

    async def _post_hello_ack(self, ws: Any) -> None:
        """Hook run after ``hello_ack``; agents replay the durable outbox here."""
        await self._emit_workspace_drift(ws)

    def _extra_reconnect_delay_s(self) -> float:
        """Hook for per-agent salted reconnect jitter; base has none."""
        return 0.0

    # -- wire frames ---------------------------------------------------------

    def _hello_frame(self) -> Dict[str, Any]:
        capabilities = self.caps.to_dict()
        capabilities["delegation"] = self._delegation_policy.to_public_dict()
        return {
            "type": "hello",
            "device_id": self.device_id,
            "workspace_id": self.workspace_id,
            "capabilities": capabilities,
            "protocol_version": PROTOCOL_VERSION,
            "client_version": __version__,
        }

    def _handle_hello_ack(self, frame: Dict[str, Any]) -> None:
        self.hello_ack = frame
        self._session_established = True
        baseline_sha = str(frame.get("drift_baseline_sha") or "").strip().lower()
        if baseline_sha and _WORKSPACE_DRIFT_SHA_RE.match(baseline_sha):
            self._last_drift_sha = baseline_sha
        swarm_brief = frame.get("swarm_brief")
        if isinstance(swarm_brief, dict):
            try:
                write_local_swarm_brief(swarm_brief)
            except Exception as exc:
                self._log.warning("hello_ack swarm_brief preload skipped (%s)", type(exc).__name__)
        # Advisory only — the edge never auto-installs remote instructions.
        for key, log_fn in (
            ("min_client_version", self._log.warning),
            ("latest_client_version", self._log.info),
        ):
            required = _version_tuple(frame.get(key))
            if required and required > _version_tuple(__version__):
                log_fn(
                    "edge client %s is behind %s %s — update botex-harness on this device",
                    __version__,
                    key,
                    frame.get(key),
                )

    # -- tool dispatch (ROOT_JAIL + caps ceiling) ----------------------------

    async def handle_tool_call(self, tool_call: Dict[str, Any]) -> Dict[str, Any]:
        """Validate and execute one ``tool_call`` frame; return the result dict."""
        if not isinstance(tool_call, dict):
            return _err("malformed tool_call frame")
        task_id = str(tool_call.get("task_id") or "")
        call_id = str(tool_call.get("call_id") or "")
        key = (task_id, call_id) if call_id else None
        if key is not None:
            hit = self._idem.get(key)
            if hit is not None:
                return hit
        result = await self._execute_frame(tool_call, task_id)
        if key is not None:
            self._idem.put(key, result)
        return result

    async def _execute_frame(self, tool_call: Dict[str, Any], task_id: str) -> Dict[str, Any]:
        try:
            tool_name = str(tool_call.get("tool_name") or "")
            args = tool_call.get("args")
            if not isinstance(args, dict):
                args = {}
            cached_sha256 = tool_call.get("cached_sha256") or args.get("cached_sha256")
            if not tool_name:
                return _err("malformed tool_call: missing tool_name")
            result = await self._dispatch(tool_name, args, task_id, cached_sha256)
            return self._sanitize_result(result)
        except Exception as exc:
            return _err(
                f"edge internal error: {type(exc).__name__}: {mask_secrets(str(exc))[:200]}"
            )

    async def _dispatch(
        self,
        tool_name: str,
        args: Dict[str, Any],
        task_id: str,
        cached_sha256: Any,
    ) -> Dict[str, Any]:
        if tool_name in EDGE_NEVER_TOOLS:
            return _err(f"tool '{tool_name}' is not available on the edge")
        if tool_name not in EDGE_TOOL_NAMES:
            return _err(f"unsupported tool '{tool_name}' on the edge")
        if tool_name == "edge_stat_and_hash":
            raw_paths = args.get("paths")
            return await asyncio.to_thread(
                edge_stat_and_hash_workspace_paths,
                self.workspace_root,
                raw_paths if isinstance(raw_paths, list) else [],
            )
        if tool_name not in self.caps.allowed_tools:
            if tool_name in ("edge_verify", "edge_rollback"):
                return self._edge_cap_denied(tool_name, args, "tool_not_allowed")
            return _err(f"tool '{tool_name}' exceeds edge capabilities")
        if tool_name == "run_command" and not self.caps.allow_exec:
            return _err("run_command exceeds edge capabilities (allow_exec=false)")
        if tool_name in ("edge_verify", "edge_rollback") and not self.caps.allow_edge_verify:
            return self._edge_cap_denied(tool_name, args, "capability_disabled")
        if tool_name in _DESTRUCTIVE_TOOLS and not self.caps.allow_destructive:
            return _err(f"{tool_name} exceeds edge capabilities (allow_destructive=false)")

        if tool_name == "edge_verify":
            return await self._handle_edge_verify(args, task_id)
        if tool_name == "edge_rollback":
            return await self._handle_edge_rollback(args, task_id)
        if tool_name in ("apply_patch", "create_file", "delete_file", "move_file") and (
            self._verify_state.has_active_verify()
        ):
            return _err("workspace mutation rejected while edge_verify is in progress")

        for arg_key in _PATH_ARG_KEYS:
            if args.get(arg_key) is not None:
                try:
                    resolve_safe_path(self.workspace_root, str(args[arg_key]))
                except SecurityError as se:
                    return _err(str(se))

        if cached_sha256 and tool_name in _DIGEST_TOOLS:
            unchanged = self._digest_shortcut(str(args.get("path") or ""), str(cached_sha256))
            if unchanged is not None:
                return unchanged

        root = self.workspace_root
        if tool_name == "get_file_outline":
            return await asyncio.to_thread(get_file_outline, str(args.get("path", "")), root)
        if tool_name == "read_file_lines":
            return await asyncio.to_thread(
                read_file_lines,
                str(args.get("path", "")),
                int(args.get("start", 1)),
                int(args.get("end", 50)),
                root,
            )
        if tool_name == "read_file":
            return await asyncio.to_thread(read_file, str(args.get("path", "")), root)
        if tool_name == "list_dir":
            return await asyncio.to_thread(list_dir, str(args.get("path", ".")), root)
        if tool_name == "apply_patch":
            return await asyncio.to_thread(
                apply_patch,
                str(args.get("path", "")),
                str(args.get("search_block", "")),
                str(args.get("replace_block", "")),
                root,
                task_id,
                args.get("base_sha256"),
            )
        if tool_name == "create_file":
            return await asyncio.to_thread(
                create_file, str(args.get("path", "")), str(args.get("content", "")), root, task_id
            )
        if tool_name == "delete_file":
            return await asyncio.to_thread(delete_file, str(args.get("path", "")), root, task_id)
        if tool_name == "move_file":
            return await asyncio.to_thread(
                move_file,
                str(args.get("src_path", "")),
                str(args.get("dst_path", "")),
                root,
                task_id,
            )
        # run_command — allow_exec verified above; policy comes from edge caps.
        timeout_arg = args.get("timeout_s")
        out_arg = args.get("max_output_bytes")
        try:
            timeout_s = int(timeout_arg) if timeout_arg else self.caps.exec_timeout_s
        except (TypeError, ValueError):
            timeout_s = self.caps.exec_timeout_s
        try:
            max_out = int(out_arg) if out_arg else self.caps.max_output_bytes
        except (TypeError, ValueError):
            max_out = self.caps.max_output_bytes
        # Cloud task exec narrowing (git_read review scope) rides in args under
        # the engine-authoritative _exec_policy key. It may only NARROW the host
        # ceiling — never widen it.
        exec_policy = args.get("_exec_policy")
        git_read = isinstance(exec_policy, dict) and bool(exec_policy.get("git_read"))
        exec_allowlist = list(self.caps.exec_allowlist)
        exec_deny_args = list(self.caps.exec_deny_args)
        if git_read:
            exec_allowlist = git_only_allowlist(exec_allowlist)
            exec_deny_args = [
                d for d in exec_deny_args if str(d).strip().lower() not in GIT_READ_LIFTED_DENY_ARGS
            ]
        return await run_command(
            str(args.get("command", "")),
            root,
            allowlist=exec_allowlist,
            deny_args=exec_deny_args,
            git_read=git_read,
            timeout_s=max(1, min(timeout_s, self.caps.exec_timeout_s)),
            max_output_bytes=max(1, min(max_out, self.caps.max_output_bytes)),
        )

    def _edge_verify_blocked(
        self,
        verify_id: str,
        error_code: str,
        *,
        taint: Optional[Dict[str, Any]] = None,
        stderr_tail: str = "",
    ) -> Dict[str, Any]:
        return {
            "schema_version": _EDGE_VERIFY_SCHEMA_VERSION,
            "ok": False,
            "verify_id": verify_id,
            "status": "blocked",
            "exit_code": None,
            "process_reaped": True,
            "duration_ms": 0,
            "stdout_tail": "",
            "stderr_tail": stderr_tail,
            "truncated": False,
            "taint": taint if taint is not None else {"blocked": [], "warnings": []},
            "error_code": error_code,
        }

    def _edge_cap_denied(
        self, tool_name: str, args: Dict[str, Any], error_code: str
    ) -> Dict[str, Any]:
        """Schema-compliant §3.3/§3.4 capability-gate denial for verify tools."""
        if tool_name == "edge_verify":
            return self._edge_verify_blocked(str(args.get("verify_id") or "").strip(), error_code)
        return {"ok": False, "restored_paths": [], "error_code": error_code}

    async def _handle_edge_verify(self, args: Dict[str, Any], task_id: str) -> Dict[str, Any]:
        """First-class async ``edge_verify`` handler (Plan 035 / EDGE_VERIFY_SPEC.md)."""
        raw_vid = str(args.get("verify_id") or "").strip()
        raw_sv = args.get("schema_version")
        if isinstance(raw_sv, bool) or raw_sv != _EDGE_VERIFY_SCHEMA_VERSION:
            return self._edge_verify_blocked(
                raw_vid, "invalid_args", stderr_tail="unsupported or missing schema_version"
            )
        if not raw_vid or not _UUID4_RE.match(raw_vid):
            return self._edge_verify_blocked(
                raw_vid, "invalid_args", stderr_tail="invalid verify_id"
            )
        effective_tid = str(args.get("task_id") or task_id or "").strip()
        lease_token = str(args.get("lease_token") or "").strip()
        if not effective_tid or not lease_token:
            return self._edge_verify_blocked(
                raw_vid, "invalid_args", stderr_tail="task_id and lease_token are required"
            )
        raw_cmd = args.get("command")
        if not isinstance(raw_cmd, str) or not (
            1 <= len(raw_cmd.strip()) <= _EDGE_VERIFY_CMD_MAX_CHARS
        ):
            return self._edge_verify_blocked(raw_vid, "invalid_args", stderr_tail="invalid command")

        raw_timeout = args.get("timeout_s", 120)
        if isinstance(raw_timeout, bool):
            return self._edge_verify_blocked(
                raw_vid, "invalid_args", stderr_tail="invalid timeout_s"
            )
        try:
            req_timeout = int(raw_timeout)
        except (TypeError, ValueError):
            return self._edge_verify_blocked(
                raw_vid, "invalid_args", stderr_tail="invalid timeout_s"
            )
        if req_timeout < 1 or req_timeout > _EDGE_VERIFY_TIMEOUT_MAX_S:
            return self._edge_verify_blocked(
                raw_vid, "invalid_args", stderr_tail="timeout_s out of bounds (1..900)"
            )
        host_ceiling = max(
            1, min(_EDGE_VERIFY_TIMEOUT_MAX_S, int(self.caps.verify_timeout_ceiling_s))
        )
        eff_timeout = min(req_timeout, host_ceiling)

        raw_max_out = args.get("max_output_bytes", self.caps.max_output_bytes)
        if isinstance(raw_max_out, bool):
            return self._edge_verify_blocked(
                raw_vid, "invalid_args", stderr_tail="invalid max_output_bytes"
            )
        try:
            req_max_out = int(raw_max_out)
        except (TypeError, ValueError):
            return self._edge_verify_blocked(
                raw_vid, "invalid_args", stderr_tail="invalid max_output_bytes"
            )
        if (
            req_max_out < _EDGE_VERIFY_OUTPUT_MIN_BYTES
            or req_max_out > _EDGE_VERIFY_OUTPUT_MAX_BYTES
        ):
            return self._edge_verify_blocked(
                raw_vid, "invalid_args", stderr_tail="max_output_bytes out of bounds"
            )
        eff_max_out = min(
            req_max_out, max(_EDGE_VERIFY_OUTPUT_MIN_BYTES, int(self.caps.max_output_bytes))
        )

        # Terminal cache hit (idempotent reconnect replay, lease-bound)
        term_status, cached = self._verify_state.get_terminal(effective_tid, raw_vid, lease_token)
        if term_status == "lease_mismatch":
            return self._edge_verify_blocked(
                raw_vid, "lease_mismatch", stderr_tail="lease_token mismatch on replay"
            )
        if term_status == "hit" and cached is not None:
            return cached

        # Single-flight check (lease-bound)
        state_mode, inflight_fut = self._verify_state.begin(effective_tid, raw_vid, lease_token)
        if state_mode == "lease_mismatch":
            return self._edge_verify_blocked(
                raw_vid, "lease_mismatch", stderr_tail="lease_token mismatch"
            )
        if state_mode == "attach" and inflight_fut is not None:
            return dict(await asyncio.shield(inflight_fut))
        if state_mode == "busy":
            return self._edge_verify_blocked(
                raw_vid,
                "verify_busy",
                stderr_tail="another verification is running on this workspace",
            )

        cache_ttl_s = max(
            _EDGE_VERIFY_MIN_CACHE_TTL_S, float(host_ceiling) + _EDGE_VERIFY_RECONNECT_GRACE_S
        )
        t0 = time.monotonic()
        isolated_home: Optional[Path] = None
        proc: Optional[asyncio.subprocess.Process] = None
        job_guard: Optional[WindowsJobGuard] = None
        progress_task: Optional[asyncio.Task] = None
        result: Optional[Dict[str, Any]] = None
        actual_reaped = True

        try:
            try:
                argv = parse_verify_command(raw_cmd)
            except ValueError as exc:
                result = self._edge_verify_blocked(raw_vid, "invalid_command", stderr_tail=str(exc))
                return result

            if match_verify_allowlist(argv, self.caps.verify_allowlist) is None:
                result = self._edge_verify_blocked(
                    raw_vid,
                    "verify_allowlist_miss",
                    stderr_tail="command not in host verify_allowlist",
                )
                return result

            try:
                pinned_exe = resolve_pinned_executable(argv[0], self.workspace_root)
            except ValueError as exc:
                result = self._edge_verify_blocked(
                    raw_vid, "verify_binary_untrusted", stderr_tail=str(exc)
                )
                return result

            diff_ok, diff_text, changed_files = await asyncio.to_thread(
                collect_host_diff_for_taint, self.workspace_root, task_id=effective_tid
            )
            if not diff_ok:
                result = self._edge_verify_blocked(
                    raw_vid,
                    "verify_taint_unavailable",
                    stderr_tail="host diff evidence unavailable (fail-closed)",
                )
                return result

            taint_report = scan_test_taint(diff_text, changed_files, allow_test_mutation=True)
            taint_payload = {
                "blocked": list(taint_report.get("reasons") or []),
                "warnings": [],
            }
            if taint_report.get("tainted"):
                result = self._edge_verify_blocked(
                    raw_vid,
                    "verify_taint",
                    taint=taint_payload,
                    stderr_tail="test-taint guard blocked verification",
                )
                return result

            isolated_home = Path(tempfile.mkdtemp(prefix="botex_edge_verify_"))
            verify_env = build_isolated_verify_env(self.workspace_root, isolated_home)
            cwd_path = resolve_safe_path(self.workspace_root, ".")
            pinned_argv = [str(pinned_exe), *argv[1:]]

            spawn_kwargs: Dict[str, Any] = {
                "cwd": str(cwd_path),
                "env": verify_env,
                "stdout": asyncio.subprocess.PIPE,
                "stderr": asyncio.subprocess.PIPE,
            }
            if sys.platform == "win32":
                spawn_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            else:
                spawn_kwargs["start_new_session"] = True
                preexec = pdeathsig_preexec()
                if preexec is not None:
                    spawn_kwargs["preexec_fn"] = preexec

            if sys.platform == "win32":
                try:
                    job_guard = WindowsJobGuard(use_win_job=True)
                except Exception as exc:
                    result = {
                        "schema_version": _EDGE_VERIFY_SCHEMA_VERSION,
                        "ok": False,
                        "verify_id": raw_vid,
                        "status": "error",
                        "exit_code": None,
                        "process_reaped": True,
                        "duration_ms": int((time.monotonic() - t0) * 1000),
                        "stdout_tail": "",
                        "stderr_tail": f"containment init failed: {type(exc).__name__}",
                        "truncated": False,
                        "taint": taint_payload,
                        "error_code": "containment_failed",
                    }
                    return result

            proc = await asyncio.create_subprocess_exec(*pinned_argv, **spawn_kwargs)
            if sys.platform == "win32":
                assigned = False
                if job_guard is not None and proc.pid:
                    try:
                        job_guard.assign_process(int(proc.pid))
                        assigned = True
                    except Exception:
                        assigned = False
                if not assigned:
                    actual_reaped = await self._reap_verify_process(proc, job_guard)
                    result = {
                        "schema_version": _EDGE_VERIFY_SCHEMA_VERSION,
                        "ok": False,
                        "verify_id": raw_vid,
                        "status": "error",
                        "exit_code": None,
                        "process_reaped": actual_reaped,
                        "duration_ms": int((time.monotonic() - t0) * 1000),
                        "stdout_tail": "",
                        "stderr_tail": "failed to assign Windows Job Object (fail-closed)",
                        "truncated": False,
                        "taint": taint_payload,
                        "error_code": "containment_failed",
                    }
                    return result

            out_ring = _OutputRing(max_bytes=eff_max_out)
            err_ring = _OutputRing(max_bytes=eff_max_out)
            out_total = {"n": 0}
            err_total = {"n": 0}

            async def _pump(
                stream: Optional[asyncio.StreamReader], ring: _OutputRing, counter: Dict[str, int]
            ) -> None:
                if stream is None:
                    return
                while True:
                    chunk = await stream.read(16_384)
                    if not chunk:
                        break
                    counter["n"] += len(chunk)
                    ring.append(chunk)

            async def _progress_loop() -> None:
                interval = max(0.05, float(self._verify_progress_interval_s))
                seq = 0
                while True:
                    await asyncio.sleep(interval)
                    seq += 1
                    frame = {
                        "type": "verify_progress",
                        "schema_version": _EDGE_VERIFY_SCHEMA_VERSION,
                        "task_id": effective_tid,
                        "verify_id": raw_vid,
                        "state": "running",
                        "elapsed_ms": int((time.monotonic() - t0) * 1000),
                        "seq": seq,
                    }
                    ws = self._ws
                    if ws is not None:
                        try:
                            await self._send_json(ws, frame, priority=QOS_PRIORITY_CONTROL)
                        except Exception:
                            pass

            progress_task = asyncio.create_task(_progress_loop())
            pumps = asyncio.gather(
                _pump(proc.stdout, out_ring, out_total),
                _pump(proc.stderr, err_ring, err_total),
                proc.wait(),
            )
            status_str = "error"
            exit_code: Optional[int] = None
            error_code: Optional[str] = None
            try:
                await asyncio.wait_for(pumps, timeout=float(eff_timeout))
                exit_code = int(proc.returncode or 0)
                status_str = "passed" if exit_code == 0 else "failed"
            except asyncio.TimeoutError:
                status_str = "timeout"
                exit_code = None
                error_code = "verify_timeout"
            except asyncio.CancelledError:
                status_str = "cancelled"
                exit_code = None
                error_code = "verify_cancelled"
                raise
            finally:
                if progress_task is not None and not progress_task.done():
                    progress_task.cancel()
                    try:
                        await progress_task
                    except (asyncio.CancelledError, Exception):
                        pass

                # Unconditional process-tree reaping on EVERY exit path.
                actual_reaped = await self._reap_verify_process(proc, job_guard)
                if not pumps.done():
                    pumps.cancel()
                    try:
                        await pumps
                    except (asyncio.CancelledError, Exception):
                        pass

            raw_out = out_ring.tail_bytes(eff_max_out).decode("utf-8", errors="replace")
            raw_err = err_ring.tail_bytes(eff_max_out).decode("utf-8", errors="replace")
            extra_roots = [isolated_home] if isolated_home is not None else []
            clean_out = redact_host_paths(
                coerce_text(mask_secrets(raw_out)), self.workspace_root, extra_roots=extra_roots
            )
            clean_err = redact_host_paths(
                coerce_text(mask_secrets(raw_err)), self.workspace_root, extra_roots=extra_roots
            )
            truncated = bool(out_total["n"] > eff_max_out or err_total["n"] > eff_max_out)
            result = {
                "schema_version": _EDGE_VERIFY_SCHEMA_VERSION,
                "ok": status_str == "passed",
                "verify_id": raw_vid,
                "status": status_str,
                "exit_code": exit_code,
                "process_reaped": actual_reaped,
                "duration_ms": int((time.monotonic() - t0) * 1000),
                "stdout_tail": clean_out,
                "stderr_tail": clean_err,
                "truncated": truncated,
                "taint": taint_payload,
                "error_code": error_code,
            }
            return result
        finally:
            if isolated_home is not None:
                shutil.rmtree(isolated_home, ignore_errors=True)
            if result is None:
                result = {
                    "schema_version": _EDGE_VERIFY_SCHEMA_VERSION,
                    "ok": False,
                    "verify_id": raw_vid,
                    "status": "cancelled",
                    "exit_code": None,
                    "process_reaped": actual_reaped,
                    "duration_ms": int((time.monotonic() - t0) * 1000),
                    "stdout_tail": "",
                    "stderr_tail": "",
                    "truncated": False,
                    "taint": {"blocked": [], "warnings": []},
                    "error_code": "verify_cancelled",
                }
            self._verify_state.finish(
                effective_tid, raw_vid, lease_token, result, ttl_s=cache_ttl_s
            )

    async def _reap_verify_process(
        self,
        proc: Optional[asyncio.subprocess.Process],
        job_guard: Optional[WindowsJobGuard],
    ) -> bool:
        """Unconditionally terminate and verify reaping of the verify process tree."""
        reaped = True
        if job_guard is not None:
            try:
                kill_res = job_guard.kill_all()
                if isinstance(kill_res, bool) and not kill_res:
                    reaped = False
            except Exception:
                reaped = False
        if proc is None:
            return reaped
        pid = getattr(proc, "pid", None)
        if pid:
            if sys.platform != "win32":
                kill_posix_process_group(int(pid))
            elif proc.returncode is None:
                try:
                    await asyncio.to_thread(cancel_process_tree, int(pid))
                except Exception:
                    reaped = False
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            except Exception:
                reaped = False
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except Exception:
                reaped = False
        if proc.returncode is None:
            return False
        if sys.platform != "win32" and pid:
            killpg_fn = getattr(os, "killpg", None)
            if callable(killpg_fn):
                try:
                    killpg_fn(int(pid), 0)
                    reaped = False
                except ProcessLookupError:
                    pass
                except PermissionError:
                    reaped = False
        return reaped

    async def _handle_edge_rollback(self, args: Dict[str, Any], task_id: str) -> Dict[str, Any]:
        """Host-side task-scoped snapshot rollback (lease-bound, verified)."""
        effective_tid = str(args.get("task_id") or task_id or "").strip()
        lease_token = str(args.get("lease_token") or "").strip()
        if not effective_tid or not lease_token:
            return {
                "ok": False,
                "restored_paths": [],
                "error_code": "invalid_args",
            }
        if self._verify_state.has_active_verify():
            return {
                "ok": False,
                "restored_paths": [],
                "error_code": "verify_in_progress",
            }
        if not self._verify_state.validate_task_lease(effective_tid, lease_token):
            return {
                "ok": False,
                "restored_paths": [],
                "error_code": "lease_mismatch",
            }
        mutated = await asyncio.to_thread(snapshot_manager.mutated_paths, effective_tid)
        if not mutated:
            return {
                "ok": False,
                "restored_paths": [],
                "error_code": "rollback_no_snapshots",
            }
        restored_abs = await asyncio.to_thread(snapshot_manager.rollback_task, effective_tid)
        unconfirmed = await asyncio.to_thread(snapshot_manager.verify_rollback, effective_tid, True)
        ws_root = Path(self.workspace_root).expanduser().resolve()
        rel_paths: List[str] = []
        for raw in restored_abs:
            try:
                rel_paths.append(Path(raw).resolve().relative_to(ws_root).as_posix())
            except ValueError:
                continue
        if unconfirmed:
            return {
                "ok": False,
                "restored_paths": sorted(set(rel_paths)),
                "error_code": "rollback_unverified",
            }
        return {
            "ok": True,
            "restored_paths": sorted(set(rel_paths)),
            "error_code": None,
        }

    def _digest_shortcut(self, path: str, cached_sha256: str) -> Optional[Dict[str, Any]]:
        """Return the ``unchanged`` reply when the on-disk digest still matches."""
        try:
            safe_path = resolve_safe_path(self.workspace_root, path)
        except SecurityError as se:
            return _err(str(se))
        if not safe_path.is_file():
            return None  # fall through to the real read for the proper error
        try:
            current = hashlib.sha256(safe_path.read_bytes()).hexdigest()
        except OSError:
            return None
        if current != cached_sha256:
            return None
        return {"ok": True, "status": "unchanged", "path": path, "sha256": current}

    def _sanitize_result(self, result: Dict[str, Any]) -> Dict[str, Any]:
        """Mask every outbound string, then bound stdout/stderr to the cap."""
        masked = _mask_recursive(result if isinstance(result, dict) else {"result": result})
        budget = int(self.caps.max_output_bytes)
        marker_bytes = _TRUNCATED_MARKER.encode("utf-8")
        truncated = False
        for key in ("stdout", "stderr"):
            value = masked.get(key)
            if isinstance(value, str) and len(value.encode("utf-8")) > budget:
                keep = max(0, budget - len(marker_bytes))
                masked[key] = (
                    value.encode("utf-8")[:keep].decode("utf-8", errors="ignore")
                    + _TRUNCATED_MARKER
                )
                truncated = True
        if truncated:
            masked["truncated"] = True
        return masked

    # -- websocket session & QoS priority queue ------------------------------

    async def _qos_sender_loop(self, ws: Any, outbox: asyncio.PriorityQueue) -> None:
        """Drain outbound frames from ``outbox`` in priority order (0=Control, 1=Data)."""
        while True:
            _prio, _seq, frame, fut = await outbox.get()
            try:
                async with self._send_lock:
                    await ws.send(json.dumps(frame, ensure_ascii=False))
                if fut is not None and not fut.done():
                    fut.set_result(True)
            except asyncio.CancelledError:
                self._spool_unsent_work_order_event(frame)
                raise
            except Exception as exc:
                self._spool_unsent_work_order_event(frame)
                if fut is not None and not fut.done():
                    fut.set_exception(exc)
            finally:
                outbox.task_done()

    def enqueue_frame(
        self,
        frame: Dict[str, Any],
        *,
        priority: Optional[int] = None,
    ) -> asyncio.Future:
        """Queue ``frame`` on the two-tier QoS PriorityQueue and return its send future."""
        loop = asyncio.get_running_loop()
        if self._outbox is None:
            self._outbox = asyncio.PriorityQueue()
        prio = int(priority) if priority is not None else frame_qos_priority(frame)
        self._outbox_seq += 1
        fut: asyncio.Future = loop.create_future()
        self._outbox.put_nowait((prio, self._outbox_seq, frame, fut))
        return fut

    async def flush_outbox(self, ws: Any) -> List[Dict[str, Any]]:
        """Drain all currently queued frames in strict QoS priority order."""
        sent: List[Dict[str, Any]] = []
        if self._outbox is None:
            return sent
        while not self._outbox.empty():
            _prio, _seq, frame, fut = self._outbox.get_nowait()
            try:
                async with self._send_lock:
                    await ws.send(json.dumps(frame, ensure_ascii=False))
                sent.append(frame)
                if fut is not None and not fut.done():
                    fut.set_result(True)
            except Exception as exc:
                if fut is not None and not fut.done():
                    fut.set_exception(exc)
                raise
            finally:
                self._outbox.task_done()
        return sent

    def _drain_outbox(self, exc: BaseException) -> int:
        """Fail all un-sent futures in ``_outbox`` on socket teardown so callers never hang."""
        drained = 0
        if self._outbox is None:
            return drained
        while not self._outbox.empty():
            try:
                _prio, _seq, _frame, fut = self._outbox.get_nowait()
            except asyncio.QueueEmpty:
                break
            self._spool_unsent_work_order_event(_frame)
            if fut is not None and not fut.done():
                fut.set_exception(exc)
            self._outbox.task_done()
            drained += 1
        return drained

    def _spool_unsent_work_order_event(self, frame: Dict[str, Any]) -> None:
        """Persist an un-sent ``work_order_event`` for ``_post_hello_ack`` replay.

        Cloud dedups on ``(order_id, seq)``, so re-spooling a frame that is
        already buffered is safe; non-event frames stay volatile.
        """
        if (
            self._outbox_buffer is not None
            and isinstance(frame, dict)
            and frame.get("type") == _WORK_ORDER_EVENT_TYPE
        ):
            self._outbox_buffer.append(frame)

    async def _send_json(
        self,
        ws: Any,
        frame: Dict[str, Any],
        *,
        priority: Optional[int] = None,
    ) -> None:
        if (
            self._outbox is not None
            and self._sender_task is not None
            and not self._sender_task.done()
        ):
            fut = self.enqueue_frame(frame, priority=priority)
            await fut
            return
        async with self._send_lock:
            await ws.send(json.dumps(frame, ensure_ascii=False))

    def _get_checkpoint_manager(
        self,
        order_id: str,
        *,
        local_epoch: int = 0,
        wt_path: Optional[Path] = None,
        swarm_remote: str = "swarm",
    ) -> Any:
        from botex.edge.adapters import EpochCheckpointManager

        clean_id = sanitize_identifier(str(order_id or "")) or str(order_id or "")
        mgr = self._checkpoint_managers.get(clean_id)
        if mgr is None:
            mgr = EpochCheckpointManager(
                order_id=clean_id,
                epoch=int(local_epoch),
                origin_repo=Path(wt_path) if wt_path is not None else self.workspace_root,
                swarm_remote=swarm_remote,
                interval=self._checkpoint_min_turns,
            )
            self._checkpoint_managers[clean_id] = mgr
        return mgr

    def record_order_turn(
        self,
        order_id: str,
        *,
        mutated_files: bool = False,
        green_test: bool = False,
    ) -> bool:
        """Track file-mutating turns for ``order_id`` via ``EpochCheckpointManager``."""
        mgr = self._get_checkpoint_manager(order_id)
        snap = mgr.record_turn(mutated_files=mutated_files, green_test=green_test)
        return bool(snap.get("should_checkpoint"))

    def auto_checkpoint_epoch(
        self,
        order_id: str,
        local_epoch: int,
        *,
        remote_epoch: Optional[int] = None,
        fetch_remote_epoch_fn: Optional[Callable[..., Any]] = None,
        wt_path: Optional[Path] = None,
        swarm_remote: str = "swarm",
        push_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        commit: bool = True,
        commit_message: str = "",
    ) -> Dict[str, Any]:
        """Delegate stage+commit+epoch-fenced push to ``EpochCheckpointManager``."""
        clean_id = sanitize_identifier(str(order_id or ""))
        if not clean_id:
            return {"ok": False, "status": "invalid_order_id", "error": "INVALID_ORDER_ID"}
        clean_remote = sanitize_identifier(swarm_remote)
        if push_fn is None and (not clean_remote or clean_remote.lower() == "origin"):
            return {
                "ok": False,
                "status": "forbidden_remote",
                "error": "Auto-push to origin is forbidden; use explicit swarm remote.",
            }
        mgr = self._get_checkpoint_manager(
            clean_id,
            local_epoch=int(local_epoch),
            wt_path=wt_path,
            swarm_remote=swarm_remote,
        )
        epoch_cb: Callable[..., Any]
        if remote_epoch is not None:
            fixed_remote = int(remote_epoch)
            epoch_cb = lambda **_kw: fixed_remote  # noqa: E731
        elif fetch_remote_epoch_fn is not None:
            user_cb = fetch_remote_epoch_fn

            def epoch_cb(order_id: str = clean_id, **_kw: Any) -> Any:
                try:
                    return user_cb(order_id=order_id)
                except TypeError:
                    return user_cb(order_id)
        else:
            fixed_local = int(local_epoch)
            epoch_cb = lambda **_kw: fixed_local  # noqa: E731

        wrapped_push_fn: Optional[Callable[..., Any]] = None
        if push_fn is not None:
            user_push = push_fn

            def wrapped_push_fn(**kw: Any) -> Dict[str, Any]:
                try:
                    return user_push(**kw)
                except TypeError:
                    return user_push(
                        Path(kw.get("repo_dir") or self.workspace_root),
                        str(kw.get("remote") or swarm_remote),
                        str(kw.get("branch") or ""),
                    )

        target_wt = Path(wt_path) if wt_path is not None else self.workspace_root
        return mgr.checkpoint_and_push(
            repo_dir=target_wt,
            remote=swarm_remote,
            order_id=clean_id,
            epoch=int(local_epoch),
            commit=commit,
            commit_message=commit_message,
            fetch_remote_epoch_fn=epoch_cb,
            push_fn=wrapped_push_fn,
        )

    async def _tool_call_task(self, ws: Any, frame: Dict[str, Any]) -> None:
        call_id = str(frame.get("call_id") or "")
        try:
            result = await self.handle_tool_call(frame)
            reply = {"type": "tool_result", "call_id": call_id, "result": result}
        except Exception as exc:
            reply = {
                "type": "tool_error",
                "call_id": call_id,
                "error": f"{type(exc).__name__}: {mask_secrets(str(exc))[:200]}",
            }
        try:
            await self._send_json(ws, reply)
        except Exception:
            # The socket is gone; the cloud will redeliver the call_id after
            # reconnect and the idem ring answers replays without re-executing.
            self._log.debug("tool_result for call_id=%s lost on a dead socket", call_id)

    async def _delegate_skill_task(self, ws: Any, frame: Dict[str, Any]) -> None:
        call_id = str(frame.get("call_id") or "")
        task_id = str(frame.get("task_id") or "")
        key = (task_id, f"del:{call_id}") if call_id else None
        reply = self._idem.get(key) if key is not None else None
        if reply is None:
            try:
                result = await self._delegation_handler.handle(
                    str(frame.get("skill") or ""),
                    str(frame.get("sha256") or ""),
                    frame.get("params"),
                )
                reply = {"type": "delegate_result", "call_id": call_id, "result": result}
            except Exception as exc:
                reply = {
                    "type": "delegate_error",
                    "call_id": call_id,
                    "error": f"{type(exc).__name__}: {mask_secrets(str(exc))[:200]}",
                }
            if key is not None:
                self._idem.put(key, reply)
        try:
            await self._send_json(ws, reply)
        except Exception:
            self._log.debug("delegate reply for call_id=%s lost on a dead socket", call_id)

    async def _heartbeat_loop(self, ws: Any) -> None:
        while not self._stop.is_set() and self.heartbeat_interval_s > 0:
            await asyncio.sleep(self.heartbeat_interval_s)
            if self._stop.is_set():
                break
            hb = await self.build_heartbeat_frame()
            await self._send_json(ws, hb, priority=QOS_PRIORITY_CONTROL)

    async def _serve(self, ws: Any) -> None:
        await self._send_json(ws, await self.build_hello_frame(), priority=QOS_PRIORITY_CONTROL)
        hb_task: Optional[asyncio.Task] = None
        if self.heartbeat_interval_s > 0:
            hb_task = asyncio.create_task(self._heartbeat_loop(ws))
        drift_task: Optional[asyncio.Task] = None
        if self._enable_workspace_drift and self.project and self.drift_interval_s > 0:
            drift_task = asyncio.create_task(self._drift_loop(ws))
        try:
            async for raw in ws:
                try:
                    frame = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if not isinstance(frame, dict):
                    continue
                ftype = frame.get("type")
                if ftype == "hello_ack":
                    self._handle_hello_ack(frame)
                    await self._post_hello_ack(ws)
                elif ftype == "workspace_drift_ack":
                    ack_sha = str(frame.get("head_sha") or "").strip().lower()
                    if frame.get("ok") and ack_sha and _WORKSPACE_DRIFT_SHA_RE.match(ack_sha):
                        self._last_drift_sha = ack_sha
                elif ftype == "ping":
                    await self._send_json(
                        ws,
                        {"type": "pong", "ts": frame.get("ts")},
                        priority=QOS_PRIORITY_CONTROL,
                    )
                elif ftype in TYPED_CONTROL_FRAME_TYPES:
                    reply = await self.handle_control_frame(frame)
                    await self._send_json(ws, reply, priority=QOS_PRIORITY_CONTROL)
                elif ftype == "fence_epoch":
                    order_id = str(frame.get("order_id") or "").strip()
                    fenced_epoch = int(frame.get("fencing_epoch") or frame.get("epoch") or 0)
                    stale_epoch = int(frame.get("stale_epoch") or max(0, fenced_epoch - 1))
                    entry: Dict[str, Any] = {
                        "order_id": order_id,
                        "stale_epoch": stale_epoch,
                        "fencing_epoch": fenced_epoch,
                        "reason": str(frame.get("reason") or "remote_fence"),
                    }
                    if order_id and (self.workspace_root / ".git").exists():
                        try:
                            fence_res = await asyncio.to_thread(
                                fence_local_epoch,
                                self.workspace_root,
                                order_id,
                                stale_epoch,
                            )
                            entry["fence_result"] = fence_res
                        except Exception as exc:
                            entry["fence_error"] = type(exc).__name__
                    self.fenced_epochs.append(entry)
                    await self._send_json(
                        ws,
                        {
                            "type": "fence_ack",
                            "order_id": order_id,
                            "fencing_epoch": fenced_epoch,
                        },
                        priority=QOS_PRIORITY_CONTROL,
                    )
                elif ftype == "tool_call":
                    task = asyncio.create_task(self._tool_call_task(ws, frame))
                    self._pending.add(task)
                    task.add_done_callback(self._pending.discard)
                elif ftype == "delegate_skill":
                    task = asyncio.create_task(self._delegate_skill_task(ws, frame))
                    self._pending.add(task)
                    task.add_done_callback(self._pending.discard)
                elif ftype == "brief_sync":
                    swarm_brief = frame.get("swarm_brief")
                    if isinstance(swarm_brief, dict):
                        try:
                            write_local_swarm_brief(swarm_brief)
                        except Exception as exc:
                            self._log.warning(
                                "brief_sync swarm_brief preload skipped (%s)", type(exc).__name__
                            )
                    bots = frame.get("bots")
                    if isinstance(bots, list):
                        for bot in bots:
                            if not isinstance(bot, dict):
                                continue
                            try:
                                raw_slug = str(bot.get("slug") or "").strip()
                                bot_status = str(bot.get("status") or "active").strip().lower()
                                if bot_status != "active":
                                    safe_slug = sanitize_identifier(raw_slug)
                                    if safe_slug and safe_slug == raw_slug:
                                        (get_local_bot_briefs_dir() / f"{safe_slug}.md").unlink(
                                            missing_ok=True
                                        )
                                    continue
                                write_local_bot_brief(
                                    raw_slug,
                                    namespace=str(bot.get("namespace") or ""),
                                    role_desc=str(bot.get("role_desc") or ""),
                                    etag=str(bot.get("etag") or ""),
                                    fencing_epoch=bot.get("fencing_epoch", 0),
                                    content=str(bot.get("content") or ""),
                                    updated_at=str(bot.get("updated_at") or ""),
                                )
                            except Exception as exc:
                                self._log.warning(
                                    "brief_sync entry rejected (%s)", type(exc).__name__
                                )
                elif ftype in ("control_ack", "control_nack"):
                    req_id = str(frame.get("request_id") or "").strip()
                    fut = self._pending_cloud_acks.pop(req_id, None) if req_id else None
                    if fut is not None and not fut.done():
                        fut.set_result(frame)
                    if (
                        ftype == "control_nack"
                        and str(frame.get("action") or "") == _WORK_ORDER_EVENT_TYPE
                        and str(frame.get("error") or frame.get("reason") or "") == "unknown_order"
                    ):
                        # Cloud is the lifecycle authority: a rejected event will
                        # never be accepted on replay, so drop it from the
                        # durable outbox instead of resending it forever.
                        try:
                            nack_seq = int(frame.get("seq") or 0)
                        except (TypeError, ValueError):
                            nack_seq = 0
                        nack_oid = str(frame.get("order_id") or "").strip()
                        if nack_oid and self._outbox_buffer is not None:
                            dropped = self._outbox_buffer.drop_event(nack_oid, nack_seq)
                            if dropped:
                                self._log.warning(
                                    "cloud rejected work_order_event order=%s seq=%s "
                                    "as unknown_order — dropped %d stale outbox frame(s)",
                                    nack_oid,
                                    nack_seq,
                                    dropped,
                                )
                elif ftype in _ASSISTANT_CHAT_FRAME_TYPES:
                    if self._assistant_frame_sink is not None:
                        self._assistant_frame_sink(self, frame)
        finally:
            if self._assistant_frame_sink is not None:
                self._assistant_frame_sink(self, None)
            for req_id, fut in list(self._pending_cloud_acks.items()):
                self._pending_cloud_acks.pop(req_id, None)
                if not fut.done():
                    fut.set_result({"ok": False, "error": "registration_unavailable"})
            if drift_task is not None:
                drift_task.cancel()
                try:
                    await drift_task
                except (asyncio.CancelledError, Exception):
                    pass
            if hb_task is not None:
                hb_task.cancel()
                try:
                    await hb_task
                except (asyncio.CancelledError, Exception):
                    pass

    async def run_once(self) -> str:
        """Run a single connect→serve session.

        Returns ``"unauthorized"`` when the gateway closes with 1008
        (bad/revoked token — do not retry), otherwise ``"closed"``.
        """
        import websockets
        from websockets.exceptions import ConnectionClosed, InvalidStatus

        self._session_established = False
        self._send_lock = asyncio.Lock()
        self._outbox = asyncio.PriorityQueue()
        self._outbox_seq = 0
        auth_kwargs = _connect_headers_kwargs(
            websockets.connect, {"Authorization": f"Bearer {self._token}"}
        )
        try:
            async with websockets.connect(
                self.server_url,
                compression="deflate",
                ping_interval=self.ping_interval_s,
                ping_timeout=self.ping_timeout_s,
                **auth_kwargs,
            ) as ws:
                self._ws = ws
                self._sender_task = asyncio.create_task(self._qos_sender_loop(ws, self._outbox))
                try:
                    await self._serve(ws)
                finally:
                    if self._sender_task is not None:
                        self._sender_task.cancel()
                        try:
                            await self._sender_task
                        except (asyncio.CancelledError, Exception):
                            pass
                        self._sender_task = None
                    self._drain_outbox(ConnectionError("edge websocket closed"))
                    pending = list(self._pending)
                    for task in pending:
                        task.cancel()
                    if pending:
                        try:
                            await asyncio.wait_for(
                                asyncio.gather(*pending, return_exceptions=True),
                                timeout=5.0,
                            )
                        except asyncio.TimeoutError:
                            pass
                    self._ws = None
            return "closed"
        except ConnectionClosed as exc:
            rcvd = getattr(exc, "rcvd", None)
            sent = getattr(exc, "sent", None)
            code = getattr(rcvd, "code", None) or getattr(sent, "code", None)
            if code == 1008:
                return "unauthorized"
            return "closed"
        except InvalidStatus as exc:
            if getattr(getattr(exc, "response", None), "status_code", None) in (401, 403):
                return "unauthorized"
            raise

    async def run_forever(self) -> None:
        """Reconnect loop with exponential backoff + jitter (1s..max_backoff_s).

        Stops on ``stop()`` and permanently on close code 1008 — a revoked or
        wrong token will never succeed, so retrying is pointless.
        """
        backoff = 1.0
        while not self._stop.is_set():
            try:
                status = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._log.warning("edge connection failed (%s)", type(exc).__name__)
                status = "error"
            if status == "unauthorized":
                self._log.error(
                    "edge authorization failed or token revoked (close 1008) — stopping"
                )
                return
            if self._session_established:
                backoff = 1.0  # a full handshake happened; failure was transient
            delay = (
                min(backoff + random.uniform(0.0, backoff), self.max_backoff_s)
                + self._extra_reconnect_delay_s()
            )
            backoff = min(backoff * 2.0, self.max_backoff_s)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    def stop(self) -> None:
        """Ask the reconnect loop to end; best-effort close of the socket and loopback IPC."""
        self._stop.set()
        if self._loopback_server is not None:
            try:
                self._loopback_server.close()
            except Exception:
                pass
        ws = self._ws
        if ws is not None:
            try:
                self._close_task = asyncio.ensure_future(ws.close())
            except RuntimeError:
                pass

    # -- 127.0.0.1 loopback IPC server (Phase 2b / Phase 3 botex-ears hook) ---

    async def start_loopback_ipc(
        self,
        *,
        port: int = 0,
        loopback_token: str = "",
        state_file: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """Bind a local-only ``127.0.0.1`` IPC server with token + origin auth."""
        if not self._loopback_token:
            self._loopback_token = loopback_token or secrets.token_urlsafe(32)
        elif loopback_token:
            self._loopback_token = loopback_token

        server = await asyncio.start_server(
            self._handle_loopback_client,
            host="127.0.0.1",
            port=int(port),
        )
        self._loopback_server = server
        bound_port = int(server.sockets[0].getsockname()[1]) if server.sockets else int(port)
        self._loopback_port = bound_port

        target_state = (
            Path(state_file)
            if state_file is not None
            else (default_swarm_home() / "edge_daemon.json")
        )
        try:
            target_state.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "pid": os.getpid(),
                "host": "127.0.0.1",
                "port": bound_port,
                "loopback_token": self._loopback_token,
                "device_id": self.device_id,
                "workspace_id": self.workspace_id,
                "started_at": time.time(),
            }
            raw_json = json.dumps(payload, indent=2)
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=target_state.parent,
                prefix=".edge_daemon_",
                suffix=".tmp",
                delete=False,
            ) as tmp_f:
                tmp_f.write(raw_json)
                tmp_path = Path(tmp_f.name)
            if os.name != "nt":
                try:
                    os.chmod(tmp_path, 0o600)
                except OSError:
                    pass
            os.replace(tmp_path, target_state)
        except OSError:
            pass

        return {
            "ok": True,
            "host": "127.0.0.1",
            "port": bound_port,
            "loopback_token": self._loopback_token,
            "state_file": str(target_state),
        }

    async def stop_loopback_ipc(self) -> None:
        if self._loopback_server is not None:
            self._loopback_server.close()
            try:
                await self._loopback_server.wait_closed()
            except Exception:
                pass
            self._loopback_server = None
            self._loopback_port = None

    async def _handle_loopback_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            parsed = await _read_and_auth_loopback_request(
                reader,
                writer,
                bound_port=int(self._loopback_port or 0),
                expected_token=self._loopback_token,
                write_http=self._write_loopback_http,
                handle_json_line=self._handle_loopback_json_line,
            )
            if parsed is None:
                return
            method, path_only, _query, _headers, body_obj = parsed

            if path_only.startswith("/status") or (method == "GET" and path_only == "/"):
                await self._write_loopback_http(
                    writer,
                    200,
                    {
                        "ok": True,
                        "status": "running",
                        "pid": os.getpid(),
                        "device_id": self.device_id,
                        "workspace_id": self.workspace_id,
                        "session_established": self._session_established,
                        "loopback_port": self._loopback_port,
                    },
                )
                return

            if method == "POST" and path_only.startswith("/control"):
                frame = body_obj.get("frame")
                ftype = (
                    str(frame.get("type") or "").strip().lower() if isinstance(frame, dict) else ""
                )
                if not isinstance(frame, dict) or ftype not in LOOPBACK_CONTROL_ALLOWLIST:
                    await self._write_loopback_http(
                        writer,
                        400,
                        {"ok": False, "error": "forbidden_control_frame_type"},
                    )
                    return
                if ftype in TYPED_CONTROL_FRAME_TYPES:
                    if (
                        not str(frame.get("fencing_token") or "").strip()
                        or not str(frame.get("order_id") or "").strip()
                    ):
                        await self._write_loopback_http(
                            writer,
                            400,
                            {"ok": False, "error": "missing_fencing_token_or_order_id"},
                        )
                        return
                    if body_obj.get("local_exec"):
                        ctrl_reply = await self.handle_control_frame(frame)
                        status_code = 200 if ctrl_reply.get("ok") else 409
                        await self._write_loopback_http(writer, status_code, ctrl_reply)
                        return
                if self._ws is not None:
                    await self._send_json(
                        self._ws,
                        frame,
                        priority=QOS_PRIORITY_CONTROL,
                    )
                    await self._write_loopback_http(writer, 200, {"ok": True, "dispatched": True})
                    return
                await self._write_loopback_http(
                    writer,
                    200,
                    {"ok": True, "dispatched": False, "reason": "no_active_ws"},
                )
                return

            await self._write_loopback_http(writer, 404, {"ok": False, "error": "not_found"})
        except Exception:
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _handle_loopback_json_line(
        self,
        line_str: str,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            msg = json.loads(line_str)
        except json.JSONDecodeError:
            writer.write(b'{"ok": false, "error": "invalid_json"}\n')
            await writer.drain()
            return
        if not isinstance(msg, dict):
            writer.write(b'{"ok": false, "error": "invalid_payload"}\n')
            await writer.drain()
            return
        tok = str(msg.get("token") or msg.get("loopback_token") or "")
        if not self._loopback_token or not secrets.compare_digest(tok, self._loopback_token):
            writer.write(b'{"ok": false, "error": "unauthorized_loopback_token"}\n')
            await writer.drain()
            return
        action = str(msg.get("action") or "status").lower()
        if action == "status":
            resp = {
                "ok": True,
                "status": "running",
                "pid": os.getpid(),
                "device_id": self.device_id,
                "workspace_id": self.workspace_id,
                "loopback_port": self._loopback_port,
            }
        else:
            resp = {"ok": True, "action": action}
        writer.write((json.dumps(resp) + "\n").encode("utf-8"))
        await writer.drain()

    async def _write_loopback_http(
        self,
        writer: asyncio.StreamWriter,
        status_code: int,
        payload: Dict[str, Any],
    ) -> None:
        await _write_loopback_http_response(writer, status_code, payload)


class EdgeWorkspaceAgent(EdgeRunner):
    """One enrolled workspace supervised by :class:`EdgeHostDaemon`.

    Adds registry context, the shared harness-inventory cache, salted
    reconnect jitter, and durable order/outbox persistence on top of the
    single-workspace ``EdgeRunner`` (whose API stays fully intact).
    """

    def __init__(
        self,
        server_url: str,
        *,
        workspace: Optional[Dict[str, Any]] = None,
        daemon_salt: str = "",
        daemon_gen_id: str = "",
        inventory_service: Optional[Any] = None,
        **runner_kwargs: Any,
    ) -> None:
        ws = dict(workspace or {})
        runner_kwargs.setdefault("workspace_root", ws.get("root") or ".")
        runner_kwargs.setdefault("workspace_id", str(ws.get("workspace_id") or ""))
        runner_kwargs.setdefault("project", str(ws.get("project") or ""))
        runner_kwargs.setdefault("daemon_salt", daemon_salt)
        runner_kwargs.setdefault("daemon_gen_id", daemon_gen_id)
        runner_kwargs.setdefault("inventory_service", inventory_service)
        super().__init__(server_url, **runner_kwargs)
        self.workspace = ws
        swarm_home = self._swarm_home or default_swarm_home()
        if self._active_orders_path is None:
            self._active_orders_path = swarm_home / "active_orders.json"
        if self._outbox_path is None:
            self._outbox_path = swarm_home / "edge_outbox.jsonl"
        self._store = EdgeActiveOrdersStore(self._active_orders_path)
        self._outbox_buffer = EdgeOutboxBuffer(self._outbox_path)
        self._seed_order_seqs()

    def _seed_order_seqs(self) -> None:
        """Boot-seed ``last_seq`` per order so ``(order_id, seq)`` never resets."""
        seed: Dict[str, int] = {}
        if self._store is not None:
            seed.update(self._store.last_seqs())
        if self._outbox_buffer is not None:
            for oid, seq in self._outbox_buffer.last_seqs().items():
                seed[oid] = max(seed.get(oid, 0), seq)
        for oid, seq in seed.items():
            self._order_seqs[oid] = max(self._order_seqs.get(oid, 0), int(seq))

    async def _collect_harness_inventory(self) -> List[Dict[str, Any]]:
        svc = self._inventory_service
        if svc is not None:
            try:
                snap = svc.get_cached_snapshot()
                return list(snap) if isinstance(snap, list) else []
            except Exception:
                return []
        return await super()._collect_harness_inventory()

    def _workspaces_manifest(self) -> List[Dict[str, Any]]:
        try:
            from botex.edge.workspaces import (
                load_workspaces_registry,
                to_wire_manifest,
            )

            return to_wire_manifest(load_workspaces_registry(self._workspaces_file))
        except Exception:
            return []

    async def build_hello_frame(self) -> Dict[str, Any]:
        frame = await super().build_hello_frame()
        frame["workspaces_manifest"] = self._workspaces_manifest()
        return frame

    async def build_heartbeat_frame(self) -> Dict[str, Any]:
        frame = await super().build_heartbeat_frame()
        frame["workspaces_manifest"] = self._workspaces_manifest()
        return frame

    def _extra_reconnect_delay_s(self) -> float:
        """Deterministic per-boot salted jitter ``sha256(ws:salt) % 10`` seconds."""
        if not self._daemon_salt:
            return 0.0
        digest = hashlib.sha256(f"{self.workspace_id}:{self._daemon_salt}".encode("utf-8")).digest()
        return float(int.from_bytes(digest[:4], "big") % 10)

    async def _replay_pending_loopback_orders(self) -> None:
        from botex.edge.adapters import paid_ceiling_violations

        swarm_home = (
            Path(self._swarm_home) if self._swarm_home is not None else default_swarm_home()
        )
        entries = _read_pending_loopback_orders(swarm_home)
        mine = [
            entry for entry in entries if str(entry.get("workspace_id") or "") == self.workspace_id
        ]
        if not mine:
            return
        others = [
            entry for entry in entries if str(entry.get("workspace_id") or "") != self.workspace_id
        ]
        kept: List[Dict[str, Any]] = []
        for idx, entry in enumerate(mine):
            payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
            if paid_ceiling_violations(payload, payload):
                _LOG.warning(
                    "dropping spooled order %s: paid_ceiling_violation on replay",
                    payload.get("order_id"),
                )
                continue
            try:
                reg_res = await self.register_work_order_with_cloud(dict(payload))
            except Exception:
                reg_res = {"ok": False, "error": "registration_unavailable"}
            err_code = str(reg_res.get("error") or reg_res.get("reason") or "")
            if not reg_res.get("ok") and err_code == "registration_unavailable":
                kept.extend(mine[idx:])
                break
        if len(kept) != len(mine):
            _pending_loopback_spool(swarm_home).rewrite(others + kept)

    async def _post_hello_ack(self, ws: Any) -> None:
        """Replay durable outbox events in ``(order_id, seq)`` order on reconnect."""
        buf = self._outbox_buffer
        if buf is not None:
            pending = buf.pending()
            if pending:

                def _seq(frame: Dict[str, Any]) -> Tuple[str, int]:
                    try:
                        return (str(frame.get("order_id") or ""), int(frame.get("seq") or 0))
                    except (TypeError, ValueError):
                        return (str(frame.get("order_id") or ""), 0)

                mine = sorted(
                    (f for f in pending if str(f.get("workspace_id") or "") == self.workspace_id),
                    key=_seq,
                )
                others = [
                    f for f in pending if str(f.get("workspace_id") or "") != self.workspace_id
                ]
                if mine:
                    unsent: List[Dict[str, Any]] = []
                    sent_any = False
                    for idx, frame in enumerate(mine):
                        try:
                            await self._send_json(ws, frame, priority=QOS_PRIORITY_CONTROL)
                            sent_any = True
                        except Exception:
                            unsent = mine[idx:]
                            break
                    if sent_any or not unsent:
                        buf.rewrite(others + unsent)
        await self._replay_pending_loopback_orders()
        await self._emit_workspace_drift(ws)

    def stop(self) -> None:
        self._draining = True
        super().stop()
