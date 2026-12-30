# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""
BoteX Autonomous Code Worker — Standalone MCP Server
====================================================
Agent-agnostic Model Context Protocol (MCP) server for the BoteX execution
harness. Exposes an autonomous code-editing agent with outline-first I/O,
in-memory syntax validation, fuzzy patching, snapshot rollbacks, and quota
optimization to any MCP-compatible client.
"""

import asyncio
import atexit
import copy
import json
import logging
import math
import os
import sys
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Optional

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

# Ensure base directory is in sys.path
current_dir = os.path.dirname(os.path.abspath(__file__))
if current_dir not in sys.path:
    sys.path.insert(0, current_dir)

# Fast-path for `server.py mcp-bridge`: avoid importing the full local harness
# (~2-4s on Windows) so stdio `initialize` completes well within client timeouts.
if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] == "mcp-bridge":
    from botex.mcp_bridge import __main__ as _mcp_bridge_main

    _mcp_bridge_main.main(sys.argv[2:])
    sys.exit(0)

from botex.analytics import cli_history, cli_stats, load_analytics
from botex.benchmarks import get_recommended_models
from botex.chat import (
    default_chat_manager,
    stream_chat_turn,
)
from botex.config import (
    WorkspaceOutOfBounds,
    get_mcp_client_origin,
    is_cross_host_windows_path,
    load_config,
    resolve_provider,
    resolve_workspace,
    resolve_workspace_source,
    set_local_config,
    workspace_unmappable_reason,
    workspace_unmappable_result,
)
from botex.context_guard import read_scratchpad as _read_scratchpad
from botex.engine import run_botex_task
from botex.file_tools import get_file_outline as _get_file_outline
from botex.i18n import SUPPORTED, init_language, set_language, t
from botex.net_tools import fetch_url as _fetch_url
from botex.obsidian import (
    export_graph_index_markdown as _export_graph_index_markdown,
)
from botex.obsidian import (
    init_obsidian_vault as _init_obsidian_vault,
)
from botex.patch_engine import snapshot_manager
from botex.pricing import load_catalog, model_price
from botex.security import (
    coerce_text,
    filter_reserved_tags,
    mask_secrets,
    resolve_safe_path,
    sanitize_identifier,
    sanitize_origin_claim,
    wrap_untrusted_content,
    zdr_enforced,
)
from botex.ui import accent, dim, err, mark_status, ok, title, warn
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent
from pydantic import Field
from typing_extensions import TypedDict

from botex.core.blackbox import (
    get_blackbox_stats as _get_blackbox_stats,
)
from botex.core.blackbox import (
    get_rap_sheet as _get_rap_sheet,
)
from botex.core.blackbox import (
    record_incident as _record_incident,
)
from botex.core.capability_preflight import preflight_result_payload, preflight_task_capabilities
from botex.core.events import EventKind, drop_emitter, get_emitter
from botex.core.review_preflight import preflight_review_scope, review_preflight_payload
from botex.core.swarm_store import (
    create_arena_session as _create_arena_session,
)
from botex.core.swarm_store import (
    create_channel as _create_channel,
)
from botex.core.swarm_store import (
    extend_arena_session as _extend_arena_session,
)
from botex.core.swarm_store import (
    get_active_leases as _get_active_leases,
)
from botex.core.swarm_store import (
    get_arena_session as _get_arena_session,
)
from botex.core.swarm_store import (
    get_bot as _get_bot,
)
from botex.core.swarm_store import (
    get_bot_brief as _get_bot_brief,
)
from botex.core.swarm_store import (
    get_channel as _get_channel,
)
from botex.core.swarm_store import (
    get_channels_brief_summary as _get_channels_brief_summary,
)
from botex.core.swarm_store import (
    get_latest_arena_for_channel as _get_latest_arena_for_channel,
)
from botex.core.swarm_store import (
    list_arena_turns as _list_arena_turns,
)
from botex.core.swarm_store import (
    list_bots as _list_bots,
)
from botex.core.swarm_store import (
    list_channel_messages as _list_channel_messages,
)
from botex.core.swarm_store import (
    list_channels as _list_channels,
)
from botex.core.swarm_store import (
    post_channel_message as _post_channel_message,
)
from botex.core.swarm_store import (
    record_bot_domain_turn as _record_bot_domain_turn,
)
from botex.core.swarm_store import (
    update_arena_session as _update_arena_session,
)
from botex.core.swarm_store import (
    upsert_host_lease as _upsert_host_lease,
)
from botex.memory import (
    close_index_dbs,
)
from botex.memory import (
    delete_memory as _delete_memory,
)
from botex.memory import (
    deterministic_recall as _deterministic_recall,
)
from botex.memory import (
    find_graph_health as _find_graph_health,
)
from botex.memory import (
    gather_recall_context as _gather_recall_context,
)
from botex.memory import (
    get_backlinks as _get_backlinks,
)
from botex.memory import (
    list_memories as _list_memories,
)
from botex.memory import (
    patch_memory_section as _patch_memory_section,
)
from botex.memory import (
    read_memory as _read_memory,
)
from botex.memory import (
    reflect_memory as _reflect_memory,
)
from botex.memory import (
    save_memory as _save_memory,
)
from botex.memory import (
    search_memory as _search_memory,
)
from botex.ops.curator.channel_synthesis import (
    synthesize_channel as _synthesize_channel,
)
from botex.providers import ProviderRegistry, resolve_local_llm_base_url, sanitize_provider_error
from botex.server.task_store import (
    load_task_persistent,
    load_tasks_persistent,
    prune_persisted_tasks,
    save_task_persistent,
)

try:
    from botex.core.tool_executor import (
        edge_executor_capability_ceiling,
        execution_host_metadata,
        is_edge_workspace_reference,
        resolve_edge_executor,
    )
except ImportError:
    edge_executor_capability_ceiling = None
    execution_host_metadata = None
    is_edge_workspace_reference = None
    resolve_edge_executor = None

mcp = MCPServer("BoteX-Harness")
logger = logging.getLogger(__name__)
atexit.register(close_index_dbs)


class SubagentAttemptResult(TypedDict, total=False):
    """One model-candidate outcome inside the fallback chain."""

    model: str
    task_id: str
    status: str
    failure_kind: Optional[str]
    duration_s: float
    cost_usd: float
    rolled_back: bool
    rollback_verified: Optional[bool]
    zdr_enforced: bool


class SubagentTaskResult(TypedDict, total=False):
    """Structured result of a finished BoteX run.

    `status` is one of the engine statuses (DONE, INCOMPLETE, UNSUPPORTED,
    API_ERROR, REQUEST_TIMEOUT, TOKEN_LIMIT, TIME_LIMIT, MAX_TURNS_REACHED,
    STAGNANT_ROLLBACK, VERIFICATION_FAILED, PRICE_EXCEEDED, BUDGET_EXCEEDED,
    CONFIG_ERROR, ERROR); `failure_kind` carries the semantic cause
    (model_refusal, model_tool_misuse, no_progress, capability_missing,
    provider_auth_error, provider_policy_denied, provider_rate_limited,
    provider_error, ...).
    `ok` is true only when the task contract was fulfilled (status == DONE).
    """

    ok: bool
    task_id: str
    status: str
    failure_kind: Optional[str]
    message: str
    summary: str
    files_touched: list[str]
    exec_ran: bool
    rollback_verified: Optional[bool]
    steps: int
    duration_s: float
    cost_usd: float
    lines_added: int
    lines_removed: int
    attempts: list[SubagentAttemptResult]
    fallback_from: Optional[str]
    zdr_enforced: bool
    vault_memory_id: Optional[str]
    applied_skills: list[str]
    artifact_refs: list[str]
    memory_keys: list[str]
    blocking_reason: Optional[str]


from botex.server._scrub import (
    _ALL_SHORT_PREFIXES as _ALL_SHORT_PREFIXES,
)
from botex.server._scrub import (
    _CANDIDATE_PATTERNS as _CANDIDATE_PATTERNS,
)
from botex.server._scrub import (
    _CANDIDATE_PREFIX_WORDS as _CANDIDATE_PREFIX_WORDS,
)
from botex.server._scrub import (
    _SHORT_CANDIDATE_PATTERN as _SHORT_CANDIDATE_PATTERN,
)
from botex.server._scrub import (
    _find_candidate_suffix_len as _find_candidate_suffix_len,
)
from botex.server._scrub import (
    _slice_masked_delta as _slice_masked_delta,
)
from botex.server._scrub import (
    mask_secrets_recursive as mask_secrets_recursive,
)
from botex.server._scrub import (
    mask_stream_chunk as mask_stream_chunk,
)


def _masked_result(res: dict) -> dict:
    """Copy an engine result with secret patterns recursively redacted."""
    return mask_secrets_recursive(res)


REPORT_OFFLOAD_BYTES = 2048
_REPORT_ABSTRACT_CHARS = 400


def _offload_report(res: dict, workspace: str) -> dict:
    """Context-Guard: when summary exceeds 2 KB, store the full (masked)
    report in the Memory Vault as ``mem_task_<id>_report`` and return a copy
    whose summary/message are a compact abstract + ``vault_memory_id``."""
    summary = res.get("summary") or res.get("message") or ""
    if not isinstance(summary, str) or len(summary.encode("utf-8")) <= REPORT_OFFLOAD_BYTES:
        return res
    if not load_config().get("context_guard", {}).get("enabled", True):
        return res
    safe_id = "".join(
        c if (c.isalnum() or c in "_-") else "_" for c in str(res.get("task_id") or "unknown")
    )
    mem_id = f"mem_task_{safe_id}_report"
    saved = _save_memory(
        workspace_dir=workspace,
        title=f"Task {res.get('task_id')} audit report",
        content=wrap_untrusted_content(
            summary, tag="untrusted_command_output", source="subagent_report"
        ),
        kind="context",
        tags=["ephemeral", "context_guard", "task_report"],
        memory_id=mem_id,
        origin="context_guard:run_subagent",
    )
    if not saved.get("ok"):
        return res  # offload failed — keep the full inline report
    abstract = summary[:_REPORT_ABSTRACT_CHARS].rstrip()
    compact = (
        f"{abstract}…\n[Report truncated; full text in Memory Vault: "
        f"'{mem_id}'. read_memory(memory_id='{mem_id}')]"
    )
    out = dict(res)
    out["summary"] = compact
    if isinstance(out.get("message"), str):
        out["message"] = compact
    out["vault_memory_id"] = mem_id
    return out


def _format_result_text(res: dict) -> str:
    """Human-readable task report (kept as TextContent for legacy clients).
    When the report was offloaded to the Memory Vault this is a compact
    Task Scorecard (< 1 KB) with a read_memory pointer."""
    status_str = "SUCCESS" if res.get("ok") else "FAILURE"
    files = list(res.get("files_touched", []))
    offloaded = res.get("vault_memory_id")
    if offloaded and len(files) > 5:
        files = files[:5] + [f"... (+{len(res.get('files_touched', [])) - 5} more)"]
    files_str = ", ".join(files) or "(none)"
    cost_str = f"${float(res.get('cost_usd') or 0.0):.5f} USD"
    summary_text = res.get("summary") or res.get("message", "")
    lines = [
        f"[{status_str}] BoteX finished task '{res.get('task_id')}' in {res.get('steps', 0)} steps.",
        f"- Status: {res.get('status')}",
    ]
    if res.get("failure_kind"):
        lines.append(f"- Failure kind: {res['failure_kind']}")
    attempts = res.get("attempts") or []
    if len(attempts) > 1:
        chain = " -> ".join(f"{a.get('model')}({a.get('status')})" for a in attempts)
        lines.append(f"- Model chain: {chain}")
    if res.get("rollback_verified") is False:
        lines.append("- WARNING: rollback could not be verified — workspace may be dirty")
    if res.get("zdr_enforced") is False:
        lines.append("- Privacy: non-ZDR — provider may log or train on prompts")
    lines += [
        f"- Duration: {res.get('duration_s', 0)}s | Cost: {cost_str}",
        f"- Modified files: {files_str}",
        f"- Line balance: +{res.get('lines_added', 0)} / -{res.get('lines_removed', 0)}",
    ]
    if res.get("applied_skills"):
        lines.append(f"- Applied skills: {', '.join(res['applied_skills'])}")
    if offloaded:
        lines.append(
            "- Full audit report saved to Memory Vault. "
            f"Run read_memory(memory_id='{offloaded}') for complete diff."
        )
        return "\n".join(lines)
    lines.append(f"\nChange summary:\n{summary_text}")
    return "\n".join(lines)


_TASKS: dict[str, dict] = {}
_TASK_SEMAPHORE = asyncio.Semaphore(
    int(load_config().get("engine", {}).get("max_concurrent_tasks", 3))
)
_TERMINAL_TASK_STATUSES = frozenset({"DONE", "FAILED", "CANCELLED"})
_TASK_PRUNE_INTERVAL_S = 300.0
_LAST_TASK_PRUNE_AT: float = 0.0
_TASK_PRUNE_TASK: asyncio.Task[Any] | None = None


def _task_persist_workspace(entry: dict[str, Any]) -> str:
    ws = str((entry.get("request") or {}).get("workspace_dir") or "")
    return "" if ws.startswith("edge://") else ws


async def _persist_task_entry(task_id: str, entry: dict[str, Any]) -> None:
    await asyncio.to_thread(save_task_persistent, task_id, entry, _task_persist_workspace(entry))


async def _background_task(task_id: str, kwargs: dict) -> None:
    entry = _TASKS[task_id]
    entry["status"] = "RUNNING"
    try:
        async with _TASK_SEMAPHORE:
            tool_result = await run_subagent(**kwargs)
            # `result` keeps the legacy pretty-text report; `result_data`
            # carries the full structured engine result.
            entry["result"] = (
                mask_secrets(tool_result.content[0].text) if tool_result.content else ""
            )
            entry["result_data"] = mask_secrets_recursive(tool_result.structured_content or {})
            structured = entry["result_data"]
            ok = structured.get("ok") if isinstance(structured, dict) else None
            if ok is False:
                entry["status"] = (
                    "CANCELLED" if structured.get("status") == "CANCELLED" else "FAILED"
                )
            else:
                entry["status"] = "DONE"
    except asyncio.CancelledError:
        entry["status"] = "CANCELLED"
        raise
    except Exception as exc:
        entry["status"] = "FAILED"
        entry["result"] = f"Background task failed: {mask_secrets(str(exc))[:500]}"
    finally:
        entry["finished_at"] = time.time()
        await _persist_task_entry(task_id, entry)


def _cleanup_tasks() -> None:
    global _LAST_TASK_PRUNE_AT
    ttl = int(load_config().get("engine", {}).get("task_result_ttl_s", 3600))
    now = time.time()
    for task_id, entry in list(_TASKS.items()):
        fin = entry.get("restored_at") or entry.get("finished_at") or entry.get("created_at") or 0
        if entry.get("status") in _TERMINAL_TASK_STATUSES and (now - fin) > ttl:
            _TASKS.pop(task_id, None)
            # arena v2.1.0 F6: evict the event emitter alongside the task —
            # drop_emitter had zero production callers -> unbounded growth.
            drop_emitter(task_id)
    if now - _LAST_TASK_PRUNE_AT >= _TASK_PRUNE_INTERVAL_S:
        # Throttle stamp precedes the scan so a prune failure cannot
        # retry-spin on every status poll.
        global _TASK_PRUNE_TASK
        if _TASK_PRUNE_TASK is not None and not _TASK_PRUNE_TASK.done():
            return
        _LAST_TASK_PRUNE_AT = now
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            try:
                prune_persisted_tasks("")
            except Exception as exc:
                logger.warning("Persisted task prune failed: %s", type(exc).__name__)
        else:

            async def _run_prune() -> None:
                try:
                    await asyncio.to_thread(prune_persisted_tasks, "")
                except Exception as exc:
                    logger.warning("Persisted task prune failed: %s", type(exc).__name__)

            _TASK_PRUNE_TASK = loop.create_task(_run_prune())


def _resolve_call_origin(origin: str = "") -> str:
    """Resolve per-call provenance '<agent>@<host>', falling back to session headers."""
    return sanitize_origin_claim(origin or "") or get_mcp_client_origin("botex")


def _resolve_edge_or_miss(workspace_dir: str, task_id: str = ""):
    """Resolve a live edge executor; fail closed when the reference is explicitly edge-like."""
    raw = str(workspace_dir or "").strip()
    edge_exec = None
    if resolve_edge_executor is not None and raw:
        edge_exec = resolve_edge_executor(raw)
    if edge_exec is not None:
        return edge_exec, ""
    is_edge_ref = bool(is_edge_workspace_reference(raw)) if is_edge_workspace_reference else False
    if not raw or not is_edge_ref:
        return None, ""
    message = (
        f"Edge workspace '{raw}' has no live edge session; refusing cloud fallback. "
        "Reconnect the edge runner or pass a local workspace path explicitly."
    )
    logger.warning("edge resolution missed; refusing cloud fallback")
    if task_id:
        get_emitter(task_id).emit(
            EventKind.ERROR,
            reason="edge_session_unavailable",
            workspace_ref=raw,
            message=message,
        )
    return None, message


def _workspace_unmappable_or_none(workspace_dir: str, edge_exec: Any) -> Optional[dict[str, Any]]:
    """Structured ``workspace_unmappable`` rejection for an explicit path this
    host cannot map; ``None`` when admissible. A live edge executor is a valid
    mapping, so this runs only after the Edge gate let a non-edge request through
    (an offline edge workspace keeps its distinct ``edge_offline`` error)."""
    if edge_exec is not None:
        return None
    reason = workspace_unmappable_reason(workspace_dir)
    if reason is None:
        return None
    return {
        **workspace_unmappable_result(workspace_dir, reason),
        "files_touched": [],
        "exec_ran": False,
        "steps": 0,
        "attempts": [],
        "duration_s": 0.0,
        "cost_usd": 0.0,
        "execution_host": {"type": "unexecuted", "reason": "workspace_unmappable"},
    }


# ---------------------------------------------------------------------------
# Tethered Bots visibility — Cloud Soul store + edge fast-cache fallbacks
# ---------------------------------------------------------------------------

# Per-session brief dedup: (session_id, slug) -> last emitted etag. Keeps
# recall/read_memory piggybacks cheap — the same unchanged brief is never
# re-broadcast within one client session.
_SEEN_BRIEF_ETAGS_MAX = 4096
_SEEN_BRIEF_ETAGS_TTL_S = 1800.0
_SEEN_BRIEF_ETAGS: "OrderedDict[tuple[str, str], tuple[str, float]]" = OrderedDict()

_SWARM_BRIEF_DIGEST_TTL_S = 120.0
_SWARM_BRIEF_DIGEST_LOCK = threading.Lock()
_SWARM_BRIEF_DIGEST_CACHE: Optional[tuple[float, dict[str, Any]]] = None
_SWARM_BRIEF_DIGEST_REFRESHING = False


def _reset_swarm_brief_digest_cache() -> None:
    global _SWARM_BRIEF_DIGEST_CACHE, _SWARM_BRIEF_DIGEST_REFRESHING
    with _SWARM_BRIEF_DIGEST_LOCK:
        _SWARM_BRIEF_DIGEST_CACHE = None
        _SWARM_BRIEF_DIGEST_REFRESHING = False


def _prime_swarm_brief_digest_cache(digest: dict[str, Any]) -> None:
    global _SWARM_BRIEF_DIGEST_CACHE
    if not isinstance(digest, dict):
        return
    clean = {
        "constitution": coerce_text(mask_secrets(str(digest.get("constitution") or "")))[:300],
        "blackbox": {
            str(k): int(v) for k, v in (digest.get("blackbox") or {}).items() if isinstance(v, int)
        },
        "channels_open": int(digest.get("channels_open") or 0),
    }
    with _SWARM_BRIEF_DIGEST_LOCK:
        _SWARM_BRIEF_DIGEST_CACHE = (time.monotonic(), clean)


_TRUSTED_CONSTITUTION_ORIGINS = frozenset({"human", "human-curated", "operator"})


def _is_protected_constitution_note(ws: str, memory_id: str) -> bool:
    mid = str(memory_id or "").strip()
    if not mid:
        return False
    pinned = os.environ.get("BOTEX_SWARM_CONSTITUTION_ID", "").strip()
    if pinned and mid == pinned:
        return True
    for sc in ("global", "local"):
        try:
            note = _read_memory(workspace_dir=ws, memory_id=mid, scope=sc)
        except Exception:
            continue
        if not isinstance(note, dict) or not note.get("ok"):
            continue
        meta = note.get("metadata") if isinstance(note.get("metadata"), dict) else {}
        tags = meta.get("tags") if isinstance(meta.get("tags"), list) else []
        if any(str(t).strip().lower().lstrip("#") == "swarm-constitution" for t in tags):
            return True
    return False


def _build_swarm_brief_digest() -> dict[str, Any]:
    """Build compact (<500 B) Swarm Brief digest from vault, BlackBox, and channels."""
    constitution = ""
    ws_dir = resolve_workspace("")
    pinned_const_id = os.environ.get("BOTEX_SWARM_CONSTITUTION_ID", "").strip()
    try:
        res = _search_memory(
            workspace_dir=ws_dir,
            tag="swarm-constitution",
            scope="global",
            project="swarm",
        )
        memories = res.get("memories") if isinstance(res, dict) else None
        for cand in memories or []:
            if not isinstance(cand, dict):
                continue
            cand_id = str(cand.get("id") or "")
            if not cand_id or (pinned_const_id and cand_id != pinned_const_id):
                continue
            src = str(cand.get("source") or cand.get("origin") or "").strip().lower()
            if not src:
                note = _read_memory(
                    workspace_dir=ws_dir,
                    memory_id=cand_id,
                    scope=str(cand.get("scope") or "global"),
                )
                meta = note.get("metadata") if isinstance(note, dict) and note.get("ok") else {}
                src = str((meta or {}).get("source") or "").strip().lower()
            if src not in _TRUSTED_CONSTITUTION_ORIGINS:
                continue
            raw = str(
                cand.get("compiled_truth") or cand.get("content") or cand.get("preview") or ""
            ).strip()
            constitution = coerce_text(mask_secrets(" ".join(raw.split())))[:300]
            break
    except Exception:
        constitution = ""

    try:
        stats = _get_blackbox_stats(workspace_id="", window_days=30)
        bb_counts = {
            str(k): int(v)
            for k, v in (stats.get("counts_by_code") or {}).items()
            if isinstance(v, int)
        }
    except Exception:
        bb_counts = {}

    try:
        ch_summary = _get_channels_brief_summary(recent_limit=0)
        open_channels = int(ch_summary.get("open") or 0)
    except Exception:
        open_channels = 0
    return {
        "constitution": constitution,
        "blackbox": bb_counts,
        "channels_open": open_channels,
    }


def _warm_swarm_brief_digest_cache() -> Optional[dict[str, Any]]:
    """Populate the 120s piggyback digest cache synchronously; returns None on error."""
    global _SWARM_BRIEF_DIGEST_REFRESHING
    try:
        digest = _build_swarm_brief_digest()
        _prime_swarm_brief_digest_cache(digest)
        return copy.deepcopy(digest)
    except Exception:
        logger.debug("swarm_brief_digest cache warm failed", exc_info=True)
        return None
    finally:
        with _SWARM_BRIEF_DIGEST_LOCK:
            _SWARM_BRIEF_DIGEST_REFRESHING = False


def _get_warm_swarm_brief_digest(*, trigger_lazy_bg: bool = True) -> Optional[dict[str, Any]]:
    """Return cached digest if warm; otherwise return None (non-blocking)."""
    global _SWARM_BRIEF_DIGEST_REFRESHING
    now_mono = time.monotonic()
    with _SWARM_BRIEF_DIGEST_LOCK:
        cached = _SWARM_BRIEF_DIGEST_CACHE
        if cached is not None and (now_mono - cached[0]) < _SWARM_BRIEF_DIGEST_TTL_S:
            return copy.deepcopy(cached[1])
        should_spawn = (
            trigger_lazy_bg
            and not _SWARM_BRIEF_DIGEST_REFRESHING
            and not os.environ.get("PYTEST_CURRENT_TEST")
        )
        if should_spawn:
            _SWARM_BRIEF_DIGEST_REFRESHING = True
    if should_spawn:
        threading.Thread(target=_warm_swarm_brief_digest_cache, daemon=True).start()
    return None


def _reset_seen_brief_etags() -> None:
    _SEEN_BRIEF_ETAGS.clear()
    _reset_swarm_brief_digest_cache()


def _record_turn_for_projects(projects: Any) -> None:
    """Increment domain turn counters best-effort for matching active bots."""
    items = projects if isinstance(projects, (list, tuple, set)) else [projects]
    for item in items:
        slug_or_ns = str(item or "").strip()
        if slug_or_ns and slug_or_ns != "_unassigned":
            try:
                _record_bot_domain_turn(slug_or_ns)
            except Exception:
                logger.debug("record_bot_domain_turn skipped", exc_info=True)


def _local_bot_briefs(namespace: str = "") -> list[dict[str, Any]]:
    """Edge fast-cache briefs; empty list on any read error (offline-safe)."""
    try:
        from botex.edge.runner import read_local_bot_briefs

        return read_local_bot_briefs(namespace=namespace)
    except Exception:
        return []


def _cloud_bot_brief(slug: str) -> Optional[dict[str, Any]]:
    try:
        return _get_bot_brief(slug)
    except Exception:
        return None


def _swarm_guardians() -> list[dict[str, Any]]:
    """Compact guardian roster from Cloud Soul; edge fast-cache fallback."""
    guardians: list[dict[str, Any]] = []
    try:
        bots = _list_bots(status="active") or []
    except Exception:
        bots = []
    for b in bots:
        slug = str(b.get("slug") or "")
        if not slug:
            continue
        guardians.append(
            {
                "slug": slug,
                "namespace": str(b.get("namespace") or ""),
                "status": str(b.get("status") or "active"),
                "role_desc": str(b.get("role_desc") or "")[:80],
            }
        )
    if not guardians:
        for lb in _local_bot_briefs():
            slug = str(lb.get("slug") or "")
            if not slug:
                continue
            guardians.append(
                {
                    "slug": slug,
                    "namespace": str(lb.get("namespace") or ""),
                    "status": "active",
                    "role_desc": str(lb.get("role_desc") or "")[:80],
                }
            )
    return guardians


def _local_brief_for_slug(slug: str) -> Optional[dict[str, Any]]:
    return next((lb for lb in _local_bot_briefs() if str(lb.get("slug") or "") == slug), None)


def _attach_swarm_visibility_piggyback(
    payload: dict[str, Any], *, namespace: str = "", session_key: str = ""
) -> dict[str, Any]:
    """Attach ``swarm_guardians`` + a session-ETag-deduped ``active_brief`` to a
    successful tool payload (recall_memory / read_memory)."""
    if not isinstance(payload, dict) or not payload.get("ok"):
        return payload
    guardians = _swarm_guardians()
    payload["swarm_guardians"] = guardians
    digest = _get_warm_swarm_brief_digest()
    if digest is not None:
        payload["swarm_brief_digest"] = digest
    ns = str(namespace or "").strip()
    if ns:
        slugs = [g["slug"] for g in guardians if g["namespace"] == ns or g["slug"] == ns]
    else:
        slugs = [g["slug"] for g in guardians if g["namespace"] in ("swarm", "global")]
    if not slugs:
        return payload
    slug = slugs[0]
    brief = _cloud_bot_brief(slug) or _local_brief_for_slug(slug)
    if not brief:
        return payload
    etag = str(brief.get("etag") or "")
    session_id = str(session_key or "").strip() or get_mcp_client_origin("botex")
    key = (session_id, slug)
    now_mono = time.monotonic()
    cached = _SEEN_BRIEF_ETAGS.get(key)
    if (
        cached is not None
        and cached[0] == etag
        and (now_mono - cached[1]) < _SEEN_BRIEF_ETAGS_TTL_S
    ):
        _SEEN_BRIEF_ETAGS.move_to_end(key)
        return payload
    _SEEN_BRIEF_ETAGS[key] = (etag, now_mono)
    _SEEN_BRIEF_ETAGS.move_to_end(key)
    while len(_SEEN_BRIEF_ETAGS) > _SEEN_BRIEF_ETAGS_MAX:
        _SEEN_BRIEF_ETAGS.popitem(last=False)
    payload["active_brief"] = {
        "slug": slug,
        "namespace": str(brief.get("namespace") or ""),
        "etag": etag,
        "fencing_epoch": int(brief.get("fencing_epoch") or 0),
        "content": str(brief.get("content") or ""),
    }
    return payload


_INSTRUCTIONS_EXCERPT_CHARS = 4000


def _read_instructions_excerpt(instructions_path: str) -> str:
    """Bounded, secret-masked excerpt of a registered bot's instructions file.

    The path must resolve INSIDE the effective workspace — traversal and
    out-of-workspace absolute paths fail closed to "".
    """
    try:
        target = resolve_safe_path(resolve_workspace(""), str(instructions_path or "").strip())
        if not target.is_file():
            return ""
        raw = target.read_text(encoding="utf-8", errors="replace")
        return mask_secrets(raw[:_INSTRUCTIONS_EXCERPT_CHARS])
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Public MCP Tools (Exposed to MCP clients)
# ---------------------------------------------------------------------------


@mcp.tool()
async def start_task(
    task: str,
    files: list[str] = [],  # noqa: B006  # FastMCP JSON schema default
    workspace_dir: Annotated[
        str, Field(description="Workspace path or 'edge://<dev>/<ws>'. Empty = default.")
    ] = "",
    model: str = "",
    profile: Annotated[
        str, Field(description="Config profile ('default'|'coding'|'auto-beta'|'fast').")
    ] = "",
    provider: Annotated[
        str,
        Field(
            description="openrouter-free|nvidia|google|ollama|groq|cloudflare|openrouter. REQUIRED unless BOTEX_PROVIDER is set."
        ),
    ] = "",
    mode: Annotated[
        str, Field(description="readonly|edit|destructive|full (empty = config).")
    ] = "",
    max_turns: Annotated[int, Field(description="Max loop steps (0 = config).")] = 0,
    max_tokens: Annotated[
        int, Field(description="Per-turn token cap (0 = config; ~8000+ for reasoning).")
    ] = 0,
    max_duration_s: Annotated[
        int, Field(description="Wall-clock limit in seconds (0 = config).")
    ] = 0,
    budget_limit_usd: Annotated[
        float, Field(description="Daily USD cap (<0 = config, 0 = unlimited).")
    ] = -1.0,
    allow_destructive: Annotated[
        bool, Field(description="Permit delete_file/move_file (needs user consent).")
    ] = False,
    allow_exec: Annotated[
        bool, Field(description="Permit run_command; not a sandbox (needs user consent).")
    ] = False,
    allow_git_read: Annotated[
        bool,
        Field(
            description="Permit run_command narrowed to read-only git verbs "
            "(status/log/diff/show/fetch-remote-only); safe for review tasks."
        ),
    ] = False,
    allow_net: Annotated[bool, Field(description="Permit read-only read_url.")] = False,
    net_allowed_hosts: list[str] = [],  # noqa: B006  # FastMCP JSON schema default
    net_allowed_urls: list[str] = [],  # noqa: B006  # FastMCP JSON schema default
    api_key: str = "",
    output_path: Annotated[
        str, Field(description="Required workspace-relative output file for DONE.")
    ] = "",
    verify_command: Annotated[
        str, Field(description="Allowlisted command that must pass before DONE.")
    ] = "",
    requires_exec: Annotated[
        bool, Field(description="Declare that the task requires command execution.")
    ] = False,
    recipe: Annotated[
        str,
        Field(
            description="Workflow persona (planner|code-explorer|reviewer|security-reviewer|build-resolver|tdd)."
        ),
    ] = "",
    allow_non_zdr: Annotated[
        bool, Field(description="Consent to relax Zero Data Retention (needed for :free).")
    ] = False,
    allow_expensive_model: bool = False,
    approval_policy: Annotated[str, Field(description="none|high_risk|mutations|all_risky.")] = "",
    channel_id: str = "",
    channel_sender_slug: str = "",
    origin: str = "",
) -> dict[str, Any]:
    """Async version of `run_subagent`: queues a task and returns `{task_id, status: "QUEUED"}` for `get_task_status`."""
    _cleanup_tasks()
    effective_prov = (provider or "").strip() or os.environ.get("BOTEX_PROVIDER", "").strip()
    avail_provs = ", ".join((load_config().get("providers") or {}).keys())
    if not effective_prov:
        return {
            "ok": False,
            "status": "CONFIG_ERROR",
            "failure_kind": "security_or_policy_block",
            "message": (
                "Explicit 'provider' is required — delegation without one "
                f"silently routes to paid 'openrouter'. Specify one of: {avail_provs}."
            ),
        }
    _resolved_prov, _prov_cfg = resolve_provider(effective_prov)
    if not _prov_cfg:
        return {
            "ok": False,
            "status": "CONFIG_ERROR",
            "failure_kind": "security_or_policy_block",
            "message": (
                f"Unknown provider '{effective_prov}'. Available providers: {avail_provs}."
            ),
        }
    provider = _resolved_prov
    max_queued = int(load_config().get("engine", {}).get("max_queued_tasks", 32))
    active_count = sum(entry.get("status") in {"QUEUED", "RUNNING"} for entry in _TASKS.values())
    if active_count >= max_queued:
        return {
            "ok": False,
            "status": "TOO_MANY_QUEUED",
            "message": f"Task queue limit reached ({max_queued}).",
        }
    effective_origin = _resolve_call_origin(origin)
    task_id = uuid.uuid4().hex[:12]
    edge_exec, edge_miss = _resolve_edge_or_miss(workspace_dir, task_id)
    if edge_miss:
        return {
            "ok": False,
            "task_id": task_id,
            "status": "EDGE_SESSION_UNAVAILABLE",
            "failure_kind": "workspace_or_security",
            "error_code": "edge_offline",
            "message": edge_miss,
            "origin": effective_origin,
        }
    unmappable = _workspace_unmappable_or_none(workspace_dir, edge_exec)
    if unmappable:
        return {**unmappable, "task_id": task_id, "origin": effective_origin}
    edge_caps = (
        edge_executor_capability_ceiling(edge_exec)
        if edge_exec is not None and edge_executor_capability_ceiling is not None
        else None
    )
    preflight = preflight_task_capabilities(
        mode=mode,
        allow_destructive=True if allow_destructive else None,
        allow_exec=True if allow_exec else None,
        allow_net=True if allow_net else None,
        allow_git_read=True if allow_git_read else None,
        verify_command=verify_command,
        output_path=output_path,
        recipe=recipe,
        requires_exec=requires_exec,
        edge_capabilities=edge_caps,
    )
    if not preflight.ok:
        return {
            **preflight_result_payload(preflight, task_id=""),
            "queued": False,
            "preflight": "ingress",
            "origin": effective_origin,
        }
    resolved_ws = workspace_dir if edge_exec is not None else resolve_workspace(workspace_dir)
    review_pf = preflight_review_scope(
        recipe=recipe,
        files=files,
        workspace_dir=resolved_ws,
        allow_git_read=bool(allow_git_read),
        allow_exec=bool(allow_exec),
    )
    if not review_pf.ok:
        return {
            **review_preflight_payload(review_pf, task_id=""),
            "queued": False,
            "preflight": "review_scope",
            "origin": effective_origin,
        }
    if review_pf.warnings:
        logger.warning(
            "review_preflight warning files=%d shards=%d diff_first_hint=%s",
            review_pf.file_count,
            len(review_pf.suggested_shards),
            review_pf.diff_first_hint,
        )
    kwargs = {
        "task": task,
        "files": files,
        # Logical edge workspace IDs are not local paths — skip local
        # containment resolution; run_subagent routes via the executor.
        "workspace_dir": workspace_dir
        if edge_exec is not None
        else resolve_workspace(workspace_dir),
        "model": model,
        "profile": profile,
        "provider": provider,
        "mode": mode,
        "max_turns": max_turns,
        "max_tokens": max_tokens,
        "max_duration_s": max_duration_s,
        "budget_limit_usd": budget_limit_usd,
        "allow_destructive": allow_destructive,
        "allow_exec": allow_exec,
        "allow_git_read": allow_git_read,
        "allow_net": allow_net,
        "net_allowed_hosts": net_allowed_hosts,
        "net_allowed_urls": net_allowed_urls,
        "api_key": api_key,
        "output_path": output_path,
        "verify_command": verify_command,
        "requires_exec": requires_exec,
        "recipe": recipe,
        "allow_non_zdr": allow_non_zdr,
        "allow_expensive_model": allow_expensive_model,
        "approval_policy": approval_policy,
        "channel_id": channel_id,
        "channel_sender_slug": channel_sender_slug,
        "origin": effective_origin,
    }
    persisted_request = dict(kwargs)
    persisted_request["api_key"] = ""
    entry = {
        "task_id": task_id,
        "task": mask_secrets(task),
        "request": mask_secrets_recursive(persisted_request),
        "status": "QUEUED",
        "created_at": time.time(),
        "finished_at": None,
        "result": None,
        "result_data": None,
        "origin": effective_origin,
        "async_task": None,
    }
    _TASKS[task_id] = entry
    await _persist_task_entry(task_id, entry)
    entry["async_task"] = asyncio.create_task(_background_task(task_id, kwargs))
    return {"task_id": task_id, "status": "QUEUED", "origin": effective_origin}


@mcp.tool()
async def get_task_status(
    task_id: str,
    timeout_s: Annotated[int, Field(description="Server-side long-poll cap up to 600s.")] = 0,
    collected_by: Annotated[str, Field(description="Optional collector origin override.")] = "",
) -> dict[str, Any]:
    """Return status and `result_data` for a `start_task` run (check `result_data.ok` for verified outcome; delivery marks `collected`)."""
    _cleanup_tasks()
    entry = _TASKS.get(task_id)
    if not entry:
        # Terminal results outlive their in-memory TTL on disk — O(1)
        # restore of this task only, merged on the event loop so worker
        # threads never mutate _TASKS.
        restored = await asyncio.to_thread(load_task_persistent, task_id)
        if restored is not None:
            restored["restored_at"] = time.time()
            entry = _TASKS.setdefault(restored["task_id"], restored)
    if not entry:
        return {"ok": False, "status": "NOT_FOUND", "task_id": task_id}
    deadline = time.monotonic() + max(0, min(int(timeout_s), 600))
    while True:
        if entry.get("status") in _TERMINAL_TASK_STATUSES:
            result: dict[str, Any] = {
                "ok": True,
                "task_id": task_id,
                "status": entry["status"],
                "collected": True,
            }
            if entry.get("origin"):
                result["origin"] = entry["origin"]
            # `result` is the pretty-text report (legacy); `result_data` is the
            # structured engine result (status, failure_kind, attempts, ...).
            result["result"] = entry.get("result", "")
            if entry.get("result_data"):
                result["result_data"] = entry["result_data"]
            # Mark collected only as the terminal payload is actually being
            # returned — deadline and abort paths must never touch the flag.
            entry["collected"] = True
            entry["collected_at"] = time.time()
            entry["collected_by"] = _resolve_call_origin(collected_by)
            await _persist_task_entry(task_id, entry)
            return result
        if time.monotonic() >= deadline:
            poll_timed_out = (max(0, min(int(timeout_s), 600)) > 0) and (
                time.monotonic() >= deadline
            )
            return {
                "ok": True,
                "task_id": task_id,
                "status": entry["status"],
                "poll_timed_out": poll_timed_out,
                "deadline_expires": poll_timed_out,
            }
        await asyncio.sleep(1.5)


@mcp.tool()
async def list_tasks(
    uncollected_only: Annotated[
        bool, Field(description="Only terminal tasks not yet collected.")
    ] = False,
    origin: Annotated[str, Field(description="Filter by exact '<agent>@<host>' origin.")] = "",
    limit: Annotated[int, Field(description="Max rows (1..200, newest first).")] = 50,
) -> dict[str, Any]:
    """List background tasks (`{task_id, status, created_at, origin, collected}`) for orphan/startup recovery."""
    _cleanup_tasks()
    max_rows = max(1, min(int(limit), 200))
    restored = await asyncio.to_thread(load_tasks_persistent)
    merged: dict[str, dict[str, Any]] = dict(restored)
    merged.update(_TASKS)
    entries = sorted(merged.items(), key=lambda kv: kv[1].get("created_at") or 0, reverse=True)
    tasks = []
    for tid, entry in entries:
        status = entry.get("status")
        if uncollected_only and (
            status not in _TERMINAL_TASK_STATUSES or entry.get("collected") is True
        ):
            continue
        if origin and entry.get("origin") != origin:
            continue
        tasks.append(
            {
                "task_id": tid,
                "status": status,
                "created_at": entry.get("created_at"),
                "origin": entry.get("origin", ""),
                "collected": entry.get("collected") is True,
            }
        )
        if len(tasks) >= max_rows:
            break
    return {"ok": True, "tasks": tasks, "count": len(tasks)}


@mcp.tool()
async def fetch_url(
    url: str,
    max_bytes: Annotated[int, Field(description="Max response bytes (0 = default cap).")] = 0,
) -> dict[str, Any]:
    """Fetch one public http(s) text document with SSRF guards and secret masking."""
    net_cfg = load_config().get("net", {})
    return await _fetch_url(
        url,
        net_cfg=net_cfg,
        max_bytes=max_bytes or None,
    )


@mcp.tool()
async def recommend_models(
    task_type: str = "coding",
    limit: int = 5,
    include_free: Annotated[
        bool,
        Field(description="Include :free non-ZDR models (needs allow_non_zdr or openrouter-free)."),
    ] = False,
    provider: Annotated[
        str,
        Field(description="Provider name, 'auto'/'all', or CSV list of daily providers."),
    ] = "",
    profile: str = "",
    tier: str = "auto",
    recipe: str = "",
    est_tokens: Annotated[
        int,
        Field(description="Estimated request tokens for per-model preflight checks."),
    ] = 0,
    exclude_throttled: Annotated[
        bool,
        Field(description="Omit models currently in cooldown or flagged by preflight_skip."),
    ] = False,
) -> str:
    """Rank models by task, benchmarks, and live RPM/TPM headroom across daily providers."""
    results = get_recommended_models(
        task_type,
        limit,
        include_free=include_free,
        provider=provider or "openrouter",
        profile=profile or None,
        tier=tier or "auto",
        recipe=recipe or None,
        est_tokens=est_tokens,
        exclude_throttled=exclude_throttled,
    )
    return json.dumps(results, indent=2)


@mcp.tool()
async def run_subagent(
    task: str,
    files: list[str] = [],  # noqa: B006  # FastMCP JSON schema default
    workspace_dir: Annotated[
        str, Field(description="Workspace path or 'edge://<dev>/<ws>'. Empty = default.")
    ] = "",
    model: str = "",
    profile: Annotated[
        str, Field(description="Config profile ('default'|'coding'|'auto-beta'|'fast').")
    ] = "",
    provider: Annotated[
        str,
        Field(
            description="openrouter-free|nvidia|google|ollama|groq|cloudflare|openrouter. REQUIRED unless BOTEX_PROVIDER is set."
        ),
    ] = "",
    mode: Annotated[
        str, Field(description="readonly|edit|destructive|full ('readonly' is hard read-only).")
    ] = "",
    max_turns: Annotated[int, Field(description="Max loop steps (0 = config).")] = 0,
    max_tokens: Annotated[
        int, Field(description="Per-turn token cap (0 = config; ~8000+ for reasoning).")
    ] = 0,
    max_duration_s: Annotated[
        int, Field(description="Wall-clock limit in seconds (0 = config).")
    ] = 0,
    budget_limit_usd: Annotated[
        float, Field(description="Daily USD cap (<0 = config, 0 = unlimited).")
    ] = -1.0,
    allow_destructive: Annotated[
        bool, Field(description="Permit delete_file/move_file (needs user consent).")
    ] = False,
    allow_exec: Annotated[
        bool, Field(description="Permit run_command; not a sandbox (needs user consent).")
    ] = False,
    allow_git_read: Annotated[
        bool,
        Field(
            description="Permit run_command narrowed to read-only git verbs "
            "(status/log/diff/show/fetch-remote-only); safe for review tasks."
        ),
    ] = False,
    api_key: str = "",
    output_path: Annotated[
        str, Field(description="Required workspace-relative output file for DONE.")
    ] = "",
    allow_net: Annotated[bool, Field(description="Permit read-only read_url.")] = False,
    net_allowed_hosts: list[str] = [],  # noqa: B006  # FastMCP JSON schema default
    net_allowed_urls: list[str] = [],  # noqa: B006  # FastMCP JSON schema default
    verify_command: Annotated[
        str, Field(description="Allowlisted command that must pass before DONE.")
    ] = "",
    requires_exec: Annotated[
        bool, Field(description="Declare that the task requires command execution.")
    ] = False,
    recipe: Annotated[
        str,
        Field(
            description="Workflow persona (planner|code-explorer|reviewer|security-reviewer|build-resolver|tdd)."
        ),
    ] = "",
    allow_non_zdr: Annotated[
        bool, Field(description="Consent to relax Zero Data Retention (needed for :free).")
    ] = False,
    allow_expensive_model: bool = False,
    approval_policy: Annotated[str, Field(description="none|high_risk|mutations|all_risky.")] = "",
    channel_id: str = "",
    channel_sender_slug: str = "",
    origin: str = "",
) -> Annotated[CallToolResult, SubagentTaskResult]:
    """Run BoteX synchronously inside `workspace_dir`; call `recommend_models` first if model is unspecified (`ok` is true only when `status == DONE`)."""
    effective_prov = (provider or "").strip() or os.environ.get("BOTEX_PROVIDER", "").strip()
    avail_provs = ", ".join((load_config().get("providers") or {}).keys())
    _err_base = {
        "ok": False,
        "status": "CONFIG_ERROR",
        "failure_kind": "security_or_policy_block",
        "files_touched": [],
        "exec_ran": False,
        "steps": 0,
        "attempts": [],
        "duration_s": 0.0,
        "cost_usd": 0.0,
    }
    if not effective_prov:
        err_res = {
            **_err_base,
            "message": (
                "Explicit 'provider' is required — delegation without one "
                f"silently routes to paid 'openrouter'. Specify one of: {avail_provs}."
            ),
        }
        return CallToolResult(
            content=[TextContent(type="text", text=_format_result_text(err_res))],
            structured_content=err_res,
        )
    _resolved_prov, _prov_cfg = resolve_provider(effective_prov)
    if not _prov_cfg:
        err_res = {
            **_err_base,
            "message": (
                f"Unknown provider '{effective_prov}'. Available providers: {avail_provs}."
            ),
        }
        return CallToolResult(
            content=[TextContent(type="text", text=_format_result_text(err_res))],
            structured_content=err_res,
        )
    provider = _resolved_prov
    edge_reject_id = uuid.uuid4().hex[:12]
    edge_exec, edge_miss = _resolve_edge_or_miss(workspace_dir, edge_reject_id)
    if edge_miss:
        err_res = {
            **_err_base,
            "task_id": edge_reject_id,
            "status": "EDGE_SESSION_UNAVAILABLE",
            "failure_kind": "workspace_or_security",
            "error_code": "edge_offline",
            "message": edge_miss,
            "execution_host": {
                "type": "unexecuted",
                "reason": "edge_session_unavailable",
            },
        }
        return CallToolResult(
            content=[TextContent(type="text", text=_format_result_text(err_res))],
            structured_content=err_res,
        )
    unmappable = _workspace_unmappable_or_none(workspace_dir, edge_exec)
    if unmappable:
        unmappable["task_id"] = edge_reject_id
        return CallToolResult(
            content=[TextContent(type="text", text=_format_result_text(unmappable))],
            structured_content=unmappable,
        )
    edge_caps = (
        edge_executor_capability_ceiling(edge_exec)
        if edge_exec is not None and edge_executor_capability_ceiling is not None
        else None
    )
    preflight = preflight_task_capabilities(
        mode=mode,
        allow_destructive=True if allow_destructive else None,
        allow_exec=True if allow_exec else None,
        allow_net=True if allow_net else None,
        allow_git_read=True if allow_git_read else None,
        verify_command=verify_command,
        output_path=output_path,
        recipe=recipe,
        requires_exec=requires_exec,
        edge_capabilities=edge_caps,
    )
    if not preflight.ok:
        err_res = {
            **_err_base,
            **preflight_result_payload(preflight, task_id=edge_reject_id),
        }
        if execution_host_metadata is not None:
            err_res["execution_host"] = execution_host_metadata(edge_exec, host_kind="cloud")
        return CallToolResult(
            content=[TextContent(type="text", text=_format_result_text(err_res))],
            structured_content=err_res,
        )
    resolved_ws = workspace_dir if edge_exec is not None else resolve_workspace(workspace_dir)
    review_pf = preflight_review_scope(
        recipe=recipe,
        files=files,
        workspace_dir=resolved_ws,
        allow_git_read=bool(allow_git_read),
        allow_exec=bool(allow_exec),
    )
    if not review_pf.ok:
        err_res = {
            **_err_base,
            **review_preflight_payload(review_pf, task_id=edge_reject_id),
        }
        if execution_host_metadata is not None:
            err_res["execution_host"] = execution_host_metadata(edge_exec, host_kind="cloud")
        return CallToolResult(
            content=[TextContent(type="text", text=_format_result_text(err_res))],
            structured_content=err_res,
        )
    if review_pf.warnings:
        logger.warning(
            "review_preflight warning files=%d shards=%d diff_first_hint=%s",
            review_pf.file_count,
            len(review_pf.suggested_shards),
            review_pf.diff_first_hint,
        )
    # Edge workspaces are logical IDs — local checkpoints/offloads still need
    # a real dir, so fall back to the default workspace as local scratch.
    local_scratch = resolve_workspace("") if edge_exec is not None else None
    res = await run_botex_task(
        task=task,
        files=files,
        workspace_dir=local_scratch if local_scratch is not None else workspace_dir,
        model=model,
        profile=profile,
        provider=provider,
        mode=mode,
        max_turns=max_turns or None,
        max_tokens=max_tokens or None,
        max_duration_s=max_duration_s or None,
        budget_limit_usd=budget_limit_usd if budget_limit_usd >= 0 else None,
        allow_destructive=True if allow_destructive else None,
        allow_exec=True if allow_exec else None,
        allow_git_read=True if allow_git_read else None,
        api_key=api_key,
        output_path=output_path,
        allow_net=True if allow_net else None,
        net_allowed_hosts=net_allowed_hosts or None,
        net_allowed_urls=net_allowed_urls or None,
        verify_command=verify_command,
        requires_exec=requires_exec,
        recipe=recipe,
        allow_non_zdr=True if allow_non_zdr else None,
        allow_expensive_model=True if allow_expensive_model else None,
        approval_policy=approval_policy or None,
        tool_executor=edge_exec,
        channel_id=channel_id,
        channel_sender_slug=channel_sender_slug,
    )

    effective_origin = _resolve_call_origin(origin)
    if execution_host_metadata is not None:
        res["execution_host"] = execution_host_metadata(edge_exec, host_kind="cloud")
    res = _masked_result(res)
    res["origin"] = effective_origin
    res = _offload_report(
        res, local_scratch if local_scratch is not None else resolve_workspace(workspace_dir)
    )
    return CallToolResult(
        content=[TextContent(type="text", text=_format_result_text(res))],
        structured_content=res,
    )


@mcp.tool()
async def get_outline(
    path: str,
    workspace_dir: Annotated[str, Field(description="Workspace root (empty = default).")] = "",
) -> dict[str, Any]:
    """Return file skeleton (classes, functions, line numbers) without reading the full file."""
    return _get_file_outline(path, resolve_workspace(workspace_dir))


_ALLOWED_CALLER_MEMORY_STATUS: dict[str, str] = {
    "active": "active",
    "candidate": "candidate",
}


@mcp.tool()
async def save_memory(
    title: str,
    content: str,
    workspace_dir: Annotated[
        str, Field(description="Workspace root (empty = default; use '' for global swarm on VPS).")
    ] = "",
    kind: Annotated[
        str, Field(description="context|decision|handoff|lesson|belief|heuristic.")
    ] = "context",
    tags: Optional[list[str]] = None,
    memory_id: str = "",
    scope: Annotated[str, Field(description="local|global.")] = "local",
    confidence: Annotated[float, Field(description="Score in [0.0, 1.0].")] = 1.0,
    project: Annotated[
        Optional[str], Field(description="Project slug (e.g. 'swarm', 'botex').")
    ] = None,
    expires: Annotated[
        str, Field(description="Optional ISO-8601 expiry date (YYYY-MM-DD) for temporary notes.")
    ] = "",
    origin: Annotated[
        str,
        Field(description="'<agent>@<host>'; reserved claims (human/curator/operator) rejected."),
    ] = "",
    status: Annotated[
        str,
        Field(description="Lifecycle status: 'active' (default) or 'candidate' (quarantined)."),
    ] = "active",
) -> dict[str, Any]:
    """Save a persistent note into the Memory Vault (secret-masked); never log penal violations here."""
    effective_origin = _resolve_call_origin(origin)
    effective_status = _ALLOWED_CALLER_MEMORY_STATUS.get(
        str(status or "active").strip().lower(), "active"
    )
    ws = (
        "."
        if str(scope).strip().lower() == "global" and is_cross_host_windows_path(workspace_dir)
        else resolve_workspace(workspace_dir)
    )
    if memory_id and await asyncio.to_thread(_is_protected_constitution_note, ws, memory_id):
        return {
            "ok": False,
            "error": "SWARM_CONSTITUTION_PROTECTED: operator-only memory note.",
        }
    res = _save_memory(
        workspace_dir=ws,
        title=title,
        content=content,
        kind=kind,
        tags=filter_reserved_tags(tags),
        memory_id=memory_id or None,
        origin=effective_origin,
        scope=scope,
        confidence=confidence,
        project=project,
        expires=(expires.strip() or None),
        status=effective_status,
    )
    norm_proj = str(res.get("project") or project or "").strip() if isinstance(res, dict) else ""
    if (
        isinstance(res, dict)
        and res.get("ok")
        and norm_proj
        and norm_proj != "_unassigned"
        and str(res.get("status") or "active").strip().lower() == "active"
    ):
        await asyncio.to_thread(_record_turn_for_projects, norm_proj)
    return res


@mcp.tool()
async def search_memory(
    workspace_dir: Annotated[str, Field(description="Workspace root (empty = default).")] = "",
    query: str = "",
    tag: str = "",
    kind: Annotated[
        str, Field(description="context|decision|handoff|lesson|belief|heuristic.")
    ] = "",
    scope: Annotated[str, Field(description="local|global|all.")] = "local",
    since: Annotated[str, Field(description="ISO-8601 lower bound.")] = "",
    until: Annotated[str, Field(description="ISO-8601 upper bound.")] = "",
    min_confidence: Optional[float] = None,
    project: str = "",
    status: Annotated[
        str, Field(description="active|candidate|superseded|deprecated|all.")
    ] = "active",
    exclude_receipts: bool = True,
) -> dict[str, Any]:
    """Search Memory Vault metadata (excludes task-receipts by default unless tag=task-receipt|auto-handoff; prefer `recall_memory` first)."""
    eff_exclude = (
        False
        if str(tag or "").strip().lower() in ("task-receipt", "auto-handoff")
        else exclude_receipts
    )
    res = _search_memory(
        workspace_dir=resolve_workspace(workspace_dir),
        query=query,
        tag=tag or None,
        kind=kind or None,
        scope=scope,
        since=since or None,
        until=until or None,
        min_confidence=min_confidence,
        project=project or None,
        status=status if str(status or "").strip() else "active",
        caller_workspace=workspace_dir,
        exclude_receipts=eff_exclude,
    )
    if isinstance(res, dict) and isinstance(res.get("memories"), list):
        res = dict(res)
        res["memories"] = [{k: v for k, v in m.items() if k != "content"} for m in res["memories"]]
    return res


@mcp.tool()
async def reflect_memory(
    query: str,
    workspace_dir: Annotated[str, Field(description="Workspace root (empty = default).")] = "",
    topic: Optional[str] = None,
    min_confidence: float = 0.5,
    scope: Annotated[str, Field(description="local|global|all.")] = "all",
    project: str = "",
) -> dict[str, Any]:
    """Deterministically group and rank vault entries by kind, confidence, and recency (no LLM)."""
    return _reflect_memory(
        workspace_dir=resolve_workspace(workspace_dir),
        query=query,
        topic=topic,
        min_confidence=min_confidence,
        scope=scope,
        project=project or None,
        caller_workspace=workspace_dir,
    )


@mcp.tool()
async def recall_memory(
    query: str,
    workspace_dir: Annotated[str, Field(description="Workspace root (empty = default).")] = "",
    topic: Optional[str] = None,
    scope: Annotated[str, Field(description="local|global|all.")] = "all",
    project: str = "",
) -> dict[str, Any]:
    """Default first call for memory lookup: returns 1-hop graph synthesis with sources (`read_memory` for raw notes)."""
    return await _recall_memory_impl(
        workspace_dir=resolve_workspace(workspace_dir),
        query=query,
        topic=topic,
        scope=scope,
        project=project or None,
        caller_workspace=workspace_dir,
    )


_RECALL_GATE_LOCK = asyncio.Lock()
_RECALL_GATE = {"tokens": 0.0, "ts": 0.0, "initialized": False}
_RECALL_GATE_MAX_WAIT_S = 10.0


async def _recall_rate_gate() -> Optional[dict[str, Any]]:
    """Token-bucket gate enforcing ``rate_limits.recall_rpm`` (arena v2.1.0 F3).

    Concurrent swarm recalls queue instead of cascading into upstream 429s;
    beyond a 10s wait the caller gets a RECALL_RATE_LIMITED envelope.
    ``recall_rpm <= 0`` or missing -> gate disabled.
    """
    raw = (load_config().get("rate_limits", {}) or {}).get("recall_rpm", 0)
    try:
        rpm = float(raw)
    except (TypeError, ValueError):
        rpm = 0.0
    if rpm <= 0:
        return None
    rate = rpm / 60.0
    capacity = max(1.0, rpm)
    deadline = time.monotonic() + _RECALL_GATE_MAX_WAIT_S
    while True:
        async with _RECALL_GATE_LOCK:
            now = time.monotonic()
            if not _RECALL_GATE["initialized"]:
                _RECALL_GATE["tokens"] = capacity
                _RECALL_GATE["ts"] = now
                _RECALL_GATE["initialized"] = True
            _RECALL_GATE["tokens"] = min(
                capacity, _RECALL_GATE["tokens"] + (now - _RECALL_GATE["ts"]) * rate
            )
            _RECALL_GATE["ts"] = now
            if _RECALL_GATE["tokens"] >= 1.0:
                _RECALL_GATE["tokens"] -= 1.0
                return None
            wait = min((1.0 - _RECALL_GATE["tokens"]) / rate, _RECALL_GATE_MAX_WAIT_S)
        # Sleep OUTSIDE the lock — a queued caller must not head-of-line
        # block callers the bucket could admit right now (cross-review).
        await asyncio.sleep(wait)
        if time.monotonic() >= deadline:
            break
    return {
        "ok": False,
        "error": "RECALL_RATE_LIMITED",
        "detail": f"recall_rpm={int(rpm)} exceeded; retry shortly",
        "retry_after_s": round(60.0 / rpm, 3),
    }


def _briefing_recall_config() -> dict[str, Any]:
    try:
        mem = load_config().get("memory") or {}
        recall = mem.get("recall") or {}
        bcfg = recall.get("briefing")
        return dict(bcfg) if isinstance(bcfg, dict) else {}
    except Exception:
        return {}


def _cloud_tiers_exhausted(tier_attempts: list[dict[str, Any]]) -> bool:
    """Every cloud tier attempted and failed — the defer-path signal (plan 055)."""
    try:
        from botex.ops.curator.recall_curator import _cloud_tiers_exhausted as _impl
    except Exception:
        return False
    return _impl(tier_attempts)


def _try_briefing_first_line(
    workspace_dir: str,
    query: str,
    nodes: list[dict[str, Any]],
    project: Optional[str] = None,
    max_age_h: float = 72.0,
) -> Optional[dict[str, Any]]:
    """Zero-LLM first-line recall answer from a fresh pre-compiled briefing, or None.

    Thin wrapper over ``recall_briefing.build_briefing_answer`` (shared with
    the worker bridge); weak coverage returns None so the caller falls through
    to the LLM cascade.
    """
    try:
        from botex.ops.curator.recall_briefing import build_briefing_answer, parse_max_age_h
    except Exception:
        return None
    try:
        return build_briefing_answer(
            workspace_dir, query, nodes, project=project, max_age_h=parse_max_age_h(max_age_h)
        )
    except Exception:
        return None


async def _recall_memory_impl(
    workspace_dir: str,
    query: str,
    topic: Optional[str] = None,
    scope: str = "all",
    project: Optional[str] = None,
    caller_workspace: str = "",
) -> dict[str, Any]:
    limited = await _recall_rate_gate()
    if limited is not None:
        return limited
    _recall_t0 = time.monotonic()
    try:
        ctx = _gather_recall_context(
            workspace_dir=workspace_dir,
            query=query,
            topic=topic,
            scope=scope,
            project=project,
            caller_workspace=caller_workspace,
        )
    except WorkspaceOutOfBounds:
        # Rejected path is request-tainted: static log text only (CodeQL).
        import logging

        logging.getLogger(__name__).warning(
            "workspace containment: rejected out-of-allowlist workspace_dir"
        )
        return {
            "ok": False,
            "error": "WORKSPACE_OUT_OF_BOUNDS",
            "detail": "workspace_dir is outside cloud.allowed_workspaces",
        }
    if not ctx.get("ok"):
        return ctx
    nodes = ctx.get("nodes") or []
    result: Optional[dict[str, Any]] = None
    tier_attempts: list[dict[str, Any]] = []
    briefing_served = False
    bcfg = _briefing_recall_config()
    if nodes and bcfg.get("enabled", True) and bcfg.get("serve", True):
        result = await asyncio.to_thread(
            _try_briefing_first_line,
            workspace_dir,
            query,
            nodes,
            project,
            bcfg.get("max_age_h", 72),
        )
        briefing_served = result is not None
    if nodes and result is None:
        try:
            from botex.ops.curator import synthesize_recall

            result = await synthesize_recall(query, nodes)
        except Exception as exc:  # cascade unavailable -> deterministic
            import logging

            logging.getLogger(__name__).info(
                "recall_memory LLM cascade unavailable: %s", type(exc).__name__
            )
            result = None
        if isinstance(result, dict):
            raw_attempts = result.get("tier_attempts")
            if isinstance(raw_attempts, list):
                tier_attempts = raw_attempts
            if not result.get("answer"):
                result = None  # cascade reported failure -> deterministic
        else:
            result = None
    defer = False
    if result is not None:
        recall_status = "BRIEFING_SERVED" if briefing_served else "SYNTHESIZED"
    elif nodes:
        defer = _cloud_tiers_exhausted(tier_attempts)
        recall_status = "QUOTA_EXHAUSTED_DEFER" if defer else "FALLBACK_MODELS_FAILED"
    else:
        recall_status = "ZERO_NODES_FOUND"
    if not result:
        result = _deterministic_recall(query, nodes)
        if defer:
            from botex.ops.curator.recall_curator import RECALL_QUOTA_DEFER_HINT

            result["answer"] = str(result.get("answer") or "") + RECALL_QUOTA_DEFER_HINT
    logger.info(
        "recall outcome status=%s coverage=%s tier=%s latency_ms=%d path=mcp",
        recall_status,
        "briefing" if briefing_served else "miss",
        str(result.get("tier_used") or "-"),
        int((time.monotonic() - _recall_t0) * 1000),
    )
    return _attach_swarm_visibility_piggyback(
        {
            "ok": True,
            **result,
            "recall_status": recall_status,
            "tier_attempts": tier_attempts,
            "workspace_searched": workspace_dir,
            "context_nodes": len(nodes),
            "truncated": bool(ctx.get("truncated")),
        },
        namespace=str(project or ""),
    )


@mcp.tool()
async def read_memory(
    memory_id: str,
    workspace_dir: str = "",
    scope: Annotated[str, Field(description="local|global|all.")] = "local",
) -> dict[str, Any]:
    """Read full raw content and metadata of a Memory Vault entry by ID."""
    payload = _read_memory(
        workspace_dir=resolve_workspace(workspace_dir),
        memory_id=memory_id,
        scope=scope,
        caller_workspace=workspace_dir,
    )
    return _attach_swarm_visibility_piggyback(
        payload,
        namespace=str((payload.get("metadata") or {}).get("project") or "")
        if isinstance(payload, dict)
        else "",
    )


@mcp.tool()
async def delete_memory(
    memory_id: str,
    workspace_dir: str = "",
    scope: Annotated[str, Field(description="local|global|all.")] = "local",
) -> dict[str, Any]:
    """Delete a Memory Vault entry by ID and clean its graph links."""
    ws = resolve_workspace(workspace_dir)
    if await asyncio.to_thread(_is_protected_constitution_note, ws, memory_id):
        return {
            "ok": False,
            "error": "SWARM_CONSTITUTION_PROTECTED: operator-only memory note.",
        }
    return _delete_memory(
        workspace_dir=ws,
        memory_id=memory_id,
        scope=scope,
    )


@mcp.tool()
async def read_scratchpad(
    memory_id: str,
    workspace_dir: str = "",
) -> dict[str, Any]:
    """Read full offloaded execution or terminal log from `.botex/scratchpad/<memory_id>.log`."""
    return _read_scratchpad(
        memory_id=memory_id,
        cwd=resolve_workspace(workspace_dir),
    )


@mcp.tool()
async def get_backlinks(
    memory_id: str,
    workspace_dir: str = "",
    scope: Annotated[str, Field(description="local|global|all.")] = "local",
) -> dict[str, Any]:
    """Find all Memory Vault entries linking to `memory_id` via `[[wikilinks]]`."""
    return _get_backlinks(
        workspace_dir=resolve_workspace(workspace_dir),
        memory_id=memory_id,
        scope=scope,
        caller_workspace=workspace_dir,
    )


@mcp.tool()
async def patch_memory_section(
    memory_id: str,
    section: str = "Compiled Truth",
    new_content: str = "",
    workspace_dir: str = "",
    scope: Annotated[str, Field(description="local|global.")] = "local",
    append: bool = False,
    origin: str = "",
) -> dict[str, Any]:
    """Update or append a Markdown section in a memory note without altering frontmatter or other sections."""
    effective_origin = _resolve_call_origin(origin)
    ws = resolve_workspace(workspace_dir)
    if await asyncio.to_thread(_is_protected_constitution_note, ws, memory_id):
        return {
            "ok": False,
            "error": "SWARM_CONSTITUTION_PROTECTED: operator-only memory note.",
        }
    res = _patch_memory_section(
        workspace_dir=ws,
        memory_id=memory_id,
        section=section,
        new_content=new_content,
        scope=scope,
        append=append,
    )
    res["origin"] = effective_origin
    if res.get("ok"):
        try:
            note = await asyncio.to_thread(
                _read_memory, workspace_dir=ws, memory_id=memory_id, scope=scope
            )
            meta = note.get("metadata") if isinstance(note, dict) and note.get("ok") else None
            if (
                isinstance(meta, dict)
                and meta.get("project")
                and str(meta.get("status") or "active").strip().lower() == "active"
            ):
                await asyncio.to_thread(_record_turn_for_projects, meta.get("project"))
        except Exception:
            pass
    return res


@mcp.tool()
async def find_graph_health(
    workspace_dir: str = "",
    scope: Annotated[str, Field(description="local|global|all.")] = "local",
) -> dict[str, Any]:
    """Audit Memory Vault graph integrity (broken links, orphan notes, cycles)."""
    return await asyncio.to_thread(
        _find_graph_health,
        workspace_dir=resolve_workspace(workspace_dir),
        scope=scope,
    )


@mcp.tool()
async def init_obsidian_vault(
    workspace_dir: str = "",
    scope: Annotated[str, Field(description="local|global.")] = "local",
    override_existing: bool = False,
    export_index: bool = True,
) -> dict[str, Any]:
    """Initialize or sync Obsidian vault config and optional `_GRAPH_INDEX.md`."""
    ws = resolve_workspace(workspace_dir)
    res = _init_obsidian_vault(workspace_dir=ws, scope=scope, override_existing=override_existing)
    if export_index and res.get("ok"):
        _export_graph_index_markdown(workspace_dir=ws, scope=scope)
    return res


# ---------------------------------------------------------------------------
# Tethered Bots (ADR-SWARM-02 Phase 1) — static Cloud Soul surface
# ---------------------------------------------------------------------------


@mcp.tool()
async def swarm_list_bots(
    namespace: Annotated[str, Field(description="Optional namespace filter (empty = all).")] = "",
) -> dict[str, Any]:
    """List registered Tethered Bots, active host leases, and brief metadata."""
    ns = str(namespace or "").strip()
    try:
        bots = await asyncio.to_thread(_list_bots, namespace=ns) or []
    except Exception:
        bots = []
    leases_by_bot: dict[str, list] = {}
    try:
        for lease in await asyncio.to_thread(_get_active_leases):
            bslug = str(lease.get("bot_slug") or "")
            if bslug:
                leases_by_bot.setdefault(bslug, []).append(lease)
    except Exception:
        pass
    merged: dict[str, dict[str, Any]] = {}
    for b in bots:
        slug = str(b.get("slug") or "")
        if not slug:
            continue
        brief = await asyncio.to_thread(_cloud_bot_brief, slug) or {}
        merged[slug] = {
            **b,
            "active_leases": list(leases_by_bot.get(slug) or []),
            "etag": str(brief.get("etag") or ""),
            "fencing_epoch": int(brief.get("fencing_epoch") or 0),
            "brief_updated_at": str(brief.get("updated_at") or ""),
            "source": "cloud",
        }
    for lb in await asyncio.to_thread(_local_bot_briefs, ns):
        slug = str(lb.get("slug") or "")
        if not slug or slug in merged:
            continue
        merged[slug] = {
            "slug": slug,
            "namespace": str(lb.get("namespace") or ""),
            "role_desc": str(lb.get("role_desc") or ""),
            "status": "active",
            "active_leases": list(leases_by_bot.get(slug) or []),
            "etag": str(lb.get("etag") or ""),
            "fencing_epoch": int(lb.get("fencing_epoch") or 0),
            "brief_updated_at": str(lb.get("updated_at") or ""),
            "source": "local_cache",
        }
    bots_out = sorted(merged.values(), key=lambda b: str(b.get("slug") or ""))
    return {"ok": True, "bots": bots_out, "count": len(bots_out)}


@mcp.tool()
async def bot_consult(
    bot_id: Annotated[str, Field(description="Registered bot slug.")],
    query: str,
) -> dict[str, Any]:
    """Single-hop (ttl_hops=1) consult of a Tethered Bot: returns its brief and active-only vault recall."""
    slug = sanitize_identifier(str(bot_id or ""))
    if not slug:
        return {"ok": False, "error": "INVALID_SLUG"}
    try:
        bot = await asyncio.to_thread(_get_bot, slug)
    except Exception:
        bot = None
    local_brief = None
    if bot is None:
        local_brief = await asyncio.to_thread(_local_brief_for_slug, slug)
        if local_brief is None:
            return {"ok": False, "error": "BOT_NOT_FOUND"}
    elif str(bot.get("status") or "active").strip().lower() != "active":
        return {
            "ok": False,
            "error": "BOT_INACTIVE",
            "status": str(bot.get("status") or ""),
        }
    ns = str((bot or local_brief or {}).get("namespace") or "")
    instructions = ""
    ipath = str((bot or {}).get("instructions_path") or "").strip()
    if ipath:
        instructions = await asyncio.to_thread(_read_instructions_excerpt, ipath)
    brief = await asyncio.to_thread(_cloud_bot_brief, slug) or local_brief or {}
    active_brief = {
        "slug": slug,
        "namespace": str(brief.get("namespace") or ns),
        "etag": str(brief.get("etag") or ""),
        "fencing_epoch": int(brief.get("fencing_epoch") or 0),
        "content": str(brief.get("content") or ""),
    }
    nodes: list[dict[str, Any]] = []
    try:
        ctx = await asyncio.to_thread(
            _gather_recall_context,
            workspace_dir=resolve_workspace(""),
            query=str(query or ""),
            scope="all",
            project=ns or None,
        )
        if ctx.get("ok"):
            nodes = ctx.get("nodes") or []
    except WorkspaceOutOfBounds:
        nodes = []
    except Exception:
        nodes = []
    # Hard invariant: only active notes reach the consult — candidate,
    # conflict_pending, deprecated and superseded entries never do.
    active_nodes = [
        n for n in nodes if str(n.get("status") or "active").strip().lower() == "active"
    ]
    result: Optional[dict[str, Any]] = None
    bcfg = _briefing_recall_config()
    if active_nodes and bcfg.get("enabled", True) and bcfg.get("serve", True):
        result = await asyncio.to_thread(
            _try_briefing_first_line,
            resolve_workspace(""),
            str(query or ""),
            active_nodes,
            ns or None,
            bcfg.get("max_age_h", 72),
        )
    if active_nodes and result is None:
        try:
            from botex.ops.curator import synthesize_recall

            result = await synthesize_recall(str(query or ""), active_nodes)
        except Exception:
            result = None
        if not isinstance(result, dict) or not result.get("answer"):
            result = None
    if not result:
        result = _deterministic_recall(str(query or ""), active_nodes)
    return {
        "ok": True,
        "bot_id": slug,
        "namespace": ns,
        "ttl_hops": 1,
        "instructions": instructions,
        "active_brief": active_brief,
        **result,
        "context_nodes": len(active_nodes),
    }


@mcp.tool()
async def ops_log_digest(
    window_minutes: Annotated[
        int, Field(description="Lookback window in minutes (1-720, default 30).")
    ] = 30,
    service: Annotated[
        str,
        Field(description="Allowlisted systemd unit: 'botex-cloud' (default) or 'bielik'."),
    ] = "botex-cloud",
    min_status: Annotated[
        int,
        Field(
            description="Minimum HTTP status code to include in http_routes (100-599, default 400)."
        ),
    ] = 400,
    path_prefix: Annotated[
        str,
        Field(
            description="Optional URL path prefix filter for http_routes (e.g. '/api/approvals' or '/gate')."
        ),
    ] = "",
    contains: Annotated[
        str,
        Field(
            description="Optional case-insensitive substring filter returning masked sample lines."
        ),
    ] = "",
    max_samples: Annotated[
        int,
        Field(
            description="Maximum deduplicated masked sample lines per bucket (1-20, default 10)."
        ),
    ] = 10,
) -> dict[str, Any]:
    """Read-only, secret-masked live systemd journal digest (HTTP 4xx/5xx routes, gate auth counters, and tracebacks) without SSH."""
    from botex.ops.ops_sentinel import collect_ops_log_digest

    try:
        res = await asyncio.to_thread(
            collect_ops_log_digest,
            service=str(service or "botex-cloud"),
            window_minutes=window_minutes,
            min_status=min_status,
            path_prefix=str(path_prefix or ""),
            contains=str(contains or ""),
            max_samples=max_samples,
        )
    except Exception as exc:
        return {"ok": False, "error": coerce_text(mask_secrets(str(exc)))}
    return mask_secrets_recursive(res)


@mcp.tool()
async def request_workspace_unfreeze(
    freeze_id: Annotated[str, Field(description="Workspace freeze identifier.")],
    justification: Annotated[
        str, Field(description="Operator-auditable justification, 8-500 characters.")
    ],
) -> dict[str, Any]:
    """Ask the tool-less ops-sentinel to cryptographically verify and clear a frozen Edge workspace."""
    clean_id = sanitize_identifier(str(freeze_id or ""))
    if not clean_id:
        return {"ok": False, "status": "INVALID_REQUEST"}
    try:
        from botex.ops.ops_sentinel import verify_and_unfreeze_via_sentinel
        from botex.server import server_cloud as cloud_gateway
    except Exception as exc:
        return {
            "ok": False,
            "status": "EDGE_PROBE_UNAVAILABLE",
            "error": coerce_text(mask_secrets(str(exc))),
        }
    try:
        res = await verify_and_unfreeze_via_sentinel(
            clean_id,
            requester_origin=sanitize_origin_claim(get_mcp_client_origin("botex")) or "mcp_client",
            justification=str(justification or ""),
            edge_probe_fn=cloud_gateway._edge_stat_probe_for_freeze,
        )
    except Exception as exc:
        return {"ok": False, "status": "ERROR", "error": coerce_text(mask_secrets(str(exc)))}
    return mask_secrets_recursive(res)


@mcp.tool()
async def bot_report_activity(
    bot_id: str,
    scope_path: Annotated[str, Field(description="Lease scope (workspace path or identifier).")],
    summary: str,
    fencing_token: Annotated[
        int, Field(description="Monotonic fencing token; higher wins on a live lease.")
    ] = 0,
) -> dict[str, Any]:
    """Acquire or refresh a fenced activity lease on `scope_path` for `bot_id` (returns `stale_epoch` if out-fenced)."""
    host_id = get_mcp_client_origin("botex")
    try:
        res = await asyncio.to_thread(
            _upsert_host_lease,
            bot_slug=str(bot_id or ""),
            host_id=host_id,
            scope_path=str(scope_path or ""),
            summary=mask_secrets(str(summary or "")),
            fencing_token=fencing_token,
        )
    except Exception as exc:
        return {"ok": False, "error": coerce_text(mask_secrets(str(exc)))}
    if not res.get("ok"):
        return res
    # Best-effort fast-cache refresh — never fatal to the lease write.
    try:
        from botex.edge.runner import write_local_bot_brief

        clean_slug = sanitize_identifier(str(bot_id or ""))
        bot = await asyncio.to_thread(_get_bot, clean_slug) if clean_slug else None
        brief = await asyncio.to_thread(_cloud_bot_brief, clean_slug) if clean_slug else None
        if bot and brief:
            await asyncio.to_thread(
                write_local_bot_brief,
                str(bot.get("slug") or clean_slug),
                namespace=str(bot.get("namespace") or ""),
                role_desc=str(bot.get("role_desc") or ""),
                etag=str(brief.get("etag") or ""),
                fencing_epoch=int(brief.get("fencing_epoch") or 0),
                content=str(brief.get("content") or ""),
                updated_at=str(brief.get("updated_at") or ""),
            )
    except Exception:
        pass
    try:
        clean_slug = sanitize_identifier(str(bot_id or ""))
        await asyncio.to_thread(_record_bot_domain_turn, clean_slug or str(bot_id or ""))
    except Exception:
        pass
    return res


@mcp.tool()
async def swarm_channel_list(
    participant: Annotated[str, Field(description="Participant filter.")] = "",
    status: Annotated[str, Field(description="open|closed.")] = "",
    topic: Annotated[str, Field(description="Topic filter.")] = "",
    limit: Annotated[int, Field(description="Max 1-100.")] = 100,
) -> dict[str, Any]:
    """List Swarm Channels; filter by participant/status/topic."""
    try:
        clamped = max(1, min(int(100 if limit is None else limit), 100))
        rows = await asyncio.to_thread(
            _list_channels,
            participant=participant or None,
            status=status or None,
            topic=topic or None,
            limit=clamped,
        )
    except Exception as exc:
        return {"ok": False, "error": coerce_text(mask_secrets(str(exc)))}
    return mask_secrets_recursive({"ok": True, "channels": rows, "count": len(rows)})


@mcp.tool()
async def swarm_channel_create(
    channel_id: Annotated[str, Field(description="Unique id (max 128).")],
    name: Annotated[str, Field(description="Name (max 128).")],
    topic: Annotated[str, Field(description="Topic (max 512).")] = "",
    participants: Annotated[list[str], Field(description="Participant slugs.")] = [],  # noqa: B006  # FastMCP JSON schema default
    acl_mode: Annotated[str, Field(description="participants|open.")] = "participants",
    created_by: Annotated[str, Field(description="Origin claim.")] = "",
) -> dict[str, Any]:
    """Create a Swarm Channel; duplicate returns CHANNEL_EXISTS."""
    try:
        res = await asyncio.to_thread(
            _create_channel,
            channel_id,
            name,
            topic=topic,
            participants=participants,
            acl_mode=acl_mode,
            created_by=created_by,
        )
    except Exception as exc:
        return {"ok": False, "error": coerce_text(mask_secrets(str(exc)))}
    if isinstance(res, dict) and res.get("error") == "CHANNEL_EXISTS":
        return {
            "ok": False,
            "error": "CHANNEL_EXISTS",
            "channel_id": res.get("channel_id") or str(channel_id or ""),
            "message": "Channel already exists; use swarm_channel_list to find it.",
        }
    return mask_secrets_recursive(res)


@mcp.tool()
async def swarm_channel_messages(
    channel_id: Annotated[str, Field(description="Channel id.")],
    limit: Annotated[int, Field(description="Max (1-500).")] = 50,
    before: Annotated[str, Field(description="Older cursor.")] = "",
    after: Annotated[str, Field(description="Newer cursor.")] = "",
) -> dict[str, Any]:
    """List channel messages; created_at cursors for paging."""
    try:
        chan = await asyncio.to_thread(_get_channel, channel_id)
    except Exception as exc:
        return {"ok": False, "error": coerce_text(mask_secrets(str(exc)))}
    if chan is None:
        return {"ok": False, "error": "CHANNEL_NOT_FOUND", "channel_id": str(channel_id or "")}
    try:
        clamped = max(1, min(int(50 if limit is None else limit), 500))
        rows = await asyncio.to_thread(
            _list_channel_messages,
            channel_id,
            limit=clamped,
            before=before or None,
            after=after or None,
        )
    except Exception as exc:
        return {"ok": False, "error": coerce_text(mask_secrets(str(exc)))}
    return mask_secrets_recursive(
        {
            "ok": True,
            "channel_id": chan.get("channel_id") or str(channel_id or ""),
            "messages": rows,
            "count": len(rows),
        }
    )


@mcp.tool()
async def swarm_channel_post(
    channel_id: Annotated[str, Field(description="Channel id.")],
    sender_slug: Annotated[str, Field(description="Sender slug (ACL).")],
    content: Annotated[str, Field(description="Body (max 8000).")],
    sender_origin: Annotated[str, Field(description="Origin claim.")] = "",
    untrusted: Annotated[bool, Field(description="Untrusted tag (default).")] = True,
    metadata: Annotated[dict[str, Any], Field(description="Metadata (max 4000).")] = {},  # noqa: B006  # FastMCP JSON schema default
) -> dict[str, Any]:
    """Post a Swarm Channel message; secret-masked, untrusted."""
    try:
        res = await asyncio.to_thread(
            _post_channel_message,
            channel_id,
            sender_slug,
            content,
            sender_origin=sender_origin,
            untrusted=bool(untrusted),
            metadata=metadata or None,
        )
    except Exception as exc:
        return {"ok": False, "error": coerce_text(mask_secrets(str(exc)))}
    if not isinstance(res, dict) or res.get("ok") is not True:
        err = res if isinstance(res, dict) else {}
        return mask_secrets_recursive(
            {
                "ok": False,
                "error": str(err.get("error") or "POST_FAILED"),
                "channel_id": str(err.get("channel_id") or channel_id or ""),
            }
        )
    return mask_secrets_recursive({"ok": True, "message": res})


@mcp.tool()
async def swarm_channel_finalize(
    channel_id: Annotated[str, Field(description="Channel id.")],
) -> dict[str, Any]:
    """Synthesize a channel into the vault and close it."""
    try:
        res = await asyncio.to_thread(_synthesize_channel, channel_id)
    except Exception as exc:
        return {"ok": False, "error": coerce_text(mask_secrets(str(exc)))}
    if not isinstance(res, dict) or res.get("ok") is not True:
        err = res if isinstance(res, dict) else {}
        return mask_secrets_recursive(
            {
                "ok": False,
                "error": str(err.get("error") or "FINALIZE_FAILED"),
                "channel_id": str(err.get("channel_id") or channel_id or ""),
            }
        )
    if "fallback_used" not in res and "fallback" in res:
        res = {**res, "fallback_used": bool(res["fallback"])}
    return mask_secrets_recursive(res)


_ARENA_MCP_ACTIONS = {"start": "start", "status": "status", "cancel": "cancel", "extend": "extend"}


def _arena_num(value: Any) -> Any:
    """bool/non-finite/non-numeric input -> None so swarm_store defaults apply."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value


