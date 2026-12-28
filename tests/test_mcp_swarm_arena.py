# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Tests for the caller-facing `swarm_arena` MCP tool in server.py (Plan 153)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

import botex  # noqa: F401  # legacy alias graft must be installed first
import server as botex_server
from botex.core import swarm_store
from botex.server import config as server_config
from botex.server import server_cloud


@pytest.fixture(autouse=True)
def _isolated_swarm_env(monkeypatch, tmp_path: Path):
    """Redirect the swarm store into the pytest tmp tree."""
    monkeypatch.setenv("BOTEX_SWARM_STORE_DB", str(tmp_path / "swarm_store.db"))
    server_config.load_config(reload=True)
    yield
    monkeypatch.delenv("BOTEX_SWARM_STORE_DB", raising=False)
    swarm_store.close_swarm_store_dbs()
    server_config.load_config(reload=True)


@pytest.fixture(autouse=True)
def _stub_cloud_fanout(monkeypatch):
    """Neutralize the runner wake + WS broadcast; record invocations instead."""
    calls: dict[str, list] = {"tick": [], "broadcast": []}
    monkeypatch.setattr(server_cloud, "_spawn_arena_tick", lambda cid: calls["tick"].append(cid))
    monkeypatch.setattr(
        server_cloud,
        "_broadcast_arena_update",
        lambda session: calls["broadcast"].append(session),
    )
    return calls


@pytest.fixture(autouse=True)
def _stub_free_catalog(monkeypatch):
    """Verify every model as catalog-free — free-only validation paths stay
    hermetic (the offline catalog cache is environment-dependent)."""
    monkeypatch.setattr(server_config, "_catalog_cost_class", lambda p, m: "free")


def _create_channel(channel_id: str = "arena_mcp", participants=None) -> dict:
    return asyncio.run(
        botex_server.swarm_channel_create(
            channel_id,
            "Arena MCP Room",
            topic="arena tests",
            participants=participants or ["bot-a", "bot-b"],
        )
    )


def _start(channel_id: str = "arena_mcp", **kwargs) -> dict:
    # Routed-Preflight: validation requires an explicit configured provider;
    # budget_usd=0.5 keeps the paid-allowed path catalog-independent. Tests
    # exercising the free-only invariant override both via kwargs.
    args = {
        "objective": "reach a verdict",
        "participants": ["bot-a", "bot-b"],
        "provider": "openrouter-free",
        "model": "test-free-model",
        "budget_usd": 0.5,
    }
    args.update(kwargs)
    return asyncio.run(botex_server.swarm_arena("start", channel_id, **args))


def test_start_creates_running_session_with_free_only_budget_default(_stub_cloud_fanout):
    # Free-only validation passes via the autouse hermetic catalog stub.
    assert _create_channel()["ok"] is True
    # Call the tool directly with NO budget_usd — the true default path.
    res = asyncio.run(
        botex_server.swarm_arena(
            "start",
            "arena_mcp",
            objective="reach a verdict",
            participants=["bot-a", "bot-b"],
            provider="openrouter-free",
            model="test-free-model",
        )
    )
    assert res["ok"] is True, res
    assert res["status"] == "running"
    # Plan 153 hard invariant: never silently default to paid spend.
    assert float(res["budget_usd"]) == 0.0
    assert res["max_rounds"] == 3
    assert _stub_cloud_fanout["tick"] == ["arena_mcp"]
    assert len(_stub_cloud_fanout["broadcast"]) == 1


def test_start_duplicate_running_session_rejected():
    assert _create_channel()["ok"] is True
    first = _start()
    assert first["ok"] is True
    dup = _start()
    assert dup["ok"] is False
    assert dup["error"] == "ARENA_ALREADY_RUNNING"


def test_start_on_missing_channel_returns_not_found():
    res = _start("no_such_channel")
    assert res["ok"] is False
    assert res["error"] == "CHANNEL_NOT_FOUND"


