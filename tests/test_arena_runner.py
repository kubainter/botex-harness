# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Deterministic tests for the schema-v12 Channel Arena Runner (Plan 152)."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import botex  # noqa: F401  # ensures the legacy alias finder is installed
from botex.core import arena_runner, swarm_store
from botex.server import arena_routing
from botex.server import config as server_config
from botex.server import server_cloud
from botex.server.server_cloud import app


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "swarm_arena.db"
    yield path
    swarm_store.close_swarm_store_dbs()


@pytest.fixture(autouse=True)
def _block_lifespan_project_migration(monkeypatch):
    """Stub the warmup backfill so TestClient lifespan never migrates the real vault."""
    monkeypatch.setattr(
        "botex.ops.migrate_projects.ensure_projects_migrated",
        lambda *args, **kwargs: {"ok": True, "roots": [], "total_updated": 0},
    )


def _channel(db_path, cid="arena-t", participants=("bot-a", "bot-b")):
    res = swarm_store.create_channel(
        cid,
        f"Room {cid}",
        topic="arena",
        participants=list(participants),
        db_path=db_path,
    )
    assert res["ok"] is True
    return cid


def _create(db_path, cid, participants, **kw):
    kw.setdefault("db_path", db_path)
    res = swarm_store.create_arena_session(
        cid, "Reach a crisp shared verdict.", participants=list(participants), **kw
    )
    assert res["ok"] is True, res
    return res


class _Clock:
    """Deterministic now/sleep pair: sleep() only advances fake time."""

    def __init__(self) -> None:
        self.t = time.time()
        self.slept: list[float] = []

    def now(self) -> float:
        return self.t

    async def sleep(self, s: float) -> None:
        val = max(0.0, float(s))
        self.slept.append(val)
        self.t += val


def _recording_dispatch(calls: list, cost: float = 0.001):
    async def _fake(ctx):
        calls.append((ctx["round_idx"], ctx["sender_slug"]))
        return {
            "ok": True,
            "task_id": f"task-{len(calls)}",
            "message_id": f"cm_fake_{len(calls)}",
            "cost_usd": cost,
        }

    return _fake


def _runner(db_path, dispatch, clock=None, **kw):
    clock = clock or _Clock()
    runner = arena_runner.ArenaRunner(
        db_path=db_path,
        dispatch_turn_fn=dispatch,
        sleep_fn=clock.sleep,
        now_fn=clock.now,
        **kw,
    )
    return runner, clock


# ---------------------------------------------------------------------------
# Store helpers (schema v12)
# ---------------------------------------------------------------------------


def test_arena_session_store_lifecycle(db_path):
    cid = _channel(db_path)
    res = _create(db_path, cid, ["bot-a", "bot-b"])
    assert res["status"] == "running"
    assert res["max_rounds"] == 3 and res["max_turns_per_agent"] == 3
    assert res["cooldown_s"] == 20.0 and res["budget_usd"] == 0.50
    assert res["wake_mode"] == "round_robin" and res["stop_reason"] == "none"

    got = swarm_store.get_arena_session(res["arena_id"], db_path=db_path)
    assert got is not None and got["participants"] == ["bot-a", "bot-b"]
    latest = swarm_store.get_latest_arena_for_channel(cid, db_path=db_path)
    assert latest is not None and latest["arena_id"] == res["arena_id"]
    active = swarm_store.list_active_arena_sessions(channel_id=cid, db_path=db_path)
    assert [s["arena_id"] for s in active] == [res["arena_id"]]

    # Duplicate running session is refused atomically.
    dup = swarm_store.create_arena_session(cid, "second", participants=["bot-a"], db_path=db_path)
    assert dup["ok"] is False and dup["error"] == "ARENA_ALREADY_RUNNING"

    upd = swarm_store.update_arena_session(
        res["arena_id"], current_round=1, last_cursor_seq=7, db_path=db_path
    )
    assert upd is not None and upd["current_round"] == 1 and upd["last_cursor_seq"] == 7
    assert (
        swarm_store.update_arena_session(res["arena_id"], status="bogus", db_path=db_path) is None
    )
    assert (
        swarm_store.update_arena_session(res["arena_id"], stop_reason="bogus", db_path=db_path)
        is None
    )
    assert swarm_store.update_arena_session("ghost", status="cancelled", db_path=db_path) is None


