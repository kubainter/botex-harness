# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Persistent background-task store (.botex/tasks/<task_id>.json).

Shared by the FastAPI cloud gateway and the standalone MCP server so the
in-memory task registry can fall back to disk before answering NOT_FOUND.
Loaders are pure disk scans returning fresh dicts — callers merge into
the live ``_TASKS`` registry on the event loop, so worker threads spawned
via ``asyncio.to_thread`` never mutate shared state.
"""

import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from botex.server.config import get_tasks_dir
from botex.tools.security import sanitize_identifier

logger = logging.getLogger(__name__)


_TERMINAL_TASK_STATUSES = frozenset({"DONE", "FAILED", "CANCELLED"})
_DEFAULT_TASK_MAX_AGE_S = 7 * 86400
_DEFAULT_TASK_MAX_FILES = 500


def save_task_persistent(task_id: str, entry: Dict[str, Any], workspace_dir: str = "") -> None:
    """Persist task metadata and receipt to .botex/tasks/<task_id>.json.

    Non-default workspaces dual-write the same payload into the default
    tasks dir so ``load_task_persistent``/``load_tasks_persistent`` stay
    O(1) on a single directory; ``entry["request"]["workspace_dir"]``
    keeps the original workspace claim in both copies.
    """
    try:
        safe_tid = sanitize_identifier(task_id)
        if not safe_tid:
            return
        tasks_dir = get_tasks_dir(workspace_dir)
        targets = [tasks_dir]
        default_dir = get_tasks_dir("")
        if os.path.normcase(str(tasks_dir.resolve())) != os.path.normcase(
            str(default_dir.resolve())
        ):
            targets.append(default_dir)
        payload = json.dumps(
            {k: v for k, v in entry.items() if k != "async_task"},
            indent=2,
            ensure_ascii=False,
        )
        for target in targets:
            tmp_path: Optional[Path] = None
            try:
                existing = next(
                    (f for f in target.iterdir() if f.is_file() and f.name == f"{safe_tid}.json"),
                    None,
                )
                p = existing if existing is not None else (target / f"{safe_tid}.json")
                tmp_path = target / f".{safe_tid}.{uuid.uuid4().hex[:8]}.tmp"
                tmp_path.write_text(payload, encoding="utf-8")
                os.replace(tmp_path, p)
            except Exception as exc:
                if tmp_path is not None:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                logger.warning("Failed to persist task metadata: %s", type(exc).__name__)
    except Exception as exc:
        logger.warning("Failed to persist task metadata: %s", type(exc).__name__)


def _normalize_restored_task(tid: str, data: Dict[str, Any]) -> Dict[str, Any]:
    data["task_id"] = tid
    data["async_task"] = None
    # Restart reaper: a persisted RUNNING/QUEUED entry has no live worker
    # after a server restart — mark it failed instead of leaving an
    # unkillable zombie in the PWA.
    if data.get("status") in {"RUNNING", "QUEUED"}:
        data["status"] = "FAILED"
        data["failure_kind"] = "server_restarted"
        data["result"] = data.get("result") or "Task interrupted by server restart."
        data["finished_at"] = data.get("finished_at") or time.time()
    return data


def load_task_persistent(task_id: str, workspace_dir: str = "") -> Optional[Dict[str, Any]]:
    """O(1) single-task restore from .botex/tasks/<task_id>.json.

    Returns a normalized entry dict or None — never touches the in-memory
    registry, so it is safe to run inside ``asyncio.to_thread``.
    """
    raw_tid = str(task_id or "").strip()
    safe_tid = sanitize_identifier(raw_tid)
    if not safe_tid or safe_tid != raw_tid:
        return None
    root = get_tasks_dir(workspace_dir).resolve()
    candidate = (root / f"{safe_tid}.json").resolve()
    if candidate.parent != root or not candidate.is_file():
        return None
    try:
        data = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.debug("Cannot read persisted task %s: %s", safe_tid, type(exc).__name__)
        return None
    if not isinstance(data, dict):
        return None
    return _normalize_restored_task(safe_tid, data)


def load_tasks_persistent(workspace_dir: str = "") -> Dict[str, Dict[str, Any]]:
    """Scan persisted tasks on disk into a fresh dict.

    Pure read — callers merge the result into ``_TASKS`` on the event
    loop. Used only for full hydrates (task listing); single-task lookups
    must go through ``load_task_persistent`` instead.
    """
    restored: Dict[str, Dict[str, Any]] = {}
    try:
        tasks_dir = get_tasks_dir(workspace_dir)
        for f in tasks_dir.glob("*.json"):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    continue
                tid = str(data.get("task_id") or f.stem)
                if tid not in restored:
                    restored[tid] = _normalize_restored_task(tid, data)
            except Exception as exc:
                logger.warning(
                    "Skipping corrupt persisted task file %s: %s",
                    f.name,
                    type(exc).__name__,
                )
    except Exception as exc:
        logger.warning("Failed to load persistent tasks: %s", exc)
    return restored


def prune_persisted_tasks(
    workspace_dir: str = "",
    max_age_s: float = _DEFAULT_TASK_MAX_AGE_S,
    max_files: int = _DEFAULT_TASK_MAX_FILES,
) -> int:
    """Delete persisted terminal task files beyond the retention budget.

    Only entries whose ``status`` is terminal (DONE/FAILED/CANCELLED) are
    eligible — QUEUED/RUNNING entries and corrupt payloads are always
    kept. Age reads ``finished_at`` falling back to ``created_at`` and
    finally file mtime; ``max_age_s <= 0`` disables age deletion and
    ``max_files <= 0`` disables the oldest-first count cap. Returns the
    number of files deleted.
    """
    try:
        root = get_tasks_dir(workspace_dir).resolve()
        files = list(root.glob("*.json"))
    except Exception as exc:
        logger.warning("Failed to prune persisted tasks: %s", type(exc).__name__)
        return 0
    now = time.time()
    candidates: list[tuple[float, Path]] = []
    for f in files:
        try:
            candidate = f.resolve()
            if candidate.parent != root or not candidate.is_file():
                continue
            data = json.loads(candidate.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("status") not in _TERMINAL_TASK_STATUSES:
                continue
            raw_ts = data.get("finished_at")
            if raw_ts is None or raw_ts == "":
                raw_ts = data.get("created_at")
            if raw_ts is None or raw_ts == "":
                raw_ts = candidate.stat().st_mtime
            ts = float(raw_ts)
            candidates.append((ts, candidate))
        except Exception:
            # Corrupt or vanishing files are never pruned on suspicion.
            continue
    candidates.sort(key=lambda item: item[0])
    doomed: list[Path] = []
    remaining = candidates
    if max_age_s > 0:
        doomed = [path for _ts, path in candidates if (now - _ts) > max_age_s]
        remaining = [(_ts, path) for _ts, path in candidates if (now - _ts) <= max_age_s]
    if max_files > 0 and len(remaining) > max_files:
        doomed.extend(path for _ts, path in remaining[: len(remaining) - max_files])
    deleted = 0
    for path in doomed:
        try:
            path.unlink()
            deleted += 1
        except OSError as exc:
            logger.debug("Could not delete persisted task %s: %s", path.name, type(exc).__name__)
    return deleted
