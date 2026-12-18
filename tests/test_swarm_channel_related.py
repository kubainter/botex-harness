# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Channel topic dedup tests: related endpoint + create-time warning (plan 111)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import botex  # noqa: F401  # ensures the legacy alias finder is installed
import botex.server.server_cloud as server_cloud
from botex.core import swarm_store
from botex.server.server_cloud import app


@pytest.fixture(autouse=True)
def _block_lifespan_project_migration(monkeypatch):
    """Stub the warmup backfill so TestClient lifespan never migrates the real vault."""
    monkeypatch.setattr(
        "botex.ops.migrate_projects.ensure_projects_migrated",
        lambda *args, **kwargs: {"ok": True, "roots": [], "total_updated": 0},
    )


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "swarm_related.db"
    yield path
    swarm_store.close_swarm_store_dbs()


@pytest.fixture()
def api_client(monkeypatch, tmp_path):
    db_file = tmp_path / "swarm_related_api.db"
    monkeypatch.setattr(swarm_store, "_swarm_store_db_path", lambda: db_file)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "related-secret-token")
    monkeypatch.setattr(
        server_cloud,
        "search_memory",
        lambda **kwargs: {"ok": True, "count": 0, "memories": []},
    )
    hdrs = {"Authorization": "Bearer related-secret-token"}
    with TestClient(app) as test_client:
        yield test_client, db_file, hdrs
    swarm_store.close_swarm_store_dbs()


# ---------------------------------------------------------------------------
# (a) Store-level topic token filter
# ---------------------------------------------------------------------------


def test_list_channels_topic_token_overlap(db_path):
    swarm_store.create_channel(
        "chan-deploy", "Deploy Room", topic="deploy coordination", db_path=db_path
    )
    swarm_store.create_channel("chan-wallet", "Wallet Room", topic="wallet UI", db_path=db_path)

    hits = swarm_store.list_channels(topic="deploy", db_path=db_path)
    assert [c["channel_id"] for c in hits] == ["chan-deploy"]

    assert swarm_store.list_channels(topic="monetization", db_path=db_path) == []
    # No topic filter -> unchanged full listing.
    assert len(swarm_store.list_channels(db_path=db_path)) == 2
    # Empty/short-token queries match nothing but do not crash.
    assert swarm_store.list_channels(topic="ab", db_path=db_path) == []
    # Overlap via the channel name (not just the topic field).
    name_hits = swarm_store.list_channels(topic="wallet", db_path=db_path)
    assert [c["channel_id"] for c in name_hits] == ["chan-wallet"]


# ---------------------------------------------------------------------------
# (b) GET /api/swarm/channels/related
# ---------------------------------------------------------------------------


def test_related_endpoint_requires_topic(api_client):
    client, _, hdrs = api_client
    assert client.get("/api/swarm/channels/related", headers=hdrs).status_code == 422
    assert client.get("/api/swarm/channels/related?topic=ab", headers=hdrs).status_code == 422


def test_related_endpoint_channel_hit_and_empty_vault(api_client):
    client, _, hdrs = api_client
    r_create = client.post(
        "/api/swarm/channels",
        headers=hdrs,
        json={"channel_id": "chan-rel", "name": "Deploy Room", "topic": "deploy coordination"},
    )
    assert r_create.status_code == 201, r_create.text

    r = client.get("/api/swarm/channels/related?topic=deploy", headers=hdrs)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert "vault" in body and isinstance(body["vault"], list)
    ids = [c["channel_id"] for c in body["channels"]]
    assert "chan-rel" in ids
    assert body["count"] == len(body["channels"]) + len(body["vault"])

    r_none = client.get("/api/swarm/channels/related?topic=monetization", headers=hdrs)
    assert r_none.status_code == 200
    assert r_none.json()["channels"] == []