def _arena_cloud_fanout(channel_id: str, session: dict[str, Any], *, tick: bool) -> None:
    """Best-effort Cloud arena wake + WS fan-out; silent no-op outside the Cloud process."""
    try:
        from botex.server import server_cloud as cloud_gateway
    except Exception:
        return
    try:
        if tick:
            cloud_gateway._spawn_arena_tick(channel_id)
        cloud_gateway._broadcast_arena_update(session)
    except Exception:
        pass


@mcp.tool()
async def swarm_arena(
    action: Annotated[str, Field(description="start|status|cancel|extend.")],
    channel_id: Annotated[str, Field(description="Channel id.")],
    objective: Annotated[str, Field(description="Immutable objective (start).")] = "",
    participants: Annotated[list[str], Field(description="Slugs.")] = [],  # noqa: B006  # FastMCP JSON schema default
    max_rounds: Annotated[int, Field(description="Round cap (<=5).")] = 3,
    max_turns_per_agent: Annotated[int, Field(description="Turns per agent cap.")] = 3,
    cooldown_s: Annotated[float, Field(description="Turn cooldown 2..60s.")] = 20.0,
    wake_mode: Annotated[str, Field(description="round_robin|mention.")] = "round_robin",
    budget_usd: Annotated[float, Field(description="USD cap; 0.0 = free-only.")] = 0.0,
    delta_rounds: Annotated[int, Field(description="Extra rounds (extend).")] = 1,
    provider: Annotated[str, Field(description="Default provider (start).")] = "",
    model: Annotated[str, Field(description="Default model (start).")] = "",
    allow_non_zdr: Annotated[bool, Field(description="Relax ZDR gate.")] = False,
    routing: Annotated[dict[str, Any], Field(description="Per-slug routing.")] = {},  # noqa: B006  # FastMCP JSON schema default
) -> dict[str, Any]:
    """Manage a server-side autonomous Channel Arena session (start/status/cancel/extend)."""
    clean_action = _ARENA_MCP_ACTIONS.get(str(action or "").strip().lower())
    if clean_action is None:
        return {"ok": False, "error": "INVALID_ACTION"}
    clean_chan = str(channel_id or "")
    # budget_usd=0.0 default is deliberate: never silently default to paid spend.
    # Non-finite input (nan/inf) fails closed to free-only: nan comparisons never
    # trip budget enforcement downstream, and inf would uncap paid spend.
    clean_budget = (
        0.0
        if isinstance(budget_usd, bool)
        or not isinstance(budget_usd, (int, float))
        or not math.isfinite(budget_usd)
        else float(budget_usd)
    )
    try:
        if clean_action == "start":
            from botex.server.arena_routing import build_routing_input, validate_arena_routing

            routing_dict, routing_err = build_routing_input(
                routing=routing if isinstance(routing, dict) else {},
                provider=str(provider or ""),
                model=str(model or ""),
                allow_non_zdr=allow_non_zdr is True,
            )
            if routing_err is not None or routing_dict is None:
                return {"ok": False, "error": routing_err or "ARENA_ROUTING_CONFLICT"}
            clean_parts = [str(p) for p in participants] if isinstance(participants, list) else []
            verdict = await asyncio.to_thread(
                validate_arena_routing,
                routing_dict,
                clean_parts,
                budget_usd=clean_budget,
                arena_cfg=load_config().get("arena") or {},
            )
            if not verdict.get("ok"):
                return mask_secrets_recursive(
                    {
                        "ok": False,
                        "error": str(verdict.get("error") or "ARENA_NO_PROVIDER"),
                        "error_class": str(verdict.get("error_class") or ""),
                        "channel_id": clean_chan,
                    }
                )
            res = await asyncio.to_thread(
                _create_arena_session,
                clean_chan,
                str(objective or ""),
                participants=clean_parts,
                max_rounds=_arena_num(max_rounds),
                max_turns_per_agent=_arena_num(max_turns_per_agent),
                cooldown_s=_arena_num(cooldown_s),
                wake_mode=str(wake_mode or ""),
                budget_usd=clean_budget,
                created_by=sanitize_origin_claim(get_mcp_client_origin("botex")) or "mcp_client",
                routing_json=json.dumps(routing_dict, ensure_ascii=False),
            )
            if not isinstance(res, dict) or res.get("ok") is not True:
                err = dict(res) if isinstance(res, dict) else {}
                err["ok"] = False
                err.setdefault("error", "ARENA_START_FAILED")
                err.setdefault("channel_id", clean_chan)
                return mask_secrets_recursive(err)
            _arena_cloud_fanout(str(res.get("channel_id") or clean_chan), res, tick=True)
            return mask_secrets_recursive(res)

        session = await asyncio.to_thread(_get_latest_arena_for_channel, clean_chan)
        if session is None:
            return {"ok": False, "error": "ARENA_NOT_FOUND", "channel_id": clean_chan}
        arena_id = str(session.get("arena_id") or "")

        if clean_action == "status":
            turns = await asyncio.to_thread(_list_arena_turns, arena_id)
            return mask_secrets_recursive(
                {
                    "ok": True,
                    "channel_id": str(session.get("channel_id") or clean_chan),
                    "arena": session,
                    "turns": turns,
                    "count": len(turns),
                }
            )

        if clean_action == "cancel":
            if str(session.get("status") or "") != "running":
                return mask_secrets_recursive(
                    {
                        "ok": False,
                        "error": "ARENA_NOT_RUNNING",
                        "arena_id": arena_id,
                        "status": str(session.get("status") or ""),
                    }
                )
            updated = await asyncio.to_thread(
                _update_arena_session,
                arena_id,
                status="cancelled",
                stop_reason="operator_cancelled",
            )
            arena = updated if isinstance(updated, dict) else session
            _arena_cloud_fanout(str(session.get("channel_id") or clean_chan), arena, tick=False)
            return mask_secrets_recursive({"ok": True, "arena": arena})

        if str(session.get("status") or "").strip().lower() == "completed":
            # Resume preflight — same guard as the REST extend endpoint:
            # refuse BEFORE flipping a completed arena back to running when
            # its persisted routing no longer validates (e.g. free-tier yank).
            from botex.server.arena_routing import validate_arena_resume

            preflight = await asyncio.to_thread(validate_arena_resume, session)
            if not preflight.get("ok"):
                return mask_secrets_recursive(
                    {
                        "ok": False,
                        "error": str(preflight.get("error") or "ARENA_RESUME_INVALID"),
                        "error_class": str(preflight.get("error_class") or ""),
                        "detail": str(preflight.get("detail") or ""),
                        "arena_id": arena_id,
                        "resumed": False,
                    }
                )
        res = await asyncio.to_thread(
            _extend_arena_session,
            arena_id,
            delta_rounds=_arena_num(delta_rounds),
        )
        if not isinstance(res, dict) or res.get("ok") is not True:
            err = res if isinstance(res, dict) else {}
            return mask_secrets_recursive(
                {
                    "ok": False,
                    "error": str(err.get("error") or "ARENA_EXTEND_FAILED"),
                    "arena_id": arena_id,
                }
            )
        updated = await asyncio.to_thread(_get_arena_session, arena_id)
        arena = updated if isinstance(updated, dict) else session
        _arena_cloud_fanout(
            str(session.get("channel_id") or clean_chan),
            arena,
            tick=str(arena.get("status") or "") == "running",
        )
        return mask_secrets_recursive(
            {
                "ok": True,
                "arena": arena,
                "max_rounds": res.get("max_rounds"),
                "resumed": bool(res.get("resumed")),
            }
        )
    except Exception as exc:
        return {"ok": False, "error": coerce_text(mask_secrets(str(exc)))}


