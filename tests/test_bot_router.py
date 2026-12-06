# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Contract tests for deterministic tethered-bot order triage."""

from __future__ import annotations

import json
import sqlite3
import time

import pytest

from botex.core.bot_router import (
    AUTO_DISPATCH_ALLOWED_MODES,
    DEFAULT_TRIAGE_THRESHOLD,
    MUTATING_MODES,
    auto_dispatch_decision,
    resolve_target_harness,
    score_order_for_bot,
    triage_order,
)


def _make_conn(*, include_specializations: bool = True) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    specializations_column = (
        "    specializations_json TEXT NOT NULL DEFAULT '{}',\n" if include_specializations else ""
    )
    conn.executescript(
        """
CREATE TABLE bots_registry (
    slug TEXT PRIMARY KEY,
    namespace TEXT NOT NULL,
    role_desc TEXT DEFAULT '',
    instructions_path TEXT DEFAULT '',
    status TEXT DEFAULT 'active',
    brief_budget_tokens INTEGER DEFAULT 250,
"""
        + specializations_column
        + """    created_at TEXT,
    updated_at TEXT
);
CREATE TABLE host_leases (
    lease_key TEXT PRIMARY KEY,
    bot_slug TEXT NOT NULL,
    host_id TEXT NOT NULL,
    scope_path TEXT NOT NULL,
    fencing_token INTEGER NOT NULL,
    expires_at REAL NOT NULL,
    summary TEXT DEFAULT ''
);
CREATE TABLE work_orders (
    order_id TEXT PRIMARY KEY,
    bot_slug TEXT,
    epoch INTEGER DEFAULT 0,
    status TEXT DEFAULT 'QUEUED',
    payload_json TEXT DEFAULT '{}',
    created_at TEXT,
    updated_at TEXT
);
CREATE TABLE host_harness_inventory (
    host_id TEXT NOT NULL,
    harness_id TEXT NOT NULL,
    transport TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'online',
    last_seen TEXT NOT NULL,
    capabilities_json TEXT NOT NULL DEFAULT '{}',
    limits_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (host_id, harness_id)
);
"""
    )
    return conn


@pytest.fixture()
def conn():
    db = _make_conn()
    yield db
    db.close()


@pytest.fixture()
def legacy_conn():
    db = _make_conn(include_specializations=False)
    yield db
    db.close()


def _insert_bot(
    conn: sqlite3.Connection,
    slug: str,
    *,
    role_desc: str = "",
    status: str = "active",
    updated_at: str = "2026-01-01T00:00:00+00:00",
    spec: dict | None = None,
) -> None:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(bots_registry);")}
    base = {
        "slug": slug,
        "namespace": "swarm",
        "role_desc": role_desc,
        "instructions_path": "",
        "status": status,
        "brief_budget_tokens": 250,
        "created_at": updated_at,
        "updated_at": updated_at,
    }
    if "specializations_json" in columns:
        base["specializations_json"] = json.dumps(spec or {}, sort_keys=True)
    names = list(base)
    placeholders = ", ".join("?" for _ in names)
    conn.execute(
        f"INSERT INTO bots_registry ({', '.join(names)}) VALUES ({placeholders});",
        tuple(base[name] for name in names),
    )


def _insert_order(conn: sqlite3.Connection, order_id: str = "ord-1", **fields) -> None:
    payload = {"order_id": order_id, **fields}
    now = "2026-01-01T00:00:00+00:00"
    conn.execute(
        "INSERT INTO work_orders"
        " (order_id, bot_slug, epoch, status, payload_json, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?);",
        (
            order_id,
            fields.get("bot_slug"),
            int(fields.get("epoch", 0)),
            str(fields.get("status", "QUEUED")),
            json.dumps(payload, sort_keys=True),
            now,
            now,
        ),
    )


def _insert_lease(
    conn: sqlite3.Connection,
    bot_slug: str,
    *,
    host_id: str = "h1",
    scope_path: str = "skills",
    expires_at: float | None = None,
    lease_key: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO host_leases"
        " (lease_key, bot_slug, host_id, scope_path, fencing_token, expires_at, summary)"
        " VALUES (?, ?, ?, ?, ?, ?, '');",
        (
            lease_key or f"{bot_slug}:{host_id}:{scope_path}",
            bot_slug,
            host_id,
            scope_path,
            1,
            time.time() + 3600 if expires_at is None else expires_at,
        ),
    )


