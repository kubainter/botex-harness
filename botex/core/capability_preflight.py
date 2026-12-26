# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Deterministic zero-token capability preflight for task ingress and engine."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

try:
    from botex.core.capabilities import (
        CAP_EXEC,
        CAP_GIT_READ,
        CAP_WRITE,
        resolve_capabilities,
    )
    from botex.server.config import load_config
    from botex.tools.exec_tools import command_policy_error
except (ImportError, ValueError):
    from capabilities import CAP_EXEC, CAP_GIT_READ, CAP_WRITE, resolve_capabilities
    from config import load_config
    from exec_tools import command_policy_error


@dataclass(frozen=True)
class CapabilityPreflightResult:
    ok: bool
    status: str = "CONFIG_ERROR"
    failure_kind: str = ""
    error_code: str = ""
    message: str = ""
    missing_capabilities: tuple[str, ...] = ()
    required_capabilities: tuple[str, ...] = ()
    cost_usd: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0


def _failure(
    *,
    error_code: str,
    message: str,
    missing_capabilities: tuple[str, ...] = (),
    required_capabilities: tuple[str, ...] = (),
    failure_kind: str = "capability_missing",
) -> CapabilityPreflightResult:
    return CapabilityPreflightResult(
        ok=False,
        status="CONFIG_ERROR",
        failure_kind=failure_kind,
        error_code=error_code,
        message=message,
        missing_capabilities=missing_capabilities,
        required_capabilities=required_capabilities,
    )


def _edge_data(edge_capabilities: dict[str, Any] | None) -> dict[str, Any] | None:
    if edge_capabilities is None:
        return None
    if isinstance(edge_capabilities, dict):
        return edge_capabilities
    return {}


def _edge_allowed_tools(edge_capabilities: dict[str, Any]) -> frozenset[str]:
    raw = edge_capabilities.get("allowed_tools")
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple, set, frozenset)):
        return frozenset()
    return frozenset(str(item) for item in raw)


def _required_capabilities(*, hard_exec: bool, hard_write: bool) -> tuple[str, ...]:
    required: list[str] = []
    if hard_exec:
        required.append("exec")
    if hard_write:
        required.append("write")
    return tuple(required)


