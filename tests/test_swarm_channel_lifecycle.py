# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Swarm channel lifecycle + vault conclusion synthesis tests (plan 110)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import botex  # noqa: F401  # ensures the legacy alias finder is installed
from botex import memory as mem_mod
from botex.core import swarm_store
from botex.ops.curator import channel_synthesis
from botex.server import config as srv_cfg
from botex.server.server_cloud import app


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "swarm_lifecycle.db"
    yield path
    swarm_store.close_swarm_store_dbs()


@pytest.fixture()
def isolated_vault(tmp_path, monkeypatch):
    """Redirect scope="global" vault writes to a tmp dir; no provider keys."""
    global_dir = tmp_path / "global_mem"
    global_dir.mkdir()
    monkeypatch.setenv("BOTEX_GLOBAL_MEMORY_DIR", str(global_dir))
    monkeypatch.setenv("BOTEX_DISABLE_DOTENV", "1")
    srv_cfg.load_config(reload=True)
    mem_mod.reset_memory_index_cache()
    yield global_dir
    srv_cfg.load_config(reload=True)
    mem_mod.reset_memory_index_cache()


@pytest.fixture(autouse=True)
def _block_lifespan_project_migration(monkeypatch):
    """Stub the warmup backfill so TestClient lifespan never migrates the real vault."""
    monkeypatch.setattr(
        "botex.ops.migrate_projects.ensure_projects_migrated",
        lambda *args, **kwargs: {"ok": True, "roots": [], "total_updated": 0},
    )


