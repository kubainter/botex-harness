# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Deterministic post-deploy memory reconciliation pre-pass (Plan 118).

Computes semantic (non-cosmetic, non-noise) deploy diffs and maintains a
bounded review queue of active/candidate lessons that may be stale or overly
broad. Zero LLM calls, zero provider imports, and no automatic mutation of
target memory notes.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from botex.memory import memory as _memory
from botex.tools.security import mask_secrets, sanitize_for_storage

SCHEMA_VERSION = 1
QUEUE_CAP = 100
QUEUE_SLA_HOURS = 72
QUEUE_OWNER = "nightly-curator"
PROCESSED_RETENTION_DAYS = 30
QUEUE_VAULT_MAX_ENTRIES = 20

QUEUE_VAULT_MEMORY_ID = "ops_memory_reconciliation_queue"
QUEUE_VAULT_TITLE = "ops/memory-reconciliation-queue"
QUEUE_VAULT_SCOPE = "global"
QUEUE_VAULT_PROJECT = "ops"
QUEUE_VAULT_TAGS = ("ops", "memory-reconciliation")

_QUEUE_REL_PATH = Path(".botex") / "curator" / "memory_reconciliation_queue.json"

_PRIORITY_ORDER: Dict[str, int] = {
    "probably_stale": 0,
    "needs_scope_narrowing": 1,
    "needs_review": 2,
}

_ALLOWED_RESOLUTIONS: Dict[str, str] = {
    "still_valid": "still_valid",
    "flagged_review": "flagged_review",
    "deprecated": "deprecated",
    "target_missing": "target_missing",
    "protected_skip": "protected_skip",
}

_PROTECTED_TAGS = frozenset({"frozen", "human-curated", "operator", "curator"})
_PROTECTED_ORIGINS = frozenset({"human", "human-curated", "operator", "curator"})
_ACTIVE_STATUSES = frozenset({"active", "candidate"})
_SCANNABLE_KINDS = frozenset({"lesson", "decision", "context"})
_GENERIC_BASENAMES = frozenset(
    {
        "index.ts",
        "index.js",
        "index.py",
        "utils.py",
        "config.py",
        "types.ts",
        "server.py",
        "readme.md",
        "main.py",
        "__init__.py",
    }
)

_NOISE_PREFIXES = (
    ".git/",
    ".botex/",
    ".snapshots/",
    "analytics-archive/",
    "web/dist/",
    "plans/",
)
_NOISE_EXACT = frozenset(
    {
        ".agent_analytics.json",
        ".agent_analytics.jsonl",
        ".model_pricing.json",
        "docs/repo_map.md",
    }
)

_COSMETIC_TEXT_EXTS = frozenset({".md", ".txt", ".rst"})
_PYTHON_EXTS = frozenset({".py", ".pyi"})

_BROAD_CLAIM_RE = re.compile(
    r"(?i)(?<![\w])(?:always|never|all|global|no\s+guard|brak|nigdy|wszystkie|żaden|zaden)(?![\w])"
)
_SAFE_SHA_RE = re.compile(r"^[0-9A-Za-z._~^/@{}:-]{1,128}$")


def _utc_now(now: Optional[datetime] = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _parse_iso(raw: Any) -> Optional[datetime]:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _norm_path(path: str) -> str:
    p = path.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def _is_noise_path(path: str) -> bool:
    low = _norm_path(path).lower()
    if low in _NOISE_EXACT:
        return True
    return any(low.startswith(prefix) for prefix in _NOISE_PREFIXES)


def _is_test_path(path: str) -> bool:
    low = _norm_path(path).lower()
    parts = low.split("/")
    name = parts[-1] if parts else low
    if "tests" in parts:
        return True
    if name.startswith("test_") or "_test." in name:
        return True
    return False


def _validate_ref(ref: str, label: str) -> str:
    val = str(ref or "").strip()
    if not val or val.startswith("-") or not _SAFE_SHA_RE.match(val):
        raise RuntimeError(f"Invalid git {label} reference")
    return val


def _run_git(
    workspace_dir: str, args: List[str], *, timeout: int = 15
) -> subprocess.CompletedProcess[str]:
    cmd = ["git", "-C", str(workspace_dir), *args]
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"git command failed: {type(exc).__name__}") from exc


def _git_show_file(workspace_dir: str, rev: str, path: str) -> Optional[str]:
    proc = _run_git(workspace_dir, ["show", f"{rev}:{path}"])
    if proc.returncode != 0:
        return None
    return proc.stdout