@mcp.tool()
async def get_stats(
    period: Annotated[str, Field(description="week|month.")] = "week",
) -> str:
    """Return USD cost, token usage, and code-line balance summary for executed BoteX tasks."""
    days = 30 if period == "month" else 7
    cutoff = (datetime.now() - timedelta(days=days)).isoformat()
    all_records = await asyncio.to_thread(load_analytics)
    records = [r for r in all_records if r.get("timestamp", "") >= cutoff]
    if not records:
        return f"No BoteX analytics data recorded in the last {days} days."

    total_runs = len(records)
    total_cost = sum(float(r.get("cost_usd") or 0.0) for r in records)
    total_prompt = sum(int(r.get("prompt_tokens") or 0) for r in records)
    total_comp = sum(int(r.get("completion_tokens") or 0) for r in records)
    total_cached = sum(int(r.get("cached_tokens") or 0) for r in records)
    total_added = sum(int(r.get("lines_added") or 0) for r in records)
    total_removed = sum(int(r.get("lines_removed") or 0) for r in records)

    by_model: dict[str, dict] = {}
    for r in records:
        m = r.get("model", "other")
        if m not in by_model:
            by_model[m] = {"runs": 0, "done": 0, "cost": 0.0, "failures": {}}
        by_model[m]["runs"] += 1
        if r.get("status") == "DONE":
            by_model[m]["done"] += 1
        else:
            fk = r.get("failure_kind") or r.get("status") or "unknown"
            by_model[m]["failures"][fk] = by_model[m]["failures"].get(fk, 0) + 1
        by_model[m]["cost"] += float(r.get("cost_usd") or 0.0)

    model_lines = []
    for m, s in sorted(by_model.items(), key=lambda x: x[1]["cost"], reverse=True):
        rate = (s["done"] / s["runs"] * 100) if s["runs"] > 0 else 0.0
        top_f = (
            f" (top failure: {max(s['failures'].items(), key=lambda x: x[1])[0]})"
            if s["failures"]
            else ""
        )
        model_lines.append(
            f"  * {m}: {s['runs']} runs | DONE rate: {rate:.1f}%{top_f} | ${s['cost']:.4f} USD"
        )

    models_section = ("\n\nModel Efficiency:\n" + "\n".join(model_lines)) if model_lines else ""

    return (
        f"=== BOTEX ANALYTICS ({period.upper()}) ===\n"
        f"- Total tasks: {total_runs}\n"
        f"- Total cost: ${total_cost:.4f} USD\n"
        f"- Prompt tokens: {total_prompt:,}\n"
        f"- Completion tokens: {total_comp:,}\n"
        f"- Cached tokens: {total_cached:,}\n"
        f"- Line balance: +{total_added:,} / -{total_removed:,}"
        f"{models_section}"
    )