def _old_iso(hours: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


def _seed_channel(db_path, cid: str, msgs: int = 6, idle_hours: float = 48.0) -> str:
    swarm_store.create_channel(
        cid,
        f"Room {cid}",
        topic="coordination",
        participants=["bot-a", "bot-b"],
        created_by="tester",
        db_path=db_path,
    )
    for i in range(msgs):
        swarm_store.post_channel_message(
            cid,
            "bot-a" if i % 2 == 0 else "bot-b",
            f"message body {i} deciding thing {i}",
            db_path=db_path,
        )
    conn = swarm_store.get_swarm_store_conn(db_path)
    conn.execute(
        "UPDATE channels SET created_at = ?, updated_at = ? WHERE channel_id = ?;",
        (_old_iso(idle_hours * 2), _old_iso(idle_hours), cid),
    )
    conn.commit()
    return cid


# ---------------------------------------------------------------------------
# Store-level lifecycle
# ---------------------------------------------------------------------------


def test_create_channel_returns_open_status(db_path):
    res = swarm_store.create_channel("chan-st", "Status Room", db_path=db_path)
    assert res["ok"] is True and res["status"] == "open"
    row = swarm_store.get_channel("chan-st", db_path=db_path)
    assert row["status"] == "open"
    assert row["summary"] == "" and row["conclusion"] == ""
    assert row["memory_id"] == "" and row["closed_at"] == ""


def test_list_channels_status_filter(db_path):
    swarm_store.create_channel("c-open", "Open", db_path=db_path)
    swarm_store.create_channel("c-closed", "Closed", db_path=db_path)
    mark = swarm_store.mark_channel_synthesized("c-closed", memory_id="mem_done", db_path=db_path)
    assert mark["ok"] is True

    open_rows = swarm_store.list_channels(status="open", db_path=db_path)
    assert [c["channel_id"] for c in open_rows] == ["c-open"]
    closed_rows = swarm_store.list_channels(status="closed", db_path=db_path)
    assert [c["channel_id"] for c in closed_rows] == ["c-closed"]
    assert swarm_store.list_channels(status="bogus", db_path=db_path) == []
    assert len(swarm_store.list_channels(db_path=db_path)) == 2


def test_list_channels_for_synthesis_filters(db_path):
    swarm_store.create_channel("fresh-room", "Fresh", db_path=db_path)  # 0 messages
    idle = _seed_channel(db_path, "idle-room", msgs=6, idle_hours=48)
    recent = _seed_channel(db_path, "recent-room", msgs=6, idle_hours=0)
    warm = _seed_channel(db_path, "warm-room", msgs=6, idle_hours=2)  # < 24h idle
    closed = _seed_channel(db_path, "closed-room", msgs=6, idle_hours=48)
    swarm_store.mark_channel_synthesized(closed, memory_id="mem_done", db_path=db_path)
    linked = _seed_channel(db_path, "linked-room", msgs=6, idle_hours=48)
    conn = swarm_store.get_swarm_store_conn(db_path)
    conn.execute("UPDATE channels SET memory_id = 'mem_x' WHERE channel_id = ?;", (linked,))
    conn.commit()

    cands = swarm_store.list_channels_for_synthesis(min_messages=5, idle_hours=24, db_path=db_path)
    ids = [c["channel_id"] for c in cands]
    assert idle in ids
    for excluded in ("fresh-room", "recent-room", "warm-room", "closed-room", "linked-room"):
        assert excluded not in ids
    row = next(c for c in cands if c["channel_id"] == idle)
    assert row["message_count"] == 6
    assert row["status"] == "open"


def test_mark_channel_synthesized_fields_and_errors(db_path):
    swarm_store.create_channel("chan-m", "Mark", db_path=db_path)

    bad_mem = swarm_store.mark_channel_synthesized("chan-m", memory_id="   ", db_path=db_path)
    assert bad_mem["ok"] is False and bad_mem["error"] == "INVALID_MEMORY_ID"
    missing = swarm_store.mark_channel_synthesized("ghost", memory_id="mem_1", db_path=db_path)
    assert missing["ok"] is False and missing["error"] == "CHANNEL_NOT_FOUND"
    bad_id = swarm_store.mark_channel_synthesized("bad/id", memory_id="mem_1", db_path=db_path)
    assert bad_id["ok"] is False and bad_id["error"] == "INVALID_CHANNEL_ID"

    ok = swarm_store.mark_channel_synthesized(
        "chan-m",
        memory_id="mem_abc",
        summary="sum",
        conclusion="con",
        db_path=db_path,
    )
    assert ok["ok"] is True and ok["status"] == "closed" and ok["closed_at"]
    row = swarm_store.get_channel("chan-m", db_path=db_path)
    assert row["status"] == "closed"
    assert row["memory_id"] == "mem_abc"
    assert row["summary"] == "sum" and row["conclusion"] == "con"
    assert row["closed_at"]


# ---------------------------------------------------------------------------
# synthesize_channel (deterministic fallback + LLM parse + idempotency)
# ---------------------------------------------------------------------------


def test_synthesize_channel_deterministic_closes_channel(db_path, isolated_vault, monkeypatch):
    cid = _seed_channel(db_path, "synth-room", msgs=6, idle_hours=48)
    monkeypatch.setattr(channel_synthesis, "_generate_text", lambda prompt: None)

    res = channel_synthesis.synthesize_channel(cid, db_path=db_path)
    assert res["ok"] is True and res["already"] is False
    assert res["memory_id"].startswith("mem_")
    assert res["tier"] == "deterministic"

    row = swarm_store.get_channel(cid, db_path=db_path)
    assert row["status"] == "closed" and row["memory_id"] == res["memory_id"]
    assert "coordination" in row["summary"]  # deterministic summary = topic head

    note = isolated_vault / f"{res['memory_id']}.md"
    assert note.is_file()
    text = note.read_text(encoding="utf-8")
    assert "channel-conclusion" in text and "swarm" in text
    assert "decision" in text and "synth-room" in text
    assert "### Summary" in text and "### Conclusion" in text
    assert "channel:synth-room" in text


def test_synthesize_channel_llm_parse_and_idempotent(db_path, isolated_vault, monkeypatch):
    cid = _seed_channel(db_path, "llm-room", msgs=6, idle_hours=48)
    monkeypatch.setattr(
        channel_synthesis,
        "_generate_text",
        lambda prompt: (
            "SUMMARY: Agents agreed on plan X.\n"
            "DECISION: Ship plan X.\n"
            "CONCLUSION: The room converged on plan X after debate."
        ),
    )
    res = channel_synthesis.synthesize_channel(cid, db_path=db_path)
    assert res["ok"] is True and res["tier"] == "llm"

    row = swarm_store.get_channel(cid, db_path=db_path)
    assert "converged" in row["conclusion"]

    res2 = channel_synthesis.synthesize_channel(cid, db_path=db_path)
    assert res2["ok"] is True and res2["already"] is True
    assert res2["memory_id"] == res["memory_id"]


def test_synthesize_channel_empty_unknown_invalid(db_path, isolated_vault):
    swarm_store.create_channel("empty-room", "Empty", db_path=db_path)
    res = channel_synthesis.synthesize_channel("empty-room", db_path=db_path)
    assert res["ok"] is False and res["error"] == "CHANNEL_EMPTY"
    assert (
        channel_synthesis.synthesize_channel("ghost", db_path=db_path)["error"]
        == "CHANNEL_NOT_FOUND"
    )
    assert (
        channel_synthesis.synthesize_channel("bad/id", db_path=db_path)["error"]
        == "INVALID_CHANNEL_ID"
    )


def test_run_channel_synthesis_once_sweep_and_disabled(db_path, isolated_vault, monkeypatch):
    _seed_channel(db_path, "sweep-1", msgs=6, idle_hours=48)
    _seed_channel(db_path, "sweep-2", msgs=6, idle_hours=48)
    swarm_store.create_channel("sweep-fresh", "Fresh", db_path=db_path)
    monkeypatch.setattr(channel_synthesis, "_generate_text", lambda prompt: None)

    cfg = {
        "curator": {
            "channel_synthesis": {
                "enabled": True,
                "min_messages": 5,
                "idle_hours": 24,
                "max_channels_per_run": 10,
            }
        }
    }
    res = channel_synthesis.run_channel_synthesis_once(cfg, db_path=db_path)
    assert not res.get("disabled")
    assert len(res["synthesized"]) == 2 and res["errors"] == []
    assert res["candidates"] == 2
    for item in res["synthesized"]:
        assert swarm_store.get_channel(item["channel_id"], db_path=db_path)["status"] == "closed"

    cfg_off = {"curator": {"channel_synthesis": {"enabled": False}}}
    res2 = channel_synthesis.run_channel_synthesis_once(cfg_off, db_path=db_path)
    assert res2["disabled"] is True and res2["synthesized"] == []


# ---------------------------------------------------------------------------
# REST: POST /api/swarm/channels/{id}/finalize + ?status= filter
# ---------------------------------------------------------------------------


@pytest.fixture()
def api_client(monkeypatch, tmp_path):
    db_file = tmp_path / "swarm_api.db"
    monkeypatch.setattr(swarm_store, "_swarm_store_db_path", lambda: db_file)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "synth-secret-token")
    hdrs = {"Authorization": "Bearer synth-secret-token"}
    with TestClient(app) as test_client:
        yield test_client, db_file, hdrs


