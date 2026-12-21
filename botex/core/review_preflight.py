# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Deterministic zero-token review scope preflight and shard planner."""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

try:
    from botex.server.config import load_config
    from botex.tools.security import SecurityError, resolve_safe_path
except (ImportError, ValueError):
    from config import load_config
    from security import SecurityError, resolve_safe_path

REVIEW_RECIPES: frozenset[str] = frozenset({"reviewer", "security-reviewer"})
DEFAULT_MAX_REVIEW_FILES = 4
DEFAULT_MAX_REVIEW_BYTES = 200_000
DEFAULT_MAX_SHARD_FILES = 3
_SOLO_FILE_RATIO = 0.75
_VALID_PREFLIGHT_MODES_MAP: dict[str, str] = {
    "off": "off",
    "warn": "warn",
    "reject": "reject",
}


@dataclass(frozen=True)
class ReviewPreflightResult:
    ok: bool
    mode: str = "warn"
    status: str = "OK"
    failure_kind: str = ""
    error_code: str = ""
    message: str = ""
    warnings: tuple[str, ...] = ()
    file_count: int = 0
    total_bytes: int | None = None
    suggested_shards: tuple[tuple[str, ...], ...] = ()
    diff_first_hint: bool = False


def _normalize_mode(raw: Any) -> str:
    if not isinstance(raw, str):
        return "warn"
    return _VALID_PREFLIGHT_MODES_MAP.get(raw.strip().lower(), "warn")