def _is_cosmetic_change(workspace_dir: str, base_sha: str, head_sha: str, path: str) -> bool:
    """Verify whether a file absent from whitespace-insensitive diff is truly cosmetic."""
    ext = Path(path).suffix.lower()
    if ext in _COSMETIC_TEXT_EXTS:
        return True
    if ext in _PYTHON_EXTS:
        base_src = _git_show_file(workspace_dir, base_sha, path)
        head_src = _git_show_file(workspace_dir, head_sha, path)
        if base_src is None or head_src is None:
            return False
        try:
            return ast.dump(ast.parse(base_src)) == ast.dump(ast.parse(head_src))
        except SyntaxError:
            return False
    if ext == ".json":
        base_src = _git_show_file(workspace_dir, base_sha, path)
        head_src = _git_show_file(workspace_dir, head_sha, path)
        if base_src is None or head_src is None:
            return False
        try:
            return json.loads(base_src) == json.loads(head_src)
        except ValueError:
            return False
    # Unknown extensions (YAML, TOML, SQL, etc.) are kept conservatively.
    return False


def collect_semantic_changed_files(workspace_dir: str, base_sha: str, head_sha: str) -> list[str]:
    """Collect normalized POSIX paths with semantic (non-cosmetic, non-noise) changes."""
    base = _validate_ref(base_sha, "base")
    head = _validate_ref(head_sha, "head")

    full_proc = _run_git(workspace_dir, ["diff", "--name-only", "-z", base, head, "--"])
    if full_proc.returncode != 0:
        snippet = mask_secrets((full_proc.stderr or "").strip())[:200]
        raise RuntimeError(f"git diff failed (exit={full_proc.returncode}): {snippet}")

    full_paths = [_norm_path(p) for p in full_proc.stdout.split("\0") if p.strip()]
    if not full_paths:
        return []

    ws_proc = _run_git(
        workspace_dir,
        ["diff", "--ignore-all-space", "--name-only", "-z", base, head, "--"],
    )
    if ws_proc.returncode == 0:
        ws_set = {_norm_path(p) for p in ws_proc.stdout.split("\0") if p.strip()}
    else:
        # Fail conservatively: treat every changed path as semantic if ws diff fails.
        ws_set = set(full_paths)

    semantic: List[str] = []
    seen: set[str] = set()
    for path in full_paths:
        if path in seen or _is_noise_path(path):
            continue
        seen.add(path)
        if path in ws_set:
            semantic.append(path)
            continue
        if not _is_cosmetic_change(workspace_dir, base, head, path):
            semantic.append(path)
    return sorted(semantic)


def _extract_tags(meta: Dict[str, Any]) -> List[str]:
    raw_tags = meta.get("tags") or []
    if isinstance(raw_tags, str):
        raw_tags = [t.strip() for t in raw_tags.strip("[]").split(",") if t.strip()]
    if not isinstance(raw_tags, (list, tuple, set)):
        return []
    return [str(t).strip() for t in raw_tags if str(t).strip()]


def _extract_scope_bindings(tags: List[str]) -> Dict[str, str]:
    edge_val = ""
    ws_val = ""
    for tag in tags:
        low = tag.lower()
        if low.startswith("edge:") and not edge_val:
            edge_val = tag.split(":", 1)[1].strip()
        elif low.startswith("ws:") and not ws_val:
            ws_val = tag.split(":", 1)[1].strip()
    return {"edge": edge_val, "workspace": ws_val}


def _match_memory_to_files(
    haystack_low: str,
    tags_low: List[str],
    changed_files: List[str],
    *,
    allow_basename: bool = True,
    tag_path_only: bool = False,
) -> Tuple[List[str], List[str]]:
    """Return (evidence_files, reason_codes) for direct path/basename/tag matches."""
    path_prefixes = [
        _norm_path(t.split(":", 1)[1]).lower().rstrip("/")
        for t in tags_low
        if t.startswith("path:") and t.split(":", 1)[1].strip()
    ]
    evidence: List[str] = []
    reasons: set[str] = set()

    for rel in changed_files:
        rel_low = _norm_path(rel).lower()
        matched = False

        if not tag_path_only:
            if rel_low in haystack_low:
                matched = True
                reasons.add("path_match")
            elif allow_basename:
                basename = rel_low.rsplit("/", 1)[-1]
                if len(basename) >= 5 and basename not in _GENERIC_BASENAMES:
                    pat = r"(?<![\w.-])" + re.escape(basename) + r"(?![\w.-])"
                    if re.search(pat, haystack_low):
                        matched = True
                        reasons.add("basename_match")

        for prefix in path_prefixes:
            if prefix and (rel_low == prefix or rel_low.startswith(prefix + "/")):
                matched = True
                reasons.add("tag_path_match")
                break

        if matched:
            evidence.append(rel)

    return evidence, sorted(reasons)


