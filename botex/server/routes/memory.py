# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Memory Vault routes."""

from __future__ import annotations

import asyncio
import math
import os
import sqlite3
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from botex.config import MCP_CLIENT_ORIGIN
from botex.core.swarm_store import record_bot_domain_turn
from botex.memory import (
    _is_ledger_node,
    _sanitize_fts_query,
    delete_memory,
    find_graph_health,
    get_backlinks,
    list_memory_projects,
    merge_memory_project,
    read_memory,
    save_memory,
)
from botex.security import filter_reserved_tags, sanitize_identifier
from botex.server import server_cloud as sc
from botex.server._scrub import mask_secrets_recursive

router = APIRouter()


_ALLOWED_CALLER_MEMORY_STATUS: Dict[str, str] = {
    "active": "active",
    "candidate": "candidate",
}


class MemorySaveRequest(BaseModel):
    title: str
    content: str
    kind: str = "context"
    tags: List[str] = Field(default_factory=list)
    memory_id: Optional[str] = None
    origin: str = "cloud_api"
    scope: str = "local"
    workspace_dir: str = "."
    project: Optional[str] = None
    status: str = "active"


# ---------------------------------------------------------------------------
# REST Endpoints: Memory Vault
# ---------------------------------------------------------------------------


class MemoryProjectMergeRequest(BaseModel):
    source_project: str = Field(..., min_length=1, max_length=64)
    target_project: str = Field(default="", max_length=64)
    scope: str = Field(default="all")
    workspace_dir: str = Field(default=".")


@router.get("/api/memory/projects")
async def get_memory_projects_endpoint(
    request: Request,
    scope: str = Query(default="all"),
    workspace_dir: str = Query(default="."),
    status_filter: str = Query(default="active", alias="status"),
) -> Dict[str, Any]:
    """List distinct projects and note counts across the requested memory scopes."""
    ws = sc.resolve_workspace(workspace_dir)
    is_op = request.scope.get("botex_principal") == "operator"
    res = await asyncio.to_thread(
        list_memory_projects,
        workspace_dir=ws,
        scope=scope,
        status=status_filter,
        caller_workspace=workspace_dir,
        allow_restricted=is_op,
    )
    if not res.get("ok"):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to list memory projects.",
        )
    return mask_secrets_recursive(res)


@router.post("/api/memory/projects/merge")
async def merge_memory_project_endpoint(
    request: Request,
    body: MemoryProjectMergeRequest,
) -> Dict[str, Any]:
    """Operator-only bulk re-assignment of all notes from one project slug to another."""
    sc._require_operator_browser_session(request)
    ws = sc.resolve_workspace(body.workspace_dir)
    res = await asyncio.to_thread(
        merge_memory_project,
        workspace_dir=ws,
        source_project=body.source_project,
        target_project=body.target_project,
        scope=body.scope,
    )
    if not res.get("ok"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(res.get("error") or "Failed to merge memory project."),
        )
    return mask_secrets_recursive(res)


