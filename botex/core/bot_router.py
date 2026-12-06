# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Deterministic tethered-bot work-order triage.

The matcher is intentionally pure and LLM-free: every decision is derived from
stored order, bot, lease, and harness-inventory fields so dispatch policy stays
auditable and reproducible.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any, Mapping

__all__ = [
    "AUTO_DISPATCH_ALLOWED_MODES",
    "DEFAULT_TRIAGE_THRESHOLD",
    "MUTATING_MODES",
    "auto_dispatch_decision",
    "resolve_target_harness",
    "score_order_for_bot",
    "triage_order",
]

DEFAULT_TRIAGE_THRESHOLD = 0.35
AUTO_DISPATCH_ALLOWED_MODES = frozenset({"readonly", "plan"})
MUTATING_MODES = frozenset({"edit", "destructive", "full", "yolo", "fs_write"})

_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_SPEC_KEYS = frozenset(
    {"skills", "domains", "harness_prefs", "can_modes", "auto_dispatch_modes", "notes"}
)
_HEALTHY_HARNESS_STATUSES = frozenset({"online", "healthy", "ready", "available", "ok"})
_HARNESS_PREF_BONUS = 0.10
_LEASE_BONUS = 0.15


def _as_text_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items: list[Any] = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    elif isinstance(value, (set, frozenset)):
        items = sorted(value, key=str)
    else:
        items = [value]
    out: list[str] = []
    for item in items:
        if item is None:
            continue
        text = str(item).strip()
        if text:
            out.append(text)
    return out


def _mapping_from_json(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if not isinstance(value, str) or not value.strip():
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}


