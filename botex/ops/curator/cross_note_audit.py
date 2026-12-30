# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Bounded advisory-only cross-note duplicate/contradiction audit.

The selector is deterministic and cheap: notes are grouped per project and
only feature-sharing pairs are scored. Verdicts never mutate memory markdown;
actionable outcomes are persisted solely as HITL advisory JSON records.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from botex.memory import memory
from botex.ops.curator.prompts import build_cross_note_audit_prompt
from botex.ops.curator.tag_taxonomy import _substantive_tokens
from botex.tools.security import mask_secrets

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
MAX_ADVISORY_ENTRIES = 500
SEEN_RETENTION_DAYS = 90
_MAX_PAIR_CHECKS_PER_PROJECT = 5000
_MAX_TOTAL_PAIR_CHECKS = 50000

_VALID_RELATIONS_MAP = {
    "distinct": "distinct",
    "duplicate": "duplicate",
    "contradicts": "contradicts",
    "supersedes": "supersedes",
    "suggest_expires": "suggest_expires",
}
_ACTIONABLE_RELATIONS = frozenset({"duplicate", "contradicts", "supersedes", "suggest_expires"})
_PROTECTED_ORIGINS = frozenset({"human", "human-curated", "operator", "curator", "frozen"})
_PROTECTED_TAGS = frozenset(
    {
        "human",
        "human-curated",
        "operator",
        "curator",
        "frozen",
        "swarm-constitution",
        "compiled_truth",
        "compiled-truth",
    }
)
_TARGET_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_TITLE_TOKEN_RE = re.compile(r"[a-z0-9]+")
_TITLE_STOPWORDS = frozenset(
    {"the", "and", "for", "with", "lesson", "decision", "note", "meta", "general"}
)


def _curator_dir(workspace_dir: str) -> Path:
    return Path(workspace_dir).resolve() / ".botex" / "curator"


def _seen_path(workspace_dir: str) -> Path:
    return _curator_dir(workspace_dir) / "cross_note_seen.json"


def _advisory_path(workspace_dir: str) -> Path:
    return _curator_dir(workspace_dir) / "cross_note_advisory.json"


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _coerce_tags(raw: Any) -> list[str]:
    if isinstance(raw, str):
        return [t.strip() for t in raw.strip("[]").split(",") if t.strip()]
    if isinstance(raw, (list, tuple, set)):
        return [str(t).strip() for t in raw if str(t).strip()]
    return []


def _parse_ts(raw: Any) -> Optional[float]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).timestamp()


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _title_tokens(title: str) -> set[str]:
    return {
        tok
        for tok in _TITLE_TOKEN_RE.findall(str(title or "").lower())
        if len(tok) >= 3 and tok not in _TITLE_STOPWORDS
    }


def _is_protected_note(note: dict[str, Any]) -> bool:
    origin = str(note.get("origin") or "").strip().lower()
    if origin in _PROTECTED_ORIGINS:
        return True
    tags = {str(t).strip().lower().lstrip("#") for t in (note.get("tags") or [])}
    if tags & _PROTECTED_TAGS:
        return True
    return bool(note.get("compiled_truth"))


def _load_candidate_notes(workspace_dir: str, scope: str) -> list[dict[str, Any]]:
    notes: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for mem_dir, scope_name in memory._resolve_scope_dirs(str(workspace_dir), scope):
        if not mem_dir.is_dir():
            continue
        for file_p in sorted(mem_dir.glob("*.md")):
            if not file_p.is_file() or file_p.name.startswith("_"):
                continue
            resolved = os.path.normcase(os.path.abspath(str(file_p)))
            if resolved in seen_paths:
                continue
            seen_paths.add(resolved)
            try:
                raw = file_p.read_text(encoding="utf-8", errors="replace")
                meta, body = memory._parse_frontmatter(raw)
                sort_ts = _parse_ts(meta.get("timestamp")) if isinstance(meta, dict) else None
                mtime = float(sort_ts) if sort_ts is not None else float(file_p.stat().st_mtime)
            except OSError:
                continue
            if not isinstance(meta, dict):
                continue
            kind = str(meta.get("kind") or "").strip().lower()
            if kind not in ("lesson", "decision"):
                continue
            status = str(meta.get("status") or "active").strip().lower()
            if status != "active":
                continue
            project = memory._normalize_project_slug(meta.get("project"))
            if project == "_unassigned":
                project = ""
            if not project:
                continue
            mid = str(meta.get("id") or file_p.stem).strip()
            if not mid:
                continue
            tags = _coerce_tags(meta.get("tags"))
            path_tags, topic_tags = _substantive_tokens(tags)
            title = str(meta.get("title") or mid)
            if sort_ts is None:
                sort_ts = mtime
            notes.append(
                {
                    "id": mid,
                    "title": title,
                    "kind": kind,
                    "status": status,
                    "project": project,
                    "scope": str(scope_name or "local"),
                    "origin": str(meta.get("origin") or meta.get("source") or "").strip().lower(),
                    "tags": tags,
                    "path_tags": path_tags,
                    "topic_tags": topic_tags,
                    "title_tokens": _title_tokens(title),
                    "timestamp": str(meta.get("timestamp") or ""),
                    "mtime": float(mtime),
                    "sort_ts": float(sort_ts),
                    "compiled_truth": bool(meta.get("compiled_truth")),
                    "content": str(body or ""),
                    "file_path": str(file_p),
                }
            )
    return notes