@router.get("/api/memory")
async def get_memory(
    request: Request,
    query: str = Query(default=""),
    tag: str = Query(default=""),
    kind: str = Query(default=""),
    scope: str = Query(default="local"),
    project: str = Query(default=""),
    workspace_dir: str = Query(default="."),
    memory_id: Optional[str] = Query(default=None),
    limit: Optional[int] = Query(default=None, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    include_content: bool = Query(default=True),
    exclude_receipts: bool = Query(default=False),
    status_filter: str = Query(default="active", alias="status"),
) -> Dict[str, Any]:
    """Search or read entries from the Memory Vault across local, global, or all scopes."""
    ws = sc.resolve_workspace(workspace_dir)
    is_op = request.scope.get("botex_principal") == "operator"
    if memory_id:
        clean_mid = sanitize_identifier(memory_id)
        if not clean_mid:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid memory_id format.",
            )
        res = await asyncio.to_thread(
            read_memory,
            workspace_dir=ws,
            memory_id=clean_mid,
            scope=scope,
            caller_workspace=workspace_dir,
            allow_restricted=is_op,
        )
        if not res.get("ok"):
            sc.logger.warning("Memory read failed: entry not found or inaccessible.")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Memory entry '{clean_mid}' not found.",
            )
        return mask_secrets_recursive(res)

    res = await asyncio.to_thread(
        sc.search_memory,
        workspace_dir=ws,
        query=query,
        tag=tag,
        kind=kind,
        scope=scope,
        project=project or None,
        status=status_filter,
        caller_workspace=workspace_dir,
        allow_restricted=is_op,
        limit=limit,
        offset=offset,
        include_content=include_content,
        exclude_receipts=exclude_receipts,
    )
    if not res.get("ok"):
        sc.logger.warning("Memory search failed.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to search memory entries.",
        )
    return mask_secrets_recursive(res)


_TRUSTED_CONSTITUTION_ORIGINS = frozenset({"human", "human-curated", "operator"})


def _has_constitution_tag(tags: Optional[List[str]]) -> bool:
    if not tags:
        return False
    return any(
        unicodedata.normalize("NFKC", str(t)).strip().lower().lstrip("#") == "swarm-constitution"
        for t in tags
    )


def _is_protected_constitution_note(ws: str, memory_id: Optional[str]) -> bool:
    mid = str(memory_id or "").strip()
    if not mid:
        return False
    pinned = os.environ.get("BOTEX_SWARM_CONSTITUTION_ID", "").strip()
    if pinned and mid == pinned:
        return True
    for scope_key in ("global", "local"):
        try:
            note = read_memory(workspace_dir=ws, memory_id=mid, scope=scope_key)
        except Exception:
            continue
        if not isinstance(note, dict) or not note.get("ok"):
            continue
        meta = note.get("metadata") if isinstance(note.get("metadata"), dict) else {}
        if sc._has_constitution_tag(meta.get("tags")):
            return True
    return False


def _is_direct_operator_request(request: Request) -> bool:
    return request.scope.get("botex_principal") == "operator" and not request.headers.get(
        "x-agent-id"
    )


def _require_operator_api_principal(request: Request) -> None:
    if not sc._is_direct_operator_request(request):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: operator credential required",
        )


@router.post("/api/memory")
async def post_memory(body: MemorySaveRequest, request: Request) -> Dict[str, Any]:
    """Save an entry to the Memory Vault.

    Provenance is taken strictly from server-side context (X-Agent-Id /
    X-Host headers validated by CloudAuthMiddleware); the client-supplied
    ``body.origin`` is ignored — an unauthenticated claim like ``human``
    must never freeze or impersonate privileged vault origins.
    """
    ws = sc.resolve_workspace(body.workspace_dir)
    clean_mid = sanitize_identifier(body.memory_id) if body.memory_id else None
    if body.memory_id and not clean_mid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid memory_id format.",
        )
    is_operator = sc._is_direct_operator_request(request)
    wants_constitution = sc._has_constitution_tag(body.tags)
    targets_constitution = await asyncio.to_thread(
        sc._is_protected_constitution_note, ws, clean_mid
    )
    if targets_constitution and not is_operator:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: swarm-constitution note is operator-only.",
        )
    origin = sc._sanitize_mcp_client_origin(MCP_CLIENT_ORIGIN.get("")) or "cloud_api"
    if sc._normalize_origin_claim(body.origin).lower() in sc._RESERVED_ORIGIN_AGENTS:
        # Static message only (CWE-117): never echo untrusted origin text into logs.
        sc.logger.warning(
            "Rejected reserved origin claim on POST /api/memory; using server provenance."
        )
    effective_tags = filter_reserved_tags(body.tags)
    if is_operator and (wants_constitution or targets_constitution):
        origin = "operator"
        effective_tags = list(effective_tags or [])
        if "swarm-constitution" not in effective_tags:
            effective_tags.append("swarm-constitution")
    effective_status = sc._ALLOWED_CALLER_MEMORY_STATUS.get(
        str(body.status or "active").strip().lower(), "active"
    )
    res = await asyncio.to_thread(
        save_memory,
        workspace_dir=ws,
        title=body.title,
        content=body.content,
        kind=body.kind,
        tags=effective_tags,
        memory_id=clean_mid,
        origin=origin,
        scope=body.scope,
        project=body.project,
        status=effective_status,
    )
    if not res.get("ok"):
        sc.logger.warning("Memory save failed.")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Failed to save memory entry.",
        )
    norm_proj = str(res.get("project") or body.project or "").strip()
    if (
        norm_proj
        and norm_proj != "_unassigned"
        and str(res.get("status") or "active").strip().lower() == "active"
    ):
        try:
            await asyncio.to_thread(record_bot_domain_turn, norm_proj)
        except Exception:
            sc.logger.debug("record_bot_domain_turn skipped for project", exc_info=True)
    return mask_secrets_recursive(res)