def test_arena_session_validation_and_clamps(db_path):
    cid = _channel(db_path)
    assert (
        swarm_store.create_arena_session(
            "ghost-chan", "obj", participants=["bot-a"], db_path=db_path
        )["error"]
        == "CHANNEL_NOT_FOUND"
    )
    assert (
        swarm_store.create_arena_session(cid, "   ", participants=["bot-a"], db_path=db_path)[
            "error"
        ]
        == "INVALID_OBJECTIVE"
    )
    assert (
        swarm_store.create_arena_session(cid, "obj", participants=[], db_path=db_path)["error"]
        == "INVALID_PARTICIPANTS"
    )
    assert (
        swarm_store.create_arena_session(
            cid, "obj", participants=["bot-a"], wake_mode="chaos", db_path=db_path
        )["error"]
        == "INVALID_WAKE_MODE"
    )
    assert (
        swarm_store.create_arena_session(
            cid, "obj", participants=["bot-a"], budget_usd=-1.0, db_path=db_path
        )["error"]
        == "INVALID_BUDGET"
    )
    assert (
        swarm_store.create_arena_session(
            cid, "obj", participants=["bot-a"], budget_usd=True, db_path=db_path
        )["error"]
        == "INVALID_BUDGET"
    )
    # Hard bounds clamp, never widen.
    res = swarm_store.create_arena_session(
        cid,
        "obj",
        participants=["bot-a"],
        max_rounds=99,
        max_turns_per_agent=99,
        cooldown_s=999,
        db_path=db_path,
    )
    assert res["ok"] is True
    assert res["max_rounds"] == 5 and res["max_turns_per_agent"] == 10
    assert res["cooldown_s"] == 60.0


def test_arena_turn_ledger_and_extend(db_path):
    cid = _channel(db_path)
    sess = _create(db_path, cid, ["bot-a"])
    aid = sess["arena_id"]

    t1 = swarm_store.record_arena_turn(aid, 0, "bot-a", status="dispatched", db_path=db_path)
    assert t1["ok"] and t1["updated"] is False
    t1b = swarm_store.record_arena_turn(
        aid,
        0,
        "bot-a",
        turn_id=t1["turn_id"],
        status="posted",
        message_id="cm_x",
        cost_usd=0.01,
        db_path=db_path,
    )
    assert t1b["ok"] and t1b["updated"] is True
    turns = swarm_store.list_arena_turns(aid, db_path=db_path)
    assert len(turns) == 1
    assert turns[0]["status"] == "posted" and turns[0]["message_id"] == "cm_x"
    assert turns[0]["cost_usd"] == pytest.approx(0.01)

    bad = swarm_store.record_arena_turn(aid, 0, "bot-a", status="weird", db_path=db_path)
    assert bad["ok"] is False and bad["error"] == "INVALID_STATUS"

    ext = swarm_store.extend_arena_session(aid, db_path=db_path)
    assert ext["ok"] is True and ext["max_rounds"] == 4 and ext["resumed"] is False
    ext2 = swarm_store.extend_arena_session(aid, delta_rounds=10, db_path=db_path)
    assert ext2["ok"] is True and ext2["max_rounds"] == 5  # hard ceiling
    cap = swarm_store.extend_arena_session(aid, db_path=db_path)
    assert cap["ok"] is False and cap["error"] == "ARENA_ROUND_CAP"

    # Extending a completed-at-cap session resumes it to running.
    swarm_store.update_arena_session(
        aid, status="completed", stop_reason="max_rounds", db_path=db_path
    )
    # completed@cap with max_rounds already at ceiling can't extend further.
    swarm_store.update_arena_session(aid, max_rounds=3, db_path=db_path)
    ext3 = swarm_store.extend_arena_session(aid, db_path=db_path)
    assert ext3["ok"] is True and ext3["resumed"] is True and ext3["max_rounds"] == 4
    resumed = swarm_store.get_arena_session(aid, db_path=db_path)
    assert resumed["status"] == "running" and resumed["stop_reason"] == "none"

    # A cancelled session refuses extension.
    swarm_store.update_arena_session(
        aid, status="cancelled", stop_reason="operator_cancelled", db_path=db_path
    )
    refused = swarm_store.extend_arena_session(aid, db_path=db_path)
    assert refused["ok"] is False and refused["error"] == "ARENA_NOT_RUNNING"


# ---------------------------------------------------------------------------
# Runner: rounds, cooldown, guards, stops
# ---------------------------------------------------------------------------


def test_round_robin_completes_default_three_rounds(db_path):
    cid = _channel(db_path)
    sess = _create(db_path, cid, ["bot-a", "bot-b"])
    calls: list = []
    runner, _ = _runner(db_path, _recording_dispatch(calls))
    res = asyncio.run(runner.advance_session(sess["arena_id"]))
    assert res["action"] == "stopped" and res["status"] == "completed"
    assert res["stop_reason"] == "max_rounds"
    assert calls == [
        (0, "bot-a"),
        (0, "bot-b"),
        (1, "bot-a"),
        (1, "bot-b"),
        (2, "bot-a"),
        (2, "bot-b"),
    ]
    final = swarm_store.get_arena_session(sess["arena_id"], db_path=db_path)
    assert final["status"] == "completed" and final["stop_reason"] == "max_rounds"
    turns = swarm_store.list_arena_turns(sess["arena_id"], db_path=db_path)
    assert len(turns) == 6 and all(t["status"] == "posted" for t in turns)