def _pair_key(note_a: dict[str, Any], note_b: dict[str, Any]) -> str:
    return (
        f"{note_a.get('project')}|{note_a.get('scope')}:{note_a.get('id')}"
        f"|{note_b.get('scope')}:{note_b.get('id')}"
    )


def pair_hash(note_a: dict[str, Any], note_b: dict[str, Any]) -> str:
    return hashlib.sha256(_pair_key(note_a, note_b).encode("utf-8")).hexdigest()[:24]


def _load_seen(workspace_dir: str) -> dict[str, float]:
    path = _seen_path(workspace_dir)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    raw_pairs = data.get("pairs") if isinstance(data, dict) else None
    if not isinstance(raw_pairs, dict):
        return {}
    out: dict[str, float] = {}
    for key, val in raw_pairs.items():
        if isinstance(val, bool):
            continue
        if isinstance(val, (int, float)):
            out[str(key)] = float(val)
            continue
        parsed = _parse_ts(val)
        if parsed is not None:
            out[str(key)] = parsed
    return out


def _save_seen(workspace_dir: str, seen: dict[str, float], *, now_ts: float) -> None:
    cutoff = now_ts - (SEEN_RETENTION_DAYS * 86400.0)
    kept = {k: v for k, v in seen.items() if v >= cutoff}
    payload = {
        "schema_version": SCHEMA_VERSION,
        "updated_at": _iso_utc(now_ts),
        "pairs": dict(sorted(kept.items())),
    }
    _write_json_atomic(_seen_path(workspace_dir), payload)


def _feature_tokens(note: dict[str, Any]) -> set[tuple[str, str]]:
    features: set[tuple[str, str]] = set()
    for tag in note.get("path_tags") or set():
        features.add(("path", str(tag)))
    for tag in note.get("topic_tags") or set():
        features.add(("topic", str(tag)))
    for tok in note.get("title_tokens") or set():
        features.add(("title", str(tok)))
    return features


def _pair_score(note_a: dict[str, Any], note_b: dict[str, Any]) -> int:
    shared_paths = set(note_a.get("path_tags") or set()) & set(note_b.get("path_tags") or set())
    shared_topics = set(note_a.get("topic_tags") or set()) & set(note_b.get("topic_tags") or set())
    score = (3 * len(shared_paths)) + len(shared_topics)
    a_tokens = set(note_a.get("title_tokens") or set())
    b_tokens = set(note_b.get("title_tokens") or set())
    union = a_tokens | b_tokens
    if union and len(a_tokens & b_tokens) / len(union) >= 0.35:
        score += 2
    return score