@router.delete("/api/memory/{memory_id}")
async def delete_memory_endpoint(
    memory_id: str,
    request: Request,
    scope: str = Query(default="local"),
    workspace_dir: str = Query(default="."),
) -> Dict[str, Any]:
    """Delete a memory entry by ID from local or global Memory Vault."""
    clean_mid = sanitize_identifier(memory_id)
    if not clean_mid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid memory_id format.",
        )
    ws = sc.resolve_workspace(workspace_dir)
    if not sc._is_direct_operator_request(request) and await asyncio.to_thread(
        sc._is_protected_constitution_note, ws, clean_mid
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: swarm-constitution note is operator-only.",
        )
    res = await asyncio.to_thread(delete_memory, workspace_dir=ws, memory_id=clean_mid, scope=scope)
    if not res.get("ok"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Memory entry '{clean_mid}' not found.",
        )
    return mask_secrets_recursive(res)


# SQLite error families that mean "this vault index cannot be read right now"
# (missing, locked, unreadable or damaged file). Anything else — schema drift,
# SQL mistakes — is a bug and must stay loud. Matched by family because sqlite3
# reports extended codes (e.g. SQLITE_CANTOPEN_ISDIR).
_UNREADABLE_INDEX_SQLITE_ERRORS = (
    "SQLITE_CANTOPEN",
    "SQLITE_BUSY",
    "SQLITE_LOCKED",
    "SQLITE_IOERR",
    "SQLITE_CORRUPT",
    "SQLITE_NOTADB",
    "SQLITE_PERM",
    "SQLITE_READONLY",
)


def _is_unreadable_index_error(exc: BaseException) -> bool:
    if isinstance(exc, OSError):
        return True
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    name = getattr(exc, "sqlite_errorname", "") or ""
    return any(
        name == fam or name.startswith(fam + "_") for fam in sc._UNREADABLE_INDEX_SQLITE_ERRORS
    )


def _read_vault_graph(
    mem_dir: Path, scope_key: str
) -> tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    """Read one vault's nodes and edges. Raises without side effects, so a vault
    that fails midway is never partially included in the graph."""
    conn = sc._get_index_db(mem_dir)
    try:
        m_rows = conn.execute(
            "SELECT id, title, kind, tags, status, compiled_truth, timestamp, project FROM memories_meta;"
        ).fetchall()
        nodes: Dict[str, Dict[str, Any]] = {}
        for r in m_rows:
            mid = r["id"]
            raw_tags = r["tags"].split() if r["tags"] else []
            nodes[mid] = {
                "id": mid,
                "title": r["title"] or mid,
                "kind": r["kind"] or "context",
                "tags": raw_tags,
                "status": r["status"] or "active",
                "compiled_truth": bool(r["compiled_truth"]),
                "timestamp": r["timestamp"] or "",
                "project": r["project"] or "",
                "scope": scope_key,
                "in_degree": 0,
                "out_degree": 0,
            }

        e_rows = conn.execute("SELECT source_id, target_id, kind FROM memories_edges;").fetchall()
        edges: List[Dict[str, Any]] = [
            {
                "source": er["source_id"],
                "target": er["target_id"],
                "kind": er["kind"] or "wikilink",
            }
            for er in e_rows
        ]
    finally:
        conn.close()
    return nodes, edges


