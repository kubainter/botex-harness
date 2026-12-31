# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Multi-workspace edge host daemon: registry supervision, per-workspace WSS
agents, and the hardened ``127.0.0.1`` loopback IPC surface.

Extracted from ``botex/edge/runner.py`` (Plan 142). Every runner-owned symbol
(constants, helpers, agent classes) is late-bound through ``_runner`` so
tests monkeypatching ``botex.edge.runner.*`` keep working.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import secrets
import socket
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from botex.edge import runner as _runner
from botex.edge.host_os_driver import (
    SingleInstanceLock,
    cancel_process_tree,
    default_swarm_home,
)
from botex.tools.security import mask_secrets, sanitize_identifier

if TYPE_CHECKING:
    from botex.edge.runner import EdgeWorkspaceAgent

_LOG = logging.getLogger("botex.edge")


class EdgeHostDaemon:
    """Multi-workspace edge host daemon (Plan 051).

    Supervises up to ``MAX_ENROLLED_WORKSPACES`` enrolled workspaces from
    ``host_workspaces.json`` — one WSS session each — behind one shared
    ``HarnessInventoryService``, one ``SingleInstanceLock``, and one hardened
    ``127.0.0.1`` loopback IPC endpoint. ``candidate``/``disabled`` workspaces
    never get a session.
    """

    def __init__(
        self,
        server_url: str,
        *,
        workspaces_file: Optional[str | Path] = None,
        credentials_dir: Optional[str | Path] = None,
        loopback_port: int = 0,
        loopback_token: str = "",
        allow_exec: bool = False,
        allow_destructive: bool = False,
        allow_edge_verify: bool = False,
        verify_allowlist: Optional[List[str]] = None,
        verify_timeout_ceiling_s: Optional[int] = None,
        harness_spawn: bool = False,
        heartbeat_interval_s: float = 30.0,
        ping_interval_s: float = 30.0,
        ping_timeout_s: float = 15.0,
        max_backoff_s: float = 30.0,
        swarm_home: Optional[str | Path] = None,
        state_file: Optional[str | Path] = None,
        lock_path: Optional[str | Path] = None,
        inventory_service: Optional[Any] = None,
        discover_harnesses_fn: Optional[Callable[[], Any]] = None,
        os_driver: Optional[Any] = None,
        host_driver: Optional[Any] = None,
        resolve_token_fn: Optional[Callable[..., Any]] = None,
        logger: Optional[logging.Logger] = None,
        agent_factory: Optional[Callable[..., EdgeWorkspaceAgent]] = None,
        single_instance: bool = True,
        **agent_kwargs: Any,
    ) -> None:
        self.server_url = _runner._validate_edge_server_url(server_url)
        self._workspaces_file = Path(workspaces_file) if workspaces_file is not None else None
        self._credentials_dir = Path(credentials_dir) if credentials_dir is not None else None
        self._loopback_port = int(loopback_port or 0)
        self._loopback_token = str(loopback_token or "")
        self._allow_exec = bool(allow_exec)
        self._allow_destructive = bool(allow_destructive)
        self._allow_edge_verify = bool(allow_edge_verify)
        self._verify_allowlist = [
            str(x).strip() for x in (verify_allowlist or []) if str(x or "").strip()
        ]
        self._verify_timeout_ceiling_s = (
            max(1, min(_runner._EDGE_VERIFY_TIMEOUT_MAX_S, int(verify_timeout_ceiling_s)))
            if verify_timeout_ceiling_s is not None
            else None
        )
        self._harness_spawn = bool(harness_spawn)
        self.heartbeat_interval_s = max(0.0, float(heartbeat_interval_s))
        self.ping_interval_s = float(ping_interval_s)
        self.ping_timeout_s = float(ping_timeout_s)
        self.max_backoff_s = float(max_backoff_s)
        self._swarm_home = Path(swarm_home) if swarm_home is not None else default_swarm_home()
        self._state_file = (
            Path(state_file) if state_file is not None else self._swarm_home / "edge_daemon.json"
        )
        self._lock_path = (
            Path(lock_path) if lock_path is not None else self._swarm_home / "edge_daemon.lock"
        )
        self._inventory_service = inventory_service
        self._owns_inventory = inventory_service is None
        self._discover_harnesses_fn = discover_harnesses_fn
        self._os_driver = os_driver
        self._host_driver = host_driver
        self._resolve_token_fn = resolve_token_fn
        self._log = logger or _LOG
        self._agent_factory = agent_factory
        self._single_instance = bool(single_instance)
        self._agent_kwargs = dict(agent_kwargs)

        self.daemon_salt = secrets.token_hex(16)
        self.daemon_gen_id = secrets.token_hex(8)
        self.device_id = ""
        self.agents: List[EdgeWorkspaceAgent] = []
        self._ws_agent_index: Dict[str, EdgeWorkspaceAgent] = {}
        self._agent_tasks: List[asyncio.Task] = []
        self._lock: Optional[SingleInstanceLock] = None
        self._draining = False
        self._started = False
        self._stopped: Optional[asyncio.Event] = None
        self._loopback_server: Optional[asyncio.AbstractServer] = None
        self._loopback_port_bound: Optional[int] = None
        self._orders_idem_locks: Dict[str, asyncio.Lock] = {}
        self._pending_assistant_chats: Dict[str, Dict[str, Any]] = {}
        self._assistant_chat_timeout_s = _runner._ASSISTANT_CHAT_TIMEOUT_S
        from botex.edge.assistant_lane import AssistantLaneRouter

        self._assistant_lane = AssistantLaneRouter.from_env()
        self._voice_egress_policy = "local_only"
        self._mcp_assistant: Any = None
        self._watch_subscribers: set[asyncio.Queue[Dict[str, Any]]] = set()
        self._watch_queue_max = _runner._SWARM_WATCH_QUEUE_MAX
        self._watch_policy_cache: Optional[Dict[str, Any]] = None
        self._pending_watch_policy_reqs: Dict[str, asyncio.Future[Dict[str, Any]]] = {}

    # -- registry ------------------------------------------------------------

    def _get_mcp_assistant(self) -> Any:
        if self._mcp_assistant is None:
            from botex.edge.mcp_assistant import MCPAssistantService

            self._mcp_assistant = MCPAssistantService()
            lane = getattr(self, "_assistant_lane", None)
            if lane is not None:
                lane.mcp_assistant = self._mcp_assistant
        return self._mcp_assistant

    def load_registry(self) -> Dict[str, Any]:
        from botex.edge.workspaces import load_workspaces_registry

        return load_workspaces_registry(self._workspaces_file)

    def enrolled_workspaces(
        self, registry: Optional[Dict[str, Any]] = None
    ) -> List[Dict[str, Any]]:
        reg = registry if registry is not None else self.load_registry()
        out: List[Dict[str, Any]] = []
        for ws in reg.get("workspaces") or []:
            if isinstance(ws, dict) and str(ws.get("state") or "") == "enrolled":
                out.append(dict(ws))
        return out[: _runner.MAX_ENROLLED_WORKSPACES]

    # -- lifecycle -----------------------------------------------------------

    async def start(self) -> Dict[str, Any]:
        if self._started:
            return {
                "ok": True,
                "mode": "running",
                "agents": [a.workspace_id for a in self.agents],
            }
        if self._stopped is None:
            self._stopped = asyncio.Event()
        if self._single_instance:
            try:
                attach = await asyncio.to_thread(
                    _runner.attach_or_spawn_edge_daemon,
                    state_file=self._state_file,
                    lock_path=self._lock_path,
                    loopback_port=self._loopback_port,
                )
            except Exception as exc:
                return {"ok": False, "mode": "error", "error": type(exc).__name__}
            if not attach.get("ok"):
                return {
                    "ok": False,
                    "mode": "error",
                    "error": str(attach.get("error") or attach.get("mode") or "lock_contention"),
                    "lock_path": attach.get("lock_path", ""),
                }
            if attach.get("mode") == "attached":
                return {
                    "ok": True,
                    "mode": "attached",
                    "pid": attach.get("pid"),
                    "port": attach.get("port"),
                }
            lock_obj = attach.get("lock")
            if isinstance(lock_obj, SingleInstanceLock):
                self._lock = lock_obj

        reg = self.load_registry()
        self.device_id = str(reg.get("device_id") or socket.gethostname())
        enrolled_ws = self.enrolled_workspaces(reg)
        for ws in enrolled_ws:
            agent = self._make_agent(ws)
            if agent is not None:
                self.agents.append(agent)
                self._ws_agent_index[agent.workspace_id] = agent
        await self._reconcile_startup_state(enrolled_ws)
        await self._ensure_inventory_started()
        loopback_info = await self._start_loopback_ipc(port=self._loopback_port)
        self._started = True
        return {
            "ok": True,
            "mode": "spawned",
            "device_id": self.device_id,
            "agents": [a.workspace_id for a in self.agents],
            "loopback_port": self._loopback_port_bound,
            "loopback_token": loopback_info.get("loopback_token"),
        }

    def _make_agent(self, ws: Dict[str, Any]) -> Optional[EdgeWorkspaceAgent]:
        ws_id = str(ws.get("workspace_id") or "").strip()
        if not ws_id:
            return None
        token = ""
        try:
            resolve_fn = self._resolve_token_fn
            if resolve_fn is None:
                from botex.edge.credentials import resolve_edge_token as resolve_fn

            resolved = resolve_fn(self.device_id, ws_id, base_dir=self._credentials_dir)
            token = str(resolved[0] if isinstance(resolved, (list, tuple)) else resolved)
        except Exception as exc:
            self._log.warning(
                "workspace %s skipped: edge token unavailable (%s)",
                ws_id,
                type(exc).__name__,
            )
            return None
        if not token:
            self._log.warning("workspace %s skipped: no edge token", ws_id)
            return None

        root = ws.get("root") or "."
        caps = _runner.EdgeCapabilities.load(root)
        caps.allow_exec = caps.allow_exec or self._allow_exec
        caps.allow_destructive = caps.allow_destructive or self._allow_destructive
        caps.allow_edge_verify = caps.allow_edge_verify or self._allow_edge_verify
        caps.harness_spawn = caps.harness_spawn or self._harness_spawn
        if self._verify_allowlist and not caps.verify_allowlist:
            caps.verify_allowlist = list(self._verify_allowlist)
        if self._verify_timeout_ceiling_s is not None:
            caps.verify_timeout_ceiling_s = self._verify_timeout_ceiling_s
        overrides = ws.get("caps_overrides")
        if isinstance(overrides, dict):
            for key in ("allow_exec", "allow_destructive", "allow_edge_verify", "harness_spawn"):
                if key in overrides:
                    setattr(caps, key, bool(overrides[key]))
            if isinstance(overrides.get("verify_allowlist"), list):
                caps.verify_allowlist = [
                    str(x).strip() for x in overrides["verify_allowlist"] if str(x or "").strip()
                ]
            if "verify_timeout_ceiling_s" in overrides and not isinstance(
                overrides["verify_timeout_ceiling_s"], bool
            ):
                try:
                    caps.verify_timeout_ceiling_s = max(
                        1,
                        min(
                            _runner._EDGE_VERIFY_TIMEOUT_MAX_S,
                            int(overrides["verify_timeout_ceiling_s"]),
                        ),
                    )
                except (TypeError, ValueError):
                    pass
        if caps.allow_edge_verify:
            caps.allowed_tools = caps.allowed_tools | {"edge_verify", "edge_rollback"}

        factory = self._agent_factory or _runner.EdgeWorkspaceAgent
        try:
            agent = factory(
                self.server_url,
                token=token,
                device_id=self.device_id,
                workspace=ws,
                workspaces_file=self._workspaces_file,
                credentials_dir=self._credentials_dir,
                swarm_home=self._swarm_home,
                caps=caps,
                ping_interval_s=self.ping_interval_s,
                ping_timeout_s=self.ping_timeout_s,
                max_backoff_s=self.max_backoff_s,
                heartbeat_interval_s=self.heartbeat_interval_s,
                daemon_salt=self.daemon_salt,
                daemon_gen_id=self.daemon_gen_id,
                inventory_service=self._inventory_service,
                discover_harnesses_fn=self._discover_harnesses_fn,
                os_driver=self._os_driver,
                host_driver=self._host_driver,
                resolve_token_fn=self._resolve_token_fn,
                logger=self._log,
                **self._agent_kwargs,
            )
            agent._assistant_frame_sink = self._on_assistant_frame
            return agent
        except Exception as exc:
            self._log.warning("workspace %s agent init failed (%s)", ws_id, type(exc).__name__)
            return None

    async def _reconcile_startup_state(self, enrolled_ws: List[Dict[str, Any]]) -> None:
        """Reconcile stale active_orders.json PIDs and orphan wip worktrees on startup."""
        store = _runner.EdgeActiveOrdersStore(self._swarm_home / "active_orders.json")
        stored = store.list_orders()
        for oid, rec in list(stored.items()):
            try:
                pid = int(rec.get("pid") or 0)
            except (TypeError, ValueError):
                pid = 0
            stored_ct = rec.get("pid_create_time")
            ws_id = str(rec.get("workspace_id") or "").strip()
            alive = False
            if pid > 0:
                live_ct = _runner._pid_create_time(pid)
                if live_ct is not None:
                    if stored_ct is None:
                        alive = True
                    else:
                        try:
                            alive = (
                                abs(live_ct - float(stored_ct)) <= _runner._PID_CTIME_TOLERANCE_S
                            )
                        except (TypeError, ValueError):
                            alive = False
            if not alive:
                agent = self._ws_agent_index.get(ws_id)
                if agent is not None:
                    try:
                        agent.emit_work_order_event(oid, "reconciled", {"returncode": None})
                    except Exception:
                        pass
                store.remove(oid)
        remaining = store.list_orders()
        if enrolled_ws:
            await asyncio.to_thread(_runner._reconcile_orphan_worktrees, enrolled_ws, remaining)

    async def _ensure_inventory_started(self) -> None:
        if self._inventory_service is None:
            try:
                from botex.edge.adapters import HarnessInventoryService

                self._inventory_service = HarnessInventoryService(
                    discover_fn=self._discover_harnesses_fn
                )
                self._owns_inventory = True
            except Exception:
                self._inventory_service = None
                return
        try:
            await self._inventory_service.start()
        except Exception:
            pass

    async def run_forever(self) -> None:
        if not self._started:
            res = await self.start()
            if not res.get("ok") or res.get("mode") == "attached":
                return
        self._agent_tasks = [
            asyncio.create_task(agent.run_forever(), name=f"botex-edge-agent:{agent.workspace_id}")
            for agent in self.agents
        ]
        try:
            if self._agent_tasks:
                await asyncio.gather(*self._agent_tasks)
            elif self._stopped is not None:
                await self._stopped.wait()
        finally:
            await self.stop()

    async def stop(self, drain_timeout_s: float = 10.0) -> None:
        """Graceful drain: refuse new dispatches, close orders, stop services."""
        self._draining = True
        self._fail_pending_assistant_chats()
        for agent in self.agents:
            agent._draining = True
            agent.stop()
        tasks = [t for t in self._agent_tasks if not t.done()]
        if tasks:
            _done, pending = await asyncio.wait(tasks, timeout=max(0.0, float(drain_timeout_s)))
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        for agent in self.agents:
            for order_id in list(agent._active_order_controls):
                entry = agent._active_order_controls.get(order_id) or {}
                try:
                    pid_val = int(entry.get("pid") or 0)
                except (TypeError, ValueError):
                    pid_val = 0
                stored_ct = entry.get("pid_create_time")
                if pid_val > 0 and stored_ct is not None:
                    live_ct = _runner._pid_create_time(pid_val)
                    try:
                        same_proc = live_ct is not None and (
                            abs(live_ct - float(stored_ct)) <= _runner._PID_CTIME_TOLERANCE_S
                        )
                    except (TypeError, ValueError):
                        same_proc = False
                    if not same_proc:
                        pid_val = 0
                guard = entry.get("job_guard")
                if pid_val > 0 or guard is not None:
                    try:
                        await asyncio.to_thread(cancel_process_tree, pid_val, job_guard=guard)
                    except Exception:
                        pass
                try:
                    agent.emit_work_order_event(order_id, "fenced", {"reason": "daemon_drain"})
                except Exception:
                    pass
                agent.unregister_active_order(order_id)
        svc = self._inventory_service
        if svc is not None and self._owns_inventory:
            try:
                await svc.stop()
            except Exception:
                pass
        await self._stop_loopback_ipc()
        if self._lock is not None:
            try:
                self._lock.release()
            except Exception:
                pass
            self._lock = None
        self._started = False
        if self._stopped is not None:
            self._stopped.set()

    # -- hardened 127.0.0.1 loopback IPC (F3, F7) -----------------------------

    async def _start_loopback_ipc(self, *, port: int = 0) -> Dict[str, Any]:
        if not self._loopback_token:
            self._loopback_token = secrets.token_urlsafe(32)
        server = await asyncio.start_server(
            self._handle_loopback_client,
            host="127.0.0.1",
            port=int(port),
        )
        self._loopback_server = server
        bound = int(server.sockets[0].getsockname()[1]) if server.sockets else int(port)
        self._loopback_port_bound = bound
        try:
            _runner._atomic_write_json_0600(
                self._state_file,
                {
                    "pid": os.getpid(),
                    "host": "127.0.0.1",
                    "port": bound,
                    "loopback_token": self._loopback_token,
                    "device_id": self.device_id,
                    "workspaces": [a.workspace_id for a in self.agents],
                    "daemon_gen_id": self.daemon_gen_id,
                    "started_at": time.time(),
                },
            )
        except OSError:
            pass
        return {
            "ok": True,
            "host": "127.0.0.1",
            "port": bound,
            "loopback_token": self._loopback_token,
            "state_file": str(self._state_file),
        }

    async def _stop_loopback_ipc(self) -> None:
        if self._loopback_server is not None:
            self._loopback_server.close()
            try:
                await self._loopback_server.wait_closed()
            except Exception:
                pass
            self._loopback_server = None
            self._loopback_port_bound = None

    def _agent_for_frame(self, frame: Dict[str, Any]) -> Optional[EdgeWorkspaceAgent]:
        ws_id = str(frame.get("workspace_id") or "").strip()
        if ws_id:
            return self._ws_agent_index.get(ws_id)
        order_id = str(frame.get("order_id") or "").strip()
        if order_id:
            for agent in self.agents:
                if order_id in agent._active_order_controls:
                    return agent
        return None

    def _workspaces_payload(self, include_paths: bool) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for ws in self.load_registry().get("workspaces") or []:
            if not isinstance(ws, dict):
                continue
            entry: Dict[str, Any] = {
                "workspace_id": ws.get("workspace_id", ""),
                "label": ws.get("label", ""),
                "state": ws.get("state", ""),
                "local_admin": bool(ws.get("local_admin")),
            }
            if include_paths:
                entry["root"] = ws.get("root", "")
            out.append(entry)
        return out

    def _harnesses_payload(self) -> List[Dict[str, Any]]:
        svc = self._inventory_service
        if svc is None:
            return []
        try:
            snap = svc.get_cached_snapshot()
            return list(snap) if isinstance(snap, list) else []
        except Exception:
            return []

    async def _handle_loopback_order(
        self,
        writer: asyncio.StreamWriter,
        body_obj: Dict[str, Any],
        *,
        idem_key: str = "",
    ) -> None:
        effective_idem = str(
            idem_key or body_obj.get("idempotency_key") or body_obj.get("request_id") or ""
        ).strip()
        # Serialize same-key POST /orders replays: two concurrent requests must
        # not both miss the idempotency cache and race the Cloud registration
        # (409 order_exists) — the loser gets the cached 200 duplicate instead.
        idem_lock = (
            self._orders_idem_locks.setdefault(effective_idem, asyncio.Lock())
            if effective_idem
            else None
        )
        if idem_lock is not None:
            await idem_lock.acquire()
        try:
            await self._handle_loopback_order_locked(
                writer, body_obj, effective_idem=effective_idem
            )
        finally:
            if idem_lock is not None:
                idem_lock.release()
                if len(self._orders_idem_locks) > _runner._ORDERS_IDEM_LOCK_MAX:
                    for stale_key in [
                        k
                        for k in self._orders_idem_locks
                        if k != effective_idem and not self._orders_idem_locks[k].locked()
                    ]:
                        self._orders_idem_locks.pop(stale_key, None)

    async def _handle_loopback_order_locked(
        self,
        writer: asyncio.StreamWriter,
        body_obj: Dict[str, Any],
        *,
        effective_idem: str = "",
    ) -> None:
        try:
            from botex.edge.adapters import normalize_mode_request, paid_ceiling_violations
            from botex.edge.workspaces import get_workspace, validate_workspace_root_realpath
        except ImportError:
            await _runner._write_loopback_http_response(
                writer, 500, {"ok": False, "error": "workspaces_module_unavailable"}
            )
            return
        order = body_obj.get("order") if isinstance(body_obj.get("order"), dict) else dict(body_obj)
        order_id = str(order.get("order_id") or body_obj.get("order_id") or "").strip()
        orders_store = _runner.EdgeActiveOrdersStore(self._swarm_home / "active_orders.json")
        if effective_idem:
            existing_idem = orders_store.get_idempotency(effective_idem)
            if existing_idem is not None:
                prev_oid = str(existing_idem.get("order_id") or "")
                if order_id and prev_oid and prev_oid != order_id:
                    await _runner._write_loopback_http_response(
                        writer, 409, {"ok": False, "error": "idem_key_conflict"}
                    )
                    return
                cached_resp = dict(
                    existing_idem.get("response") or {"ok": True, "order_id": prev_oid}
                )
                cached_resp["duplicate"] = True
                await _runner._write_loopback_http_response(writer, 200, cached_resp)
                return

        target_ws = str(body_obj.get("workspace_id") or order.get("workspace_id") or "").strip()
        if not target_ws:
            await _runner._write_loopback_http_response(
                writer, 400, {"ok": False, "error": "missing_workspace_id"}
            )
            return
        ws_entry = get_workspace(target_ws, path=self._workspaces_file)
        if ws_entry is None:
            await _runner._write_loopback_http_response(
                writer, 404, {"ok": False, "error": "workspace_not_found"}
            )
            return
        raw_mode = order.get("mode_request")
        if raw_mode is None:
            raw_mode = order.get("mode")
        if raw_mode is None:
            raw_mode = body_obj.get("mode")
        mode, mode_err = normalize_mode_request(raw_mode, default="readonly")
        dispatch_hint = str(order.get("dispatch") or body_obj.get("dispatch") or "").strip().lower()
        hold_requested = bool(order.get("hold") is True or body_obj.get("hold") is True) or (
            dispatch_hint == "queue"
        )
        # F7: non-local_admin workspaces stay at the $0 / branch-only ceiling.
        # Mutating modes for non-admin workspaces must come from the
        # authenticated cloud register_work_order path; a caller-supplied
        # confirmation envelope is not daemon-verifiable proof (CWE-807).
        if hold_requested:
            if mode_err is not None:
                await _runner._write_loopback_http_response(
                    writer, 400, {"ok": False, "error": "invalid_mode_request"}
                )
                return
            try:
                validate_workspace_root_realpath(ws_entry.get("root") or "")
            except (OSError, TypeError, ValueError):
                await _runner._write_loopback_http_response(
                    writer, 403, {"ok": False, "error": "workspace_root_invalid"}
                )
                return
            violations = paid_ceiling_violations(order, body_obj)
            if violations:
                await _runner._write_loopback_http_response(
                    writer,
                    403,
                    {"ok": False, "error": "paid_ceiling_exceeded", "violations": violations},
                )
                return
        elif not bool(ws_entry.get("local_admin")):
            if mode_err is not None or mode not in _runner._ORDERS_ALLOWED_MODES:
                await _runner._write_loopback_http_response(
                    writer, 403, {"ok": False, "error": "mode_exceeds_ceiling"}
                )
                return
            violations = paid_ceiling_violations(order, body_obj)
            if violations:
                await _runner._write_loopback_http_response(
                    writer,
                    403,
                    {"ok": False, "error": "paid_ceiling_exceeded", "violations": violations},
                )
                return
        if not order_id:
            await _runner._write_loopback_http_response(
                writer, 400, {"ok": False, "error": "missing_order_id"}
            )
            return
        if self._draining:
            await _runner._write_loopback_http_response(
                writer, 409, {"ok": False, "error": "draining"}
            )
            return
        agent = self._ws_agent_index.get(target_ws)
        if agent is None:
            await _runner._write_loopback_http_response(
                writer, 409, {"ok": False, "error": "no_active_agent"}
            )
            return
        target_harness = str(
            body_obj.get("target_harness") or order.get("target_harness") or "botex"
        )
        goal = str(order.get("goal") or order.get("prompt") or body_obj.get("goal") or "").strip()
        if not goal:
            goal = f"Loopback order {order_id}"
        reg_payload: Dict[str, Any] = {
            "order_id": order_id,
            "workspace_id": target_ws,
            "goal": goal,
            "mode_request": mode or "readonly",
            "target_harness": target_harness,
        }
        if isinstance(order.get("handoff_policy"), dict):
            reg_payload["handoff_policy"] = order["handoff_policy"]
        for optional_key in ("verify", "scope", "bot_slug", "base_ref"):
            if optional_key in order:
                reg_payload[optional_key] = order[optional_key]
            elif optional_key in body_obj:
                reg_payload[optional_key] = body_obj[optional_key]
        reg_res = await agent.register_work_order_with_cloud(reg_payload)
        if not reg_res.get("ok"):
            err_code = str(reg_res.get("error") or "registration_unavailable")
            if hold_requested and err_code == "registration_unavailable":
                _runner._spool_pending_loopback_order(self._swarm_home, reg_payload)
                reply = {
                    "ok": True,
                    "order_id": order_id,
                    "status": "buffered_offline",
                    "held": True,
                }
                await _runner._write_loopback_http_response(writer, 202, reply)
                return
            http_status = (
                503
                if err_code == "registration_unavailable"
                else (403 if err_code == "insufficient_scope" else 409)
            )
            await _runner._write_loopback_http_response(
                writer, http_status, {"ok": False, "error": err_code}
            )
            return
        if hold_requested:
            reply = {"ok": True, "order_id": order_id, "status": "QUEUED", "held": True}
            if effective_idem:
                orders_store.set_idempotency(effective_idem, order_id, reply)
            await _runner._write_loopback_http_response(writer, 200, reply)
            return
        try:
            fencing_epoch = int(body_obj.get("fencing_epoch") or order.get("epoch") or 0)
        except (TypeError, ValueError):
            fencing_epoch = 0
        if bool(ws_entry.get("local_admin")):
            dispatch_order = dict(order)
        else:
            # F7 ceiling: non-local_admin dispatches are rebuilt from an explicit
            # field allowlist, so raw ``argv``/``command`` payloads can never
            # reach the spawn path — ``build_harness_argv`` stays the only source.
            dispatch_order = {
                key: order[key]
                for key in (
                    "order_id",
                    "goal",
                    "prompt",
                    "mode_request",
                    "epoch",
                    "workspace_id",
                    "target_harness",
                    "handoff_policy",
                    "verify",
                    "scope",
                    "bot_slug",
                    "base_ref",
                )
                if key in order
            }
        # translate_work_order requires the order identity inside the payload,
        # including the {"order": {"goal": ...}} loopback body shape.
        dispatch_order["order_id"] = order_id
        if "mode_request" not in dispatch_order or not dispatch_order.get("mode_request"):
            dispatch_order["mode_request"] = mode or "readonly"
        frame = {
            "type": _runner._DISPATCH_WORK_ORDER_TYPE,
            "request_id": str(body_obj.get("request_id") or f"lb-{secrets.token_hex(4)}"),
            "order_id": order_id,
            "workspace_id": target_ws,
            "fencing_token": str(body_obj.get("fencing_token") or "") or secrets.token_urlsafe(24),
            "fencing_epoch": fencing_epoch,
            "mode_default": "readonly",
            "order": dispatch_order,
            "target_harness": target_harness,
        }
        reply = await agent.handle_control_frame(frame)
        status = 200 if reply.get("ok") else 409
        if status == 200 and effective_idem:
            orders_store.set_idempotency(effective_idem, order_id, reply)
        await _runner._write_loopback_http_response(writer, status, reply)

    # -- Voice Conversation Lane (Plan 070) -----------------------------------

    @staticmethod
    def _push_stream_event(entry: Dict[str, Any], event: Optional[Dict[str, Any]]) -> None:
        sq = entry.get("stream_queue")
        if sq is None:
            return
        try:
            if sq.full():
                try:
                    sq.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            sq.put_nowait(event)
        except Exception:
            pass

    def _record_voice_turn_audit(
        self,
        request_id: str,
        payload: Dict[str, Any],
        entry: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Append one voice-turn audit record to ``voice_chat_turns.jsonl``.

        Local mirror of the Cloud-side ledger: survives VPS outages so an
        offline retro-audit still shows what the assistant lane attempted.
        Never raises — audit must not break the voice path.
        """
        try:
            entry = entry or {}
            agent = entry.get("agent")
            ws_id = sanitize_identifier(
                str(entry.get("workspace_id") or getattr(agent, "workspace_id", "") or "")
            )
            payload = payload or {}
            if payload.get("offline") is True:
                status = "offline"
            elif payload.get("ok") is False:
                status = "error"
            else:
                status = "done"
            try:
                cost_usd = max(0.0, float(payload.get("cost_usd") or 0.0))
            except (TypeError, ValueError):
                cost_usd = 0.0
            t0 = entry.get("t0")
            record = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "lane": "voice_readonly_edge",
                "device_id": sanitize_identifier(
                    str(getattr(agent, "device_id", "") or self.device_id or "")
                ),
                "workspace_id": ws_id,
                "request_id": str(request_id or "")[:64],
                "session_id": sanitize_identifier(str(payload.get("session_id") or ""))[:64],
                "status": status,
                "provider": str(payload.get("provider") or "")[:80],
                "model": str(payload.get("model") or "")[:160],
                "cost_usd": cost_usd,
                "degraded": payload.get("degraded") is True,
                "error": sanitize_identifier(str(payload.get("error") or ""))[:64],
                "duration_ms": (
                    int((time.monotonic() - t0) * 1000) if isinstance(t0, (int, float)) else 0
                ),
            }
            path = (self._swarm_home or default_swarm_home()) / _runner._VOICE_TURN_AUDIT_FILENAME
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            _LOG.debug("voice turn audit append failed", exc_info=True)

    def _settle_assistant_chat(self, request_id: str, payload: Dict[str, Any]) -> None:
        entry = self._pending_assistant_chats.get(request_id) or {}
        fut = entry.get("future")
        if fut is not None and not fut.done():
            fut.set_result(payload)
        if entry.get("stream_queue") is not None:
            self._push_stream_event(entry, {"_settled": True, "payload": dict(payload)})
            self._push_stream_event(entry, None)
        self._record_voice_turn_audit(request_id, payload, entry)

    def _fail_pending_assistant_chats(self, agent: Any = None) -> None:
        """Fail every pending voice turn (optionally one agent's) as offline."""
        for request_id, entry in list(self._pending_assistant_chats.items()):
            if agent is None or entry.get("agent") is agent:
                self._settle_assistant_chat(request_id, dict(_runner._ASSISTANT_OFFLINE_REPLY))

    def _publish_swarm_watch_frame(self, frame: Dict[str, Any]) -> int:
        """Fan out a Swarm Watch frame to loopback SSE queues (drop-oldest on backpressure)."""
        if not self._watch_subscribers:
            return 0
        delivered = 0
        for q in list(self._watch_subscribers):
            try:
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                q.put_nowait(dict(frame))
                delivered += 1
            except Exception:
                pass
        return delivered

    def _on_assistant_frame(self, agent: Any, frame: Optional[Dict[str, Any]]) -> None:
        """Sink for Cloud ``assistant_chat_*`` and ``swarm_watch_*`` frames."""
        if frame is None:
            self._fail_pending_assistant_chats(agent)
            return
        ftype = frame.get("type")
        if ftype == "swarm_watch_event":
            self._publish_swarm_watch_frame(frame)
            return
        if ftype == "swarm_watch_policy":
            pol = frame.get("policy")
            if isinstance(pol, dict):
                self._watch_policy_cache = dict(pol)
            self._publish_swarm_watch_frame(frame)
            return
        if ftype == "swarm_watch_policy_res":
            req_id = str(frame.get("request_id") or "")
            pol = frame.get("policy")
            if isinstance(pol, dict):
                self._watch_policy_cache = dict(pol)
            fut = self._pending_watch_policy_reqs.get(req_id)
            if fut is not None and not fut.done():
                fut.set_result(dict(frame))
            return
        request_id = str(frame.get("request_id") or "")
        entry = self._pending_assistant_chats.get(request_id)
        if entry is None:
            return
        if ftype == "assistant_chat_delta":
            delta = frame.get("delta")
            if isinstance(delta, str) and delta:
                masked_delta = mask_secrets(delta)
                entry["deltas"].append(masked_delta)
                self._push_stream_event(entry, {"event": "delta", "delta": masked_delta})
        elif ftype == "assistant_chat_error":
            self._settle_assistant_chat(
                request_id,
                {
                    "ok": False,
                    "error": sanitize_identifier(str(frame.get("error") or ""))
                    or "assistant_error",
                    "detail": mask_secrets(str(frame.get("detail") or ""))[:256],
                },
            )
        else:
            self._settle_assistant_chat(request_id, frame)

    async def _handle_loopback_assistant_events(
        self,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Stream Swarm Watch events over loopback SSE (``GET /assistant/events``)."""
        headers = (
            "HTTP/1.1 200 OK\r\n"
            "Content-Type: text/event-stream; charset=utf-8\r\n"
            "Cache-Control: no-cache\r\n"
            "Connection: keep-alive\r\n"
            "\r\n"
        )
        writer.write(headers.encode("ascii"))
        await writer.drain()
        q: asyncio.Queue[Dict[str, Any]] = asyncio.Queue(maxsize=self._watch_queue_max)
        self._watch_subscribers.add(q)
        try:
            if isinstance(self._watch_policy_cache, dict):
                init_payload = json.dumps(
                    {"type": "swarm_watch_policy", "policy": self._watch_policy_cache},
                    ensure_ascii=False,
                )
                writer.write(f"event: swarm_watch_policy\ndata: {init_payload}\n\n".encode("utf-8"))
                await writer.drain()
            while not self._draining:
                try:
                    item = await asyncio.wait_for(
                        q.get(), timeout=_runner._SWARM_WATCH_SSE_HEARTBEAT_S
                    )
                except asyncio.TimeoutError:
                    writer.write(b": heartbeat\n\n")
                    await writer.drain()
                    continue
                ev_type = sanitize_identifier(str(item.get("type") or "swarm_watch_event"))
                data_str = json.dumps(item, ensure_ascii=False)
                writer.write(f"event: {ev_type}\ndata: {data_str}\n\n".encode("utf-8"))
                await writer.drain()
        except (ConnectionError, BrokenPipeError, asyncio.CancelledError):
            pass
        finally:
            self._watch_subscribers.discard(q)

    async def _handle_loopback_watch_policy(
        self,
        writer: asyncio.StreamWriter,
        method: str,
        body_obj: Dict[str, Any],
    ) -> None:
        """Relay ``GET/PUT /assistant/watch-policy`` to Cloud over WSS without Cloud tokens."""
        from botex.voice.swarm_watch import SwarmWatchPolicy

        action = "set" if method == "PUT" else "get"
        agent = next((a for a in self.agents if a._ws is not None), None)
        if agent is None or agent._ws is None:
            if action == "set":
                merged = dict(self._watch_policy_cache or SwarmWatchPolicy().to_dict())
                if isinstance(body_obj, dict):
                    merged.update(body_obj)
                self._watch_policy_cache = SwarmWatchPolicy.from_dict(merged).to_dict()
            pol = dict(self._watch_policy_cache or SwarmWatchPolicy().to_dict())
            await _runner._write_loopback_http_response(
                writer, 200, {"ok": True, "offline": True, "policy": pol}
            )
            return
        req_id = f"swp_{uuid.uuid4().hex[:10]}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Dict[str, Any]] = loop.create_future()
        self._pending_watch_policy_reqs[req_id] = fut
        frame: Dict[str, Any] = {
            "type": "swarm_watch_policy_req",
            "request_id": req_id,
            "action": action,
        }
        if action == "set":
            frame["policy"] = dict(body_obj) if isinstance(body_obj, dict) else {}
        try:
            await agent._send_json(agent._ws, frame, priority=_runner.QOS_PRIORITY_CONTROL)
            res = await asyncio.wait_for(fut, timeout=_runner._SWARM_WATCH_POLICY_TIMEOUT_S)
            await _runner._write_loopback_http_response(writer, 200, res)
        except Exception:
            pol = dict(self._watch_policy_cache or SwarmWatchPolicy().to_dict())
            await _runner._write_loopback_http_response(
                writer, 200, {"ok": True, "offline": True, "policy": pol}
            )
        finally:
            self._pending_watch_policy_reqs.pop(req_id, None)

    @staticmethod
    async def _assistant_chat_roundtrip(
        agent: Any,
        ws: Any,
        frame: Dict[str, Any],
        fut: asyncio.Future[Dict[str, Any]],
    ) -> Dict[str, Any]:
        try:
            await agent._send_json(ws, frame, priority=_runner.QOS_PRIORITY_CONTROL)
        except Exception:
            return dict(_runner._ASSISTANT_OFFLINE_REPLY)
        return await fut

    async def _handle_loopback_assistant_chat(
        self,
        writer: asyncio.StreamWriter,
        body_obj: Dict[str, Any],
        *,
        accept_sse: bool = False,
    ) -> None:
        raw_text = body_obj.get("text")
        if not isinstance(raw_text, str) or not raw_text.strip():
            await _runner._write_loopback_http_response(
                writer, 400, {"ok": False, "error": "empty_text"}
            )
            return
        ws_id = str(body_obj.get("workspace_id") or "").strip() or (
            self.agents[0].workspace_id if self.agents else ""
        )
        agent = self._ws_agent_index.get(ws_id)
        cloud_online = (
            not self._draining
            and agent is not None
            and agent._ws is not None
            and bool(agent._session_established)
        )
        stream_requested = bool(body_obj.get("stream")) or bool(accept_sse)
        lane_active = (
            getattr(getattr(self, "_assistant_lane", None), "config", None) is not None
            and self._assistant_lane.config.mode == "active"
        )
        # Voice turns are never spooled: without a hand-shaked live session the
        # caller gets an immediate offline answer unless local Tier-0 lane is active.
        if not cloud_online and not (stream_requested and lane_active):
            self._record_voice_turn_audit(
                "",
                dict(_runner._ASSISTANT_OFFLINE_REPLY),
                {
                    "agent": agent,
                    "workspace_id": ws_id,
                },
            )
            await _runner._write_loopback_http_response(
                writer, 503, dict(_runner._ASSISTANT_OFFLINE_REPLY)
            )
            return
        ws = agent._ws if agent is not None else None
        raw_sid = body_obj.get("session_id")
        session_id = sanitize_identifier(raw_sid) if isinstance(raw_sid, str) else ""
        raw_locale = body_obj.get("locale")
        locale = (
            raw_locale.strip()
            if isinstance(raw_locale, str)
            and _runner._ASSISTANT_LOCALE_RE.fullmatch(raw_locale.strip())
            else _runner._ASSISTANT_DEFAULT_LOCALE
        )
        intent_kind = str(body_obj.get("intent_kind") or "CONVERSATION").strip().upper()
        raw_tid = body_obj.get("turn_id")
        turn_id = str(raw_tid).strip() if isinstance(raw_tid, str) else ""
        request_id = str(uuid.uuid4())
        fut: asyncio.Future[Dict[str, Any]] = asyncio.get_running_loop().create_future()
        stream_q: Optional[asyncio.Queue[Optional[Dict[str, Any]]]] = (
            asyncio.Queue(maxsize=256) if stream_requested else None
        )
        entry: Dict[str, Any] = {
            "future": fut,
            "deltas": [],
            "agent": agent,
            "stream_queue": stream_q,
            "workspace_id": ws_id,
        }
        self._pending_assistant_chats[request_id] = entry
        frame = {
            "type": _runner._ASSISTANT_CHAT_REQ_TYPE,
            "request_id": request_id,
            "workspace_id": ws_id,
            "scope": f"assistant:{ws_id}",
            "text": mask_secrets(raw_text.strip()),
            "session_id": session_id,
            "locale": locale,
            "profile": _runner._ASSISTANT_PROFILE,
        }
        if turn_id:
            frame["turn_id"] = turn_id
        t0 = time.monotonic()
        entry["t0"] = t0
        if stream_requested and stream_q is not None:
            try:
                await self._stream_loopback_assistant_chat(
                    writer,
                    agent,
                    ws,
                    frame,
                    entry,
                    stream_q,
                    session_id,
                    t0,
                    intent_kind=intent_kind,
                    cloud_online=cloud_online,
                )
            finally:
                self._pending_assistant_chats.pop(request_id, None)
            return
        try:
            payload = await asyncio.wait_for(
                self._assistant_chat_roundtrip(agent, ws, frame, fut),
                timeout=self._assistant_chat_timeout_s,
            )
        except asyncio.TimeoutError:
            self._record_voice_turn_audit(
                request_id,
                {"ok": False, "error": "assistant_timeout", "session_id": session_id},
                entry,
            )
            await _runner._write_loopback_http_response(
                writer, 504, {"ok": False, "error": "assistant_timeout"}
            )
            return
        finally:
            self._pending_assistant_chats.pop(request_id, None)
        await self._write_assistant_chat_result(writer, payload, entry, session_id, t0)

    async def _stream_loopback_assistant_chat(
        self,
        writer: asyncio.StreamWriter,
        agent: Any,
        ws: Any,
        frame: Dict[str, Any],
        entry: Dict[str, Any],
        stream_q: "asyncio.Queue[Optional[Dict[str, Any]]]",
        session_id: str,
        t0: float,
        *,
        intent_kind: str = "CONVERSATION",
        cloud_online: bool = True,
    ) -> None:
        """Stream assistant chat deltas/done/error over loopback SSE via AssistantLaneRouter."""
        lane = getattr(self, "_assistant_lane", None)
        use_lane = lane is not None and getattr(getattr(lane, "config", None), "mode", "off") in (
            "shadow",
            "active",
        )

        if not use_lane:
            if not cloud_online or agent is None or ws is None:
                await _runner._write_loopback_http_response(
                    writer, 503, dict(_runner._ASSISTANT_OFFLINE_REPLY)
                )
                return
            try:
                await agent._send_json(ws, frame, priority=_runner.QOS_PRIORITY_CONTROL)
            except Exception:
                self._record_voice_turn_audit(
                    str(frame.get("request_id") or ""),
                    dict(_runner._ASSISTANT_OFFLINE_REPLY),
                    entry,
                )
                await _runner._write_loopback_http_response(
                    writer, 503, dict(_runner._ASSISTANT_OFFLINE_REPLY)
                )
                return

        sse_headers = (
            "HTTP/1.1 200 OK\r\n"
            "Content-Type: text/event-stream; charset=utf-8\r\n"
            "Cache-Control: no-cache\r\n"
            "Connection: close\r\n"
            "\r\n"
        )
        writer.write(sse_headers.encode("ascii"))
        await writer.drain()

        async def _cloud_stream():
            if not cloud_online or agent is None or ws is None:
                yield {"event": "error", "data": dict(_runner._ASSISTANT_OFFLINE_REPLY)}
                return
            if use_lane:
                try:
                    await agent._send_json(ws, frame, priority=_runner.QOS_PRIORITY_CONTROL)
                except Exception:
                    self._record_voice_turn_audit(
                        str(frame.get("request_id") or ""),
                        dict(_runner._ASSISTANT_OFFLINE_REPLY),
                        entry,
                    )
                    yield {"event": "error", "data": dict(_runner._ASSISTANT_OFFLINE_REPLY)}
                    return

            deadline = t0 + self._assistant_chat_timeout_s
            audit_timeout = {"ok": False, "error": "assistant_timeout"}
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    self._record_voice_turn_audit(
                        str(frame.get("request_id") or ""), audit_timeout, entry
                    )
                    yield {"event": "error", "data": {"ok": False, "error": "assistant_timeout"}}
                    return
                try:
                    item = await asyncio.wait_for(stream_q.get(), timeout=rem)
                except asyncio.TimeoutError:
                    self._record_voice_turn_audit(
                        str(frame.get("request_id") or ""), audit_timeout, entry
                    )
                    yield {"event": "error", "data": {"ok": False, "error": "assistant_timeout"}}
                    return
                if item is None:
                    return
                if item.get("event") == "delta":
                    yield {"event": "delta", "data": {"delta": item.get("delta") or ""}}
                    continue
                if item.get("_settled"):
                    payload = item.get("payload") or {}
                    if payload.get("offline") is True:
                        yield {"event": "error", "data": dict(_runner._ASSISTANT_OFFLINE_REPLY)}
                        return
                    if payload.get("ok") is False:
                        yield {
                            "event": "error",
                            "data": {
                                "ok": False,
                                "error": payload.get("error") or "assistant_error",
                                "detail": payload.get("detail") or "",
                            },
                        }
                        return
                    reply = payload.get("reply")
                    if not isinstance(reply, str) or not reply.strip():
                        reply = "".join(entry.get("deltas") or [])
                    cost = payload.get("cost_usd")
                    if (
                        isinstance(cost, bool)
                        or not isinstance(cost, (int, float))
                        or not math.isfinite(cost)
                    ):
                        cost = 0.0
                    yield {
                        "event": "done",
                        "data": {
                            "ok": True,
                            "reply": mask_secrets(reply),
                            "session_id": sanitize_identifier(payload.get("session_id"))
                            or session_id,
                            "model": mask_secrets(str(payload.get("model") or "")),
                            "cost_usd": float(cost),
                            "latency_ms": int((time.monotonic() - t0) * 1000),
                        },
                    }
                    return

        if use_lane:
            from botex.edge.voice_context import load_workspace_briefing

            ws_root = getattr(agent, "workspace_root", None) if agent is not None else None
            briefing = load_workspace_briefing(ws_root) if ws_root else ""
            egress_policy = getattr(self, "_voice_egress_policy", "local_only")
            req_meta = {
                "text": str(frame.get("text") or ""),
                "intent_kind": intent_kind,
                "turn_id": str(frame.get("turn_id") or ""),
                "session_id": session_id,
            }
            cloud_fn = _cloud_stream if cloud_online else None
            ev_iter = lane.stream_turn(
                req_meta,
                cloud_stream_fn=cloud_fn,
                briefing=briefing,
                egress_policy=egress_policy,
            )
        else:
            ev_iter = _cloud_stream()

        async for ev in ev_iter:
            ev_kind = str(ev.get("event") or "error")
            ev_data = dict(ev.get("data") or {})
            if ev_kind == "done":
                if "reply" in ev_data and isinstance(ev_data["reply"], str):
                    ev_data["reply"] = mask_secrets(ev_data["reply"])
                ev_data.setdefault("session_id", session_id)
                ev_data.setdefault("latency_ms", int((time.monotonic() - t0) * 1000))
            payload_str = json.dumps(ev_data, ensure_ascii=False)
            writer.write(f"event: {ev_kind}\ndata: {payload_str}\n\n".encode("utf-8"))
            await writer.drain()
            if ev_kind in ("done", "error"):
                return

    @staticmethod
    async def _write_assistant_chat_result(
        writer: asyncio.StreamWriter,
        payload: Dict[str, Any],
        entry: Dict[str, Any],
        session_id: str,
        t0: float,
    ) -> None:
        if payload.get("offline") is True:
            await _runner._write_loopback_http_response(
                writer, 503, dict(_runner._ASSISTANT_OFFLINE_REPLY)
            )
            return
        if payload.get("ok") is False:
            await _runner._write_loopback_http_response(
                writer,
                502,
                {
                    "ok": False,
                    "error": payload.get("error") or "assistant_error",
                    "detail": payload.get("detail") or "",
                },
            )
            return
        reply = payload.get("reply")
        if not isinstance(reply, str) or not reply.strip():
            reply = "".join(entry.get("deltas") or [])
        cost = payload.get("cost_usd")
        if isinstance(cost, bool) or not isinstance(cost, (int, float)) or not math.isfinite(cost):
            cost = 0.0
        resp_body: Dict[str, Any] = {
            "ok": True,
            "reply": mask_secrets(reply),
            "session_id": sanitize_identifier(payload.get("session_id")) or session_id,
            "degraded": payload.get("degraded") is True,
            "cost_usd": max(0.0, float(cost)),
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "model": mask_secrets(str(payload.get("model") or ""))[:128],
            "ephemeral": payload.get("ephemeral") is not False,
        }
        raw_card = payload.get("action_card")
        if isinstance(raw_card, dict) and str(raw_card.get("goal") or "").strip():
            resp_body["action_card"] = {
                "goal": mask_secrets(str(raw_card.get("goal") or ""))[:400],
                "mode": "edit" if str(raw_card.get("mode") or "").lower() == "edit" else "readonly",
                "target_harness": sanitize_identifier(
                    str(raw_card.get("target_harness") or "botex")
                )
                or "botex",
                "repo_hint": mask_secrets(str(raw_card.get("repo_hint") or ""))[:80],
                "workspace_id": sanitize_identifier(str(raw_card.get("workspace_id") or "")),
                "cost_hint": mask_secrets(str(raw_card.get("cost_hint") or ""))[:40],
                "hold": True,
            }
        await _runner._write_loopback_http_response(writer, 200, resp_body)

    async def _handle_loopback_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            parsed = await _runner._read_and_auth_loopback_request(
                reader,
                writer,
                bound_port=int(self._loopback_port_bound or 0),
                expected_token=self._loopback_token,
                write_http=_runner._write_loopback_http_response,
                handle_json_line=self._handle_loopback_json_line,
            )
            if parsed is None:
                return
            method, path_only, query, headers, body_obj = parsed

            if path_only.startswith("/status") or (method == "GET" and path_only == "/"):
                await _runner._write_loopback_http_response(
                    writer,
                    200,
                    {
                        "ok": True,
                        "status": "running",
                        "pid": os.getpid(),
                        "device_id": self.device_id,
                        "workspaces": [a.workspace_id for a in self.agents],
                        "draining": self._draining,
                        "loopback_port": self._loopback_port_bound,
                    },
                )
                return

            if method == "GET" and path_only.startswith("/workspaces"):
                include_paths = query.get("include_paths") == ["1"]
                await _runner._write_loopback_http_response(
                    writer,
                    200,
                    {
                        "ok": True,
                        "workspaces": self._workspaces_payload(include_paths),
                    },
                )
                return

            if method == "GET" and path_only.startswith("/harnesses"):
                await _runner._write_loopback_http_response(
                    writer,
                    200,
                    {"ok": True, "harnesses": self._harnesses_payload()},
                )
                return

            if method == "POST" and path_only.startswith("/orders"):
                await self._handle_loopback_order(
                    writer,
                    body_obj,
                    idem_key=headers.get("idempotency-key", "").strip(),
                )
                return

            if method == "POST" and path_only.startswith("/control"):
                frame = body_obj.get("frame")
                ftype = (
                    str(frame.get("type") or "").strip().lower() if isinstance(frame, dict) else ""
                )
                if not isinstance(frame, dict) or ftype not in _runner.LOOPBACK_CONTROL_ALLOWLIST:
                    await _runner._write_loopback_http_response(
                        writer,
                        400,
                        {"ok": False, "error": "forbidden_control_frame_type"},
                    )
                    return
                if ftype in _runner.TYPED_CONTROL_FRAME_TYPES and (
                    not str(frame.get("fencing_token") or "").strip()
                    or not str(frame.get("order_id") or "").strip()
                ):
                    await _runner._write_loopback_http_response(
                        writer,
                        400,
                        {"ok": False, "error": "missing_fencing_token_or_order_id"},
                    )
                    return
                target_agent = self._agent_for_frame(frame)
                if body_obj.get("local_exec"):
                    if target_agent is None:
                        await _runner._write_loopback_http_response(
                            writer, 409, {"ok": False, "error": "no_active_agent"}
                        )
                        return
                    ctrl_reply = await target_agent.handle_control_frame(frame)
                    status_code = 200 if ctrl_reply.get("ok") else 409
                    await _runner._write_loopback_http_response(writer, status_code, ctrl_reply)
                    return
                if target_agent is not None and target_agent._ws is not None:
                    await target_agent._send_json(
                        target_agent._ws,
                        frame,
                        priority=_runner.QOS_PRIORITY_CONTROL,
                    )
                    await _runner._write_loopback_http_response(
                        writer, 200, {"ok": True, "dispatched": True}
                    )
                    return
                await _runner._write_loopback_http_response(
                    writer,
                    200,
                    {"ok": True, "dispatched": False, "reason": "no_active_ws"},
                )
                return

            if method == "POST" and path_only.startswith("/assistant/chat"):
                accept_sse = "text/event-stream" in headers.get("accept", "").lower()
                await self._handle_loopback_assistant_chat(writer, body_obj, accept_sse=accept_sse)
                return

            if method == "POST" and path_only.startswith("/assistant/telemetry"):
                try:
                    from botex.providers.analytics import record_voice_span

                    record_voice_span(
                        intent_kind=str(body_obj.get("intent_kind") or "CONVERSATION"),
                        tier=str(body_obj.get("tier") or "cloud"),
                        local_model=str(body_obj.get("local_model") or ""),
                        stt_ms=body_obj.get("stt_ms"),
                        ttfb_ms=body_obj.get("ttfb_ms"),
                        tts_ms=body_obj.get("tts_ms"),
                        barge_in=bool(body_obj.get("barge_in")),
                        escalated_reason=str(body_obj.get("escalated_reason") or ""),
                        feedback=str(body_obj.get("feedback") or ""),
                        turn_id=str(body_obj.get("turn_id") or ""),
                    )
                except Exception:
                    pass
                await _runner._write_loopback_http_response(writer, 200, {"ok": True})
                return

            if method in ("GET", "PUT") and path_only.startswith("/assistant/egress-policy"):
                from botex.edge.voice_context import normalize_egress_policy

                if method == "PUT":
                    self._voice_egress_policy = normalize_egress_policy(
                        body_obj.get("egress_policy")
                    )
                await _runner._write_loopback_http_response(
                    writer,
                    200,
                    {
                        "ok": True,
                        "egress_policy": getattr(self, "_voice_egress_policy", "local_only"),
                    },
                )
                return

            if method == "POST" and path_only.startswith("/assistant/memory-proposal"):
                from botex.edge.voice_context import submit_voice_memory_proposal

                ws_id = str(body_obj.get("workspace_id") or "").strip() or (
                    self.agents[0].workspace_id if self.agents else ""
                )
                agent = self._ws_agent_index.get(ws_id)
                ws_root = str(getattr(agent, "workspace_root", "") or "")
                res = submit_voice_memory_proposal(
                    str(body_obj.get("text") or ""),
                    workspace_dir=ws_root,
                    origin=str(body_obj.get("origin") or "voice_proposal"),
                )
                code = 200 if res.get("ok") else 400
                await _runner._write_loopback_http_response(writer, code, res)
                return

            if method == "POST" and path_only.startswith("/assistant/deep-research"):
                from botex.core.deep_research import run_deep_research

                topic = str(body_obj.get("topic") or "").strip()
                if not topic:
                    await _runner._write_loopback_http_response(
                        writer, 400, {"ok": False, "error": "empty_topic"}
                    )
                    return
                ws_id = str(body_obj.get("workspace_id") or "").strip() or (
                    self.agents[0].workspace_id if self.agents else ""
                )
                agent = self._ws_agent_index.get(ws_id)
                ws_root_str = str(getattr(agent, "workspace_root", "") or "")
                if not ws_root_str:
                    await _runner._write_loopback_http_response(
                        writer, 400, {"ok": False, "error": "workspace_not_found"}
                    )
                    return
                ws_root_path = Path(ws_root_str)
                proposal_db = ws_root_path / ".botex" / "memory" / ".truth_proposals.db"
                raw_urls = body_obj.get("urls")
                urls = (
                    [str(u).strip() for u in raw_urls if str(u).strip()]
                    if isinstance(raw_urls, list)
                    else None
                )
                try:
                    research_res = await asyncio.to_thread(
                        run_deep_research,
                        topic,
                        workspace_root=ws_root_path,
                        urls=urls,
                        proposal_db_path=proposal_db,
                    )
                    await _runner._write_loopback_http_response(
                        writer,
                        200,
                        {
                            "ok": True,
                            "topic": research_res.topic,
                            "slug": research_res.slug,
                            "osd_summary": research_res.osd_summary,
                            "spoken_summary": research_res.spoken_summary,
                            "artifact_ref": research_res.artifact_ref,
                            "proposal_id": research_res.proposal_id,
                            "status": research_res.status,
                            "citations": [
                                {"title": c.title, "source": c.source, "snippet": c.snippet}
                                for c in research_res.citations
                            ],
                        },
                    )
                except Exception as exc:
                    await _runner._write_loopback_http_response(
                        writer, 500, {"ok": False, "error": type(exc).__name__}
                    )
                return

            if method == "GET" and path_only.startswith("/assistant/mcp-pending"):
                svc = self._get_mcp_assistant()
                await _runner._write_loopback_http_response(
                    writer, 200, {"ok": True, "pending": svc.list_pending_proposals()}
                )
                return

            if method == "POST" and path_only.startswith("/assistant/mcp-confirm"):
                svc = self._get_mcp_assistant()
                approval_id = str(body_obj.get("approval_id") or "").strip()
                if not approval_id:
                    await _runner._write_loopback_http_response(
                        writer, 400, {"ok": False, "error": "missing_approval_id"}
                    )
                    return
                if str(body_obj.get("action") or "").strip().lower() == "cancel":
                    cancelled = svc.cancel_proposal(approval_id)
                    await _runner._write_loopback_http_response(
                        writer,
                        200 if cancelled else 409,
                        {"ok": cancelled, "status": "cancelled" if cancelled else "rejected"},
                    )
                    return
                outcome = await svc.confirm_tool(approval_id)
                code = (
                    200
                    if outcome.status == "executed"
                    else (409 if outcome.status == "rejected" else 502)
                )
                await _runner._write_loopback_http_response(
                    writer,
                    code,
                    {
                        "ok": outcome.status == "executed",
                        "status": outcome.status,
                        "tool_name": outcome.tool_name,
                        "result_text": outcome.result_text,
                        "error": outcome.error,
                    },
                )
                return

            if method == "GET" and path_only.startswith("/assistant/events"):
                await self._handle_loopback_assistant_events(writer)
                return

            if method in ("GET", "PUT") and path_only.startswith("/assistant/watch-policy"):
                await self._handle_loopback_watch_policy(writer, method, body_obj)
                return

            await _runner._write_loopback_http_response(
                writer, 404, {"ok": False, "error": "not_found"}
            )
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
                "workspaces": [a.workspace_id for a in self.agents],
                "loopback_port": self._loopback_port_bound,
            }
        else:
            resp = {"ok": True, "action": action}
        writer.write((json.dumps(resp) + "\n").encode("utf-8"))
        await writer.drain()