def test_status_returns_arena_and_turn_ledger():
    assert _create_channel()["ok"] is True
    started = _start()
    assert started["ok"] is True

    res = asyncio.run(botex_server.swarm_arena("status", "arena_mcp"))
    assert res["ok"] is True
    assert res["arena"]["arena_id"] == started["arena_id"]
    assert res["arena"]["participants"] == ["bot-a", "bot-b"]
    assert res["turns"] == []
    assert res["count"] == 0


def test_status_without_session_returns_not_found():
    assert _create_channel()["ok"] is True
    res = asyncio.run(botex_server.swarm_arena("status", "arena_mcp"))
    assert res["ok"] is False
    assert res["error"] == "ARENA_NOT_FOUND"


def test_cancel_running_session_then_refuses_second_cancel(_stub_cloud_fanout):
    assert _create_channel()["ok"] is True
    assert _start()["ok"] is True

    res = asyncio.run(botex_server.swarm_arena("cancel", "arena_mcp"))
    assert res["ok"] is True
    assert res["arena"]["status"] == "cancelled"
    assert res["arena"]["stop_reason"] == "operator_cancelled"
    assert _stub_cloud_fanout["broadcast"], "cancel should fan out the state change"

    again = asyncio.run(botex_server.swarm_arena("cancel", "arena_mcp"))
    assert again["ok"] is False
    assert again["error"] == "ARENA_NOT_RUNNING"


def test_extend_bumps_rounds_and_caps_at_five():
    assert _create_channel()["ok"] is True
    assert _start()["ok"] is True

    res = asyncio.run(botex_server.swarm_arena("extend", "arena_mcp", delta_rounds=2))
    assert res["ok"] is True
    assert res["max_rounds"] == 5
    assert res["arena"]["max_rounds"] == 5

    capped = asyncio.run(botex_server.swarm_arena("extend", "arena_mcp", delta_rounds=2))
    assert capped["ok"] is False
    assert capped["error"] == "ARENA_ROUND_CAP"


def test_extend_on_cancelled_session_refused():
    assert _create_channel()["ok"] is True
    assert _start()["ok"] is True
    assert asyncio.run(botex_server.swarm_arena("cancel", "arena_mcp"))["ok"] is True

    res = asyncio.run(botex_server.swarm_arena("extend", "arena_mcp"))
    assert res["ok"] is False
    assert res["error"] == "ARENA_NOT_RUNNING"


def test_invalid_action_rejected_without_crash():
    res = asyncio.run(botex_server.swarm_arena("explode", "arena_mcp"))
    assert res["ok"] is False
    assert res["error"] == "INVALID_ACTION"


def test_bool_numeric_args_are_ignored_not_coerced():
    assert _create_channel()["ok"] is True
    res = _start(max_rounds=True, cooldown_s=False, budget_usd=True)
    assert res["ok"] is True, res
    # bools must fall back to safe defaults: 3 rounds, default cooldown, free-only budget.
    assert res["max_rounds"] == 3
    assert float(res["budget_usd"]) == 0.0
    assert res["cooldown_s"] >= 2.0


def test_explicit_paid_budget_is_respected():
    assert _create_channel()["ok"] is True
    res = _start(budget_usd=0.25)
    assert res["ok"] is True
    assert float(res["budget_usd"]) == 0.25


def test_non_finite_budget_fails_closed_to_free_only():
    assert _create_channel()["ok"] is True
    # nan never trips downstream budget comparisons; inf uncaps paid spend —
    # all non-finite input must fail closed to free-only before reaching the store.
    res = _start(budget_usd=float("nan"))
    assert res["ok"] is True, res
    assert float(res["budget_usd"]) == 0.0


def test_non_finite_numeric_args_fall_back_to_defaults():
    assert _create_channel()["ok"] is True
    res = _start(max_rounds=float("nan"), cooldown_s=float("inf"))
    assert res["ok"] is True, res
    assert res["max_rounds"] == 3
    assert 2.0 <= res["cooldown_s"] <= 60.0