def _insert_harness(
    conn: sqlite3.Connection,
    harness_id: str,
    *,
    host_id: str = "h1",
    status: str = "online",
) -> None:
    conn.execute(
        "INSERT INTO host_harness_inventory"
        " (host_id, harness_id, transport, status, last_seen, capabilities_json, limits_json)"
        " VALUES (?, ?, 'local', ?, ?, '{}', '{}');",
        (host_id, harness_id, status, "2026-01-01T00:00:00+00:00"),
    )


def _triage_result(score: float, *, unleased: bool = False, threshold: float = 0.35) -> dict:
    return {
        "order_id": "ord-1",
        "matches": [{"slug": "bot-a", "score": score, "unleased": unleased}],
        "best": "bot-a",
        "threshold": threshold,
        "resolved_harness": "botex",
        "policy_hint": "assign_hold" if score >= threshold else "skip",
    }


def test_policy_constants_are_fail_closed():
    assert DEFAULT_TRIAGE_THRESHOLD == 0.35
    assert AUTO_DISPATCH_ALLOWED_MODES == frozenset({"readonly", "plan"})
    assert MUTATING_MODES == frozenset({"edit", "destructive", "full", "yolo", "fs_write"})
    assert AUTO_DISPATCH_ALLOWED_MODES.isdisjoint(MUTATING_MODES)


def test_score_specialization_token_coverage_exact():
    order = {"goal": "docs security", "mode_request": "readonly"}
    bot = {
        "slug": "bot-a",
        "role_desc": "",
        "specializations": {
            "skills": ["docs", "tests", "security", "performance"],
        },
    }
    assert score_order_for_bot(order, bot) == pytest.approx(0.5)
    assert score_order_for_bot({**order, "goal": "DOCS SECURITY"}, bot) == pytest.approx(0.5)


def test_score_domain_substring_match_counts_domain_tokens():
    order = {"goal": "check frontend", "workspace": "webapp", "mode_request": "readonly"}
    bot = {
        "slug": "bot-a",
        "role_desc": "",
        "specializations": {"domains": ["web"]},
    }
    assert score_order_for_bot(order, bot) == pytest.approx(1.0)


def test_score_domain_prefix_match_counts_all_domain_tokens():
    order = {"scope": ["skills/reference"], "mode_request": "readonly"}
    bot = {
        "slug": "bot-a",
        "role_desc": "",
        "specializations": {"domains": ["/skills"]},
    }
    assert score_order_for_bot(order, bot) == pytest.approx(1.0)


def test_score_role_desc_bonus_is_half_weighted():
    order = {"goal": "docs", "mode_request": "readonly"}
    bot = {"slug": "bot-a", "role_desc": "docs expert writer", "specializations": {}}
    assert score_order_for_bot(order, bot) == pytest.approx((1 / 3) * 0.5)


def test_score_harness_pref_bonus_only_for_explicit_preferred_target():
    base_order = {"goal": "docs", "mode_request": "readonly"}
    bot = {
        "slug": "bot-a",
        "role_desc": "",
        "specializations": {"skills": ["docs", "tests"], "harness_prefs": ["devin"]},
    }
    assert score_order_for_bot(base_order, bot) == pytest.approx(0.5)
    assert score_order_for_bot({**base_order, "target_harness": ""}, bot) == pytest.approx(0.5)
    assert score_order_for_bot({**base_order, "target_harness": "auto"}, bot) == pytest.approx(0.5)
    assert score_order_for_bot({**base_order, "target_harness": "zcode"}, bot) == pytest.approx(0.5)
    assert score_order_for_bot({**base_order, "target_harness": "devin"}, bot) == pytest.approx(0.6)


def test_score_lease_bonus_requires_host_and_scope_intersection():
    order = {
        "goal": "docs",
        "host_id": "h1",
        "scope": ["skills/docs"],
        "mode_request": "readonly",
    }
    bot = {
        "slug": "bot-a",
        "role_desc": "",
        "specializations": {"skills": ["docs", "tests"]},
    }
    qualifying = {"bot_slug": "bot-a", "host_id": "h1", "scope_path": "skills"}
    wrong_host = {**qualifying, "host_id": "other"}
    wrong_scope = {**qualifying, "scope_path": "unrelated"}
    wrong_bot = {**qualifying, "bot_slug": "other-bot"}

    assert score_order_for_bot(order, bot) == pytest.approx(0.5)
    assert score_order_for_bot(order, bot, lease=qualifying) == pytest.approx(0.65)
    assert score_order_for_bot(order, bot, lease=wrong_host) == pytest.approx(0.5)
    assert score_order_for_bot(order, bot, lease=wrong_scope) == pytest.approx(0.5)
    assert score_order_for_bot(order, bot, lease=wrong_bot) == pytest.approx(0.5)

    for workspace_key in ("workspace", "workspace_id"):
        workspace_order = {
            "goal": "docs",
            "host_id": "h1",
            workspace_key: "skills",
            "mode_request": "readonly",
        }
        assert score_order_for_bot(workspace_order, bot, lease=qualifying) == pytest.approx(0.65)


