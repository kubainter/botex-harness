# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Default-closed MCP tool assistant for the Edge loopback assistant lane.

Read-only MCP tools may execute through the existing bridge client under a
hard timeout and response cap. Everything else is a proposal-only contract:
the tool call is frozen behind a single-use approval nonce until an operator
explicitly confirms it through the Edge loopback surface.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any, Literal, Mapping

try:
    from botex.tools.security import mask_secrets, sanitize_error_text
except (ImportError, ValueError):  # pragma: no cover - legacy flat import fallback
    from security import mask_secrets, sanitize_error_text

READONLY_TOOL_PREFIXES: tuple[str, ...] = ("read_", "get_", "list_", "search_", "recall_", "find_")
DEFAULT_TOOL_TIMEOUT_S = 15.0
DEFAULT_MAX_RESPONSE_CHARS = 8000

_CLASSIFICATION_MAP: dict[str, Literal["readonly", "mutating"]] = {
    "readonly": "readonly",
    "mutating": "mutating",
}
_MAX_ARGS_SUMMARY_CHARS = 1000
_MAX_ARG_DEPTH = 8
_MAX_ARG_ITEMS = 100
_MAX_ARG_STRING_CHARS = 2000

__all__ = [
    "DEFAULT_MAX_RESPONSE_CHARS",
    "DEFAULT_TOOL_TIMEOUT_S",
    "MCPAssistantService",
    "MCPToolOutcome",
    "MCPToolPolicy",
    "READONLY_TOOL_PREFIXES",
]


def _clean_tool_name(raw: Any) -> str:
    """Return a stripped tool name, or empty for path/control-shaped values."""
    name = str(raw or "").strip()
    if not name or len(name) > 256:
        return ""
    for ch in name:
        if ch in "/\\" or ch.isspace() or ord(ch) < 32 or ord(ch) == 127:
            return ""
    return name