def _degraded_graph_health(
    nodes: List[Dict[str, Any]], edges: List[Dict[str, Any]]
) -> Dict[str, Any]:
    """Health payload in the published shape for a graph that could not be fully
    read: bare counts only, since link/orphan diagnostics over a partial graph
    would be misleading."""
    return {
        "total_nodes": len(nodes),
        "total_edges": len(edges),
        "broken_count": 0,
        "orphan_count": 0,
        "cycle_count": 0,
        "is_healthy": False,
    }


def _fetch_memory_graph_sync(ws: Path, scope: str) -> Dict[str, Any]:
    health = find_graph_health(workspace_dir=ws, scope=scope)

    search_dirs = sc._resolve_scope_dirs(ws, scope)
    nodes_map: Dict[str, Dict[str, Any]] = {}
    edges_list: List[Dict[str, Any]] = []
    skipped_dirs: List[str] = []

    for mem_dir, scope_key in search_dirs:
        if not mem_dir.exists() or not mem_dir.is_dir():
            continue
        try:
            dir_nodes, dir_edges = sc._read_vault_graph(mem_dir, scope_key)
        except (sqlite3.DatabaseError, OSError) as exc:
            if not sc._is_unreadable_index_error(exc):
                raise
            # An existing-but-unreadable index degrades to a skipped scope dir,
            # never a whole-response 500. Scope-qualified because local and
            # global vaults are both usually named "memory"; never a path.
            skipped_dirs.append(f"{scope_key}:{mem_dir.name}")
            sc.logger.warning(
                "Memory graph: skipping unreadable vault index (scope=%s, name=%s, error=%s)",
                scope_key,
                mem_dir.name,
                getattr(exc, "sqlite_errorname", None) or type(exc).__name__,
            )
            continue
        for mid, node in dir_nodes.items():
            nodes_map.setdefault(mid, node)
        edges_list.extend(dir_edges)

    for e in edges_list:
        s, t = e["source"], e["target"]
        if s in nodes_map:
            nodes_map[s]["out_degree"] += 1
        if t in nodes_map:
            nodes_map[t]["in_degree"] += 1

    nodes = list(nodes_map.values())
    # The health audit reports its own failure as {"ok": False, "error": "..."}:
    # that breaks the published health shape and carries raw exception text.
    if not isinstance(health, dict) or "total_nodes" not in health:
        health = sc._degraded_graph_health(nodes, edges_list)

    payload: Dict[str, Any] = {
        "ok": True,
        "nodes": nodes,
        "edges": edges_list,
        "health": health,
    }
    if skipped_dirs:
        payload["skipped_dirs"] = skipped_dirs
    return payload


@router.get("/api/memory/graph")
async def get_memory_graph(
    scope: str = Query(default="all"),
    workspace_dir: str = Query(default="."),
) -> Dict[str, Any]:
    """Retrieve full knowledge graph nodes, wikilink edges, and health integrity report."""
    ws = sc.resolve_workspace(workspace_dir)
    res = await asyncio.to_thread(sc._fetch_memory_graph_sync, ws, scope)
    return mask_secrets_recursive(res)


def _canvas_side(dx: float, dy: float) -> str:
    if abs(dx) >= abs(dy):
        return "right" if dx >= 0 else "left"
    return "bottom" if dy >= 0 else "top"


