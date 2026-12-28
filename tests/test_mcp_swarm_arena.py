# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Tests for the caller-facing `swarm_arena` MCP tool in server.py (Plan 153)."""

from __future__ import annotations

import asyncio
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
    args = {"objective": "reach a verdict", "participants": ["bot-a", "bot-b"]}
    args.update(kwargs)
    return asyncio.run(botex_server.swarm_arena("start", channel_id, **args))


def test_start_creates_running_session_with_free_only_budget_default(_stub_cloud_fanout):
    assert _create_channel()["ok"] is True
    res = _start()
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