def test_start_on_closed_channel_returns_channel_closed():
    assert _create_channel()["ok"] is True
    conn = swarm_store.get_swarm_store_conn()
    conn.execute("UPDATE channels SET status = 'closed' WHERE channel_id = 'arena_mcp';")
    conn.commit()

    res = _start()
    assert res["ok"] is False
    assert res["error"] == "CHANNEL_CLOSED"


def test_negative_budget_rejected_as_invalid_budget():
    assert _create_channel()["ok"] is True
    res = _start(budget_usd=-5.0)
    assert res["ok"] is False
    assert res["error"] == "INVALID_BUDGET"


def test_duplicate_start_failure_preserves_arena_id():
    assert _create_channel()["ok"] is True
    first = _start()
    assert first["ok"] is True
    dup = _start()
    assert dup["ok"] is False
    assert dup["error"] == "ARENA_ALREADY_RUNNING"
    assert dup.get("arena_id") == first["arena_id"]


def test_extend_resumes_session_completed_at_round_cap():
    assert _create_channel()["ok"] is True
    started = _start()
    assert started["ok"] is True
    conn = swarm_store.get_swarm_store_conn()
    conn.execute(
        "UPDATE arena_sessions SET status = 'completed', stop_reason = 'max_rounds'"
        " WHERE arena_id = ?;",
        (started["arena_id"],),
    )
    conn.commit()

    res = asyncio.run(botex_server.swarm_arena("extend", "arena_mcp", delta_rounds=1))
    assert res["ok"] is True
    assert res["resumed"] is True
    assert res["arena"]["status"] == "running"
    assert res["max_rounds"] == 4


# ---------------------------------------------------------------------------
# Routed-Preflight MCP surface (schema v13)
# ---------------------------------------------------------------------------


def test_start_zero_param_rejected_no_provider():
    assert _create_channel()["ok"] is True
    res = asyncio.run(
        botex_server.swarm_arena(
            "start",
            "arena_mcp",
            objective="reach a verdict",
            participants=["bot-a", "bot-b"],
            budget_usd=0.5,
        )
    )
    assert res["ok"] is False
    assert res["error"] == "ARENA_NO_PROVIDER"
    assert res["error_class"] == "config"


def test_start_routing_conflict_rejected():
    assert _create_channel()["ok"] is True
    res = _start(
        routing={"default": {"provider": "google"}},
    )
    # _start already passes provider="openrouter-free" top-level — combining
    # it with routing.default must conflict.
    assert res["ok"] is False
    assert res["error"] == "ARENA_ROUTING_CONFLICT"


def test_start_per_participant_routing_persisted():
    assert _create_channel()["ok"] is True
    res = asyncio.run(
        botex_server.swarm_arena(
            "start",
            "arena_mcp",
            objective="reach a verdict",
            participants=["bot-a", "bot-b"],
            budget_usd=0.5,
            routing={
                "default": {"provider": "openrouter-free"},
                "participants": {"bot-b": {"provider": "nvidia"}},
            },
        )
    )
    assert res["ok"] is True, res
    assert res["routing"]["default"]["provider"] == "openrouter-free"
    assert res["routing"]["participants"]["bot-b"]["provider"] == "nvidia"


def test_start_unknown_participant_route_rejected():
    assert _create_channel()["ok"] is True
    res = asyncio.run(
        botex_server.swarm_arena(
            "start",
            "arena_mcp",
            objective="reach a verdict",
            participants=["bot-a", "bot-b"],
            budget_usd=0.5,
            routing={
                "default": {"provider": "openrouter-free"},
                "participants": {"ghost": {"provider": "nvidia"}},
            },
        )
    )
    assert res["ok"] is False
    assert res["error"] == "ARENA_UNKNOWN_PARTICIPANT_ROUTE"