def _has_paired_test_evidence(evidence_files: List[str], changed_files: List[str]) -> bool:
    """True when matched evidence includes impl+test or a test sharing an impl module stem."""
    ev_impl = [p for p in evidence_files if not _is_test_path(p)]
    ev_test = [p for p in evidence_files if _is_test_path(p)]
    if ev_impl and ev_test:
        return True
    if not ev_impl:
        return False
    test_stems = [Path(_norm_path(p)).stem.lower() for p in changed_files if _is_test_path(p)]
    if not test_stems:
        return False
    for impl in ev_impl:
        stem = Path(_norm_path(impl)).stem.lower()
        if not stem:
            continue
        for t_stem in test_stems:
            if (
                t_stem == f"test_{stem}"
                or t_stem.startswith(f"test_{stem}_")
                or t_stem == f"{stem}_test"
                or t_stem.endswith(f"_{stem}_test")
            ):
                return True
    return False


def _stable_queue_id(memory_id: str, base_sha: str, head_sha: str) -> str:
    digest = hashlib.sha256(f"{memory_id}|{base_sha}|{head_sha}".encode("utf-8")).hexdigest()
    return f"mq_{digest[:12]}"


def scan_memory_implications(
    workspace_dir: str,
    changed_files: list[str],
    *,
    project: str = "",
    now: Optional[datetime] = None,
) -> list[dict]:
    """Scan active/candidate notes for direct matches against changed_files."""
    clean_files = sorted(
        {_norm_path(p) for p in (changed_files or []) if str(p).strip() and not _is_noise_path(p)}
    )
    if not clean_files:
        return []

    ref_now = _utc_now(now)
    created_at = ref_now.isoformat()
    due_at = (ref_now + timedelta(hours=QUEUE_SLA_HOURS)).isoformat()
    target_project = _memory._normalize_project_slug(project) if str(project or "").strip() else ""
    if target_project == "_unassigned":
        target_project = ""

    entries: List[Dict[str, Any]] = []
    seen_paths: set[str] = set()

    for mem_dir, scope in _memory._resolve_scope_dirs(
        workspace_dir=str(workspace_dir), scope="all"
    ):
        if not mem_dir.is_dir():
            continue
        for md_file in sorted(mem_dir.glob("*.md")):
            if not md_file.is_file() or md_file.name.startswith("_"):
                continue
            try:
                resolved = str(md_file.resolve())
            except OSError:
                resolved = str(md_file)
            if resolved in seen_paths:
                continue
            seen_paths.add(resolved)

            try:
                raw = md_file.read_text(encoding="utf-8", errors="replace")
                meta, body = _memory._parse_frontmatter(raw)
            except OSError:
                continue
            if not isinstance(meta, dict):
                continue

            mid = str(meta.get("id") or md_file.stem).strip()
            title = str(meta.get("title") or mid).strip()
            # Never recursively scan the queue view note itself.
            if mid == QUEUE_VAULT_MEMORY_ID or title.lower() == QUEUE_VAULT_TITLE.lower():
                continue

            kind = str(meta.get("kind") or "").strip().lower()
            if kind not in _SCANNABLE_KINDS:
                continue

            status = str(meta.get("status") or "active").strip().lower()
            if status not in _ACTIVE_STATUSES:
                continue

            origin = str(meta.get("origin") or "").strip().lower()
            if origin in _PROTECTED_ORIGINS:
                continue

            tags = _extract_tags(meta)
            tags_low = [t.lower() for t in tags]
            if any(t in _PROTECTED_TAGS for t in tags_low):
                continue

            scope_bindings = _extract_scope_bindings(tags)
            tag_path_only = kind in {"decision", "context"}
            if target_project:
                raw_note_proj = meta.get("project")
                note_proj = (
                    _memory._normalize_project_slug(str(raw_note_proj))
                    if str(raw_note_proj or "").strip()
                    else ""
                )
                if note_proj == "_unassigned":
                    note_proj = ""
                ws_bind = (
                    _memory._normalize_project_slug(scope_bindings["workspace"])
                    if scope_bindings["workspace"]
                    else ""
                )
                edge_bind = scope_bindings["edge"].strip().lower()
                explicit_binding = ws_bind == target_project or (
                    bool(edge_bind) and target_project in edge_bind
                )
                if note_proj and note_proj != target_project and not explicit_binding:
                    continue
                if not note_proj and not explicit_binding:
                    tag_path_only = True

            haystack = f"{title}\n{body or ''}"
            evidence_files, reason_codes = _match_memory_to_files(
                haystack.lower(),
                tags_low,
                clean_files,
                allow_basename=not tag_path_only,
                tag_path_only=tag_path_only,
            )
            if not evidence_files:
                continue

            is_broad = bool(_BROAD_CLAIM_RE.search(haystack))
            scope_str = str(scope or "local")
            direct_match = ("path_match" in reason_codes) or ("tag_path_match" in reason_codes)

            if direct_match and _has_paired_test_evidence(evidence_files, clean_files):
                classification = "probably_stale"
                if "test_evidence" not in reason_codes:
                    reason_codes.append("test_evidence")
            elif is_broad or scope_str in {"global", "swarm"}:
                classification = "needs_scope_narrowing"
                if is_broad and "broad_claim" not in reason_codes:
                    reason_codes.append("broad_claim")
            else:
                classification = "needs_review"

            entries.append(
                {
                    "queue_id": _stable_queue_id(mid, "", ""),
                    "memory_id": mid,
                    "title": title,
                    "classification": classification,
                    "reason_codes": sorted(set(reason_codes)),
                    "evidence_files": evidence_files,
                    "memory_tags": tags,
                    "memory_scope": scope_str,
                    "scope_bindings": scope_bindings,
                    "status": "pending",
                    "owner": QUEUE_OWNER,
                    "created_at": created_at,
                    "last_seen_at": created_at,
                    "due_at": due_at,
                    "processed_at": None,
                }
            )

    entries.sort(key=lambda e: (_PRIORITY_ORDER.get(e["classification"], 9), e["memory_id"]))
    return entries


