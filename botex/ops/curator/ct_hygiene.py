# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Deterministic hygiene for ``## Compiled Truth`` vault sections.

Two artifact classes accumulate that the synthesis phase never touches —
markerless sections are human-frozen by design, and re-application used to
leave orphaned residue when the synthesized text itself contained ``## ``
headings (the patch boundary scan stops at the first inner heading):

1. Garbage sections — empty shells, leaked task-prompt fragments, ephemeral
   session-status dumps. Corruption, not content: removal is maintenance.
2. Orphaned synthesis residue — sibling ``## `` sections after the CT
   heading that still carry ``<!-- curator:ct -->`` markers with stale
   hashes. Rebuilt from the newest decided truth proposal when one exists,
   dropped entirely otherwise.

Human-authored or frozen notes (``source=human``, ``human-curated`` /
``frozen`` / ``recall-brief`` tags, non-active status, ledger/system notes)
are never touched.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from botex import memory
from botex.memory import truth_proposals

logger = logging.getLogger(__name__)

_CT_TITLE = "compiled truth"
_MARKER_RE = re.compile(r"<!--\s*curator:ct\s+([0-9a-f]+)\s*-->", re.IGNORECASE)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_WIKILINK_RE = re.compile(r"\[\[[^\]\n]+\]\]")
_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(\S.*?)\s*$")

# Objective corruption artifacts — never legitimate synthesis output.
_PROMPT_ARTIFACT_RES = [
    re.compile(
        r"^#{2,4}[ \t]+(Original Prompt|Modified Files|GOAL|ROLE|CONSTRAINTS|"
        r"QUESTIONS TO RESOLVE|Setup|Feature under review|Review checklist|IMPORTANT)",
        re.IGNORECASE | re.MULTILINE,
    ),
    re.compile(r"Task Receipt", re.IGNORECASE),
    re.compile(r"```"),
    re.compile(r"\[REDACTED\]", re.IGNORECASE),
    re.compile(r"\brun_id\b", re.IGNORECASE),
    re.compile(r"^\s*-\s*\[[ xX]\]\s+`", re.MULTILINE),
]

# Ephemeral operational status mistaken for durable truth.
_EPHEMERAL_RES = [
    re.compile(r"Do not push or PR", re.IGNORECASE),
    re.compile(r"Final local gate", re.IGNORECASE),
    re.compile(r"Status:\s*`?(DONE|IN PROGRESS)", re.IGNORECASE),
    re.compile(r"currently required/in progress before PR", re.IGNORECASE),
]

_PROTECTED_TAGS = {"human-curated", "frozen", "recall-brief"}
_EMPTY_THRESHOLD = 30


def _markdown_sections(body: str) -> List[Dict[str, Any]]:
    """Split a markdown body into ATX sections with char spans (fence-aware)."""
    sections: List[Dict[str, Any]] = []
    open_secs: List[Dict[str, Any]] = []
    in_fence = False
    fence_marker = ""
    pos = 0
    for line in body.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            marker = stripped[:3]
            if not in_fence:
                in_fence = True
                fence_marker = marker
            elif marker == fence_marker:
                in_fence = False
        elif not in_fence:
            hm = _HEADING_RE.match(line)
            if hm:
                level = len(hm.group(1))
                while open_secs and open_secs[-1]["level"] >= level:
                    sec = open_secs.pop()
                    sec["end"] = pos
                    sections.append(sec)
                open_secs.append(
                    {
                        "level": level,
                        "title": hm.group(2).strip(),
                        "start": pos,
                        "content_start": pos + len(line),
                        "end": len(body),
                    }
                )
        pos += len(line)
    while open_secs:
        sec = open_secs.pop()
        sec["end"] = len(body)
        sections.append(sec)
    sections.sort(key=lambda s: s["start"])
    return sections


def _classify_ct(ct_text: str) -> Optional[str]:
    """Return a garbage reason for a Compiled Truth payload, or None."""
    for rx in _PROMPT_ARTIFACT_RES:
        if rx.search(ct_text):
            return "prompt_artifact"
    for rx in _EPHEMERAL_RES:
        if rx.search(ct_text):
            return "ephemeral_status"
    stripped = _MARKER_RE.sub("", ct_text)
    stripped = _HTML_COMMENT_RE.sub("", stripped)
    stripped = _WIKILINK_RE.sub("", stripped).strip()
    if len(stripped) < _EMPTY_THRESHOLD:
        return "empty"
    return None


def _is_protected(meta: Dict[str, Any], stem: str) -> bool:
    status = str(meta.get("status") or "active").strip().lower()
    if status != "active":
        return True
    src = str(meta.get("source") or meta.get("origin") or "").strip().lower()
    if src == "human":
        return True
    raw_tags = meta.get("tags") or []
    if isinstance(raw_tags, str):
        raw_tags = re.split(r"[\s,]+", raw_tags)
    tags = {str(t).strip().lower().lstrip("#") for t in raw_tags if str(t).strip()}
    if tags & _PROTECTED_TAGS:
        return True
    node = {"id": stem, "status": status, "tags": list(tags)}
    return bool(memory._is_ledger_node(node))


def _section_containing(sections: List[Dict[str, Any]], pos: int) -> Optional[Dict[str, Any]]:
    for sec in sections:
        if sec["start"] <= pos < sec["end"]:
            return sec
    return None


def _cut_spans(body: str, spans: List[Tuple[int, int]]) -> str:
    merged: List[Tuple[int, int]] = []
    for s, e in sorted(spans):
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    parts: List[str] = []
    pos = 0
    for s, e in merged:
        parts.append(body[pos:s])
        pos = e
    parts.append(body[pos:])
    return "".join(parts)