_CANVAS_OPPOSITE_SIDE = {"top": "bottom", "bottom": "top", "left": "right", "right": "left"}


def _canvas_is_stale(timestamp: str, now_ts: float, stale_after_s: float = 180 * 86400) -> bool:
    if not timestamp:
        return False
    try:
        dt = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (now_ts - dt.timestamp()) > stale_after_s
    except (ValueError, TypeError, OverflowError, OSError):
        return False


def _fetch_memory_canvas_sync(ws: Path, scope: str, memory_id: str) -> Dict[str, Any]:
    """Build a JSON Canvas 1.0 document for one note's hard-link neighborhood
    plus deterministic FTS-based suggested (not-yet-linked) neighbors."""
    search_dirs = sc._resolve_scope_dirs(ws, scope)

    meta_cols = "id, title, kind, tags, status, compiled_truth, timestamp, project"

    def _row_to_node(r: sqlite3.Row, scope_key: str) -> Dict[str, Any]:
        mid = r["id"]
        return {
            "id": mid,
            "title": r["title"] or mid,
            "kind": r["kind"] or "context",
            "tags": r["tags"].split() if r["tags"] else [],
            "status": r["status"] or "active",
            "compiled_truth": bool(r["compiled_truth"]),
            "timestamp": r["timestamp"] or "",
            "project": r["project"] or "",
            "scope": scope_key,
            "in_degree": 0,
            "out_degree": 0,
        }

    # Targeted reads only — the canvas needs the center note plus its
    # incident-edge neighborhood, never whole-vault scans. Each vault's reads
    # stay all-or-nothing: an index that fails midway contributes nothing,
    # matching the _read_vault_graph skip semantics.
    vault_reads: List[Tuple[Path, str, Optional[sqlite3.Row], List[sqlite3.Row]]] = []
    for mem_dir, scope_key in search_dirs:
        if not mem_dir.exists() or not mem_dir.is_dir():
            continue
        try:
            conn = sc._get_index_db(mem_dir)
            try:
                center_row = conn.execute(
                    f"SELECT {meta_cols} FROM memories_meta WHERE id = ?;",
                    (memory_id,),
                ).fetchone()
                incident = conn.execute(
                    "SELECT source_id, target_id FROM memories_edges"
                    " WHERE source_id = ? OR target_id = ?;",
                    (memory_id, memory_id),
                ).fetchall()
            finally:
                conn.close()
        except (sqlite3.DatabaseError, OSError) as exc:
            if not sc._is_unreadable_index_error(exc):
                raise
            continue
        vault_reads.append((mem_dir, scope_key, center_row, incident))

    # Hard-link candidates are the far endpoints of the center's incident
    # edges, unioned across scopes: a cross-vault edge's far node may live in
    # another scope's index, so metadata and degree counts resolve per vault
    # over the shared candidate id set. The self-link is dropped — the center
    # is already emitted once and must not duplicate as its own ring node.
    candidates = {
        (r["source_id"] if r["target_id"] == memory_id else r["target_id"])
        for _dir, _sc, _center, e_rows in vault_reads
        for r in e_rows
    }
    candidates.discard(memory_id)

    nodes_map: Dict[str, Dict[str, Any]] = {}
    if candidates:
        ph = ", ".join("?" for _ in candidates)
        params = sorted(candidates)
        in_deg: Dict[str, int] = {}
        out_deg: Dict[str, int] = {}
        alive: List[Tuple[Path, str, Optional[sqlite3.Row], List[sqlite3.Row]]] = []
        for mem_dir, scope_key, center_row, incident in vault_reads:
            try:
                conn = sc._get_index_db(mem_dir)
                try:
                    m_rows = conn.execute(
                        f"SELECT {meta_cols} FROM memories_meta WHERE id IN ({ph});",
                        params,
                    ).fetchall()
                    o_rows = conn.execute(
                        "SELECT source_id AS mid, COUNT(*) AS c FROM memories_edges"
                        f" WHERE source_id IN ({ph}) GROUP BY source_id;",
                        params,
                    ).fetchall()
                    i_rows = conn.execute(
                        "SELECT target_id AS mid, COUNT(*) AS c FROM memories_edges"
                        f" WHERE target_id IN ({ph}) GROUP BY target_id;",
                        params,
                    ).fetchall()
                finally:
                    conn.close()
            except (sqlite3.DatabaseError, OSError) as exc:
                if not sc._is_unreadable_index_error(exc):
                    raise
                continue
            for r in m_rows:
                nodes_map.setdefault(r["id"], _row_to_node(r, scope_key))
            for r in o_rows:
                out_deg[r["mid"]] = out_deg.get(r["mid"], 0) + r["c"]
            for r in i_rows:
                in_deg[r["mid"]] = in_deg.get(r["mid"], 0) + r["c"]
            alive.append((mem_dir, scope_key, center_row, incident))
        vault_reads = alive
        for mid, node in nodes_map.items():
            node["in_degree"] = in_deg.get(mid, 0)
            node["out_degree"] = out_deg.get(mid, 0)

    readable_dirs: List[Tuple[Path, str]] = [(d, scope_key) for d, scope_key, _c, _e in vault_reads]
    center = next(
        (
            _row_to_node(c_row, scope_key)
            for _d, scope_key, c_row, _e in vault_reads
            if c_row is not None
        ),
        None,
    )
    if center is None:
        return {"ok": False, "error": "memory_not_found"}

    hard_ids = sorted(
        (mid for mid in candidates if mid in nodes_map),
        key=lambda mid: (-(nodes_map[mid]["in_degree"] + nodes_map[mid]["out_degree"]), mid),
    )[:12]
    hard_set = set(hard_ids)

    # Suggested neighbors: FTS5 coverage over the center's own title+tags,
    # never user input — memory_id is a lookup key only. FTS syntax or index
    # errors degrade to zero suggestions, never a 500 (council amendment 2).
    suggested_ids: List[str] = []
    fts_q = _sanitize_fts_query(" ".join([center["title"], *center["tags"][:5]]))
    if fts_q:
        best_rank: Dict[str, float] = {}
        for mem_dir, _sc in readable_dirs:
            try:
                conn = sc._get_index_db(mem_dir)
                try:
                    rows = conn.execute(
                        "SELECT id, rank FROM memories_fts WHERE memories_fts MATCH ? ORDER BY rank LIMIT 20",
                        (fts_q,),
                    ).fetchall()
                finally:
                    conn.close()
            except sqlite3.Error:
                continue
            for row in rows:
                rid = row["id"]
                if rid not in best_rank or row["rank"] < best_rank[rid]:
                    best_rank[rid] = row["rank"]
        missing = sorted(rid for rid in best_rank if rid not in nodes_map)
        if missing:
            ph = ", ".join("?" for _ in missing)
            for mem_dir, scope_key in readable_dirs:
                try:
                    conn = sc._get_index_db(mem_dir)
                    try:
                        s_rows = conn.execute(
                            f"SELECT {meta_cols} FROM memories_meta WHERE id IN ({ph});",
                            missing,
                        ).fetchall()
                    finally:
                        conn.close()
                except sqlite3.Error:
                    continue
                for r in s_rows:
                    nodes_map.setdefault(r["id"], _row_to_node(r, scope_key))
        for rid in sorted(best_rank, key=lambda r: (best_rank[r], r)):
            node = nodes_map.get(rid)
            if (
                node is None
                or rid == memory_id
                or rid in hard_set
                or rid in suggested_ids
                or node.get("status") != "active"
                or _is_ledger_node(node)
            ):
                continue
            suggested_ids.append(rid)
            if len(suggested_ids) >= 6:
                break

    now_ts = datetime.now(tz=timezone.utc).timestamp()
    canvas_nodes: List[Dict[str, Any]] = []
    canvas_edges: List[Dict[str, Any]] = []

    def _node_text(node: Dict[str, Any], suggested: bool) -> str:
        text = (
            f"### {node['title']}\n"
            f"**kind:** {node['kind']} · **status:** {node['status']} · "
            f"**project:** {node.get('project') or '—'}"
        )
        if suggested:
            text += "\n*suggested — no [[link]] yet*"
        return text

    def _emit_node(
        node: Dict[str, Any], x: float, y: float, w: int, h: int, suggested: bool
    ) -> None:
        out: Dict[str, Any] = {
            "id": node["id"],
            "type": "text",
            "x": int(round(x - w / 2)),
            "y": int(round(y - h / 2)),
            "width": w,
            "height": h,
            "text": _node_text(node, suggested),
        }
        if suggested:
            out["color"] = "6"
        elif sc._canvas_is_stale(str(node.get("timestamp") or ""), now_ts):
            out["color"] = "5"
        canvas_nodes.append(out)

    _emit_node(center, 0.0, 0.0, 280, 140, suggested=False)

    def _emit_ring(ids: List[str], radius: float, w: int, h: int, suggested: bool) -> None:
        count = len(ids)
        for idx, mid in enumerate(ids):
            angle = -math.pi / 2 + (2 * math.pi * idx / count)
            x = radius * math.cos(angle)
            y = radius * math.sin(angle)
            node = nodes_map[mid]
            _emit_node(node, x, y, w, h, suggested)
            side_center = sc._canvas_side(x, y)
            edge: Dict[str, Any] = {
                "id": f"e-{memory_id}-{mid}",
                "fromNode": memory_id,
                "fromSide": side_center,
                "toNode": mid,
                "toSide": sc._CANVAS_OPPOSITE_SIDE[side_center],
                "label": "suggested" if suggested else "[[link]]",
            }
            if suggested:
                edge["color"] = "6"
            canvas_edges.append(edge)

    _emit_ring(hard_ids, 280.0, 280, 140, suggested=False)
    _emit_ring(suggested_ids, 460.0, 260, 120, suggested=True)

    return {
        "ok": True,
        "canvas": {"nodes": canvas_nodes, "edges": canvas_edges},
        "center": memory_id,
        "hard_neighbors": len(hard_ids),
        "suggested_neighbors": len(suggested_ids),
    }