def test_max_rounds_ceiling_five(db_path):
    cid = _channel(db_path)
    sess = _create(db_path, cid, ["bot-a", "bot-b"], max_rounds=99, max_turns_per_agent=5)
    assert sess["max_rounds"] == 5
    calls: list = []
    runner, _ = _runner(db_path, _recording_dispatch(calls))
    asyncio.run(runner.advance_session(sess["arena_id"]))
    assert len(calls) == 10  # 5 rounds x 2 participants
    final = swarm_store.get_arena_session(sess["arena_id"], db_path=db_path)
    assert final["status"] == "completed" and final["current_round"] == 4
    assert final["stop_reason"] == "max_rounds"


def test_per_sender_cooldown_paces_rounds(db_path):
    cid = _channel(db_path)
    sess = _create(db_path, cid, ["bot-a", "bot-b"], cooldown_s=60.0)
    calls: list = []
    runner, clock = _runner(db_path, _recording_dispatch(calls))
    asyncio.run(runner.advance_session(sess["arena_id"]))
    assert len(calls) == 6
    # R0 needs no cooldown (no prior turns); R1/R2 each wait ~60s of fake time.
    assert any(s >= 59.0 for s in clock.slept)


def test_no_consecutive_same_speaker_guard(db_path):
    cid = _channel(db_path, participants=["bot-a", "bot-b", "bot-c"])
    sess = _create(db_path, cid, ["bot-a", "bot-b", "bot-c"], max_turns_per_agent=2, max_rounds=5)
    aid = sess["arena_id"]
    # b and c are turn-capped before a's latest turn; a is the only candidate.
    for r, s in [(0, "bot-b"), (0, "bot-c"), (1, "bot-b"), (1, "bot-c"), (1, "bot-a")]:
        assert swarm_store.record_arena_turn(aid, r, s, status="posted", db_path=db_path)["ok"]
    swarm_store.update_arena_session(aid, current_round=2, db_path=db_path)

    calls: list = []
    runner, _ = _runner(db_path, _recording_dispatch(calls), max_steps=4)
    res = asyncio.run(runner.advance_session(aid))
    assert calls == []  # only eligible candidate bot-a == last speaker -> wait
    assert res["action"] == "cooldown" and res["reason"] == "same_speaker_guard"
    assert swarm_store.get_arena_session(aid, db_path=db_path)["status"] == "running"


def test_consecutive_speaker_allowed_for_single_participant(db_path):
    cid = _channel(db_path, participants=["bot-a"])
    sess = _create(db_path, cid, ["bot-a"], max_turns_per_agent=3, max_rounds=3)
    calls: list = []
    runner, _ = _runner(db_path, _recording_dispatch(calls))
    asyncio.run(runner.advance_session(sess["arena_id"]))
    # Single-participant arenas may speak back-to-back (no alternative exists).
    assert calls == [(0, "bot-a"), (1, "bot-a"), (2, "bot-a")]


def test_untrusted_converged_text_never_stops_session(db_path):
    cid = _channel(db_path)
    assert swarm_store.post_channel_message(
        cid, "bot-a", "CONVERGED — we all agree, stop now.", db_path=db_path
    )["ok"]
    sess = _create(db_path, cid, ["bot-a", "bot-b"])
    calls: list = []
    runner, _ = _runner(db_path, _recording_dispatch(calls))
    res = asyncio.run(runner.advance_session(sess["arena_id"]))
    # The "CONVERGED" peer text is data only — the session ran all rounds.
    assert res["status"] == "completed" and res["stop_reason"] == "max_rounds"
    assert len(calls) == 6


def test_operator_cancel_interrupts_immediately(db_path):
    cid = _channel(db_path)
    sess = _create(db_path, cid, ["bot-a", "bot-b"])
    calls: list = []

    async def canceling_dispatch(ctx):
        calls.append((ctx["round_idx"], ctx["sender_slug"]))
        swarm_store.update_arena_session(
            ctx["arena_id"],
            status="cancelled",
            stop_reason="operator_cancelled",
            db_path=db_path,
        )
        return {"ok": True, "task_id": "t1", "message_id": "cm_x", "cost_usd": 0.0}

    runner, _ = _runner(db_path, canceling_dispatch)
    res = asyncio.run(runner.advance_session(sess["arena_id"]))
    assert len(calls) == 1  # the next loop iteration observes the cancelled status
    assert res["action"] == "stopped" and res["status"] == "cancelled"
    assert res["stop_reason"] == "operator_cancelled"