def test_score_can_modes_is_hard_filter_and_case_normalized():
    order = {"goal": "docs", "mode_request": "edit"}
    bot = {
        "slug": "bot-a",
        "role_desc": "",
        "specializations": {"skills": ["docs"], "can_modes": ["readonly", "plan"]},
    }
    assert score_order_for_bot(order, bot) == 0.0

    bot["specializations"]["can_modes"] = ["EDIT"]
    assert score_order_for_bot(order, bot) == pytest.approx(1.0)

    bot["specializations"]["can_modes"] = []
    assert score_order_for_bot(order, bot) == pytest.approx(1.0)


def test_score_malformed_specializations_json_defaults_empty_and_stays_bounded():
    order = {"goal": "docs", "mode_request": "readonly"}
    bot = {"slug": "bot-a", "role_desc": "docs", "specializations_json": "not-json"}
    assert score_order_for_bot(order, bot) == pytest.approx(0.5)

    bot["specializations_json"] = "{broken"
    score = score_order_for_bot({"goal": "unmatched"}, bot)
    assert 0.0 <= score <= 1.0


def test_score_is_capped_at_one():
    order = {
        "goal": "docs",
        "scope": ["skills/docs"],
        "host_id": "h1",
        "mode_request": "readonly",
        "target_harness": "devin",
    }
    bot = {
        "slug": "bot-a",
        "role_desc": "docs",
        "specializations": {
            "skills": ["docs"],
            "domains": ["skills"],
            "harness_prefs": ["devin"],
        },
    }
    lease = {"bot_slug": "bot-a", "host_id": "h1", "scope_path": "skills"}
    assert score_order_for_bot(order, bot, lease=lease) == 1.0


def test_resolve_explicit_harness_is_never_overridden(conn):
    _insert_harness(conn, "devin", status="online")
    spec = {"harness_prefs": ["devin"]}
    assert resolve_target_harness(conn, "h1", spec, "zcode") == "zcode"
    assert resolve_target_harness(conn, "h1", spec, "CustomCase") == "CustomCase"


@pytest.mark.parametrize("requested", [None, "", "   ", "auto", " AUTO "])
def test_resolve_auto_selects_first_healthy_preference(conn, requested):
    _insert_harness(conn, "zcode", status="offline")
    _insert_harness(conn, "devin", status="ready")
    _insert_harness(conn, "botex", status="online")
    spec = {"harness_prefs": ["zcode", "devin", "botex"]}
    assert resolve_target_harness(conn, "h1", spec, requested) == "devin"


@pytest.mark.parametrize("status", ["online", "healthy", "ready", "available", "ok"])
def test_resolve_accepts_all_healthy_status_aliases(conn, status):
    _insert_harness(conn, "custom-mcp", status=status)
    assert resolve_target_harness(conn, "h1", {"harness_prefs": ["custom-mcp"]}) == "custom-mcp"


@pytest.mark.parametrize("status", ["degraded", "offline", "stale", "error"])
def test_resolve_skips_unhealthy_inventory(conn, status):
    _insert_harness(conn, "devin", status=status)
    assert resolve_target_harness(conn, "h1", {"harness_prefs": ["devin"]}) == "botex"


def test_resolve_preserves_preference_order_over_inventory_order(conn):
    _insert_harness(conn, "botex", status="online")
    _insert_harness(conn, "devin", status="online")
    assert resolve_target_harness(conn, "h1", {"harness_prefs": ["devin", "botex"]}) == "devin"


def test_resolve_fallback_is_botex_without_preference_intersection(conn):
    _insert_harness(conn, "botex", status="online")
    _insert_harness(conn, "zcode", status="online")
    assert resolve_target_harness(conn, "h1", {"harness_prefs": []}) == "botex"
    assert resolve_target_harness(conn, "h1", {"harness_prefs": ["missing"]}) == "botex"
    assert resolve_target_harness(conn, "unknown-host", {"harness_prefs": ["botex"]}) == "botex"


