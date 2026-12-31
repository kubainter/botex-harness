# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""History folding, deliverable summary recovery, and two-tier cleanup stack for BoteX engine."""

import contextlib
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from .context_inclusion import DeterministicSignalGate as ContextCompressor
except (ImportError, ValueError):
    from context_inclusion import DeterministicSignalGate as ContextCompressor

_META_ACK_RE = re.compile(
    r"(?i)(?:summarized above|stated above|as noted above|presented above|delivered\s*:|"
    r"position is (?:summarized|outlined|detailed)|see (?:the )?(?:above|previous))",
)
_SUBSTANTIVE_TURN_MIN_CHARS = 200
_SHORT_ACK_MAX_CHARS = 160


def resolve_deliverable_summary(summary_text: str, messages: List[Dict[str, Any]]) -> str:
    """Preserve the last substantive assistant turn when the final turn is a short meta-ack."""
    from botex.core import engine as _eng

    current = str(summary_text or "").strip()
    if len(current) >= _SHORT_ACK_MAX_CHARS and not _META_ACK_RE.search(current):
        return current
    if current and len(current) >= _SUBSTANTIVE_TURN_MIN_CHARS:
        return current
    for msg in reversed(messages[:-1]):
        if msg.get("role") != "assistant":
            continue
        prior = _eng._DONE_RE.sub("", str(msg.get("content") or "")).strip()
        if len(prior) >= _SUBSTANTIVE_TURN_MIN_CHARS:
            return f"{prior}\n\n---\n{current}" if current else prior
    return current


class TwoTierLifoStack:
    """
    Two-tier async cleanup stack for Creator Mode plugin resources.

    - ``task_stack`` lives for the whole ``run_botex_task`` chain — it owns
      resources that must survive provider/model failovers (e.g. the
      ephemeral plugin directory cleanup).
    - ``attempt_stack`` is created and closed per provider attempt, so a
      429 / failover releases attempt-scoped resources without touching
      the task-tier registrations.
    """

    def __init__(self) -> None:
        self.task_stack = contextlib.AsyncExitStack()
        self._attempt_stack: Optional[contextlib.AsyncExitStack] = None

    @property
    def attempt_stack(self) -> Optional[contextlib.AsyncExitStack]:
        return self._attempt_stack

    async def __aenter__(self) -> "TwoTierLifoStack":
        await self.task_stack.__aenter__()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> bool:
        suppressed = False
        try:
            await self.close_attempt_stack(exc_type, exc_val, exc_tb)
        finally:
            suppressed = await self.task_stack.__aexit__(exc_type, exc_val, exc_tb)
        return suppressed

    async def enter_attempt(self) -> contextlib.AsyncExitStack:
        """Close any previous attempt stack, then open a fresh attempt tier."""
        await self.close_attempt_stack(None, None, None)
        stack = contextlib.AsyncExitStack()
        await stack.__aenter__()
        self._attempt_stack = stack
        return stack

    async def close_attempt_stack(self, exc_type=None, exc_val=None, exc_tb=None) -> None:
        stack, self._attempt_stack = self._attempt_stack, None
        if stack is not None:
            await stack.__aexit__(exc_type, exc_val, exc_tb)

    async def aclose(self) -> None:
        """Idempotent close of both tiers (attempt first, then task)."""
        await self.__aexit__(None, None, None)


def _compress_tool_result_for_prompt(fn_name: str, tool_result: Dict[str, Any]) -> Dict[str, Any]:
    if fn_name != "run_command" or not isinstance(tool_result, dict):
        return tool_result

    with contextlib.suppress(Exception):
        compressed_result = dict(tool_result)
        returncode = tool_result.get("returncode")
        if returncode is None:
            returncode = tool_result.get("exit_code")
        failed = tool_result.get("ok") is False or (returncode is not None and returncode != 0)
        for key in ("stdout", "stderr"):
            raw_text = tool_result.get(key)
            if not isinstance(raw_text, str) or len(raw_text) <= 600:
                continue
            compressed_text = ContextCompressor.collapse_passed_tests(raw_text)
            if failed and len(compressed_text) > 2000:
                trace = ContextCompressor.pinpoint_failure_trace(raw_text)
                if trace and "failure_pinpoint" not in compressed_result:
                    compressed_result["failure_pinpoint"] = trace
            if len(compressed_text) < len(raw_text):
                compressed_result[key] = compressed_text

        stdout = tool_result.get("stdout")
        if isinstance(stdout, str) and "diff --git " in stdout and len(stdout) > 2000:
            manifest = ContextCompressor.prune_diff_to_ast_manifest(stdout)
            if manifest.get("symbols"):
                compressed_result["diff_ast_manifest"] = manifest
        return compressed_result
    return tool_result


def _tool_call_index(messages: List[Dict[str, Any]]) -> Dict[str, tuple]:
    """Map tool_call_id -> (function name, parsed arguments dict)."""
    index: Dict[str, tuple] = {}
    for msg in messages:
        if msg.get("role") != "assistant":
            continue
        for tc in msg.get("tool_calls") or []:
            try:
                fn = tc.get("function", {})
                raw_args = fn.get("arguments") or "{}"
                args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                index[tc.get("id", "")] = (
                    fn.get("name", ""),
                    args if isinstance(args, dict) else {},
                )
            except Exception:
                continue
    return index