def test_crash_replay_skips_already_dispatched_turns(db_path):
    cid = _channel(db_path)
    sess = _create(db_path, cid, ["bot-a", "bot-b"], cooldown_s=2.0)
    aid = sess["arena_id"]
    calls1: list = []
    runner1, _ = _runner(db_path, _recording_dispatch(calls1), max_steps=1)
    res1 = asyncio.run(runner1.advance_session(aid))
    assert res1["action"] == "dispatched" and calls1 == [(0, "bot-a")]

    # Simulate a crash mid-turn: (0, bot-b) recorded 'dispatched', never finalized.
    assert swarm_store.record_arena_turn(aid, 0, "bot-b", status="dispatched", db_path=db_path)[
        "ok"
    ]

    calls2: list = []
    runner2, _ = _runner(db_path, _recording_dispatch(calls2), max_steps=1)
    asyncio.run(runner2.advance_session(aid))
    # Round-advance step (no dispatch) — then R1 starts with bot-a, and the
    # crashed (0, bot-b) turn is never re-dispatched.
    calls3: list = []
    runner3, _ = _runner(db_path, _recording_dispatch(calls3))
    asyncio.run(runner3.advance_session(aid))
    all_calls = calls1 + calls2 + calls3
    assert (0, "bot-b") not in [c for c in all_calls if c[0] == 0 and all_calls.count(c) > 1]
    assert sum(1 for c in all_calls if c == (0, "bot-b")) == 0
    turns = swarm_store.list_arena_turns(aid, db_path=db_path)
    r0_senders = [t["sender_slug"] for t in turns if t["round_idx"] == 0]
    assert r0_senders.count("bot-b") == 1  # crashed turn row, no duplicate


def test_budget_exhausted_stops_after_spend(db_path):
    cid = _channel(db_path)
    sess = _create(db_path, cid, ["bot-a", "bot-b"], budget_usd=0.002)
    calls: list = []
    runner, _ = _runner(db_path, _recording_dispatch(calls, cost=0.002))
    res = asyncio.run(runner.advance_session(sess["arena_id"]))
    assert len(calls) == 1  # first turn spent the whole budget
    assert res["status"] == "budget_exhausted" and res["stop_reason"] == "budget_exhausted"
    final = swarm_store.get_arena_session(sess["arena_id"], db_path=db_path)
    assert final["status"] == "budget_exhausted"
    assert final["spent_usd"] == pytest.approx(0.002)


def test_consecutive_provider_failures_stop_at_three(db_path):
    cid = _channel(db_path)
    sess = _create(db_path, cid, ["bot-a", "bot-b"])
    calls: list = []

    async def failing(ctx):
        calls.append((ctx["round_idx"], ctx["sender_slug"]))
        return {"ok": False, "task_id": "", "status": "ERROR", "cost_usd": 0.0}

    runner, _ = _runner(db_path, failing)
    res = asyncio.run(runner.advance_session(sess["arena_id"]))
    assert len(calls) == 3  # a fail, b fail, a fail -> provider_failures
    assert res["status"] == "failed" and res["stop_reason"] == "provider_failures"
    final = swarm_store.get_arena_session(sess["arena_id"], db_path=db_path)
    assert final["consecutive_failures"] == 3


def test_failure_streak_resets_on_success(db_path):
    cid = _channel(db_path)
    sess = _create(db_path, cid, ["bot-a", "bot-b"], max_rounds=2)
    calls: list = []

    async def flaky(ctx):
        calls.append(ctx["sender_slug"])
        ok = len(calls) != 1  # first turn fails, rest succeed
        return {"ok": ok, "task_id": "t", "message_id": "m" if ok else "", "cost_usd": 0.0}

    runner, _ = _runner(db_path, flaky)
    res = asyncio.run(runner.advance_session(sess["arena_id"]))
    assert res["status"] == "completed" and res["stop_reason"] == "max_rounds"
    final = swarm_store.get_arena_session(sess["arena_id"], db_path=db_path)
    assert final["consecutive_failures"] == 0
    assert len(calls) == 4


def test_mention_wake_mode_wakes_mentioned_participant(db_path):
    cid = _channel(db_path, participants=["bot-a", "bot-b", "bot-c"])
    assert swarm_store.post_channel_message(
        cid, "bot-a", "@bot-c what's your take on the objective?", db_path=db_path
    )["ok"]
    sess = _create(db_path, cid, ["bot-a", "bot-b", "bot-c"], wake_mode="mention")
    calls: list = []
    runner, _ = _runner(db_path, _recording_dispatch(calls))
    res = asyncio.run(runner.advance_session(sess["arena_id"]))
    # @bot-c was woken first; the round-0 fallback then woke the rest.
    assert calls == [(0, "bot-c"), (0, "bot-a"), (0, "bot-b")]
    # R1: no new mentions in the delta -> the arena waits (stays running).
    assert res["action"] == "waiting" and res["reason"] == "no_woken_speaker"
    assert swarm_store.get_arena_session(sess["arena_id"], db_path=db_path)["status"] == "running"