# Not registered as an MCP tool: it exposes key names and VPS metrics, so it is
# reserved for local CLI use. Agents read the ops-sentinel brief instead.
async def check_health(live: bool = False) -> str:
    """Checks BoteX readiness (keys, snapshots, disk). live=True probes each
    provider's /models in parallel — key presence alone proves nothing."""
    cfg = load_config()
    secrets = cfg.get("secrets", {})
    key_lines = []
    for pname, pcfg in cfg.get("providers", {}).items():
        env_name = pcfg.get("api_key_env") or f"{pname.upper()}_API_KEY"
        marker = " [default]" if pcfg.get("default") else ""
        # Local endpoints (e.g. Ollama / Bielik) need no external API key —
        # a static api_key_fallback or `local: true` flag is sufficient.
        if pcfg.get("local") or pcfg.get("api_key_fallback"):
            key_lines.append(f"[OK] {pname}{marker}: local endpoint active")
            continue
        try:
            prov_adapter = ProviderRegistry.get(pname, pcfg)
            resolved = prov_adapter.resolve_api_key(secrets_cfg=secrets, provider_cfg=pcfg)
            has_key = bool(resolved)
        except Exception:
            has_key = bool(os.environ.get(env_name) or secrets.get(f"{pname}_api_key"))
        key_lines.append(
            f"[{'OK' if has_key else 'MISSING'}] {pname}{marker}: {env_name} "
            f"{'configured' if has_key else '(check .env)'}"
        )
    keys_report = "\n".join(key_lines) or "[MISSING] No providers configured"
    if live:

        async def _probe_one(pname: str, pcfg: dict) -> str:
            try:
                eff_cfg = await asyncio.to_thread(resolve_local_llm_base_url, pname, pcfg)
                adapter = ProviderRegistry.get(pname, eff_cfg)
                catalog = await asyncio.to_thread(adapter.fetch_catalog, timeout=6.0)
                return f"[OK] {pname}: reachable ({len(catalog)} models)"
            except Exception as e:
                return f"[FAIL] {pname}: {sanitize_provider_error(e)}"

        live_lines = await asyncio.gather(
            *(_probe_one(pname, pcfg) for pname, pcfg in cfg.get("providers", {}).items())
        )
        keys_report += "\nLive endpoint probe:\n" + "\n".join(live_lines)
    snaps = snapshot_manager.list_snapshots()
    total_mb = sum(s["size_kb"] for s in snaps) / 1024
    def_pname, def_pcfg = resolve_provider()
    zdr_state = "ACTIVE" if zdr_enforced(def_pcfg) else "OFF — provider may log/train on prompts"

    # Plan 059: compact mode/snapshot/active-count line — mode "off" stays
    # silent; never leaks file paths or account details.
    dyn_line = ""
    try:
        _dc = cfg.get("dynamic_candidates")
        _dc = _dc if isinstance(_dc, dict) else {}
        from botex.providers.dynamic_candidates import (
            DEFAULT_MAX_SNAPSHOT_AGE_HOURS,
            load_dynamic_snapshot_offline,
            normalize_dynamic_mode,
        )

        _dmode = normalize_dynamic_mode(
            _dc.get("mode"),
            emergency_env=os.environ.get("BOTEX_DYNAMIC_CANDIDATES_MODE"),
        )
        if _dmode != "off":
            from botex.ops.maintenance import dynamic_candidates_snapshot_path

            try:
                _age = float(_dc.get("max_snapshot_age_hours"))
            except (TypeError, ValueError):
                _age = DEFAULT_MAX_SNAPSHOT_AGE_HOURS
            _snap, _sstate = load_dynamic_snapshot_offline(
                dynamic_candidates_snapshot_path(cfg), max_age_hours=_age
            )
            _active = 0
            if isinstance(_snap, dict):
                for _pe in (_snap.get("providers") or {}).values():
                    if isinstance(_pe, dict):
                        for _c in _pe.get("candidates") or []:
                            if isinstance(_c, dict) and _c.get("state") == "active":
                                _active += 1
            dyn_line = (
                f"[INFO] dynamic_candidates: mode={_dmode} snapshot={_sstate} active={_active}\n"
            )
    except Exception:
        dyn_line = ""

    return (
        "=== BOTEX HARNESS HEALTH CHECK ===\n"
        f"{keys_report}\n"
        f"[OK] Snapshot directory: active ({len(snaps)} backups, {total_mb:.2f} MB)\n"
        f"{dyn_line}"
        f"[OK] Path Traversal protection: ACTIVE | "
        f"Zero-Retention ({def_pname}): {zdr_state}\n"
        "[SUCCESS] BoteX engine is fully ready for autonomous work on disk!"
    )


@mcp.tool()
async def clean_snapshots(max_age_days: float = 7.0, max_total_mb: float = 50.0) -> str:
    """Purges old or excess backup snapshots from disk."""
    res = snapshot_manager.clean_old_snapshots(
        max_age_days=max_age_days,
        max_total_mb=max_total_mb,
        protected_task_ids=set(snapshot_manager.active_task_ids),
    )
    return (
        f"[OK] Purged old snapshots: removed {res['deleted_dirs']} folders, "
        f"freed {res['freed_mb']} MB. Remaining: {res['remaining_mb']} MB."
    )


def _resolve_blackbox_workspace(workspace_dir: str = "", *, allow_all: bool = False) -> str:
    """Preserve logical edge:// URIs verbatim; allow empty/'*' wildcard for rap-sheet queries."""
    raw = str(workspace_dir or "").strip()
    if allow_all and (not raw or raw == "*"):
        return ""
    if raw.startswith("edge://"):
        return raw
    return resolve_workspace(workspace_dir)


@mcp.tool()
async def botex_report_violation(
    offender: Annotated[str, Field(description="Target agent or model ID.")],
    violation_code: Annotated[str, Field(description="SEC_01|SKILL_01|SCOPE_01|HAL_01|LOOP_01.")],
    severity: Annotated[str, Field(description="WARN|REJECT|CRITICAL.")] = "REJECT",
    skill_recipe: str = "",
    evidence_snippet: Annotated[
        str, Field(description="Concise log/diff excerpt (secret-masked).")
    ] = "",
    workspace_dir: Annotated[str, Field(description="Workspace path or 'edge://<dev>/<ws>'.")] = "",
    enforcement_action: Annotated[
        str, Field(description="PENALTY_LOGGED|HANDOFF_REJECTED|ESCALATED.")
    ] = "PENALTY_LOGGED",
    origin: str = "",
) -> dict[str, Any]:
    """Record a verified peer rule violation into the isolated BlackBox penal ledger (never log violations to `save_memory`)."""
    reporter = str(_resolve_call_origin(origin) or "").strip() or "peer-client"
    if reporter.lower().startswith("botex"):
        # Prevent peer MCP callers from spoofing internal engine auto-logs.
        reporter = "peer-client"
    try:
        ws_key = _resolve_blackbox_workspace(workspace_dir)
        return await asyncio.to_thread(
            _record_incident,
            actor_agent=offender,
            reported_by=reporter,
            violation_code=violation_code,
            severity=severity or "REJECT",
            workspace_id=ws_key,
            skill_recipe=skill_recipe,
            evidence_snippet=evidence_snippet,
            enforcement_action=enforcement_action or "PENALTY_LOGGED",
            source="peer",
        )
    except ValueError as exc:
        return {"ok": False, "error": "INVALID_INPUT", "message": str(exc)}


