# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""BoteX Cloud Soul — versioned swarm identity store.

Single SQLite WAL store holding the swarm's bot registry, per-bot briefs
(souls) with etag/fencing metadata, host leases with fencing tokens,
durable work orders, and data-only agent-to-agent channels. Domain
knowledge search stays in the Memory Vault's ``index.db`` — this store
intentionally ships ZERO FTS5 tables.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import sqlite3
import threading
import time
import uuid
import weakref
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

try:
    from botex.tools.security import (
        coerce_text,
        mask_secrets,
        sanitize_identifier,
        sanitize_origin_claim,
        wrap_untrusted_content,
    )
except (ImportError, ValueError):
    from security import (
        coerce_text,
        mask_secrets,
        sanitize_identifier,
        sanitize_origin_claim,
        wrap_untrusted_content,
    )

_LOG = logging.getLogger("botex.core.swarm_store")

__all__ = [
    "SWARM_SCHEMA_VERSION",
    "get_swarm_store_conn",
    "migrate_swarm_store",
    "close_swarm_store_dbs",
    "register_bot",
    "get_bot",
    "list_bots",
    "set_bot_status",
    "pause_bot",
    "resume_bot",
    "get_bot_brief",
    "upsert_bot_brief",
    "get_bot_specializations",
    "update_bot_specializations",
    "record_bot_domain_turn",
    "get_bot_turn_counter",
    "list_bots_due_for_brief_review",
    "upsert_host_lease",
    "get_active_leases",
    "upsert_host_harnesses",
    "list_host_harnesses",
    "upsert_host_workspaces",
    "list_host_workspaces",
    "get_workspace_drift_state",
    "upsert_workspace_drift_state",
    "create_work_order",
    "get_work_order",
    "list_work_orders",
    "update_work_order_status",
    "list_expired_work_orders",
    "list_stale_queued_orders",
    "create_backlog_item",
    "list_backlog_items",
    "get_backlog_item",
    "update_backlog_item",
    "delete_backlog_item",
    "sweep_expired_backlog_items",
    "record_work_order_event",
    "list_work_order_events",
    "list_active_brief_payloads",
    "create_channel",
    "list_channels",
    "get_channel",
    "post_channel_message",
    "list_channel_messages",
    "list_channels_for_synthesis",
    "mark_channel_synthesized",
    "freeze_workspace",
    "get_workspace_freeze",
    "list_workspace_freezes",
    "unfreeze_workspace",
    "record_sentinel_probe_failure",
    "check_and_record_sentinel_unfreeze",
    "create_arena_session",
    "get_arena_session",
    "get_latest_arena_for_channel",
    "list_active_arena_sessions",
    "update_arena_session",
    "record_arena_turn",
    "list_arena_turns",
    "extend_arena_session",
]

SWARM_SCHEMA_VERSION = 15


# server/skills stay lazy-imported: core must not hard-depend on upper layers
# at module load (heavy import chains + import-order cycles).
def _swarm_store_db_path() -> Path:
    try:
        from botex.server.config import get_swarm_store_db_path
    except (ImportError, ValueError):
        from config import get_swarm_store_db_path
    return get_swarm_store_db_path()


def _bots_cfg() -> Dict[str, Any]:
    try:
        from botex.server.config import get_bots_config
    except (ImportError, ValueError):
        from config import get_bots_config
    return get_bots_config()


def _has_injection_pattern(text: str) -> bool:
    try:
        from botex.skills.skills import has_injection_pattern
    except (ImportError, ValueError):
        from skills import has_injection_pattern
    return has_injection_pattern(text)


def _work_order_fsm() -> Any:
    try:
        from botex.core import work_orders as fsm
    except (ImportError, ValueError):
        import work_orders as fsm
    return fsm