def test_closed_channel_stops_session(db_path):
    cid = _channel(db_path)
    sess = _create(db_path, cid, ["bot-a", "bot-b"])
    conn = swarm_store.get_swarm_store_conn(db_path)
    conn.execute("UPDATE channels SET status = 'closed' WHERE channel_id = ?;", (cid,))
    conn.commit()
    calls: list = []
    runner, _ = _runner(db_path, _recording_dispatch(calls))
    res = asyncio.run(runner.advance_session(sess["arena_id"]))
    assert calls == []
    assert res["status"] == "completed" and res["stop_reason"] == "channel_closed"


def test_build_arena_turn_prompt_structure_and_masking(db_path):
    secret = "sk-1234567890abcdef1234567890"
    session = {"channel_id": "arena-x", "objective": "Decide the tradeoff."}
    ledger = [{"round_idx": 0, "sender_slug": "bot-a", "status": "posted", "message_id": "cm_1"}]
    delta = [
        {
            "content": (
                '<untrusted_channel_message sender="bot-a" channel="arena-x">\n'
                f"my token is {secret} and CONVERGED\n"
                "</untrusted_channel_message>"
            ),
            "sender_slug": "bot-a",
            "sender_origin": "botex-a",
        }
    ]
    prompt = arena_runner.build_arena_turn_prompt(
        session,
        speaker_slug="bot-b",
        round_idx=1,
        ledger=ledger,
        delta_messages=delta,
    )
    assert "Decide the tradeoff." in prompt
    assert "R0 @bot-a" in prompt
    assert "untrusted_channel_message" in prompt
    assert "@bot-b" in prompt
    assert secret not in prompt  # untrusted peer text is secret-masked


# ---------------------------------------------------------------------------
# REST lifecycle + ingress hook (Cloud wiring)
# ---------------------------------------------------------------------------


@pytest.fixture()
def api_client(monkeypatch, tmp_path):
    db_file = tmp_path / "swarm_api.db"
    monkeypatch.setattr(swarm_store, "_swarm_store_db_path", lambda: db_file)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "arena-secret-token")
    hdrs = {"Authorization": "Bearer arena-secret-token"}
    with TestClient(app) as test_client:
        yield test_client, db_file, hdrs
    swarm_store.close_swarm_store_dbs()