def test_finalize_endpoint_flow(api_client, isolated_vault, monkeypatch):
    client, db_file, hdrs = api_client
    monkeypatch.setattr(channel_synthesis, "_generate_text", lambda prompt: None)

    r_create = client.post(
        "/api/swarm/channels",
        headers=hdrs,
        json={
            "channel_id": "chan-fin",
            "name": "Finalize Room",
            "topic": "retro",
            "participants": ["bot-a"],
        },
    )
    assert r_create.status_code == 201, r_create.text
    assert r_create.json()["status"] == "open"
    for i in range(6):
        r_msg = client.post(
            "/api/swarm/channels/chan-fin/messages",
            headers=hdrs,
            json={"sender_slug": "bot-a", "content": f"finding {i}"},
        )
        assert r_msg.status_code == 201

    conn = swarm_store.get_swarm_store_conn(db_file)
    conn.execute(
        "UPDATE channels SET updated_at = ? WHERE channel_id = 'chan-fin';",
        (_old_iso(48),),
    )
    conn.commit()

    r_fin = client.post("/api/swarm/channels/chan-fin/finalize", headers=hdrs)
    assert r_fin.status_code == 200, r_fin.text
    body = r_fin.json()
    assert body["ok"] is True and body["memory_id"].startswith("mem_")
    assert body["status"] == "closed"

    r_again = client.post("/api/swarm/channels/chan-fin/finalize", headers=hdrs)
    assert r_again.status_code == 200
    assert r_again.json()["already"] is True
    assert r_again.json()["memory_id"] == body["memory_id"]

    assert client.post("/api/swarm/channels/ghost/finalize", headers=hdrs).status_code == 404
    assert client.post("/api/swarm/channels/chan.fin/finalize", headers=hdrs).status_code == 400

    r_closed = client.get("/api/swarm/channels?status=closed", headers=hdrs)
    assert r_closed.status_code == 200
    closed = r_closed.json()["channels"]
    assert [c["channel_id"] for c in closed] == ["chan-fin"]
    assert closed[0]["memory_id"] == body["memory_id"]
    assert closed[0]["status"] == "closed"

    r_open = client.get("/api/swarm/channels?status=open", headers=hdrs)
    open_ids = [c["channel_id"] for c in r_open.json()["channels"]]
    assert "chan-fin" not in open_ids

    # Auth still required.
    assert client.post("/api/swarm/channels/chan-fin/finalize").status_code == 401
    assert client.get("/api/swarm/channels?status=closed").status_code == 401


def test_list_channels_filters_reach_beyond_legacy_scan_cap(db_path):
    """>1000 older closed rows must not hide a newer match (plan 016): ``status``
    filters in SQL and topic/participant keyset-page past the old LIMIT 1000."""
    conn = swarm_store.get_swarm_store_conn(db_path)
    base = datetime.now(timezone.utc) - timedelta(hours=1)
    for i in range(1100):
        ts = (base + timedelta(seconds=i)).isoformat()
        conn.execute(
            "INSERT INTO channels"
            " (channel_id, name, topic, participants_json, acl_mode,"
            "  created_by, created_at, updated_at, status)"
            " VALUES (?, ?, ?, '[]', 'participants', 'tester', ?, ?, 'closed');",
            (f"c-old-{i:04d}", f"Old room {i}", "filler", ts, ts),
        )
    conn.commit()
    # The only topic/participant hits live on the newest rows.
    swarm_store.create_channel(
        "c-new-open",
        "Deploy coordination",
        topic="deploy window",
        participants=["bot-x"],
        db_path=db_path,
    )
    conn.execute("UPDATE channels SET topic = 'needle topic' WHERE channel_id = 'c-old-1099';")
    conn.commit()

    open_hits = swarm_store.list_channels(status="open", topic="deploy", db_path=db_path)
    assert [c["channel_id"] for c in open_hits] == ["c-new-open"]
    part_hits = swarm_store.list_channels(status="open", participant="bot-x", db_path=db_path)
    assert [c["channel_id"] for c in part_hits] == ["c-new-open"]
    # Topic-only scan must keyset-page through all 1100 closed rows.
    closed_hits = swarm_store.list_channels(status="closed", topic="needle", db_path=db_path)
    assert [c["channel_id"] for c in closed_hits] == ["c-old-1099"]
