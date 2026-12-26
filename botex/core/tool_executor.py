# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""
BoteX Tool Executor Abstraction
===============================
Decouples the autonomous engine loop from direct local filesystem/process
calls so local runs (``LocalToolExecutor``) and future remote edge bridges
share one explicit async execution & read-batching contract.
"""

from __future__ import annotations

import asyncio
import copy
import importlib
import inspect
import re
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

try:
    from botex.core.context_guard import read_scratchpad
    from botex.tools.exec_tools import run_command
    from botex.tools.file_tools import (
        create_file,
        delete_file,
        get_file_outline,
        list_dir,
        move_file,
        read_file,
        read_file_lines,
    )
    from botex.tools.net_tools import read_url
    from botex.tools.patch_engine import apply_patch
except (ImportError, ValueError):
    from context_guard import read_scratchpad
    from exec_tools import run_command
    from file_tools import (
        create_file,
        delete_file,
        get_file_outline,
        list_dir,
        move_file,
        read_file,
        read_file_lines,
    )
    from net_tools import read_url
    from patch_engine import apply_patch

READ_ONLY_TOOLS = frozenset(
    {
        "get_file_outline",
        "read_file_lines",
        "read_file",
        "list_dir",
        "read_url",
        "read_scratchpad",
        "read_memory",
        "recall_memory",
        "channel_messages",
    }
)


def is_remote_edge_executor(tool_executor: Optional[Any]) -> bool:
    """Return True when ``tool_executor`` routes workspace calls over Edge WSS."""
    if tool_executor is None:
        return False
    return bool(getattr(tool_executor, "is_remote_edge", False)) or (
        getattr(tool_executor, "_session", None) is not None
    )


def _load_worker_bridge() -> Any:
    """Return ``botex.memory.worker_bridge``, imported on first use rather than
    at module import: the bridge must never make this module (and with it every
    engine run) unimportable while it is absent or broken.

    Resolved by its full dotted name on purpose: ``botex.memory`` is aliased
    onto the ``memory.py`` module, so ``from botex.memory import worker_bridge``
    would load the file a second time under ``botex.memory.memory.*``.
    """
    try:
        return importlib.import_module("botex.memory.worker_bridge")
    except (ImportError, ValueError) as exc:
        # Fall back to the legacy flat layout only when the package layout is
        # unavailable; otherwise the first error names the real problem.
        flat_layout = isinstance(exc, ModuleNotFoundError) and exc.name in ("botex", "botex.memory")
        try:
            return importlib.import_module("memory.worker_bridge")
        except (ImportError, ValueError):
            if flat_layout:
                raise
            raise exc from None


def _worker_read_memory(memory_id: str, **kwargs: Any) -> Dict[str, Any]:
    """Sync proxy for ``worker_bridge.worker_read_memory`` (see ``_load_worker_bridge``)."""
    return _load_worker_bridge().worker_read_memory(memory_id, **kwargs)


async def _worker_recall_memory(query: str, **kwargs: Any) -> Dict[str, Any]:
    """Async proxy for ``worker_bridge.worker_recall_memory`` (see ``_load_worker_bridge``)."""
    return await _load_worker_bridge().worker_recall_memory(query, **kwargs)


def _load_channel_bridge() -> Any:
    """Return ``botex.core.channel_bridge``, imported lazily to keep engine startup isolated."""
    return importlib.import_module("botex.core.channel_bridge")


def _worker_channel_messages(channel_id: str = "", **kwargs: Any) -> Dict[str, Any]:
    """Sync proxy for ``channel_bridge.worker_channel_messages``."""
    return _load_channel_bridge().worker_channel_messages(channel_id, **kwargs)


def _worker_channel_post(channel_id: str = "", content: str = "", **kwargs: Any) -> Dict[str, Any]:
    """Sync proxy for ``channel_bridge.worker_channel_post``."""
    return _load_channel_bridge().worker_channel_post(channel_id, content, **kwargs)


def _accepts_kwarg(fn: Callable[..., Any], name: str) -> bool:
    """Return True if *fn* accepts *name* explicitly or via ``**kwargs``."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == name:
            return True
    return False


