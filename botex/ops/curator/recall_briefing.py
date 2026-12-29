# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""
Pre-compiled per-project recall briefings — compile side (plan 055).
====================================================================

Nightly, LLM-compiled project digests served later as zero-LLM first-line
recall answers. Design notes (vetted in plan 055, do not relitigate):

* Metadata lives in a machine-readable HTML comment at the top of the note
  body, not in custom frontmatter — ``save_memory`` rejects unknown kwargs.
* Briefings cover shared-brain projects only: workspace-local notes are
  excluded from selection and sources in v1; notes are saved to the global
  scope so every workspace's recall can find them.
* Freshness is structural + age: an unchanged inputs hash within
  ``BRIEFING_MAX_AGE_H`` skips recompilation; content drift changes the
  hash and forces a nightly recompile.
* Inference output is plain markdown (never JSON) — the lenient-parser
  failure class is avoided entirely.
"""

from __future__ import annotations

import hashlib
import re
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Tuple

from botex import memory
from botex.ops.curator.prompts import build_recall_briefing_user_prompt
from botex.skills.skills import has_injection_pattern
from botex.tools.security import mask_secrets

BRIEFING_TAG = "recall-brief"
BRIEFING_KIND = "context"
BRIEFING_ORIGIN = "curator"
BRIEFING_MAX_AGE_H = 72.0
BRIEFING_MAX_TOKENS = 1200
BRIEFING_MAX_NOTES_PER_PROJECT = 40
BRIEFING_NOTE_CHAR_CAP = 1000

_BRIEFING_MIN_NOTES = 3
_BRIEFING_MAX_SUPERSEDED = 10
_DRIFT_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")

BRIEFING_HEADER_RE = re.compile(
    r"<!--\s*recall-briefing\s+v(?P<version>\d+)\s+"
    r"project=(?P<project>[a-zA-Z0-9_\-]+)\s+"
    r"generated=(?P<generated>[0-9T:+\-.]+(?:Z|z)?)\s+"
    r"inputs=sha256:(?P<inputs>[0-9a-f]{64})\s+"
    r"(?:drift_sha=(?P<drift_sha>[0-9a-fA-F]{7,40})\s+)?"
    r"sources=(?P<sources>[a-zA-Z0-9_\-,\.]*)\s*-->"
)

_WIKILINK_RE = re.compile(r"\[\[([a-zA-Z0-9_\-\./]+)(?:\|([^\[\]\n\r]+))?\]\]")

# Required briefing sections; English (prompt-mandated) plus tolerated PL forms.
_SECTION_ALIASES: Dict[str, Tuple[str, ...]] = {
    "decisions": ("decisions", "decision", "decyzje"),
    "conventions": ("conventions", "konwencje"),
    "gotchas": ("gotchas", "gotcha", "pułapki"),
    "open_threads": ("open threads", "open questions", "otwarte wątki", "otwarte pytania"),
}

InferFn = Callable[[str], Awaitable[Optional[str]]]


def parse_briefing_header(content: str) -> Optional[Dict[str, Any]]:
    """Parse the ``<!-- recall-briefing ... -->`` header from a note body, or None."""
    match = BRIEFING_HEADER_RE.search(str(content or ""))
    if not match:
        return None
    sources = [s.strip() for s in (match.group("sources") or "").split(",") if s.strip()]
    parsed = {
        "version": int(match.group("version")),
        "project": match.group("project"),
        "generated": match.group("generated"),
        "inputs": f"sha256:{match.group('inputs')}",
        "sources": sources,
    }
    drift_sha = _normalize_drift_sha(match.group("drift_sha"))
    if drift_sha:
        parsed["drift_sha"] = drift_sha
    return parsed


def _normalize_drift_sha(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if _DRIFT_SHA_RE.fullmatch(text) else ""


def compute_inputs_hash(notes: Iterable[Dict[str, Any]], drift_sha: str = "") -> str:
    """Order-independent sha256 over source notes plus optional workspace drift."""
    pairs = []
    for note in notes or []:
        nid = str((note or {}).get("id") or "")
        content = str((note or {}).get("content") or "")
        pairs.append(f"{nid}:{hashlib.sha256(content.encode('utf-8')).hexdigest()}")
    clean_drift = _normalize_drift_sha(drift_sha)
    if clean_drift:
        pairs.append(f"__workspace_drift__:{clean_drift}")
    joined = "\n".join(sorted(pairs))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def select_briefing_projects(
    workspace_dir: str,
    min_notes: int = _BRIEFING_MIN_NOTES,
    max_projects: Optional[int] = 8,
) -> List[Tuple[str, int]]:
    """Rank shared-brain projects by durable active-note count (desc), name as tiebreak."""
    counts: Dict[str, int] = {}
    for entry in _search_active_notes(workspace_dir):
        slug = memory._normalize_project_slug(entry.get("project"))
        if not slug or slug == "_unassigned":
            continue
        counts[slug] = counts.get(slug, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    eligible = [(slug, count) for slug, count in ranked if count >= min_notes]
    if max_projects is None:
        return eligible
    return eligible[:max_projects]


def validate_briefing_body(
    body: str,
    source_ids: Iterable[str],
    max_tokens: int = BRIEFING_MAX_TOKENS,
) -> str:
    """Sanitize an LLM-drafted briefing: strip foreign citations, require the
    four sections (raises ``ValueError``), enforce the token cap."""
    text = _strip_outer_code_fence(str(body or "").strip())
    text = _strip_superseded_section(text)
    text = _strip_foreign_citations(text, source_ids)
    _require_sections(text)
    capped = _enforce_token_cap(text, max_tokens)
    _require_sections(capped)
    return capped


async def compile_project_briefing(
    workspace_dir: str,
    project: str,
    notes: List[Dict[str, Any]],
    infer_fn: InferFn,
    superseded_notes: Optional[List[Dict[str, Any]]] = None,
) -> Optional[str]:
    """Compile one project briefing via ``infer_fn``; None on any failure."""
    prompt_notes = []
    for note in notes or []:
        copy = dict(note)
        copy["content"] = str(note.get("content") or "")[:BRIEFING_NOTE_CHAR_CAP]
        prompt_notes.append(copy)
    user_prompt = build_recall_briefing_user_prompt(project, prompt_notes)
    raw = await infer_fn(user_prompt)
    if not raw or not str(raw).strip():
        return None
    body = str(raw).strip()
    if has_injection_pattern(body):
        return None
    source_ids = {str(note.get("id") or "") for note in notes or []}
    superseded_section = _render_superseded_section(superseded_notes)
    suffix = f"\n\n{superseded_section}" if superseded_section else ""
    reserved = memory._estimate_tokens(suffix) + 2 if suffix else 0
    llm_cap = max(100, BRIEFING_MAX_TOKENS - reserved)
    try:
        validated = validate_briefing_body(body, source_ids, max_tokens=llm_cap)
    except ValueError:
        return None
    return validated + suffix


async def run_briefing_compilation(
    workspace_dir: str,
    infer_fn: InferFn,
    deadline: Optional[float] = None,
    min_notes: int = _BRIEFING_MIN_NOTES,
    max_projects: Optional[int] = 8,
) -> Dict[str, Any]:
    """Compile missing/stale briefings; ``max_projects`` bounds inference calls per run."""
    discovered = select_briefing_projects(workspace_dir, min_notes=min_notes, max_projects=None)
    if deadline is not None and time.time() >= deadline:
        return {
            "ok": True,
            "compiled": 0,
            "results": [{"project": slug, "action": "deadline"} for slug, _count in discovered],
        }

    ordered: List[Dict[str, Any]] = []
    needs_compile: List[Dict[str, Any]] = []
    for order, (slug, note_count) in enumerate(discovered):
        info: Dict[str, Any] = {"project": slug, "note_count": note_count, "order": order}
        notes = _gather_project_notes(workspace_dir, slug)
        if not notes:
            info["result"] = {"project": slug, "action": "no_sources"}
            ordered.append(info)
            continue
        superseded_notes = _gather_superseded_notes(workspace_dir, slug)
        drift_sha = _latest_workspace_drift_sha(slug)
        hash_notes = list(notes) + _superseded_hash_entries(superseded_notes)
        inputs_hash = compute_inputs_hash(hash_notes, drift_sha=drift_sha)
        existing = _find_existing_briefing(workspace_dir, slug)
        existing_header = (
            parse_briefing_header(str(existing.get("content") or "")) if existing else None
        )
        if (
            existing_header is not None
            and existing_header.get("inputs") == f"sha256:{inputs_hash}"
            and _age_hours(str(existing_header.get("generated") or "")) <= BRIEFING_MAX_AGE_H
        ):
            info["result"] = {
                "project": slug,
                "action": "skipped_unchanged",
                "briefing_id": existing.get("id"),
            }
        else:
            info.update(
                {
                    "notes": notes,
                    "superseded_notes": superseded_notes,
                    "drift_sha": drift_sha,
                    "inputs_hash": inputs_hash,
                    "existing": existing,
                    "existing_header": existing_header,
                }
            )
            needs_compile.append(info)
        ordered.append(info)

    def _priority(item: Dict[str, Any]) -> tuple:
        if item.get("existing") is None:
            return (0, -int(item.get("note_count") or 0), str(item.get("project") or ""))
        generated = str((item.get("existing_header") or {}).get("generated") or "")
        return (1, -_age_hours(generated), str(item.get("project") or ""))

    needs_compile.sort(key=_priority)
    compile_results: Dict[str, Dict[str, Any]] = {}
    compiled = 0
    attempts = 0
    budget = max(0, int(max_projects)) if max_projects is not None else None
    for info in needs_compile:
        slug = str(info["project"])
        if deadline is not None and time.time() >= deadline:
            compile_results[slug] = {"project": slug, "action": "deadline"}
            continue
        if budget is not None and attempts >= budget:
            compile_results[slug] = {"project": slug, "action": "deferred_budget"}
            continue
        attempts += 1
        notes = list(info.get("notes") or [])
        try:
            body = await compile_project_briefing(
                workspace_dir,
                slug,
                notes,
                infer_fn,
                superseded_notes=list(info.get("superseded_notes") or []),
            )
        except Exception as exc:
            compile_results[slug] = {
                "project": slug,
                "action": "inference_error",
                "error": str(exc)[:200],
            }
            continue
        if body is None:
            compile_results[slug] = {"project": slug, "action": "inference_failed_or_invalid"}
            continue
        existing = info.get("existing")
        inputs_hash = str(info.get("inputs_hash") or "")
        save_res = memory.save_memory(
            workspace_dir=workspace_dir,
            memory_id=str(existing.get("id")) if existing and existing.get("id") else None,
            title=f"Recall Briefing: {slug}",
            content=_render_briefing_content(
                slug,
                inputs_hash,
                notes,
                body,
                drift_sha=str(info.get("drift_sha") or ""),
            ),
            kind=BRIEFING_KIND,
            tags=[BRIEFING_TAG, f"project:{slug}"],
            origin=BRIEFING_ORIGIN,
            scope="global",
            project=slug,
            status="active",
        )
        if not save_res.get("ok"):
            compile_results[slug] = {"project": slug, "action": "save_failed"}
            continue
        compiled += 1
        compile_results[slug] = {
            "project": slug,
            "action": "compiled",
            "briefing_id": save_res.get("id"),
            "sources": len(notes),
            "inputs": f"sha256:{inputs_hash}",
        }

    results = []
    for info in sorted(ordered, key=lambda item: int(item.get("order") or 0)):
        slug = str(info["project"])
        results.append(
            info.get("result")
            or compile_results.get(slug)
            or {"project": slug, "action": "no_sources"}
        )
    return {"ok": True, "compiled": compiled, "results": results}


def _scope_probe_dirs(workspace_dir: str) -> Dict[str, Optional[Path]]:
    """Physical dir per scope label, resolved once per batch — never per entry."""
    local_dir = Path(workspace_dir).resolve() / ".botex" / "memory"
    try:
        raw_g = memory.get_global_memory_dir()
        global_dir: Optional[Path] = Path(raw_g) if raw_g else None
    except Exception:
        global_dir = None
    try:
        raw_s = memory.get_swarm_memory_dir()
        swarm_dir: Optional[Path] = Path(raw_s) if raw_s else None
    except Exception:
        swarm_dir = None
    return {"local": local_dir, "global": global_dir, "swarm": swarm_dir}


def _resolve_note_file(entry: Dict[str, Any], dirs: Dict[str, Optional[Path]]) -> Optional[Path]:
    """Locate the vault file behind a search entry in its label's own dir.

    ``entry["path"]`` is a display label (``~/.botex/...``, ``swarm memory/...``),
    not a filesystem path, so resolution probes the scan's scope dir by note id.
    Only the label's own dir is probed: same-id twins exist by design (curator
    ``promote_to_global`` copies a lesson with its id intact), and borrowing a
    twin's file would read the wrong frontmatter scope. A miss degrades to the
    dir label downstream — the fallback value the scan already assigned."""
    nid = str(entry.get("id") or "").strip()
    if not nid:
        return None
    try:
        nid = memory._sanitize_id(nid)
    except Exception:
        return None
    cand = dirs.get(str(entry.get("scope") or "local"))
    if cand is None:
        return None
    probe = cand / f"{nid}.md"
    try:
        return probe if probe.is_file() else None
    except OSError:
        return None


def _effective_scope(entry: Dict[str, Any], dirs: Dict[str, Optional[Path]]) -> str:
    """The note's recorded intent: frontmatter ``scope:`` when parseable, else
    the scan's directory label.

    On collapsed-scope deployments (service home == repo dir) every scope
    directory resolves to the same path and dedup labels all entries ``local``
    regardless of writer intent — the frontmatter is the only surviving record.
    The full file is parsed (the indexer parses the same input): truncating the
    frontmatter would silently drop the closing marker on link-heavy notes and
    fall back to the very label this logic exists to correct. Only canonical
    scope values count — a malformed value degrades to the dir label, so a
    ``scope: local`` note can never slip in through a parse edge."""
    label = str(entry.get("scope") or "local")
    note_file = _resolve_note_file(entry, dirs)
    if note_file is not None:
        try:
            raw = note_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            raw = ""
        if raw:
            try:
                meta, _body = memory._parse_frontmatter(raw)
            except Exception:
                meta = {}
            fm_scope = memory._VALID_SCOPES_MAP.get(
                unicodedata.normalize("NFKC", str(meta.get("scope") or "")).strip().lower()
            )
            if fm_scope in ("local", "global", "swarm"):
                return fm_scope
    return label


def _search_active_notes(workspace_dir: str) -> List[Dict[str, Any]]:
    """Active global/swarm-scope notes usable as briefing inputs.

    Local-scope notes are excluded in v1; briefing notes and ledger nodes must
    never feed their own (re)compilation."""
    res = memory.search_memory(
        workspace_dir=workspace_dir,
        query="",
        scope="all",
        status="active",
        exclude_receipts=True,
    )
    if not res.get("ok"):
        return []
    dirs = _scope_probe_dirs(workspace_dir)
    entries: List[Dict[str, Any]] = []
    for entry in res.get("memories") or []:
        tags = {str(t).strip().lower() for t in (entry.get("tags") or [])}
        if BRIEFING_TAG in tags:
            continue
        if "auto-handoff" in tags:
            continue
        if memory._is_ledger_node(entry):
            continue
        eff = _effective_scope(entry, dirs)
        if eff == "local":
            continue
        # Propagate the resolved scope: on collapsed deployments the scan label
        # says "local" for every note, and downstream readers of entry["scope"]
        # must see the canonical frontmatter-derived value instead.
        entries.append({**entry, "scope": eff})
    return entries


def _gather_project_notes(
    workspace_dir: str,
    project: str,
    limit: int = BRIEFING_MAX_NOTES_PER_PROJECT,
) -> List[Dict[str, Any]]:
    """Project notes ranked by graph degree first, recency as tiebreak."""
    slug = memory._normalize_project_slug(project)
    pool = [
        entry
        for entry in _search_active_notes(workspace_dir)
        if memory._normalize_project_slug(entry.get("project")) == slug
    ]
    if not pool:
        return []
    degree: Dict[str, int] = {str(e.get("id") or ""): 0 for e in pool}
    for entry in pool:
        nid = str(entry.get("id") or "")
        for link in entry.get("links") or []:
            target = str(link).strip()
            if target and target != nid and target in degree:
                degree[target] += 1
                degree[nid] += 1
    pool.sort(
        key=lambda e: (degree.get(str(e.get("id") or ""), 0), str(e.get("timestamp") or "")),
        reverse=True,
    )
    return pool[:limit]


def _safe_briefing_id(value: Any) -> str:
    """Render only sanitized, secret-masked memory ids in deterministic sections."""
    masked = mask_secrets(str(value or "").strip().strip("[]"))
    try:
        return memory._sanitize_id(masked)
    except Exception:
        return ""


def _gather_superseded_notes(
    workspace_dir: str,
    project: str,
    limit: int = _BRIEFING_MAX_SUPERSEDED,
) -> List[Dict[str, Any]]:
    """Recent shared-scope superseded/deprecated notes carrying ``superseded_by``."""
    slug = memory._normalize_project_slug(project)
    if not slug:
        return []
    dirs = _scope_probe_dirs(workspace_dir)
    seen = set()
    out: List[Dict[str, Any]] = []
    for status in ("superseded", "deprecated"):
        res = memory.search_memory(
            workspace_dir=workspace_dir,
            query="",
            project=slug,
            scope="all",
            status=status,
            include_content=False,
        )
        if not res.get("ok"):
            continue
        for entry in res.get("memories") or []:
            raw_id = str(entry.get("id") or "")
            if not raw_id or raw_id in seen:
                continue
            if _effective_scope(entry, dirs) == "local":
                continue
            note_file = _resolve_note_file(entry, dirs)
            if note_file is None:
                continue
            try:
                meta, _body = memory._parse_frontmatter(
                    note_file.read_text(encoding="utf-8", errors="replace")
                )
            except Exception:
                continue
            old_id = _safe_briefing_id(raw_id)
            superseded_by = _safe_briefing_id(meta.get("superseded_by"))
            if not old_id or not superseded_by:
                continue
            out.append(
                {
                    "id": old_id,
                    "superseded_by": superseded_by,
                    "status": status,
                    "timestamp": str(meta.get("timestamp") or entry.get("timestamp") or ""),
                }
            )
            seen.add(raw_id)
    out.sort(
        key=lambda item: (str(item.get("timestamp") or ""), str(item.get("id") or "")), reverse=True
    )
    return out[: max(0, int(limit))]


def _superseded_hash_entries(superseded_notes: Iterable[Dict[str, Any]]) -> List[Dict[str, str]]:
    return [
        {
            "id": f"superseded:{str(note.get('id') or '')}",
            "content": f"{str(note.get('status') or '')}->{str(note.get('superseded_by') or '')}",
        }
        for note in superseded_notes or []
        if note.get("id") and note.get("superseded_by")
    ]


def _latest_workspace_drift_sha(project: str) -> str:
    """Latest Plan-158 reconciled SHA for ``project``; empty when unavailable."""
    slug = memory._normalize_project_slug(project)
    if not slug:
        return ""
    try:
        from botex.core.swarm_store import get_swarm_store_conn

        row = (
            get_swarm_store_conn()
            .execute(
                "SELECT last_reconciled_sha FROM workspace_drift_state "
                "WHERE project = ? AND last_reconciled_sha <> '' "
                "ORDER BY updated_at DESC LIMIT 1;",
                (slug,),
            )
            .fetchone()
        )
    except Exception:
        return ""
    if row is None:
        return ""
    try:
        value = row["last_reconciled_sha"]
    except (IndexError, KeyError, TypeError):
        try:
            value = row[0]
        except (IndexError, TypeError):
            value = ""
    return _normalize_drift_sha(value)


def _strip_superseded_section(text: str) -> str:
    """Drop model-authored Superseded sections; the compiler appends trusted data."""
    lines = str(text or "").splitlines()
    out: List[str] = []
    skipping = False
    skip_level = 0
    for line in lines:
        match = re.match(r"^(#{1,6})\s*(.+?)\s*:?\s*$", line)
        if match:
            level = len(match.group(1))
            title = match.group(2).strip().lower()
            if title == "superseded":
                skipping = True
                skip_level = level
                continue
            if skipping and level <= skip_level:
                skipping = False
        if not skipping:
            out.append(line)
    return "\n".join(out).strip()


def _render_superseded_section(superseded_notes: Optional[Iterable[Dict[str, Any]]]) -> str:
    rows = []
    for note in list(superseded_notes or [])[:_BRIEFING_MAX_SUPERSEDED]:
        old_id = _safe_briefing_id(note.get("id"))
        new_id = _safe_briefing_id(note.get("superseded_by"))
        if old_id and new_id:
            rows.append(f"- [[{old_id}]] -> [[{new_id}]]")
    if not rows:
        return ""
    return "## Superseded\n" + "\n".join(rows)


def _briefing_generated_sort_key(entry: Dict[str, Any], header: Dict[str, Any]) -> tuple:
    try:
        dt = datetime.fromisoformat(str(header.get("generated") or ""))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        generated_ts = dt.timestamp()
    except ValueError:
        generated_ts = float("-inf")
    return (generated_ts, str(entry.get("id") or ""))


def _deprecate_briefing_duplicate(
    workspace_dir: str, entry: Dict[str, Any], winner_id: str
) -> None:
    if not memory.set_memory_status(
        workspace_dir,
        str(entry.get("id") or ""),
        "deprecated",
        superseded_by=winner_id,
        reason="duplicate recall briefing reconciliation",
        scope="global",
    ):
        raise RuntimeError("failed to deprecate duplicate recall briefing")


def _find_existing_briefing(workspace_dir: str, project: str) -> Optional[Dict[str, Any]]:
    """Find the newest parseable global briefing, deprecating older duplicates."""
    slug = memory._normalize_project_slug(project)
    if not slug:
        return None
    res = memory.search_memory(
        workspace_dir=workspace_dir,
        query="",
        tag=BRIEFING_TAG,
        project=slug,
        scope="global",
        status="active",
    )
    parseable = []
    for entry in res.get("memories") or []:
        header = parse_briefing_header(str(entry.get("content") or ""))
        if header and memory._normalize_project_slug(str(header.get("project") or "")) == slug:
            parseable.append((entry, header))
    if not parseable:
        return None
    winner, _winner_header = max(parseable, key=lambda pair: _briefing_generated_sort_key(*pair))
    for duplicate, _header in parseable:
        if str(duplicate.get("id") or "") != str(winner.get("id") or ""):
            _deprecate_briefing_duplicate(workspace_dir, duplicate, str(winner.get("id") or ""))
    return winner


def _render_briefing_content(
    project: str,
    inputs_hash: str,
    notes: List[Dict[str, Any]],
    body: str,
    drift_sha: str = "",
) -> str:
    generated = datetime.now(timezone.utc).isoformat()
    source_ids = ",".join(str(n.get("id") or "") for n in notes if n.get("id"))
    clean_drift = _normalize_drift_sha(drift_sha)
    drift_attr = f"drift_sha={clean_drift} " if clean_drift else ""
    header = (
        f"<!-- recall-briefing v1 project={project} generated={generated} "
        f"inputs=sha256:{inputs_hash} {drift_attr}sources={source_ids} -->"
    )
    return f"{header}\n\n{body.strip()}"


def _strip_outer_code_fence(text: str) -> str:
    if not text.startswith("```"):
        return text
    lines = text.splitlines()
    if len(lines) >= 2 and lines[-1].strip() == "```":
        return "\n".join(lines[1:-1]).rstrip()
    return text


def _strip_foreign_citations(text: str, source_ids: Iterable[str]) -> str:
    allowed = {str(s) for s in (source_ids or set())}

    def _replace(match: re.Match) -> str:
        target = match.group(1).strip()
        if target in allowed:
            return match.group(0)
        alias = (match.group(2) or "").strip() if match.group(2) else ""
        return alias or target

    return _WIKILINK_RE.sub(_replace, text)


def _require_sections(text: str) -> None:
    headings = set()
    for match in re.finditer(r"^#{1,6}\s*(.+?)\s*:?\s*$", text, re.MULTILINE):
        headings.add(match.group(1).strip().lower())
    missing = [
        name
        for name, aliases in _SECTION_ALIASES.items()
        if not any(alias in headings for alias in aliases)
    ]
    if missing:
        raise ValueError(f"briefing missing required sections: {', '.join(missing)}")


def _enforce_token_cap(text: str, cap: int) -> str:
    """Trim trailing lines inside sections without deleting section headings.

    Policy: trim from the end of the last section first, then walk backwards;
    every markdown heading line is structural and is never removed. If the
    heading-only skeleton still exceeds ``cap``, keep the complete skeleton and
    return it over cap rather than corrupting the required structure.
    """
    if memory._estimate_tokens(text) <= cap:
        return text
    segments: List[List[str]] = []
    current: List[str] = []
    for line in str(text).splitlines():
        if re.match(r"^#{1,6}\s", line) and current:
            segments.append(current)
            current = [line]
        else:
            current.append(line)
    if current:
        segments.append(current)

    def _render() -> str:
        return "\n\n".join("\n".join(segment).strip() for segment in segments if segment).strip()

    trimmed = _render()
    while memory._estimate_tokens(trimmed) > cap:
        changed = False
        for segment in reversed(segments):
            if len(segment) > 1:
                segment.pop()
                changed = True
                break
        if not changed:
            break
        trimmed = _render()
    return trimmed


def _age_hours(generated: str) -> float:
    try:
        dt = datetime.fromisoformat(str(generated or ""))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (datetime.now(timezone.utc) - dt).total_seconds()
        if delta < 0:
            return float("inf")
        return delta / 3600.0
    except ValueError:
        return float("inf")


# ---------------------------------------------------------------------------
# Query-time serving side (plan 055 W2): coverage lookup + overlap gate.
# ---------------------------------------------------------------------------


def strip_briefing_header(content: str) -> str:
    """Briefing body without the machine-readable HTML comment header."""
    return BRIEFING_HEADER_RE.sub("", str(content or ""), count=1).strip()


def briefing_overlap_score(query: str, body: str) -> int:
    """Distinct non-stop query tokens (len >= 3) present in the briefing body.

    Mirrors the recall admission-gate vocabulary: stop tokens never count
    towards coverage, and the caller requires score >= _RECALL_MIN_COVERAGE.
    """
    tokens = {
        t
        for t in re.findall(r"[\w\-]{3,}", str(query or "").lower())
        if t not in memory._RECALL_STOP_TOKENS
    }
    if not tokens:
        return 0
    text = str(body or "").lower()
    return sum(1 for token in tokens if token in text)


def list_fresh_briefings(
    workspace_dir: str,
    max_age_h: float = BRIEFING_MAX_AGE_H,
) -> List[Dict[str, Any]]:
    """Active recall briefings inside the age window with structurally valid sources.

    Deterministic tag metadata lookup (never FTS): freshness means generated
    within ``max_age_h`` AND no source note missing/superseded/deprecated.
    Content drift is absorbed by the nightly idempotent recompile instead.
    """
    res = memory.search_memory(
        workspace_dir=workspace_dir,
        query="",
        tag=BRIEFING_TAG,
        scope="global",
        status="active",
    )
    if not res.get("ok"):
        return []
    out: List[Dict[str, Any]] = []
    for entry in res.get("memories") or []:
        content = str(entry.get("content") or "")
        header = parse_briefing_header(content)
        if header is None:
            continue
        entry_project = memory._normalize_project_slug(str(entry.get("project") or ""))
        header_project = memory._normalize_project_slug(str(header.get("project") or ""))
        if not entry_project or entry_project != header_project:
            continue
        if _age_hours(str(header.get("generated") or "")) > float(max_age_h):
            continue
        if not _sources_still_active(workspace_dir, header.get("sources") or []):
            continue
        out.append(
            {
                "id": str(entry.get("id") or ""),
                "project": str(header.get("project") or ""),
                "generated": str(header.get("generated") or ""),
                "sources": list(header.get("sources") or []),
                "content": content,
            }
        )
    return out


def _sources_still_active(workspace_dir: str, source_ids: Iterable[str]) -> bool:
    for sid in source_ids or []:
        try:
            res = memory.read_memory(workspace_dir=workspace_dir, memory_id=str(sid), scope="all")
        except Exception:
            return False
        if not res.get("ok"):
            return False
        meta = res.get("metadata") or {}
        if str(meta.get("status") or "active").strip().lower() != "active":
            return False
    return True


def parse_max_age_h(value: Any, default: float = BRIEFING_MAX_AGE_H) -> float:
    """Defensive numeric parse for operator-configured briefing freshness."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def build_briefing_answer(
    workspace_dir: str,
    query: str,
    nodes: List[Dict[str, Any]],
    project: Optional[str] = None,
    max_age_h: float = BRIEFING_MAX_AGE_H,
) -> Optional[Dict[str, Any]]:
    """Zero-LLM first-line recall answer from a fresh briefing, or None.

    Coverage = deterministic tag lookup + token-overlap admission gate; weak
    overlap returns None so the caller falls through to the LLM cascade.
    Shared by the MCP recall path and the worker bridge.
    """
    norm_project = memory._normalize_project_slug(str(project or ""))
    if not norm_project:
        return None
    try:
        briefings = list_fresh_briefings(workspace_dir, max_age_h=max_age_h)
    except Exception:
        return None
    best: Optional[tuple] = None
    for briefing in briefings:
        if memory._normalize_project_slug(str(briefing.get("project") or "")) != norm_project:
            continue
        body = strip_briefing_header(str(briefing.get("content") or ""))
        if not body:
            continue
        score = briefing_overlap_score(query, body)
        if score < memory._RECALL_MIN_COVERAGE:
            continue
        if best is None or score > best[0]:
            best = (score, briefing, body)
    if best is None:
        return None
    overlap, briefing, body = best
    digest_nodes = [
        n
        for n in nodes or []
        if BRIEFING_TAG not in {str(t).strip().lower() for t in (n.get("tags") or [])}
    ][:3]
    answer = body
    sources = [str(briefing.get("id") or "")]
    if digest_nodes:
        digest = memory.deterministic_recall(query, digest_nodes)
        digest_answer = str(digest.get("answer") or "").strip()
        if digest_answer:
            answer = body + "\n\n---\n\nPowiązane notatki:\n" + digest_answer
        sources.extend(str(n.get("id")) for n in digest_nodes if n.get("id"))
    return {
        "answer": answer,
        "sources": sources,
        "confidence": "HIGH" if overlap >= 4 else "MEDIUM",
        "tier_used": "briefing",
        "briefing_id": str(briefing.get("id") or ""),
        "briefing_generated": str(briefing.get("generated") or ""),
    }