def _json_safe(value: Any, *, depth: int = 0) -> Any:
    """Coerce MCP arguments into bounded JSON-compatible data for proposal integrity."""
    if depth > _MAX_ARG_DEPTH:
        return "[truncated]"
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return value[:_MAX_ARG_STRING_CHARS]
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for idx, (key, item) in enumerate(value.items()):
            if idx >= _MAX_ARG_ITEMS:
                out["_truncated"] = True
                break
            out[str(key)[:128]] = _json_safe(item, depth=depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        items = [_json_safe(item, depth=depth + 1) for item in list(value)[:_MAX_ARG_ITEMS]]
        if len(value) > _MAX_ARG_ITEMS:
            items.append("[truncated]")
        return items
    return str(value)[:_MAX_ARG_STRING_CHARS]


def _normalize_arguments(arguments: Mapping[str, Any] | None) -> dict[str, Any]:
    if arguments is None:
        return {}
    if not isinstance(arguments, Mapping):
        raise TypeError("arguments_must_be_mapping")
    safe = _json_safe(dict(arguments))
    return safe if isinstance(safe, dict) else {}


def _masked_args_summary(arguments: Mapping[str, Any]) -> str:
    try:
        raw = json.dumps(arguments, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        raw = "{}"
    return mask_secrets(raw)[:_MAX_ARGS_SUMMARY_CHARS]


def _cap_response(text: Any, cap: int) -> str:
    masked = mask_secrets("" if text is None else str(text))
    return masked[: max(1, cap)]


@dataclass(frozen=True)
class MCPToolPolicy:
    """Default-closed read-only/mutating classifier for MCP tool names."""

    readonly_tools: frozenset[str] = frozenset()
    timeout_s: float = DEFAULT_TOOL_TIMEOUT_S
    max_response_chars: int = DEFAULT_MAX_RESPONSE_CHARS

    def __post_init__(self) -> None:
        lowered = frozenset(
            str(name).strip().lower() for name in self.readonly_tools if str(name).strip()
        )
        object.__setattr__(self, "readonly_tools", lowered)
        try:
            timeout = float(self.timeout_s)
        except (TypeError, ValueError):
            timeout = DEFAULT_TOOL_TIMEOUT_S
        object.__setattr__(self, "timeout_s", max(0.001, timeout))
        try:
            chars = int(self.max_response_chars)
        except (TypeError, ValueError):
            chars = DEFAULT_MAX_RESPONSE_CHARS
        object.__setattr__(self, "max_response_chars", max(1, chars))

    def classify(self, tool_name: str) -> Literal["readonly", "mutating"]:
        """Classify a stripped/lowered tool name; unknown or unsafe is mutating."""
        name = _clean_tool_name(tool_name)
        if not name:
            return _CLASSIFICATION_MAP["mutating"]
        lowered = name.lower()
        if lowered in self.readonly_tools or any(
            lowered.startswith(prefix) for prefix in READONLY_TOOL_PREFIXES
        ):
            return _CLASSIFICATION_MAP["readonly"]
        return _CLASSIFICATION_MAP["mutating"]


@dataclass(frozen=True)
class MCPToolOutcome:
    """Normalized outcome consumed by the Edge loopback CONTRACT surface."""

    status: Literal["executed", "proposal", "error", "rejected"]
    tool_name: str
    result_text: str = ""
    approval_id: str = ""
    masked_args_summary: str = ""
    error: str = ""


class MCPAssistantService:
    """Execute read-only MCP tools and gate all mutations behind single-use HITL nonces."""

    def __init__(self, *, bridge_client: Any = None, policy: MCPToolPolicy | None = None) -> None:
        self._bridge_client = bridge_client
        self._policy = policy or MCPToolPolicy()
        self._pending: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    async def _execute_tool(self, tool_name: str, arguments: Mapping[str, Any]) -> MCPToolOutcome:
        if self._bridge_client is None:
            return MCPToolOutcome(
                status="error",
                tool_name=tool_name,
                error="bridge_client_unavailable",
            )

        timeout = min(float(self._policy.timeout_s), DEFAULT_TOOL_TIMEOUT_S)
        cap = min(int(self._policy.max_response_chars), DEFAULT_MAX_RESPONSE_CHARS)

        async def _invoke() -> Any:
            result = self._bridge_client.call_tool(tool_name, dict(arguments))
            if inspect.isawaitable(result):
                return await result
            return result

        try:
            raw_result = await asyncio.wait_for(_invoke(), timeout=timeout)
        except asyncio.TimeoutError:
            return MCPToolOutcome(status="error", tool_name=tool_name, error="timeout")
        except Exception as exc:
            detail = sanitize_error_text(exc) or type(exc).__name__
            return MCPToolOutcome(status="error", tool_name=tool_name, error=detail)

        is_error = False
        result_text: Any = raw_result
        if isinstance(raw_result, tuple) and len(raw_result) >= 2:
            result_text = raw_result[0]
            is_error = bool(raw_result[1])
        scrubbed = _cap_response(result_text, cap)
        if is_error:
            return MCPToolOutcome(
                status="error",
                tool_name=tool_name,
                result_text=scrubbed,
                error="tool_error",
            )
        return MCPToolOutcome(status="executed", tool_name=tool_name, result_text=scrubbed)

    async def execute_or_propose(
        self, tool_name: str, arguments: Mapping[str, Any] | None = None
    ) -> MCPToolOutcome:
        """Execute a read-only call or freeze a mutating call as a CONTRACT proposal."""
        clean_name = _clean_tool_name(tool_name)
        if not clean_name:
            return MCPToolOutcome(
                status="rejected",
                tool_name="",
                error="unsafe_tool_name",
            )
        if self._bridge_client is None:
            return MCPToolOutcome(
                status="error",
                tool_name=clean_name,
                error="bridge_client_unavailable",
            )
        try:
            safe_arguments = _normalize_arguments(arguments)
        except (TypeError, ValueError) as exc:
            return MCPToolOutcome(
                status="error",
                tool_name=clean_name,
                error=sanitize_error_text(exc) or "invalid_arguments",
            )

        if self._policy.classify(clean_name) == "readonly":
            return await self._execute_tool(clean_name, safe_arguments)

        masked_summary = _masked_args_summary(safe_arguments)
        with self._lock:
            approval_id = f"mcp-{secrets.token_hex(6)}"
            while approval_id in self._pending:
                approval_id = f"mcp-{secrets.token_hex(6)}"
            self._pending[approval_id] = {
                "tool_name": clean_name,
                "arguments": dict(safe_arguments),
                "masked_args_summary": masked_summary,
                "created_at": time.time(),
            }
        return MCPToolOutcome(
            status="proposal",
            tool_name=clean_name,
            approval_id=approval_id,
            masked_args_summary=masked_summary,
        )

    async def confirm_tool(self, approval_id: str) -> MCPToolOutcome:
        """Atomically consume a proposal nonce and execute its frozen tool call."""
        clean_id = str(approval_id or "").strip()
        if not clean_id:
            return MCPToolOutcome(
                status="rejected",
                tool_name="",
                error="invalid_or_consumed_approval_id",
            )
        with self._lock:
            pending = self._pending.pop(clean_id, None)
        if pending is None:
            return MCPToolOutcome(
                status="rejected",
                tool_name="",
                error="invalid_or_consumed_approval_id",
            )
        return await self._execute_tool(
            str(pending.get("tool_name") or ""),
            pending.get("arguments") if isinstance(pending.get("arguments"), Mapping) else {},
        )

    def list_pending_proposals(self) -> list[dict[str, Any]]:
        """Return redacted proposal metadata; raw arguments never leave the service."""
        with self._lock:
            items = list(self._pending.items())
        return [
            {
                "approval_id": approval_id,
                "tool_name": str(item.get("tool_name") or ""),
                "masked_args_summary": str(item.get("masked_args_summary") or ""),
                "created_at": float(item.get("created_at") or 0.0),
            }
            for approval_id, item in items
        ]

    def cancel_proposal(self, approval_id: str) -> bool:
        clean_id = str(approval_id or "").strip()
        if not clean_id:
            return False
        with self._lock:
            return self._pending.pop(clean_id, None) is not None