def select_cross_note_pairs(
    workspace_dir: str,
    *,
    scope: str = "all",
    max_pairs: int = 10,
    cooldown_days: int = 14,
) -> list[tuple[dict, dict]]:
    """Select bounded same-project older/newer note pairs for advisory audit."""
    if max_pairs <= 0:
        return []
    notes = _load_candidate_notes(workspace_dir, scope)
    if len(notes) < 2:
        return []

    by_project: dict[str, list[dict[str, Any]]] = {}
    for note in notes:
        by_project.setdefault(str(note["project"]), []).append(note)

    now_ts = time.time()
    cooldown_seconds = max(0, cooldown_days) * 86400.0
    seen = _load_seen(workspace_dir)
    scored: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
    total_checks = 0

    for project in sorted(by_project):
        project_notes = sorted(
            by_project[project],
            key=lambda n: (
                float(n.get("sort_ts") or 0.0),
                str(n.get("id") or ""),
                str(n.get("scope") or ""),
            ),
        )
        feature_index: dict[tuple[str, str], list[int]] = {}
        for idx, note in enumerate(project_notes):
            for feature in _feature_tokens(note):
                feature_index.setdefault(feature, []).append(idx)

        candidate_indices: set[tuple[int, int]] = set()
        project_checks = 0
        exhausted = False
        for feature in sorted(feature_index):
            indices = feature_index[feature]
            for pos, left in enumerate(indices):
                for right in indices[pos + 1 :]:
                    if project_checks >= _MAX_PAIR_CHECKS_PER_PROJECT or (
                        total_checks >= _MAX_TOTAL_PAIR_CHECKS
                    ):
                        exhausted = True
                        break
                    pair = (left, right)
                    if pair not in candidate_indices:
                        candidate_indices.add(pair)
                        project_checks += 1
                        total_checks += 1
                if exhausted:
                    break
            if exhausted:
                break

        for left, right in sorted(candidate_indices):
            note_a = project_notes[left]
            note_b = project_notes[right]
            if note_a.get("id") == note_b.get("id") and note_a.get("scope") == note_b.get("scope"):
                continue
            if _is_protected_note(note_a):
                continue
            score = _pair_score(note_a, note_b)
            if score < 3:
                continue
            ph = pair_hash(note_a, note_b)
            seen_ts = seen.get(ph)
            if seen_ts is not None and (now_ts - seen_ts) < cooldown_seconds:
                continue
            scored.append((score, note_a, note_b))

    scored.sort(
        key=lambda item: (
            -item[0],
            -float(item[2].get("sort_ts") or 0.0),
            str(item[1].get("id") or ""),
            str(item[2].get("id") or ""),
        )
    )
    return [(note_a, note_b) for _score, note_a, note_b in scored[:max_pairs]]


def _iter_json_objects(text: str):
    pos = 0
    n = len(text)
    while pos < n:
        start = text.find("{", pos)
        if start < 0:
            return
        depth = 0
        in_str = False
        esc = False
        end = -1
        for i in range(start, n):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
        if end < 0:
            pos = start + 1
            continue
        yield text[start:end]
        pos = end


def parse_cross_note_verdict(raw: Optional[str]) -> Optional[dict]:
    """Parse and validate one strict cross-note verdict without echoing raw enums."""
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text).strip()

    for obj_text in _iter_json_objects(text):
        try:
            payload = json.loads(obj_text)
        except (ValueError, TypeError):
            continue
        if not isinstance(payload, dict):
            continue
        required = {"relation", "target_id", "suggested_expires", "reason"}
        if not required.issubset(payload.keys()):
            continue
        relation_key = str(payload.get("relation") or "").strip().lower()
        relation = _VALID_RELATIONS_MAP.get(relation_key)
        if relation is None:
            return None
        target_id = str(payload.get("target_id") or "").strip()
        if target_id and not _TARGET_ID_RE.fullmatch(target_id):
            return None
        suggested_expires = str(payload.get("suggested_expires") or "").strip()
        if suggested_expires:
            if not _DATE_RE.fullmatch(suggested_expires):
                return None
            try:
                datetime.strptime(suggested_expires, "%Y-%m-%d")
            except ValueError:
                return None
        reason = _CONTROL_CHARS_RE.sub("", str(payload.get("reason") or ""))
        reason = mask_secrets(reason).strip()[:500]
        return {
            "relation": relation,
            "target_id": target_id,
            "suggested_expires": suggested_expires,
            "reason": reason,
        }
    return None


def _load_advisories(workspace_dir: str) -> dict[str, Any]:
    path = _advisory_path(workspace_dir)
    if not path.is_file():
        return {"schema_version": SCHEMA_VERSION, "entries": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"schema_version": SCHEMA_VERSION, "entries": []}
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        return {"schema_version": SCHEMA_VERSION, "entries": []}
    return data


def _append_advisories(workspace_dir: str, entries: list[dict[str, Any]], *, now_ts: float) -> int:
    if not entries:
        return 0
    data = _load_advisories(workspace_dir)
    existing = [e for e in data.get("entries", []) if isinstance(e, dict)]
    by_key = {(str(e.get("pair_hash") or ""), str(e.get("relation") or "")): e for e in existing}
    for entry in entries:
        key = (str(entry.get("pair_hash") or ""), str(entry.get("relation") or ""))
        by_key[key] = entry
    merged = list(by_key.values())
    merged.sort(key=lambda e: str(e.get("created_at") or ""))
    if len(merged) > MAX_ADVISORY_ENTRIES:
        merged = merged[-MAX_ADVISORY_ENTRIES:]
    payload = {
        "schema_version": SCHEMA_VERSION,
        "updated_at": _iso_utc(now_ts),
        "entries": merged,
    }
    _write_json_atomic(_advisory_path(workspace_dir), payload)
    return len(entries)