def test_start_unconfigured_provider_rejected():
    assert _create_channel()["ok"] is True
    res = _start(provider="no-such-provider-xyz")
    assert res["ok"] is False
    assert res["error"] == "ARENA_PROVIDER_UNCONFIGURED"
    assert res["error_class"] == "config"


def test_start_uses_server_config_fallback_when_caller_omits_routing(monkeypatch):
    """MCP validation must honor the same arena_cfg fallback dispatch uses —
    a server-configured arena.provider makes zero-param starts legal."""
    assert _create_channel()["ok"] is True
    real_load = botex_server.load_config

    def _patched():
        cfg = dict(real_load())
        cfg["arena"] = {"provider": "openrouter-free"}
        return cfg

    monkeypatch.setattr(botex_server, "load_config", _patched)
    res = asyncio.run(
        botex_server.swarm_arena(
            "start",
            "arena_mcp",
            objective="reach a verdict",
            participants=["bot-a", "bot-b"],
            budget_usd=0.5,
        )
    )
    assert res["ok"] is True, res
    # Routing stays caller-empty; the server fallback resolves at dispatch.
    conn = swarm_store.get_swarm_store_conn()
    row = conn.execute(
        "SELECT routing_json FROM arena_sessions WHERE arena_id = ?;",
        (res["arena_id"],),
    ).fetchone()
    assert row is not None
    # Canonical form keeps the ZDR gate explicit (audit trail); no caller
    # routes are persisted when none were given.
    persisted = json.loads(row["routing_json"])
    assert persisted == {"allow_non_zdr": False}
    assert "default" not in persisted
    assert "participants" not in persisted


def _force_complete_at_cap(channel_id: str = "arena_mcp") -> str:
    """Force the channel's arena into completed@max_rounds — the exact state
    the extend-resume path exists for."""
    session = swarm_store.get_latest_arena_for_channel(channel_id)
    arena_id = str(session["arena_id"])
    updated = swarm_store.update_arena_session(
        arena_id, status="completed", stop_reason="max_rounds"
    )
    assert updated is not None
    return arena_id


def test_extend_resume_preflight_refuses_when_model_yanked(monkeypatch):
    """Regression for the production incident: free-tier yank after completion
    must refuse the resume with typed detail — not resurrect the arena for a
    milliseconds zombie-death on the first resumed turn."""
    assert _create_channel()["ok"] is True
    assert _start(budget_usd=0.0)["ok"] is True
    arena_id = _force_complete_at_cap()

    # Simulate the mid-arena free-tier yank: catalog no longer verifies free.
    monkeypatch.setattr(server_config, "_catalog_cost_class", lambda p, m: None)

    res = asyncio.run(botex_server.swarm_arena("extend", "arena_mcp"))
    assert res["ok"] is False
    assert res["error"] == "ARENA_PAID_PROVIDER_DISALLOWED"
    assert res.get("detail")
    assert res.get("resumed") is False
    # Critical: session state untouched — still completed, not resurrected.
    session = swarm_store.get_arena_session(arena_id)
    assert session["status"] == "completed"
    assert session["stop_reason"] == "max_rounds"


def test_extend_resume_preflight_passes_when_catalog_still_free():
    assert _create_channel()["ok"] is True
    assert _start()["ok"] is True
    arena_id = _force_complete_at_cap()

    res = asyncio.run(botex_server.swarm_arena("extend", "arena_mcp"))
    assert res["ok"] is True
    assert res.get("resumed") is True
    session = swarm_store.get_arena_session(arena_id)
    assert session["status"] == "running"
    assert session["max_rounds"] == 4


def test_extend_preflight_uses_session_budget_not_free_only():
    """A paid-budget arena must not be preflight-refused over cost class —
    the free-only check only applies when budget_usd == 0.0."""
    assert _create_channel()["ok"] is True
    assert _start(budget_usd=0.5)["ok"] is True
    _force_complete_at_cap()

    res = asyncio.run(botex_server.swarm_arena("extend", "arena_mcp"))
    assert res["ok"] is True