@mcp.tool()
async def botex_get_rap_sheet(
    actor_agent: Annotated[
        str, Field(description="Offender filter (empty = all in workspace).")
    ] = "",
    workspace_dir: Annotated[
        str,
        Field(description="Workspace path, 'edge://<dev>/<ws>', or empty/'*' for all workspaces."),
    ] = "",
    limit: Annotated[int, Field(description="Max incidents (1..200).")] = 20,
    window_days: Annotated[int, Field(description="Lookback days (1..365).")] = 30,
) -> dict[str, Any]:
    """Query the isolated BlackBox penal ledger for an agent/workspace incident history before review or delegation."""
    try:
        ws_key = _resolve_blackbox_workspace(workspace_dir, allow_all=True)
        sheet = await asyncio.to_thread(
            _get_rap_sheet,
            actor_agent=actor_agent,
            workspace_id=ws_key,
            limit=limit,
            window_days=window_days,
        )
        incidents = sheet.get("incidents")
        if isinstance(incidents, list):
            wrapped_incidents = []
            for inc in incidents:
                entry = dict(inc)
                snippet = entry.get("evidence_snippet")
                if snippet:
                    entry["evidence_snippet"] = wrap_untrusted_content(
                        str(snippet),
                        source=f"blackbox:{entry.get('incident_id', 'inc')}",
                    )
                wrapped_incidents.append(entry)
            sheet["incidents"] = wrapped_incidents
        return sheet
    except ValueError as exc:
        return {"ok": False, "error": "INVALID_INPUT", "message": str(exc)}


@mcp.resource("botex://skills/botex", mime_type="text/markdown")
def resource_botex_caller_skill() -> str:
    """Return the canonical caller-facing BoteX SKILL.md instructions."""
    from botex.skills.skills import get_bundled_caller_skill_files

    return get_bundled_caller_skill_files("botex")["SKILL.md"]


@mcp.resource("botex://skills/botex/references/{ref_name}", mime_type="text/markdown")
def resource_botex_caller_skill_reference(ref_name: str) -> str:
    """Return a reference document from the bundled BoteX caller skill."""
    from botex.skills.skills import get_bundled_caller_skill_files

    clean = str(ref_name or "").strip().removesuffix(".md")
    key = f"references/{clean}.md"
    files = get_bundled_caller_skill_files("botex")
    if key not in files:
        raise ValueError(f"Unknown botex skill reference: {ref_name!r}")
    return files[key]


# ---------------------------------------------------------------------------
# CLI Runner
# ---------------------------------------------------------------------------
def _interactive_confirm(
    operation: str,
    path: str = "",
    params: Optional[dict] = None,
    task_id: str = "",
) -> bool:
    """Prompt the terminal operator before a destructive or gated file/command operation."""
    try:
        from botex.approval import TaskAbortedError, default_approval_manager, format_action_preview
    except (ImportError, ValueError):
        from approval import TaskAbortedError, default_approval_manager, format_action_preview

    if params:
        preview = format_action_preview(operation, params)
        print(f"\n{warn('[BoteX Action Confirmation Required]')}\n{preview}")
    else:
        print(warn(f"\n[BoteX] {t('confirm.req')} '{operation}' {t('confirm.on')} '{path}'. "))

    prompt_str = (
        f"{accent('[y]')} {t('confirm.ask')} / {accent('[n]')} reject / "
        f"{accent('[a]')} allow always / {accent('[c]')} abort task: "
    )
    try:
        answer = input(prompt_str).strip().lower()
        if answer in ("y", "yes"):
            return True
        if answer in ("a", "always"):
            if task_id:
                default_approval_manager.preapprove_tool(task_id, operation)
            return True
        if answer in ("c", "cancel", "abort"):
            raise TaskAbortedError(f"Task cancelled by operator during '{operation}'")
        return False
    except (EOFError, KeyboardInterrupt) as exc:
        raise TaskAbortedError(f"Task interrupted by operator during '{operation}'") from exc


def _print_usage():
    c = accent  # command names
    d = dim  # descriptions
    print(f"""{title("BoteX")} — {t("usage.tagline")}

{title(t("usage.commands"))}
  {c("botex repl [-w DIR] [--profile P]")}   {d(t("usage.repl"))}
  {c('botex run "task" [flags]')}            {d(t("usage.run"))}
  {c("    --allow-non-zdr")}                 {d(t("usage.allow_non_zdr"))}
  {c("botex --stats [--month]")}             {d(t("usage.stats"))}
  {c("botex --history <task_id>")}           {d(t("usage.history"))}
  {c("botex --snapshots")}                   {d(t("usage.snapshots"))}
  {c("botex --clean-snapshots")}             {d(t("usage.clean"))}
  {c("botex health")}                        {d(t("usage.health"))}
  {c("botex serve|server|--serve")}          {d(t("usage.serve"))}
  {c("botex config [show]")}                 {d(t("usage.config"))}
  {c("botex config provider <name>")}        {d(t("usage.config.provider"))}
  {c("botex config model [prov] <slug>")}    {d(t("usage.config.model"))}
  {c("botex config profile <name>")}         {d(t("usage.config.profile"))}
  {c("botex config mode <preset>")}          {d(t("usage.config.mode"))}
  {c("botex config workspace <dir>")}        {d(t("usage.config.workspace"))}
  {c("botex config language <en|pl>")}       {d(t("usage.config.language"))}
  {c("botex config price <in|out> <usd>")}   {d(t("usage.config.price"))}
  {c("botex config zdr <on|off> [prov]")}    {d(t("usage.config.zdr"))}
  {c("botex models [--refresh]")}            {d(t("usage.models"))}
  {c("botex wallet|credits [--refresh]")}    {d(t("usage.wallet"))}
  {c("botex chat [prompt] [-w DIR] [flags]")} {d(t("usage.chat"))}
  {c("    --provider/--model/--profile/--session-id/--allow-non-zdr")}  {d(t("usage.chat_flags"))}
  {c("botex memory <save|search|read|list>")} {d(t("usage.memory"))}
  {c("botex cloud [--host H] [--port P]")}   {d(t("usage.cloud"))}
  {c("botex edge [--server WSS] [-w DIR]")}    {d("Outbound WSS edge runner for BoteX Cloud")}
  {c("botex ears [--doctor] [--model M] [--stt-languages L]")} {d("Windows 11 voice assistant (Tray/OSD/PTT via edge loopback)")}
  {c("botex bots sync [--url URL]")}        {d("Sync tethered-bot briefs into the local fast-cache")}
  {c("botex night-pulse [--once]")}         {d("Sync host leases, fence stale epochs, and run verify gate")}
  {c("botex unfreeze-workspace [id|--list]")} {d("List or release durable workspace freezes")}
  {c("botex setup")}                         {d("Print Cloud MCP + Edge .env setup guide")}
  {c("botex skills <list|export>")}         {d("List or export the bundled BoteX caller skill")}

{title(t("usage.examples"))}
  {c('botex run "fix failing tests" -w .')}   {d(t("usage.ex.run"))}
  {c("botex chat --provider ollama")}         {d(t("usage.ex.chat"))}
  {c('botex memory search "decisions"')}      {d(t("usage.ex.memory"))}
  {c("botex --stats --month")}                {d(t("usage.ex.stats"))}

{title(t("usage.repl_cmds"))}
  {c("chat [prompt], memory <cmd>, wallet|credits, health, stats [month], history <id>,")}
  {c("snapshots, clean-snapshots, models, config [...], mode <preset>, workspace [DIR], help, exit")}

{d(t("usage.no_args"))}
{d(t("usage.no_args2"))}""")


def _resolve_workspace_abs(value: str) -> tuple:
    """Resolve the target workspace to an absolute path plus its source label."""
    path, source = resolve_workspace_source(value)
    return str(Path(path).expanduser().resolve()), source


def _warn_if_harness(workspace: str) -> None:
    """Warn when the target workspace is the BoteX repository itself."""
    from botex.config import PROJECT_ROOT

    try:
        same = Path(workspace).resolve() == PROJECT_ROOT.resolve()
    except OSError:
        same = False
    if same:
        print(warn(t("ws.harness_warn")))


def _repl_workspace(args, arg: str) -> None:
    """REPL `workspace [DIR]` / `cd [DIR]`: show or switch the target project."""
    arg = arg.strip().strip("\"'")
    if not arg:
        exists = Path(args.workspace).is_dir()
        line = f"{accent(t('ws.label'))} {args.workspace}"
        print(line if exists else line + " " + warn(t("ws.missing")))
        return
    target = Path(arg).expanduser()
    if not target.is_absolute():
        target = Path(args.workspace) / target
    if not target.is_dir():
        print(err(t("ws.invalid", path=str(target))))
        return
    args.workspace = str(target.resolve())
    print(ok(t("ws.set", path=args.workspace)))
    _warn_if_harness(args.workspace)


def _print_repl_help():
    c = accent
    d = dim
    print(f"""{title(t("repl.title"))}

{title(t("repl.local"))}
  {c('run "task"')}                {d(t("repl.run_task"))}
  {c("chat [prompt] [flags]")}    {d(t("repl.chat"))}
  {c("memory <save|search|read|list>")} {d(t("repl.memory"))}
  {c("health")}                  {d(t("repl.health"))}
  {c("stats [--month]")}         {d(t("repl.stats"))}
  {c("history <task_id>")}       {d(t("repl.history"))}
  {c("snapshots")}               {d(t("repl.snapshots"))}
  {c("clean-snapshots")}         {d(t("repl.clean"))}
  {c("config")}                  {d(t("repl.config"))}
  {c("config provider|model|profile|mode|workspace|language|price|zdr <value>")}
                      {d(t("repl.config.set"))}
  {c("models [--refresh]")}      {d(t("usage.models"))}
  {c("wallet|credits [--refresh]")} {d(t("usage.wallet"))}
  {c("mode <preset>")}           {d(t("repl.mode"))}
  {c("workspace [DIR]")} / {c("cd [DIR]")}  {d(t("repl.workspace"))}
  {c("help")}                    {d(t("repl.help"))}
  {c("exit")}                    {d(t("repl.exit"))}

{title(t("usage.examples"))}
  {c('run "fix failing tests"')}  {d(t("usage.ex.run"))}
  {c('chat "co słychać?"')}       {d(t("usage.ex.chat"))}
  {c('memory search "decisions"')} {d(t("usage.ex.memory"))}
  {c("botex repl --allow-non-zdr")} {d(t("repl.allow_non_zdr"))}

{d(t("repl.shell_note"))}
{d(t("repl.multiline_hint"))}""")


def _start_mcp_server():
    # Status goes to stderr — stdout must stay clean for JSON-RPC.
    sys.stderr.write(t("misc.server_start"))
    try:
        mcp.run()
    finally:
        try:
            close_index_dbs()
        except Exception:
            pass
        try:
            from botex.providers.http_pool import close_http_pool

            asyncio.run(close_http_pool())
        except Exception:
            pass


def _normalize_cli_style(text: str) -> str:
    """
    Strip redundant CLI-style prefixes typed into the REPL:
    'botex run "x"' -> 'x', 'botex health' -> 'health', 'run "x"' -> 'x'.
    """
    parts = text.split(None, 1)
    had_botex = False
    if parts and parts[0].lower() == "botex" and len(parts) > 1:
        text = parts[1].strip()
        parts = text.split(None, 1)
        had_botex = True
    if parts and parts[0].lower() == "run" and len(parts) > 1:
        rest = parts[1].strip()
        if had_botex or rest[:1] in ("'", '"'):
            text = rest.strip("\"'").strip()
    return text


def _dispatch_cli(fn, argv: list) -> None:
    """Run a CLI sub-dispatcher inside the REPL.

    argparse prints its own usage/error and raises SystemExit — that must
    not kill the interactive loop, so it is swallowed here.
    """
    try:
        fn(argv)
    except SystemExit:
        pass


def _try_local_command(line: str, workspace: str = "") -> bool:
    """Handle built-in REPL commands locally (no API call). Returns True if consumed."""
    import shlex

    parts = line.split()
    if not parts:
        return True
    cmd = parts[0].lower().lstrip("-")
    # Rebuild argv for forwarded subcommands so quoted/multi-word arguments
    # survive ('chat "co słychać"', 'memory search "foo bar"'). posix shlex
    # keeps backslashes inside quotes, so "-w \"C:\\dir\"" still works.
    rest_str = line.split(None, 1)[1] if len(parts) > 1 else ""
    try:
        argv = shlex.split(rest_str) if rest_str else []
    except ValueError:
        print(warn(t("lc.unbalanced_quotes")))
        argv = rest_str.split()
    # Forward the REPL workspace to subcommands that accept -w so a
    # mid-session `workspace DIR` switch is honored (explicit -w wins).
    if workspace and cmd in ("chat", "memory") and argv:
        has_ws = any(a in ("-w", "--workspace") or a.startswith("--workspace=") for a in argv)
        if not has_ws:
            if cmd == "chat":
                argv = ["-w", workspace] + argv
            else:
                argv = [argv[0], "-w", workspace] + argv[1:]
    if cmd == "health":
        print(mark_status(asyncio.run(check_health())))
    elif cmd == "stats":
        cli_stats("month" if len(parts) > 1 and parts[1] == "month" else "week")
    elif cmd == "history":
        cli_history(parts[1] if len(parts) > 1 else None)
    elif cmd == "snapshots":
        snaps = snapshot_manager.list_snapshots()
        total_mb = sum(s["size_kb"] for s in snaps) / 1024
        print(f"{t('lc.snaps_title')} ({len(snaps)} {t('lc.tasks')}, {total_mb:.2f} MB) ===")
        for s in snaps:
            print(
                f"  {accent('*')} {s['task_id']:<10} | {s['created_at']} | {s['files_count']} {t('lc.files')} | {s['size_kb']} KB ({s['age_days']} {t('lc.days')})"
            )
    elif cmd == "clean-snapshots":
        res = snapshot_manager.clean_old_snapshots(
            protected_task_ids=set(snapshot_manager.active_task_ids)
        )
        print(
            ok(
                f"[OK] {res['deleted_dirs']} {t('lc.cleaned')} {res['freed_mb']} MB. {t('lc.remaining')} {res['remaining_mb']} MB."
            )
        )
    elif cmd == "config":
        _dispatch_cli(_cli_config, argv)
    elif cmd == "models":
        _dispatch_cli(_cli_models, argv)
    elif cmd in ("wallet", "credits"):
        _dispatch_cli(_cli_wallet, argv)
    elif cmd == "chat":
        _dispatch_cli(_cli_chat, argv)
    elif cmd == "memory":
        _dispatch_cli(_cli_memory, argv)
    elif cmd in ("serve", "server"):
        print(warn(f"[BoteX] {t('lc.serve_warn')}"))
    elif cmd == "cloud":
        print(warn(f"[BoteX] {t('lc.cloud_warn')}"))
    elif cmd == "run" and not argv:
        # Bare 'run' would otherwise be billed to the model as a task.
        print(dim(t("repl.run_usage")))
    elif cmd == "repl":
        print(dim(t("lc.in_repl")))
    elif parts[0].startswith("-") or parts[0].lower() in ("botex", "python", "py"):
        # Looks like a mistyped CLI command/flag — never bill this to the model.
        print(warn(f"[BoteX] '{parts[0]}' {t('lc.cli_like')}"))
    else:
        return False
    return True


def _pick(label: str, options: list, current: str):
    """Interactive numbered picker. Returns the chosen option or None."""
    print(f"\n{title(label)} ({t('cfg.current')}: {accent(current)}):")
    for i, o in enumerate(options, 1):
        mark = ok(" *") if o == current else ""
        print(f"  {accent(str(i))}. {o}{mark}")
    raw = input(dim(t("cfg.pick_prompt"))).strip()
    if not raw:
        return None
    if raw.isdigit() and 1 <= int(raw) <= len(options):
        return options[int(raw) - 1]
    if raw in options:
        return raw
    print(warn(f"{t('cfg.skipped')} '{raw}'"))
    return None


def _interactive_config():
    """Selector-based config picker for interactive terminals."""
    from botex.capabilities import MODES

    cfg = load_config()
    providers = cfg.get("providers", {})
    cur_provider, _ = resolve_provider()
    eng = cfg.get("engine", {})

    p = _pick(t("cfg.provider_label"), list(providers), cur_provider)
    if p and p != cur_provider:
        for pname in providers:
            set_local_config(f"providers.{pname}.default", pname == p)
        cur_provider = p

    pcfg = providers.get(cur_provider, {})
    prof = _pick(
        f"{t('cfg.profile_label')} ({cur_provider})",
        list(pcfg.get("models", {})),
        eng.get("default_profile", "default"),
    )
    if prof:
        set_local_config("engine.default_profile", prof)

    m = _pick(
        t("cfg.mode_label"),
        sorted(MODES),
        eng.get("default_mode", "edit"),
    )
    if m:
        set_local_config("engine.default_mode", m)

    from botex.i18n import get_language

    lang = _pick(t("cfg.lang_label"), list(SUPPORTED), get_language())
    if lang:
        set_local_config("ui.language", lang)
        set_language(lang)

    print(ok(f"\n{t('cfg.saved')}"))
    _cli_config(["show"])


def _cli_config(argv):
    """`botex config` — inspect or persist defaults into botex.config.local.json."""
    from botex.capabilities import MODES

    cfg = load_config()
    providers = cfg.get("providers", {})

    if not argv and sys.stdin.isatty():
        _interactive_config()
        return
    if not argv or argv[0] in ("show", "list"):
        print(title(t("cfg.title")))
        for name, p in providers.items():
            marker = accent(" [default]") if p.get("default") else ""
            zdr_state = "ZDR:on" if zdr_enforced(p) else "ZDR:off"
            print(
                f"{accent('provider ' + name)}{marker}: {dim(p.get('base_url', ''))} {dim('[' + zdr_state + ']')}"
            )
            for prof, mdl in p.get("models", {}).items():
                print(f"    {accent(prof)}: {mdl}")
        eng = cfg.get("engine", {})
        print(f"{accent('default_profile')}: {eng.get('default_profile', 'default')}")
        print(f"{accent('default_mode')}:    {eng.get('default_mode', 'edit')}")
        print(f"{accent('default_workspace')}: {eng.get('default_workspace') or t('ws.unset')}")
        print(f"{accent('language')}:        {cfg.get('ui', {}).get('language', 'auto')}")
        print(dim(t("cfg.persist_note")))
        return

    key, rest = argv[0], argv[1:]
    if key == "provider" and rest:
        name = rest[0]
        if name not in providers:
            print(err(t("cfg.unknown_provider", name=name, avail=", ".join(providers))))
            return
        for pname in providers:
            set_local_config(f"providers.{pname}.default", pname == name)
        print(ok(t("cfg.default_provider", name=name)))
    elif key == "model" and rest:
        # `config model <slug>` (default provider) or `config model <provider> <slug>`
        if len(rest) > 1:
            pname, slug = rest[0], rest[1]
            if pname not in providers:
                print(err(t("cfg.unknown_provider", name=pname, avail=", ".join(providers))))
                return
        else:
            pname, slug = resolve_provider()[0], rest[0]
        set_local_config(f"providers.{pname}.models.default", slug)
        print(ok(f"[OK] {pname}.models.default = {slug}"))
    elif key == "profile" and rest:
        set_local_config("engine.default_profile", rest[0])
        print(ok(t("cfg.default_profile", name=rest[0])))
    elif key == "mode" and rest:
        m = rest[0].lower()
        if m not in MODES:
            print(err(t("cfg.unknown_mode", name=m, avail=", ".join(sorted(MODES)))))
            return
        set_local_config("engine.default_mode", m)
        print(ok(t("cfg.default_mode", name=m)))
    elif key == "workspace" and rest:
        raw = " ".join(rest).strip().strip("\"'")
        if raw.lower() in ("none", "off", "unset", "-"):
            set_local_config("engine.default_workspace", "")
            print(ok(t("cfg.workspace_cleared")))
            return
        p = Path(raw).expanduser()
        if not p.is_dir():
            print(err(t("ws.invalid", path=str(p))))
            return
        set_local_config("engine.default_workspace", str(p.resolve()))
        print(ok(t("cfg.workspace_set", path=str(p.resolve()))))
    elif key in ("language", "lang") and rest:
        lang = rest[0].lower()
        if lang not in SUPPORTED:
            print(err(t("cfg.unknown_lang", name=lang, avail=", ".join(SUPPORTED))))
            return
        set_local_config("ui.language", lang)
        set_language(lang)
        print(ok(t("cfg.default_lang", name=lang)))
    elif key == "zdr" and rest:
        # `config zdr on|off [provider]` — persistent per-provider ZDR toggle
        # in botex.config.local.json. "off" relaxes both the local model gate
        # and the wire data_collection flag (engine derives both from the
        # same zdr_enforced predicate).
        state = rest[0].lower()
        if state not in ("on", "off"):
            print(err(t("cfg.zdr_unknown")))
            return
        pname = rest[1] if len(rest) > 1 else resolve_provider()[0]
        if pname not in providers:
            print(err(t("cfg.unknown_provider", name=pname, avail=", ".join(providers))))
            return
        set_local_config(f"providers.{pname}.zdr.enabled", state == "on")
        print(ok(t("cfg.zdr_set", name=pname, state=state)))
    elif key == "price" and len(rest) >= 2:
        which = rest[0].lower()
        try:
            val = float(rest[1])
        except ValueError:
            print(err(t("cfg.price_unknown")))
            return
        if which in ("input", "in"):
            set_local_config("pricing.max_input_per_mtok", val)
            print(ok(t("cfg.price_set", which="input", val=f"{val:.2f}")))
        elif which in ("output", "out"):
            set_local_config("pricing.max_output_per_mtok", val)
            print(ok(t("cfg.price_set", which="output", val=f"{val:.2f}")))
        else:
            print(err(t("cfg.price_unknown")))
    else:
        print(t("cfg.usage"))


def _cli_models(argv):
    """`botex models` — list configured model profiles with live pricing."""
    cfg = load_config()
    pricing_cfg = cfg.get("pricing", {})
    refresh = "--refresh" in argv
    try:
        from botex.denylist import DenylistFilter

        dfilter = DenylistFilter(cfg)
    except Exception:
        dfilter = None

    print(title(t("models.title")))
    for pname, pcfg in cfg.get("providers", {}).items():
        marker = accent(" [default]") if pcfg.get("default") else ""
        print(f"\n{accent(pname)}{marker} {dim(pcfg.get('base_url', ''))}")
        catalog = load_catalog(
            pcfg.get("base_url", ""),
            ttl_hours=float(pricing_cfg.get("cache_ttl_hours", 24)),
            force_refresh=refresh,
        )
        for prof, slug in pcfg.get("models", {}).items():
            price = model_price(catalog, slug)
            if price:
                pin, pout = price
                price_str = f"in ${pin:.2f} · out ${pout:.2f}"
            else:
                price_str = dim(t("models.dynamic"))
            if dfilter and not dfilter.is_allowed(slug, provider=pname, profile=prof):
                rec = dfilter.get_denial_record(slug, provider=pname, profile=prof)
                scope_tag = rec.scope if rec else "policy"
                price_str += warn(f" [DENIED: {scope_tag}]")
            print(f"  {accent(prof):<12} {slug:<48} {price_str}")
    pin_cap = pricing_cfg.get("max_input_per_mtok", 0)
    pout_cap = pricing_cfg.get("max_output_per_mtok", 0)
    print(dim("\n" + t("models.caps", pin=f"{pin_cap}", pout=f"{pout_cap}")))


def _cli_wallet(argv):
    """`botex wallet` / `botex credits` — display provider credits and balances.

    Supports subcommands `check`, `summary`, flags `--json`, `--refresh`, `--compact`,
    and explicit provider flags `--provider <name>`, `-p <name>`, `--provider=<name>`.
    """
    import dataclasses
    import json

    from botex.wallet import _sanitize_raw_payload, format_credits_summary, get_credits

    refresh = "--refresh" in argv
    json_mode = "--json" in argv
    compact_mode = "--compact" in argv
    target_prov = ""
    subcommand = "summary"

    # 1. Parse flags: extract explicit provider flag and collect non-flag positionals
    i = 0
    clean_positionals = []
    while i < len(argv):
        arg = argv[i]
        if arg in ("--provider", "-p") and i + 1 < len(argv):
            target_prov = argv[i + 1]
            i += 2
            continue
        elif arg.startswith("--provider="):
            target_prov = arg.split("=", 1)[1]
            i += 1
            continue
        elif not arg.startswith("-"):
            clean_positionals.append(arg)
        i += 1

    # 2. Inspect positional arguments for subcommands or positional provider
    for a in clean_positionals:
        lower = a.lower()
        if lower in ("check", "summary"):
            subcommand = lower
        elif lower in ("wallet", "credits"):
            # Redundant command alias passed from CLI or test harnesses
            continue
        elif not target_prov:
            target_prov = a

    _ = subcommand

    # 3. Fallback to active configured provider if not explicitly specified
    if not target_prov:
        target_prov, _prov_cfg = resolve_provider()

    info = get_credits(target_prov, force_refresh=refresh)

    # 4. Render output: JSON mode vs human-readable CLI summary
    if json_mode:
        payload = dataclasses.asdict(info) if info is not None else {}
        clean_payload = _sanitize_raw_payload(payload)
        sys.stdout.write(coerce_text(json.dumps(clean_payload, indent=2, default=str)) + "\n")
    else:
        prov_title = coerce_text(title(f"=== BoteX Wallet ({mask_secrets(str(target_prov))}) ==="))
        sys.stdout.write(prov_title + "\n")
        sys.stdout.write(coerce_text(format_credits_summary(info, compact=compact_mode)) + "\n")