def _latest_decided(proposals: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    decided = [
        p
        for p in proposals
        if str(p.get("status") or "") in ("accepted", "auto")
        and str(p.get("truth_text") or "").strip()
    ]
    if not decided:
        return None
    # decided_at is only stamped by the human decide path; auto-applied and
    # retro-seeded rows carry created_at instead — fall back so "latest"
    # still means most recently recorded.
    return max(
        decided,
        key=lambda p: str(p.get("decided_at") or p.get("created_at") or ""),
    )


def _rewrite_note_body(file_path: Path, meta: Dict[str, Any], new_body: str) -> bool:
    try:
        meta["links"] = memory.extract_wikilinks(new_body)
        full_text = memory.sanitize_for_storage(memory._serialize_frontmatter(meta, new_body))
        file_path.write_text(full_text, encoding="utf-8")
        mem_dir = file_path.parent
        conn = memory._get_index_db(mem_dir)
        try:
            memory._index_memory_file(mem_dir, conn, file_path)
        finally:
            conn.close()
        return True
    except Exception as exc:
        logger.warning("ct_hygiene rewrite failed for %s: %s", file_path.name, exc)
        return False


def _hygiene_one(
    file_path: Path,
    workspace_dir: str,
    by_target: Dict[str, List[Dict[str, Any]]],
    stats: Dict[str, Any],
) -> None:
    raw = file_path.read_text(encoding="utf-8", errors="replace")
    meta, body = memory._parse_frontmatter(raw)
    stem = file_path.stem
    if _is_protected(meta, stem):
        stats["protected"] += 1
        return

    sections = _markdown_sections(body)
    ct = next((s for s in sections if s["title"].strip().lower() == _CT_TITLE), None)

    if ct is None:
        marked = [s for s in sections if _MARKER_RE.search(body[s["start"] : s["end"]])]
        if not marked:
            return
        new_body = _cut_spans(body, [(s["start"], s["end"]) for s in marked])
        meta["compiled_truth"] = False
        if _rewrite_note_body(file_path, meta, new_body):
            stats["dropped_orphans"].append({"id": stem, "reason": "no_ct_parent"})
        else:
            stats["errors"].append({"id": stem, "error": "rewrite_failed"})
        return

    ct_text = body[ct["content_start"] : ct["end"]]
    markers = [(m.start(), m.group(1).lower()) for m in _MARKER_RE.finditer(body)]
    tail_markers = [mk for mk in markers if mk[0] >= ct["start"]]
    residue = any(pos >= ct["end"] for pos, _ in tail_markers)
    garbage = _classify_ct(ct_text)

    if not residue and not garbage:
        stats["healthy"] += 1
        return

    anchor = _section_containing(sections, tail_markers[-1][0]) if tail_markers else None
    if anchor is not None:
        suffix = body[anchor["end"] :]
    else:
        following = [s for s in sections if s["start"] > ct["end"]]
        suffix = body[following[0]["start"] :] if following else ""

    prop = _latest_decided(by_target.get(stem, []))
    if prop is not None:
        truth_text = str(prop.get("truth_text") or "").strip()
        demoted = memory._demote_compiled_truth_headings(truth_text)
        cluster_hash = str(prop.get("cluster_hash") or "").strip()
        marker = f"<!-- curator:ct {cluster_hash} -->" if cluster_hash else ""
        ct_block = f"## Compiled Truth\n\n{demoted}\n\n{marker}\n\n"
        new_body = body[: ct["start"]] + ct_block + suffix
        meta["compiled_truth"] = True
        action = "repaired"
        reason = "residue" if residue else (garbage or "")
    elif garbage and not residue:
        new_body = body[: ct["start"]] + body[ct["end"] :]
        meta["compiled_truth"] = False
        action = "removed_garbage"
        reason = garbage or ""
    else:
        new_body = body[: ct["start"]] + suffix
        meta["compiled_truth"] = False
        action = "dropped_orphans"
        reason = "residue" if residue else (garbage or "")

    if _rewrite_note_body(file_path, meta, new_body):
        stats[action].append({"id": stem, "reason": reason})
    else:
        stats["errors"].append({"id": stem, "error": "rewrite_failed"})


def run_ct_hygiene(workspace_dir: str = ".", scope: str = "all") -> Dict[str, Any]:
    """Scan vault notes and clean garbage CT sections / synthesis residue."""
    stats: Dict[str, Any] = {
        "scanned": 0,
        "protected": 0,
        "healthy": 0,
        "removed_garbage": [],
        "repaired": [],
        "dropped_orphans": [],
        "errors": [],
    }
    try:
        props_res = truth_proposals.list_proposals(
            workspace_dir=workspace_dir, scope=scope, status="all", limit=1000
        )
        proposals = props_res.get("proposals") or []
    except Exception as exc:
        logger.warning("ct_hygiene proposal load failed: %s", exc)
        proposals = []

    by_target: Dict[str, List[Dict[str, Any]]] = {}
    for p in proposals:
        by_target.setdefault(str(p.get("target_id") or ""), []).append(p)

    for mem_dir, _sc in memory._resolve_scope_dirs(workspace_dir, scope):
        if not mem_dir.exists() or not mem_dir.is_dir():
            continue
        for file_p in sorted(mem_dir.glob("*.md")):
            if not file_p.is_file() or file_p.name.startswith("_"):
                continue
            stats["scanned"] += 1
            try:
                _hygiene_one(file_p, workspace_dir, by_target, stats)
            except Exception as exc:
                logger.warning("ct_hygiene note %s failed: %s", file_p.name, exc)
                stats["errors"].append({"id": file_p.stem, "error": str(exc)[:200]})
    return {"ok": True, **stats}