_EDGE_EXECUTOR_RESOLVER: Optional[Callable[[str], Optional[ToolExecutor]]] = None
_EDGE_WORKSPACE_REGISTRY: Optional[Callable[[str], bool]] = None
_OPAQUE_EDGE_WORKSPACE_RE = re.compile(r"^ws_[0-9a-f]{8,12}$")


def register_edge_executor_resolver(
    resolver: Optional[Callable[[str], Optional[ToolExecutor]]],
) -> None:
    """Register (or clear) the cloud edge-bridge resolver for logical edge workspaces."""
    global _EDGE_EXECUTOR_RESOLVER
    _EDGE_EXECUTOR_RESOLVER = resolver


def register_edge_workspace_registry(
    registry: Optional[Callable[[str], bool]],
) -> None:
    """Register the cloud-side lookup for non-opaque custom edge workspace ids."""
    global _EDGE_WORKSPACE_REGISTRY
    _EDGE_WORKSPACE_REGISTRY = registry


def is_edge_workspace_reference(workspace_ref: str) -> bool:
    """True when ``workspace_ref`` is explicitly or structurally an edge workspace reference."""
    raw = str(workspace_ref or "").strip()
    if not raw:
        return False
    if raw.startswith("edge://"):
        return True
    if raw.startswith("edge:") and raw.count(":") >= 2:
        return True
    if _OPAQUE_EDGE_WORKSPACE_RE.fullmatch(raw):
        return True
    registry = _EDGE_WORKSPACE_REGISTRY
    if registry is None:
        return False
    try:
        return bool(registry(raw))
    except Exception:
        return False


def edge_executor_identity(executor: Optional["ToolExecutor"]) -> tuple[str, str]:
    """Return ``(device_id, workspace_id)`` for a remote edge executor, if known."""
    if executor is None:
        return ("", "")
    sess = getattr(executor, "_session", None)
    dev = str(getattr(executor, "device_id", "") or getattr(sess, "device_id", "") or "").strip()
    ws = str(
        getattr(executor, "workspace_id", "") or getattr(sess, "workspace_id", "") or ""
    ).strip()
    return (dev, ws)


def edge_executor_capability_ceiling(
    executor: Optional["ToolExecutor"],
) -> Optional[Dict[str, Any]]:
    """Return the advertised capability ceiling for an edge-identified executor."""
    if executor is None:
        return None
    sess = getattr(executor, "_session", None)
    dev, ws = edge_executor_identity(executor)
    if sess is None and not (dev or ws):
        return None
    caps = getattr(sess, "capabilities", None)
    if caps is None:
        caps = getattr(executor, "capabilities", None)
    if not isinstance(caps, dict):
        return {}
    try:
        return copy.deepcopy(caps)
    except Exception:
        return dict(caps)


def execution_host_metadata(
    executor: Optional["ToolExecutor"], *, host_kind: str = "cloud"
) -> Dict[str, Any]:
    """Build result telemetry identifying edge vs non-edge execution."""
    dev, ws = edge_executor_identity(executor)
    if executor is not None:
        return {"type": "edge", "device_id": dev, "workspace_id": ws}
    return {"type": str(host_kind or "cloud")}


def resolve_edge_executor(workspace_id: str) -> Optional[ToolExecutor]:
    """Return an active remote ``ToolExecutor`` for ``workspace_id`` if one is registered."""
    fn = _EDGE_EXECUTOR_RESOLVER
    if fn is None or not str(workspace_id or "").strip():
        return None
    try:
        return fn(str(workspace_id).strip())
    except Exception:
        return None