_prompt_toolkit_session = None
_prompt_toolkit_broken = False


def _get_prompt_toolkit_session():
    """Lazily build a prompt_toolkit PromptSession for multiline-capable input.

    Returns None when prompt_toolkit is unavailable or stdin is not a TTY —
    callers then fall back to plain input(). With multiline=True, bracketed
    paste inserts newlines literally and Esc+Enter inserts a newline while
    typing, so multi-line prompts no longer submit per line.
    """
    global _prompt_toolkit_session, _prompt_toolkit_broken
    if _prompt_toolkit_session is not None or _prompt_toolkit_broken:
        return _prompt_toolkit_session
    if not sys.stdin.isatty():
        return None
    try:
        from prompt_toolkit import PromptSession
        from prompt_toolkit.key_binding import KeyBindings

        kb = KeyBindings()

        @kb.add("escape", "enter")
        def _insert_newline(event):
            event.current_buffer.insert_text("\n")

        _prompt_toolkit_session = PromptSession(multiline=True, key_bindings=kb)
    except Exception:
        _prompt_toolkit_broken = True
    return _prompt_toolkit_session


def _prompt_line(prompt_session, fallback_prompt: str):
    """Read one user input line, multiline-aware when prompt_toolkit is active."""
    global _prompt_toolkit_session, _prompt_toolkit_broken
    if prompt_session is None:
        return input(fallback_prompt)
    from prompt_toolkit.formatted_text import ANSI

    try:
        return prompt_session.prompt(ANSI(fallback_prompt))
    except (EOFError, KeyboardInterrupt):
        raise
    except Exception:
        _prompt_toolkit_broken = True
        _prompt_toolkit_session = None
        return input(fallback_prompt)


def _cli_chat(argv: list[str]) -> None:
    """CLI dispatcher for BoteX Chat Mode."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="botex chat",
        description="Conversational software engineering assistant (strictly read-only).",
    )
    parser.add_argument(
        "prompt",
        nargs="?",
        default="",
        help="Optional initial prompt/question (if omitted, starts interactive chat REPL).",
    )
    parser.add_argument(
        "--workspace",
        "-w",
        default="",
        help="Project working directory (default: engine.default_workspace, else cwd)",
    )
    parser.add_argument(
        "--profile", default="fast", help="Model profile from config (default: fast)"
    )
    parser.add_argument("--model", default="", help="Explicit provider model (overrides profile)")
    parser.add_argument(
        "--provider",
        default="",
        help="API provider (openrouter/openrouter-free/nvidia/google/ollama/groq/cloudflare; empty = config default)",
    )
    parser.add_argument("--session-id", default="", help="Resume or label specific chat session")
    parser.add_argument(
        "--allow-non-zdr",
        action="store_true",
        help="Relaxes Zero Data Retention for this session",
    )
    args = parser.parse_args(argv)

    workspace, ws_source = _resolve_workspace_abs(args.workspace)
    session = default_chat_manager.get_or_create_session(
        session_id=args.session_id or None,
        workspace_dir=workspace,
        model=args.model,
        provider=args.provider,
        profile=args.profile,
    )

    async def _run_stream(user_text: str):
        async for event in stream_chat_turn(
            session=session,
            user_input=user_text,
            allow_non_zdr=args.allow_non_zdr,
        ):
            ev_type = event.get("type")
            if ev_type == "content_chunk":
                delta = event.get("delta", "")
                sys.stdout.write(delta)
                sys.stdout.flush()
            elif ev_type == "tool_call_start":
                t_name = sanitize_identifier(str(event.get("name", ""))) or "tool"
                tool_line = dim(f"\n[Tool: {t_name}]")
                sys.stdout.write(tool_line + "\n")
                sys.stdout.flush()
            elif ev_type == "error":
                sys.stdout.write(err("\nError: chat turn failed.") + "\n")
                sys.stdout.flush()
        print()

    # Single-turn mode
    if args.prompt.strip():
        asyncio.run(_run_stream(args.prompt.strip()))
        return

    # Interactive mode
    print(title("BoteX Chat") + " — " + dim("Read-only conversational exploration"))
    print(
        f"{accent(t('ws.label'))} {workspace} {dim('(' + ws_source + ')')} | "
        f"{accent('Provider:')} {args.provider or 'default'} | {accent('Profile:')} {args.profile}"
    )
    _warn_if_harness(workspace)

    prompt_session = _get_prompt_toolkit_session()
    while True:
        try:
            line = _prompt_line(prompt_session, accent("chat> ")).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        low = line.lower()
        if low in ("exit", "quit"):
            break
        if low in ("clear", "reset"):
            session.clear()
            print(dim("Chat session history cleared."))
            continue
        if low in ("help", "?"):
            print(
                dim(
                    "Chat commands: 'clear' to reset history, 'exit' to quit.\n"
                    "Multiline input: Esc+Enter inserts a newline; pasted text keeps its line breaks.\n"
                    "Tools: get_file_outline, read_file_lines, read_file, list_dir, search_memory, read_memory.\n"
                    "To make code edits or run commands, switch to Agent Mode ('botex run ...')."
                )
            )
            continue
        try:
            asyncio.run(_run_stream(line))
        except KeyboardInterrupt:
            print(warn("\n" + t("repl.interrupted")))
        except Exception as exc:
            err_line = err(f"\nChat failure: {mask_secrets(str(exc))}")
            sys.stdout.write(coerce_text(err_line) + "\n")
            sys.stdout.flush()


def _cli_memory(argv: list[str]) -> None:
    """CLI dispatcher for BoteX Memory Vault."""
    import argparse

    from botex.wallet import _sanitize_raw_payload

    if not argv:
        print(title("BoteX Memory Vault CLI"))
        print("Usage:")
        print(
            "  botex memory save <title> <content> [--scope local|global] [--kind KIND] [--tags TAGS] [--id ID] [-w DIR]"
        )
        print(
            "  botex memory search [query] [--scope local|global|all] [--tag TAG] [--kind KIND] [-w DIR]"
        )
        print("  botex memory read <id> [--scope local|global|all] [-w DIR]")
        print("  botex memory list [--scope local|global|all] [--tag TAG] [--kind KIND] [-w DIR]")
        return

    sub = argv[0].lower()
    rest = argv[1:]

    parser = argparse.ArgumentParser(prog=f"botex memory {sub}")
    parser.add_argument("--workspace", "-w", default="", help="Workspace directory")
    parser.add_argument("--scope", default="local", help="Memory scope: local, global, or all")
    parser.add_argument("--json", action="store_true", help="Output raw JSON")

    if sub == "save":
        parser.add_argument("title", help="Title of the memory entry")
        parser.add_argument("content", help="Markdown body content")
        parser.add_argument(
            "--kind", default="context", help="Kind (context/decision/handoff/lesson)"
        )
        parser.add_argument("--tags", default="", help="Comma-separated tags")
        parser.add_argument("--id", default="", help="Optional custom memory ID")
        args = parser.parse_args(rest)
        tags_list = [t.strip() for t in args.tags.split(",") if t.strip()] if args.tags else None
        ws = resolve_workspace(args.workspace)
        res = _save_memory(
            workspace_dir=ws,
            title=args.title,
            content=args.content,
            kind=args.kind,
            tags=filter_reserved_tags(tags_list),
            memory_id=args.id or None,
            scope=args.scope,
        )
        if args.json:
            clean_res = _sanitize_raw_payload(res)
            sys.stdout.write(coerce_text(json.dumps(clean_res, indent=2)) + "\n")
        elif res.get("ok"):
            msg = ok(
                f"[OK] Saved memory '{res.get('id')}' in {res.get('scope', 'local')} scope: {res.get('path')}"
            )
            sys.stdout.write(coerce_text(msg) + "\n")
        else:
            sys.stdout.write(coerce_text(err(f"Failed to save memory: {res.get('error')}")) + "\n")

    elif sub in ("search", "find"):
        parser.add_argument("query", nargs="?", default="", help="Search query string")
        parser.add_argument("--tag", default="", help="Filter by tag")
        parser.add_argument("--kind", default="", help="Filter by kind")
        args = parser.parse_args(rest)
        ws = resolve_workspace(args.workspace)
        res = _search_memory(
            workspace_dir=ws,
            query=args.query,
            tag=args.tag or None,
            kind=args.kind or None,
            scope=args.scope,
        )
        if args.json:
            clean_res = _sanitize_raw_payload(res)
            sys.stdout.write(coerce_text(json.dumps(clean_res, indent=2)) + "\n")
        elif res.get("ok"):
            mems = res.get("memories", [])
            header = title(f"=== Memory Search ({len(mems)} entries, scope: {args.scope}) ===")
            sys.stdout.write(coerce_text(header) + "\n")
            for m in mems:
                sc = m.get("scope", "local")
                tags = f" [{', '.join(m.get('tags', []))}]" if m.get("tags") else ""
                line = (
                    f"  {accent('*')} {m.get('id')} ({sc}, {m.get('kind')}){tags}: {m.get('title')}"
                )
                sys.stdout.write(coerce_text(line) + "\n")
                if m.get("preview"):
                    sys.stdout.write(coerce_text(f"    {dim(m.get('preview')[:120])}") + "\n")
        else:
            sys.stdout.write(coerce_text(err(f"Search failed: {res.get('error')}")) + "\n")

    elif sub in ("read", "get", "show"):
        parser.add_argument("memory_id", help="Memory entry ID")
        args = parser.parse_args(rest)
        ws = resolve_workspace(args.workspace)
        res = _read_memory(
            workspace_dir=ws,
            memory_id=args.memory_id,
            scope=args.scope,
        )
        if args.json:
            clean_res = _sanitize_raw_payload(res)
            sys.stdout.write(coerce_text(json.dumps(clean_res, indent=2)) + "\n")
        elif res.get("ok"):
            meta = res.get("metadata", {})
            header = title(f"=== Memory Entry: {res.get('id')} (scope: {res.get('scope')}) ===")
            sys.stdout.write(coerce_text(header) + "\n")
            sys.stdout.write(coerce_text(f"Title: {meta.get('title')}") + "\n")
            sys.stdout.write(
                coerce_text(f"Kind: {meta.get('kind')} | Tags: {meta.get('tags')}") + "\n"
            )
            sys.stdout.write(coerce_text(f"Timestamp: {meta.get('timestamp')}") + "\n")
            sys.stdout.write(coerce_text("\n" + res.get("content", "")) + "\n")
        else:
            sys.stdout.write(coerce_text(err(f"Read failed: {res.get('error')}")) + "\n")

    elif sub == "list":
        parser.add_argument("--tag", default="", help="Filter by tag")
        parser.add_argument("--kind", default="", help="Filter by kind")
        args = parser.parse_args(rest)
        ws = resolve_workspace(args.workspace)
        res = _list_memories(
            workspace_dir=ws,
            scope=args.scope,
            tag=args.tag or None,
            kind=args.kind or None,
        )
        if args.json:
            clean_res = _sanitize_raw_payload(res)
            sys.stdout.write(coerce_text(json.dumps(clean_res, indent=2)) + "\n")
        elif res.get("ok"):
            mems = res.get("memories", [])
            header = title(f"=== Memory Vault ({len(mems)} entries, scope: {args.scope}) ===")
            sys.stdout.write(coerce_text(header) + "\n")
            for m in mems:
                sc = m.get("scope", "local")
                tags = f" [{', '.join(m.get('tags', []))}]" if m.get("tags") else ""
                line = (
                    f"  {accent('*')} {m.get('id')} ({sc}, {m.get('kind')}){tags}: {m.get('title')}"
                )
                sys.stdout.write(coerce_text(line) + "\n")
        else:
            sys.stdout.write(coerce_text(err(f"List failed: {res.get('error')}")) + "\n")
    else:
        sys.stdout.write(
            coerce_text(
                err(f"Unknown memory subcommand: '{sub}'. Use save, search, read, or list.")
            )
            + "\n"
        )


def _cli_cloud(argv: list[str]) -> None:
    """CLI dispatcher to launch BoteX FastAPI Cloud Gateway & Remote MCP SSE server."""
    import argparse

    import uvicorn
    from botex.server_cloud import app

    parser = argparse.ArgumentParser(
        prog="botex cloud",
        description="Launch BoteX FastAPI Cloud Gateway & Remote MCP SSE server.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="Bind port (default: 8000)")
    parser.add_argument("--log-level", default="info", help="Log level (default: info)")
    args = parser.parse_args(argv)

    if (
        args.host not in ("127.0.0.1", "::1", "localhost")
        and not os.environ.get("BOTEX_ACCESS_TOKEN", "").strip()
    ):
        print(
            f"CRITICAL: refusing to bind to {args.host} without BOTEX_ACCESS_TOKEN set. "
            "Set BOTEX_ACCESS_TOKEN or bind to 127.0.0.1 for local mode.",
            file=sys.stderr,
        )
        sys.exit(2)

    print(title(f"BoteX FastAPI Cloud Gateway & Remote MCP SSE on http://{args.host}:{args.port}"))
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level, workers=1)


def _load_edge_env_files() -> None:
    """Load BOTEX_EDGE_* defaults from .env files without overriding explicit env vars."""
    if os.environ.get("BOTEX_DISABLE_DOTENV", "").strip() in ("1", "true", "yes"):
        return
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    candidates: list[Path] = []
    explicit_env = os.environ.get("BOTEX_ENV_FILE", "").strip()
    if explicit_env:
        candidates.append(Path(explicit_env).expanduser())
    candidates.extend(
        [
            Path.cwd() / ".env",
            Path(__file__).resolve().parent / ".env",
        ]
    )
    seen: set[Path] = set()
    for path in candidates:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_file():
            continue
        seen.add(resolved)
        load_dotenv(resolved, override=False)


def _cli_skills(argv: list[str]) -> None:
    """CLI dispatcher for listing and exporting bundled caller-facing skills."""
    import argparse

    from botex.skills.skills import (
        CALLER_SKILL_TARGET_PRESETS,
        export_bundled_caller_skill,
        list_bundled_caller_skills,
    )

    parser = argparse.ArgumentParser(
        prog="botex skills",
        description="Inspect or export the bundled caller-facing BoteX skill (SKILL.md + references).",
    )
    sub = parser.add_subparsers(dest="action")

    sub.add_parser("list", help="List bundled caller skills and target presets")

    exp = sub.add_parser("export", help="Export a bundled caller skill to a local skills directory")
    exp.add_argument(
        "name",
        nargs="?",
        default="botex",
        help="Bundled caller skill name to export (default: botex)",
    )
    exp.add_argument(
        "--target",
        "-t",
        default="ai",
        help=(
            "Destination preset ("
            + ", ".join(sorted(CALLER_SKILL_TARGET_PRESETS))
            + ") or custom directory path (default: ai)"
        ),
    )
    exp.add_argument(
        "--force",
        "-f",
        action="store_true",
        help="Overwrite existing skill files in the target directory",
    )

    args = parser.parse_args(argv or ["list"])
    action = args.action or "list"
    if action == "list":
        res = list_bundled_caller_skills()
        print(title("Bundled BoteX Caller Skills"))
        for item in res.get("skills", []):
            ver = item.get("version") or "-"
            print(f"  {accent(item['name'])} (v{ver}) — {item.get('description', '')}")
            print(f"    {dim('files:')} {', '.join(item.get('files', []))}")
        print(f"\n{accent('Target presets:')}")
        for key, path in sorted(CALLER_SKILL_TARGET_PRESETS.items()):
            print(f"  {accent(key):<10} -> {path}")
        return

    res = export_bundled_caller_skill(name=args.name, target=args.target, force=args.force)
    if not res.get("ok"):
        print(err(f"[ERROR] {res.get('error', 'Failed to export caller skill')}"))
        sys.exit(1)
    files_written = res.get("files_written") or []
    print(ok(f"[OK] Exported '{res['name']}' to {res['target_dir']} ({len(files_written)} files):"))
    for fp in files_written:
        print(f"  {dim('-')} {fp}")


def _cli_setup() -> None:
    """Print a host-agnostic setup guide for connecting a workstation to BoteX Cloud."""
    print(f"""{title("BoteX Cloud & Edge Setup Guide")}

1. {accent("Connect your IDE / AI agent to BoteX Cloud MCP (no local server.py needed):")}
   - MCP SSE URL : https://<cloud-host>/mcp/sse
   - HTTP Headers:
       Authorization: Bearer <BOTEX_ACCESS_TOKEN>
       X-Agent-Id:    <agent-name>   (optional, e.g. antigravity, cursor, devin, zcode)
       X-Host:        <device-name>  (optional, for Memory Vault / BlackBox provenance)

2. {accent("Issue an Edge device token (once per device/workspace):")}
   POST https://<cloud-host>/api/edge/tokens
   Header: Authorization: Bearer <BOTEX_ACCESS_TOKEN>
   Body:   {{"device_id": "<device-id>", "workspace_id": "<workspace-id>"}}
   -> Returns one-time token starting with: btxd_...

3. {accent("Store the edge token in the isolated local credential store (recommended):")}
   botex edge enroll --device-id <device-id> --workspace-id <workspace-id>
   (paste the one-time btxd_... token when prompted, or pipe it / use --token-file)
   Credentials live in ~/.botex/credentials/edge/ (override dir with BOTEX_CREDENTIALS_DIR).
   Pass the server separately via --server wss://<cloud-host>/api/edge/ws or BOTEX_EDGE_SERVER.
   CI/services: skip the store and set BOTEX_EDGE_TOKEN (or --token-file) instead.

4. {accent("Start the Edge bridge in your project directory:")}
   botex edge -w .
   (add --allow-exec / --allow-destructive only if Cloud tasks should run commands/deletes)

5. {accent("Target this machine from Cloud MCP tools (start_task / run_subagent):")}
   workspace_dir="edge://<device-id>/<workspace-id>"

6. {accent("Export the BoteX caller skill (SKILL.md + references) into your local agent's skills folder:")}
   botex skills export --target ai
   (presets: ai, claude, gemini, devin, or custom path)