def test_resolve_reads_specializations_json_from_bot_row(conn):
    _insert_harness(conn, "devin", status="healthy")
    bot_row = {"specializations_json": json.dumps({"harness_prefs": ["devin"]})}
    assert resolve_target_harness(conn, "h1", bot_row) == "devin"


def test_triage_scores_active_bots_and_resolves_auto_harness(conn):
    _insert_order(
        conn,
        "ord-1",
        goal="docs",
        scope=["skills/docs"],
        workspace_id="ws-a",
        host_id="h1",
        mode_request="readonly",
        target_harness="auto",
    )
    _insert_bot(
        conn,
        "docs-bot",
        spec={
            "skills": ["docs"],
            "harness_prefs": ["devin"],
            "can_modes": ["readonly"],
        },
    )
    _insert_bot(
        conn,
        "paused-bot",
        status="paused",
        spec={"skills": ["docs"], "harness_prefs": ["botex"]},
    )
    _insert_lease(conn, "docs-bot", host_id="h1", scope_path="skills")
    _insert_harness(conn, "devin", status="online")

    triage = triage_order(conn, "ord-1")

    assert triage["order_id"] == "ord-1"
    assert [m["slug"] for m in triage["matches"]] == ["docs-bot"]
    assert triage["matches"][0]["score"] == pytest.approx(1.0)
    assert triage["matches"][0]["unleased"] is False
    assert triage["best"] == "docs-bot"
    assert triage["threshold"] == DEFAULT_TRIAGE_THRESHOLD
    assert triage["resolved_harness"] == "devin"
    assert triage["policy_hint"] == "assign_hold"


def test_triage_policy_hint_uses_default_auto_dispatch_policy(conn):
    _insert_order(
        conn,
        "ord-leased",
        goal="docs",
        scope=["skills/docs"],
        host_id="h1",
        mode_request="readonly",
    )
    _insert_order(
        conn,
        "ord-unleased",
        goal="docs",
        scope=["other/docs"],
        host_id="h1",
        mode_request="readonly",
    )
    _insert_bot(
        conn,
        "bot-a",
        spec={"skills": ["docs"], "auto_dispatch_modes": ["readonly"]},
    )
    _insert_lease(conn, "bot-a", host_id="h1", scope_path="skills")

    leased = triage_order(conn, "ord-leased")
    unleased = triage_order(conn, "ord-unleased")

    assert leased["policy_hint"] == "auto_dispatch"
    assert unleased["policy_hint"] == "assign_hold"


def test_triage_tie_break_is_deterministic(conn):
    _insert_order(conn, "ord-tie", goal="no overlap here", mode_request="readonly")
    same = "2026-01-01T00:00:00+00:00"
    _insert_bot(conn, "zulu", updated_at=same)
    _insert_bot(conn, "alpha", updated_at=same)
    _insert_bot(conn, "beta", updated_at="2025-12-31T00:00:00+00:00")

    triage = triage_order(conn, "ord-tie")

    assert [m["slug"] for m in triage["matches"]] == ["beta", "alpha", "zulu"]
    assert triage["best"] == "beta"
    assert triage["policy_hint"] == "skip"


def test_triage_expired_or_nonintersecting_lease_is_unleased(conn):
    _insert_order(
        conn,
        "ord-lease",
        goal="docs",
        scope=["skills/docs"],
        host_id="h1",
        mode_request="readonly",
    )
    _insert_bot(conn, "bot-a", spec={"skills": ["docs", "tests"]})
    _insert_lease(conn, "bot-a", host_id="h1", scope_path="skills", expires_at=time.time() - 1)
    _insert_lease(
        conn,
        "bot-a",
        host_id="h1",
        scope_path="other",
        lease_key="bot-a:other-lease",
    )

    triage = triage_order(conn, "ord-lease")

    assert triage["matches"][0]["score"] == pytest.approx(0.5)
    assert triage["matches"][0]["unleased"] is True


