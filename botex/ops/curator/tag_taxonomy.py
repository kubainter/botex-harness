# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Deterministic tag taxonomy normalization and staleness soft-deprecation."""

from __future__ import annotations

import logging
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from botex.memory import memory

logger = logging.getLogger(__name__)

_TAG_ALIASES: dict[str, str] = {
    "oracle-vps": "vps",
    "task_report": "task-receipt",
    "task-report": "task-receipt",
    "botex-cloud": "botex",
    "context_guard": "context-guard",
    "self_improvement": "self-improvement",
    "meta_harness": "meta-harness",
    "devin_session_mining": "devin-session-mining",
}

_PRESERVED_COLON_PREFIXES = ("path:", "edge:", "trio:")
_PROJECT_PREFIXES = ("ws:", "project:")
_FREEZE_TAGS = frozenset({"frozen", "human-curated"})
_STALENESS_PROTECTED = frozenset(
    {"human", "human-curated", "frozen", "pinned", "curator-beacon", "operator", "curator"}
)
_STOPWORD_TAGS = frozenset(
    {
        "active",
        "handoff",
        "context",
        "auto-handoff",
        "task-receipt",
        "done",
        "failed",
        "blocked",
        "swarm",
        "global",
        "local",
    }
)


def _coerce_tags(raw: Any) -> list[str]:
    if isinstance(raw, str):
        return [t.strip() for t in raw.strip("[]").split(",") if t.strip()]
    if isinstance(raw, (list, tuple)):
        return [str(t).strip() for t in raw if str(t).strip()]
    return []


def _normalize_tag_token(raw_tag: str) -> str:
    cleaned = raw_tag.strip().lstrip("#").lower()
    if not cleaned:
        return ""
    for prefix in (*_PRESERVED_COLON_PREFIXES, *_PROJECT_PREFIXES):
        if cleaned.startswith(prefix):
            head, tail = cleaned.split(":", 1)
            if head == "path":
                return f"{head}:{tail.strip()}"
            return f"{head}:{tail.strip().replace('_', '-')}"
    normalized = cleaned.replace("_", "-")
    return _TAG_ALIASES.get(normalized, _TAG_ALIASES.get(cleaned, normalized))


def canonicalize_tags(tags: list[str], project: str = "") -> tuple[list[str], str]:
    """Normalize tag casing/separators, map aliases, and infer project from ws:/project: tags."""
    inferred_project = str(project or "").strip()
    seen: set[str] = set()
    result: list[str] = []

    for raw_tag in tags:
        token = _normalize_tag_token(str(raw_tag))
        if not token:
            continue
        if token.startswith(_PROJECT_PREFIXES):
            _, proj_name = token.split(":", 1)
            proj_name = proj_name.strip()
            if not inferred_project and proj_name:
                norm_proj = memory._normalize_project_slug(proj_name)
                if norm_proj and not memory._EDGE_WS_HASH_RE.fullmatch(norm_proj):
                    inferred_project = norm_proj
            continue
        if token not in seen:
            seen.add(token)
            result.append(token)

    return result, inferred_project


def _parse_expires_ts(raw: Any) -> float | None:
    """Parse an explicit frontmatter ``expires`` ISO-8601 date/datetime into a UTC timestamp."""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        s = f"{s}T23:59:59+00:00"
    elif s.endswith(("Z", "z")):
        s = f"{s[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).timestamp()


def _note_mtime(meta: dict[str, Any], path: Path) -> float:
    ts_raw = meta.get("timestamp")
    if isinstance(ts_raw, str) and ts_raw.strip():
        try:
            iso = ts_raw.strip().replace("Z", "+00:00")
            return datetime.fromisoformat(iso).timestamp()
        except ValueError:
            pass
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _iter_vault_dirs(workspace_dir: str, scope: str) -> list[tuple[Path, str]]:
    resolved = memory._resolve_scope_dirs(workspace_dir, scope)
    return [(d, s_name) for d, s_name in resolved if d.is_dir()]