class ToolExecutor(ABC):
    """Abstract interface for executing workspace tools on behalf of the engine."""

    @abstractmethod
    async def execute(
        self,
        tool_name: str,
        args: Dict[str, Any],
        workspace_root: Path,
        task_id: str = "default",
        call_id: str = "",
    ) -> Dict[str, Any]:
        """Execute a single tool call and return a structured result dict."""

    async def execute_batch(
        self,
        calls: Sequence[Dict[str, Any]],
        workspace_root: Path,
        task_id: str = "default",
    ) -> List[Dict[str, Any]]:
        """Execute a batch of calls concurrently when all belong to ``READ_ONLY_TOOLS``.

        Mutating or mixed batches run strictly sequentially in order.
        """
        call_list = list(calls)
        if not call_list:
            return []
        if len(call_list) > 1 and all(
            str(c.get("tool_name") or "") in READ_ONLY_TOOLS for c in call_list
        ):
            coros = [
                self.execute(
                    str(c.get("tool_name") or ""),
                    dict(c.get("args") or {}),
                    workspace_root,
                    task_id=task_id,
                    call_id=str(c.get("call_id") or ""),
                )
                for c in call_list
            ]
            return list(await asyncio.gather(*coros))

        results: List[Dict[str, Any]] = []
        for c in call_list:
            results.append(
                await self.execute(
                    str(c.get("tool_name") or ""),
                    dict(c.get("args") or {}),
                    workspace_root,
                    task_id=task_id,
                    call_id=str(c.get("call_id") or ""),
                )
            )
        return results