""")


def _cli_mcp_bridge(argv: list[str]) -> None:
    """CLI dispatcher for the MCP client bridge (stdio JSON-RPC <-> Cloud SSE/HTTP)."""
    from botex.mcp_bridge import __main__ as mcp_bridge_main

    try:
        mcp_bridge_main.main(argv)
    except KeyboardInterrupt:
        print(err("MCP Bridge interrupted by user."), file=sys.stderr)
        sys.exit(1)


def _edge_https_base_url(raw_url: str) -> str:
    """Derive an http(s) base URL from a ws(s)/http(s) server URL (path + userinfo dropped)."""
    from urllib.parse import urlsplit

    text = str(raw_url or "").strip()
    if not text:
        return ""
    scheme_map = {"wss": "https", "ws": "http"}
    try:
        parts = urlsplit(text)
        scheme = scheme_map.get(parts.scheme.lower(), parts.scheme.lower())
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return ""
    if scheme not in ("https", "http") or not host:
        return ""
    if ":" in host:
        host = f"[{host}]"
    if port:
        return f"{scheme}://{host}:{port}"
    return f"{scheme}://{host}"


def _run_edge_host_daemon(
    server_url: str,
    loopback_port: int,
    *,
    allow_exec: bool = False,
    allow_destructive: bool = False,
    allow_edge_verify: bool = False,
    verify_allowlist: Optional[list[str]] = None,
    verify_timeout_ceiling_s: Optional[int] = None,
) -> None:
    """Run the multi-workspace EdgeHostDaemon until interrupted.

    Serves every ``state='enrolled'`` workspace from the host registry
    (``host_workspaces.json``); the single-workspace flow stays available when
    the registry holds no enrolled entries.
    """
    from botex.edge.runner import EdgeHostDaemon

    daemon = EdgeHostDaemon(
        server_url,
        loopback_port=int(loopback_port),
        allow_exec=bool(allow_exec),
        allow_destructive=bool(allow_destructive),
        allow_edge_verify=bool(allow_edge_verify),
        verify_allowlist=list(verify_allowlist or []),
        verify_timeout_ceiling_s=verify_timeout_ceiling_s,
    )

    start_failed = {"error": ""}
    drained = {"ok": False}

    async def _run_daemon_main() -> None:
        start_res = await daemon.start()
        if isinstance(start_res, dict) and not start_res.get("ok"):
            start_failed["error"] = str(
                start_res.get("error") or start_res.get("mode") or "daemon_start_failed"
            )
            return
        if isinstance(start_res, dict) and start_res.get("mode") == "attached":
            print(
                ok(
                    f"Attached to existing BoteX edge daemon "
                    f"(pid={start_res.get('pid')}, port={start_res.get('port')})"
                )
            )
            return
        print(title("BoteX edge host daemon: serving enrolled workspaces from the host registry"))
        try:
            await daemon.run_forever()
        except KeyboardInterrupt:
            # Drain on the SAME still-running event loop: daemon.stop() touches
            # sockets, tasks and WS connections owned by this loop — running it
            # from a second asyncio.run() loop hits "Event loop is closed" and
            # fenced (daemon_drain) frames never reach Cloud.
            drained["ok"] = True
            await daemon.stop(drain_timeout_s=10.0)

    import signal as _signal

    def _handle_stop_signal(signum: int, _frame: Any) -> None:
        # SIGTERM/SIGINT both funnel into the KeyboardInterrupt drain path below
        # so systemd/Task Scheduler stops get a graceful in-flight drain.
        raise KeyboardInterrupt

    prev_handlers: list[tuple[int, Any]] = []
    for _sig_name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        _sig = getattr(_signal, _sig_name, None)
        if _sig is None:
            continue
        try:
            prev = _signal.signal(_sig, _handle_stop_signal)
            prev_handlers.append((_sig, prev))
        except (OSError, ValueError):
            # Non-main thread or platform restriction: default behavior stays.
            pass

    try:
        asyncio.run(_run_daemon_main())
    except KeyboardInterrupt:
        if not drained["ok"]:
            try:
                asyncio.run(daemon.stop(drain_timeout_s=10.0))
            except Exception:
                pass
    finally:
        for _sig, _prev in prev_handlers:
            try:
                _signal.signal(_sig, _prev)
            except (OSError, ValueError):
                pass
    if start_failed["error"]:
        print(
            err(f"BoteX edge daemon failed to start ({start_failed['error']})."),
            file=sys.stderr,
        )
        sys.exit(1)


def _cli_edge(argv: list[str]) -> None:
    """CLI dispatcher for the thin edge runner (outbound WSS bridge)."""
    import argparse
    import getpass
    import socket

    from botex.edge import EdgeCapabilities, EdgeRunner

    # Capture explicit process-env token before .env loading so stale .env entries
    # cannot shadow per-(device_id, workspace_id) credentials in the isolated store.
    process_env_token = os.environ.get("BOTEX_EDGE_TOKEN", "")
    _load_edge_env_files()

    if argv and argv[0] in ("enroll", "tokens", "workspaces"):
        from botex.edge.credentials import (
            delete_edge_token,
            extract_token_jti,
            list_edge_credentials,
            load_edge_token,
            save_edge_token,
        )
        from botex.edge.workspaces import (
            add_workspace,
            discover_candidate_workspaces,
            list_workspaces,
            remove_workspace,
        )

        sub = argparse.ArgumentParser(prog="botex edge")
        cmd = sub.add_subparsers(dest="command", required=True)
        p_enroll = cmd.add_parser(
            "enroll", help="Store an edge device token in the local credential store"
        )
        p_enroll.add_argument("--device-id", default=os.environ.get("BOTEX_EDGE_DEVICE_ID", ""))
        p_enroll.add_argument(
            "--workspace-id", default=os.environ.get("BOTEX_EDGE_WORKSPACE_ID", "")
        )
        p_enroll.add_argument("--workspace", "-w", default=".")
        p_enroll.add_argument("--token-file", default="")
        p_tokens = cmd.add_parser("tokens", help="Manage stored edge device tokens")
        p_tokens_sub = p_tokens.add_subparsers(dest="tokens_command", required=True)
        p_tokens_sub.add_parser("list", help="List stored edge credentials (no token material)")
        p_remove = p_tokens_sub.add_parser("remove", help="Remove a stored edge credential")
        p_remove.add_argument("--device-id", required=True)
        p_remove.add_argument("--workspace-id", required=True)
        p_upgrade = p_tokens_sub.add_parser(
            "upgrade",
            help="Rotate an edge device token via the Cloud upgrade endpoint (adds delegate_local scope)",
        )
        p_upgrade.add_argument("--device-id", default=os.environ.get("BOTEX_EDGE_DEVICE_ID", ""))
        p_upgrade.add_argument(
            "--workspace-id", default=os.environ.get("BOTEX_EDGE_WORKSPACE_ID", "")
        )
        p_upgrade.add_argument(
            "--cloud-url",
            default="",
            help=(
                "Cloud HTTPS base URL (a wss:// edge URL is converted); "
                "default: derived from BOTEX_EDGE_SERVER"
            ),
        )
        p_upgrade.add_argument("--label", default="", help="Optional token label stored on Cloud")

        p_ws = cmd.add_parser(
            "workspaces",
            help="Manage the multi-workspace host registry used by 'botex edge --edge-daemon'",
        )
        p_ws_sub = p_ws.add_subparsers(dest="workspaces_command", required=True)
        p_ws_add = p_ws_sub.add_parser(
            "add", help="Register a workspace directory (enrolled unless --candidate)"
        )
        p_ws_add.add_argument("path", help="Workspace directory to register")
        p_ws_add.add_argument("--label", default="", help="Human-readable workspace label")
        p_ws_add.add_argument(
            "--workspace-id",
            default="",
            help="Explicit opaque workspace id (ws_...); generated when omitted",
        )
        p_ws_add.add_argument(
            "--candidate",
            action="store_true",
            help="Register as candidate instead of enrolled (stays inert until enrolled)",
        )
        p_ws_add.add_argument(
            "--local-admin",
            action="store_true",
            help="Allow locally-administered skills for this workspace",
        )
        p_ws_list = p_ws_sub.add_parser("list", help="List registered workspaces")
        p_ws_list.add_argument(
            "--include-disabled", action="store_true", help="Include disabled entries"
        )
        p_ws_remove = p_ws_sub.add_parser("remove", help="Remove a registered workspace")
        p_ws_remove.add_argument("--workspace-id", required=True)
        p_ws_discover = p_ws_sub.add_parser(
            "discover", help="Scan roots for project markers and register candidate workspaces"
        )
        p_ws_discover.add_argument(
            "roots", nargs="*", help="Directories to scan (default: current directory)"
        )
        ns = sub.parse_args(argv)

        if ns.command == "enroll":
            device_id = (ns.device_id or "").strip() or socket.gethostname()
            workspace_root = str(Path(ns.workspace).expanduser().resolve())
            workspace_id = (ns.workspace_id or "").strip() or Path(workspace_root).name
            raw_token = ""
            if ns.token_file:
                try:
                    raw_token = Path(ns.token_file).expanduser().read_text(encoding="utf-8").strip()
                except OSError as exc:
                    print(err(f"Cannot read --token-file: {exc.strerror or exc}"), file=sys.stderr)
                    sys.exit(2)
            elif not sys.stdin.isatty():
                raw_token = sys.stdin.read().strip()
            else:
                raw_token = getpass.getpass("Edge device token (btxd_...): ").strip()
            if not raw_token:
                print(
                    err("Empty token: pipe a btxd_ token, pass --token-file, or type one."),
                    file=sys.stderr,
                )
                sys.exit(2)
            try:
                res = save_edge_token(device_id, workspace_id, raw_token)
            except (OSError, ValueError) as exc:
                print(err(f"Failed to store edge token: {exc}"), file=sys.stderr)
                sys.exit(2)
            print(
                ok(
                    f"Stored edge credential for device={res['device_id']} "
                    f"workspace={res['workspace_id']} (jti={res.get('jti', '?')})"
                )
            )
            return

        if ns.command == "tokens" and ns.tokens_command == "upgrade":
            import urllib.error
            import urllib.request

            base_url = _edge_https_base_url(
                str(ns.cloud_url or "").strip() or os.environ.get("BOTEX_EDGE_SERVER", "")
            )
            if not base_url:
                print(
                    err(
                        "Cannot derive the Cloud base URL: pass --cloud-url https://<host> "
                        "or set BOTEX_EDGE_SERVER=wss://<host>/api/edge/ws."
                    ),
                    file=sys.stderr,
                )
                sys.exit(2)
            device_id = (ns.device_id or "").strip() or socket.gethostname()
            workspace_id = (ns.workspace_id or "").strip()
            if not workspace_id:
                print(
                    err("--workspace-id is required for 'botex edge tokens upgrade'."),
                    file=sys.stderr,
                )
                sys.exit(2)
            bearer = os.environ.get("BOTEX_ACCESS_TOKEN", "").strip()
            if not bearer:
                print(
                    err(
                        "Cloud auth operator token missing: export BOTEX_ACCESS_TOKEN "
                        "with the Cloud operator token (this command reads the environment only, "
                        "never .env)."
                    ),
                    file=sys.stderr,
                )
                sys.exit(2)
            cur_token = load_edge_token(device_id, workspace_id)
            replace_jti = extract_token_jti(cur_token) or None
            payload = json.dumps(
                {
                    "device_id": device_id,
                    "workspace_id": workspace_id,
                    "replace_jti": replace_jti,
                    "label": str(ns.label or "").strip(),
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                f"{base_url}/api/edge/tokens/upgrade",
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {bearer}",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                print(
                    err(
                        f"Token upgrade rejected by Cloud (HTTP {exc.code}); local token unchanged."
                    ),
                    file=sys.stderr,
                )
                sys.exit(1)
            except urllib.error.URLError as exc:
                print(err(f"Cannot reach the Cloud gateway: {exc.reason}"), file=sys.stderr)
                sys.exit(1)
            new_token = str(body.get("token", "") or "").strip() if isinstance(body, dict) else ""
            if not new_token.startswith("btxd_"):
                print(
                    err("Cloud response contained no valid edge token; local token unchanged."),
                    file=sys.stderr,
                )
                sys.exit(1)
            try:
                res = save_edge_token(device_id, workspace_id, new_token)
            except (OSError, ValueError) as exc:
                print(
                    err(f"Token upgraded on Cloud but storing it locally failed: {exc}"),
                    file=sys.stderr,
                )
                sys.exit(2)
            print(
                ok(
                    f"Edge token upgraded for device={device_id} workspace={workspace_id}: "
                    f"jti {replace_jti or '-'} -> {res.get('jti', '?')}"
                )
            )
            return

        if ns.command == "workspaces":
            if ns.workspaces_command == "add":
                root = str(Path(ns.path).expanduser().resolve())
                try:
                    entry = add_workspace(
                        root,
                        label=str(ns.label or "").strip(),
                        workspace_id=str(ns.workspace_id or "").strip(),
                        state="candidate" if ns.candidate else "enrolled",
                        daemon_mode=True,
                        local_admin=bool(ns.local_admin),
                    )
                except (OSError, ValueError) as exc:
                    print(err(f"Cannot add workspace: {exc}"), file=sys.stderr)
                    sys.exit(2)
                print(
                    ok(
                        f"Workspace added: id={entry['workspace_id']} "
                        f"label={entry['label'] or '-'} state={entry['state']}"
                    )
                )
                return

            if ns.workspaces_command == "list":
                items = list_workspaces(include_disabled=bool(ns.include_disabled))
                if not items:
                    print(
                        dim(
                            "No workspaces registered. Use 'botex edge workspaces add <path>' "
                            "or 'botex edge workspaces discover'."
                        )
                    )
                    return
                header = f"{'WORKSPACE_ID':<18} {'LABEL':<24} {'STATE':<10} SOURCE"
                print(title(header))
                for ws in items:
                    print(
                        f"{ws.get('workspace_id', '?'):<18} {(ws.get('label') or '-'):<24} "
                        f"{ws.get('state', '?'):<10} {ws.get('source', '?')}"
                    )
                return

            if ns.workspaces_command == "remove":
                if remove_workspace(str(ns.workspace_id).strip()):
                    print(ok(f"Removed workspace {ns.workspace_id}"))
                else:
                    print(dim(f"No workspace registered with id {ns.workspace_id}"))
                return

            roots = [str(Path(r).expanduser().resolve()) for r in (ns.roots or [])]
            found = discover_candidate_workspaces(roots or [str(Path.cwd())])
            if not found:
                print(dim("No new candidate workspaces discovered."))
                return
            for ws in found:
                print(
                    ok(
                        f"Discovered candidate workspace: id={ws['workspace_id']} "
                        f"label={ws['label']} state={ws['state']}"
                    )
                )
            return

        if ns.command == "tokens" and ns.tokens_command == "list":
            items = list_edge_credentials()
            if not items:
                print(dim("No stored edge credentials. Use 'botex edge enroll' to add one."))
                return
            header = f"{'DEVICE':<28} {'WORKSPACE':<28} {'JTI':<20} UPDATED"
            print(title(header))
            for it in items:
                print(
                    f"{it.get('device_id', '?'):<28} {it.get('workspace_id', '?'):<28} "
                    f"{it.get('jti', '?'):<20} {it.get('updated_at', '?')}"
                )
            return

        try:
            removed = delete_edge_token(ns.device_id, ns.workspace_id)
        except ValueError as exc:
            print(err(f"Invalid credential identifier: {exc}"), file=sys.stderr)
            sys.exit(2)
        if removed:
            print(
                ok(f"Removed edge credential for device={ns.device_id} workspace={ns.workspace_id}")
            )
        else:
            print(
                dim(
                    f"No stored edge credential for device={ns.device_id} workspace={ns.workspace_id}"
                )
            )
        return

    parser = argparse.ArgumentParser(
        prog="botex edge",
        description=(
            "Run the thin edge runner: an outbound WSS bridge that lets BoteX "
            "Cloud execute workspace tools on this device (no inbound port)."
        ),
        epilog=(
            "Use 'botex edge enroll' to store device tokens in the isolated credential store; "
            "run 'botex setup' for full Cloud MCP + Edge instructions."
        ),
    )
    parser.add_argument(
        "--server",
        default=os.environ.get("BOTEX_EDGE_SERVER", ""),
        help="Cloud gateway WSS URL, e.g. wss://<cloud-host>/api/edge/ws (default: BOTEX_EDGE_SERVER)",
    )
    parser.add_argument(
        "--workspace",
        "-w",
        default=".",
        help="Workspace dir exposed to the cloud (default: .)",
    )
    parser.add_argument(
        "--workspace-id",
        default=os.environ.get("BOTEX_EDGE_WORKSPACE_ID", ""),
        help="Logical workspace ID registered on the gateway (default: BOTEX_EDGE_WORKSPACE_ID or folder name)",
    )
    parser.add_argument(
        "--device-id",
        default=os.environ.get("BOTEX_EDGE_DEVICE_ID", ""),
        help="Device identifier (default: BOTEX_EDGE_DEVICE_ID or hostname)",
    )
    parser.add_argument(
        "--token",
        default="",
        help="Device bearer token (default: BOTEX_EDGE_TOKEN from env/.env; never logged)",
    )
    parser.add_argument(
        "--token-file",
        default="",
        help="Read the device token from a 0600 file instead of argv/env (avoids process-list leaks)",
    )
    parser.add_argument(
        "--allow-exec",
        action="store_true",
        help="Raise the local ceiling to permit run_command (exec policy from edge_caps.json/config)",
    )
    parser.add_argument(
        "--allow-destructive",
        action="store_true",
        help="Raise the local ceiling to permit delete_file/move_file",
    )
    parser.add_argument(
        "--allow-edge-verify",
        action="store_true",
        help="Opt in to remote edge_verify/edge_rollback (RCE-equivalent on mutating tasks; requires --verify-allowlist or edge_caps.json)",
    )
    parser.add_argument(
        "--verify-allowlist",
        action="append",
        default=[],
        help="Repeatable token-prefix command allowed for edge_verify (empty by default)",
    )
    parser.add_argument(
        "--verify-timeout-ceiling",
        type=int,
        default=None,
        help="Host-local hard timeout ceiling in seconds for edge_verify (1..900, default 120)",
    )
    parser.add_argument(
        "--edge-daemon",
        action="store_true",
        help="Attach to an existing local edge daemon or spawn one with 127.0.0.1 loopback IPC",
    )
    parser.add_argument(
        "--loopback-port",
        type=int,
        default=None,
        help="Optional 127.0.0.1 loopback IPC port (0 = dynamic ephemeral port; disabled unless set or --edge-daemon)",
    )
    args = parser.parse_args(argv)

    server_url = str(args.server or "").strip()
    if not server_url:
        print(
            err(
                "Edge server URL required: pass --server wss://<cloud-host>/api/edge/ws "
                "or set BOTEX_EDGE_SERVER (run 'botex setup' for details)."
            ),
            file=sys.stderr,
        )
        sys.exit(2)

    import urllib.parse

    parsed_edge = urllib.parse.urlparse(server_url)
    if parsed_edge.scheme == "ws" and parsed_edge.hostname not in ("127.0.0.1", "localhost", "::1"):
        print(
            err("Refusing plaintext ws:// edge server for non-loopback host; use wss://."),
            file=sys.stderr,
        )
        sys.exit(2)

    if getattr(args, "edge_daemon", False):
        from botex.edge.workspaces import list_workspaces

        enrolled = [ws for ws in list_workspaces() if ws.get("state") == "enrolled"]
        if enrolled:
            _run_edge_host_daemon(
                server_url,
                int(args.loopback_port) if args.loopback_port is not None else 0,
                allow_exec=bool(args.allow_exec),
                allow_destructive=bool(args.allow_destructive),
                allow_edge_verify=bool(args.allow_edge_verify),
                verify_allowlist=list(args.verify_allowlist or []),
                verify_timeout_ceiling_s=args.verify_timeout_ceiling,
            )
            return
        # No enrolled entries in the host registry: fall through to the legacy
        # single-workspace --edge-daemon flow (attach_or_spawn_edge_daemon + EdgeRunner).

    workspace_root = str(Path(args.workspace).expanduser().resolve())
    device_id = args.device_id or socket.gethostname()
    workspace_id = args.workspace_id or Path(workspace_root).name

    from botex.edge.credentials import resolve_edge_token

    if args.token:
        print(
            dim(
                "Warning: --token exposes credentials in process lists; "
                "prefer 'botex edge enroll' or --token-file."
            ),
            file=sys.stderr,
        )

    try:
        token, _token_source = resolve_edge_token(
            device_id,
            workspace_id,
            cli_token=args.token,
            token_file=args.token_file,
            env_token=process_env_token,
        )
    except (OSError, ValueError) as exc:
        print(err(f"Cannot resolve edge token: {exc}"), file=sys.stderr)
        sys.exit(2)
    if not token and not str(args.token_file or "").strip():
        token = os.environ.get("BOTEX_EDGE_TOKEN", "").strip()
    if not token:
        print(
            err(
                "Edge token required: run 'botex edge enroll --device-id <id> "
                "--workspace-id <id>' to store one interactively, or pass "
                "--token-file / set BOTEX_EDGE_TOKEN for CI (run 'botex setup' for details)."
            ),
            file=sys.stderr,
        )
        sys.exit(2)
    caps = EdgeCapabilities.load(workspace_root)
    if args.allow_exec:
        caps.allow_exec = True
        caps.allowed_tools = caps.allowed_tools | {"run_command"}
    if args.allow_destructive:
        caps.allow_destructive = True
        caps.allowed_tools = caps.allowed_tools | {"delete_file", "move_file"}
    if args.allow_edge_verify:
        caps.allow_edge_verify = True
        caps.allowed_tools = caps.allowed_tools | {"edge_verify", "edge_rollback"}
    if args.verify_allowlist:
        caps.verify_allowlist = [
            str(x).strip() for x in args.verify_allowlist if str(x or "").strip()
        ]
    if args.verify_timeout_ceiling is not None:
        caps.verify_timeout_ceiling_s = max(1, min(900, int(args.verify_timeout_ceiling)))

    runner = EdgeRunner(
        args.server,
        token=token,
        device_id=device_id,
        workspace_id=workspace_id,
        workspace_root=workspace_root,
        caps=caps,
    )
    daemon_lock = None
    if getattr(args, "edge_daemon", False):
        from botex.edge.runner import attach_or_spawn_edge_daemon

        attach_res = attach_or_spawn_edge_daemon(
            loopback_port=int(args.loopback_port) if args.loopback_port is not None else 0
        )
        if attach_res.get("mode") == "attached":
            print(
                ok(
                    f"Attached to existing BoteX edge daemon "
                    f"(pid={attach_res.get('pid')}, port={attach_res.get('port')})"
                )
            )
            return
        if not attach_res.get("ok"):
            # Fail closed: without the singleton lock a second runner would fight
            # the live daemon (or a spawn that never became healthy); never fall
            # through lockless.
            mode = str(attach_res.get("mode") or "unavailable")
            print(
                err(
                    f"BoteX edge daemon is not available (mode={mode}); "
                    "refusing to start a second runner without the singleton lock."
                ),
                file=sys.stderr,
            )
            sys.exit(1)
        daemon_lock = attach_res.get("lock")

    print(
        title(
            f"BoteX edge → {args.server} | workspace={workspace_root} "
            f"(id={runner.workspace_id}) device={runner.device_id}"
        )
    )

    async def _run_edge_main() -> None:
        want_loopback = getattr(args, "edge_daemon", False) or (
            getattr(args, "loopback_port", None) is not None
        )
        if want_loopback and hasattr(runner, "start_loopback_ipc"):
            lb_port = int(args.loopback_port) if args.loopback_port is not None else 0
            await runner.start_loopback_ipc(port=lb_port)
        try:
            await runner.run_forever()
        finally:
            if hasattr(runner, "stop_loopback_ipc"):
                await runner.stop_loopback_ipc()

    try:
        asyncio.run(_run_edge_main())
    except KeyboardInterrupt:
        runner.stop()
    finally:
        if daemon_lock is not None:
            try:
                daemon_lock.release()
            except Exception:
                pass


class _UrllibSyncResponse:
    def __init__(self, status_code: int, body: bytes) -> None:
        self.status_code = status_code
        self._body = body

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> Any:
        return json.loads(self._body.decode("utf-8"))


_MAX_SYNC_RESPONSE_BYTES = 1_048_576


class _UrllibSyncClient:
    def __init__(self, timeout: float = 10.0) -> None:
        self._timeout = timeout

    def get(self, url: str, headers: Optional[dict[str, str]] = None) -> _UrllibSyncResponse:
        import urllib.error
        import urllib.parse
        import urllib.request

        class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, hdrs, newurl):
                new_req = super().redirect_request(req, fp, code, msg, hdrs, newurl)
                if new_req is None:
                    return None
                old_p = urllib.parse.urlparse(req.full_url)
                new_p = urllib.parse.urlparse(new_req.full_url)
                if (old_p.scheme, old_p.netloc) != (new_p.scheme, new_p.netloc):
                    new_req.remove_header("Authorization")
                return new_req

        opener = urllib.request.build_opener(_SafeRedirectHandler())
        req = urllib.request.Request(url, headers=headers or {}, method="GET")
        try:
            with opener.open(req, timeout=self._timeout) as resp:
                return _UrllibSyncResponse(int(resp.status), resp.read(_MAX_SYNC_RESPONSE_BYTES))
        except urllib.error.HTTPError as exc:
            body = exc.read(_MAX_SYNC_RESPONSE_BYTES) if hasattr(exc, "read") else b""
            return _UrllibSyncResponse(int(exc.code), body)

    def close(self) -> None:
        pass


def sync_bot_briefs(
    base_url: str = "",
    *,
    on_startup: bool = False,
    briefs_dir: Optional[Path] = None,
    client: Optional[Any] = None,
) -> dict[str, Any]:
    """Sync Cloud Soul bot briefs into the edge fast-cache (ETag/304 aware).

    Base URL precedence: ``base_url`` arg > ``BOTEX_CLOUD_URL`` env > config
    ``cloud.url``. An injectable ``client`` (e.g. FastAPI ``TestClient``) makes
    the sync offline-testable. With ``on_startup=True`` network failures still
    return a graceful ``{"ok": False}`` — the caller decides the exit code.
    """
    url = str(base_url or "").strip() or os.environ.get("BOTEX_CLOUD_URL", "").strip()
    if not url:
        url = str((load_config().get("cloud") or {}).get("url") or "").strip()
    try:
        from botex.edge.runner import (
            get_local_bot_briefs_dir,
            read_local_bot_briefs,
            write_local_bot_brief,
        )
    except Exception as exc:
        return {
            "ok": False,
            "error": "EDGE_HELPERS_UNAVAILABLE",
            "detail": coerce_text(mask_secrets(str(exc))),
        }
    local_etags: dict[str, str] = {}
    try:
        for lb in read_local_bot_briefs(briefs_dir=briefs_dir):
            slug = str(lb.get("slug") or "")
            etag = str(lb.get("etag") or "")
            if slug and etag:
                local_etags[slug] = etag
    except Exception:
        pass
    if not url:
        return {
            "ok": False,
            "error": "NO_CLOUD_URL",
            "on_startup": bool(on_startup),
            "updated": 0,
            "skipped_304": 0,
            "bots": 0,
        }
    from urllib.parse import urlparse

    if urlparse(url).scheme not in ("http", "https"):
        return {
            "ok": False,
            "error": "INVALID_CLOUD_URL",
            "on_startup": bool(on_startup),
            "updated": 0,
            "skipped_304": 0,
            "bots": 0,
        }
    owns_client = client is None
    http = client if client is not None else _UrllibSyncClient(timeout=10.0)
    auth_token = (
        os.environ.get("BOTEX_CLOUD_TOKEN", "").strip()
        or str((load_config().get("cloud") or {}).get("token") or "").strip()
    )
    base_headers: dict[str, str] = {"Authorization": f"Bearer {auth_token}"} if auth_token else {}
    updated = skipped = removed = 0
    bots: list[dict[str, Any]] = []
    target_dir = get_local_bot_briefs_dir(briefs_dir)
    try:
        root = url.rstrip("/")
        res = http.get(f"{root}/api/bots", headers=base_headers)
        res.raise_for_status()
        data = res.json()
        all_bots = data.get("bots") or []
        for b in all_bots:
            slug = str(b.get("slug") or "")
            if not slug or slug != sanitize_identifier(slug):
                continue
            b_status = str(b.get("status") or "active").strip().lower()
            if b_status != "active":
                stale_file = target_dir / f"{slug}.md"
                if stale_file.is_file():
                    stale_file.unlink(missing_ok=True)
                    removed += 1
                continue
            bots.append(b)
        for b in bots:
            slug = str(b.get("slug") or "")
            headers = dict(base_headers)
            local_etag = local_etags.get(slug)
            if local_etag:
                headers["If-None-Match"] = f'"{local_etag}"'
            r = http.get(f"{root}/api/bots/{slug}/brief", headers=headers)
            if r.status_code == 304:
                skipped += 1
                continue
            if r.status_code != 200:
                continue
            payload = r.json()
            try:
                epoch_val = int(payload.get("fencing_epoch") or 0)
            except (TypeError, ValueError):
                epoch_val = 0
            write_local_bot_brief(
                slug,
                namespace=str(payload.get("namespace") or b.get("namespace") or ""),
                role_desc=str(payload.get("role_desc") or b.get("role_desc") or ""),
                etag=str(payload.get("etag") or ""),
                fencing_epoch=epoch_val,
                content=str(payload.get("content") or ""),
                updated_at=str(payload.get("updated_at") or ""),
                briefs_dir=briefs_dir,
            )
            updated += 1
        return {
            "ok": True,
            "base_url": url,
            "bots": len(bots),
            "updated": updated,
            "skipped_304": skipped,
            "removed": removed,
        }
    except Exception as exc:
        return {
            "ok": False,
            "error": "SYNC_FAILED",
            "detail": coerce_text(mask_secrets(str(exc))),
            "on_startup": bool(on_startup),
            "updated": updated,
            "skipped_304": skipped,
            "removed": removed,
        }
    finally:
        if owns_client and http is not None:
            try:
                http.close()
            except Exception:
                pass


def _cli_bots(argv: list[str]) -> None:
    """CLI dispatcher for Tethered Bots ops (brief sync into the fast-cache)."""
    import argparse

    parser = argparse.ArgumentParser(prog="botex bots", description="Tethered Bots operations.")
    sub = parser.add_subparsers(dest="cmd")
    sync_p = sub.add_parser("sync", help="Sync bot briefs from Cloud into the local fast-cache")
    sync_p.add_argument(
        "--url",
        default="",
        help="Cloud gateway base URL (default: BOTEX_CLOUD_URL or config cloud.url)",
    )
    sync_p.add_argument(
        "--on-startup",
        action="store_true",
        help="Never fail the process — exit 0 even on network errors",
    )
    args = parser.parse_args(argv)
    if args.cmd != "sync":
        parser.print_help()
        sys.exit(2)
    res = sync_bot_briefs(base_url=str(args.url or ""), on_startup=bool(args.on_startup))
    if res.get("ok"):
        print(
            ok(
                f"bots sync: {res['updated']} updated, "
                f"{res['skipped_304']} unchanged (304), {res['bots']} bots"
            )
        )
        sys.exit(0)
    print(
        err(f"bots sync failed: {res.get('error') or 'unknown'} {res.get('detail') or ''}"),
        file=sys.stderr,
    )
    sys.exit(0 if args.on_startup else 1)


_CATALOG_DRIFT_REPORT_PATH: Optional[Path] = None  # None = default .botex/catalog_drift.json


def _catalog_drift_report_path() -> Path:
    if _CATALOG_DRIFT_REPORT_PATH is not None:
        return Path(_CATALOG_DRIFT_REPORT_PATH)
    from botex.ops import maintenance as _maintenance

    return _maintenance.catalog_drift_report_path()


def _load_cached_catalogs(
    provider_names: list[str],
    providers_cfg: dict[str, Any],
    cache_file: Path,
) -> dict[str, dict[str, Any]]:
    """Thin compatibility wrapper — implementation lives in botex.ops.maintenance."""
    from botex.ops import maintenance as _maintenance

    return _maintenance.load_cached_catalogs(provider_names, providers_cfg, cache_file)


def _run_catalog_drift_sync(cfg: dict[str, Any]) -> dict[str, Any]:
    """Thin compatibility wrapper — implementation lives in botex.ops.maintenance.

    Passes the legacy test-hook override when set so existing night-pulse
    callers and tests keep their semantics."""
    from botex.ops import maintenance as _maintenance

    override = Path(_CATALOG_DRIFT_REPORT_PATH) if _CATALOG_DRIFT_REPORT_PATH is not None else None
    return _maintenance.run_catalog_drift_sync(cfg, report_path=override)


def _execute_night_pulse_cycle(
    *,
    base_url: str = "",
    origin_repo: Optional[Path | str] = None,
    worktree_root: Optional[Path | str] = None,
    verify_jobs: Optional[list[dict[str, Any]]] = None,
    fence_jobs: Optional[list[dict[str, Any]]] = None,
    client: Optional[Any] = None,
    briefs_dir: Optional[Path] = None,
    ledger_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    from botex.core.swarm_store import get_active_leases, get_swarm_store_conn
    from botex.edge.host_os_driver import default_swarm_home, fence_local_epoch
    from botex.edge.verify_gate import run_external_verify

    resolved_url = (
        str(base_url or "").strip()
        or os.environ.get("BOTEX_CLOUD_URL", "").strip()
        or str((load_config().get("cloud") or {}).get("url") or "").strip()
    )
    if resolved_url or client is not None:
        sync_res = sync_bot_briefs(
            base_url=resolved_url,
            on_startup=True,
            briefs_dir=briefs_dir,
            client=client,
        )
    else:
        sync_res = {"ok": True, "skipped": True, "reason": "NO_CLOUD_URL"}

    leases = get_active_leases()
    wt_root = (
        Path(worktree_root).expanduser().resolve()
        if worktree_root is not None
        else (default_swarm_home() / "worktrees")
    )
    repo_path = Path(origin_repo).expanduser().resolve() if origin_repo is not None else Path.cwd()

    fenced_results: list[dict[str, Any]] = []
    seen_fences: set[tuple[str, int]] = set()

    for job in fence_jobs or []:
        oid = str(job.get("order_id") or "")
        ep = int(job.get("epoch") or 0)
        j_repo = job.get("origin_repo", repo_path)
        j_wt = job.get("wt_path") or (wt_root / f"{oid}_e{ep}")
        fenced_results.append(
            fence_local_epoch(
                oid,
                ep,
                j_repo,
                j_wt,
                job_guard=job.get("job_guard"),
            )
        )
        seen_fences.add((oid, ep))

    conn = get_swarm_store_conn()
    fenced_rows = conn.execute(
        "SELECT order_id, epoch FROM work_orders WHERE status = 'FENCED';"
    ).fetchall()
    for row in fenced_rows:
        oid = str(row["order_id"] or "")
        ep = int(row["epoch"] or 0)
        candidates = {ep}
        if ep > 0:
            candidates.add(ep - 1)
        if oid:
            prefix = f"{oid}_e"
            try:
                for wt_dir in wt_root.iterdir():
                    if not wt_dir.name.startswith(prefix):
                        continue
                    suffix = wt_dir.name[len(prefix) :]
                    if suffix.isdigit() and int(suffix) <= ep:
                        candidates.add(int(suffix))
            except OSError:
                pass
        for cand_ep in sorted(candidates):
            if (oid, cand_ep) in seen_fences:
                continue
            cand_wt = wt_root / f"{oid}_e{cand_ep}"
            if cand_wt.exists():
                fenced_results.append(fence_local_epoch(oid, cand_ep, repo_path, cand_wt))
                seen_fences.add((oid, cand_ep))

    verified_results: list[dict[str, Any]] = []
    for vjob in verify_jobs or []:
        verified_results.append(
            run_external_verify(
                vjob.get("origin_repo", repo_path),
                vjob["wt_path"],
                vjob["verify_command"],
                order_id=str(vjob.get("order_id") or ""),
                epoch=int(vjob.get("epoch") or 0),
                diff_text=vjob.get("diff_text"),
                changed_files=vjob.get("changed_files"),
                allow_test_mutation=bool(vjob.get("allow_test_mutation", False)),
                ledger_path=vjob.get("ledger_path", ledger_path),
            )
        )

    catalog_drift: dict[str, Any] = {"status": "skipped"}
    try:
        catalog_drift = _run_catalog_drift_sync(load_config())
    except Exception as exc:
        sys.stderr.write("[BoteX] catalog drift sync error\n")
        catalog_drift = {"status": "error", "error": type(exc).__name__}

    # Plan 059: rebuild the dynamic model-candidate snapshot from fresh
    # catalog/drift data. Fully isolated — a sync failure can never take the
    # night-pulse cycle down with it.
    dyn_res: dict[str, Any] = {"status": "skipped"}
    try:
        from botex.ops import maintenance as _maintenance

        dyn_res = _maintenance.run_dynamic_candidates_sync(
            load_config(), drift_report=catalog_drift
        )
    except Exception as exc:
        sys.stderr.write("[BoteX] dynamic candidates sync error\n")
        dyn_res = {"status": "error", "error": type(exc).__name__}

    return {
        "sync": sync_res,
        "active_leases": len(leases),
        "leases": leases,
        "fenced": fenced_results,
        "verified": verified_results,
        "catalog_sync": catalog_drift.get("sync") or {},
        "catalog_drift": catalog_drift,
        "dynamic_candidates": dyn_res,
    }


def run_night_pulse(
    *,
    base_url: str = "",
    once: bool = True,
    interval_s: float = 60.0,
    max_cycles: Optional[int] = None,
    lock_path: Optional[Path | str] = None,
    origin_repo: Optional[Path | str] = None,
    worktree_root: Optional[Path | str] = None,
    verify_jobs: Optional[list[dict[str, Any]]] = None,
    fence_jobs: Optional[list[dict[str, Any]]] = None,
    client: Optional[Any] = None,
    briefs_dir: Optional[Path] = None,
    ledger_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Run single-instance Night-Pulse sync, epoch fencing, and external verification."""
    import time

    from botex.edge.host_os_driver import SingleInstanceLock, SingleInstanceLockError

    lock = SingleInstanceLock(lock_path)
    try:
        lock.__enter__()
    except SingleInstanceLockError as exc:
        return {
            "ok": False,
            "error": "LOCK_HELD",
            "detail": coerce_text(mask_secrets(str(exc))),
            "cycles": 0,
        }

    cycles = 0
    last_cycle: dict[str, Any] = {}
    try:
        while True:
            cycles += 1
            last_cycle = _execute_night_pulse_cycle(
                base_url=base_url,
                origin_repo=origin_repo,
                worktree_root=worktree_root,
                verify_jobs=verify_jobs,
                fence_jobs=fence_jobs,
                client=client,
                briefs_dir=briefs_dir,
                ledger_path=ledger_path,
            )
            if once or (max_cycles is not None and cycles >= max_cycles):
                break
            time.sleep(max(0.1, float(interval_s)))
    except KeyboardInterrupt:
        pass
    finally:
        lock.release()

    return {"ok": True, "cycles": cycles, **last_cycle}