def prune_tool_history(
    messages: List[Dict[str, Any]],
    target_path: str,
    *,
    root: Optional[Path] = None,
    readonly: bool = False,
    max_unique_reads: int = 4,
    keep_commands: int = 1,
):
    """
    Context-Guard history folding (prevents O(N^2) token growth).

    1. With ``target_path``: replaces verbose read_file / read_file_lines
       responses for that path once a patch or file creation succeeded. When
       ``root`` is given, paths are normalized (``_normalize_track_path``)
       before matching so ``./a.py`` and ``a.py`` are the same file.
    2. Older ``run_command`` results (all but the newest ``keep_commands``)
       collapse to a one-line status stub carrying the Vault ID.
    3. In ``readonly`` mode, when more than ``max_unique_reads`` distinct files
       were read, the oldest reads fold into reference stubs.
    """
    from botex.core import engine as _eng

    norm_target = _eng._normalize_track_path(target_path, root) if (root and target_path) else None
    for msg in messages:
        if not target_path:
            break
        if msg.get("role") == "tool":
            content = msg.get("content", "")
            if not isinstance(content, str):
                continue
            # Check if this tool response contains file content for target_path
            maybe = f'"{target_path}"' in content or target_path in content
            if not maybe and norm_target:
                maybe = '"path"' in content  # path may be spelled differently
            if maybe:
                try:
                    data = json.loads(content)
                    if not (
                        isinstance(data, dict)
                        and "content" in data
                        and ("start" in data or "total_lines" in data)
                    ):
                        continue
                    if norm_target:
                        data_norm = _eng._normalize_track_path(str(data.get("path", "")), root)
                        if data_norm != norm_target and str(data.get("path", "")) != target_path:
                            continue
                    lines_range = (
                        f"{data.get('start', 1)}-"
                        f"{data.get('end', data.get('total_lines', data.get('total_file_lines', '?')))}"
                    )
                    sha_at_read = (
                        data.get("file_sha256")
                        or data.get("sha256_at_read")
                        or (
                            data.get("pruned_stub", {}).get("sha256_at_read")
                            if isinstance(data.get("pruned_stub"), dict)
                            else ""
                        )
                        or ""
                    )
                    data["pruned_stub"] = {
                        "path": str(data.get("path") or target_path),
                        "sha256_at_read": sha_at_read,
                        "lines_range": lines_range,
                    }
                    data["content"] = (
                        f"[File content pruned: {target_path} lines {lines_range} — changes already applied]"
                    )
                    msg["content"] = json.dumps(data)
                except Exception:
                    pass

    calls = _eng._tool_call_index(messages)

    # --- 2. Old run_command output -> status stubs -------------------------
    cmd_msgs = [
        m
        for m in messages
        if m.get("role") == "tool"
        and calls.get(m.get("tool_call_id", ""), ("",))[0] == "run_command"
    ]
    keep = max(int(keep_commands), 0)
    for msg in cmd_msgs[:-keep] if keep else cmd_msgs:
        content = msg.get("content", "")
        if not isinstance(content, str) or content.startswith("[Command '"):
            continue
        try:
            data = json.loads(content)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        _, args = calls[msg["tool_call_id"]]
        cmd = str(args.get("command", data.get("command", "?")))
        code = data.get("exit_code", "n/a")
        if data.get("error") and "exit_code" not in data:
            code = "not run"
        msg["content"] = (
            f"[Command '{cmd}' exit code {code} — output pruned to preserve "
            f"context window. Vault ID: {data.get('vault_memory_id') or 'none'}]"
        )

    # --- 3. Readonly mode: cap unique file reads ---------------------------
    if readonly and root is not None:
        reads: List[tuple] = []  # (message, normalized path)
        for m in messages:
            if m.get("role") != "tool":
                continue
            name, args = calls.get(m.get("tool_call_id", ""), ("", {}))
            if name not in ("read_file", "read_file_lines"):
                continue
            norm = _eng._normalize_track_path(str(args.get("path", "")), root)
            if norm:
                reads.append((m, norm))
        latest: Dict[str, int] = {}
        for i, (_m, p) in enumerate(reads):
            latest[p] = i
        if len(latest) > max_unique_reads:
            keep_paths = set(
                sorted(latest, key=lambda p: latest[p], reverse=True)[:max_unique_reads]
            )
            for m, p in reads:
                if p in keep_paths:
                    continue
                content = m.get("content", "")
                if not isinstance(content, str) or "[File content pruned" in content:
                    continue
                try:
                    data = json.loads(content)
                except Exception:
                    continue
                if isinstance(data, dict) and "content" in data:
                    lines_range = (
                        f"{data.get('start', 1)}-"
                        f"{data.get('end', data.get('total_lines', data.get('total_file_lines', '?')))}"
                    )
                    sha_at_read = (
                        data.get("file_sha256")
                        or data.get("sha256_at_read")
                        or (
                            data.get("pruned_stub", {}).get("sha256_at_read")
                            if isinstance(data.get("pruned_stub"), dict)
                            else ""
                        )
                        or ""
                    )
                    data["pruned_stub"] = {
                        "path": str(data.get("path") or p),
                        "sha256_at_read": sha_at_read,
                        "lines_range": lines_range,
                    }
                    data["content"] = (
                        f"[File content pruned: {p} — read earlier, folded to preserve "
                        "context window. Re-read with read_file_lines if needed.]"
                    )
                    m["content"] = json.dumps(data, ensure_ascii=False)