def test_triage_threshold_boundary_keeps_best_but_changes_policy_hint(conn):
    _insert_order(conn, "ord-threshold", goal="docs", mode_request="readonly")
    _insert_bot(conn, "bot-a", spec={"skills": ["docs", "tests"]})

    at_boundary = triage_order(conn, "ord-threshold", threshold=0.5)
    above_boundary = triage_order(conn, "ord-threshold", threshold=0.500001)

    assert at_boundary["matches"][0]["score"] == pytest.approx(0.5)
    assert at_boundary["best"] == "bot-a"
    assert at_boundary["policy_hint"] == "assign_hold"
    assert above_boundary["best"] == "bot-a"
    assert above_boundary["policy_hint"] == "skip"


def test_triage_empty_registry_and_missing_order_skip(conn):
    _insert_order(conn, "ord-empty", goal="docs", mode_request="readonly")

    empty = triage_order(conn, "ord-empty")
    missing = triage_order(conn, "missing")

    for triage in (empty, missing):
        assert triage["matches"] == []
        assert triage["best"] is None
        assert triage["resolved_harness"] is None
        assert triage["policy_hint"] == "skip"
    assert auto_dispatch_decision(empty, "readonly", {})["action"] == "skip"


def test_triage_legacy_schema_without_specializations_column(legacy_conn):
    _insert_order(legacy_conn, "ord-legacy", goal="docs", mode_request="readonly")
    _insert_bot(legacy_conn, "legacy-bot", role_desc="docs")

    triage = triage_order(legacy_conn, "ord-legacy")

    assert triage["best"] == "legacy-bot"
    assert triage["matches"][0]["score"] == pytest.approx(0.5)


def test_auto_dispatch_allows_exact_threshold_when_all_policy_inputs_allow():
    triage = _triage_result(0.35, unleased=False, threshold=0.35)
    decision = auto_dispatch_decision(
        triage,
        "readonly",
        {"auto_dispatch_modes": ["readonly"]},
    )
    assert decision == {"action": "auto_dispatch", "reason": "policy_allows_auto_dispatch"}


@pytest.mark.parametrize("mode", ["readonly", "plan"])
def test_auto_dispatch_allows_only_readonly_and_plan_modes(mode):
    decision = auto_dispatch_decision(
        _triage_result(0.8),
        mode,
        {"auto_dispatch_modes": [mode]},
    )
    assert decision["action"] == "auto_dispatch"


@pytest.mark.parametrize("mode", ["edit", "destructive", "full", "yolo", "fs_write", "admin", ""])
def test_mutating_or_unknown_modes_never_auto_dispatch(mode):
    decision = auto_dispatch_decision(
        _triage_result(1.0),
        mode,
        {"auto_dispatch_modes": [mode, "readonly", "plan"]},
    )
    assert decision["action"] == "assign_hold"
    assert decision["reason"] == "mutating_mode_requires_human"


def test_auto_dispatch_unleased_bot_holds_by_default_and_can_be_explicitly_allowed():
    spec = {"auto_dispatch_modes": ["readonly"]}
    held = auto_dispatch_decision(_triage_result(0.9, unleased=True), "readonly", spec)
    allowed = auto_dispatch_decision(
        _triage_result(0.9, unleased=True),
        "readonly",
        spec,
        allow_unleased_auto=True,
    )

    assert held == {"action": "assign_hold", "reason": "unleased_bot_requires_hold"}
    assert allowed["action"] == "auto_dispatch"


def test_auto_dispatch_assign_hold_when_bot_does_not_allow_mode():
    decision = auto_dispatch_decision(
        _triage_result(0.9),
        "readonly",
        {"auto_dispatch_modes": ["plan"]},
    )
    assert decision == {"action": "assign_hold", "reason": "mode_not_bot_auto_dispatchable"}


def test_auto_dispatch_skips_below_threshold_or_without_best():
    below = auto_dispatch_decision(
        _triage_result(0.349999, threshold=0.35),
        "readonly",
        {"auto_dispatch_modes": ["readonly"]},
    )
    no_best = auto_dispatch_decision(
        {"matches": [], "best": None, "threshold": 0.35},
        "readonly",
        {"auto_dispatch_modes": ["readonly"]},
    )

    assert below == {"action": "skip", "reason": "below_threshold"}
    assert no_best == {"action": "skip", "reason": "no_matching_bot"}


def test_auto_dispatch_reads_wrapped_specializations_json():
    bot_spec = {"specializations_json": json.dumps({"auto_dispatch_modes": ["readonly"]})}
    decision = auto_dispatch_decision(_triage_result(0.9), "readonly", bot_spec)
    assert decision["action"] == "auto_dispatch"