def _coerce_int(value: Any, default: int) -> int:
    """int-coerce a config/column value; non-numeric input (incl. None, bool) -> default."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return int(value)


def _default_brief_budget() -> int:
    return _coerce_int(_bots_cfg().get("brief_budget_tokens"), 250)


def _default_lease_ttl() -> int:
    return _coerce_int(_bots_cfg().get("default_lease_ttl_s"), 900)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ============================================================================
# SQLite WAL pooled connections (same pattern as memory index.db)
# ============================================================================


class _PooledSwarmConnection(sqlite3.Connection):
    """Pooled SQLite connection where close() is a no-op to eliminate reopen overhead."""

    def close(self) -> None:
        pass

    def force_close(self) -> None:
        super().close()


_SWARM_CONNS = threading.local()
_ALL_SWARM_CONNS: "weakref.WeakSet[_PooledSwarmConnection]" = weakref.WeakSet()
_SWARM_LOCK = threading.Lock()
_SWARM_SCHEMA_READY: set = set()
_SWARM_SCHEMA_LOCK = threading.Lock()

_SCHEMA_V1_SQL = """
CREATE TABLE IF NOT EXISTS bots_registry (
    slug TEXT PRIMARY KEY,
    namespace TEXT NOT NULL,
    role_desc TEXT DEFAULT '',
    instructions_path TEXT DEFAULT '',
    status TEXT DEFAULT 'active',
    brief_budget_tokens INTEGER DEFAULT 250,
    created_at TEXT,
    updated_at TEXT,
    specializations_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS bot_briefs (
    slug TEXT PRIMARY KEY,
    content TEXT NOT NULL,
    etag TEXT NOT NULL,
    fencing_epoch INTEGER DEFAULT 0,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS host_leases (
    lease_key TEXT PRIMARY KEY,
    bot_slug TEXT NOT NULL,
    host_id TEXT NOT NULL,
    scope_path TEXT NOT NULL,
    fencing_token INTEGER NOT NULL,
    expires_at REAL NOT NULL,
    summary TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS work_orders (
    order_id TEXT PRIMARY KEY,
    bot_slug TEXT,
    epoch INTEGER DEFAULT 0,
    status TEXT DEFAULT 'QUEUED',
    payload_json TEXT DEFAULT '{}',
    created_at TEXT,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_host_leases_expires_bot
    ON host_leases(expires_at, bot_slug);
CREATE INDEX IF NOT EXISTS idx_work_orders_status_updated
    ON work_orders(status, updated_at);
"""


_SCHEMA_V2_COUNTERS_SQL = """
CREATE TABLE IF NOT EXISTS bot_turn_counters (
    slug TEXT PRIMARY KEY,
    pending_turns INTEGER DEFAULT 0,
    last_activity_at REAL DEFAULT 0,
    last_review_at REAL DEFAULT 0
);
"""

_SCHEMA_V3_SQL = """
CREATE TABLE IF NOT EXISTS host_harness_inventory (
    host_id TEXT NOT NULL,
    harness_id TEXT NOT NULL,
    transport TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'online',
    last_seen TEXT NOT NULL,
    capabilities_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (host_id, harness_id)
);
"""

_SCHEMA_V4_SQL = """
CREATE TABLE IF NOT EXISTS channels (
    channel_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    topic TEXT NOT NULL DEFAULT '',
    participants_json TEXT NOT NULL DEFAULT '[]',
    acl_mode TEXT NOT NULL DEFAULT 'participants',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS channel_messages (
    message_id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL,
    sender_slug TEXT NOT NULL,
    sender_origin TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    untrusted INTEGER NOT NULL DEFAULT 1,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY(channel_id) REFERENCES channels(channel_id)
);
CREATE INDEX IF NOT EXISTS idx_channel_messages_chan_created
    ON channel_messages(channel_id, created_at);
"""

_SCHEMA_V5_SQL = """
CREATE TABLE IF NOT EXISTS host_workspaces (
    host_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'enrolled',
    last_seen TEXT NOT NULL,
    PRIMARY KEY (host_id, workspace_id)
);
CREATE TABLE IF NOT EXISTS work_order_events (
    order_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL DEFAULT '',
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL,
    ts TEXT NOT NULL,
    data_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (order_id, seq)
);
"""

_SCHEMA_V6_SQL = """
CREATE TABLE IF NOT EXISTS workspace_freezes (
    freeze_id TEXT PRIMARY KEY,
    workspace_key TEXT NOT NULL UNIQUE,
    workspace_ref TEXT NOT NULL DEFAULT '',
    task_id TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    unconfirmed_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);
"""

_SCHEMA_V9_SQL = """
CREATE TABLE IF NOT EXISTS sentinel_unfreeze_cooldowns (
    workspace_key TEXT PRIMARY KEY,
    last_unfrozen_at REAL NOT NULL,
    last_freeze_id TEXT NOT NULL DEFAULT '',
    requester_origin TEXT NOT NULL DEFAULT ''
);
"""


_SCHEMA_V7_SQL = """
CREATE TABLE IF NOT EXISTS bot_personal_backlog (
    item_id TEXT PRIMARY KEY,
    host_origin TEXT NOT NULL DEFAULT '',
    workspace_id TEXT NOT NULL DEFAULT '',
    repo_hint TEXT NOT NULL DEFAULT '',
    transcript_masked TEXT NOT NULL DEFAULT '',
    parsed_work_order_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bot_personal_backlog_owner
    ON bot_personal_backlog(host_origin, status, expires_at);
"""

_SCHEMA_V11_SQL = """
CREATE INDEX IF NOT EXISTS idx_host_leases_expires_bot
    ON host_leases(expires_at, bot_slug);
CREATE INDEX IF NOT EXISTS idx_work_orders_status_updated
    ON work_orders(status, updated_at);
"""

_SCHEMA_V12_SQL = """
CREATE TABLE IF NOT EXISTS arena_sessions (
    arena_id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL,
    objective TEXT NOT NULL DEFAULT '',
    participants_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'running',
    current_round INTEGER NOT NULL DEFAULT 0,
    max_rounds INTEGER NOT NULL DEFAULT 3,
    max_turns_per_agent INTEGER NOT NULL DEFAULT 3,
    cooldown_s REAL NOT NULL DEFAULT 20.0,
    wake_mode TEXT NOT NULL DEFAULT 'round_robin',
    budget_usd REAL NOT NULL DEFAULT 0.5,
    spent_usd REAL NOT NULL DEFAULT 0.0,
    last_cursor_seq INTEGER NOT NULL DEFAULT 0,
    stop_reason TEXT NOT NULL DEFAULT 'none',
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(channel_id) REFERENCES channels(channel_id)
);
CREATE TABLE IF NOT EXISTS arena_turns (
    turn_id TEXT PRIMARY KEY,
    arena_id TEXT NOT NULL,
    round_idx INTEGER NOT NULL DEFAULT 0,
    sender_slug TEXT NOT NULL,
    cursor_seq INTEGER NOT NULL DEFAULT 0,
    task_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'dispatched',
    message_id TEXT NOT NULL DEFAULT '',
    cost_usd REAL NOT NULL DEFAULT 0.0,
    error_code TEXT NOT NULL DEFAULT '',
    error_detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY(arena_id) REFERENCES arena_sessions(arena_id)
);
CREATE INDEX IF NOT EXISTS idx_arena_sessions_chan_status
    ON arena_sessions(channel_id, status);
CREATE INDEX IF NOT EXISTS idx_arena_turns_arena_round_created
    ON arena_turns(arena_id, round_idx, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_arena_turns_unique_slot
    ON arena_turns(arena_id, round_idx, sender_slug);
"""

_SCHEMA_V15_SQL = """
CREATE TABLE IF NOT EXISTS workspace_drift_state (
    device_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    project TEXT NOT NULL DEFAULT '',
    last_reconciled_sha TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ok',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (device_id, workspace_id)
);
CREATE INDEX IF NOT EXISTS idx_workspace_drift_project
    ON workspace_drift_state(project, updated_at);
"""


def migrate_swarm_store(conn: sqlite3.Connection) -> None:
    """Apply in-place schema migrations gated by ``PRAGMA user_version``; idempotent."""
    row = conn.execute("PRAGMA user_version;").fetchone()
    current = int(row[0]) if row else 0
    if current < 1:
        conn.executescript(_SCHEMA_V1_SQL)
        conn.execute("PRAGMA user_version = 1;")
        conn.commit()
    if current < 2:
        cols = {
            str(r["name"] if isinstance(r, sqlite3.Row) else r[1])
            for r in conn.execute("PRAGMA table_info(bot_briefs);").fetchall()
        }
        if "pinned" not in cols:
            conn.execute("ALTER TABLE bot_briefs ADD COLUMN pinned INTEGER DEFAULT 0;")
        if "author" not in cols:
            conn.execute("ALTER TABLE bot_briefs ADD COLUMN author TEXT DEFAULT 'human';")
        conn.executescript(_SCHEMA_V2_COUNTERS_SQL)
        conn.execute("PRAGMA user_version = 2;")
        conn.commit()
    if current < 3:
        conn.executescript(_SCHEMA_V3_SQL)
        conn.execute("PRAGMA user_version = 3;")
        conn.commit()
    if current < 4:
        conn.executescript(_SCHEMA_V4_SQL)
        conn.execute("PRAGMA user_version = 4;")
        conn.commit()
    if current < 5:
        conn.executescript(_SCHEMA_V5_SQL)
        harness_cols = {
            str(r["name"] if isinstance(r, sqlite3.Row) else r[1])
            for r in conn.execute("PRAGMA table_info(host_harness_inventory);").fetchall()
        }
        if "limits_json" not in harness_cols:
            conn.execute(
                "ALTER TABLE host_harness_inventory"
                " ADD COLUMN limits_json TEXT NOT NULL DEFAULT '{}';"
            )
        conn.execute("PRAGMA user_version = 5;")
        conn.commit()
    if current < 6:
        conn.executescript(_SCHEMA_V6_SQL)
        conn.execute("PRAGMA user_version = 6;")
        conn.commit()
    if current < 7:
        conn.executescript(_SCHEMA_V7_SQL)
        conn.execute("PRAGMA user_version = 7;")
        conn.commit()
    if current < 8:
        bot_cols = {
            str(r["name"] if isinstance(r, sqlite3.Row) else r[1])
            for r in conn.execute("PRAGMA table_info(bots_registry);").fetchall()
        }
        if "specializations_json" not in bot_cols:
            conn.execute(
                "ALTER TABLE bots_registry"
                " ADD COLUMN specializations_json TEXT NOT NULL DEFAULT '{}';"
            )
        conn.execute("PRAGMA user_version = 8;")
        conn.commit()
    if current < 9:
        freeze_cols = {
            str(r["name"] if isinstance(r, sqlite3.Row) else r[1])
            for r in conn.execute("PRAGMA table_info(workspace_freezes);").fetchall()
        }
        for col_name, ddl in (
            ("exec_dirty", "INTEGER NOT NULL DEFAULT 0"),
            ("pre_mutation_manifest_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("origin", "TEXT NOT NULL DEFAULT ''"),
            ("probe_failures", "INTEGER NOT NULL DEFAULT 0"),
            ("escalated_hitl_only", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col_name not in freeze_cols:
                conn.execute(f"ALTER TABLE workspace_freezes ADD COLUMN {col_name} {ddl};")
        conn.executescript(_SCHEMA_V9_SQL)
        conn.execute("PRAGMA user_version = 9;")
        conn.commit()
    if current < 10:
        chan_cols = {
            str(r["name"] if isinstance(r, sqlite3.Row) else r[1])
            for r in conn.execute("PRAGMA table_info(channels);").fetchall()
        }
        for col_name, ddl in (
            ("status", "TEXT NOT NULL DEFAULT 'open'"),
            ("summary", "TEXT NOT NULL DEFAULT ''"),
            ("conclusion", "TEXT NOT NULL DEFAULT ''"),
            ("memory_id", "TEXT NOT NULL DEFAULT ''"),
            ("closed_at", "TEXT NOT NULL DEFAULT ''"),
        ):
            if col_name not in chan_cols:
                conn.execute(f"ALTER TABLE channels ADD COLUMN {col_name} {ddl};")
        conn.execute("PRAGMA user_version = 10;")
        conn.commit()
    if current < 11:
        conn.executescript(_SCHEMA_V11_SQL)
        conn.execute("PRAGMA user_version = 11;")
        conn.commit()
    if current < 12:
        conn.executescript(_SCHEMA_V12_SQL)
        conn.execute("PRAGMA user_version = 12;")
        conn.commit()
    if current < 13:
        arena_cols = {
            str(r["name"] if isinstance(r, sqlite3.Row) else r[1])
            for r in conn.execute("PRAGMA table_info(arena_sessions);").fetchall()
        }
        if "routing_json" not in arena_cols:
            conn.execute(
                "ALTER TABLE arena_sessions ADD COLUMN routing_json TEXT NOT NULL DEFAULT '{}';"
            )
        conn.execute("PRAGMA user_version = 13;")
        conn.commit()
    if current < 14:
        turn_cols = {
            str(r["name"] if isinstance(r, sqlite3.Row) else r[1])
            for r in conn.execute("PRAGMA table_info(arena_turns);").fetchall()
        }
        if "error_code" not in turn_cols:
            conn.execute("ALTER TABLE arena_turns ADD COLUMN error_code TEXT NOT NULL DEFAULT '';")
        if "error_detail" not in turn_cols:
            conn.execute(
                "ALTER TABLE arena_turns ADD COLUMN error_detail TEXT NOT NULL DEFAULT '';"
            )
        conn.execute("PRAGMA user_version = 14;")
        conn.commit()
    if current < 15:
        conn.executescript(_SCHEMA_V15_SQL)
        conn.execute("PRAGMA user_version = 15;")
        conn.commit()


def get_swarm_store_conn(db_path: Optional[Path] = None) -> sqlite3.Connection:
    """Open or retrieve the pooled WAL connection for the swarm store."""
    path = Path(db_path) if db_path is not None else _swarm_store_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    db_key = str(path.resolve())

    if not hasattr(_SWARM_CONNS, "conns"):
        _SWARM_CONNS.conns = {}

    conn = _SWARM_CONNS.conns.get(db_key)
    if conn is not None:
        try:
            conn.execute("SELECT 1;")
            return conn
        except (sqlite3.ProgrammingError, sqlite3.OperationalError):
            conn = None

    conn = sqlite3.connect(
        db_key,
        timeout=5.0,
        check_same_thread=False,
        factory=_PooledSwarmConnection,
    )
    conn.row_factory = sqlite3.Row
    conn._db_path = db_key

    with _SWARM_LOCK:
        _ALL_SWARM_CONNS.add(conn)

    if db_key not in _SWARM_SCHEMA_READY:
        with _SWARM_SCHEMA_LOCK:
            if db_key not in _SWARM_SCHEMA_READY:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                migrate_swarm_store(conn)
                _SWARM_SCHEMA_READY.add(db_key)

    _SWARM_CONNS.conns[db_key] = conn
    return conn


def close_swarm_store_dbs() -> None:
    """Force close all pooled swarm-store connections and clear schema cache."""
    with _SWARM_LOCK:
        conns = list(_ALL_SWARM_CONNS)
        _ALL_SWARM_CONNS.clear()
    for c in conns:
        try:
            c.force_close()
        except Exception:
            pass
    with _SWARM_SCHEMA_LOCK:
        _SWARM_SCHEMA_READY.clear()
    if hasattr(_SWARM_CONNS, "conns"):
        _SWARM_CONNS.conns.clear()


# ============================================================================
# Bots registry
# ============================================================================


_VALID_BOT_STATUSES: Dict[str, str] = {
    "active": "active",
    "paused": "paused",
    "dormant": "dormant",
    "disabled": "disabled",
}
_MIN_BRIEF_BUDGET_TOKENS = 32
_MAX_BRIEF_BUDGET_TOKENS = 2000
_MAX_ROLE_DESC_CHARS = 500
_MAX_NAMESPACE_CHARS = 128


def register_bot(
    slug: str,
    namespace: str,
    role_desc: str = "",
    instructions_path: str = "",
    status: str = "active",
    brief_budget_tokens: int = 250,
    db_path: Optional[Path] = None,
) -> dict:
    """Idempotently register (or re-register) a bot in the swarm registry."""
    clean_slug = sanitize_identifier(str(slug or ""))
    if not clean_slug:
        return {"ok": False, "error": "INVALID_SLUG"}
    raw_ns = str(namespace or "")
    if raw_ns and _has_injection_pattern(raw_ns):
        return {"ok": False, "error": "INJECTION_DETECTED"}
    clean_ns = coerce_text(mask_secrets(raw_ns)).strip()[:_MAX_NAMESPACE_CHARS]
    if not clean_ns:
        return {"ok": False, "error": "INVALID_NAMESPACE"}
    raw_role = str(role_desc or "")
    if raw_role and _has_injection_pattern(raw_role):
        return {"ok": False, "error": "INJECTION_DETECTED"}
    clean_role = coerce_text(mask_secrets(raw_role)).strip()[:_MAX_ROLE_DESC_CHARS]
    clean_instructions = coerce_text(str(instructions_path or "")).strip()
    status_key = coerce_text(str(status or "active")).strip().lower() or "active"
    clean_status = _VALID_BOT_STATUSES.get(status_key)
    if clean_status is None:
        return {"ok": False, "error": "INVALID_STATUS"}
    budget = max(
        _MIN_BRIEF_BUDGET_TOKENS,
        min(_coerce_int(brief_budget_tokens, _default_brief_budget()), _MAX_BRIEF_BUDGET_TOKENS),
    )
    now_iso = _utc_now_iso()
    conn = get_swarm_store_conn(db_path)
    with _SWARM_LOCK, conn:
        conn.execute(
            "INSERT INTO bots_registry"
            " (slug, namespace, role_desc, instructions_path, status,"
            "  brief_budget_tokens, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(slug) DO UPDATE SET"
            "   namespace=excluded.namespace,"
            "   role_desc=excluded.role_desc,"
            "   instructions_path=excluded.instructions_path,"
            "   status=excluded.status,"
            "   brief_budget_tokens=excluded.brief_budget_tokens,"
            "   updated_at=excluded.updated_at;",
            (
                clean_slug,
                clean_ns,
                clean_role,
                clean_instructions,
                clean_status,
                budget,
                now_iso,
                now_iso,
            ),
        )
        row = conn.execute(
            "SELECT slug, namespace, role_desc, instructions_path, status,"
            " brief_budget_tokens, created_at, updated_at"
            " FROM bots_registry WHERE slug = ?;",
            (clean_slug,),
        ).fetchone()
    return {"ok": True, **dict(row)}


def get_bot(slug: str, db_path: Optional[Path] = None) -> Optional[dict]:
    """Return the registry row for ``slug`` or None."""
    clean_slug = sanitize_identifier(str(slug or ""))
    if not clean_slug:
        return None
    conn = get_swarm_store_conn(db_path)
    row = conn.execute(
        "SELECT slug, namespace, role_desc, instructions_path, status,"
        " brief_budget_tokens, created_at, updated_at"
        " FROM bots_registry WHERE slug = ?;",
        (clean_slug,),
    ).fetchone()
    return dict(row) if row is not None else None


def list_bots(
    namespace: str = "",
    status: str = "",
    db_path: Optional[Path] = None,
) -> list[dict]:
    """List registered bots, optionally filtered by namespace and/or status."""
    sql = (
        "SELECT slug, namespace, role_desc, instructions_path, status,"
        " brief_budget_tokens, created_at, updated_at FROM bots_registry"
    )
    clauses: List[str] = []
    params: List[str] = []
    if namespace and str(namespace).strip():
        clauses.append("namespace = ?")
        params.append(str(namespace).strip())
    if status and str(status).strip():
        clauses.append("status = ?")
        params.append(str(status).strip())
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY slug;"
    conn = get_swarm_store_conn(db_path)
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def set_bot_status(slug: str, status: str, db_path: Optional[Path] = None) -> dict:
    """Set a registered bot's status (``active``/``paused``/``dormant``/``disabled``)."""
    clean_slug = sanitize_identifier(str(slug or ""))
    if not clean_slug:
        return {"ok": False, "error": "INVALID_SLUG"}
    clean_status = _VALID_BOT_STATUSES.get(coerce_text(str(status or "")).strip().lower())
    if clean_status is None:
        return {"ok": False, "error": "INVALID_STATUS"}
    conn = get_swarm_store_conn(db_path)
    with _SWARM_LOCK, conn:
        cur = conn.execute(
            "UPDATE bots_registry SET status = ?, updated_at = ? WHERE slug = ?;",
            (clean_status, _utc_now_iso(), clean_slug),
        )
        if cur.rowcount <= 0:
            return {"ok": False, "error": "BOT_NOT_FOUND"}
        row = conn.execute(
            "SELECT slug, namespace, role_desc, instructions_path, status,"
            " brief_budget_tokens, created_at, updated_at"
            " FROM bots_registry WHERE slug = ?;",
            (clean_slug,),
        ).fetchone()
    return {"ok": True, **dict(row)}


def pause_bot(slug: str, db_path: Optional[Path] = None) -> dict:
    """Freeze a bot: status -> ``paused`` (drops out of every ``active``-only query)."""
    return set_bot_status(slug, "paused", db_path=db_path)


def resume_bot(slug: str, db_path: Optional[Path] = None) -> dict:
    """Release a paused/dormant bot back to ``active``."""
    return set_bot_status(slug, "active", db_path=db_path)


# ============================================================================
# Bot specializations (routing hints, schema v8)
# ============================================================================

_SPEC_NOTES_KEY = "notes"
_SPEC_IDENTIFIER_LIST_KEYS = ("skills", "harness_prefs", "can_modes", "auto_dispatch_modes")
_SPEC_LIST_KEYS = _SPEC_IDENTIFIER_LIST_KEYS + ("domains",)
_MAX_SPEC_TOKEN_CHARS = 64
_MAX_SPEC_LIST_ENTRIES = 16
_MAX_SPEC_NOTES_CHARS = 500
# Domain tokens keep path-ish references (repo subtrees, plan dirs): alnum + /._-
_SPEC_DOMAIN_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789/._-")


def _sanitize_spec_domain_token(token: str) -> str:
    cleaned = token.strip()
    if not cleaned or len(cleaned) > _MAX_SPEC_TOKEN_CHARS:
        return ""
    return cleaned if _SPEC_DOMAIN_CHARS.issuperset(cleaned) else ""


def _validate_spec_token_list(key: str, values: Any) -> List[str]:
    if not isinstance(values, (list, tuple)):
        raise ValueError(f"SPECIALIZATIONS_NOT_A_LIST:{key}")
    if len(values) > _MAX_SPEC_LIST_ENTRIES:
        raise ValueError(f"SPECIALIZATIONS_TOO_MANY_ENTRIES:{key}")
    cleaned_tokens: List[str] = []
    for entry in values:
        token = entry.strip() if isinstance(entry, str) else ""
        if key == "domains":
            cleaned = _sanitize_spec_domain_token(token)
        else:
            cleaned = sanitize_identifier(token) if token else ""
            if len(cleaned) > _MAX_SPEC_TOKEN_CHARS:
                cleaned = ""
        if not cleaned:
            raise ValueError(f"SPECIALIZATIONS_INVALID_TOKEN:{key}")
        cleaned_tokens.append(cleaned)
    return cleaned_tokens


def _validate_bot_specializations(spec: Any) -> Dict[str, Any]:
    """Validate operator-authored routing hints; any violation raises ValueError."""
    if spec is None:
        return {}
    if not isinstance(spec, Mapping):
        raise ValueError("SPECIALIZATIONS_NOT_OBJECT")
    cleaned: Dict[str, Any] = {}
    for raw_key, value in spec.items():
        key = raw_key if isinstance(raw_key, str) else ""
        if key == _SPEC_NOTES_KEY:
            # mask first, trim after — a pre-trim can cut a secret below pattern thresholds
            cleaned[key] = coerce_text(mask_secrets(str(value or "")))[:_MAX_SPEC_NOTES_CHARS]
        elif key in _SPEC_LIST_KEYS:
            cleaned[key] = _validate_spec_token_list(key, value)
        else:
            raise ValueError("UNKNOWN_SPECIALIZATION_KEY")
    return cleaned


def _parse_bot_specializations(raw: Any) -> Dict[str, Any]:
    try:
        parsed = json.loads(str(raw or "{}"))
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def get_bot_specializations(conn: sqlite3.Connection, slug: str) -> Dict[str, Any]:
    """Return the stored specializations dict for ``slug`` ({} when absent)."""
    clean_slug = sanitize_identifier(str(slug or ""))
    if not clean_slug:
        return {}
    row = conn.execute(
        "SELECT specializations_json FROM bots_registry WHERE slug = ?;",
        (clean_slug,),
    ).fetchone()
    if row is None:
        return {}
    return _parse_bot_specializations(row[0])


def update_bot_specializations(
    conn: sqlite3.Connection,
    slug: str,
    spec_dict: Any,
) -> Dict[str, Any]:
    """Validate and persist specializations for a registered bot; returns the cleaned dict."""
    clean_slug = sanitize_identifier(str(slug or ""))
    if not clean_slug:
        raise ValueError("INVALID_SLUG")
    cleaned = _validate_bot_specializations(spec_dict)
    spec_json = coerce_text(json.dumps(cleaned, ensure_ascii=False, sort_keys=True))
    with _SWARM_LOCK, conn:
        registered = conn.execute(
            "SELECT 1 FROM bots_registry WHERE slug = ?;",
            (clean_slug,),
        ).fetchone()
        if registered is None:
            raise ValueError("BOT_NOT_REGISTERED")
        conn.execute(
            "UPDATE bots_registry SET specializations_json = ?, updated_at = ? WHERE slug = ?;",
            (spec_json, _utc_now_iso(), clean_slug),
        )
    return cleaned


# ============================================================================
# Bot briefs (souls)
# ============================================================================


_VALID_BRIEF_AUTHORS: Dict[str, str] = {
    "human": "human",
    "curator": "curator",
}


def get_bot_brief(slug: str, db_path: Optional[Path] = None) -> Optional[dict]:
    """Return the stored brief row for ``slug`` or None."""
    clean_slug = sanitize_identifier(str(slug or ""))
    if not clean_slug:
        return None
    conn = get_swarm_store_conn(db_path)
    row = conn.execute(
        "SELECT slug, content, etag, fencing_epoch, updated_at,"
        " COALESCE(pinned, 0) AS pinned, COALESCE(author, 'human') AS author"
        " FROM bot_briefs WHERE slug = ?;",
        (clean_slug,),
    ).fetchone()
    if row is None:
        return None
    out = dict(row)
    out["pinned"] = bool(int(out.get("pinned") or 0))
    return out


def upsert_bot_brief(
    slug: str,
    content: str,
    *,
    expected_etag: Optional[str] = None,
    pinned: Optional[bool] = None,
    author: str = "human",
    decrement_turns: Optional[int] = None,
    review_ts: Optional[float] = None,
    db_path: Optional[Path] = None,
) -> dict:
    """Validate, mask and store a bot brief; enforces CAS/pinned guards inside BEGIN IMMEDIATE.

    Rejects with ``BOT_NOT_FOUND``, ``BOT_INACTIVE`` (when ``author == 'curator'``),
    ``INJECTION_DETECTED``, ``BRIEF_TOO_LARGE``, ``CURATOR_SKIPPED_PINNED``, or
    ``ETAG_MISMATCH``. When ``author == 'curator'`` or ``decrement_turns`` is
    provided, decrements ``bot_turn_counters.pending_turns`` atomically.
    """
    clean_slug = sanitize_identifier(str(slug or ""))
    if not clean_slug:
        return {"ok": False, "error": "INVALID_SLUG"}
    clean_author = _VALID_BRIEF_AUTHORS.get(str(author or "human").strip().lower())
    if clean_author is None:
        return {"ok": False, "error": "INVALID_AUTHOR"}

    raw = str(content or "")
    if _has_injection_pattern(raw):
        return {"ok": False, "error": "INJECTION_DETECTED"}
    masked = coerce_text(mask_secrets(raw))
    etag = hashlib.sha256(masked.encode("utf-8")).hexdigest()[:32]
    now_iso = _utc_now_iso()
    rev_ts = float(review_ts) if review_ts is not None else time.time()

    conn = get_swarm_store_conn(db_path)
    with _SWARM_LOCK:
        if conn.in_transaction:
            conn.rollback()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            bot = conn.execute(
                "SELECT slug, namespace, role_desc, status, brief_budget_tokens"
                " FROM bots_registry WHERE slug = ?;",
                (clean_slug,),
            ).fetchone()
            if bot is None:
                conn.rollback()
                return {"ok": False, "error": "BOT_NOT_FOUND"}
            if clean_author == "curator" and str(bot["status"] or "active").lower() != "active":
                conn.rollback()
                return {"ok": False, "error": "BOT_INACTIVE"}

            budget = _coerce_int(bot["brief_budget_tokens"], _default_brief_budget())
            est_tokens = math.ceil(len(masked) / 4) if masked else 0
            if est_tokens > budget:
                conn.rollback()
                return {
                    "ok": False,
                    "error": "BRIEF_TOO_LARGE",
                    "tokens": est_tokens,
                    "budget": budget,
                }

            existing = conn.execute(
                "SELECT fencing_epoch, etag, COALESCE(pinned, 0) AS pinned"
                " FROM bot_briefs WHERE slug = ?;",
                (clean_slug,),
            ).fetchone()
            existing_pinned = int(existing["pinned"] or 0) if existing is not None else 0
            existing_etag = str(existing["etag"] or "") if existing is not None else ""
            if clean_author == "curator" and existing_pinned == 1:
                conn.rollback()
                return {"ok": False, "error": "CURATOR_SKIPPED_PINNED"}
            if expected_etag is not None and existing_etag != str(expected_etag):
                conn.rollback()
                return {
                    "ok": False,
                    "error": "ETAG_MISMATCH",
                    "current_etag": existing_etag,
                }

            prev_epoch = _coerce_int(existing["fencing_epoch"], 0) if existing is not None else 0
            new_epoch = prev_epoch + 1
            new_pinned = (
                int(bool(pinned))
                if (pinned is not None and clean_author == "human")
                else existing_pinned
            )

            conn.execute(
                "INSERT INTO bot_briefs"
                " (slug, content, etag, fencing_epoch, updated_at, pinned, author)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(slug) DO UPDATE SET"
                "   content=excluded.content,"
                "   etag=excluded.etag,"
                "   fencing_epoch=excluded.fencing_epoch,"
                "   updated_at=excluded.updated_at,"
                "   pinned=excluded.pinned,"
                "   author=excluded.author;",
                (clean_slug, masked, etag, new_epoch, now_iso, new_pinned, clean_author),
            )
            if decrement_turns is not None or clean_author == "curator":
                dec = max(0, _coerce_int(decrement_turns, 0))
                conn.execute(
                    "INSERT INTO bot_turn_counters"
                    " (slug, pending_turns, last_activity_at, last_review_at)"
                    " VALUES (?, 0, 0, ?)"
                    " ON CONFLICT(slug) DO UPDATE SET"
                    "   pending_turns=MAX(0, pending_turns - ?),"
                    "   last_review_at=?;",
                    (clean_slug, rev_ts, dec, rev_ts),
                )
            else:
                conn.execute(
                    "INSERT INTO bot_turn_counters"
                    " (slug, pending_turns, last_activity_at, last_review_at)"
                    " VALUES (?, 0, 0, ?)"
                    " ON CONFLICT(slug) DO UPDATE SET"
                    "   pending_turns=0,"
                    "   last_review_at=?;",
                    (clean_slug, rev_ts, rev_ts),
                )
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
    return {
        "ok": True,
        "slug": clean_slug,
        "namespace": bot["namespace"],
        "role_desc": bot["role_desc"],
        "status": bot["status"],
        "pinned": bool(new_pinned),
        "author": clean_author,
        "content": masked,
        "etag": etag,
        "fencing_epoch": new_epoch,
        "updated_at": now_iso,
    }


def record_bot_domain_turn(
    namespace_or_slug: str,
    inc: int = 1,
    *,
    now: Optional[float] = None,
    db_path: Optional[Path] = None,
) -> int:
    """Increment ``pending_turns`` for active bots matching ``slug`` or ``namespace``."""
    target = coerce_text(str(namespace_or_slug or "")).strip()
    if not target:
        return 0
    step = max(1, _coerce_int(inc, 1))
    now_val = float(now) if now is not None else time.time()
    conn = get_swarm_store_conn(db_path)
    with _SWARM_LOCK:
        if conn.in_transaction:
            conn.rollback()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            rows = conn.execute(
                "SELECT slug FROM bots_registry"
                " WHERE status = 'active' AND (slug = ? OR namespace = ?);",
                (target, target),
            ).fetchall()
            for r in rows:
                conn.execute(
                    "INSERT INTO bot_turn_counters"
                    " (slug, pending_turns, last_activity_at, last_review_at)"
                    " VALUES (?, ?, ?, 0)"
                    " ON CONFLICT(slug) DO UPDATE SET"
                    "   pending_turns=pending_turns + excluded.pending_turns,"
                    "   last_activity_at=MAX(last_activity_at, excluded.last_activity_at);",
                    (str(r["slug"]), step, now_val),
                )
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
    return len(rows)


def get_bot_turn_counter(slug: str, db_path: Optional[Path] = None) -> dict:
    """Return turn-counter metadata for ``slug`` (zeros when not yet tracked)."""
    clean_slug = sanitize_identifier(str(slug or ""))
    if not clean_slug:
        return {"slug": "", "pending_turns": 0, "last_activity_at": 0.0, "last_review_at": 0.0}
    conn = get_swarm_store_conn(db_path)
    row = conn.execute(
        "SELECT slug, pending_turns, last_activity_at, last_review_at"
        " FROM bot_turn_counters WHERE slug = ?;",
        (clean_slug,),
    ).fetchone()
    if row is None:
        return {
            "slug": clean_slug,
            "pending_turns": 0,
            "last_activity_at": 0.0,
            "last_review_at": 0.0,
        }
    return {
        "slug": str(row["slug"]),
        "pending_turns": int(row["pending_turns"] or 0),
        "last_activity_at": float(row["last_activity_at"] or 0.0),
        "last_review_at": float(row["last_review_at"] or 0.0),
    }


def list_bots_due_for_brief_review(
    now: Optional[float] = None,
    *,
    turn_threshold: Optional[int] = None,
    idle_s: Optional[int] = None,
    min_idle_turns: Optional[int] = None,
    min_review_interval_s: Optional[int] = None,
    limit: Optional[int] = None,
    db_path: Optional[Path] = None,
) -> list[dict]:
    """Return active, unpinned bots satisfying turn-threshold or idle-debounce triggers."""
    cfg = _bots_cfg()
    now_val = float(now) if now is not None else time.time()
    t_thresh = max(
        1,
        int(turn_threshold)
        if turn_threshold is not None
        else _coerce_int(cfg.get("brief_review_turn_threshold"), 20),
    )
    idle_win = max(
        1,
        int(idle_s) if idle_s is not None else _coerce_int(cfg.get("brief_review_idle_s"), 900),
    )
    min_idle = max(
        1,
        int(min_idle_turns)
        if min_idle_turns is not None
        else _coerce_int(cfg.get("brief_review_min_idle_turns"), 3),
    )
    cooldown = max(
        0,
        int(min_review_interval_s)
        if min_review_interval_s is not None
        else _coerce_int(cfg.get("brief_review_cooldown_s"), 300),
    )
    sql = (
        "SELECT r.slug, r.namespace, r.role_desc, r.brief_budget_tokens,"
        " COALESCE(b.etag, '') AS current_etag,"
        " COALESCE(b.fencing_epoch, 0) AS fencing_epoch,"
        " COALESCE(c.pending_turns, 0) AS pending_turns,"
        " COALESCE(c.last_activity_at, 0.0) AS last_activity_at,"
        " COALESCE(c.last_review_at, 0.0) AS last_review_at"
        " FROM bots_registry r"
        " JOIN bot_turn_counters c ON c.slug = r.slug"
        " LEFT JOIN bot_briefs b ON b.slug = r.slug"
        " WHERE r.status = 'active'"
        "   AND COALESCE(b.pinned, 0) = 0"
        "   AND (COALESCE(c.last_review_at, 0.0) <= 0"
        "        OR (? - COALESCE(c.last_review_at, 0.0)) >= ?)"
        "   AND ("
        "       COALESCE(c.pending_turns, 0) >= ?"
        "       OR ("
        "           COALESCE(c.pending_turns, 0) >= ?"
        "           AND COALESCE(c.last_activity_at, 0.0) > 0"
        "           AND (? - COALESCE(c.last_activity_at, 0.0)) >= ?"
        "       )"
        "   )"
        " ORDER BY c.pending_turns DESC, r.slug ASC"
    )
    params: list[Any] = [now_val, cooldown, t_thresh, min_idle, now_val, idle_win]
    if limit is not None:
        lim = max(1, _coerce_int(limit, 1))
        sql += " LIMIT ?"
        params.append(lim)
    sql += ";"
    conn = get_swarm_store_conn(db_path)
    rows = conn.execute(sql, tuple(params)).fetchall()
    return [dict(r) for r in rows]


# ============================================================================
# Host leases (fencing)
# ============================================================================


def _scope_key(scope_raw: str) -> str:
    """Deterministic lease-key scope component: identifier scopes stay readable,
    path-like scopes fold to a short SHA-256 digest."""
    clean = sanitize_identifier(scope_raw)
    if clean:
        return clean
    return hashlib.sha256(scope_raw.encode("utf-8")).hexdigest()[:16]


def upsert_host_lease(
    bot_slug: str,
    host_id: str,
    scope_path: str,
    summary: str,
    *,
    fencing_token: int = 0,
    ttl_s: Optional[int] = None,
    db_path: Optional[Path] = None,
) -> dict:
    """Acquire/refresh a fenced lease ``<slug>:<scope>`` for a host.

    On an active lease (``expires_at > now``), the same ``host_id`` may refresh
    with an equal or higher ``fencing_token``; another host must supply a
    strictly higher token or receive ``lease_held`` / ``stale_epoch``. On an
    expired lease, the stored token advances monotonically to at least
    ``existing_token + 1`` so a returning zombie host cannot reclaim it.
    """
    clean_slug = sanitize_identifier(str(bot_slug or ""))
    if not clean_slug:
        return {"ok": False, "error": "INVALID_SLUG"}
    clean_host = coerce_text(str(host_id or "")).strip()
    if not clean_host:
        return {"ok": False, "error": "INVALID_HOST"}
    scope_raw = coerce_text(str(scope_path or "")).strip()
    if not scope_raw:
        return {"ok": False, "error": "INVALID_SCOPE"}
    clean_summary = coerce_text(mask_secrets(str(summary or ""))).strip()
    lease_key = clean_slug + ":" + _scope_key(scope_raw)
    token = int(fencing_token) if fencing_token is not None else 0
    ttl = int(ttl_s) if ttl_s is not None else _default_lease_ttl()
    now = time.time()
    expires_at = now + ttl

    conn = get_swarm_store_conn(db_path)
    with _SWARM_LOCK:
        if conn.in_transaction:
            conn.rollback()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            bot_row = conn.execute(
                "SELECT status FROM bots_registry WHERE slug = ?;",
                (clean_slug,),
            ).fetchone()
            if bot_row is not None and str(bot_row["status"] or "active").lower() != "active":
                conn.rollback()
                return {
                    "ok": False,
                    "status": "bot_inactive",
                    "bot_status": str(bot_row["status"]),
                }
            existing = conn.execute(
                "SELECT host_id, fencing_token, expires_at FROM host_leases WHERE lease_key = ?;",
                (lease_key,),
            ).fetchone()
            effective_token = token
            if existing is not None:
                existing_host = str(existing["host_id"] or "")
                existing_token = int(existing["fencing_token"])
                existing_exp = float(existing["expires_at"])
                if existing_exp > now:
                    if token < existing_token or (
                        token == existing_token and clean_host != existing_host
                    ):
                        conn.rollback()
                        return {
                            "ok": False,
                            "status": "stale_epoch" if token < existing_token else "lease_held",
                            "holder_host": existing_host,
                            "current_fencing_token": existing_token,
                        }
                elif effective_token <= existing_token:
                    effective_token = existing_token + 1

            conn.execute(
                "INSERT INTO host_leases"
                " (lease_key, bot_slug, host_id, scope_path, fencing_token, expires_at, summary)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(lease_key) DO UPDATE SET"
                "   bot_slug=excluded.bot_slug,"
                "   host_id=excluded.host_id,"
                "   scope_path=excluded.scope_path,"
                "   fencing_token=excluded.fencing_token,"
                "   expires_at=excluded.expires_at,"
                "   summary=excluded.summary;",
                (
                    lease_key,
                    clean_slug,
                    clean_host,
                    scope_raw,
                    effective_token,
                    expires_at,
                    clean_summary,
                ),
            )
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
    return {
        "ok": True,
        "status": "active",
        "lease_key": lease_key,
        "fencing_token": effective_token,
        "expires_at": expires_at,
    }


def get_active_leases(
    bot_slug: str = "",
    now: Optional[float] = None,
    db_path: Optional[Path] = None,
) -> list[dict]:
    """List leases with ``expires_at > now``, optionally scoped to one bot."""
    now_val = float(now) if now is not None else time.time()
    sql = (
        "SELECT lease_key, bot_slug, host_id, scope_path, fencing_token,"
        " expires_at, summary FROM host_leases WHERE expires_at > ?"
    )
    params: List[Any] = [now_val]
    if bot_slug and str(bot_slug).strip():
        sql += " AND bot_slug = ?"
        params.append(sanitize_identifier(str(bot_slug).strip()))
    sql += " ORDER BY lease_key;"
    conn = get_swarm_store_conn(db_path)
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


# ============================================================================
# Host harness inventory (Edge-reported live harnesses)
# ============================================================================


_VALID_HARNESS_STATUSES: Dict[str, str] = {
    "online": "online",
    "degraded": "degraded",
    "offline": "offline",
    "stale": "stale",
}
_MAX_TRANSPORT_CHARS = 64


def _coerce_capabilities_json(value: Any) -> str:
    if isinstance(value, str):
        raw = value.strip()
        if raw:
            try:
                parsed = json.loads(raw)
            except (ValueError, TypeError):
                parsed = None
            if isinstance(parsed, (dict, list)):
                return coerce_text(mask_secrets(json.dumps(parsed, ensure_ascii=False)))
        return "{}"
    if isinstance(value, (dict, list)):
        try:
            return coerce_text(mask_secrets(json.dumps(value, ensure_ascii=False)))
        except (ValueError, TypeError):
            pass
    return "{}"


def _parse_capabilities(raw: Any) -> Any:
    try:
        return json.loads(str(raw or "{}"))
    except (ValueError, TypeError):
        return {}


def upsert_host_harnesses(
    host_id: str,
    harnesses: List[dict],
    *,
    last_seen: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> list[dict]:
    """Upsert the live-harness inventory reported by an Edge host; returns stored rows."""
    clean_host = coerce_text(str(host_id or "")).strip()
    if not clean_host:
        return []
    seen_default = coerce_text(str(last_seen or "")).strip() or _utc_now_iso()
    conn = get_swarm_store_conn(db_path)
    stored: list[dict] = []
    with _SWARM_LOCK, conn:
        for entry in harnesses or ():
            if not isinstance(entry, Mapping):
                continue
            harness_id = sanitize_identifier(str(entry.get("harness_id") or ""))
            transport = coerce_text(str(entry.get("transport") or "")).strip()
            if not harness_id or not transport:
                continue
            transport = transport[:_MAX_TRANSPORT_CHARS]
            status_key = coerce_text(str(entry.get("status") or "online")).strip().lower()
            clean_status = _VALID_HARNESS_STATUSES.get(status_key, "online")
            seen = coerce_text(str(entry.get("last_seen") or seen_default)).strip() or seen_default
            caps_json = _coerce_capabilities_json(
                entry.get("capabilities", entry.get("capabilities_json"))
            )
            limits_json = _coerce_capabilities_json(entry.get("limits", entry.get("limits_json")))
            conn.execute(
                "INSERT INTO host_harness_inventory"
                " (host_id, harness_id, transport, status, last_seen,"
                "  capabilities_json, limits_json)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(host_id, harness_id) DO UPDATE SET"
                "   transport=excluded.transport,"
                "   status=excluded.status,"
                "   last_seen=excluded.last_seen,"
                "   capabilities_json=excluded.capabilities_json,"
                "   limits_json=excluded.limits_json;",
                (clean_host, harness_id, transport, clean_status, seen, caps_json, limits_json),
            )
            stored.append(
                {
                    "host_id": clean_host,
                    "harness_id": harness_id,
                    "transport": transport,
                    "status": clean_status,
                    "last_seen": seen,
                    "capabilities": _parse_capabilities(caps_json),
                    "capabilities_json": caps_json,
                    "limits": _parse_capabilities(limits_json),
                    "limits_json": limits_json,
                }
            )
    return stored


def list_host_harnesses(
    host_id: Optional[str] = None,
    *,
    stale_after_s: int = 120,
    now: Optional[datetime] = None,
    db_path: Optional[Path] = None,
) -> list[dict]:
    """List reported harnesses; rows idle beyond ``stale_after_s`` surface as ``stale``."""
    conn = get_swarm_store_conn(db_path)
    sql = (
        "SELECT host_id, harness_id, transport, status, last_seen,"
        " capabilities_json, limits_json FROM host_harness_inventory"
    )
    params: List[Any] = []
    if host_id and str(host_id).strip():
        sql += " WHERE host_id = ?"
        params.append(coerce_text(str(host_id).strip()))
    sql += " ORDER BY host_id, harness_id;"
    now_dt = now if isinstance(now, datetime) else datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    stale_after = max(0, _coerce_int(stale_after_s, 120))
    out: list[dict] = []
    for row in conn.execute(sql, params).fetchall():
        item = dict(row)
        item["capabilities"] = _parse_capabilities(item.get("capabilities_json"))
        item["limits"] = _parse_capabilities(item.get("limits_json"))
        age_s: Optional[float] = None
        try:
            seen_dt = datetime.fromisoformat(str(item.get("last_seen") or ""))
            if seen_dt.tzinfo is None:
                seen_dt = seen_dt.replace(tzinfo=timezone.utc)
            age_s = max(0.0, (now_dt - seen_dt).total_seconds())
        except ValueError:
            age_s = None
        item["age_s"] = age_s
        if age_s is not None and age_s > stale_after:
            item["status"] = "stale"
        out.append(item)
    return out


# ============================================================================
# Host workspaces (Edge-reported workspace enrolment; ZERO filesystem paths)
# ============================================================================


_VALID_WORKSPACE_STATES: Dict[str, str] = {
    "enrolled": "enrolled",
    "candidate": "candidate",
    "disabled": "disabled",
}
_MAX_WORKSPACE_LABEL_CHARS = 128


def upsert_host_workspaces(
    host_id: str,
    workspaces: List[dict],
    *,
    last_seen: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> list[dict]:
    """Upsert workspace enrolments reported by an Edge host; returns stored rows.

    Only ``workspace_id``/``label``/``state``/``last_seen`` are read from each
    entry — unexpected keys (``root``, ``path``, ...) are stripped so no
    filesystem path can ever reach this table.
    """
    clean_host = coerce_text(str(host_id or "")).strip()
    if not clean_host:
        return []
    seen_default = coerce_text(str(last_seen or "")).strip() or _utc_now_iso()
    conn = get_swarm_store_conn(db_path)
    stored: list[dict] = []
    with _SWARM_LOCK, conn:
        for entry in workspaces or ():
            if not isinstance(entry, Mapping):
                continue
            ws_id = sanitize_identifier(str(entry.get("workspace_id") or ""))
            if not ws_id:
                continue
            label = coerce_text(mask_secrets(str(entry.get("label") or ""))).strip()
            label = label[:_MAX_WORKSPACE_LABEL_CHARS]
            state_key = coerce_text(str(entry.get("state") or "")).strip().lower()
            clean_state = _VALID_WORKSPACE_STATES.get(state_key, "enrolled")
            seen = coerce_text(str(entry.get("last_seen") or seen_default)).strip() or seen_default
            conn.execute(
                "INSERT INTO host_workspaces"
                " (host_id, workspace_id, label, state, last_seen)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(host_id, workspace_id) DO UPDATE SET"
                "   label=excluded.label,"
                "   state=excluded.state,"
                "   last_seen=excluded.last_seen;",
                (clean_host, ws_id, label, clean_state, seen),
            )
            stored.append(
                {
                    "host_id": clean_host,
                    "workspace_id": ws_id,
                    "label": label,
                    "state": clean_state,
                    "last_seen": seen,
                }
            )
    return stored


def list_host_workspaces(
    host_id: Optional[str] = None,
    *,
    db_path: Optional[Path] = None,
) -> list[dict]:
    """List enrolled workspaces, optionally scoped to a single host."""
    sql = "SELECT host_id, workspace_id, label, state, last_seen FROM host_workspaces"
    params: List[Any] = []
    if host_id and str(host_id).strip():
        sql += " WHERE host_id = ?"
        params.append(coerce_text(str(host_id).strip()))
    sql += " ORDER BY host_id, workspace_id;"
    conn = get_swarm_store_conn(db_path)
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


_VALID_WORKSPACE_DRIFT_STATUSES: Dict[str, str] = {
    "ok": "ok",
    "baseline": "baseline",
    "no_git": "no_git",
    "history_rewritten": "history_rewritten",
    "truncated": "truncated",
}


def get_workspace_drift_state(
    device_id: str,
    workspace_id: str,
    *,
    conn: Optional[sqlite3.Connection] = None,
    db_path: Optional[Path] = None,
) -> Optional[dict]:
    """Return the last reconciled drift row for ``(device_id, workspace_id)``."""
    clean_dev = coerce_text(str(device_id or "")).strip()
    clean_ws = sanitize_identifier(str(workspace_id or ""))
    if not clean_dev or not clean_ws:
        return None
    db = conn if conn is not None else get_swarm_store_conn(db_path)
    row = db.execute(
        "SELECT device_id, workspace_id, project, last_reconciled_sha, status, updated_at"
        " FROM workspace_drift_state"
        " WHERE device_id = ? AND workspace_id = ?;",
        (clean_dev, clean_ws),
    ).fetchone()
    return dict(row) if row is not None else None


def upsert_workspace_drift_state(
    device_id: str,
    workspace_id: str,
    project: str,
    last_reconciled_sha: str,
    status: str = "ok",
    *,
    updated_at: Optional[str] = None,
    conn: Optional[sqlite3.Connection] = None,
    db_path: Optional[Path] = None,
) -> Optional[dict]:
    """Upsert per-workspace git drift anchor reported by an Edge host."""
    clean_dev = coerce_text(str(device_id or "")).strip()
    clean_ws = sanitize_identifier(str(workspace_id or ""))
    if not clean_dev or not clean_ws:
        return None
    clean_proj = coerce_text(mask_secrets(str(project or ""))).strip().lower()[:64]
    clean_sha = coerce_text(str(last_reconciled_sha or "")).strip().lower()[:40]
    status_key = coerce_text(str(status or "")).strip().lower()
    clean_status = _VALID_WORKSPACE_DRIFT_STATUSES.get(status_key, "ok")
    ts = coerce_text(str(updated_at or "")).strip() or _utc_now_iso()
    db = conn if conn is not None else get_swarm_store_conn(db_path)
    with _SWARM_LOCK, db:
        db.execute(
            "INSERT INTO workspace_drift_state"
            " (device_id, workspace_id, project, last_reconciled_sha, status, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(device_id, workspace_id) DO UPDATE SET"
            "   project=excluded.project,"
            "   last_reconciled_sha=excluded.last_reconciled_sha,"
            "   status=excluded.status,"
            "   updated_at=excluded.updated_at;",
            (clean_dev, clean_ws, clean_proj, clean_sha, clean_status, ts),
        )
    return {
        "device_id": clean_dev,
        "workspace_id": clean_ws,
        "project": clean_proj,
        "last_reconciled_sha": clean_sha,
        "status": clean_status,
        "updated_at": ts,
    }


# ============================================================================
# Work orders persistence (Wave 2 REST backing store)
# ============================================================================


_MAX_ORDER_REASON_CHARS = 400


def _order_row_dict(row: sqlite3.Row) -> dict:
    item = dict(row)
    raw = item.pop("payload_json", None)
    payload: Dict[str, Any] = {}
    try:
        parsed = json.loads(str(raw or "{}"))
        if isinstance(parsed, dict):
            payload = parsed
    except (ValueError, TypeError):
        payload = {}
    out = dict(payload)
    out.update(item)
    return out


def _norm_order_status(fsm: Any, value: Any) -> str:
    norm = str(value or "").strip().upper()
    return {s: s for s in fsm.ALL_STATUSES}.get(norm, "")


def create_work_order(order_dict: dict, db_path: Optional[Path] = None) -> dict:
    """Persist a new work order; refuses to overwrite an existing ``order_id``."""
    d = order_dict if isinstance(order_dict, Mapping) else {}
    clean_id = sanitize_identifier(str(d.get("order_id") or ""))
    if not clean_id:
        return {"ok": False, "error": "INVALID_ORDER_ID"}
    fsm = _work_order_fsm()
    clean_status = _norm_order_status(fsm, d.get("status") or "QUEUED")
    if not clean_status:
        return {"ok": False, "error": "INVALID_STATUS"}
    bot_slug = sanitize_identifier(str(d.get("bot_slug") or ""))
    try:
        epoch = int(d.get("epoch") or 0)
    except (TypeError, ValueError):
        epoch = 0
    try:
        payload_str = coerce_text(mask_secrets(json.dumps(dict(d), ensure_ascii=False)))
    except (TypeError, ValueError):
        return {"ok": False, "error": "INVALID_PAYLOAD"}
    now_iso = _utc_now_iso()
    conn = get_swarm_store_conn(db_path)
    with _SWARM_LOCK, conn:
        exists = conn.execute(
            "SELECT 1 FROM work_orders WHERE order_id = ?;", (clean_id,)
        ).fetchone()
        if exists is not None:
            return {"ok": False, "error": "ORDER_EXISTS", "order_id": clean_id}
        conn.execute(
            "INSERT INTO work_orders"
            " (order_id, bot_slug, epoch, status, payload_json, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?);",
            (clean_id, bot_slug, epoch, clean_status, payload_str, now_iso, now_iso),
        )
    return {"ok": True, "order_id": clean_id, "status": clean_status, "epoch": epoch}


def get_work_order(order_id: str, db_path: Optional[Path] = None) -> Optional[dict]:
    """Return the stored order (columns + parsed payload) or None."""
    clean_id = sanitize_identifier(str(order_id or ""))
    if not clean_id:
        return None
    conn = get_swarm_store_conn(db_path)
    row = conn.execute(
        "SELECT order_id, bot_slug, epoch, status, payload_json, created_at, updated_at"
        " FROM work_orders WHERE order_id = ?;",
        (clean_id,),
    ).fetchone()
    return _order_row_dict(row) if row is not None else None


def list_work_orders(
    *,
    status: Optional[str] = None,
    bot_slug: Optional[str] = None,
    limit: int = 100,
    db_path: Optional[Path] = None,
) -> list[dict]:
    """List stored orders, optionally filtered by status (normalized) and/or bot."""
    sql = (
        "SELECT order_id, bot_slug, epoch, status, payload_json, created_at, updated_at"
        " FROM work_orders"
    )
    clauses: List[str] = []
    params: List[Any] = []
    if status and str(status).strip():
        clean_status = _norm_order_status(_work_order_fsm(), status)
        if not clean_status:
            return []
        clauses.append("status = ?")
        params.append(clean_status)
    if bot_slug and str(bot_slug).strip():
        clauses.append("bot_slug = ?")
        params.append(sanitize_identifier(str(bot_slug).strip()))
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY updated_at DESC, order_id ASC LIMIT ?;"
    params.append(max(1, min(_coerce_int(limit, 100), 1000)))
    conn = get_swarm_store_conn(db_path)
    return [_order_row_dict(r) for r in conn.execute(sql, params).fetchall()]


def update_work_order_status(
    order_id: str,
    target_status: str,
    *,
    reason: str = "",
    fencing_epoch: Optional[int] = None,
    force: bool = False,
    db_path: Optional[Path] = None,
) -> dict:
    """CAS-guarded status transition enforcing the WorkOrder state machine.

    When ``fencing_epoch`` is supplied it must equal the stored epoch — a
    mismatch means a stale writer. ``PAUSED`` orders refuse ``FENCED``
    transitions unless ``force=True`` (operator lease-freeze).
    """
    clean_id = sanitize_identifier(str(order_id or ""))
    if not clean_id:
        return {"ok": False, "error": "INVALID_ORDER_ID"}
    fsm = _work_order_fsm()
    target = _norm_order_status(fsm, target_status)
    if not target:
        return {"ok": False, "error": "INVALID_STATUS"}
    clean_reason = coerce_text(mask_secrets(str(reason or ""))).strip()[:_MAX_ORDER_REASON_CHARS]
    now_iso = _utc_now_iso()
    conn = get_swarm_store_conn(db_path)
    with _SWARM_LOCK:
        if conn.in_transaction:
            conn.rollback()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            row = conn.execute(
                "SELECT order_id, epoch, status, payload_json FROM work_orders WHERE order_id = ?;",
                (clean_id,),
            ).fetchone()
            if row is None:
                conn.rollback()
                return {"ok": False, "error": "ORDER_NOT_FOUND", "order_id": clean_id}
            current = str(row["status"] or "")
            cur_epoch = _coerce_int(row["epoch"], 0)
            if fencing_epoch is not None and _coerce_int(fencing_epoch, -1) != cur_epoch:
                conn.rollback()
                return {
                    "ok": False,
                    "error": "EPOCH_MISMATCH",
                    "order_id": clean_id,
                    "current_epoch": cur_epoch,
                }
            if (
                current == fsm.WorkOrderStatus.PAUSED
                and target == fsm.WorkOrderStatus.FENCED
                and not force
            ):
                conn.rollback()
                return {
                    "ok": False,
                    "status": current,
                    "reason": "paused_lease_frozen",
                    "order_id": clean_id,
                }
            if current in fsm.TERMINAL_STATUSES:
                conn.rollback()
                return {
                    "ok": False,
                    "status": current,
                    "reason": "order_terminal",
                    "order_id": clean_id,
                }
            if not fsm.can_transition(current, target):
                conn.rollback()
                return {
                    "ok": False,
                    "status": current,
                    "reason": "illegal_transition",
                    "from": current,
                    "to": target,
                    "order_id": clean_id,
                }
            payload: Dict[str, Any] = {}
            if row["payload_json"]:
                try:
                    parsed = json.loads(str(row["payload_json"]))
                    if isinstance(parsed, dict):
                        payload = parsed
                except json.JSONDecodeError:
                    payload = {}
            if clean_reason:
                payload["status_reason"] = clean_reason
            new_epoch = cur_epoch + 1
            conn.execute(
                "UPDATE work_orders SET status = ?, epoch = ?, payload_json = ?, updated_at = ?"
                " WHERE order_id = ?;",
                (
                    target,
                    new_epoch,
                    coerce_text(mask_secrets(json.dumps(payload, ensure_ascii=False))),
                    now_iso,
                    clean_id,
                ),
            )
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
    return {
        "ok": True,
        "order_id": clean_id,
        "status": target,
        "previous_status": current,
        "epoch": new_epoch,
        "fencing_epoch": new_epoch,
        "reason": clean_reason,
        "updated_at": now_iso,
    }


def list_expired_work_orders(
    now: Optional[datetime] = None,
    db_path: Optional[Path] = None,
) -> list[dict]:
    """Non-terminal, non-PAUSED orders whose bot holds an expired host lease.

    These are the rows a lease-expiry sweep may fence; ``PAUSED`` orders are
    lease-frozen and deliberately excluded alongside terminal statuses.
    """
    fsm = _work_order_fsm()
    if isinstance(now, datetime):
        now_dt = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        now_ts = now_dt.timestamp()
    else:
        now_ts = time.time()
    skipped = sorted({fsm.WorkOrderStatus.PAUSED} | fsm.TERMINAL_STATUSES)
    placeholders = ", ".join("?" for _ in skipped)
    conn = get_swarm_store_conn(db_path)
    rows = conn.execute(
        "SELECT w.order_id, w.bot_slug, w.epoch, w.status, w.payload_json,"
        " w.created_at, w.updated_at,"
        " l.lease_key, l.host_id, l.scope_path, l.fencing_token, l.expires_at"
        " FROM work_orders w"
        " JOIN host_leases l ON l.bot_slug = w.bot_slug"
        f" WHERE w.status NOT IN ({placeholders})"
        " AND l.expires_at <= ?"
        " ORDER BY w.order_id, l.lease_key;",
        (*skipped, now_ts),
    ).fetchall()
    return [_order_row_dict(r) for r in rows]


def _iso_timestamp_utc(value: Any) -> Optional[float]:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def list_stale_queued_orders(
    *,
    older_than_minutes: int = 60,
    include_all: bool = False,
    now: Optional[datetime] = None,
    db_path: Optional[Path] = None,
) -> list[dict]:
    """Return old QUEUED orders eligible for operator-invoked reconciliation."""
    try:
        minutes = max(0, int(older_than_minutes))
    except (TypeError, ValueError):
        minutes = 60
    if isinstance(now, datetime):
        now_dt = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        now_ts = now_dt.timestamp()
    else:
        now_ts = time.time()
    cutoff_ts = now_ts - float(minutes * 60)
    conn = get_swarm_store_conn(db_path)
    rows = conn.execute(
        "SELECT order_id, bot_slug, epoch, status, payload_json, created_at, updated_at"
        " FROM work_orders WHERE status = ?"
        " ORDER BY created_at ASC, order_id ASC;",
        ("QUEUED",),
    ).fetchall()
    stale: list[dict] = []
    for row in rows:
        item = _order_row_dict(row)
        if not include_all and item.get("origin") != "edge_loopback":
            continue
        created_ts = _iso_timestamp_utc(item.get("created_at"))
        if created_ts is None or created_ts > cutoff_ts:
            continue
        stale.append(item)
    return stale


_MAX_EVENT_KIND_CHARS = 64


def record_work_order_event(
    order_id: str,
    *,
    workspace_id: str = "",
    seq: int,
    kind: str,
    ts: Optional[str] = None,
    data: Optional[dict] = None,
    db_path: Optional[Path] = None,
) -> dict:
    """Append a deduplicated lifecycle event for a work order.

    ``(order_id, seq)`` is the dedup key: a replayed sequence number is an
    ``INSERT OR IGNORE`` no-op reported as ``duplicate=True``.
    """
    clean_order_id = sanitize_identifier(str(order_id or ""))
    if not clean_order_id:
        return {"ok": False, "error": "INVALID_ORDER_ID"}
    if isinstance(seq, bool):
        return {"ok": False, "error": "INVALID_SEQ"}
    try:
        seq_int = int(seq)
    except (TypeError, ValueError):
        return {"ok": False, "error": "INVALID_SEQ"}
    if seq_int < 0:
        return {"ok": False, "error": "INVALID_SEQ"}
    clean_kind = coerce_text(mask_secrets(str(kind or ""))).strip()[:_MAX_EVENT_KIND_CHARS]
    if not clean_kind:
        return {"ok": False, "error": "INVALID_KIND"}
    clean_ws = sanitize_identifier(str(workspace_id or ""))
    clean_ts = coerce_text(str(ts or "")).strip() or _utc_now_iso()
    data_json = _coerce_capabilities_json(data) if data is not None else "{}"
    parsed_data = _parse_capabilities(data_json)
    conn = get_swarm_store_conn(db_path)
    with _SWARM_LOCK, conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO work_order_events"
            " (order_id, workspace_id, seq, kind, ts, data_json)"
            " VALUES (?, ?, ?, ?, ?, ?);",
            (clean_order_id, clean_ws, seq_int, clean_kind, clean_ts, data_json),
        )
        inserted = cur.rowcount == 1
    return {
        "ok": True,
        "inserted": inserted,
        "duplicate": not inserted,
        "order_id": clean_order_id,
        "workspace_id": clean_ws,
        "seq": seq_int,
        "kind": clean_kind,
        "ts": clean_ts,
        "data": parsed_data,
    }


def list_work_order_events(
    order_id: str,
    *,
    limit: int = 200,
    db_path: Optional[Path] = None,
    newest_first: bool = False,
) -> list[dict]:
    """Return stored events for ``order_id`` ordered by ``seq`` ascending.

    ``newest_first`` selects the *newest* ``limit`` events instead of the
    oldest window; the output stays ascending either way.
    """
    clean_id = sanitize_identifier(str(order_id or ""))
    if not clean_id:
        return []
    lim = max(1, min(_coerce_int(limit, 200), 1000))
    conn = get_swarm_store_conn(db_path)
    if newest_first:
        # Two literal statements, never interpolated, keeps taint tooling calm.
        rows = conn.execute(
            "SELECT order_id, workspace_id, seq, kind, ts, data_json"
            " FROM work_order_events WHERE order_id = ?"
            " ORDER BY seq DESC LIMIT ?;",
            (clean_id, lim),
        ).fetchall()
        rows.reverse()
    else:
        rows = conn.execute(
            "SELECT order_id, workspace_id, seq, kind, ts, data_json"
            " FROM work_order_events WHERE order_id = ?"
            " ORDER BY seq ASC LIMIT ?;",
            (clean_id, lim),
        ).fetchall()
    out: list[dict] = []
    for row in rows:
        item = dict(row)
        item["data"] = _parse_capabilities(item.get("data_json"))
        out.append(item)
    return out


# ============================================================================
# Bot personal backlog (TTL-bounded, owner-scoped voice/PWA drafts)
# ============================================================================

_VALID_BACKLOG_STATUSES: Dict[str, str] = {
    "pending": "pending",
    "deferred": "deferred",
    "dispatched": "dispatched",
    "dismissed": "dismissed",
}
_BACKLOG_UPDATE_COLUMNS: Dict[str, str] = {
    "workspace_id": "workspace_id",
    "repo_hint": "repo_hint",
    "transcript_masked": "transcript_masked",
    "parsed_work_order_json": "parsed_work_order_json",
    "status": "status",
    "expires_at": "expires_at",
}
_MAX_BACKLOG_REPO_HINT_CHARS = 512
_MAX_BACKLOG_TRANSCRIPT_CHARS = 8000
_MAX_BACKLOG_PAYLOAD_CHARS = 8192
_BACKLOG_DEFAULT_TTL_S = 7 * 24 * 3600


def _normalize_backlog_ts(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _backlog_masked_text(value: Any, max_chars: int) -> str:
    return coerce_text(mask_secrets(str(value or ""))).strip()[:max_chars]


_BACKLOG_CREDENTIAL_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "auth",
        "authorization",
        "client_secret",
        "key",
        "password",
        "secret",
        "token",
        "access_token",
    }
)


def _backlog_mask_json_value(value: Any) -> Any:
    if isinstance(value, str):
        return mask_secrets(value)
    if isinstance(value, Mapping):
        out: Dict[str, Any] = {}
        for key, child in value.items():
            key_text = mask_secrets(str(key))
            if key_text.strip().lower() in _BACKLOG_CREDENTIAL_KEYS:
                continue
            out[key_text] = _backlog_mask_json_value(child)
        return out
    if isinstance(value, list):
        return [_backlog_mask_json_value(v) for v in value]
    if isinstance(value, tuple):
        return [_backlog_mask_json_value(v) for v in value]
    return value


def _backlog_payload_json(value: Any) -> Optional[str]:
    if value is None or value == "":
        return "{}"
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return None
    if not isinstance(value, Mapping):
        return None
    try:
        dumped = json.dumps(_backlog_mask_json_value(dict(value)), ensure_ascii=False)
    except (TypeError, ValueError):
        return None
    masked = coerce_text(mask_secrets(dumped))
    if len(masked) > _MAX_BACKLOG_PAYLOAD_CHARS:
        return None
    try:
        json.loads(masked)
    except (TypeError, ValueError):
        return None
    return masked


def _backlog_row_dict(row: sqlite3.Row) -> dict:
    item = dict(row)
    try:
        parsed = json.loads(str(item.get("parsed_work_order_json") or "{}"))
    except (TypeError, ValueError):
        parsed = {}
    item["parsed_work_order"] = parsed if isinstance(parsed, dict) else {}
    return item


def create_backlog_item(item_dict: dict, db_path: Optional[Path] = None) -> dict:
    """Persist a TTL-bounded personal backlog item; refuses duplicate ``item_id``."""
    d = item_dict if isinstance(item_dict, Mapping) else {}
    raw_id = str(d.get("item_id") or "").strip() or f"bl-{uuid.uuid4().hex}"
    clean_id = sanitize_identifier(raw_id)
    if not clean_id or clean_id != raw_id:
        return {"ok": False, "error": "INVALID_ITEM_ID"}
    clean_origin = sanitize_origin_claim(str(d.get("host_origin") or ""))
    if not clean_origin:
        return {"ok": False, "error": "INVALID_HOST_ORIGIN"}
    status_key = str(d.get("status") or "pending").strip().lower()
    clean_status = _VALID_BACKLOG_STATUSES.get(status_key)
    if clean_status is None:
        return {"ok": False, "error": "INVALID_STATUS"}
    payload_json = _backlog_payload_json(
        d.get("parsed_work_order_json", d.get("parsed_work_order"))
    )
    if payload_json is None:
        return {"ok": False, "error": "INVALID_PAYLOAD"}
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    raw_expires = d.get("expires_at")
    if raw_expires is not None and str(raw_expires).strip():
        expires_iso = _normalize_backlog_ts(raw_expires)
        if not expires_iso:
            return {"ok": False, "error": "INVALID_EXPIRES_AT"}
    else:
        expires_iso = datetime.fromtimestamp(
            now_dt.timestamp() + _BACKLOG_DEFAULT_TTL_S, tz=timezone.utc
        ).isoformat()
    row_values = {
        "item_id": clean_id,
        "host_origin": clean_origin,
        "workspace_id": sanitize_identifier(str(d.get("workspace_id") or "")),
        "repo_hint": _backlog_masked_text(d.get("repo_hint"), _MAX_BACKLOG_REPO_HINT_CHARS),
        "transcript_masked": _backlog_masked_text(
            d.get("transcript_masked", d.get("transcript")), _MAX_BACKLOG_TRANSCRIPT_CHARS
        ),
        "parsed_work_order_json": payload_json,
        "status": clean_status,
        "created_at": now_iso,
        "expires_at": expires_iso,
    }
    conn = get_swarm_store_conn(db_path)
    with _SWARM_LOCK, conn:
        exists = conn.execute(
            "SELECT 1 FROM bot_personal_backlog WHERE item_id = ?;", (clean_id,)
        ).fetchone()
        if exists is not None:
            return {"ok": False, "error": "ITEM_EXISTS", "item_id": clean_id}
        conn.execute(
            "INSERT INTO bot_personal_backlog"
            " (item_id, host_origin, workspace_id, repo_hint, transcript_masked,"
            "  parsed_work_order_json, status, created_at, expires_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);",
            (
                clean_id,
                clean_origin,
                row_values["workspace_id"],
                row_values["repo_hint"],
                row_values["transcript_masked"],
                payload_json,
                clean_status,
                now_iso,
                expires_iso,
            ),
        )
    return {"ok": True, **row_values, "parsed_work_order": json.loads(payload_json)}


def list_backlog_items(
    *,
    host_origin: str = "",
    workspace_id: str = "",
    status: str = "",
    limit: int = 100,
    db_path: Optional[Path] = None,
) -> list[dict]:
    """List non-expired backlog items, optionally filtered by owner/workspace/status."""
    sweep_expired_backlog_items(db_path=db_path)
    sql = (
        "SELECT item_id, host_origin, workspace_id, repo_hint, transcript_masked,"
        " parsed_work_order_json, status, created_at, expires_at"
        " FROM bot_personal_backlog"
    )
    clauses: List[str] = []
    params: List[Any] = []
    if host_origin and str(host_origin).strip():
        clauses.append("host_origin = ?")
        params.append(sanitize_origin_claim(str(host_origin)))
    if workspace_id and str(workspace_id).strip():
        clauses.append("workspace_id = ?")
        params.append(sanitize_identifier(str(workspace_id)))
    if status and str(status).strip():
        clean_status = _VALID_BACKLOG_STATUSES.get(str(status).strip().lower())
        if clean_status is None:
            return []
        clauses.append("status = ?")
        params.append(clean_status)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY created_at DESC, item_id ASC LIMIT ?;"
    params.append(max(1, min(_coerce_int(limit, 100), 500)))
    conn = get_swarm_store_conn(db_path)
    return [_backlog_row_dict(r) for r in conn.execute(sql, params).fetchall()]


def get_backlog_item(item_id: str, db_path: Optional[Path] = None) -> Optional[dict]:
    """Return one backlog row with parsed work-order JSON, or None."""
    clean_id = sanitize_identifier(str(item_id or ""))
    if not clean_id:
        return None
    conn = get_swarm_store_conn(db_path)
    row = conn.execute(
        "SELECT item_id, host_origin, workspace_id, repo_hint, transcript_masked,"
        " parsed_work_order_json, status, created_at, expires_at"
        " FROM bot_personal_backlog WHERE item_id = ?;",
        (clean_id,),
    ).fetchone()
    return _backlog_row_dict(row) if row is not None else None


def update_backlog_item(
    item_id: str,
    updates: dict,
    db_path: Optional[Path] = None,
) -> dict:
    """Patch mutable backlog fields using a static column allowlist."""
    clean_id = sanitize_identifier(str(item_id or ""))
    if not clean_id:
        return {"ok": False, "error": "INVALID_ITEM_ID"}
    if not isinstance(updates, Mapping):
        return {"ok": False, "error": "INVALID_PAYLOAD"}
    values: Dict[str, Any] = {}
    for key, column in _BACKLOG_UPDATE_COLUMNS.items():
        if key not in updates:
            continue
        raw = updates[key]
        if column == "status":
            clean_status = _VALID_BACKLOG_STATUSES.get(str(raw or "").strip().lower())
            if clean_status is None:
                return {"ok": False, "error": "INVALID_STATUS"}
            values[column] = clean_status
        elif column == "workspace_id":
            values[column] = sanitize_identifier(str(raw or ""))
        elif column == "repo_hint":
            values[column] = _backlog_masked_text(raw, _MAX_BACKLOG_REPO_HINT_CHARS)
        elif column == "transcript_masked":
            values[column] = _backlog_masked_text(raw, _MAX_BACKLOG_TRANSCRIPT_CHARS)
        elif column == "parsed_work_order_json":
            payload_json = _backlog_payload_json(raw)
            if payload_json is None:
                return {"ok": False, "error": "INVALID_PAYLOAD"}
            values[column] = payload_json
        elif column == "expires_at":
            expires_iso = _normalize_backlog_ts(raw)
            if not expires_iso:
                return {"ok": False, "error": "INVALID_EXPIRES_AT"}
            values[column] = expires_iso
    if "parsed_work_order" in updates and "parsed_work_order_json" not in updates:
        payload_json = _backlog_payload_json(updates.get("parsed_work_order"))
        if payload_json is None:
            return {"ok": False, "error": "INVALID_PAYLOAD"}
        values["parsed_work_order_json"] = payload_json
    if not values:
        return {"ok": False, "error": "NO_FIELDS"}
    assignments = ", ".join(f"{_BACKLOG_UPDATE_COLUMNS[k]} = ?" for k in values)
    conn = get_swarm_store_conn(db_path)
    with _SWARM_LOCK, conn:
        cur = conn.execute(
            f"UPDATE bot_personal_backlog SET {assignments} WHERE item_id = ?;",
            (*values.values(), clean_id),
        )
        if cur.rowcount <= 0:
            return {"ok": False, "error": "ITEM_NOT_FOUND", "item_id": clean_id}
    row = get_backlog_item(clean_id, db_path=db_path)
    return {"ok": True, **(row or {"item_id": clean_id})}


def delete_backlog_item(item_id: str, db_path: Optional[Path] = None) -> dict:
    """Delete a backlog item; reports ITEM_NOT_FOUND instead of raising."""
    clean_id = sanitize_identifier(str(item_id or ""))
    if not clean_id:
        return {"ok": False, "error": "INVALID_ITEM_ID"}
    conn = get_swarm_store_conn(db_path)
    with _SWARM_LOCK, conn:
        cur = conn.execute("DELETE FROM bot_personal_backlog WHERE item_id = ?;", (clean_id,))
        if cur.rowcount <= 0:
            return {"ok": False, "error": "ITEM_NOT_FOUND", "item_id": clean_id}
    return {"ok": True, "deleted": True, "item_id": clean_id}


def sweep_expired_backlog_items(
    now: Optional[datetime] = None,
    db_path: Optional[Path] = None,
) -> int:
    """Delete rows whose normalized ``expires_at`` instant has passed; returns count."""
    if isinstance(now, datetime):
        now_dt = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        now_iso = now_dt.astimezone(timezone.utc).isoformat()
    else:
        now_iso = datetime.now(timezone.utc).isoformat()
    conn = get_swarm_store_conn(db_path)
    with _SWARM_LOCK, conn:
        cur = conn.execute("DELETE FROM bot_personal_backlog WHERE expires_at <= ?;", (now_iso,))
    return max(0, int(cur.rowcount or 0))


# ============================================================================
# Fan-out payloads
# ============================================================================


def list_active_brief_payloads(db_path: Optional[Path] = None) -> list[dict]:
    """Join ``bots_registry`` + ``bot_briefs`` for every ``active`` bot."""
    conn = get_swarm_store_conn(db_path)
    rows = conn.execute(
        "SELECT r.slug AS slug, r.namespace AS namespace, r.role_desc AS role_desc,"
        " b.etag AS etag, b.fencing_epoch AS fencing_epoch, b.content AS content,"
        " b.updated_at AS updated_at"
        " FROM bots_registry r"
        " JOIN bot_briefs b ON b.slug = r.slug"
        " WHERE r.status = 'active'"
        " ORDER BY r.slug;",
    ).fetchall()
    return [dict(r) for r in rows]


# ============================================================================
# Agent-to-agent channels (isolated data-only bus)
# ============================================================================
#
# Channel rows and messages are pure data: no code path in this module parses a
# message body into ``work_orders``/``host_leases`` mutations or Edge control
# frames. The only tables touched below are ``channels``/``channel_messages``.


_VALID_CHANNEL_ACL_MODES: Dict[str, str] = {
    "participants": "participants",
    "open": "open",
}
_VALID_CHANNEL_STATUSES: Dict[str, str] = {
    "open": "open",
    "closed": "closed",
}
_MAX_CHANNEL_NAME_CHARS = 128
_MAX_CHANNEL_TOPIC_CHARS = 512
_MAX_CHANNEL_MESSAGE_CHARS = 8000
_MAX_CHANNEL_METADATA_CHARS = 4000
_MAX_CHANNEL_PARTICIPANTS = 256
_CHANNEL_LIST_PAGE_SIZE = 500
# Hard stop on rows scanned per list_channels call; logged when hit.
_CHANNEL_LIST_SCAN_CAP = 50_000
_UNTRUSTED_CHANNEL_TAG = "untrusted_channel_message"


def _parse_participants(raw: Any) -> List[str]:
    try:
        parsed = json.loads(str(raw or "[]"))
    except (ValueError, TypeError):
        return []
    if not isinstance(parsed, list):
        return []
    return [str(s) for s in parsed if sanitize_identifier(str(s or ""))]


def _topic_tokens(text: str) -> list[str]:
    """Lowercased alphanumeric tokens for cheap topic overlap matching."""
    return [t for t in re.findall(r"[a-z0-9]+", str(text or "").lower()) if len(t) >= 3]


def _channel_row_dict(row: sqlite3.Row) -> dict:
    item = dict(row)
    item["participants"] = _parse_participants(item.get("participants_json"))
    return item


def _message_row_dict(row: sqlite3.Row) -> dict:
    item = dict(row)
    item["untrusted"] = bool(int(item.get("untrusted") or 0))
    item["seq"] = int(item.get("seq") or 0)
    try:
        parsed = json.loads(str(item.get("metadata_json") or "{}"))
        item["metadata"] = parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        item["metadata"] = {}
    return item


def create_channel(
    channel_id: str,
    name: str,
    *,
    topic: str = "",
    participants: Optional[List[str]] = None,
    acl_mode: str = "participants",
    created_by: str = "",
    db_path: Optional[Path] = None,
) -> dict:
    """Create a data-only coordination channel; refuses duplicate ``channel_id``."""
    clean_id = sanitize_identifier(str(channel_id or ""))
    if not clean_id:
        return {"ok": False, "error": "INVALID_CHANNEL_ID"}
    clean_name = coerce_text(mask_secrets(str(name or ""))).strip()[:_MAX_CHANNEL_NAME_CHARS]
    if not clean_name:
        return {"ok": False, "error": "INVALID_NAME"}
    clean_acl = _VALID_CHANNEL_ACL_MODES.get(
        coerce_text(str(acl_mode or "participants")).strip().lower() or "participants"
    )
    if clean_acl is None:
        return {"ok": False, "error": "INVALID_ACL_MODE"}
    clean_topic = coerce_text(mask_secrets(str(topic or ""))).strip()[:_MAX_CHANNEL_TOPIC_CHARS]
    clean_creator = sanitize_origin_claim(str(created_by or ""))
    clean_participants: List[str] = []
    for entry in participants or ():
        slug = sanitize_identifier(str(entry or ""))
        if slug and slug not in clean_participants:
            clean_participants.append(slug)
        if len(clean_participants) >= _MAX_CHANNEL_PARTICIPANTS:
            break
    participants_json = json.dumps(clean_participants, ensure_ascii=False)
    now_iso = _utc_now_iso()
    conn = get_swarm_store_conn(db_path)
    with _SWARM_LOCK, conn:
        exists = conn.execute(
            "SELECT 1 FROM channels WHERE channel_id = ?;", (clean_id,)
        ).fetchone()
        if exists is not None:
            return {"ok": False, "error": "CHANNEL_EXISTS", "channel_id": clean_id}
        conn.execute(
            "INSERT INTO channels"
            " (channel_id, name, topic, participants_json, acl_mode,"
            "  created_by, created_at, updated_at, status)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);",
            (
                clean_id,
                clean_name,
                clean_topic,
                participants_json,
                clean_acl,
                clean_creator,
                now_iso,
                now_iso,
                "open",
            ),
        )
    return {
        "ok": True,
        "channel_id": clean_id,
        "name": clean_name,
        "topic": clean_topic,
        "participants": clean_participants,
        "acl_mode": clean_acl,
        "created_by": clean_creator,
        "created_at": now_iso,
        "updated_at": now_iso,
        "status": "open",
    }


def get_channel(channel_id: str, db_path: Optional[Path] = None) -> Optional[dict]:
    """Return the channel row (with parsed ``participants``) or None."""
    clean_id = sanitize_identifier(str(channel_id or ""))
    if not clean_id:
        return None
    conn = get_swarm_store_conn(db_path)
    row = conn.execute(
        "SELECT channel_id, name, topic, participants_json, acl_mode,"
        " created_by, created_at, updated_at, status, summary, conclusion,"
        " memory_id, closed_at FROM channels WHERE channel_id = ?;",
        (clean_id,),
    ).fetchone()
    return _channel_row_dict(row) if row is not None else None


def list_channels(
    *,
    participant: Optional[str] = None,
    status: Optional[str] = None,
    topic: Optional[str] = None,
    limit: int = 100,
    db_path: Optional[Path] = None,
) -> list[dict]:
    """List channels, optionally filtered to those containing ``participant``
    or carrying a lifecycle ``status`` (open/closed; unknown -> empty)."""
    lim = max(1, min(_coerce_int(limit, 100), 500))
    clean_status: Optional[str] = None
    if status is not None and str(status).strip():
        clean_status = _VALID_CHANNEL_STATUSES.get(str(status).strip().lower())
        if clean_status is None:
            return []
    clean_p = ""
    if participant is not None and str(participant).strip():
        clean_p = sanitize_identifier(str(participant).strip())
        if not clean_p:
            return []
    query_tokens: set[str] = set()
    if topic is not None and str(topic).strip():
        query_tokens = set(_topic_tokens(str(topic)))
        if not query_tokens:
            return []
    where = " WHERE status = ?" if clean_status is not None else ""
    base_params: tuple = (clean_status,) if clean_status is not None else ()
    conn = get_swarm_store_conn(db_path)
    out: list[dict] = []
    scanned = 0
    cursor_created = ""
    cursor_id = ""
    first_page = True
    while len(out) < lim:
        keyset = ""
        params: tuple = base_params
        if first_page:
            first_page = False
        else:
            # COALESCE keeps the keyset domain identical to the ORDER BY domain;
            # a raw NULL created_at would never satisfy the cursor predicate.
            keyset = (" AND" if where else " WHERE") + (
                " (COALESCE(created_at, '') > ?"
                " OR (COALESCE(created_at, '') = ? AND channel_id > ?))"
            )
            params = (*base_params, cursor_created, cursor_created, cursor_id)
        rows = conn.execute(
            "SELECT channel_id, name, topic, participants_json, acl_mode,"
            " created_by, created_at, updated_at, status, summary, conclusion,"
            " memory_id, closed_at FROM channels"
            f"{where}{keyset}"
            " ORDER BY COALESCE(created_at, '') ASC, channel_id ASC LIMIT ?;",
            (*params, _CHANNEL_LIST_PAGE_SIZE),
        ).fetchall()
        if not rows:
            break
        scanned += len(rows)
        for row in rows:
            item = _channel_row_dict(row)
            if clean_p and clean_p not in item["participants"]:
                continue
            if query_tokens and not (
                query_tokens
                & set(
                    _topic_tokens(str(item.get("name") or "") + " " + str(item.get("topic") or ""))
                )
            ):
                continue
            out.append(item)
            if len(out) >= lim:
                break
        last = rows[-1]
        cursor_created = str(last["created_at"] or "")
        cursor_id = str(last["channel_id"] or "")
        if len(rows) < _CHANNEL_LIST_PAGE_SIZE:
            break
        if scanned >= _CHANNEL_LIST_SCAN_CAP:
            _LOG.warning(
                "list_channels scan ceiling hit after %d rows (limit=%d, matches=%d)",
                scanned,
                lim,
                len(out),
            )
            break
    return out[:lim]


def get_channels_brief_summary(
    *,
    recent_limit: int = 5,
    db_path: Optional[Path] = None,
) -> dict:
    """Return exact total/open channel counts and newest-updated named rooms."""
    lim = max(0, min(_coerce_int(recent_limit, 5), 50))
    conn = get_swarm_store_conn(db_path)
    counts_row = conn.execute(
        "SELECT COUNT(*) AS total,"
        " COALESCE(SUM(CASE WHEN COALESCE(status, 'open') = 'open' THEN 1 ELSE 0 END), 0) AS open_cnt"
        " FROM channels;"
    ).fetchone()
    total = int(counts_row["total"] or 0) if counts_row is not None else 0
    open_cnt = int(counts_row["open_cnt"] or 0) if counts_row is not None else 0
    recent: list[dict] = []
    if lim > 0:
        rows = conn.execute(
            "SELECT channel_id, name, topic, status, memory_id FROM channels"
            " WHERE TRIM(COALESCE(topic, '')) != '' OR TRIM(COALESCE(name, '')) != ''"
            " ORDER BY COALESCE(updated_at, created_at) DESC, channel_id DESC LIMIT ?;",
            (lim,),
        ).fetchall()
        for r in rows:
            item: dict = {
                "channel_id": str(r["channel_id"] or "")[:64],
                "name": str(r["name"] or "")[:80],
                "topic": str(r["topic"] or "")[:160],
            }
            if r["status"] is not None:
                item["status"] = str(r["status"] or "")[:32]
            if r["memory_id"] is not None:
                item["memory_id"] = str(r["memory_id"] or "")[:64]
            recent.append(item)
    return {"total": total, "open": open_cnt, "recent": recent}


def post_channel_message(
    channel_id: str,
    sender_slug: str,
    content: str,
    *,
    sender_origin: str = "",
    untrusted: bool = True,
    metadata: Optional[dict] = None,
    bypass_acl: bool = False,
    db_path: Optional[Path] = None,
) -> dict:
    """Append a message to a channel under the participant ACL.

    ``untrusted=True`` (default for external/cross-agent payloads) stores the
    body inside a canonical ``<untrusted_channel_message>`` boundary tag; every
    stored body is secret-masked. ``acl_mode='participants'`` channels reject
    senders outside the participants list (``ACL_DENIED``); an empty list or
    ``acl_mode='open'`` admits any valid sender. ``bypass_acl=True`` skips only
    the participant ACL check and must be reserved for verified operator sessions.
    """
    clean_chan = sanitize_identifier(str(channel_id or ""))
    if not clean_chan:
        return {"ok": False, "error": "INVALID_CHANNEL_ID"}
    clean_sender = sanitize_identifier(str(sender_slug or ""))
    if not clean_sender:
        return {"ok": False, "error": "INVALID_SENDER"}
    raw_content = str(content or "")
    if not raw_content.strip():
        return {"ok": False, "error": "EMPTY_CONTENT"}
    if len(raw_content) > _MAX_CHANNEL_MESSAGE_CHARS:
        return {"ok": False, "error": "MESSAGE_TOO_LARGE"}
    clean_origin = sanitize_origin_claim(str(sender_origin or ""))
    metadata_json = "{}"
    if metadata is not None:
        if not isinstance(metadata, Mapping):
            return {"ok": False, "error": "INVALID_METADATA"}
        try:
            dumped = json.dumps(dict(metadata), ensure_ascii=False)
        except (TypeError, ValueError):
            return {"ok": False, "error": "INVALID_METADATA"}
        if len(dumped) > _MAX_CHANNEL_METADATA_CHARS:
            return {"ok": False, "error": "INVALID_METADATA"}
        metadata_json = coerce_text(mask_secrets(dumped))
    if untrusted:
        stored_content = wrap_untrusted_content(
            raw_content,
            tag=_UNTRUSTED_CHANNEL_TAG,
            sender=clean_sender,
            channel=clean_chan,
            origin=clean_origin,
        )
    else:
        stored_content = coerce_text(mask_secrets(raw_content))
    message_id = "cm_" + uuid.uuid4().hex
    now_iso = _utc_now_iso()
    conn = get_swarm_store_conn(db_path)
    with _SWARM_LOCK:
        if conn.in_transaction:
            conn.rollback()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            chan = conn.execute(
                "SELECT channel_id, participants_json, acl_mode"
                " FROM channels WHERE channel_id = ?;",
                (clean_chan,),
            ).fetchone()
            if chan is None:
                conn.rollback()
                return {"ok": False, "error": "CHANNEL_NOT_FOUND", "channel_id": clean_chan}
            if not bypass_acl and str(chan["acl_mode"] or "participants") == "participants":
                plist = _parse_participants(chan["participants_json"])
                if plist and clean_sender not in plist:
                    conn.rollback()
                    return {"ok": False, "error": "ACL_DENIED", "channel_id": clean_chan}
            conn.execute(
                "INSERT INTO channel_messages"
                " (message_id, channel_id, sender_slug, sender_origin, content,"
                "  untrusted, metadata_json, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?);",
                (
                    message_id,
                    clean_chan,
                    clean_sender,
                    clean_origin,
                    stored_content,
                    int(bool(untrusted)),
                    metadata_json,
                    now_iso,
                ),
            )
            conn.execute(
                "UPDATE channels SET updated_at = ? WHERE channel_id = ?;",
                (now_iso, clean_chan),
            )
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
    return {
        "ok": True,
        "message_id": message_id,
        "channel_id": clean_chan,
        "sender_slug": clean_sender,
        "sender_origin": clean_origin,
        "content": stored_content,
        "untrusted": bool(untrusted),
        "metadata": json.loads(metadata_json),
        "created_at": now_iso,
    }


def list_channel_messages(
    channel_id: str,
    *,
    limit: int = 50,
    before: Optional[str] = None,
    after: Optional[str] = None,
    after_seq: Optional[int] = None,
    db_path: Optional[Path] = None,
) -> list[dict]:
    """Return up to ``limit`` channel messages in chronological order.

    Default page is the most recent ``limit`` messages; ``before``/``after``
    are ``created_at`` cursors for paging older/newer ranges. ``after_seq``
    is a monotonic ``rowid`` cursor — unlike ``after`` it can never skip
    messages that share the same ``created_at`` timestamp.
    """
    clean_chan = sanitize_identifier(str(channel_id or ""))
    if not clean_chan:
        return []
    lim = max(1, min(_coerce_int(limit, 50), 500))
    before_ts = coerce_text(str(before or "")).strip() if before is not None else ""
    after_ts = coerce_text(str(after or "")).strip() if after is not None else ""
    if isinstance(after_seq, bool):
        after_seq = None
    seq_cursor: Optional[int] = None
    if after_seq is not None:
        seq_cursor = max(0, _coerce_int(after_seq, 0))
    sql = (
        "SELECT rowid AS seq, message_id, channel_id, sender_slug, sender_origin,"
        " content, untrusted, metadata_json, created_at"
        " FROM channel_messages WHERE channel_id = ?"
    )
    params: List[Any] = [clean_chan]
    if before_ts:
        sql += " AND created_at < ?"
        params.append(before_ts)
    if after_ts:
        sql += " AND created_at > ?"
        params.append(after_ts)
    if seq_cursor is not None:
        sql += " AND rowid > ?"
        params.append(seq_cursor)
    if seq_cursor is not None:
        sql += " ORDER BY rowid ASC LIMIT ?;"
        fetch_newest_first = False
    elif after_ts:
        sql += " ORDER BY created_at ASC, rowid ASC LIMIT ?;"
        fetch_newest_first = False
    else:
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?;"
        fetch_newest_first = True
    params.append(lim)
    conn = get_swarm_store_conn(db_path)
    rows = [_message_row_dict(r) for r in conn.execute(sql, params).fetchall()]
    if fetch_newest_first:
        rows.reverse()
    return rows


def list_channels_for_synthesis(
    *,
    min_messages: int = 5,
    idle_hours: float = 24.0,
    limit: int = 20,
    db_path: Optional[Path] = None,
) -> list[dict]:
    """Open channels with no vault conclusion yet, enough messages, and no
    recent activity — the nightly synthesis candidate set.

    Each returned dict carries an extra ``message_count`` aggregate.
    """
    lim = max(1, min(_coerce_int(limit, 20), 100))
    min_msgs = max(1, _coerce_int(min_messages, 5))
    try:
        idle_s = max(0.0, float(idle_hours)) * 3600.0
    except (TypeError, ValueError):
        idle_s = 24.0 * 3600.0
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=idle_s)).isoformat()
    conn = get_swarm_store_conn(db_path)
    rows = conn.execute(
        "SELECT c.channel_id, c.name, c.topic, c.participants_json, c.acl_mode,"
        " c.created_by, c.created_at, c.updated_at, c.status, c.summary,"
        " c.conclusion, c.memory_id, c.closed_at,"
        " COUNT(m.message_id) AS message_count"
        " FROM channels c"
        " LEFT JOIN channel_messages m ON m.channel_id = c.channel_id"
        " WHERE c.status = 'open'"
        "   AND (c.memory_id IS NULL OR c.memory_id = '')"
        "   AND c.updated_at < ?"
        " GROUP BY c.channel_id"
        " HAVING COUNT(m.message_id) >= ?"
        " ORDER BY c.updated_at ASC, c.channel_id ASC"
        " LIMIT ?;",
        (cutoff, min_msgs, lim),
    ).fetchall()
    out = [_channel_row_dict(r) for r in rows]
    for item in out:
        try:
            item["message_count"] = int(item.get("message_count") or 0)
        except (TypeError, ValueError):
            item["message_count"] = 0
    return out


def mark_channel_synthesized(
    channel_id: str,
    *,
    memory_id: str,
    summary: str = "",
    conclusion: str = "",
    db_path: Optional[Path] = None,
) -> dict:
    """Close a channel after its vault conclusion was persisted.

    Only call this after ``save_memory`` succeeded — ``memory_id`` must point
    at a real vault entry. ``summary``/``conclusion`` are stored masked and
    capped at the channel-message size limit.
    """
    clean_chan = sanitize_identifier(str(channel_id or ""))
    if not clean_chan:
        return {"ok": False, "error": "INVALID_CHANNEL_ID"}
    clean_mem = coerce_text(str(memory_id or "")).strip()
    if not clean_mem:
        return {"ok": False, "error": "INVALID_MEMORY_ID"}
    clean_summary = coerce_text(mask_secrets(str(summary or ""))).strip()[
        :_MAX_CHANNEL_MESSAGE_CHARS
    ]
    clean_conclusion = coerce_text(mask_secrets(str(conclusion or ""))).strip()[
        :_MAX_CHANNEL_MESSAGE_CHARS
    ]
    now_iso = _utc_now_iso()
    conn = get_swarm_store_conn(db_path)
    with _SWARM_LOCK, conn:
        cur = conn.execute(
            "UPDATE channels SET status = 'closed', memory_id = ?, summary = ?,"
            " conclusion = ?, closed_at = ?, updated_at = ?"
            " WHERE channel_id = ?;",
            (clean_mem, clean_summary, clean_conclusion, now_iso, now_iso, clean_chan),
        )
        if cur.rowcount == 0:
            return {"ok": False, "error": "CHANNEL_NOT_FOUND", "channel_id": clean_chan}
    return {
        "ok": True,
        "channel_id": clean_chan,
        "memory_id": clean_mem,
        "status": "closed",
        "closed_at": now_iso,
    }


# ============================================================================
# Workspace freezes (unverified rollback => durable, cross-task mutation block)
# ============================================================================

_MAX_FREEZE_REASON_CHARS = 500
_MAX_FREEZE_FILES = 200


def _freeze_row_dict(row: sqlite3.Row) -> dict:
    try:
        raw_files = json.loads(str(row["unconfirmed_json"] or "[]"))
    except (TypeError, ValueError):
        raw_files = []
    try:
        raw_manifest = json.loads(str(row["pre_mutation_manifest_json"] or "{}"))
    except (TypeError, ValueError):
        raw_manifest = {}
    files = [str(p) for p in raw_files if p] if isinstance(raw_files, list) else []
    manifest = raw_manifest if isinstance(raw_manifest, dict) else {}
    return {
        "freeze_id": str(row["freeze_id"]),
        "workspace_key": str(row["workspace_key"]),
        "workspace_ref": str(row["workspace_ref"] or ""),
        "task_id": str(row["task_id"] or ""),
        "reason": str(row["reason"] or ""),
        "unconfirmed_files": files,
        "exec_dirty": bool(row["exec_dirty"]),
        "pre_mutation_manifest": manifest,
        "origin": str(row["origin"] or ""),
        "probe_failures": int(row["probe_failures"] or 0),
        "escalated_hitl_only": bool(row["escalated_hitl_only"]),
        "created_at": str(row["created_at"] or ""),
    }


def _freeze_select_sql() -> str:
    return (
        "SELECT freeze_id, workspace_key, workspace_ref, task_id, reason, unconfirmed_json,"
        " exec_dirty, pre_mutation_manifest_json, origin, probe_failures,"
        " escalated_hitl_only, created_at FROM workspace_freezes"
    )


def _clean_manifest(manifest: Optional[dict]) -> dict:
    if not isinstance(manifest, dict):
        return {}
    cleaned = {}
    for raw_path, raw_entry in manifest.items():
        rel = coerce_text(mask_secrets(str(raw_path or ""))).strip()
        if not rel or len(cleaned) >= _MAX_FREEZE_FILES:
            continue
        entry = raw_entry if isinstance(raw_entry, dict) else {}
        sha256 = str(entry.get("sha256") or "").strip().lower()
        if sha256 and (len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256)):
            sha256 = ""
        cleaned[rel] = {
            "existed": bool(entry.get("existed")),
            "sha256": sha256 or None,
        }
    return cleaned


def freeze_workspace(
    workspace_key: str,
    task_id: str,
    *,
    reason: str = "",
    workspace_ref: str = "",
    unconfirmed: Optional[List[str]] = None,
    exec_dirty: bool = False,
    pre_mutation_manifest: Optional[dict] = None,
    origin: str = "",
    db_path: Optional[Path] = None,
) -> dict:
    """Durably freeze ``workspace_key`` until an operator unfreezes it.

    Idempotent per key: when the workspace is already frozen the existing
    record is returned unchanged, so the first incident keeps the
    ``freeze_id`` the operator was alerted with.
    """
    key = str(workspace_key or "").strip()
    if not key:
        raise ValueError("workspace_key is required")
    existing = get_workspace_freeze(key, db_path=db_path)
    if existing is not None:
        return {**existing, "created": False}
    files = [
        coerce_text(mask_secrets(str(path)))
        for path in (unconfirmed or [])
        if str(path or "").strip()
    ][:_MAX_FREEZE_FILES]
    record = {
        "freeze_id": uuid.uuid4().hex[:12],
        "workspace_key": key,
        "workspace_ref": coerce_text(mask_secrets(str(workspace_ref or ""))).strip(),
        "task_id": coerce_text(mask_secrets(str(task_id or ""))).strip(),
        "reason": coerce_text(mask_secrets(str(reason or ""))).strip()[:_MAX_FREEZE_REASON_CHARS],
        "unconfirmed_files": files,
        "exec_dirty": bool(exec_dirty),
        "pre_mutation_manifest": _clean_manifest(pre_mutation_manifest),
        "origin": coerce_text(mask_secrets(str(origin or ""))).strip()[:128],
        "created_at": _utc_now_iso(),
    }
    conn = get_swarm_store_conn(db_path)
    with _SWARM_LOCK, conn:
        cur = conn.execute(
            "INSERT INTO workspace_freezes"
            " (freeze_id, workspace_key, workspace_ref, task_id, reason, unconfirmed_json,"
            " exec_dirty, pre_mutation_manifest_json, origin, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(workspace_key) DO NOTHING;",
            (
                record["freeze_id"],
                key,
                record["workspace_ref"],
                record["task_id"],
                record["reason"],
                json.dumps(files),
                int(record["exec_dirty"]),
                json.dumps(record["pre_mutation_manifest"]),
                record["origin"],
                record["created_at"],
            ),
        )
        created = bool(cur.rowcount and cur.rowcount > 0)
    persisted = get_workspace_freeze(key, db_path=db_path) or record
    return {**persisted, "created": created}


def get_workspace_freeze(workspace_key: str, db_path: Optional[Path] = None) -> Optional[dict]:
    """Return the freeze record for exactly ``workspace_key``, or None."""
    key = str(workspace_key or "").strip()
    if not key:
        return None
    conn = get_swarm_store_conn(db_path)
    row = conn.execute(
        f"{_freeze_select_sql()} WHERE workspace_key = ?;",
        (key,),
    ).fetchone()
    return _freeze_row_dict(row) if row is not None else None


def list_workspace_freezes(db_path: Optional[Path] = None) -> list[dict]:
    """List every active freeze, oldest first."""
    conn = get_swarm_store_conn(db_path)
    rows = conn.execute(f"{_freeze_select_sql()} ORDER BY created_at, rowid;").fetchall()
    return [_freeze_row_dict(row) for row in rows]


def unfreeze_workspace(freeze_id: str, db_path: Optional[Path] = None) -> Optional[dict]:
    """Operator clearance: drop the freeze and return the removed record (None if absent)."""
    clean_id = sanitize_identifier(str(freeze_id or ""))
    if not clean_id:
        return None
    conn = get_swarm_store_conn(db_path)
    with _SWARM_LOCK, conn:
        row = conn.execute(
            f"{_freeze_select_sql()} WHERE freeze_id = ?;",
            (clean_id,),
        ).fetchone()
        if row is None:
            return None
        conn.execute("DELETE FROM workspace_freezes WHERE freeze_id = ?;", (clean_id,))
    return _freeze_row_dict(row)


def record_sentinel_probe_failure(
    freeze_id: str,
    *,
    max_failures: int = 2,
    db_path: Optional[Path] = None,
) -> Optional[dict]:
    """Record a failed sentinel proof; the second strike pins the freeze to HITL-only."""
    clean_id = sanitize_identifier(str(freeze_id or ""))
    if not clean_id:
        return None
    conn = get_swarm_store_conn(db_path)
    with _SWARM_LOCK, conn:
        row = conn.execute(
            f"{_freeze_select_sql()} WHERE freeze_id = ?;",
            (clean_id,),
        ).fetchone()
        if row is None:
            return None
        failures = int(row["probe_failures"] or 0) + 1
        escalated = bool(row["escalated_hitl_only"]) or failures >= max(1, int(max_failures))
        conn.execute(
            "UPDATE workspace_freezes SET probe_failures = ?, escalated_hitl_only = ?"
            " WHERE freeze_id = ?;",
            (failures, int(escalated), clean_id),
        )
    updated = conn.execute(
        f"{_freeze_select_sql()} WHERE freeze_id = ?;",
        (clean_id,),
    ).fetchone()
    return _freeze_row_dict(updated) if updated is not None else None


def check_and_record_sentinel_unfreeze(
    freeze_id: str,
    workspace_key: str,
    requester_origin: str,
    *,
    cooldown_s: float = 3600.0,
    db_path: Optional[Path] = None,
) -> dict:
    """Atomically enforce sentinel cooldown, clear a freeze, and record the new cooldown."""
    clean_id = sanitize_identifier(str(freeze_id or ""))
    key = str(workspace_key or "").strip()
    if not clean_id or not key:
        return {"ok": False, "status": "INVALID_REQUEST"}
    conn = get_swarm_store_conn(db_path)
    now = time.time()
    cooldown = max(0.0, float(cooldown_s))
    with _SWARM_LOCK, conn:
        row = conn.execute(
            f"{_freeze_select_sql()} WHERE freeze_id = ? AND workspace_key = ?;",
            (clean_id, key),
        ).fetchone()
        if row is None:
            return {"ok": False, "status": "FREEZE_NOT_FOUND"}
        cd = conn.execute(
            "SELECT last_unfrozen_at FROM sentinel_unfreeze_cooldowns WHERE workspace_key = ?;",
            (key,),
        ).fetchone()
        if cd is not None:
            last = float(cd["last_unfrozen_at"] or 0.0)
            retry_after = cooldown - (now - last)
            if retry_after > 0:
                return {
                    "ok": False,
                    "status": "COOLDOWN_ACTIVE",
                    "retry_after_s": retry_after,
                }
        record = _freeze_row_dict(row)
        conn.execute("DELETE FROM workspace_freezes WHERE freeze_id = ?;", (clean_id,))
        conn.execute(
            "INSERT INTO sentinel_unfreeze_cooldowns"
            " (workspace_key, last_unfrozen_at, last_freeze_id, requester_origin)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT(workspace_key) DO UPDATE SET"
            " last_unfrozen_at = excluded.last_unfrozen_at,"
            " last_freeze_id = excluded.last_freeze_id,"
            " requester_origin = excluded.requester_origin;",
            (
                key,
                now,
                clean_id,
                coerce_text(mask_secrets(str(requester_origin or ""))).strip()[:128],
            ),
        )
    return {"ok": True, "status": "UNFROZEN", "unfrozen": record}


# ============================================================================
# Channel Arena sessions (Plan 152 — server-side autonomous runner, Hybrid D)
# ============================================================================
#
# Arena rows are deterministic coordinator state only: the stateless runner in
# ``botex/core/arena_runner.py`` replays from ``last_cursor_seq`` plus the
# append-only ``arena_turns`` ledger after any crash. Stop conditions are
# computed from these rows — never parsed out of untrusted channel text.


_ARENA_DEFAULT_MAX_ROUNDS = 3
_ARENA_MAX_ROUNDS_CEILING = 5
_ARENA_DEFAULT_MAX_TURNS_PER_AGENT = 3
_ARENA_MAX_TURNS_PER_AGENT = 10
_ARENA_DEFAULT_COOLDOWN_S = 20.0
_ARENA_MIN_COOLDOWN_S = 2.0
_ARENA_MAX_COOLDOWN_S = 60.0
_ARENA_DEFAULT_BUDGET_USD = 0.50
_ARENA_MAX_OBJECTIVE_CHARS = 4000
_ARENA_MAX_PARTICIPANTS = 64

_VALID_ARENA_STATUSES: Dict[str, str] = {
    "running": "running",
    "completed": "completed",
    "cancelled": "cancelled",
    "failed": "failed",
    "budget_exhausted": "budget_exhausted",
}
_VALID_ARENA_STOP_REASONS: Dict[str, str] = {
    "none": "none",
    "max_rounds": "max_rounds",
    "operator_cancelled": "operator_cancelled",
    "channel_closed": "channel_closed",
    "budget_exhausted": "budget_exhausted",
    "provider_failures": "provider_failures",
    "no_eligible_speaker": "no_eligible_speaker",
    "misconfigured": "misconfigured",
    "policy_blocked": "policy_blocked",
}
_VALID_ARENA_WAKE_MODES: Dict[str, str] = {
    "round_robin": "round_robin",
    "mention": "mention",
}
_VALID_ARENA_TURN_STATUSES: Dict[str, str] = {
    "dispatched": "dispatched",
    "posted": "posted",
    "failed": "failed",
    "skipped": "skipped",
}


def _parse_routing(raw: Any) -> dict:
    """Parse ``routing_json`` into a plain dict; corrupt/missing -> ``{}``."""
    if isinstance(raw, dict):
        return dict(raw)
    try:
        parsed = json.loads(str(raw or "{}"))
    except (TypeError, ValueError):
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}


def _arena_row_dict(row: sqlite3.Row) -> dict:
    item = dict(row)
    item["participants"] = _parse_participants(item.get("participants_json"))
    item["routing"] = _parse_routing(item.get("routing_json"))
    return item


def _arena_turn_row_dict(row: sqlite3.Row) -> dict:
    return dict(row)


def create_arena_session(
    channel_id: str,
    objective: str,
    *,
    participants: Optional[List[str]] = None,
    max_rounds: Optional[int] = None,
    max_turns_per_agent: Optional[int] = None,
    cooldown_s: Optional[float] = None,
    wake_mode: str = "round_robin",
    budget_usd: Optional[float] = None,
    created_by: str = "",
    routing_json: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> dict:
    """Create a ``running`` arena session on an open channel (one per channel).

    Config bounds are clamped, never silently widened: ``max_rounds`` 1..5,
    ``max_turns_per_agent`` 1..10, ``cooldown_s`` 2..60. ``budget_usd`` must be
    a non-negative number. A second ``running`` session on the same channel is
    refused atomically with ``ARENA_ALREADY_RUNNING``. ``routing_json`` is the
    canonical provider/model routing payload (schema v13) — semantic validation
    is the server layer's job; the store only enforces parseable-json-object
    shape plus a size cap.
    """
    clean_chan = sanitize_identifier(str(channel_id or ""))
    if not clean_chan:
        return {"ok": False, "error": "INVALID_CHANNEL_ID"}
    clean_objective = coerce_text(mask_secrets(str(objective or ""))).strip()[
        :_ARENA_MAX_OBJECTIVE_CHARS
    ]
    if not clean_objective:
        return {"ok": False, "error": "INVALID_OBJECTIVE"}
    clean_participants: List[str] = []
    for entry in participants or ():
        slug = sanitize_identifier(str(entry or ""))
        if slug and slug not in clean_participants:
            clean_participants.append(slug)
        if len(clean_participants) >= _ARENA_MAX_PARTICIPANTS:
            break
    if not clean_participants:
        return {"ok": False, "error": "INVALID_PARTICIPANTS"}
    clean_rounds = max(
        1,
        min(_coerce_int(max_rounds, _ARENA_DEFAULT_MAX_ROUNDS), _ARENA_MAX_ROUNDS_CEILING),
    )
    clean_max_turns = max(
        1,
        min(
            _coerce_int(max_turns_per_agent, _ARENA_DEFAULT_MAX_TURNS_PER_AGENT),
            _ARENA_MAX_TURNS_PER_AGENT,
        ),
    )
    if isinstance(cooldown_s, bool) or not isinstance(cooldown_s, (int, float)):
        cooldown = _ARENA_DEFAULT_COOLDOWN_S
    else:
        cooldown = max(_ARENA_MIN_COOLDOWN_S, min(float(cooldown_s), _ARENA_MAX_COOLDOWN_S))
    clean_wake = _VALID_ARENA_WAKE_MODES.get(str(wake_mode or "").strip().lower())
    if clean_wake is None:
        return {"ok": False, "error": "INVALID_WAKE_MODE"}
    if (
        isinstance(budget_usd, bool)
        or not isinstance(budget_usd, (int, float))
        or not math.isfinite(float(budget_usd))
        or float(budget_usd) < 0.0
    ) and budget_usd is not None:
        return {"ok": False, "error": "INVALID_BUDGET"}
    clean_budget = _ARENA_DEFAULT_BUDGET_USD if budget_usd is None else float(budget_usd)
    clean_creator = sanitize_origin_claim(str(created_by or ""))
    clean_routing = "{}"
    if routing_json is not None:
        parsed_routing = _parse_routing(routing_json)
        if not parsed_routing and str(routing_json or "").strip() not in ("", "{}"):
            return {"ok": False, "error": "INVALID_ROUTING"}
        clean_routing = json.dumps(parsed_routing, ensure_ascii=False)
        # Silent truncation here would corrupt the JSON (unparseable on read,
        # so the validated routing silently degrades to `{}` at dispatch) —
        # refuse oversized payloads instead of persisting a divergent copy.
        if len(clean_routing) > 4096:
            return {"ok": False, "error": "ROUTING_TOO_LARGE"}
    participants_json = json.dumps(clean_participants, ensure_ascii=False)
    arena_id = "ar_" + uuid.uuid4().hex
    now_iso = _utc_now_iso()
    conn = get_swarm_store_conn(db_path)
    with _SWARM_LOCK:
        if conn.in_transaction:
            conn.rollback()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            chan = conn.execute(
                "SELECT status FROM channels WHERE channel_id = ?;", (clean_chan,)
            ).fetchone()
            if chan is None:
                conn.rollback()
                return {"ok": False, "error": "CHANNEL_NOT_FOUND", "channel_id": clean_chan}
            if str(chan["status"] or "open") != "open":
                conn.rollback()
                return {"ok": False, "error": "CHANNEL_CLOSED", "channel_id": clean_chan}
            dup = conn.execute(
                "SELECT arena_id FROM arena_sessions WHERE channel_id = ? AND status = 'running';",
                (clean_chan,),
            ).fetchone()
            if dup is not None:
                conn.rollback()
                return {
                    "ok": False,
                    "error": "ARENA_ALREADY_RUNNING",
                    "arena_id": str(dup["arena_id"] or ""),
                    "channel_id": clean_chan,
                }
            conn.execute(
                "INSERT INTO arena_sessions"
                " (arena_id, channel_id, objective, participants_json, status,"
                "  current_round, max_rounds, max_turns_per_agent, cooldown_s,"
                "  wake_mode, budget_usd, spent_usd, last_cursor_seq, stop_reason,"
                "  consecutive_failures, created_by, routing_json, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, 'running', 0, ?, ?, ?, ?, ?, 0.0, 0,"
                " 'none', 0, ?, ?, ?, ?);",
                (
                    arena_id,
                    clean_chan,
                    clean_objective,
                    participants_json,
                    clean_rounds,
                    clean_max_turns,
                    cooldown,
                    clean_wake,
                    clean_budget,
                    clean_creator,
                    clean_routing,
                    now_iso,
                    now_iso,
                ),
            )
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
    return {
        "ok": True,
        "arena_id": arena_id,
        "channel_id": clean_chan,
        "objective": clean_objective,
        "participants": clean_participants,
        "status": "running",
        "current_round": 0,
        "max_rounds": clean_rounds,
        "max_turns_per_agent": clean_max_turns,
        "cooldown_s": cooldown,
        "wake_mode": clean_wake,
        "budget_usd": clean_budget,
        "spent_usd": 0.0,
        "last_cursor_seq": 0,
        "stop_reason": "none",
        "consecutive_failures": 0,
        "created_by": clean_creator,
        "routing": json.loads(clean_routing),
        "created_at": now_iso,
        "updated_at": now_iso,
    }


def get_arena_session(arena_id: str, db_path: Optional[Path] = None) -> Optional[dict]:
    """Return the arena session row (with parsed ``participants``) or None."""
    clean_id = sanitize_identifier(str(arena_id or ""))
    if not clean_id:
        return None
    conn = get_swarm_store_conn(db_path)
    row = conn.execute("SELECT * FROM arena_sessions WHERE arena_id = ?;", (clean_id,)).fetchone()
    return _arena_row_dict(row) if row is not None else None


def get_latest_arena_for_channel(channel_id: str, db_path: Optional[Path] = None) -> Optional[dict]:
    """Return the newest arena session for a channel (any status) or None."""
    clean_chan = sanitize_identifier(str(channel_id or ""))
    if not clean_chan:
        return None
    conn = get_swarm_store_conn(db_path)
    with _SWARM_LOCK:
        row = conn.execute(
            "SELECT * FROM arena_sessions WHERE channel_id = ?"
            " ORDER BY created_at DESC, rowid DESC LIMIT 1;",
            (clean_chan,),
        ).fetchone()
    return _arena_row_dict(row) if row is not None else None


def list_active_arena_sessions(
    *,
    channel_id: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> list[dict]:
    """List ``running`` arena sessions, optionally scoped to one channel."""
    conn = get_swarm_store_conn(db_path)
    with _SWARM_LOCK:
        if channel_id is not None:
            clean_chan = sanitize_identifier(str(channel_id or ""))
            if not clean_chan:
                return []
            rows = conn.execute(
                "SELECT * FROM arena_sessions WHERE channel_id = ? AND status = 'running'"
                " ORDER BY created_at ASC, rowid ASC;",
                (clean_chan,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM arena_sessions WHERE status = 'running'"
                " ORDER BY created_at ASC, rowid ASC;"
            ).fetchall()
    return [_arena_row_dict(r) for r in rows]


def update_arena_session(
    arena_id: str,
    *,
    status: Optional[str] = None,
    stop_reason: Optional[str] = None,
    current_round: Optional[int] = None,
    last_cursor_seq: Optional[int] = None,
    spent_usd: Optional[float] = None,
    consecutive_failures: Optional[int] = None,
    max_rounds: Optional[int] = None,
    db_path: Optional[Path] = None,
) -> Optional[dict]:
    """Update allowlisted arena session fields; returns the fresh row or None.

    Enum fields are normalized through static literal maps — an unknown
    ``status``/``stop_reason`` refuses the write (returns None).
    """
    clean_id = sanitize_identifier(str(arena_id or ""))
    if not clean_id:
        return None
    sets: List[str] = []
    params: List[Any] = []
    if status is not None:
        clean_status = _VALID_ARENA_STATUSES.get(str(status).strip().lower())
        if clean_status is None:
            return None
        sets.append("status = ?")
        params.append(clean_status)
    if stop_reason is not None:
        clean_reason = _VALID_ARENA_STOP_REASONS.get(str(stop_reason).strip().lower())
        if clean_reason is None:
            return None
        sets.append("stop_reason = ?")
        params.append(clean_reason)
    if current_round is not None:
        sets.append("current_round = ?")
        params.append(max(0, _coerce_int(current_round, 0)))
    if last_cursor_seq is not None:
        sets.append("last_cursor_seq = ?")
        params.append(max(0, _coerce_int(last_cursor_seq, 0)))
    if spent_usd is not None:
        if isinstance(spent_usd, bool) or not isinstance(spent_usd, (int, float)):
            return None
        sets.append("spent_usd = ?")
        params.append(max(0.0, float(spent_usd)))
    if consecutive_failures is not None:
        sets.append("consecutive_failures = ?")
        params.append(max(0, _coerce_int(consecutive_failures, 0)))
    if max_rounds is not None:
        sets.append("max_rounds = ?")
        params.append(
            max(
                1,
                min(_coerce_int(max_rounds, _ARENA_DEFAULT_MAX_ROUNDS), _ARENA_MAX_ROUNDS_CEILING),
            )
        )
    if not sets:
        return get_arena_session(clean_id, db_path=db_path)
    sets.append("updated_at = ?")
    params.append(_utc_now_iso())
    params.append(clean_id)
    conn = get_swarm_store_conn(db_path)
    with _SWARM_LOCK, conn:
        conn.execute(
            f"UPDATE arena_sessions SET {', '.join(sets)} WHERE arena_id = ?;",
            tuple(params),
        )
        row = conn.execute(
            "SELECT * FROM arena_sessions WHERE arena_id = ?;", (clean_id,)
        ).fetchone()
    return _arena_row_dict(row) if row is not None else None


def record_arena_turn(
    arena_id: str,
    round_idx: int,
    sender_slug: str,
    *,
    turn_id: Optional[str] = None,
    cursor_seq: int = 0,
    task_id: str = "",
    status: str = "dispatched",
    message_id: str = "",
    cost_usd: float = 0.0,
    error_code: str = "",
    error_detail: str = "",
    db_path: Optional[Path] = None,
) -> dict:
    """Append a deterministic turn-ledger row, or update it by ``turn_id``.

    ``status`` is normalized through a static literal map; each committed row
    is what crash replay consults to skip already-dispatched
    ``(round_idx, sender_slug)`` pairs. ``error_code``/``error_detail`` carry
    the typed failure reason (schema v14) so a dead arena is diagnosable from
    the status API alone — the detail is operator-facing, bounded, and routed
    through the same secret-masking discipline as all persisted surfaces.
    """
    clean_arena = sanitize_identifier(str(arena_id or ""))
    clean_sender = sanitize_identifier(str(sender_slug or ""))
    if not clean_arena or not clean_sender:
        return {"ok": False, "error": "INVALID_TURN"}
    clean_status = _VALID_ARENA_TURN_STATUSES.get(str(status or "").strip().lower())
    if clean_status is None:
        return {"ok": False, "error": "INVALID_STATUS"}
    clean_turn_id = sanitize_identifier(str(turn_id or "")) if turn_id else ""
    clean_task = sanitize_identifier(str(task_id or ""))[:128]
    clean_msg = sanitize_identifier(str(message_id or ""))[:128]
    clean_err = sanitize_identifier(str(error_code or ""))[:128]
    clean_detail = mask_secrets(str(error_detail or ""))[:500]
    if isinstance(cost_usd, bool) or not isinstance(cost_usd, (int, float)):
        cost = 0.0
    else:
        cost = max(0.0, float(cost_usd))
    now_iso = _utc_now_iso()
    conn = get_swarm_store_conn(db_path)
    with _SWARM_LOCK, conn:
        if clean_turn_id:
            exists = conn.execute(
                "SELECT turn_id FROM arena_turns WHERE turn_id = ? AND arena_id = ?;",
                (clean_turn_id, clean_arena),
            ).fetchone()
            if exists is not None:
                conn.execute(
                    "UPDATE arena_turns SET status = ?, message_id = ?, cost_usd = ?,"
                    " task_id = ?, cursor_seq = ?, error_code = ?, error_detail = ?"
                    " WHERE turn_id = ?;",
                    (
                        clean_status,
                        clean_msg,
                        cost,
                        clean_task,
                        max(0, _coerce_int(cursor_seq, 0)),
                        clean_err,
                        clean_detail,
                        clean_turn_id,
                    ),
                )
                return {"ok": True, "turn_id": clean_turn_id, "updated": True}
        new_turn_id = clean_turn_id or ("at_" + uuid.uuid4().hex)
        conn.execute(
            "INSERT INTO arena_turns"
            " (turn_id, arena_id, round_idx, sender_slug, cursor_seq, task_id,"
            "  status, message_id, cost_usd, error_code, error_detail, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);",
            (
                new_turn_id,
                clean_arena,
                max(0, _coerce_int(round_idx, 0)),
                clean_sender,
                max(0, _coerce_int(cursor_seq, 0)),
                clean_task,
                clean_status,
                clean_msg,
                cost,
                clean_err,
                clean_detail,
                now_iso,
            ),
        )
    return {"ok": True, "turn_id": new_turn_id, "updated": False}


def list_arena_turns(
    arena_id: str,
    *,
    limit: int = 500,
    db_path: Optional[Path] = None,
) -> list[dict]:
    """Return the append-only turn ledger for an arena, oldest round first."""
    clean_arena = sanitize_identifier(str(arena_id or ""))
    if not clean_arena:
        return []
    lim = max(1, min(_coerce_int(limit, 500), 5000))
    conn = get_swarm_store_conn(db_path)
    rows = conn.execute(
        "SELECT turn_id, arena_id, round_idx, sender_slug, cursor_seq, task_id,"
        " status, message_id, cost_usd, error_code, error_detail, created_at"
        " FROM arena_turns WHERE arena_id = ?"
        " ORDER BY round_idx ASC, created_at ASC, rowid ASC LIMIT ?;",
        (clean_arena, lim),
    ).fetchall()
    return [_arena_turn_row_dict(r) for r in rows]


def extend_arena_session(
    arena_id: str,
    *,
    delta_rounds: Optional[int] = None,
    ceiling: int = _ARENA_MAX_ROUNDS_CEILING,
    db_path: Optional[Path] = None,
) -> dict:
    """Extend ``max_rounds`` (default +1, hard-capped at ``ceiling``).

    A session that already ended at ``stop_reason='max_rounds'`` is resumed to
    ``running`` — this is the explicit operator extension path past a spent
    round cap. Other terminal sessions refuse with ``ARENA_NOT_RUNNING``.
    """
    clean_id = sanitize_identifier(str(arena_id or ""))
    if not clean_id:
        return {"ok": False, "error": "INVALID_ARENA_ID"}
    if isinstance(delta_rounds, bool):
        delta_rounds = None
    delta = max(1, min(_coerce_int(delta_rounds, 1), _ARENA_MAX_ROUNDS_CEILING))
    cap = max(1, min(_coerce_int(ceiling, _ARENA_MAX_ROUNDS_CEILING), _ARENA_MAX_ROUNDS_CEILING))
    now_iso = _utc_now_iso()
    conn = get_swarm_store_conn(db_path)
    with _SWARM_LOCK:
        if conn.in_transaction:
            conn.rollback()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            row = conn.execute(
                "SELECT max_rounds, status, stop_reason FROM arena_sessions WHERE arena_id = ?;",
                (clean_id,),
            ).fetchone()
            if row is None:
                conn.rollback()
                return {"ok": False, "error": "ARENA_NOT_FOUND", "arena_id": clean_id}
            cur_status = str(row["status"] or "")
            cur_reason = str(row["stop_reason"] or "")
            resume = False
            if cur_status == "running":
                resume = False
            elif cur_status == "completed" and cur_reason == "max_rounds":
                resume = True
            else:
                conn.rollback()
                return {
                    "ok": False,
                    "error": "ARENA_NOT_RUNNING",
                    "arena_id": clean_id,
                    "status": cur_status,
                }
            current = max(1, _coerce_int(row["max_rounds"], _ARENA_DEFAULT_MAX_ROUNDS))
            new_rounds = min(current + delta, cap)
            if new_rounds <= current:
                conn.rollback()
                return {
                    "ok": False,
                    "error": "ARENA_ROUND_CAP",
                    "arena_id": clean_id,
                    "max_rounds": current,
                    "ceiling": cap,
                }
            if resume:
                conn.execute(
                    "UPDATE arena_sessions SET max_rounds = ?,"
                    " max_turns_per_agent = MAX(max_turns_per_agent, ?),"
                    " status = 'running', stop_reason = 'none', updated_at = ?"
                    " WHERE arena_id = ?;",
                    (new_rounds, new_rounds, now_iso, clean_id),
                )
            else:
                conn.execute(
                    "UPDATE arena_sessions SET max_rounds = ?,"
                    " max_turns_per_agent = MAX(max_turns_per_agent, ?),"
                    " updated_at = ? WHERE arena_id = ?;",
                    (new_rounds, new_rounds, now_iso, clean_id),
                )
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
    return {
        "ok": True,
        "arena_id": clean_id,
        "max_rounds": new_rounds,
        "ceiling": cap,
        "resumed": resume,
    }