class LocalToolExecutor(ToolExecutor):
    """Default local implementation delegating to BoteX filesystem/patch/exec tools."""

    def __init__(
        self,
        *,
        net_policy: str = "off",
        net_allowed_hosts: Optional[List[str]] = None,
        net_allowed_urls: Optional[List[str]] = None,
        net_timeout_s: int = 20,
        net_max_bytes: int = 200000,
        net_max_redirects: int = 3,
        exec_allowlist_fn: Optional[Callable[[], Dict[str, Any]]] = None,
        handlers: Optional[Dict[str, Callable[..., Any]]] = None,
    ) -> None:
        self.net_policy = net_policy
        self.net_allowed_hosts = list(net_allowed_hosts or [])
        self.net_allowed_urls = list(net_allowed_urls or [])
        self.net_timeout_s = int(net_timeout_s)
        self.net_max_bytes = int(net_max_bytes)
        self.net_max_redirects = int(net_max_redirects)
        self._exec_cfg_fn = exec_allowlist_fn
        self._handlers: Dict[str, Callable[..., Any]] = {
            "get_file_outline": get_file_outline,
            "read_file_lines": read_file_lines,
            "read_file": read_file,
            "read_scratchpad": read_scratchpad,
            "read_memory": _worker_read_memory,
            "recall_memory": _worker_recall_memory,
            "channel_messages": _worker_channel_messages,
            "channel_post": _worker_channel_post,
            "apply_patch": apply_patch,
            "create_file": create_file,
            "delete_file": delete_file,
            "move_file": move_file,
            "list_dir": list_dir,
            "read_url": read_url,
            "run_command": run_command,
        }
        if handlers:
            self._handlers.update(handlers)

    async def execute(
        self,
        tool_name: str,
        args: Dict[str, Any],
        workspace_root: Path,
        task_id: str = "default",
        call_id: str = "",
    ) -> Dict[str, Any]:
        del call_id  # Reserved for remote idempotency bridges
        fn = self._handlers.get(tool_name)
        if fn is None:
            return {"ok": False, "error": f"Unknown tool '{tool_name}'."}

        if tool_name == "get_file_outline":
            return fn(args.get("path", ""), workspace_root)
        if tool_name == "read_file_lines":
            return fn(
                args.get("path", ""),
                int(args.get("start", 1)),
                int(args.get("end", 50)),
                workspace_root,
            )
        if tool_name == "read_file":
            return fn(args.get("path", ""), workspace_root)
        if tool_name == "read_scratchpad":
            return fn(args.get("memory_id", ""), cwd=workspace_root)
        if tool_name == "read_memory":
            memory_kw: Dict[str, Any] = {
                "scope": str(args.get("scope") or "all"),
                "workspace_dir": workspace_root,
                "is_edge_workspace": False,
            }
            memory_id = str(args.get("memory_id") or "")
            if inspect.iscoroutinefunction(fn):
                return await fn(memory_id, **memory_kw)
            return await asyncio.to_thread(fn, memory_id, **memory_kw)
        if tool_name == "recall_memory":
            res = fn(
                str(args.get("query") or ""),
                topic=args.get("topic") or None,
                scope=str(args.get("scope") or "all"),
                project=args.get("project") or None,
                workspace_dir=workspace_root,
                is_edge_workspace=False,
                use_llm_synthesis=bool(args.get("_use_llm_synthesis", True)),
            )
            return await res if inspect.isawaitable(res) else res
        if tool_name == "channel_messages":
            ch_kw: Dict[str, Any] = {
                "expected_channel_id": args.get("_expected_channel_id"),
                "limit": int(args.get("limit") or 20),
                "after": args.get("after") or None,
            }
            if args.get("_db_path") is not None:
                ch_kw["db_path"] = args.get("_db_path")
            return await asyncio.to_thread(fn, str(args.get("channel_id") or ""), **ch_kw)
        if tool_name == "channel_post":
            post_kw: Dict[str, Any] = {
                "expected_channel_id": args.get("_expected_channel_id"),
                "sender_slug": str(args.get("_sender_slug") or ""),
                "sender_origin": str(args.get("_sender_origin") or "botex-worker"),
                "post_count": int(args.get("_post_count") or 0),
                "max_posts": int(args.get("_max_posts") or 3),
            }
            if args.get("_db_path") is not None:
                post_kw["db_path"] = args.get("_db_path")
            return await asyncio.to_thread(
                fn,
                str(args.get("channel_id") or ""),
                str(args.get("content") or ""),
                **post_kw,
            )
        if tool_name == "list_dir":
            return fn(args.get("path", "."), workspace_root)
        if tool_name == "apply_patch":
            base_sha = args.get("base_sha256")
            patch_kw: Dict[str, Any] = {"task_id": task_id}
            if base_sha is not None and _accepts_kwarg(fn, "base_sha256"):
                patch_kw["base_sha256"] = base_sha
            return fn(
                args.get("path", ""),
                args.get("search_block", ""),
                args.get("replace_block", ""),
                workspace_root,
                **patch_kw,
            )
        if tool_name == "create_file":
            return fn(
                args.get("path", ""),
                args.get("content", ""),
                workspace_root,
                task_id=task_id,
            )
        if tool_name == "delete_file":
            return fn(args.get("path", ""), workspace_root, task_id=task_id)
        if tool_name == "move_file":
            return fn(
                args.get("src_path", ""),
                args.get("dst_path", ""),
                workspace_root,
                task_id=task_id,
            )
        if tool_name == "read_url":
            requested_max = int(args.get("max_bytes", self.net_max_bytes))
            return await fn(
                args.get("url", ""),
                policy=self.net_policy,
                allowed_hosts=self.net_allowed_hosts,
                allowed_urls=self.net_allowed_urls,
                timeout_s=self.net_timeout_s,
                max_bytes=max(1, min(requested_max, self.net_max_bytes)),
                max_redirects=self.net_max_redirects,
            )
        if tool_name == "run_command":
            exec_cfg = self._exec_cfg_fn() if callable(self._exec_cfg_fn) else {}
            return await fn(
                args.get("command", ""),
                workspace_root,
                allowlist=exec_cfg.get("allowlist", []),
                deny_args=exec_cfg.get("deny_args", []),
                timeout_s=int(exec_cfg.get("timeout_s", 120)),
                max_output_bytes=int(exec_cfg.get("max_output_bytes", 20000)),
                git_read=bool(exec_cfg.get("git_read")),
            )
        return {"ok": False, "error": f"Unsupported tool '{tool_name}'."}
