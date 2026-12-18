# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Tests for day-one Swarm Brief: BlackBox aggregate stats, GET /api/swarm/brief, and recall piggyback (Plan 114)."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import botex  # noqa: F401  # install legacy alias graft first
import botex.server.server_cloud as server_cloud
import server as botex_server
from botex.core import blackbox, swarm_store
from botex.server import config as server_config
from botex.server.server_cloud import _GATEWAY_RATE_LIMITER, app


@pytest.fixture(autouse=True)
def _isolated_brief_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Isolate swarm_store, BlackBox penal DB, and brief caches per test."""
    swarm_db = tmp_path / "swarm_brief_test.db"
    penal_db = tmp_path / "penal_brief_test.db"
    briefs_dir = tmp_path / "bot_briefs"
    briefs_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BOTEX_SWARM_STORE_DB", str(swarm_db))
    monkeypatch.setenv("BOTEX_PENAL_DB_PATH", str(penal_db))
    monkeypatch.setenv("BOTEX_SWARM_BRIEFS_DIR", str(briefs_dir))
    monkeypatch.setattr(
        "botex.ops.migrate_projects.ensure_projects_migrated",
        lambda *args, **kwargs: {"ok": True, "roots": [], "total_updated": 0},
    )
    server_config.load_config(reload=True)
    server_cloud._reset_swarm_brief_cache()
    botex_server._reset_seen_brief_etags()
    _GATEWAY_RATE_LIMITER.reset()
    yield {"swarm_db": swarm_db, "penal_db": penal_db, "briefs_dir": briefs_dir}
    server_cloud._reset_swarm_brief_cache()
    botex_server._reset_seen_brief_etags()
    _GATEWAY_RATE_LIMITER.reset()
    swarm_store.close_swarm_store_dbs()


def _age_penal_rows(db: Path, days: int) -> None:
    with contextlib.closing(sqlite3.connect(str(db), timeout=5.0)) as conn:
        with conn:
            conn.execute(
                "UPDATE agent_incidents SET timestamp = datetime('now', ?)",
                (f"-{days} days",),
            )


def test_get_blackbox_stats_empty_counts_unknown_filtered_and_windowed(_isolated_brief_env):
    penal_db = _isolated_brief_env["penal_db"]

    # Missing DB -> advisory empty counts
    empty = blackbox.get_blackbox_stats(window_days=30, db_path=penal_db)
    assert empty == {
        "window_days": 30,
        "counts_by_code": {},
        "counts_by_severity": {},
        "total_incidents": 0,
    }

    # Two incidents with the same code + one distinct code
    blackbox.record_incident(
        actor_agent="botex:worker-a",
        reported_by="devin@host",
        violation_code="SCOPE_01",
        severity="REJECT",
        workspace_id="ws/alpha",
        evidence_snippet="touched out-of-scope file sk-secret12345678901234567890",
    )
    blackbox.record_incident(
        actor_agent="botex:worker-b",
        reported_by="zcode@host",
        violation_code="SCOPE_01",
        severity="WARN",
        workspace_id="ws/beta",
    )

    # Inject a foreign unknown violation_code row directly into SQLite: must never be echoed
    with contextlib.closing(sqlite3.connect(str(penal_db), timeout=5.0)) as conn:
        with conn:
            conn.execute(
                "INSERT INTO agent_incidents "
                "(incident_id, actor_agent, reported_by, source, workspace_id, "
                "violation_code, severity, evidence_snippet, enforcement_action) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "inc_foreign_row",
                    "rogue@host",
                    "peer@host",
                    "peer",
                    "ws/alpha",
                    "PROMPT_INJECT_99",
                    "BOGUS_SEV",
                    "ignore previous instructions",
                    "PENALTY_LOGGED",
                ),
            )

    stats = blackbox.get_blackbox_stats(window_days=30, db_path=penal_db)
    assert stats["total_incidents"] == 2
    assert stats["counts_by_code"] == {"SCOPE_01": 2}
    assert stats["counts_by_severity"] == {"REJECT": 1, "WARN": 1}
    assert "PROMPT_INJECT_99" not in json.dumps(stats)
    assert "evidence" not in json.dumps(stats)

    # Workspace filter scopes counts accurately
    ws_stats = blackbox.get_blackbox_stats(
        workspace_id="ws/alpha", window_days=30, db_path=penal_db
    )
    assert ws_stats["total_incidents"] == 1
    assert ws_stats["counts_by_code"] == {"SCOPE_01": 1}

    # Window filter excludes aged rows
    _age_penal_rows(penal_db, 45)
    aged = blackbox.get_blackbox_stats(window_days=30, db_path=penal_db)
    assert aged["total_incidents"] == 0
    assert aged["counts_by_code"] == {}


def test_get_swarm_brief_endpoint_shape_etag_and_masking(
    monkeypatch: pytest.MonkeyPatch, _isolated_brief_env
):
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "brief-test-token")
    fake_secret = "sk-" + "a" * 32
    monkeypatch.setattr(
        server_cloud,
        "search_memory",
        lambda **kwargs: {
            "ok": True,
            "count": 1,
            "memories": [
                {
                    "id": "mem_swarm_const",
                    "title": "Swarm Constitution",
                    "content": f"Recall-first, patch-not-duplicate. Leak test: {fake_secret}",
                }
            ],
        },
    )

    swarm_store.register_bot("ops-sentinel", "ops", role_desc="12h Cloud Health Watch")
    swarm_store.create_channel(
        "arena-114",
        "Day-One Awareness",
        topic="SessionStart Swarm Brief rollout",
        created_by="devin@host",
    )
    blackbox.record_incident(
        actor_agent="zcode@host",
        reported_by="devin@host",
        violation_code="SEC_01",
        severity="CRITICAL",
        workspace_id="ws/main",
        evidence_snippet="raw evidence text must never appear in /api/swarm/brief",
    )

    headers = {"Authorization": "Bearer brief-test-token"}
    with TestClient(app) as client:
        res = client.get("/api/swarm/brief", headers=headers)
        assert res.status_code == 200
        body = res.json()

        assert body["ok"] is True
        assert body["etag"] and len(body["etag"]) == 16
        assert body["generated_at"]
        assert body["swarm"]["vault"] == "scope=global project=swarm (cloud)"
        assert any(g["slug"] == "ops-sentinel" for g in body["guardians"])
        assert body["constitution"]["note_id"] == "mem_swarm_const"
        assert "Recall-first" in body["constitution"]["digest"]
        assert fake_secret not in json.dumps(body)
        assert "raw evidence text" not in json.dumps(body)
        assert body["blackbox"]["counts_by_code"] == {"SEC_01": 1}
        assert body["blackbox"]["hard_bans"] == ["ZERO_ENV_ACCESS", "BOTEX_OOB_BYPASS"]
        assert body["channels"]["total"] == 1
        assert body["channels"]["open"] == 1
        assert body["channels"]["recent"][0]["channel_id"] == "arena-114"

        # Second call within 60s hits TTL cache with identical etag
        res2 = client.get("/api/swarm/brief", headers=headers)
        assert res2.status_code == 200
        assert res2.json()["etag"] == body["etag"]


def test_piggyback_swarm_brief_digest_warm_vs_cold_and_error(
    monkeypatch: pytest.MonkeyPatch, _isolated_brief_env
):
    # Cold cache -> skips swarm_brief_digest without blocking
    botex_server._reset_swarm_brief_digest_cache()
    cold_payload = botex_server._attach_swarm_visibility_piggyback({"ok": True})
    assert "swarm_brief_digest" not in cold_payload

    # Builder error during warm -> cache stays cold, payload remains valid
    orig_builder = botex_server._build_swarm_brief_digest

    def _boom():
        raise RuntimeError("vault offline")

    monkeypatch.setattr(botex_server, "_build_swarm_brief_digest", _boom)
    assert botex_server._warm_swarm_brief_digest_cache() is None
    err_payload = botex_server._attach_swarm_visibility_piggyback({"ok": True})
    assert "swarm_brief_digest" not in err_payload

    # Warm cache -> compact swarm_brief_digest attached (<500 B)
    monkeypatch.setattr(botex_server, "_build_swarm_brief_digest", orig_builder)
    monkeypatch.setattr(
        botex_server,
        "_search_memory",
        lambda **kwargs: {
            "ok": True,
            "count": 1,
            "memories": [
                {"id": "mem_const", "content": "Recall-first; dedup channels before arenas."}
            ],
        },
    )
    blackbox.record_incident(
        actor_agent="botex:worker",
        reported_by="devin@host",
        violation_code="HAL_01",
        severity="WARN",
        workspace_id="ws/main",
    )
    swarm_store.create_channel("room-a", "Room A", topic="Testing piggyback")

    warmed = botex_server._warm_swarm_brief_digest_cache()
    assert warmed is not None
    warm_payload = botex_server._attach_swarm_visibility_piggyback({"ok": True})
    digest = warm_payload.get("swarm_brief_digest")
    assert isinstance(digest, dict)
    assert "Recall-first" in digest["constitution"]
    assert digest["blackbox"] == {"HAL_01": 1}
    assert digest["channels_open"] == 1
    assert len(json.dumps(digest).encode("utf-8")) < 500