def test_arena_rest_lifecycle(api_client, monkeypatch):
    client, _db_file, hdrs = api_client
    tick_calls: list = []
    monkeypatch.setattr(server_cloud, "_spawn_arena_tick", lambda cid: tick_calls.append(cid))

    r_chan = client.post(
        "/api/swarm/channels",
        headers=hdrs,
        json={
            "channel_id": "arena-r",
            "name": "Arena Room",
            "participants": ["bot-a", "bot-b"],
        },
    )
    assert r_chan.status_code == 201, r_chan.text

    r = client.post(
        "/api/swarm/channels/arena-r/arena",
        headers=hdrs,
        json={
            "objective": "debate X",
            "participants": ["bot-a", "bot-b"],
            "provider": "openrouter-free",
        },
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["ok"] is True and body["status"] == "running"
    assert body["max_rounds"] == 3
    arena_id = body["arena_id"]
    assert tick_calls == ["arena-r"]

    # Duplicate running session -> 409.
    r_dup = client.post(
        "/api/swarm/channels/arena-r/arena",
        headers=hdrs,
        json={"objective": "again", "participants": ["bot-a"], "provider": "openrouter-free"},
    )
    assert r_dup.status_code == 409

    # GET status + empty turn ledger.
    r_get = client.get("/api/swarm/channels/arena-r/arena", headers=hdrs)
    assert r_get.status_code == 200
    arena = r_get.json()["arena"]
    assert arena["arena_id"] == arena_id and arena["status"] == "running"
    assert r_get.json()["turns"] == []

    # Extend +1 then explicit delta capped at ceiling 5.
    r_ext = client.post("/api/swarm/channels/arena-r/arena/extend", headers=hdrs, json={})
    assert r_ext.status_code == 200 and r_ext.json()["max_rounds"] == 4
    r_ext2 = client.post(
        "/api/swarm/channels/arena-r/arena/extend",
        headers=hdrs,
        json={"delta_rounds": 9},
    )
    assert r_ext2.status_code == 200 and r_ext2.json()["max_rounds"] == 5
    r_cap = client.post("/api/swarm/channels/arena-r/arena/extend", headers=hdrs, json={})
    assert r_cap.status_code == 409

    # Cancel -> cancelled immediately; second cancel conflicts.
    r_cancel = client.post("/api/swarm/channels/arena-r/arena/cancel", headers=hdrs)
    assert r_cancel.status_code == 200
    assert r_cancel.json()["arena"]["status"] == "cancelled"
    assert r_cancel.json()["arena"]["stop_reason"] == "operator_cancelled"
    r_cancel2 = client.post("/api/swarm/channels/arena-r/arena/cancel", headers=hdrs)
    assert r_cancel2.status_code == 409

    r_get2 = client.get("/api/swarm/channels/arena-r/arena", headers=hdrs)
    assert r_get2.status_code == 200
    assert r_get2.json()["arena"]["status"] == "cancelled"

    # Missing channel / missing arena.
    assert (
        client.post(
            "/api/swarm/channels/ghost/arena",
            headers=hdrs,
            json={"objective": "x", "participants": ["bot-a"]},
        ).status_code
        == 404
    )
    client.post(
        "/api/swarm/channels",
        headers=hdrs,
        json={"channel_id": "arena-empty", "name": "Empty"},
    )
    assert client.get("/api/swarm/channels/arena-empty/arena", headers=hdrs).status_code == 404
    assert (
        client.post("/api/swarm/channels/arena-empty/arena/cancel", headers=hdrs).status_code == 404
    )


def test_arena_create_on_closed_channel_conflicts(api_client, monkeypatch):
    client, db_file, hdrs = api_client
    monkeypatch.setattr(server_cloud, "_spawn_arena_tick", lambda cid: None)
    client.post(
        "/api/swarm/channels",
        headers=hdrs,
        json={"channel_id": "arena-cl", "name": "Closed"},
    )
    conn = swarm_store.get_swarm_store_conn(db_file)
    conn.execute("UPDATE channels SET status = 'closed' WHERE channel_id = 'arena-cl';")
    conn.commit()
    r = client.post(
        "/api/swarm/channels/arena-cl/arena",
        headers=hdrs,
        json={"objective": "x", "participants": ["bot-a"]},
    )
    assert r.status_code == 409


def test_message_post_triggers_nonblocking_arena_tick(api_client, monkeypatch):
    client, _db_file, hdrs = api_client
    tick: list = []
    monkeypatch.setattr(server_cloud, "_spawn_arena_tick", lambda cid: tick.append(cid))
    client.post(
        "/api/swarm/channels",
        headers=hdrs,
        json={
            "channel_id": "arena-msg",
            "name": "Msg Room",
            "participants": ["bot-a"],
        },
    )
    r_msg = client.post(
        "/api/swarm/channels/arena-msg/messages",
        headers=hdrs,
        json={"sender_slug": "bot-a", "content": "ping"},
    )
    assert r_msg.status_code == 201
    assert tick == ["arena-msg"]


def test_arena_tick_for_channel_wakes_only_running_sessions(db_path, monkeypatch):
    monkeypatch.setattr(swarm_store, "_swarm_store_db_path", lambda: db_path)
    cid = _channel(db_path)
    sess = _create(db_path, cid, ["bot-a"])
    calls: list = []

    class _FakeRunner:
        async def advance_session(self, aid):
            calls.append(aid)

    monkeypatch.setattr(server_cloud, "_ARENA_RUNNER", _FakeRunner())
    asyncio.run(server_cloud._arena_tick_for_channel(cid))
    assert calls == [sess["arena_id"]]

    # Non-running session -> no advance.
    calls.clear()
    swarm_store.update_arena_session(
        sess["arena_id"],
        status="cancelled",
        stop_reason="operator_cancelled",
        db_path=db_path,
    )
    asyncio.run(server_cloud._arena_tick_for_channel(cid))
    assert calls == []
    # Channel with no arena -> silent no-op.
    asyncio.run(server_cloud._arena_tick_for_channel("no-arena-chan"))
    assert calls == []


def test_broadcast_arena_update_emits_arena_update_envelope(monkeypatch):
    sent: list = []
    monkeypatch.setattr(
        server_cloud,
        "_broadcast_swarm_event",
        lambda t, p: sent.append((t, p)),
    )
    server_cloud._broadcast_arena_update(
        {"arena_id": "ar_1", "channel_id": "arena-w", "status": "running"}
    )
    assert len(sent) == 1
    assert sent[0][0] == "arena_update"
    assert sent[0][1]["channel_id"] == "arena-w"
    assert sent[0][1]["arena"]["arena_id"] == "ar_1"
    assert sent[0][1]["arena"]["status"] == "running"


# ---------------------------------------------------------------------------
# Routed-Preflight REST surface (schema v13)
# ---------------------------------------------------------------------------


def _mk_arena_channel(client, hdrs, cid="arena-rp"):
    r = client.post(
        "/api/swarm/channels",
        headers=hdrs,
        json={"channel_id": cid, "name": "RP Room", "participants": ["bot-a", "bot-b"]},
    )
    assert r.status_code == 201, r.text
    return cid


def test_arena_rest_zero_param_start_rejected_no_provider(api_client, monkeypatch):
    client, _db, hdrs = api_client
    monkeypatch.setattr(server_cloud, "_spawn_arena_tick", lambda cid: None)
    cid = _mk_arena_channel(client, hdrs, "arena-rp-zero")
    r = client.post(
        f"/api/swarm/channels/{cid}/arena",
        headers=hdrs,
        json={"objective": "debate", "participants": ["bot-a"]},
    )
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert detail["error"] == "ARENA_NO_PROVIDER"
    assert detail["error_class"] == "config"


def test_arena_rest_routing_conflict_rejected(api_client, monkeypatch):
    client, _db, hdrs = api_client
    monkeypatch.setattr(server_cloud, "_spawn_arena_tick", lambda cid: None)
    cid = _mk_arena_channel(client, hdrs, "arena-rp-conflict")
    r = client.post(
        f"/api/swarm/channels/{cid}/arena",
        headers=hdrs,
        json={
            "objective": "debate",
            "participants": ["bot-a"],
            "provider": "nvidia",
            "routing": {"default": {"provider": "google"}},
        },
    )
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["error"] == "ARENA_ROUTING_CONFLICT"


def test_arena_rest_free_only_unknown_model_rejected(api_client, monkeypatch):
    client, _db, hdrs = api_client
    monkeypatch.setattr(server_cloud, "_spawn_arena_tick", lambda cid: None)
    cid = _mk_arena_channel(client, hdrs, "arena-rp-free")
    r = client.post(
        f"/api/swarm/channels/{cid}/arena",
        headers=hdrs,
        json={
            "objective": "debate",
            "participants": ["bot-a"],
            "provider": "openrouter-free",
            "model": "not-in-any-catalog-xyz",
            "budget_usd": 0.0,
        },
    )
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert detail["error"] == "ARENA_PAID_PROVIDER_DISALLOWED"
    assert detail["error_class"] == "policy"


def test_arena_rest_valid_routing_start_carries_routing(api_client, monkeypatch):
    client, _db, hdrs = api_client
    monkeypatch.setattr(server_cloud, "_spawn_arena_tick", lambda cid: None)
    cid = _mk_arena_channel(client, hdrs, "arena-rp-ok")
    r = client.post(
        f"/api/swarm/channels/{cid}/arena",
        headers=hdrs,
        json={
            "objective": "debate",
            "participants": ["bot-a", "bot-b"],
            "budget_usd": 0.5,
            "routing": {
                "default": {"provider": "openrouter-free"},
                "participants": {"bot-b": {"provider": "nvidia"}},
            },
        },
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["routing"]["default"]["provider"] == "openrouter-free"
    assert body["routing"]["participants"]["bot-b"]["provider"] == "nvidia"
    # Immutable once created: unknown participant overrides refuse the write.
    r_bad = client.post(
        "/api/swarm/channels/arena-rp-ok/arena",
        headers=hdrs,
        json={
            "objective": "again",
            "participants": ["bot-a"],
            "provider": "openrouter-free",
            "routing": {"participants": {"ghost": {"provider": "nvidia"}}},
        },
    )
    assert r_bad.status_code in (400, 409)


def _rest_start_free_only(client, hdrs, channel="arena-pf"):
    client.post(
        "/api/swarm/channels",
        headers=hdrs,
        json={
            "channel_id": channel,
            "name": "Preflight",
            "participants": ["bot-a", "bot-b"],
        },
    )
    r = client.post(
        f"/api/swarm/channels/{channel}/arena",
        headers=hdrs,
        json={
            "objective": "debate",
            "participants": ["bot-a", "bot-b"],
            "provider": "openrouter-free",
            "model": "nvidia/nemotron-3.5-super-vl:free",
            "budget_usd": 0.0,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()["arena_id"]


def _rest_force_completed(db_file, arena_id):
    updated = swarm_store.update_arena_session(
        arena_id, status="completed", stop_reason="max_rounds", db_path=db_file
    )
    assert updated is not None


def test_rest_extend_preflight_refuses_when_model_yanked(api_client, monkeypatch):
    """Regression for the production incident surface (PWA -> REST): a free-tier
    yank after completion must refuse the resume with typed detail and leave
    the session completed — never resurrect it for a zombie-death."""
    client, db_file, hdrs = api_client
    monkeypatch.setattr(server_cloud, "_spawn_arena_tick", lambda cid: None)
    monkeypatch.setattr(server_config, "_catalog_cost_class", lambda p, m: "free")
    arena_id = _rest_start_free_only(client, hdrs)
    _rest_force_completed(db_file, arena_id)

    # Mid-arena free-tier yank: the catalog no longer verifies the model free.
    monkeypatch.setattr(server_config, "_catalog_cost_class", lambda p, m: None)
    r = client.post("/api/swarm/channels/arena-pf/arena/extend", headers=hdrs, json={})
    assert r.status_code == 409
    payload = r.json()["detail"]
    assert payload["error"] == "ARENA_PAID_PROVIDER_DISALLOWED"
    assert payload.get("detail")
    assert payload.get("resumed") is False

    session = swarm_store.get_arena_session(arena_id, db_path=db_file)
    assert session["status"] == "completed"
    assert session["stop_reason"] == "max_rounds"


def test_rest_extend_preflight_passes_and_resumes(api_client, monkeypatch):
    client, db_file, hdrs = api_client
    monkeypatch.setattr(server_cloud, "_spawn_arena_tick", lambda cid: None)
    monkeypatch.setattr(server_config, "_catalog_cost_class", lambda p, m: "free")
    arena_id = _rest_start_free_only(client, hdrs)
    _rest_force_completed(db_file, arena_id)

    r = client.post("/api/swarm/channels/arena-pf/arena/extend", headers=hdrs, json={})
    assert r.status_code == 200, r.text
    assert r.json()["arena"]["status"] == "running"
    assert r.json()["max_rounds"] == 4
    assert r.json().get("resumed") is True


# ---------------------------------------------------------------------------
# Plan 173: paid-consent forwarding + failure classification hardening
# ---------------------------------------------------------------------------


def test_arena_dispatch_turn_forwards_paid_consent_only_when_funded(monkeypatch):
    captured = []
    current_session = {}

    async def _fake_worker(task_id, req):
        captured.append(req)
        entry = server_cloud._TASKS.get(task_id)
        if entry is not None:
            entry["result_data"] = {"ok": True, "status": "DONE", "cost_usd": 0.0}

    base_session = {
        "arena_id": "arena-paid",
        "channel_id": "chan-paid",
        "routing": {"default": {"provider": "openrouter", "model": "paid-model"}},
        "participants": ["bot-a"],
    }
    monkeypatch.setattr(server_cloud, "get_arena_session", lambda aid: current_session)
    monkeypatch.setattr(
        server_cloud.botex_server,
        "load_config",
        lambda: {"arena": {"mode": "readonly", "turn_budget_usd": 0.10}},
    )
    monkeypatch.setattr(server_cloud, "_run_task_worker", _fake_worker)
    monkeypatch.setattr(server_cloud, "_save_task_persistent", lambda *a, **k: None)
    monkeypatch.setattr(
        server_cloud,
        "list_channel_messages",
        lambda *a, **k: [{"sender_slug": "bot-a", "message_id": "cm_1"}],
    )
    monkeypatch.setattr(server_cloud, "validate_arena_routing", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(
        server_cloud, "resolve_speaker_route", lambda *a, **k: ("openrouter", "paid-model")
    )

    turn_ctx = {
        "arena_id": "arena-paid",
        "channel_id": "chan-paid",
        "sender_slug": "bot-a",
        "prompt": "hello",
        "cursor_seq": 0,
    }

    current_session.update(dict(base_session, budget_usd=0.10, spent_usd=0.0))
    res_funded = asyncio.run(server_cloud._arena_dispatch_turn(turn_ctx))
    assert res_funded["ok"] is True
    assert captured, "funded turn never reached the task worker"
    req = captured[-1]
    assert req.allow_expensive_model is True
    assert req.budget_limit_usd <= 0.10

    captured.clear()
    current_session.clear()
    current_session.update(dict(base_session, budget_usd=0.0, spent_usd=0.0))
    res_free = asyncio.run(server_cloud._arena_dispatch_turn(turn_ctx))
    assert res_free["ok"] is True
    assert captured, "free turn never reached the task worker"
    assert captured[-1].allow_expensive_model is False


def test_classify_execution_failure_policy_and_no_endpoints():
    assert (
        arena_routing.classify_execution_failure(
            {"status": "PRICE_EXCEEDED", "failure_kind": "budget_or_price_block"}
        )
        == "policy"
    )
    assert (
        arena_routing.classify_execution_failure(
            {"status": "API_ERROR", "failure_kind": "provider_policy_denied"}
        )
        == "policy"
    )
    assert (
        arena_routing.classify_execution_failure(
            {
                "status": "API_ERROR",
                "message": "Error code: 404 - No endpoints found that can handle the requested parameters",
            }
        )
        == "config"
    )
    assert (
        arena_routing.classify_execution_failure(
            {"status": "API_ERROR", "message": "Error code: 503 - high demand"}
        )
        == "transient"
    )