def preflight_task_capabilities(
    *,
    mode: str = "",
    allow_destructive: bool | None = None,
    allow_exec: bool | None = None,
    allow_net: bool | None = None,
    allow_git_read: bool | None = None,
    verify_command: str = "",
    output_path: str = "",
    recipe: str = "",
    requires_exec: bool = False,
    edge_capabilities: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
) -> CapabilityPreflightResult:
    cfg = config if isinstance(config, dict) else load_config()
    exec_cfg = cfg.get("exec", {}) if isinstance(cfg.get("exec", {}), dict) else {}
    exec_enabled = bool(exec_cfg.get("enabled"))

    try:
        caps = resolve_capabilities(
            mode,
            allow_destructive=allow_destructive,
            allow_exec=allow_exec,
            allow_net=allow_net,
            allow_git_read=allow_git_read,
        )
    except ValueError as exc:
        message = str(exc)
        return _failure(
            error_code=(
                "invalid_mode"
                if message.startswith("Unknown mode")
                else "invalid_capability_combination"
            ),
            message=message,
            failure_kind="config_error",
        )

    if not exec_enabled:
        caps.discard(CAP_EXEC)
        caps.discard(CAP_GIT_READ)

    edge_caps = _edge_data(edge_capabilities)
    edge_tools = _edge_allowed_tools(edge_caps) if edge_caps is not None else frozenset()
    edge_verify_ready = bool(
        edge_caps is not None
        and edge_caps.get("allow_edge_verify") is True
        and "edge_verify" in edge_tools
        and "edge_rollback" in edge_tools
    )
    tdd_recipe = str(recipe or "").strip().lower() == "tdd"
    hard_exec = bool(verify_command) or bool(requires_exec) or tdd_recipe
    hard_write = bool(output_path) or tdd_recipe
    required = _required_capabilities(hard_exec=hard_exec, hard_write=hard_write)

    if verify_command and edge_caps is not None and not edge_verify_ready:
        return _failure(
            error_code="edge_verify_unsupported",
            message=(
                "verify_command is unsupported for edge execution because the connected edge "
                "does not advertise allow_edge_verify with edge_verify and edge_rollback."
            ),
            required_capabilities=required,
        )

    if verify_command:
        if edge_caps is not None and edge_verify_ready:
            if not exec_enabled:
                return _failure(
                    error_code="capability_missing",
                    message="verify_command requires exec.enabled=true.",
                    missing_capabilities=("exec",),
                    required_capabilities=required,
                )
            try:
                from botex.edge.verify_gate import parse_verify_command

                parse_verify_command(verify_command)
            except ValueError as exc:
                return _failure(
                    error_code="invalid_verify_command",
                    message=f"Invalid verify_command: {exc}",
                    required_capabilities=required,
                    failure_kind="security_or_policy_block",
                )
        elif not exec_enabled or CAP_EXEC not in caps:
            return _failure(
                error_code="capability_missing",
                message="verify_command requires exec.enabled=true and exec capability.",
                missing_capabilities=("exec",),
                required_capabilities=required,
            )
        policy_error = command_policy_error(
            verify_command,
            allowlist=exec_cfg.get("allowlist", []),
            deny_args=exec_cfg.get("deny_args", []),
        )
        if policy_error:
            return _failure(
                error_code="invalid_verify_command",
                message=f"Invalid verify_command: {policy_error}",
                required_capabilities=required,
                failure_kind="security_or_policy_block",
            )

    if requires_exec:
        control_exec_missing = not exec_enabled or CAP_EXEC not in caps
        edge_exec_missing = False
        if edge_caps is not None:
            edge_exec_missing = (
                edge_caps.get("allow_exec") is not True or "run_command" not in edge_tools
            )
        if control_exec_missing or edge_exec_missing:
            if edge_exec_missing and not control_exec_missing:
                message = (
                    "requires_exec=true requires edge allow_exec=true and the run_command tool."
                )
            else:
                message = "requires_exec=true requires exec.enabled=true and exec capability."
            return _failure(
                error_code="capability_missing",
                message=message,
                missing_capabilities=("exec",),
                required_capabilities=required,
            )
    elif tdd_recipe:
        if edge_caps is not None:
            edge_has_general_exec = (
                edge_caps.get("allow_exec") is True and "run_command" in edge_tools
            )
            if edge_verify_ready and exec_enabled:
                pass  # Decision 2: tdd satisfied via opt-in edge_verify without allow_exec
            elif edge_has_general_exec and exec_enabled and CAP_EXEC in caps:
                pass
            else:
                return _failure(
                    error_code="capability_missing",
                    message=(
                        "recipe 'tdd' requires edge allow_edge_verify=true (with edge_verify "
                        "and edge_rollback) or edge allow_exec=true with run_command."
                    ),
                    missing_capabilities=("exec",),
                    required_capabilities=required,
                )
        elif not exec_enabled or CAP_EXEC not in caps:
            return _failure(
                error_code="capability_missing",
                message="recipe 'tdd' requires exec.enabled=true and exec capability.",
                missing_capabilities=("exec",),
                required_capabilities=required,
            )

    if output_path:
        if CAP_WRITE not in caps:
            return _failure(
                error_code="capability_missing",
                message=(
                    f"output_path '{output_path}' requires a mutating mode (edit/destructive/full)."
                ),
                missing_capabilities=("write",),
                required_capabilities=required,
            )
        if edge_caps is not None and "create_file" not in edge_tools:
            return _failure(
                error_code="capability_missing",
                message=f"output_path '{output_path}' requires the edge create_file tool.",
                missing_capabilities=("write",),
                required_capabilities=required,
            )

    if tdd_recipe:
        if CAP_WRITE not in caps:
            return _failure(
                error_code="capability_missing",
                message="recipe 'tdd' requires a mutating mode (edit/destructive/full).",
                missing_capabilities=("write",),
                required_capabilities=required,
            )
        if edge_caps is not None and not ({"create_file", "apply_patch"} & edge_tools):
            return _failure(
                error_code="capability_missing",
                message="recipe 'tdd' requires the edge create_file or apply_patch tool.",
                missing_capabilities=("write",),
                required_capabilities=required,
            )

    return CapabilityPreflightResult(
        ok=True,
        status="OK",
        required_capabilities=required,
    )


def preflight_result_payload(
    result: CapabilityPreflightResult, task_id: str = ""
) -> dict[str, Any]:
    return {
        "ok": bool(result.ok),
        "task_id": str(task_id or ""),
        "status": result.status,
        "failure_kind": result.failure_kind,
        "error_code": result.error_code,
        "message": result.message,
        "missing_capabilities": list(result.missing_capabilities),
        "required_capabilities": list(result.required_capabilities),
        "cost_usd": float(result.cost_usd),
        "prompt_tokens": int(result.prompt_tokens),
        "completion_tokens": int(result.completion_tokens),
        "files_touched": [],
        "steps": 0,
    }
