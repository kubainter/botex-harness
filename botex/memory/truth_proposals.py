"""Human-in-the-loop review pipeline for Curator compiled-truth synthesis.

Instead of patching `## Compiled Truth` sections directly into notes during
the nightly run, the Curator records proposals here. A human accepts or
rejects them (PWA queue); the binary accept/reject outcome is aggregated per
prompt version and gates re-autonomization: a version with enough reviews and
a high acceptance rate earns back auto-apply, a drop below the revoke rate
sends it back to manual review.
"""

import difflib
import json
import logging
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from botex import memory as _mem

logger = logging.getLogger(__name__)

_TRUTH_TABLE = "truth_proposals"
_VALID_STATUSES = {"pending", "accepted", "rejected", "auto"}

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS truth_proposals (
    id TEXT PRIMARY KEY,
    target_id TEXT NOT NULL,
    truth_text TEXT NOT NULL,
    sources TEXT DEFAULT '[]',
    cluster_hash TEXT DEFAULT '',
    cluster_size INTEGER DEFAULT 0,
    prompt_version TEXT DEFAULT '',
    model TEXT DEFAULT '',
    confidence TEXT DEFAULT '',
    legacy INTEGER DEFAULT 0,
    status TEXT DEFAULT 'pending',
    created_at TEXT,
    decided_at TEXT,
    decided_by TEXT DEFAULT '',
    applied INTEGER DEFAULT 0
);
"""
_INDEX_SQL = [
    "CREATE INDEX IF NOT EXISTS idx_truth_proposals_status ON truth_proposals(status);",
    "CREATE INDEX IF NOT EXISTS idx_truth_proposals_target ON truth_proposals(target_id);",
    # Dedupe invariant: one row per (target, cluster state) regardless of
    # status — a rejected proposal must keep blocking re-synthesis until the
    # cluster content actually changes.
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_truth_proposals_target_cluster "
    "ON truth_proposals(target_id, cluster_hash);",
]


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ensure_truth_table(conn: Any) -> None:
    conn.execute(_SCHEMA_SQL)
    for stmt in _INDEX_SQL:
        conn.execute(stmt)


def _scope_dirs(workspace_dir: str, scope: str):
    return _mem._resolve_scope_dirs(workspace_dir, scope)


def _row_to_dict(row: Any, scope_label: str) -> Dict[str, Any]:
    try:
        sources = json.loads(row["sources"] or "[]")
    except (ValueError, TypeError):
        sources = []
    return {
        "id": row["id"],
        "target_id": row["target_id"],
        # Masked on read even though storage is already sanitized — the
        # invariant is "nothing leaves the memory layer unmasked", not
        # "this one endpoint masks its payload".
        "truth_text": _mem.mask_secrets(str(row["truth_text"] or "")),
        "sources": sources,
        "cluster_hash": row["cluster_hash"] or "",
        "cluster_size": row["cluster_size"] or 0,
        "prompt_version": row["prompt_version"] or "",
        "model": row["model"] or "",
        "confidence": row["confidence"] or "",
        "legacy": bool(row["legacy"]),
        "status": row["status"],
        "created_at": row["created_at"] or "",
        "decided_at": row["decided_at"] or "",
        "decided_by": row["decided_by"] or "",
        "applied": bool(row["applied"]),
        "scope": scope_label,
    }


def _insert_proposal(
    conn: Any,
    proposal_id: str,
    target_id: str,
    truth_text: str,
    sources: List[str],
    cluster_hash: str,
    cluster_size: int,
    prompt_version: str,
    model: str,
    confidence: str,
    legacy: bool,
    status: str,
    applied: bool,
) -> None:
    conn.execute(
        """
        INSERT INTO truth_proposals (
            id, target_id, truth_text, sources, cluster_hash, cluster_size,
            prompt_version, model, confidence, legacy, status, created_at,
            decided_at, decided_by, applied
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """,
        (
            proposal_id,
            target_id,
            truth_text,
            json.dumps([str(s) for s in sources], ensure_ascii=False),
            cluster_hash,
            int(cluster_size or 0),
            prompt_version,
            model,
            confidence,
            1 if legacy else 0,
            status,
            _utcnow(),
            "",
            "",
            1 if applied else 0,
        ),
    )
    conn.commit()


def _find_target_vault(workspace_dir: str, target_id: str):
    """Locate the vault directory actually holding the target note."""
    for mem_dir, sc in _scope_dirs(workspace_dir, "all"):
        if not mem_dir.exists():
            continue
        if _mem._find_existing_memory_file(mem_dir, target_id) is not None:
            return mem_dir, sc
    return None, ""


def _extract_ct_section(raw: str) -> Tuple[Optional[str], str]:
    """Extract the Compiled Truth section text and curator hash from a note.

    Fence-aware boundary scan mirroring `patch_memory_section`: a heading
    inside a code fence must not terminate the section early. Returns
    (section_text_without_marker, cluster_hash); text is None when absent.
    """
    match = re.search(r"^#{1,6}\s*Compiled Truth\b.*$", raw, re.MULTILINE | re.IGNORECASE)
    if not match:
        return None, ""
    header_level = len(re.match(r"^(#{1,6})", match.group(0)).group(1))
    rest = raw[match.end() :]
    lines = rest.splitlines(keepends=True)
    in_fence = False
    fence_marker = ""
    end_offset = len(rest)
    pos = 0
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            marker = stripped[:3]
            if not in_fence:
                in_fence = True
                fence_marker = marker
            elif marker == fence_marker:
                in_fence = False
        elif not in_fence and re.match(rf"^#{{1,{header_level}}}\s+\S", line):
            end_offset = pos
            break
        pos += len(line)
    section_text = rest[:end_offset]
    hash_match = re.search(r"<!--\s*curator:ct\s+([0-9a-f]+)\s*-->", section_text)
    cluster_hash = hash_match.group(1) if hash_match else ""
    section_text = re.sub(r"<!--\s*curator:ct\s+[0-9a-f]+\s*-->", "", section_text).strip()
    return section_text, cluster_hash


def _current_ct_section(
    target_path: Any,
    target_id: str,
    section_cache: Optional[Dict[Tuple[str, int, int], Optional[str]]] = None,
) -> Optional[str]:
    """Return the note's masked Compiled Truth section (None when absent).

    Memoized by (target_id, mtime_ns, size) so proposals sharing one target
    note re-read the file only when it actually changed.
    """
    key: Optional[Tuple[str, int, int]] = None
    if section_cache is not None:
        try:
            st = target_path.stat()
            key = (target_id, st.st_mtime_ns, st.st_size)
        except Exception:
            key = None
        if key is not None and key in section_cache:
            return section_cache[key]
    try:
        raw = target_path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None
    extracted, _hash = _extract_ct_section(raw)
    # Display-only fields leave the vault unmasked — secrets inside a live
    # note section must not ship verbatim to the browser.
    current = _mem.mask_secrets(extracted) if extracted is not None else None
    if key is not None and section_cache is not None:
        section_cache[key] = current
    return current


def _augment_row_review_context(
    out: Dict[str, Any],
    mem_dir: Any,
    files_by_stem: Optional[Dict[str, Any]] = None,
    section_cache: Optional[Dict[Tuple[str, int, int], Optional[str]]] = None,
) -> None:
    """Attach current note section text and a unified diff for the review UI.

    The diff exists only when the note already carries a Compiled Truth
    section whose content diverges from the proposal — the re-compilation
    review case. Fresh additions and already-live sections render as plain
    prose in the client instead.
    """
    target_id = str(out["target_id"])
    if files_by_stem is not None:
        target_path = files_by_stem.get(target_id)
    else:
        target_path = _mem._find_existing_memory_file(mem_dir, target_id)
    if target_path is None or not target_path.exists():
        return
    current = _current_ct_section(target_path, target_id, section_cache)
    if current is None:
        return
    proposed = _mem.mask_secrets(str(out["truth_text"]))
    out["current_section_text"] = current
    if current.strip() != proposed.strip():
        diff_lines = difflib.unified_diff(
            current.splitlines(),
            proposed.splitlines(),
            fromfile="current",
            tofile="proposed",
            lineterm="",
        )
        out["section_diff"] = "\n".join(diff_lines)


def create_proposal(
    workspace_dir: str = ".",
    target_id: str = "",
    truth_text: str = "",
    sources: Optional[List[str]] = None,
    cluster_hash: str = "",
    cluster_size: int = 0,
    prompt_version: str = "",
    model: str = "",
    confidence: str = "",
    legacy: bool = False,
    status: str = "pending",
    applied: bool = False,
) -> Dict[str, Any]:
    """Record a compiled-truth proposal in the target note's vault.

    Dedupe invariant: at most one row per (target_id, cluster_hash) pair in
    one vault regardless of status — repeat nightly compilations of an
    unchanged cluster must not flood the review queue, and a rejected
    proposal keeps blocking re-synthesis until the cluster changes.
    """
    if status not in _VALID_STATUSES:
        return {"ok": False, "error": f"Invalid proposal status: {status}"}
    clean_target = str(target_id or "").strip()
    clean_text = _mem.sanitize_for_storage(str(truth_text or "").strip())
    if not clean_target or not clean_text:
        return {"ok": False, "error": "target_id and truth_text are required"}

    mem_dir, sc = _find_target_vault(workspace_dir, clean_target)
    if mem_dir is None:
        return {"ok": False, "error": f"Memory entry '{clean_target}' not found in any scope"}

    try:
        conn = _mem._get_index_db(mem_dir)
        try:
            _ensure_truth_table(conn)
            # BEGIN IMMEDIATE takes the write lock up front: in WAL mode a
            # deferred txn could still lose the race between SELECT and
            # INSERT because a competitor's uncommitted work is invisible —
            # the UNIQUE index then fires at our commit with no winner to
            # re-read. Holding the lock serializes the whole check+insert.
            try:
                conn.execute("BEGIN IMMEDIATE;")
                existing = conn.execute(
                    """
                    SELECT id, status FROM truth_proposals
                    WHERE target_id = ? AND cluster_hash = ?
                    LIMIT 1;
                    """,
                    (clean_target, cluster_hash),
                ).fetchone()
                if existing is not None:
                    conn.rollback()
                    return {
                        "ok": True,
                        "id": existing["id"],
                        "deduped": True,
                        "scope": sc,
                        "status": existing["status"],
                    }
                proposal_id = "prop_" + uuid.uuid4().hex[:12]
                _insert_proposal(
                    conn,
                    proposal_id,
                    clean_target,
                    clean_text,
                    list(sources or []),
                    cluster_hash,
                    cluster_size,
                    prompt_version,
                    model,
                    confidence,
                    legacy,
                    status,
                    applied,
                )
            except (sqlite3.IntegrityError, sqlite3.OperationalError):
                conn.rollback()
                winner = conn.execute(
                    """
                    SELECT id, status FROM truth_proposals
                    WHERE target_id = ? AND cluster_hash = ?
                    LIMIT 1;
                    """,
                    (clean_target, cluster_hash),
                ).fetchone()
                if winner is None:
                    raise
                return {
                    "ok": True,
                    "id": winner["id"],
                    "deduped": True,
                    "scope": sc,
                    "status": winner["status"],
                }
            return {
                "ok": True,
                "id": proposal_id,
                "deduped": False,
                "scope": sc,
                "status": status,
            }
        finally:
            conn.close()
    except Exception as exc:
        return {"ok": False, "error": f"proposal_store_error: {type(exc).__name__}"}


def has_proposal_for_cluster(
    workspace_dir: str = ".",
    target_id: str = "",
    cluster_hash: str = "",
) -> bool:
    """Cheap pre-inference check: does any proposal already cover this exact
    cluster state? Used by the Curator to skip re-synthesis before spending
    LLM tokens — recompiling identical inputs would mostly reproduce the
    already-reviewed (or still-pending) output and nag the human nightly.
    """
    clean_target = str(target_id or "").strip()
    if not clean_target or not cluster_hash:
        return False
    mem_dir, _sc = _find_target_vault(workspace_dir, clean_target)
    if mem_dir is None:
        return False
    try:
        conn = _mem._get_index_db(mem_dir)
        try:
            _ensure_truth_table(conn)
            row = conn.execute(
                """
                SELECT 1 FROM truth_proposals
                WHERE target_id = ? AND cluster_hash = ?
                LIMIT 1;
                """,
                (clean_target, cluster_hash),
            ).fetchone()
            return row is not None
        finally:
            conn.close()
    except Exception:
        return False


def list_proposals(
    workspace_dir: str = ".",
    scope: str = "all",
    status: str = "pending",
    limit: int = 200,
) -> Dict[str, Any]:
    """List proposals across vault scopes, newest first."""
    items: List[Dict[str, Any]] = []
    status_filter = str(status or "pending").strip().lower()
    try:
        cap = max(1, min(int(limit or 200), 1000))
    except (TypeError, ValueError):
        cap = 200
    for mem_dir, sc in _scope_dirs(workspace_dir, scope):
        if not mem_dir.exists():
            continue
        # One directory scan per vault — resolving target notes row-by-row
        # would re-run iterdir() linearly for every listed proposal.
        files_by_stem: Dict[str, Any] = {}
        try:
            for entry in mem_dir.iterdir():
                if entry.is_file() and entry.suffix == ".md":
                    files_by_stem[entry.stem] = entry
        except Exception:
            pass
        section_cache: Dict[Tuple[str, int, int], Optional[str]] = {}
        try:
            conn = _mem._get_index_db(mem_dir)
            try:
                _ensure_truth_table(conn)
                if status_filter in ("all", ""):
                    rows = conn.execute(
                        "SELECT * FROM truth_proposals ORDER BY created_at DESC LIMIT ?;",
                        (cap,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM truth_proposals WHERE status = ? ORDER BY created_at DESC LIMIT ?;",
                        (status_filter, cap),
                    ).fetchall()
                for row in rows:
                    out = _row_to_dict(row, sc)
                    _augment_row_review_context(out, mem_dir, files_by_stem, section_cache)
                    items.append(out)
            finally:
                conn.close()
        except Exception as exc:
            logger.warning("truth_proposals list skipped vault %s: %s", mem_dir, type(exc).__name__)
    items.sort(key=lambda it: str(it.get("created_at") or ""), reverse=True)
    items = items[:cap]
    return {"ok": True, "proposals": items, "count": len(items)}


def _fetch_proposal_row(conn: Any, proposal_id: str):
    return conn.execute(
        "SELECT * FROM truth_proposals WHERE id = ? LIMIT 1;", (proposal_id,)
    ).fetchone()


def decide_proposal(
    workspace_dir: str = ".",
    proposal_id: str = "",
    decision: str = "",
    origin: str = "",
) -> Dict[str, Any]:
    """Apply a human accept/reject decision to a proposal.

    accept on an unapplied proposal patches the `## Compiled Truth` section
    into the target note; reject on an applied one (auto-applied or seeded
    legacy) removes the section again. Decisions are final — re-deciding an
    already decided row is a no-op error so the reward signal stays clean.
    """
    clean_id = str(proposal_id or "").strip()
    verdict = str(decision or "").strip().lower()
    if verdict not in ("accept", "reject"):
        return {"ok": False, "error": "decision must be 'accept' or 'reject'"}
    if not clean_id:
        return {"ok": False, "error": "Missing proposal_id"}

    for mem_dir, sc in _scope_dirs(workspace_dir, "all"):
        if not mem_dir.exists():
            continue
        try:
            conn = _mem._get_index_db(mem_dir)
            try:
                _ensure_truth_table(conn)
                row = _fetch_proposal_row(conn, clean_id)
                if row is None:
                    continue
                prop = _row_to_dict(row, sc)
                if prop["status"] in ("accepted", "rejected"):
                    return {"ok": False, "error": "proposal already decided"}
                if prop["status"] not in ("pending", "auto"):
                    return {"ok": False, "error": f"undecidable status: {prop['status']}"}

                target_id = prop["target_id"]
                applied = bool(prop["applied"])

                if verdict == "accept" and not applied:
                    marker = f"<!-- curator:ct {prop['cluster_hash']} -->"
                    patch_res = _mem.patch_memory_section(
                        workspace_dir=workspace_dir,
                        memory_id=target_id,
                        section="Compiled Truth",
                        new_content=f"{row['truth_text']}\n\n{marker}",
                        append=False,
                        scope="all",
                    )
                    if not patch_res.get("ok"):
                        return {
                            "ok": False,
                            "error": f"apply_failed: {patch_res.get('error')}",
                        }
                    applied = True
                elif verdict == "reject" and applied:
                    patch_res = _mem.patch_memory_section(
                        workspace_dir=workspace_dir,
                        memory_id=target_id,
                        section="Compiled Truth",
                        scope="all",
                        remove=True,
                    )
                    if not patch_res.get("ok"):
                        return {
                            "ok": False,
                            "error": f"unapply_failed: {patch_res.get('error')}",
                        }
                    applied = False

                new_status = "accepted" if verdict == "accept" else "rejected"
                conn.execute(
                    """
                    UPDATE truth_proposals
                    SET status = ?, decided_at = ?, decided_by = ?, applied = ?
                    WHERE id = ?;
                    """,
                    (
                        new_status,
                        _utcnow(),
                        _mem.sanitize_for_storage(str(origin or ""))[:120],
                        1 if applied else 0,
                        clean_id,
                    ),
                )
                conn.commit()
                return {
                    "ok": True,
                    "id": clean_id,
                    "status": new_status,
                    "applied": applied,
                    "target_id": target_id,
                }
            finally:
                conn.close()
        except Exception as exc:
            logger.warning(
                "truth_proposals decide skipped vault %s: %s", mem_dir, type(exc).__name__
            )
    return {"ok": False, "error": f"Proposal '{clean_id}' not found"}


def version_stats(workspace_dir: str = ".", scope: str = "all") -> Dict[str, Any]:
    """Aggregate accept/reject outcomes per prompt version (legacy excluded).

    Legacy rows carry no prompt version and predate the review pipeline, so
    they never enter the re-autonomization evidence base.
    """
    per_version: Dict[str, Dict[str, int]] = {}
    status_counts: Dict[str, int] = {}
    for mem_dir, _sc in _scope_dirs(workspace_dir, scope):
        if not mem_dir.exists():
            continue
        try:
            conn = _mem._get_index_db(mem_dir)
            try:
                _ensure_truth_table(conn)
                rows = conn.execute(
                    "SELECT prompt_version, status, legacy FROM truth_proposals;"
                ).fetchall()
                for row in rows:
                    st = str(row["status"] or "")
                    status_counts[st] = status_counts.get(st, 0) + 1
                    if row["legacy"]:
                        continue
                    ver = str(row["prompt_version"] or "") or "_unknown"
                    bucket = per_version.setdefault(
                        ver, {"accepted": 0, "rejected": 0, "pending": 0, "auto": 0}
                    )
                    if st in bucket:
                        bucket[st] += 1
            finally:
                conn.close()
        except Exception as exc:
            logger.warning(
                "truth_proposals stats skipped vault %s: %s", mem_dir, type(exc).__name__
            )

    versions = []
    for ver, counts in sorted(per_version.items()):
        decided = counts["accepted"] + counts["rejected"]
        rate = round(counts["accepted"] / decided, 4) if decided else None
        versions.append(
            {
                "prompt_version": ver,
                "accepted": counts["accepted"],
                "rejected": counts["rejected"],
                "pending": counts["pending"],
                "auto": counts["auto"],
                "decided": decided,
                "accept_rate": rate,
            }
        )
    return {"ok": True, "versions": versions, "status_counts": status_counts}


def evaluate_auto_gate(
    workspace_dir: str = ".",
    scope: str = "all",
    prompt_version: str = "",
    min_reviews: int = 10,
    accept_rate: float = 0.8,
    revoke_rate: float = 0.5,
) -> Dict[str, Any]:
    """Decide whether the current prompt version may auto-apply compilations.

    Human-in-the-loop invariant: autonomy is earned from human accept/reject
    evidence, never assumed. Insufficient evidence always means manual review.
    """
    stats = version_stats(workspace_dir=workspace_dir, scope=scope)
    row = next(
        (v for v in stats.get("versions", []) if v["prompt_version"] == prompt_version),
        None,
    )
    decided = int(row["decided"]) if row else 0
    rate = row["accept_rate"] if row else None
    if decided < int(min_reviews or 10):
        mode = "review"
        reason = "insufficient_reviews"
    elif rate is not None and rate >= float(accept_rate or 0.8):
        mode = "auto"
        reason = "earned_autonomy"
    elif rate is not None and rate <= float(revoke_rate or 0.5):
        mode = "review"
        reason = "revoked_low_acceptance"
    else:
        mode = "review"
        reason = "below_auto_threshold"
    return {
        "ok": True,
        "mode": mode,
        "reason": reason,
        "prompt_version": prompt_version,
        "decided": decided,
        "accept_rate": rate,
        "min_reviews": int(min_reviews or 10),
    }


def seed_legacy(workspace_dir: str = ".", scope: str = "all") -> Dict[str, Any]:
    """Retro-seed review rows for notes already carrying curator CT sections."""
    seeded = 0
    skipped = 0
    errors = 0
    seen_targets: set = set()
    for mem_dir, sc in _scope_dirs(workspace_dir, scope):
        if not mem_dir.exists() or not mem_dir.is_dir():
            continue
        for file_p in sorted(mem_dir.glob("*.md")):
            if not file_p.is_file():
                continue
            try:
                raw = file_p.read_text(encoding="utf-8", errors="replace")
            except Exception:
                errors += 1
                continue
            if "<!-- curator:ct " not in raw:
                continue
            target_id = file_p.stem
            if (sc, target_id) in seen_targets:
                continue
            seen_targets.add((sc, target_id))
            section_text, cluster_hash = _extract_ct_section(raw)
            if not section_text:
                skipped += 1
                continue
            links = sorted(set(re.findall(r"\[\[([^\]|]+)(?:\|[^\]]+)?\]\]", section_text)))
            res = create_proposal(
                workspace_dir=workspace_dir,
                target_id=target_id,
                truth_text=section_text,
                sources=links,
                cluster_hash=cluster_hash,
                cluster_size=len(links),
                prompt_version="",
                model="",
                confidence="",
                legacy=True,
                status="pending",
                applied=True,
            )
            if res.get("ok"):
                if res.get("deduped"):
                    skipped += 1
                else:
                    seeded += 1
            else:
                errors += 1
    return {"ok": True, "seeded": seeded, "skipped": skipped, "errors": errors}