@router.get("/api/memory/canvas")
async def get_memory_canvas(
    memory_id: str = Query(...),
    scope: str = Query(default="all"),
    workspace_dir: str = Query(default="."),
) -> Dict[str, Any]:
    """Export one note's link neighborhood as an Obsidian JSON Canvas document."""
    clean_mid = sanitize_identifier(memory_id)
    if not clean_mid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid memory_id format.",
        )
    ws = sc.resolve_workspace(workspace_dir)
    res = await asyncio.to_thread(sc._fetch_memory_canvas_sync, ws, scope, clean_mid)
    return mask_secrets_recursive(res)


@router.get("/api/memory/backlinks")
async def get_memory_backlinks_endpoint(
    request: Request,
    memory_id: str = Query(...),
    scope: str = Query(default="all"),
    workspace_dir: str = Query(default="."),
) -> Dict[str, Any]:
    """Retrieve all memory notes referencing the specified memory_id via [[wikilinks]]."""
    clean_mid = sanitize_identifier(memory_id)
    if not clean_mid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid memory_id format.",
        )
    ws = sc.resolve_workspace(workspace_dir)
    is_op = request.scope.get("botex_principal") == "operator"
    res = await asyncio.to_thread(
        get_backlinks,
        workspace_dir=ws,
        memory_id=clean_mid,
        scope=scope,
        caller_workspace=workspace_dir,
        allow_restricted=is_op,
    )
    return mask_secrets_recursive(res)