def _queue_path(workspace_dir: str) -> Path:
    return Path(workspace_dir).resolve() / _QUEUE_REL_PATH


def _empty_queue(workspace_dir: str = "", now: Optional[datetime] = None) -> Dict[str, Any]:
    ref_now = _utc_now(now)
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": ref_now.isoformat(),
        "workspace_dir": str(workspace_dir),
        "base_sha": "",
        "head_sha": "",
        "changed_files": [],
        "entries": [],
        "metrics": {
            "pending_count": 0,
            "overdue_count": 0,
            "cap": QUEUE_CAP,
            "dropped_count": 0,
            "queue_processed_per_day": {},
        },
    }


def load_queue(workspace_dir: str) -> dict:
    """Load the reconciliation queue JSON. Raises ValueError if corrupt."""
    path = _queue_path(workspace_dir)
    if not path.is_file():
        return _empty_queue(workspace_dir=str(workspace_dir))
    raw = path.read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get("entries", []), list):
        raise ValueError("Invalid memory reconciliation queue schema")
    data.setdefault("schema_version", SCHEMA_VERSION)
    data.setdefault("entries", [])
    metrics = data.get("metrics")
    if not isinstance(metrics, dict):
        metrics = {}
    metrics.setdefault("pending_count", 0)
    metrics.setdefault("overdue_count", 0)
    metrics.setdefault("cap", QUEUE_CAP)
    metrics.setdefault("dropped_count", 0)
    if not isinstance(metrics.get("queue_processed_per_day"), dict):
        metrics["queue_processed_per_day"] = {}
    data["metrics"] = metrics
    return data