def test_related_endpoint_vault_projection(api_client, monkeypatch):
    client, _, hdrs = api_client

    def _fake_search(**kwargs):
        if kwargs.get("tag") == "channel-conclusion":
            return {
                "ok": True,
                "count": 1,
                "memories": [
                    {
                        "id": "mem_aaa",
                        "title": "Deploy debate conclusion",
                        "kind": "lesson",
                        "preview": "agents agreed to ship",
                        "content": "FULL PRIVATE NOTE CONTENT",
                        "confidence": 0.9,
                        "scope": "global",
                        "project": "swarm",
                        "timestamp": "2026-01-01T00:00:00",
                        "path": "x.md",
                    }
                ],
            }
        if kwargs.get("kind") == "decision":
            return {
                "ok": True,
                "count": 1,
                "memories": [
                    {
                        "id": "mem_bbb",
                        "title": "Arena manifest",
                        "kind": "decision",
                        "preview": "arena on deploy",
                        "content": "PRIVATE",
                    },
                    {  # duplicate of the first hit across the second query
                        "id": "mem_aaa",
                        "title": "Deploy debate conclusion",
                        "kind": "lesson",
                        "preview": "agents agreed to ship",
                    },
                ],
            }
        return {"ok": True, "count": 0, "memories": []}

    monkeypatch.setattr(server_cloud, "search_memory", _fake_search)

    r = client.get("/api/swarm/channels/related?topic=deploy", headers=hdrs)
    assert r.status_code == 200, r.text
    vault = r.json()["vault"]
    # Deduped by memory id across the two queries.
    assert [v["memory_id"] for v in vault] == ["mem_aaa", "mem_bbb"]
    for hit in vault:
        assert set(hit.keys()) == {"memory_id", "title", "kind", "snippet"}
        assert "content" not in hit and "score" not in hit
    assert vault[0]["snippet"] == "agents agreed to ship"


# ---------------------------------------------------------------------------
# (c) POST /api/swarm/channels additive `related` block
# ---------------------------------------------------------------------------


def test_create_response_related_block(api_client):
    client, _, hdrs = api_client
    r_first = client.post(
        "/api/swarm/channels",
        headers=hdrs,
        json={"channel_id": "chan-one", "name": "Room One", "topic": "deploy coordination"},
    )
    assert r_first.status_code == 201, r_first.text
    first = r_first.json()
    assert "related" in first
    # Nothing pre-exists, and the just-created channel is excluded.
    assert first["related"]["count"] == 0
    assert first["related"]["channels"] == []

    r_second = client.post(
        "/api/swarm/channels",
        headers=hdrs,
        json={"channel_id": "chan-two", "name": "Room Two", "topic": "deploy coordination"},
    )
    assert r_second.status_code == 201, r_second.text
    second = r_second.json()
    assert second["related"]["count"] >= 1
    rel_ids = [c["channel_id"] for c in second["related"]["channels"]]
    assert "chan-one" in rel_ids
    assert "chan-two" not in rel_ids

    r_unique = client.post(
        "/api/swarm/channels",
        headers=hdrs,
        json={"channel_id": "chan-uniq", "name": "Solo", "topic": "zzqqxx unique"},
    )
    assert r_unique.status_code == 201, r_unique.text
    assert r_unique.json()["related"]["count"] == 0

    # Duplicate channel_id still 409s, unchanged behavior.
    r_dup = client.post(
        "/api/swarm/channels",
        headers=hdrs,
        json={"channel_id": "chan-one", "name": "Again", "topic": "deploy"},
    )
    assert r_dup.status_code == 409


# ---------------------------------------------------------------------------
# (d) Regression: participant filter unchanged
# ---------------------------------------------------------------------------


def test_participant_filter_regression(api_client):
    client, _, hdrs = api_client
    client.post(
        "/api/swarm/channels",
        headers=hdrs,
        json={
            "channel_id": "chan-p1",
            "name": "P1",
            "topic": "alpha",
            "participants": ["bot-x"],
        },
    )
    client.post(
        "/api/swarm/channels",
        headers=hdrs,
        json={
            "channel_id": "chan-p2",
            "name": "P2",
            "topic": "beta",
            "participants": ["bot-y"],
        },
    )
    r = client.get("/api/swarm/channels?participant=bot-x", headers=hdrs)
    assert r.status_code == 200, r.text
    assert [c["channel_id"] for c in r.json()["channels"]] == ["chan-p1"]