def _specializations(source: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(source, Mapping):
        return {}
    nested = _mapping_from_json(source.get("specializations"))
    if nested:
        return nested
    stored = _mapping_from_json(source.get("specializations_json"))
    if stored:
        return stored
    return {key: source[key] for key in _SPEC_KEYS if key in source}


def _tokens(text: Any) -> set[str]:
    return {match.group(0) for match in _TOKEN_RE.finditer(str(text or "").lower())}


def _tokens_many(values: list[str]) -> set[str]:
    out: set[str] = set()
    for value in values:
        out.update(_tokens(value))
    return out


def _order_scope_values(order: Mapping[str, Any]) -> list[str]:
    values = _as_text_list(order.get("scope"))
    values.extend(_as_text_list(order.get("workspace")))
    values.extend(_as_text_list(order.get("workspace_id")))
    return values


def _order_text_values(order: Mapping[str, Any]) -> list[str]:
    goal = str(order.get("goal") or "").strip()
    values = [goal] if goal else []
    values.extend(_order_scope_values(order))
    return values


def _normalize_path(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    text = raw.lower().replace("\\", "/")
    text = re.sub(r"/+", "/", text)
    if text in {".", "./"}:
        return "."
    while text.startswith("./"):
        text = text[2:]
    if len(text) > 1:
        text = text.rstrip("/")
    return text


def _paths_intersect(left: Any, right: Any, *, allow_substring: bool) -> bool:
    a = _normalize_path(left)
    b = _normalize_path(right)
    if not a or not b:
        return False
    if a in {".", "/"} or b in {".", "/"}:
        return True
    core_a = a.strip("/")
    core_b = b.strip("/")
    if not core_a or not core_b:
        return True
    if core_a == core_b or core_a.startswith(core_b + "/") or core_b.startswith(core_a + "/"):
        return True
    return allow_substring and (core_a in core_b or core_b in core_a)


def _lease_qualifies(
    order: Mapping[str, Any], bot: Mapping[str, Any], lease: Mapping[str, Any] | None
) -> bool:
    if not isinstance(lease, Mapping):
        return False
    bot_slug = str(bot.get("slug") or "").strip()
    lease_slug = str(lease.get("bot_slug") or "").strip()
    if not bot_slug or lease_slug != bot_slug:
        return False
    order_host = str(order.get("host_id") or "").strip()
    lease_host = str(lease.get("host_id") or "").strip()
    if not order_host or lease_host != order_host:
        return False
    scope_path = str(lease.get("scope_path") or "").strip()
    if not scope_path:
        return False
    return any(
        _paths_intersect(scope_path, order_path, allow_substring=False)
        for order_path in _order_scope_values(order)
    )


def _select_lease(
    order: Mapping[str, Any], bot: Mapping[str, Any], leases: list[dict[str, Any]]
) -> Mapping[str, Any] | None:
    for lease in leases:
        if _lease_qualifies(order, bot, lease):
            return lease
    return None


def _explicit_harness(value: Any) -> str:
    text = str(value or "").strip()
    return text if text and text.lower() != "auto" else ""


def _harness_pref_matches(target: str, prefs: list[str]) -> bool:
    pref_norms = {pref.strip().lower() for pref in prefs if pref.strip()}
    return target.strip().lower() in pref_norms


def _coverage(order_tokens: set[str], target_tokens: set[str]) -> float:
    if not target_tokens:
        return 0.0
    return len(order_tokens & target_tokens) / len(target_tokens)


def score_order_for_bot(
    order: Mapping[str, Any],
    bot: Mapping[str, Any],
    *,
    lease: Mapping[str, Any] | None = None,
) -> float:
    """Score order/bot affinity in ``[0.0, 1.0]``.

    Base score is specialization-token coverage (matched specialization tokens
    divided by all specialization tokens); a domain whose entry intersects an
    order path by prefix or substring counts all of that domain's tokens.
    Role-description coverage is added at half weight; an explicit preferred
    harness adds 0.10 and a qualifying lease adds 0.15. The total is capped
    at 1.0.
    """
    spec = _specializations(bot)
    can_modes = {item.lower() for item in _as_text_list(spec.get("can_modes"))}
    mode_request = str(order.get("mode_request") or "").strip().lower()
    if can_modes and mode_request not in can_modes:
        return 0.0

    order_values = _order_text_values(order)
    order_tokens = _tokens_many(order_values)
    skills = _as_text_list(spec.get("skills"))
    domains = _as_text_list(spec.get("domains"))
    spec_tokens = _tokens_many(skills) | _tokens_many(domains)

    matched_spec_tokens = set(spec_tokens) & order_tokens
    for domain in domains:
        domain_tokens = _tokens(domain)
        if not domain_tokens or domain_tokens <= matched_spec_tokens:
            continue
        if any(
            _paths_intersect(domain, order_value, allow_substring=True)
            for order_value in order_values
        ):
            matched_spec_tokens.update(domain_tokens)

    score = len(matched_spec_tokens) / len(spec_tokens) if spec_tokens else 0.0

    role_tokens = _tokens(bot.get("role_desc") or "")
    score += 0.5 * _coverage(order_tokens, role_tokens)

    target_harness = _explicit_harness(order.get("target_harness"))
    harness_prefs = _as_text_list(spec.get("harness_prefs"))
    if target_harness and _harness_pref_matches(target_harness, harness_prefs):
        score += _HARNESS_PREF_BONUS

    if _lease_qualifies(order, bot, lease):
        score += _LEASE_BONUS

    return max(0.0, min(1.0, score))


def _row_dicts(
    conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()
) -> list[dict[str, Any]]:
    cur = conn.execute(sql, params)
    columns = [str(desc[0]) for desc in cur.description or ()]
    rows: list[dict[str, Any]] = []
    for row in cur.fetchall():
        if isinstance(row, sqlite3.Row):
            rows.append({key: row[key] for key in row.keys()})
        elif isinstance(row, Mapping):
            rows.append(dict(row))
        else:
            rows.append(dict(zip(columns, row, strict=False)))
    return rows


def _parse_order_row(row: Mapping[str, Any]) -> dict[str, Any]:
    item = dict(row)
    raw = item.pop("payload_json", "{}")
    payload = _mapping_from_json(raw)
    out = dict(payload)
    out.update(item)
    return out


def _finite_float(value: Any, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def resolve_target_harness(
    conn: sqlite3.Connection,
    host_id: str,
    bot_spec: Mapping[str, Any],
    requested_harness: str | None = None,
) -> str:
    """Resolve an omitted/``auto`` harness through bot prefs and host inventory."""
    if requested_harness is not None:
        requested_text = str(requested_harness)
        if requested_text.strip() and requested_text.strip().lower() != "auto":
            return requested_harness

    rows = _row_dicts(
        conn,
        "SELECT harness_id, status FROM host_harness_inventory"
        " WHERE host_id = ?"
        " AND lower(status) IN ('online', 'healthy', 'ready', 'available', 'ok')"
        " ORDER BY harness_id;",
        (str(host_id or "").strip(),),
    )
    healthy: dict[str, str] = {}
    for row in rows:
        harness_id = str(row.get("harness_id") or "").strip()
        status = str(row.get("status") or "").strip().lower()
        if harness_id and status in _HEALTHY_HARNESS_STATUSES:
            healthy.setdefault(harness_id.lower(), harness_id)

    spec = _specializations(bot_spec)
    seen: set[str] = set()
    for pref in _as_text_list(spec.get("harness_prefs")):
        norm = pref.strip().lower()
        if not norm or norm in seen:
            continue
        seen.add(norm)
        registered = healthy.get(norm)
        if registered is not None:
            return registered
    return "botex"


def _updated_at_key(value: Any) -> tuple[int, Any]:
    text = str(value or "").strip()
    if not text:
        return (1, "")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return (2, text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return (0, parsed.timestamp())


def _empty_triage(order_id: str, threshold: float) -> dict[str, Any]:
    return {
        "order_id": str(order_id or ""),
        "matches": [],
        "best": None,
        "threshold": threshold,
        "resolved_harness": None,
        "policy_hint": "skip",
    }


def triage_order(
    conn: sqlite3.Connection, order_id: str, *, threshold: float = DEFAULT_TRIAGE_THRESHOLD
) -> dict[str, Any]:
    """Score active bots for one stored order with deterministic ordering.

    ``best`` is the highest-scoring active bot even when it remains below the
    threshold; policy decides whether that candidate is usable. ``policy_hint``
    is the default conservative ``auto_dispatch_decision`` outcome (unleased
    auto-dispatch disabled).
    """
    threshold_value = _finite_float(threshold, DEFAULT_TRIAGE_THRESHOLD)
    clean_order_id = str(order_id or "").strip()
    if not clean_order_id:
        return _empty_triage(clean_order_id, threshold_value)

    order_rows = _row_dicts(
        conn, "SELECT * FROM work_orders WHERE order_id = ?;", (clean_order_id,)
    )
    if not order_rows:
        return _empty_triage(clean_order_id, threshold_value)
    order = _parse_order_row(order_rows[0])

    bots = _row_dicts(
        conn,
        "SELECT * FROM bots_registry WHERE lower(COALESCE(status, '')) = 'active';",
    )
    leases = _row_dicts(
        conn,
        "SELECT lease_key, bot_slug, host_id, scope_path, fencing_token, expires_at, summary"
        " FROM host_leases WHERE expires_at > ? ORDER BY lease_key;",
        (time.time(),),
    )

    scored: list[dict[str, Any]] = []
    for bot in bots:
        lease = _select_lease(order, bot, leases)
        score = score_order_for_bot(order, bot, lease=lease)
        scored.append(
            {
                "slug": str(bot.get("slug") or ""),
                "score": score,
                "unleased": lease is None,
                "updated_at": bot.get("updated_at"),
            }
        )

    scored.sort(
        key=lambda item: (
            -float(item["score"]),
            _updated_at_key(item.get("updated_at")),
            str(item["slug"]),
        )
    )
    matches = [
        {"slug": item["slug"], "score": item["score"], "unleased": item["unleased"]}
        for item in scored
    ]
    best = matches[0]["slug"] if matches else None

    resolved_harness: str | None = None
    best_bot: Mapping[str, Any] = {}
    if best is not None:
        bots_by_slug = {str(bot.get("slug") or ""): bot for bot in bots}
        best_bot = bots_by_slug.get(best, {})
        resolved_harness = resolve_target_harness(
            conn,
            str(order.get("host_id") or ""),
            best_bot,
            order.get("target_harness") if isinstance(order.get("target_harness"), str) else None,
        )

    result = {
        "order_id": clean_order_id,
        "matches": matches,
        "best": best,
        "threshold": threshold_value,
        "resolved_harness": resolved_harness,
        "policy_hint": "skip",
    }
    if best is not None:
        result["policy_hint"] = auto_dispatch_decision(
            result,
            str(order.get("mode_request") or ""),
            best_bot,
        )["action"]
    return result


def auto_dispatch_decision(
    triage: Mapping[str, Any],
    mode_request: str,
    bot_spec: Mapping[str, Any] | None = None,
    *,
    allow_unleased_auto: bool = False,
) -> dict[str, str]:
    """Apply the fail-closed dispatch policy to a triage result."""
    triage_map = triage if isinstance(triage, Mapping) else {}
    best = str(triage_map.get("best") or "").strip()
    if not best:
        return {"action": "skip", "reason": "no_matching_bot"}

    best_match: Mapping[str, Any] = {}
    raw_matches = triage_map.get("matches")
    if isinstance(raw_matches, (list, tuple)):
        for item in raw_matches:
            if isinstance(item, Mapping) and str(item.get("slug") or "").strip() == best:
                best_match = item
                break

    score = _finite_float(best_match.get("score", 0.0), 0.0)
    threshold = _finite_float(triage_map.get("threshold"), DEFAULT_TRIAGE_THRESHOLD)
    if score < threshold:
        return {"action": "skip", "reason": "below_threshold"}

    mode = str(mode_request or "").strip().lower()
    mutating_or_unknown = mode in MUTATING_MODES or mode not in AUTO_DISPATCH_ALLOWED_MODES
    if mutating_or_unknown:
        return {"action": "assign_hold", "reason": "mutating_mode_requires_human"}

    spec = _specializations(bot_spec)
    auto_modes = {item.lower() for item in _as_text_list(spec.get("auto_dispatch_modes"))}
    if mode not in auto_modes:
        return {"action": "assign_hold", "reason": "mode_not_bot_auto_dispatchable"}

    unleased = bool(best_match.get("unleased", triage_map.get("unleased", True)))
    if unleased and not allow_unleased_auto:
        return {"action": "assign_hold", "reason": "unleased_bot_requires_hold"}

    return {"action": "auto_dispatch", "reason": "policy_allows_auto_dispatch"}