def _save_queue_atomic(workspace_dir: str, queue: Dict[str, Any]) -> None:
    path = _queue_path(workspace_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(queue, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _prune_and_cap_entries(
    entries: List[Dict[str, Any]],
    *,
    now: datetime,
    existing_dropped: int = 0,
) -> Tuple[List[Dict[str, Any]], int]:
    retention_cutoff = now - timedelta(days=PROCESSED_RETENTION_DAYS)
    pending: List[Dict[str, Any]] = []
    processed: List[Dict[str, Any]] = []

    for entry in entries:
        if entry.get("status") == "pending":
            pending.append(entry)
        else:
            p_dt = _parse_iso(entry.get("processed_at"))
            if p_dt is None or p_dt >= retention_cutoff:
                processed.append(entry)

    # Keep highest priority first, then newest created_at.
    pending.sort(
        key=lambda e: (
            _PRIORITY_ORDER.get(str(e.get("classification") or ""), 9),
            -(_parse_iso(e.get("created_at")) or now).timestamp(),
            str(e.get("memory_id") or ""),
        )
    )
    dropped = max(0, int(existing_dropped))
    if len(pending) > QUEUE_CAP:
        dropped += len(pending) - QUEUE_CAP
        pending = pending[:QUEUE_CAP]

    return pending + processed, dropped


def _recompute_counts(queue: Dict[str, Any], *, now: datetime) -> None:
    pending_count = 0
    overdue_count = 0
    for entry in queue.get("entries") or []:
        if entry.get("status") != "pending":
            continue
        pending_count += 1
        due_dt = _parse_iso(entry.get("due_at"))
        if due_dt is not None and due_dt < now:
            overdue_count += 1
    metrics = queue["metrics"]
    metrics["pending_count"] = pending_count
    metrics["overdue_count"] = overdue_count
    metrics["cap"] = QUEUE_CAP


def _find_target_memory(workspace_dir: str, memory_id: str) -> Optional[Path]:
    for mem_dir, _scope in _memory._resolve_scope_dirs(
        workspace_dir=str(workspace_dir), scope="all"
    ):
        if not mem_dir.is_dir():
            continue
        found = _memory._find_existing_memory_file(mem_dir, memory_id)
        if found is not None and found.is_file():
            return found
    return None


def refresh_queue_progress(workspace_dir: str, *, now: Optional[datetime] = None) -> dict:
    """Detect processed queue items by status change or strictly newer file mtime."""
    ref_now = _utc_now(now)
    now_iso = ref_now.isoformat()
    today_key = ref_now.date().isoformat()

    queue = load_queue(workspace_dir)
    processed_now = 0
    per_day: Dict[str, int] = queue["metrics"]["queue_processed_per_day"]

    for entry in queue.get("entries") or []:
        if entry.get("status") != "pending":
            continue
        mid = str(entry.get("memory_id") or "").strip()
        if not mid:
            continue
        target = _find_target_memory(workspace_dir, mid)
        if target is None:
            continue

        reason: Optional[str] = None
        try:
            raw = target.read_text(encoding="utf-8", errors="replace")
            meta, _body = _memory._parse_frontmatter(raw)
            status = str((meta or {}).get("status") or "active").strip().lower()
            if status not in _ACTIVE_STATUSES:
                reason = "status_changed"
            else:
                created_dt = _parse_iso(entry.get("created_at"))
                if created_dt is not None and target.stat().st_mtime > created_dt.timestamp():
                    reason = "memory_edited"
        except OSError:
            continue

        if reason is not None:
            entry["status"] = "processed"
            entry["processed_at"] = now_iso
            entry["processed_reason"] = reason
            per_day[today_key] = int(per_day.get(today_key, 0)) + 1
            processed_now += 1

    entries, dropped = _prune_and_cap_entries(
        queue.get("entries") or [],
        now=ref_now,
        existing_dropped=int(queue["metrics"].get("dropped_count") or 0),
    )
    queue["entries"] = entries
    queue["metrics"]["dropped_count"] = dropped
    _recompute_counts(queue, now=ref_now)
    _save_queue_atomic(workspace_dir, queue)

    return {
        "ok": True,
        "pending_count": queue["metrics"]["pending_count"],
        "overdue_count": queue["metrics"]["overdue_count"],
        "processed_now": processed_now,
        "queue_processed_today": int(per_day.get(today_key, 0)),
        "dropped_count": dropped,
    }


def claim_pending_entries(
    workspace_dir: str,
    *,
    limit: int = 15,
    now: Optional[datetime] = None,
) -> list[dict]:
    """Return highest-priority pending queue entries (oldest due_at first per bucket)."""
    if limit <= 0:
        return []
    ref_now = _utc_now(now)
    queue = load_queue(workspace_dir)
    pending = [
        dict(e)
        for e in (queue.get("entries") or [])
        if isinstance(e, dict) and e.get("status") == "pending"
    ]
    pending.sort(
        key=lambda e: (
            _PRIORITY_ORDER.get(str(e.get("classification") or ""), 9),
            (_parse_iso(e.get("due_at")) or ref_now).timestamp(),
            (_parse_iso(e.get("created_at")) or ref_now).timestamp(),
            str(e.get("memory_id") or ""),
        )
    )
    return pending[:limit]


def record_queue_attempt(
    workspace_dir: str,
    queue_id: str,
    *,
    now: Optional[datetime] = None,
) -> int:
    """Stamp ``last_attempt_at`` and bump ``attempt_count`` on a pending entry.

    Returns the new attempt count (``0`` when the entry is missing or no longer
    pending). Status is never changed here.
    """
    ref_now = _utc_now(now)
    queue = load_queue(workspace_dir)
    attempt_num = 0
    for entry in queue.get("entries") or []:
        if entry.get("queue_id") == queue_id and entry.get("status") == "pending":
            entry["last_attempt_at"] = ref_now.isoformat()
            entry["attempt_count"] = int(entry.get("attempt_count") or 0) + 1
            attempt_num = int(entry["attempt_count"])
            break
    if attempt_num:
        _save_queue_atomic(workspace_dir, queue)
    return attempt_num


_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


def _sanitize_commit_subjects(
    subjects: Optional[Sequence[str]],
    *,
    max_items: int = 20,
    max_chars: int = 120,
) -> List[str]:
    """Sanitize commit subjects for safe queue persistence (Plan 175 Step 3).

    Strips ASCII control characters, masks secrets, truncates each subject to
    ``max_chars``, drops blanks, and preserves unique order up to ``max_items``.
    """
    cleaned: List[str] = []
    seen: set[str] = set()
    for raw in subjects or []:
        text = _CONTROL_CHAR_RE.sub("", str(raw or ""))
        text = sanitize_for_storage(text).strip()[:max_chars]
        if not text or text in seen:
            continue
        seen.add(text)
        cleaned.append(text)
        if len(cleaned) >= max_items:
            break
    return cleaned


def resolve_queue_entry(
    workspace_dir: str,
    queue_id: str,
    *,
    resolution: str,
    reason: str = "",
    now: Optional[datetime] = None,
) -> dict:
    """Atomically record a Curator verdict for a pending reconciliation queue entry."""
    norm_res = _ALLOWED_RESOLUTIONS.get(str(resolution or "").strip().lower())
    if norm_res is None:
        raise ValueError(f"Invalid queue resolution: {resolution!r}")

    ref_now = _utc_now(now)
    now_iso = ref_now.isoformat()
    today_key = ref_now.date().isoformat()
    safe_reason = sanitize_for_storage(str(reason or "").strip())[:240]

    queue = load_queue(workspace_dir)
    per_day: Dict[str, int] = queue["metrics"]["queue_processed_per_day"]
    target_entry: Optional[Dict[str, Any]] = None
    for entry in queue.get("entries") or []:
        if entry.get("queue_id") == queue_id:
            target_entry = entry
            break

    if target_entry is None:
        return {
            "ok": False,
            "error": "queue_id_not_found",
            "queue_id": queue_id,
        }

    already_processed = target_entry.get("status") == "processed"
    if not already_processed:
        target_entry["status"] = "processed"
        target_entry["resolution"] = norm_res
        target_entry["resolution_reason"] = safe_reason
        target_entry["processed_at"] = now_iso
        target_entry["processed_reason"] = norm_res
        per_day[today_key] = int(per_day.get(today_key, 0)) + 1

    entries, dropped = _prune_and_cap_entries(
        queue.get("entries") or [],
        now=ref_now,
        existing_dropped=int(queue["metrics"].get("dropped_count") or 0),
    )
    queue["entries"] = entries
    queue["metrics"]["dropped_count"] = dropped
    _recompute_counts(queue, now=ref_now)
    _save_queue_atomic(workspace_dir, queue)

    return {
        "ok": True,
        "queue_id": queue_id,
        "resolution": norm_res,
        "already_processed": already_processed,
        "pending_count": queue["metrics"]["pending_count"],
        "overdue_count": queue["metrics"]["overdue_count"],
        "queue_processed_today": int(per_day.get(today_key, 0)),
        "dropped_count": dropped,
    }


def render_queue_vault_markdown(queue: Dict[str, Any]) -> str:
    """Render a compact human-readable queue view (capped at 20 pending entries)."""
    metrics = queue.get("metrics") or {}
    entries = queue.get("entries") or []
    pending = [e for e in entries if e.get("status") == "pending"]
    processed = [e for e in entries if e.get("status") == "processed"]
    processed.sort(key=lambda e: str(e.get("processed_at") or ""), reverse=True)

    per_day = metrics.get("queue_processed_per_day") or {}
    today_key = _utc_now().date().isoformat()
    processed_today = int(per_day.get(today_key, 0)) if isinstance(per_day, dict) else 0

    shown = pending[:QUEUE_VAULT_MAX_ENTRIES]
    lines = [
        "# Memory Reconciliation Queue",
        "",
        f"- **Owner:** `{QUEUE_OWNER}`",
        f"- **Pending:** `{metrics.get('pending_count', len(pending))}` / `{metrics.get('cap', QUEUE_CAP)}`",
        f"- **Overdue (>72h):** `{metrics.get('overdue_count', 0)}`",
        f"- **Processed today:** `{processed_today}`",
        f"- **Dropped:** `{metrics.get('dropped_count', 0)}`",
        f"- **Window:** `{queue.get('base_sha') or 'n/a'}` -> `{queue.get('head_sha') or 'n/a'}`",
        "",
    ]
    if not shown:
        lines.append("No pending reconciliation items.")
    else:
        lines.append("## Pending Items (top 20)")
        for e in shown:
            lines.append(
                f"- `{e.get('memory_id')}` [{e.get('classification')}] due `{e.get('due_at')}`"
            )
    if processed:
        lines.extend(["", "## Recently Resolved"])
        for e in processed[:5]:
            res_label = e.get("resolution") or e.get("processed_reason") or "processed"
            lines.append(
                f"- `{e.get('memory_id')}` -> `{res_label}` at `{e.get('processed_at') or 'n/a'}`"
            )
    return "\n".join(lines) + "\n"


def reconcile_project_changes(
    workspace_dir: str,
    *,
    project: str = "",
    base_sha: str = "",
    head_sha: str = "",
    changed_files: List[str],
    truncated: bool = False,
    commit_subjects: Optional[List[str]] = None,
    now: Optional[datetime] = None,
) -> dict:
    """Queue memory reconciliation entries for pre-collected POSIX changed files.

    Shared by both local post-deploy reconciliation (``reconcile_deploy_memory``)
    and Cloud ``/api/edge/ws`` ``workspace_drift`` frames without invoking ``git``.
    """
    ref_now = _utc_now(now)
    normalized_files: List[str] = []
    seen_files: set[str] = set()
    for raw_path in changed_files or []:
        norm = _norm_path(str(raw_path or ""))
        if not norm or norm in seen_files or _is_noise_path(norm):
            continue
        seen_files.add(norm)
        normalized_files.append(norm)
    safe_commit_subjects = _sanitize_commit_subjects(commit_subjects)

    try:
        queue = load_queue(workspace_dir)
    except Exception as exc:
        return {
            "ok": False,
            "entries_added": 0,
            "entries_updated": 0,
            "pending_count": 0,
            "truncated": bool(truncated),
            "error": f"corrupt_queue: {type(exc).__name__}",
        }

    try:
        candidates = scan_memory_implications(
            workspace_dir, normalized_files, project=project, now=ref_now
        )
    except Exception as exc:
        return {
            "ok": False,
            "entries_added": 0,
            "entries_updated": 0,
            "pending_count": int(queue["metrics"].get("pending_count") or 0),
            "truncated": bool(truncated),
            "error": mask_secrets(str(exc))[:220],
        }

    # Deduplicate active pending rows strictly by memory_id so SLA clocks
    # (created_at / due_at) cannot reset or duplicate across deploy windows.
    pending_by_mid: Dict[str, Dict[str, Any]] = {
        str(e.get("memory_id")): e
        for e in queue.get("entries") or []
        if e.get("status") == "pending" and e.get("memory_id")
    }
    added = 0
    updated = 0
    base = str(base_sha or "").strip()
    head = str(head_sha or "").strip()
    now_iso = ref_now.isoformat()

    for cand in candidates:
        mid = str(cand["memory_id"])
        existing = pending_by_mid.get(mid)
        if existing is None:
            cand["queue_id"] = _stable_queue_id(mid, base, head)
            cand["last_seen_at"] = now_iso
            cand["commit_subjects"] = list(safe_commit_subjects)
            queue["entries"].append(cand)
            pending_by_mid[mid] = cand
            added += 1
        else:
            old_cls = str(existing.get("classification") or "needs_review")
            new_cls = str(cand["classification"])
            best_cls = (
                new_cls
                if _PRIORITY_ORDER.get(new_cls, 9) < _PRIORITY_ORDER.get(old_cls, 9)
                else old_cls
            )
            merged_evidence = sorted(
                set(existing.get("evidence_files") or []).union(cand["evidence_files"])
            )
            merged_reasons = sorted(
                set(existing.get("reason_codes") or []).union(cand["reason_codes"])
            )
            merged_subjects = _sanitize_commit_subjects(
                list(safe_commit_subjects) + list(existing.get("commit_subjects") or [])
            )
            existing.update(
                {
                    "title": cand["title"],
                    "classification": best_cls,
                    "reason_codes": merged_reasons,
                    "evidence_files": merged_evidence,
                    "commit_subjects": merged_subjects,
                    "memory_tags": cand["memory_tags"],
                    "memory_scope": cand["memory_scope"],
                    "scope_bindings": cand["scope_bindings"],
                    "last_seen_at": now_iso,
                }
            )
            updated += 1

    entries, dropped = _prune_and_cap_entries(
        queue.get("entries") or [],
        now=ref_now,
        existing_dropped=int(queue["metrics"].get("dropped_count") or 0),
    )
    queue["entries"] = entries
    queue["generated_at"] = ref_now.isoformat()
    queue["workspace_dir"] = str(workspace_dir)
    queue["base_sha"] = base
    queue["head_sha"] = head
    queue["changed_files"] = normalized_files
    queue["truncated"] = bool(truncated)
    queue["metrics"]["dropped_count"] = dropped
    _recompute_counts(queue, now=ref_now)

    today_key = ref_now.date().isoformat()
    queue["metrics"]["queue_processed_per_day"].setdefault(today_key, 0)

    try:
        _save_queue_atomic(workspace_dir, queue)
    except OSError as exc:
        return {
            "ok": False,
            "entries_added": added,
            "entries_updated": updated,
            "pending_count": int(queue["metrics"].get("pending_count") or 0),
            "truncated": bool(truncated),
            "error": f"queue_write_failed: {type(exc).__name__}",
        }

    return {
        "ok": True,
        "entries_added": added,
        "entries_updated": updated,
        "pending_count": queue["metrics"]["pending_count"],
        "overdue_count": queue["metrics"]["overdue_count"],
        "dropped_count": dropped,
        "truncated": bool(truncated),
        "error": None,
    }


def reconcile_deploy_memory(
    workspace_dir: str,
    base_sha: str = "",
    head_sha: str = "",
    *,
    project: str = "",
    now: Optional[datetime] = None,
) -> dict:
    """Run deterministic post-deploy memory reconciliation and update the queue."""
    if not str(base_sha or "").strip() or not str(head_sha or "").strip():
        return {
            "ok": False,
            "entries_added": 0,
            "entries_updated": 0,
            "pending_count": 0,
            "error": "missing_deploy_window",
        }

    try:
        changed_files = collect_semantic_changed_files(workspace_dir, base_sha, head_sha)
    except Exception as exc:
        return {
            "ok": False,
            "entries_added": 0,
            "entries_updated": 0,
            "pending_count": 0,
            "error": mask_secrets(str(exc))[:220],
        }

    return reconcile_project_changes(
        workspace_dir,
        project=project,
        base_sha=base_sha,
        head_sha=head_sha,
        changed_files=changed_files,
        truncated=False,
        now=now,
    )


def get_pending_reconciliation_map(workspace_dir: str) -> Dict[str, List[str]]:
    """Read-only map of ``memory_id -> evidence_files[:5]`` for open reconciliation items.

    Covers entries that are still ``pending`` as well as processed entries whose
    ``resolution`` is ``flagged_review``. Degrades to an empty map on any error.
    """
    try:
        queue = load_queue(workspace_dir)
    except Exception:
        return {}
    result: Dict[str, List[str]] = {}
    for entry in queue.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        status = str(entry.get("status") or "")
        resolution = str(entry.get("resolution") or "")
        if status != "pending" and resolution != "flagged_review":
            continue
        mid = str(entry.get("memory_id") or "")
        if not mid:
            continue
        result[mid] = [str(p) for p in (entry.get("evidence_files") or [])][:5]
    return result