def normalize_vault_tags(
    workspace_dir: str,
    *,
    scope: str = "all",
    dry_run: bool = False,
) -> dict[str, int]:
    """Deterministically normalize tags and infer missing project fields across vault notes."""
    scanned = 0
    updated = 0
    tags_normalized = 0
    projects_inferred = 0

    for mem_dir, _ in _iter_vault_dirs(workspace_dir, scope):
        conn = None
        try:
            for file_p in sorted(mem_dir.glob("*.md")):
                if file_p.name.startswith("_"):
                    continue
                scanned += 1
                raw_text = file_p.read_text(encoding="utf-8", errors="replace")
                meta, body = memory._parse_frontmatter(raw_text)
                if not meta:
                    continue
                orig_tags = _coerce_tags(meta.get("tags"))
                lower_tags = {t.lower().lstrip("#") for t in orig_tags}
                origin = str(meta.get("origin") or meta.get("source") or "").strip().lower()
                if origin in _STALENESS_PROTECTED or (lower_tags & _FREEZE_TAGS):
                    continue

                orig_project = str(meta.get("project") or "").strip()
                new_tags, new_project = canonicalize_tags(orig_tags, project=orig_project)

                tags_changed = new_tags != orig_tags
                project_changed = bool(new_project) and new_project != orig_project
                if not tags_changed and not project_changed:
                    continue

                updated += 1
                if tags_changed:
                    tags_normalized += 1
                if project_changed:
                    projects_inferred += 1

                if dry_run:
                    continue

                meta["tags"] = new_tags
                if project_changed:
                    meta["project"] = new_project
                new_doc = memory.sanitize_for_storage(memory._serialize_frontmatter(meta, body))
                tmp = file_p.with_suffix(".md.tmp")
                tmp.write_text(new_doc, encoding="utf-8")
                os.replace(tmp, file_p)

                if conn is None:
                    conn = memory._get_index_db(mem_dir)
                memory._index_memory_file(mem_dir, conn, file_p)
            if conn is not None:
                conn.commit()
        finally:
            if conn is not None:
                conn.close()

    return {
        "scanned": scanned,
        "updated": updated,
        "tags_normalized": tags_normalized,
        "projects_inferred": projects_inferred,
    }


def _substantive_tokens(tags: list[str]) -> tuple[set[str], set[str]]:
    path_tags: set[str] = set()
    topic_tags: set[str] = set()
    for tag in tags:
        norm = tag.lower().lstrip("#")
        if not norm or norm in _STOPWORD_TAGS:
            continue
        if norm.startswith("path:"):
            path_tags.add(norm)
        else:
            topic_tags.add(norm)
    return path_tags, topic_tags