def _cli_night_pulse(argv: list[str]) -> None:
    """CLI handler for ``botex night-pulse [--once]``."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="botex night-pulse",
        description="Synchronize host leases, fence stale epochs, and execute pending verify checks.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Execute a single Night-Pulse cycle and exit",
    )
    parser.add_argument(
        "--url",
        default="",
        help="Cloud gateway base URL (default: BOTEX_CLOUD_URL or config cloud.url)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=60.0,
        help="Poll interval in seconds when running continuously (default: 60)",
    )
    parser.add_argument(
        "--workspace",
        "-w",
        default=".",
        help="Origin repository directory (default: cwd)",
    )
    parser.add_argument(
        "--worktree-root",
        default="",
        help="Override epoch worktree root directory",
    )
    parser.add_argument(
        "--lock-path",
        default="",
        help="Override single-instance lock file path",
    )
    args = parser.parse_args(argv)
    res = run_night_pulse(
        base_url=str(args.url or ""),
        once=bool(args.once),
        interval_s=float(args.interval),
        lock_path=args.lock_path or None,
        origin_repo=args.workspace or ".",
        worktree_root=args.worktree_root or None,
    )
    if res.get("ok"):
        print(
            ok(
                f"night-pulse: {res['cycles']} cycle(s), "
                f"{res.get('active_leases', 0)} active lease(s), "
                f"{len(res.get('fenced') or [])} fenced, "
                f"{len(res.get('verified') or [])} verified"
            )
        )
        sys.exit(0)
    print(
        err(f"night-pulse failed: {res.get('error') or 'unknown'} {res.get('detail') or ''}"),
        file=sys.stderr,
    )
    sys.exit(1)


def _cli_unfreeze_workspace(argv: list[str]) -> None:
    """CLI handler for ``botex unfreeze-workspace [freeze_id|--list]``."""
    import argparse

    from botex.core import swarm_store

    parser = argparse.ArgumentParser(
        prog="botex unfreeze-workspace",
        description="List or release durable workspace freezes (WS4).",
    )
    parser.add_argument(
        "freeze_id",
        nargs="?",
        default="",
        help="freeze_id to release (see --list)",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List active workspace freezes and exit",
    )
    args = parser.parse_args(argv)
    if args.list or not args.freeze_id:
        freezes = swarm_store.list_workspace_freezes()
        if not freezes:
            print(ok("No active workspace freezes."))
            sys.exit(0)
        for rec in freezes:
            print(
                "{}  {}  task={}  reason={}  created={}".format(
                    rec.get("freeze_id"),
                    rec.get("workspace_key"),
                    rec.get("task_id"),
                    rec.get("reason"),
                    rec.get("created_at"),
                )
            )
        sys.exit(0)
    rec = swarm_store.unfreeze_workspace(args.freeze_id)
    if rec is None:
        print(
            err(f"No active freeze with id '{args.freeze_id}' (try --list)."),
            file=sys.stderr,
        )
        sys.exit(1)
    print(ok(f"Unfroze workspace '{rec.get('workspace_key')}' (freeze {args.freeze_id})."))
    sys.exit(0)


def _cli_maintenance(argv: list[str]) -> None:
    """Run L2 maintenance jobs manually — local parity for the VPS
    ``botex-maintenance.timer`` (Windows dev has no systemd)."""
    import argparse
    import json

    from botex.ops import maintenance

    parser = argparse.ArgumentParser(
        prog="botex maintenance",
        description="Run background maintenance jobs (provider warmup, session sweep, id repair).",
    )
    parser.add_argument(
        "job",
        nargs="?",
        default="all",
        choices=["all", "warm", "sweep", "repair", "rotate", "links"],
        help="Job to run (default: all)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="With 'links': apply high-confidence dead-link repairs (default: suggest only)",
    )
    parser.add_argument("--workspace", "-w", default=".", help="Workspace dir (default: cwd)")
    args = parser.parse_args(argv)

    results: dict = {}
    if args.job in ("all", "warm"):
        results["warm_provider_metadata"] = maintenance.warm_provider_metadata(args.workspace)
    if args.job in ("all", "sweep"):
        results["sweep_empty_chat_sessions"] = maintenance.sweep_empty_chat_sessions(args.workspace)
    if args.job in ("all", "repair"):
        results["repair_frontmatter_ids"] = maintenance.repair_frontmatter_ids(args.workspace)
    if args.job in ("all", "rotate"):
        results["rotate_analytics_ledger"] = maintenance.rotate_analytics_ledger(args.workspace)
    if args.job in ("all", "links"):
        results["repair_dead_links"] = maintenance.repair_dead_links(
            args.workspace, apply=args.apply and args.job == "links"
        )
    print(json.dumps(results, indent=2, default=str))


def _repl(argv):
    import argparse

    parser = argparse.ArgumentParser(prog="botex repl", description="Interactive BoteX task loop.")
    parser.add_argument(
        "--workspace",
        "-w",
        default="",
        help="Project working directory (default: engine.default_workspace, else cwd)",
    )
    parser.add_argument(
        "--profile", default="default", help="Model profile (default/coding/auto-beta)"
    )
    parser.add_argument(
        "--provider",
        default="",
        help="API provider (openrouter/openrouter-free/nvidia/google/ollama/groq/cloudflare; empty = config default)",
    )
    parser.add_argument(
        "--mode",
        default="",
        help="Capability preset (readonly/edit/destructive/full; empty = config)",
    )
    parser.add_argument(
        "--recipe",
        default="",
        help="Operational persona / recipe workflow prompt (planner, reviewer, ...)",
    )
    parser.add_argument("--model", default="", help="Explicit provider model (overrides profile)")
    parser.add_argument("--max-turns", type=int, default=0, help="Step limit (0 = config value)")
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=0,
        help="Per-turn completion cap (0 = config; reasoning models need ~8000+)",
    )
    parser.add_argument(
        "--max-duration", type=int, default=0, help="Wall-clock limit in seconds (0 = config)"
    )
    parser.add_argument(
        "--allow-non-zdr",
        action="store_true",
        help="Relaxes Zero Data Retention for this session (needed for :free models; provider may log/train on prompts)",
    )
    args = parser.parse_args(argv)
    args.workspace, ws_source = _resolve_workspace_abs(args.workspace)

    print(title("BoteX REPL") + " — " + t("repl.banner") + " " + dim("(" + t("repl.banner2") + ")"))
    print(
        f"{accent(t('ws.label'))} {args.workspace} {dim('(' + ws_source + ')')} | {accent('Provider:')} "
        f"{args.provider or 'default'} | {accent('Profile:')} {args.profile} "
        f"| {accent('Mode:')} {args.mode or 'default'}"
        + (f" | {accent('Recipe:')} {args.recipe}" if args.recipe else "")
    )
    _warn_if_harness(args.workspace)
    prompt_session = _get_prompt_toolkit_session()
    while True:
        try:
            task = _prompt_line(prompt_session, accent("botex> ")).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not task:
            continue
        task = _normalize_cli_style(task)
        if task.lower() in ("exit", "quit"):
            break
        if task.lower() in ("help", "?"):
            _print_repl_help()
            continue
        low = task.lower()
        if low in ("workspace", "cd") or low.startswith(("workspace ", "cd ")):
            _repl_workspace(args, task.split(None, 1)[1] if " " in task else "")
            continue
        if low == "mode" or low.startswith("mode "):
            new_mode = low.split(None, 1)[1].strip() if " " in low else ""
            if new_mode:
                args.mode = new_mode
            print(f"{accent(t('repl.mode_set'))} {args.mode or t('repl.mode_default')}")
            continue
        if _try_local_command(task, workspace=args.workspace):
            continue
        try:
            res = asyncio.run(
                run_botex_task(
                    task=task,
                    workspace_dir=args.workspace,
                    model=args.model,
                    profile=args.profile,
                    provider=args.provider,
                    mode=args.mode,
                    recipe=args.recipe,
                    max_turns=args.max_turns or None,
                    max_tokens=args.max_tokens or None,
                    max_duration_s=args.max_duration or None,
                    allow_non_zdr=True if args.allow_non_zdr else None,
                    confirm_fn=_interactive_confirm,
                )
            )
        except KeyboardInterrupt:
            print(warn("\n" + t("repl.interrupted")))
            continue
        except Exception as e:
            print(err(f"{t('repl.failure')} {e}"))
            continue
        status_str = ok(t("repl.success")) if res.get("ok") else err(t("repl.failure"))
        print(
            f"{status_str} {res.get('status')} | {t('repl.cost')} ${res.get('cost_usd', 0.0):.5f} USD"
            f" | {accent(t('ws.label'))} {args.workspace}"
        )
        print(res.get("summary") or res.get("message", ""))


def main():
    init_language(load_config().get("ui", {}).get("language", "auto"))
    if len(sys.argv) > 1 and sys.argv[1] == "repl":
        _repl(sys.argv[2:])
    elif len(sys.argv) > 1 and sys.argv[1] == "run":
        import argparse

        parser = argparse.ArgumentParser(
            prog="server.py run",
            description="Runs a BoteX task directly from the CLI (no MCP client).",
        )
        parser.add_argument("task", help="Description of the task to perform")
        parser.add_argument(
            "--files", nargs="*", default=[], help="Primary files affected by the task"
        )
        parser.add_argument(
            "--workspace",
            "-w",
            default="",
            help="Project working directory (default: engine.default_workspace, else cwd)",
        )
        parser.add_argument(
            "--model", default="", help="Explicit provider model (overrides profile)"
        )
        parser.add_argument(
            "--profile",
            default="default",
            help="Model profile from botex.config.json (default/coding/auto-beta)",
        )
        parser.add_argument(
            "--provider",
            default="",
            help="API provider (openrouter/openrouter-free/nvidia/google/ollama/groq/cloudflare; empty = config default)",
        )
        parser.add_argument(
            "--mode",
            default="",
            help="Capability preset (readonly/edit/destructive/full; empty = config)",
        )
        parser.add_argument(
            "--recipe",
            default="",
            help="Operational persona / recipe workflow prompt (planner, reviewer, ...)",
        )
        parser.add_argument(
            "--max-turns", type=int, default=0, help="Step limit (0 = config value)"
        )
        parser.add_argument(
            "--max-tokens",
            type=int,
            default=0,
            help="Per-turn completion cap (0 = config; reasoning models need ~8000+)",
        )
        parser.add_argument(
            "--max-duration", type=int, default=0, help="Wall-clock limit in seconds (0 = config)"
        )
        parser.add_argument(
            "--budget",
            type=float,
            default=-1.0,
            help="Daily USD limit (negative = config, 0 = none)",
        )
        parser.add_argument(
            "--api-key", default="", help="Provider API key per-call (overrides env/.env/config)"
        )
        parser.add_argument(
            "--allow-destructive",
            action="store_true",
            help="Authorizes delete_file/move_file without prompting (without it, on an interactive terminal the agent asks per operation)",
        )
        parser.add_argument(
            "--allow-exec",
            action="store_true",
            help="Authorizes run_command without prompting (requires exec.enabled=true in config; THIS IS NOT A SANDBOX)",
        )
        parser.add_argument(
            "--allow-git-read",
            action="store_true",
            help="Authorizes run_command narrowed to read-only git verbs (requires exec.enabled=true in config)",
        )
        parser.add_argument(
            "--allow-net",
            action="store_true",
            help="Authorizes read_url for configured public hosts",
        )
        parser.add_argument(
            "--net-host",
            action="append",
            default=[],
            help="Authorize a public host for this run (repeatable)",
        )
        parser.add_argument(
            "--net-url",
            action="append",
            default=[],
            help="Authorize an exact public URL or trailing-slash subtree (repeatable)",
        )
        parser.add_argument("--output-path", default="", help="Required output file")
        parser.add_argument(
            "--verify-command", default="", help="Allowlisted command required to pass after writes"
        )
        parser.add_argument(
            "--allow-non-zdr",
            action="store_true",
            help="Relaxes Zero Data Retention for this run (needed for :free models; provider may log/train on prompts)",
        )
        parser.add_argument(
            "--allow-expensive-model",
            action="store_true",
            help="Authorize running a model that exceeds pricing.max_*_per_mtok caps",
        )
        parser.add_argument(
            "--approval-policy",
            choices=["none", "high_risk", "mutations", "all_risky"],
            default="",
            help="Operator approval policy (none, high_risk, mutations, all_risky)",
        )
        args = parser.parse_args(sys.argv[2:])

        # Destructive ops: pre-authorized via flag/config, or gated per-op by an
        # interactive prompt when attached to a real terminal. In non-interactive
        # contexts (pipes, CI) without the flag the tools are not exposed at all.
        confirm_fn = None
        if not args.allow_destructive and sys.stdin.isatty():
            confirm_fn = _interactive_confirm

        args.workspace, _ws_src = _resolve_workspace_abs(args.workspace)
        print(f"{accent(t('ws.label'))} {args.workspace} {dim('(' + _ws_src + ')')}")
        _warn_if_harness(args.workspace)
        res = asyncio.run(
            run_botex_task(
                task=args.task,
                files=args.files,
                workspace_dir=args.workspace,
                model=args.model,
                profile=args.profile,
                provider=args.provider,
                mode=args.mode,
                recipe=args.recipe,
                max_turns=args.max_turns or None,
                max_tokens=args.max_tokens or None,
                max_duration_s=args.max_duration or None,
                budget_limit_usd=args.budget if args.budget >= 0 else None,
                allow_destructive=True if args.allow_destructive else None,
                allow_exec=True if args.allow_exec else None,
                allow_git_read=True if args.allow_git_read else None,
                allow_net=True if args.allow_net else None,
                net_allowed_hosts=args.net_host or None,
                net_allowed_urls=args.net_url or None,
                confirm_fn=confirm_fn,
                api_key=args.api_key,
                output_path=args.output_path,
                verify_command=args.verify_command,
                allow_non_zdr=True if args.allow_non_zdr else None,
                allow_expensive_model=True if args.allow_expensive_model else None,
                approval_policy=args.approval_policy or None,
            )
        )
        status_str = ok(t("repl.success")) if res.get("ok") else err(t("repl.failure"))
        print(
            f"{status_str} {t('run.status')} {res.get('status')} | {t('run.task')} {res.get('task_id')} | "
            f"{t('run.steps')} {res.get('steps')} | {t('repl.cost')} ${res.get('cost_usd', 0.0):.5f} USD"
        )
        print(f"{accent(t('ws.label'))} {args.workspace}")
        print(f"{accent(t('repl.files'))} {', '.join(res.get('files_touched', [])) or '(none)'}")
        print(res.get("summary") or res.get("message", ""))
        sys.exit(0 if res.get("ok") else 1)
    elif len(sys.argv) > 1 and sys.argv[1] == "--stats":
        period = "month" if "--month" in sys.argv else "week"
        cli_stats(period)
    elif len(sys.argv) > 1 and sys.argv[1] == "--history":
        tid = sys.argv[2] if len(sys.argv) > 2 else None
        cli_history(tid)
    elif len(sys.argv) > 1 and sys.argv[1] == "--snapshots":
        snaps = snapshot_manager.list_snapshots()
        total_mb = sum(s["size_kb"] for s in snaps) / 1024
        print(f"{t('lc.snaps_title')} (total: {len(snaps)} {t('lc.tasks')}, {total_mb:.2f} MB) ===")
        for s in snaps:
            print(
                f"  * Task: {s['task_id']:<10} | {s['created_at']} | {s['files_count']} {t('lc.files')} | {s['size_kb']} KB ({s['age_days']} {t('lc.days')})"
            )
    elif len(sys.argv) > 1 and sys.argv[1] == "--clean-snapshots":
        res = snapshot_manager.clean_old_snapshots(
            max_age_days=7.0,
            max_total_mb=50.0,
            protected_task_ids=set(snapshot_manager.active_task_ids),
        )
        print(
            ok(
                f"[OK] {res['deleted_dirs']} {t('lc.cleaned')} {res['freed_mb']} MB. {t('lc.remaining')} {res['remaining_mb']} MB."
            )
        )
    elif len(sys.argv) > 1 and sys.argv[1] == "health":
        print(mark_status(asyncio.run(check_health())))
    elif len(sys.argv) > 1 and sys.argv[1] == "config":
        _cli_config(sys.argv[2:])
    elif len(sys.argv) > 1 and sys.argv[1] == "models":
        _cli_models(sys.argv[2:])
    elif len(sys.argv) > 1 and sys.argv[1] == "mcp-bridge":
        _cli_mcp_bridge(sys.argv[2:])
    elif len(sys.argv) > 1 and sys.argv[1] in ("wallet", "credits"):
        _cli_wallet(sys.argv[2:])
    elif len(sys.argv) > 1 and sys.argv[1] == "chat":
        _cli_chat(sys.argv[2:])
    elif len(sys.argv) > 1 and sys.argv[1] == "memory":
        _cli_memory(sys.argv[2:])
    elif len(sys.argv) > 1 and sys.argv[1] == "cloud":
        _cli_cloud(sys.argv[2:])
    elif len(sys.argv) > 1 and sys.argv[1] == "edge":
        _cli_edge(sys.argv[2:])
    elif len(sys.argv) > 1 and sys.argv[1] == "ears":
        from botex.voice.app import cli_ears

        sys.exit(cli_ears(sys.argv[2:]))
    elif len(sys.argv) > 1 and sys.argv[1] == "bots":
        _cli_bots(sys.argv[2:])
    elif len(sys.argv) > 1 and sys.argv[1] == "night-pulse":
        _cli_night_pulse(sys.argv[2:])
    elif len(sys.argv) > 1 and sys.argv[1] == "unfreeze-workspace":
        _cli_unfreeze_workspace(sys.argv[2:])
    elif len(sys.argv) > 1 and sys.argv[1] == "setup":
        _cli_setup()
    elif len(sys.argv) > 1 and sys.argv[1] == "skills":
        _cli_skills(sys.argv[2:])
    elif len(sys.argv) > 1 and sys.argv[1] == "maintenance":
        _cli_maintenance(sys.argv[2:])
    elif len(sys.argv) > 1 and sys.argv[1] in ("serve", "server", "--serve"):
        # Force MCP stdio server mode even on an interactive terminal
        _start_mcp_server()
    elif len(sys.argv) > 1 and sys.argv[1] in ("help", "--help", "-h", "-?"):
        _print_usage()
    elif len(sys.argv) > 1:
        print(err(t("misc.unknown_cmd", name=sys.argv[1]) + "\n"))
        _print_usage()
        sys.exit(2)
    else:
        # No command: interactive terminal -> REPL help + drop into the REPL
        # (keeps double-clicked windows usable); piped stdin (MCP client)
        # -> stdio server.
        if sys.stdin.isatty():
            _print_repl_help()
            print()
            _repl([])
        else:
            _start_mcp_server()


if __name__ == "__main__":
    main()
