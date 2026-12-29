# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Routed-Preflight tests: routing shape, fail-closed validation, resolution,
budget clamping, typed error classes, and cursor semantics (schema v13)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path

import pytest

import botex  # noqa: F401  # legacy alias graft must be installed first
from botex.core import arena_runner, swarm_store
from botex.server import arena_routing
from botex.server import config as server_config


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "swarm_arena_v13.db"
    yield path
    swarm_store.close_swarm_store_dbs()


@pytest.fixture(autouse=True)
def _isolated_swarm_env(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("BOTEX_SWARM_STORE_DB", str(tmp_path / "swarm_store.db"))
    server_config.load_config(reload=True)
    yield
    monkeypatch.delenv("BOTEX_SWARM_STORE_DB", raising=False)
    swarm_store.close_swarm_store_dbs()
    server_config.load_config(reload=True)


# ---------------------------------------------------------------------------
# Shape: normalize_routing / build_routing_input / resolve_speaker_route
# ---------------------------------------------------------------------------


def test_normalize_routing_drops_unknown_keys_and_sanitizes_slugs():
    raw = {
        "default": {"provider": "nvidia", "model": "nem", "evil": "drop-me"},
        "participants": {"Skeptic!!": {"provider": "google"}, "bad slug space": {"model": "x"}},
        "allow_non_zdr": True,
        "unexpected": "dropped",
    }
    out = arena_routing.normalize_routing(raw)
    assert "unexpected" not in out
    assert out["allow_non_zdr"] is True
    assert out["default"] == {"provider": "nvidia", "model": "nem"}
    participants = out.get("participants") or {}
    assert len(participants) <= 2
    for slug, entry in participants.items():
        assert " " not in slug and "!" not in slug
        assert set(entry.keys()) <= {"provider", "model"}


def test_normalize_routing_allow_non_zdr_is_strict_bool():
    assert arena_routing.normalize_routing({"allow_non_zdr": "yes"})["allow_non_zdr"] is False
    assert arena_routing.normalize_routing({"allow_non_zdr": 1})["allow_non_zdr"] is False
    assert arena_routing.normalize_routing({"allow_non_zdr": True})["allow_non_zdr"] is True
    assert arena_routing.normalize_routing(None)["allow_non_zdr"] is False


def test_build_routing_input_conflict_between_toplevel_and_default():
    routing, err = arena_routing.build_routing_input(
        provider="nvidia",
        routing={"default": {"provider": "google"}},
    )
    assert routing is None and err == "ARENA_ROUTING_CONFLICT"


def test_build_routing_input_toplevel_maps_into_default():
    routing, err = arena_routing.build_routing_input(provider="nvidia", model="nem")
    assert err is None
    assert routing["default"] == {"provider": "nvidia", "model": "nem"}


def test_resolve_speaker_route_precedence_chain():
    routing = {
        "default": {"provider": "nvidia", "model": "nem"},
        "participants": {
            "skeptic": {"provider": "google", "model": "gemini"},
            "pragma": {"provider": "groq"},
        },
        "allow_non_zdr": False,
    }
    # Full override wins outright.
    assert arena_routing.resolve_speaker_route(routing, "skeptic", {}) == ("google", "gemini")
    # Participant provider override blocks cross-provider model leak: the
    # nvidia default model must NOT follow the groq override.
    assert arena_routing.resolve_speaker_route(routing, "pragma", {}) == ("groq", "")
    # No override: default pair applies.
    assert arena_routing.resolve_speaker_route(routing, "architect", {}) == ("nvidia", "nem")
    # Server config is the last fallback before empty.
    assert arena_routing.resolve_speaker_route({}, "architect", {"provider": "ollama"}) == (
        "ollama",
        "",
    )
    assert arena_routing.resolve_speaker_route({}, "architect", {}) == ("", "")


# ---------------------------------------------------------------------------
# Validation matrix (validate_arena_routing)
# ---------------------------------------------------------------------------


def test_validate_zero_param_without_any_provider_fails_config():
    routing, _ = arena_routing.build_routing_input()
    verdict = arena_routing.validate_arena_routing(routing, ["bot-a"], budget_usd=0.5)
    assert verdict["ok"] is False
    assert verdict["error"] == "ARENA_NO_PROVIDER"
    assert verdict["error_class"] == "config"


def test_validate_unconfigured_provider_fails_config():
    routing, _ = arena_routing.build_routing_input(provider="no-such-provider-xyz")
    verdict = arena_routing.validate_arena_routing(routing, ["bot-a"], budget_usd=0.5)
    assert verdict["ok"] is False
    assert verdict["error"] == "ARENA_PROVIDER_UNCONFIGURED"
    assert verdict["error_class"] == "config"


def test_validate_unknown_participant_route_slug_rejected():
    routing, _ = arena_routing.build_routing_input(
        routing={
            "default": {"provider": "openrouter-free"},
            "participants": {"ghost-slug": {"provider": "nvidia"}},
        }
    )
    verdict = arena_routing.validate_arena_routing(routing, ["bot-a", "bot-b"], budget_usd=0.5)
    assert verdict["ok"] is False
    assert verdict["error"] == "ARENA_UNKNOWN_PARTICIPANT_ROUTE"
    assert verdict["error_class"] == "config"
    assert "ghost-slug" in verdict.get("slugs", [])


def test_validate_free_only_empty_model_fails_closed():
    routing, _ = arena_routing.build_routing_input(provider="openrouter-free")
    verdict = arena_routing.validate_arena_routing(routing, ["bot-a"], budget_usd=0.0)
    assert verdict["ok"] is False
    assert verdict["error"] == "ARENA_PAID_PROVIDER_DISALLOWED"
    assert verdict["error_class"] == "policy"


def test_validate_free_only_unknown_cost_class_fails_closed():
    routing, _ = arena_routing.build_routing_input(
        provider="openrouter-free", model="definitely-not-in-catalog-xyz"
    )
    verdict = arena_routing.validate_arena_routing(routing, ["bot-a"], budget_usd=0.0)
    assert verdict["ok"] is False
    assert verdict["error"] == "ARENA_PAID_PROVIDER_DISALLOWED"
    assert verdict["error_class"] == "policy"


def test_validate_free_only_verified_free_passes(monkeypatch):
    monkeypatch.setattr(server_config, "_catalog_cost_class", lambda p, m: "free")
    routing, _ = arena_routing.build_routing_input(
        provider="openrouter-free", model="verified-free-model"
    )
    verdict = arena_routing.validate_arena_routing(routing, ["bot-a"], budget_usd=0.0)
    assert verdict["ok"] is True


def test_validate_free_only_catalog_paid_rejected(monkeypatch):
    monkeypatch.setattr(server_config, "_catalog_cost_class", lambda p, m: "paid")
    routing, _ = arena_routing.build_routing_input(provider="openrouter-free", model="paid-model")
    verdict = arena_routing.validate_arena_routing(routing, ["bot-a"], budget_usd=0.0)
    assert verdict["ok"] is False
    assert verdict["error"] == "ARENA_PAID_PROVIDER_DISALLOWED"


def test_validate_paid_allowed_skips_free_verification():
    # Unknown model + budget > 0: free verification never runs.
    routing, _ = arena_routing.build_routing_input(
        provider="openrouter-free", model="anything-goes"
    )
    verdict = arena_routing.validate_arena_routing(routing, ["bot-a"], budget_usd=0.5)
    assert verdict["ok"] is True


def test_validate_zdr_blocked_free_suffix_model(monkeypatch):
    # Fabricate a provider config enforcing ZDR: ':free' models are denied.
    real_resolve = server_config.resolve_provider

    def fake_resolve(name=""):
        if name == "zdr-strict":
            return "zdr-strict", {"zdr": {"enabled": True}}
        return real_resolve(name)

    monkeypatch.setattr(server_config, "resolve_provider", fake_resolve)
    routing = {
        "default": {"provider": "zdr-strict", "model": "vendor/x:free"},
        "allow_non_zdr": False,
    }
    verdict = arena_routing.validate_arena_routing(routing, ["bot-a"], budget_usd=0.5)
    assert verdict["ok"] is False
    assert verdict["error"] == "ARENA_ZDR_BLOCKED"
    assert verdict["error_class"] == "policy"


def test_validate_zdr_relaxed_by_allow_non_zdr(monkeypatch):
    real_resolve = server_config.resolve_provider

    def fake_resolve(name=""):
        if name == "zdr-strict":
            return "zdr-strict", {"zdr": {"enabled": True}}
        return real_resolve(name)

    monkeypatch.setattr(server_config, "resolve_provider", fake_resolve)
    routing = {
        "default": {"provider": "zdr-strict", "model": "vendor/x:free"},
        "allow_non_zdr": True,
    }
    verdict = arena_routing.validate_arena_routing(routing, ["bot-a"], budget_usd=0.5)
    assert verdict["ok"] is True


def test_validate_speaker_scoped_dispatch_only_checks_that_speaker():
    # A broken route on a DIFFERENT participant must not block this speaker's
    # dispatch-time validation.
    routing = {
        "default": {"provider": "openrouter-free"},
        "participants": {
            "bot-b": {"provider": "no-such-provider-xyz"},
        },
        "allow_non_zdr": False,
    }
    verdict = arena_routing.validate_arena_routing(
        routing, ["bot-a", "bot-b"], budget_usd=0.5, speaker="bot-a"
    )
    assert verdict["ok"] is True
    verdict_bad = arena_routing.validate_arena_routing(
        routing, ["bot-a", "bot-b"], budget_usd=0.5, speaker="bot-b"
    )
    assert verdict_bad["ok"] is False
    assert verdict_bad["error"] == "ARENA_PROVIDER_UNCONFIGURED"


# ---------------------------------------------------------------------------
# Budget clamping + failure classification
# ---------------------------------------------------------------------------


def test_clamp_turn_budget_matrix():
    clamp = arena_routing.clamp_turn_budget
    # Free-only arenas: belt-and-braces cap, never zero.
    assert clamp(session_budget_usd=0.0, session_spent_usd=0.0, cfg_turn_budget_usd=0.10) == 0.01
    # Paid: remaining smaller than cfg cap clamps to remaining.
    assert clamp(session_budget_usd=0.02, session_spent_usd=0.0, cfg_turn_budget_usd=0.10) == 0.02
    # Paid: cfg cap smaller than remaining clamps to cfg cap.
    assert clamp(session_budget_usd=1.0, session_spent_usd=0.0, cfg_turn_budget_usd=0.10) == 0.10
    # Partially spent: remaining governs.
    assert clamp(session_budget_usd=0.05, session_spent_usd=0.04, cfg_turn_budget_usd=0.10) < 0.011
    # Exhausted: None sentinel — never dispatch, never pass 0.0 downstream.
    assert clamp(session_budget_usd=0.02, session_spent_usd=0.02, cfg_turn_budget_usd=0.10) is None
    assert clamp(session_budget_usd=0.02, session_spent_usd=0.05, cfg_turn_budget_usd=0.10) is None
    # Every non-None result is strictly positive (0.0 == unlimited downstream).
    for budget, spent in ((0.0, 0.0), (0.5, 0.0), (0.5, 0.3), (0.0002, 0.0)):
        out = clamp(session_budget_usd=budget, session_spent_usd=spent, cfg_turn_budget_usd=0.10)
        assert out is None or out > 0.0


def test_classify_execution_failure_auth_is_config():
    assert arena_routing.classify_execution_failure({"error": "HTTP 401 unauthorized"}) == "config"
    assert (
        arena_routing.classify_execution_failure({"message": "Invalid API key provided"})
        == "config"
    )
    assert (
        arena_routing.classify_execution_failure({"status": "FAILED", "error": "HTTP 403"})
        == "config"
    )


def test_classify_execution_failure_flakiness_is_transient():
    assert arena_routing.classify_execution_failure({"error": "HTTP 429 rate limit"}) == "transient"
    assert arena_routing.classify_execution_failure({"error": "timeout after 30s"}) == "transient"
    assert arena_routing.classify_execution_failure({}) == "transient"


# ---------------------------------------------------------------------------
# Store layer: schema v13 migration + routing roundtrip
# ---------------------------------------------------------------------------


def test_schema_v13_routing_json_column_and_roundtrip(db_path):
    conn = swarm_store.get_swarm_store_conn(db_path)
    assert conn.execute("PRAGMA user_version;").fetchone()[0] == 15
    cols = {
        str(r["name"] if isinstance(r, sqlite3.Row) else r[1])
        for r in conn.execute("PRAGMA table_info(arena_sessions);").fetchall()
    }
    assert "routing_json" in cols

    res = swarm_store.create_channel(
        "v13-chan", "V13", topic="t", participants=["a"], db_path=db_path
    )
    assert res["ok"] is True
    routing = {"default": {"provider": "nvidia", "model": "nem"}, "allow_non_zdr": False}
    created = swarm_store.create_arena_session(
        "v13-chan",
        "objective",
        participants=["a"],
        routing_json=json.dumps(routing),
        db_path=db_path,
    )
    assert created["ok"] is True, created
    assert created["routing"]["default"]["provider"] == "nvidia"
    got = swarm_store.get_arena_session(created["arena_id"], db_path=db_path)
    assert got["routing"] == routing


def test_schema_v13_default_empty_routing_roundtrip(db_path):
    res = swarm_store.create_channel(
        "v13-empty", "V13e", topic="t", participants=["a"], db_path=db_path
    )
    assert res["ok"] is True
    created = swarm_store.create_arena_session(
        "v13-empty", "objective", participants=["a"], db_path=db_path
    )
    assert created["ok"] is True
    got = swarm_store.get_arena_session(created["arena_id"], db_path=db_path)
    assert got["routing"] == {}


def test_create_arena_rejects_corrupt_routing_json(db_path):
    res = swarm_store.create_channel(
        "v13-bad", "V13b", topic="t", participants=["a"], db_path=db_path
    )
    assert res["ok"] is True
    created = swarm_store.create_arena_session(
        "v13-bad",
        "objective",
        participants=["a"],
        routing_json="definitely not json",
        db_path=db_path,
    )
    assert created["ok"] is False
    assert created["error"] == "INVALID_ROUTING"


def test_migrate_v12_to_v13_adds_routing_column(tmp_path):
    # Build a v12-shaped arena_sessions table by hand, then migrate.
    raw = tmp_path / "v12.db"
    conn = sqlite3.connect(str(raw))
    conn.row_factory = sqlite3.Row
    conn.executescript(swarm_store._SCHEMA_V12_SQL)
    conn.execute("PRAGMA user_version = 12;")
    conn.commit()
    swarm_store.migrate_swarm_store(conn)
    assert conn.execute("PRAGMA user_version;").fetchone()[0] == 15
    cols = {
        str(r["name"] if isinstance(r, sqlite3.Row) else r[1])
        for r in conn.execute("PRAGMA table_info(arena_sessions);").fetchall()
    }
    assert "routing_json" in cols
    # Idempotent: second migration is a no-op.
    swarm_store.migrate_swarm_store(conn)
    assert conn.execute("PRAGMA user_version;").fetchone()[0] == 15
    conn.close()


# ---------------------------------------------------------------------------
# Runner: typed error classes + cursor semantics
# ---------------------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.t = time.time()
        self.slept: list[float] = []

    def now(self) -> float:
        return self.t

    async def sleep(self, s: float) -> None:
        val = max(0.0, float(s))
        self.slept.append(val)
        self.t += val


def _mk_channel(db_path, cid="arena-v13", participants=("bot-a", "bot-b")):
    res = swarm_store.create_channel(
        cid, f"Room {cid}", topic="arena", participants=list(participants), db_path=db_path
    )
    assert res["ok"] is True
    return cid


def _mk_session(db_path, cid, participants):
    res = swarm_store.create_arena_session(
        cid, "verdict", participants=list(participants), db_path=db_path
    )
    assert res["ok"] is True, res
    return res


def _runner_for(db_path, dispatch):
    clock = _Clock()
    runner = arena_runner.ArenaRunner(
        db_path=db_path,
        dispatch_turn_fn=dispatch,
        sleep_fn=clock.sleep,
        now_fn=clock.now,
    )
    return runner, clock


def test_runner_config_error_one_strike_misconfigured(db_path):
    cid = _mk_channel(db_path)
    session = _mk_session(db_path, cid, ["bot-a", "bot-b"])

    async def _config_fail(ctx):
        return {"ok": False, "status": "NO_PROVIDER", "error_class": "config"}

    runner, _clock = _runner_for(db_path, _config_fail)
    result = asyncio.run(runner.advance_session(session["arena_id"]))
    assert result["action"] == "stopped"
    final = swarm_store.get_arena_session(session["arena_id"], db_path=db_path)
    assert final["status"] == "failed"
    assert final["stop_reason"] == "misconfigured"
    # 1-strike: exactly ONE turn burned, consecutive_failures irrelevant.
    turns = swarm_store.list_arena_turns(session["arena_id"], db_path=db_path)
    assert len(turns) == 1


def test_runner_policy_error_one_strike_policy_blocked(db_path):
    cid = _mk_channel(db_path)
    session = _mk_session(db_path, cid, ["bot-a", "bot-b"])

    async def _policy_fail(ctx):
        return {"ok": False, "status": "ZDR_BLOCKED", "error_class": "policy"}

    runner, _clock = _runner_for(db_path, _policy_fail)
    result = asyncio.run(runner.advance_session(session["arena_id"]))
    assert result["action"] == "stopped"
    final = swarm_store.get_arena_session(session["arena_id"], db_path=db_path)
    assert final["status"] == "failed"
    assert final["stop_reason"] == "policy_blocked"
    turns = swarm_store.list_arena_turns(session["arena_id"], db_path=db_path)
    assert len(turns) == 1


def test_runner_transient_errors_need_three_strikes(db_path):
    cid = _mk_channel(db_path)
    session = _mk_session(db_path, cid, ["bot-a", "bot-b"])

    async def _flaky(ctx):
        return {"ok": False, "status": "DISPATCH_ERROR", "error_class": "transient"}

    runner, _clock = _runner_for(db_path, _flaky)
    result = asyncio.run(runner.advance_session(session["arena_id"]))
    assert result["action"] == "stopped"
    final = swarm_store.get_arena_session(session["arena_id"], db_path=db_path)
    assert final["status"] == "failed"
    assert final["stop_reason"] == "provider_failures"
    turns = swarm_store.list_arena_turns(session["arena_id"], db_path=db_path)
    assert len(turns) == 3


def test_runner_missing_error_class_defaults_to_transient(db_path):
    cid = _mk_channel(db_path)
    session = _mk_session(db_path, cid, ["bot-a", "bot-b"])

    async def _untyped(ctx):
        return {"ok": False, "status": "FAILED"}

    runner, _clock = _runner_for(db_path, _untyped)
    asyncio.run(runner.advance_session(session["arena_id"]))
    final = swarm_store.get_arena_session(session["arena_id"], db_path=db_path)
    # Untyped failures are transient: NOT a 1-strike stop after turn one.
    assert final["stop_reason"] == "provider_failures"
    assert len(swarm_store.list_arena_turns(session["arena_id"], db_path=db_path)) == 3


def test_runner_cursor_not_advanced_on_failed_turn(db_path):
    cid = _mk_channel(db_path)
    session = _mk_session(db_path, cid, ["bot-a", "bot-b"])
    # Seed a channel message so the cursor would advance if consumed.
    post = swarm_store.post_channel_message(cid, "bot-a", "seed message", db_path=db_path)
    assert post["ok"] is True

    async def _flaky_once(ctx):
        return {"ok": False, "status": "DISPATCH_ERROR", "error_class": "transient"}

    runner, _clock = _runner_for(db_path, _flaky_once)
    asyncio.run(runner.advance_session(session["arena_id"]))
    mid = swarm_store.get_arena_session(session["arena_id"], db_path=db_path)
    # Cursor must remain at 0 — the delta messages are NOT consumed by failures.
    assert int(mid["last_cursor_seq"]) == 0


def test_runner_cursor_advanced_on_successful_turn(db_path):
    cid = _mk_channel(db_path)
    session = _mk_session(db_path, cid, ["bot-a", "bot-b"])
    post = swarm_store.post_channel_message(cid, "bot-a", "seed message", db_path=db_path)
    assert post["ok"] is True

    async def _ok_once(ctx):
        return {"ok": True, "task_id": "t1", "message_id": "cm_x", "cost_usd": 0.0}

    runner, _clock = _runner_for(db_path, _ok_once)
    asyncio.run(runner.advance_session(session["arena_id"]))
    final = swarm_store.get_arena_session(session["arena_id"], db_path=db_path)
    assert int(final["last_cursor_seq"]) >= 1


# ---------------------------------------------------------------------------
# Dispatch-level integration (_arena_dispatch_turn, hermetic worker stub)
# ---------------------------------------------------------------------------


def _cloud_channel_and_session(monkeypatch, *, routing=None, budget=0.5):
    """Create a channel + arena in the isolated default store (server_cloud
    dispatch reads the default path, not the tmp db_path fixture)."""
    from botex.core import swarm_store as store

    res = store.create_channel("disp-chan", "D", topic="t", participants=["bot-a", "bot-b"])
    assert res["ok"] is True, res
    created = store.create_arena_session(
        "disp-chan",
        "objective",
        participants=["bot-a", "bot-b"],
        budget_usd=budget,
        routing_json=json.dumps(routing or {}),
    )
    assert created["ok"] is True, created
    return created


def _turn_ctx(session, speaker="bot-a"):
    return {
        "arena_id": session["arena_id"],
        "channel_id": "disp-chan",
        "sender_slug": speaker,
        "round_idx": 0,
        "turn_id": "at_test",
        "cursor_seq": 0,
        "prompt": "test prompt",
    }


def test_dispatch_validation_failure_returns_before_task_machinery():
    # Mid-arena drift: provider was yanked from config AFTER the arena was
    # created — the store row still names it, validation must refuse the turn.
    from botex.server import server_cloud

    session = _cloud_channel_and_session(
        None,
        routing={"default": {"provider": "no-such-provider-xyz"}, "allow_non_zdr": False},
    )
    out = asyncio.run(server_cloud._arena_dispatch_turn(_turn_ctx(session)))
    assert out["ok"] is False
    assert out["error_class"] == "config"
    assert out["status"] == "ARENA_PROVIDER_UNCONFIGURED"
    assert out["task_id"] == ""


def test_dispatch_free_yank_mid_arena_policy_blocked(monkeypatch):
    from botex.server import server_cloud

    monkeypatch.setattr(server_config, "_catalog_cost_class", lambda p, m: "free")
    session = _cloud_channel_and_session(
        None,
        routing={
            "default": {"provider": "openrouter-free", "model": "test-free-model"},
            "allow_non_zdr": False,
        },
        budget=0.0,
    )
    # The model is yanked from the free tier mid-arena.
    monkeypatch.setattr(server_config, "_catalog_cost_class", lambda p, m: "paid")
    out = asyncio.run(server_cloud._arena_dispatch_turn(_turn_ctx(session)))
    assert out["ok"] is False
    assert out["error_class"] == "policy"
    assert out["status"] == "ARENA_PAID_PROVIDER_DISALLOWED"


def test_dispatch_happy_path_resolution_and_budget_forwarded(monkeypatch):
    from botex.server import server_cloud

    captured = {}

    async def _fake_worker(task_id, req):
        captured["provider"] = req.provider
        captured["model"] = req.model
        captured["budget_limit_usd"] = req.budget_limit_usd
        captured["allow_non_zdr"] = req.allow_non_zdr
        entry = server_cloud._TASKS.get(task_id)
        if entry is not None:
            entry["result_data"] = {"ok": True, "status": "DONE", "cost_usd": 0.0}
        # The worker posts its turn reply to the channel as the speaker.
        from botex.core import swarm_store as store

        store.post_channel_message("disp-chan", "bot-b", "reply text")

    monkeypatch.setattr(server_cloud, "_run_task_worker", _fake_worker)
    session = _cloud_channel_and_session(
        None,
        routing={
            "default": {"provider": "openrouter-free"},
            "participants": {"bot-b": {"provider": "nvidia", "model": "nemotron"}},
            "allow_non_zdr": True,
        },
        budget=0.02,
    )
    out = asyncio.run(server_cloud._arena_dispatch_turn(_turn_ctx(session, speaker="bot-b")))
    assert out["ok"] is True, out
    # Per-participant override resolved: nvidia/nemotron, not the default.
    assert captured["provider"] == "nvidia"
    assert captured["model"] == "nemotron"
    # $0.02 session budget clamps the turn cap below the 0.10 config default.
    assert 0.0 < captured["budget_limit_usd"] <= 0.02
    # routing.allow_non_zdr forwarded into the task request.
    assert captured["allow_non_zdr"] is True
    assert out["message_id"]


def test_dispatch_free_arena_turn_cap_is_positive_belt_and_braces(monkeypatch):
    from botex.server import server_cloud

    captured = {}

    async def _fake_worker(task_id, req):
        captured["budget_limit_usd"] = req.budget_limit_usd
        entry = server_cloud._TASKS.get(task_id)
        if entry is not None:
            entry["result_data"] = {"ok": True, "status": "DONE", "cost_usd": 0.0}
        from botex.core import swarm_store as store

        store.post_channel_message("disp-chan", "bot-a", "reply text")

    monkeypatch.setattr(server_cloud, "_run_task_worker", _fake_worker)
    monkeypatch.setattr(server_config, "_catalog_cost_class", lambda p, m: "free")
    session = _cloud_channel_and_session(
        None,
        routing={
            "default": {"provider": "openrouter-free", "model": "test-free-model"},
            "allow_non_zdr": False,
        },
        budget=0.0,
    )
    out = asyncio.run(server_cloud._arena_dispatch_turn(_turn_ctx(session)))
    assert out["ok"] is True, out
    # Free-only arena: strictly positive cap (0.0 downstream means UNLIMITED).
    assert captured["budget_limit_usd"] == arena_routing.ARENA_FREE_TURN_CAP_USD


def test_dispatch_auth_failure_classified_config(monkeypatch):
    from botex.server import server_cloud

    async def _fake_worker(task_id, req):
        entry = server_cloud._TASKS.get(task_id)
        if entry is not None:
            entry["result_data"] = {
                "ok": False,
                "status": "FAILED",
                "error": "HTTP 401 Unauthorized",
                "cost_usd": 0.0,
            }

    monkeypatch.setattr(server_cloud, "_run_task_worker", _fake_worker)
    session = _cloud_channel_and_session(
        None,
        routing={"default": {"provider": "openrouter-free"}, "allow_non_zdr": False},
    )
    out = asyncio.run(server_cloud._arena_dispatch_turn(_turn_ctx(session)))
    assert out["ok"] is False
    assert out["error_class"] == "config"


def test_dispatch_flaky_failure_classified_transient(monkeypatch):
    from botex.server import server_cloud

    async def _fake_worker(task_id, req):
        entry = server_cloud._TASKS.get(task_id)
        if entry is not None:
            entry["result_data"] = {
                "ok": False,
                "status": "FAILED",
                "error": "HTTP 429 rate limited",
                "cost_usd": 0.0,
            }

    monkeypatch.setattr(server_cloud, "_run_task_worker", _fake_worker)
    session = _cloud_channel_and_session(
        None,
        routing={"default": {"provider": "openrouter-free"}, "allow_non_zdr": False},
    )
    out = asyncio.run(server_cloud._arena_dispatch_turn(_turn_ctx(session)))
    assert out["ok"] is False
    assert out["error_class"] == "transient"


# ---------------------------------------------------------------------------
# Swarm-review follow-up regression tests (PR #282 triage)
# ---------------------------------------------------------------------------


def test_create_arena_rejects_oversized_routing_instead_of_truncating(db_path):
    """H1: silent truncation corrupted the JSON into a divergent persisted
    copy; the store now refuses oversized payloads fail-fast."""
    res = swarm_store.create_channel("arena-big", "arena-big", created_by="t", db_path=db_path)
    assert res["ok"] is True
    big_routing = {
        "default": {"provider": "nvidia", "model": "nem"},
        "participants": {
            ("slug%02d" % i) + "x" * 40: {"provider": "p" * 128, "model": "m" * 128}
            for i in range(12)
        },
    }
    payload = json.dumps(big_routing, ensure_ascii=False)
    assert len(payload) > 4096
    created = swarm_store.create_arena_session(
        "arena-big",
        "objective",
        participants=[("slug%02d" % i) + "x" * 40 for i in range(12)],
        routing_json=payload,
        db_path=db_path,
    )
    assert created["ok"] is False
    assert created["error"] == "ROUTING_TOO_LARGE"


def test_create_arena_rejects_non_finite_budget(db_path):
    """H2 hardening: nan/inf must fail fast at the persistence boundary — they
    used to slip past the negative check (nan comparisons are False)."""
    res = swarm_store.create_channel("arena-nan", "arena-nan", created_by="t", db_path=db_path)
    assert res["ok"] is True
    for bad in (float("nan"), float("inf"), float("-inf")):
        created = swarm_store.create_arena_session(
            "arena-nan",
            "objective",
            participants=["a", "b"],
            budget_usd=bad,
            db_path=db_path,
        )
        assert created["ok"] is False
        assert created["error"] == "INVALID_BUDGET"


def test_classify_numeric_markers_need_word_boundaries():
    """H5 tightening: 'error at line 1401' is not an auth failure."""
    assert (
        arena_routing.classify_execution_failure({"error": "compile error at line 1401 column 2"})
        == "transient"
    )
    assert arena_routing.classify_execution_failure({"error": "HTTP 401 from provider"}) == "config"
    assert arena_routing.classify_execution_failure({"error": "status 403"}) == "config"


def test_classify_model_not_found_is_config():
    """A mistyped model surfaces only at runtime; it is deterministic operator
    wiring, never provider flakiness — must not burn three transient strikes."""
    assert (
        arena_routing.classify_execution_failure({"error": "Error code: 404 - model not found"})
        == "config"
    )
    assert (
        arena_routing.classify_execution_failure({"message": "No such model: gpt-imaginary-9"})
        == "config"
    )
    assert (
        arena_routing.classify_execution_failure({"error": "rate limit reached, retry in 30s"})
        == "transient"
    )


# ---------------------------------------------------------------------------
# Schema v14 error surfacing + extend preflight (arena zombie-death echo fix)
# ---------------------------------------------------------------------------


def test_turn_error_fields_roundtrip(db_path):
    """v14: typed failure detail persists on the turn row so a dead arena is
    diagnosable from the status API alone."""
    res = swarm_store.create_channel("err-chan", "ErrChan", created_by="t", db_path=db_path)
    assert res["ok"] is True
    created = swarm_store.create_arena_session(
        "err-chan", "objective", participants=["a", "b"], db_path=db_path
    )
    assert created["ok"] is True
    arena_id = created["arena_id"]
    rec = swarm_store.record_arena_turn(arena_id, 0, "a", status="dispatched", db_path=db_path)
    assert rec["ok"] is True
    upd = swarm_store.record_arena_turn(
        arena_id,
        0,
        "a",
        turn_id=rec["turn_id"],
        status="failed",
        error_code="ARENA_PAID_PROVIDER_DISALLOWED",
        error_detail="speaker 'a' openrouter-free/google/gemma-4-31b-it:free: model is not verified catalog-free",
        db_path=db_path,
    )
    assert upd["ok"] is True
    turns = swarm_store.list_arena_turns(arena_id, db_path=db_path)
    assert len(turns) == 1
    assert turns[0]["error_code"] == "ARENA_PAID_PROVIDER_DISALLOWED"
    assert "gemma-4-31b-it:free" in turns[0]["error_detail"]


def test_migrate_v13_to_v14_adds_error_columns(db_path):
    conn = swarm_store.get_swarm_store_conn(db_path)
    cols = {
        str(r["name"] if isinstance(r, sqlite3.Row) else r[1])
        for r in conn.execute("PRAGMA table_info(arena_turns);").fetchall()
    }
    assert "error_code" in cols
    assert "error_detail" in cols


def test_validate_arena_resume_delegates_to_routing_validation(db_path):
    """The extend preflight must evaluate the persisted routing with the
    session budget — a yanked free model makes it refuse before resuming."""
    res = swarm_store.create_channel("pre-chan", "PreChan", created_by="t", db_path=db_path)
    assert res["ok"] is True
    routing = {
        "participants": {
            "a": {"provider": "openrouter-free", "model": "definitely/not-a-real-model:free"},
            "b": {"provider": "openrouter-free", "model": "also/not-real:free"},
        }
    }
    created = swarm_store.create_arena_session(
        "pre-chan",
        "objective",
        participants=["a", "b"],
        budget_usd=0.0,
        routing_json=json.dumps(routing),
        db_path=db_path,
    )
    assert created["ok"] is True
    session = swarm_store.get_arena_session(created["arena_id"], db_path=db_path)
    verdict = arena_routing.validate_arena_resume(session)
    assert verdict["ok"] is False
    assert verdict["error"] == "ARENA_PAID_PROVIDER_DISALLOWED"
    assert verdict.get("detail")
    assert "speaker" in verdict["detail"] or "route" in verdict["detail"]


def test_validation_detail_carries_speaker_route_and_reason():
    """Operator-facing detail composes speaker, route, reason, and code."""
    routing = {
        "participants": {
            "a": {"provider": "openrouter-free", "model": "x/y:free"},
            "b": {"provider": "openrouter-free", "model": "x/y:free"},
        }
    }
    verdict = arena_routing.validate_arena_routing(routing, ["a", "b"], budget_usd=0.0, speaker="a")
    assert verdict["ok"] is False
    detail = verdict.get("detail") or ""
    assert "a" in detail
    assert "ARENA_PAID_PROVIDER_DISALLOWED" in detail
    assert "catalog-free" in detail


def test_validation_detail_strips_control_characters():
    """Review PR283 H1: a crafted provider/model name must not smuggle ANSI
    escapes or newline log-forgery into the persisted operator-facing detail."""
    verdict = arena_routing.validate_arena_routing(
        {"participants": {"a": {"provider": "bad\x1b[31m-provider", "model": "x/y\nforged:free"}}},
        ["a"],
        budget_usd=0.0,
        speaker="a",
    )
    assert verdict["ok"] is False
    detail = verdict.get("detail") or ""
    assert "\x1b" not in detail and "\n" not in detail
    assert "bad[31m-provider" in detail