def soft_deprecate_stale_notes(
    workspace_dir: str,
    *,
    scope: str = "all",
    receipt_ttl_days: int = 21,
    handoff_ttl_days: int = 45,
    candidate_lesson_ttl_days: int = 30,
    auto_lesson_ttl_days: int = 60,
    dry_run: bool = False,
    now_ts: float | None = None,
) -> dict[str, int]:
    """Soft-deprecate stale task receipts and superseded handoff/context notes without deleting history."""
    ref_now = time.time() if now_ts is None else float(now_ts)
    receipt_cutoff = ref_now - (receipt_ttl_days * 86400.0)
    handoff_cutoff = ref_now - (handoff_ttl_days * 86400.0)
    candidate_lesson_cutoff = ref_now - (candidate_lesson_ttl_days * 86400.0)
    auto_lesson_cutoff = ref_now - (auto_lesson_ttl_days * 86400.0)

    records: list[dict[str, Any]] = []
    for mem_dir, scope_name in _iter_vault_dirs(workspace_dir, scope):
        for file_p in sorted(mem_dir.glob("*.md")):
            if file_p.name.startswith("_"):
                continue
            raw_text = file_p.read_text(encoding="utf-8", errors="replace")
            meta, _ = memory._parse_frontmatter(raw_text)
            if not meta:
                continue
            mid = str(meta.get("id") or file_p.stem)
            status = str(meta.get("status") or "active").strip().lower()
            kind = str(meta.get("kind") or "context").strip().lower()
            tags = _coerce_tags(meta.get("tags"))
            lower_tags = {t.lower().lstrip("#") for t in tags}
            origin = str(meta.get("origin") or meta.get("source") or "").strip().lower()
            compiled_truth = bool(meta.get("compiled_truth"))
            mtime = _note_mtime(meta, file_p)
            expires_val = meta.get("expires")
            expires_raw = expires_val.strip() if isinstance(expires_val, str) else ""
            expires_ts = _parse_expires_ts(expires_val)
            records.append(
                {
                    "id": mid,
                    "scope": scope_name,
                    "status": status,
                    "kind": kind,
                    "project": str(meta.get("project") or "").strip().lower(),
                    "tags": tags,
                    "lower_tags": lower_tags,
                    "origin": origin,
                    "compiled_truth": compiled_truth,
                    "mtime": mtime,
                    "expires_raw": expires_raw,
                    "expires_ts": expires_ts,
                }
            )

    active_by_project: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        if rec["status"] == "active":
            active_by_project.setdefault(rec["project"], []).append(rec)

    expired_notes = 0
    deprecated_receipts = 0
    superseded_handoffs = 0
    needs_review_count = 0
    deprecated_stale_candidates = 0
    stale_auto_lessons = 0

    for rec in records:
        if rec["status"] not in ("active", "candidate"):
            continue
        if rec["compiled_truth"]:
            continue
        if rec["origin"] in _STALENESS_PROTECTED or (rec["lower_tags"] & _STALENESS_PROTECTED):
            continue

        # Rule 0: Explicit frontmatter `expires` date/timestamp (all kinds, unless protected)
        if rec["expires_ts"] is not None and rec["expires_ts"] < ref_now:
            if dry_run:
                expired_notes += 1
            elif memory.set_memory_status(
                workspace_dir=workspace_dir,
                memory_id=rec["id"],
                status="deprecated",
                reason=f"Curator explicit expires ({rec['expires_raw'][:32]})",
                scope=rec["scope"],
            ):
                expired_notes += 1
            else:
                logger.warning("Failed to soft-deprecate expired note %s", rec["id"])
            continue

        if rec["status"] == "candidate":
            if (
                rec["kind"] == "lesson"
                and "envfact" not in rec["lower_tags"]
                and rec["mtime"] < candidate_lesson_cutoff
            ):
                deprecated_stale_candidates += 1
                if not dry_run:
                    memory.set_memory_status(
                        workspace_dir=workspace_dir,
                        memory_id=rec["id"],
                        status="deprecated",
                        reason=f"Curator unconfirmed candidate TTL (>{candidate_lesson_ttl_days}d)",
                        scope=rec["scope"],
                    )
            continue

        if rec["status"] == "active" and rec["kind"] == "lesson":
            if (
                "meta-harness" in rec["lower_tags"]
                and "envfact" not in rec["lower_tags"]
                and rec["mtime"] < auto_lesson_cutoff
            ):
                stale_auto_lessons += 1
                if not dry_run:
                    memory.set_memory_status(
                        workspace_dir=workspace_dir,
                        memory_id=rec["id"],
                        status="deprecated",
                        reason=f"Curator stale auto-lesson TTL (>{auto_lesson_ttl_days}d)",
                        scope=rec["scope"],
                    )
            continue

        if rec["kind"] == "decision":
            continue

        # Rule A: Old task-receipt / auto-handoff notes
        if rec["kind"] == "handoff" and (rec["lower_tags"] & {"task-receipt", "auto-handoff"}):
            if rec["mtime"] < receipt_cutoff:
                deprecated_receipts += 1
                if not dry_run:
                    memory.set_memory_status(
                        workspace_dir=workspace_dir,
                        memory_id=rec["id"],
                        status="deprecated",
                        reason=f"Curator receipt TTL (>{receipt_ttl_days}d)",
                        scope=rec["scope"],
                    )
            continue

        # Rule B: Old handoff/context notes with a newer same-project successor
        if rec["kind"] in ("handoff", "context") and rec["mtime"] < handoff_cutoff:
            old_paths, old_topics = _substantive_tokens(rec["tags"])
            successor: dict[str, Any] | None = None
            for cand in active_by_project.get(rec["project"], []):
                if cand["id"] == rec["id"] or cand["mtime"] <= rec["mtime"]:
                    continue
                cand_paths, cand_topics = _substantive_tokens(cand["tags"])
                if (old_paths & cand_paths) or len(old_topics & cand_topics) >= 2:
                    if successor is None or cand["mtime"] > successor["mtime"]:
                        successor = cand

            if successor is not None:
                superseded_handoffs += 1
                if not dry_run:
                    memory.set_memory_status(
                        workspace_dir=workspace_dir,
                        memory_id=rec["id"],
                        status="superseded",
                        superseded_by=successor["id"],
                        reason=f"Curator superseded by {successor['id']} (>{handoff_ttl_days}d)",
                        scope=rec["scope"],
                    )
            else:
                needs_review_count += 1

    return {
        "scanned": len(records),
        "expired_notes": expired_notes,
        "deprecated_receipts": deprecated_receipts,
        "superseded_handoffs": superseded_handoffs,
        "needs_review_count": needs_review_count,
        "deprecated_stale_candidates": deprecated_stale_candidates,
        "stale_auto_lessons": stale_auto_lessons,
    }