def _positive_int(raw: Any, default: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        return default
    return raw if raw > 0 else default


def _dedupe_files(files: Sequence[str] | None) -> list[str]:
    if not files:
        return []
    seen: set[str] = set()
    unique: list[str] = []
    for item in files:
        path = str(item or "").strip()
        if not path or path in seen:
            continue
        seen.add(path)
        unique.append(path)
    return unique


def _measure_local_files(files: Sequence[str], workspace_dir: str) -> dict[str, int] | None:
    ws = str(workspace_dir or "").strip()
    if not ws or ws.lower().startswith("edge://"):
        return None
    try:
        root_real = os.path.realpath(ws)
        if not os.path.isdir(root_real):
            return None
    except OSError:
        return None

    root_s = os.path.normcase(root_real).rstrip("/\\")
    sizes: dict[str, int] = {}
    for rel in files:
        if "\x00" in rel:
            continue
        try:
            candidate = resolve_safe_path(root_real, rel)
            cand_s = os.path.normcase(str(candidate))
            if cand_s != root_s and not cand_s.startswith(root_s + os.sep):
                continue
            if candidate.is_file():
                sizes[rel] = candidate.stat().st_size
        except (OSError, ValueError, SecurityError):
            continue
    return sizes or None


def plan_review_shards(
    files: Sequence[str],
    *,
    file_sizes: Mapping[str, int] | None = None,
    max_shard_files: int = DEFAULT_MAX_SHARD_FILES,
    max_shard_bytes: int = DEFAULT_MAX_REVIEW_BYTES,
) -> list[list[str]]:
    unique = _dedupe_files(files)
    if not unique:
        return []
    shard_file_cap = max(1, int(max_shard_files))
    shard_byte_cap = max(1, int(max_shard_bytes))

    if not file_sizes:
        return [unique[i : i + shard_file_cap] for i in range(0, len(unique), shard_file_cap)]

    solo_threshold = int(shard_byte_cap * _SOLO_FILE_RATIO)
    ordered = [
        item
        for _, item in sorted(
            enumerate(unique),
            key=lambda pair: (-max(0, int(file_sizes.get(pair[1], 0))), pair[0]),
        )
    ]

    shards: list[list[str]] = []
    shard_bytes: list[int] = []
    shard_solo: list[bool] = []
    for path in ordered:
        size = max(0, int(file_sizes.get(path, 0)))
        is_solo = size >= solo_threshold
        placed = False
        if not is_solo:
            for idx, shard in enumerate(shards):
                if (
                    not shard_solo[idx]
                    and len(shard) < shard_file_cap
                    and shard_bytes[idx] + size <= shard_byte_cap
                ):
                    shard.append(path)
                    shard_bytes[idx] += size
                    placed = True
                    break
        if not placed:
            shards.append([path])
            shard_bytes.append(size)
            shard_solo.append(is_solo)
    return shards


def preflight_review_scope(
    *,
    recipe: str = "",
    files: Sequence[str] | None = None,
    workspace_dir: str = "",
    allow_git_read: bool = False,
    allow_exec: bool = False,
    config: dict[str, Any] | None = None,
) -> ReviewPreflightResult:
    cfg = config if isinstance(config, dict) else load_config()
    raw_section = cfg.get("review_preflight", {})
    section = raw_section if isinstance(raw_section, dict) else {}
    mode = _normalize_mode(section.get("mode", "warn"))
    max_files = _positive_int(section.get("max_files"), DEFAULT_MAX_REVIEW_FILES)
    max_total_bytes = _positive_int(section.get("max_total_bytes"), DEFAULT_MAX_REVIEW_BYTES)
    max_shard_files = _positive_int(section.get("max_shard_files"), DEFAULT_MAX_SHARD_FILES)

    recipe_key = str(recipe or "").strip().lower()
    if mode == "off" or recipe_key not in REVIEW_RECIPES:
        return ReviewPreflightResult(ok=True, mode=mode, status="OK")

    unique_files = _dedupe_files(files)
    if not unique_files:
        return ReviewPreflightResult(ok=True, mode=mode, status="OK")

    file_sizes = _measure_local_files(unique_files, workspace_dir)
    total_bytes = sum(file_sizes.values()) if file_sizes is not None else None
    file_count = len(unique_files)

    warnings: list[str] = []
    diff_first_hint = not allow_git_read and not allow_exec
    if diff_first_hint:
        warnings.append(
            "Reviewer lacks allow_git_read/allow_exec; it cannot run git diff and will read full files."
        )

    reasons: list[str] = []
    if file_count > max_files:
        reasons.append(f"{file_count} files exceeds max_files={max_files}")
    if total_bytes is not None and total_bytes > max_total_bytes:
        reasons.append(f"{total_bytes} bytes exceeds max_total_bytes={max_total_bytes}")

    if not reasons:
        return ReviewPreflightResult(
            ok=True,
            mode=mode,
            status="OK",
            warnings=tuple(warnings),
            file_count=file_count,
            total_bytes=total_bytes,
            diff_first_hint=diff_first_hint,
        )

    shards = tuple(
        tuple(s)
        for s in plan_review_shards(
            unique_files,
            file_sizes=file_sizes,
            max_shard_files=max_shard_files,
            max_shard_bytes=max_total_bytes,
        )
    )
    msg = (
        f"Review scope too large for single '{recipe_key}' run ({'; '.join(reasons)}). "
        f"Split into {len(shards)} suggested shard(s) to avoid exhausting the turn budget."
    )
    warnings.append(msg)

    if mode == "reject":
        return ReviewPreflightResult(
            ok=False,
            mode=mode,
            status="CONFIG_ERROR",
            failure_kind="scope_too_large",
            error_code="review_scope_too_large",
            message=msg,
            warnings=tuple(warnings),
            file_count=file_count,
            total_bytes=total_bytes,
            suggested_shards=shards,
            diff_first_hint=diff_first_hint,
        )

    return ReviewPreflightResult(
        ok=True,
        mode=mode,
        status="OK",
        warnings=tuple(warnings),
        file_count=file_count,
        total_bytes=total_bytes,
        suggested_shards=shards,
        diff_first_hint=diff_first_hint,
    )


def review_preflight_payload(result: ReviewPreflightResult, task_id: str = "") -> dict[str, Any]:
    return {
        "ok": bool(result.ok),
        "task_id": str(task_id or ""),
        "status": result.status,
        "failure_kind": result.failure_kind,
        "error_code": result.error_code,
        "message": result.message,
        "warnings": list(result.warnings),
        "file_count": int(result.file_count),
        "total_bytes": result.total_bytes,
        "suggested_shards": [list(shard) for shard in result.suggested_shards],
        "diff_first_hint": bool(result.diff_first_hint),
        "cost_usd": 0.0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "files_touched": [],
        "steps": 0,
    }