def _empty_stats(dry_run: bool) -> dict[str, Any]:
    return {
        "pairs_selected": 0,
        "pairs_evaluated": 0,
        "distinct": 0,
        "duplicates": 0,
        "contradictions": 0,
        "supersessions": 0,
        "expires_suggested": 0,
        "advisories": 0,
        "advisories_written": 0,
        "deferred": 0,
        "infra_errors": 0,
        "dry_run": bool(dry_run),
    }


async def run_cross_note_audit(
    workspace_dir: str,
    infer_fn: Callable[[str], Awaitable[Optional[str]]],
    *,
    scope: str = "all",
    max_pairs: int = 10,
    dry_run: bool = False,
    deadline: Optional[float] = None,
) -> dict:
    """Evaluate selected pairs and write strictly advisory HITL findings."""
    stats = _empty_stats(dry_run)
    pairs = select_cross_note_pairs(workspace_dir, scope=scope, max_pairs=max_pairs)
    stats["pairs_selected"] = len(pairs)
    if not pairs:
        return stats

    consecutive_infra_errors = 0
    seen_updates: dict[str, float] = {}
    advisory_entries: list[dict[str, Any]] = []

    for idx, (note_a, note_b) in enumerate(pairs):
        if deadline is not None and time.time() >= deadline:
            stats["deferred"] += len(pairs) - idx
            break
        if consecutive_infra_errors >= 2:
            stats["deferred"] += len(pairs) - idx
            break

        prompt = build_cross_note_audit_prompt(
            note_a,
            note_a.get("content") or "",
            note_b,
            note_b.get("content") or "",
        )
        try:
            raw_resp = await infer_fn(prompt)
        except Exception as exc:
            logger.warning(
                "Cross-note audit inference error for %s/%s: %s",
                note_a.get("id"),
                note_b.get("id"),
                type(exc).__name__,
            )
            raw_resp = None

        verdict = parse_cross_note_verdict(raw_resp)
        if verdict is None:
            consecutive_infra_errors += 1
            stats["infra_errors"] += 1
            stats["deferred"] += 1
            continue

        consecutive_infra_errors = 0
        stats["pairs_evaluated"] += 1
        relation = verdict["relation"]
        ph = pair_hash(note_a, note_b)
        now_ts = time.time()
        seen_updates[ph] = now_ts

        if relation == "distinct":
            stats["distinct"] += 1
            continue

        if relation in _ACTIONABLE_RELATIONS:
            if relation == "duplicate":
                stats["duplicates"] += 1
            elif relation == "contradicts":
                stats["contradictions"] += 1
            elif relation == "supersedes":
                stats["supersessions"] += 1
            elif relation == "suggest_expires":
                stats["expires_suggested"] += 1

            stats["advisories"] += 1
            advisory_entries.append(
                {
                    "created_at": _iso_utc(now_ts),
                    "pair_hash": ph,
                    "relation": relation,
                    "target_id": str(note_a.get("id") or ""),
                    "target_scope": str(note_a.get("scope") or ""),
                    "llm_target_id": verdict.get("target_id") or "",
                    "note_a": str(note_a.get("id") or ""),
                    "note_b": str(note_b.get("id") or ""),
                    "note_a_scope": str(note_a.get("scope") or ""),
                    "note_b_scope": str(note_b.get("scope") or ""),
                    "project": str(note_a.get("project") or ""),
                    "suggested_expires": verdict.get("suggested_expires") or "",
                    "reason": verdict.get("reason") or "",
                    "note_a_title": mask_secrets(str(note_a.get("title") or ""))[:200],
                    "note_b_title": mask_secrets(str(note_b.get("title") or ""))[:200],
                    "status": "pending_review",
                }
            )

    now_ts = time.time()
    if not dry_run:
        if seen_updates:
            try:
                seen = _load_seen(workspace_dir)
                seen.update(seen_updates)
                _save_seen(workspace_dir, seen, now_ts=now_ts)
            except OSError as exc:
                logger.warning("Cross-note seen-state write failed: %s", type(exc).__name__)
        if advisory_entries:
            try:
                stats["advisories_written"] = _append_advisories(
                    workspace_dir, advisory_entries, now_ts=now_ts
                )
            except OSError as exc:
                logger.warning("Cross-note advisory write failed: %s", type(exc).__name__)

    return stats
