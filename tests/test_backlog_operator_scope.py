from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from botex.core import swarm_store
from botex.server.server_cloud import app


@pytest.fixture()
def backlog_client(monkeypatch, tmp_path):
    db_file = tmp_path / "backlog_operator_scope.db"
    monkeypatch.setattr(swarm_store, "_swarm_store_db_path", lambda: db_file)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "operator-secret-token")
    monkeypatch.setenv("BOTEX_AGENT_TOKEN", "agent-secret-token")
    return TestClient(app)


def test_operator_lists_patches_and_deletes_cross_origin_backlog_items(backlog_client):
    operator_headers = {"Authorization": "Bearer operator-secret-token"}
    ears_headers = {
        "Authorization": "Bearer operator-secret-token",
        "X-Agent-Id": "ears",
        "X-Host": "workstation",
    }

    r_voice = backlog_client.post(
        "/api/backlog",
        headers=ears_headers,
        json={
            "item_id": "bl-voice-1",
            "workspace_id": "ws-alpha",
            "repo_hint": "harness",
            "transcript_masked": "check flaky tests tomorrow",
            "parsed_work_order": {"goal": "check flaky tests", "mode_request": "readonly"},
        },
    )
    assert r_voice.status_code == 201, r_voice.text
    assert r_voice.json()["host_origin"] == "ears@workstation"

    r_browser = backlog_client.post(
        "/api/backlog",
        headers=operator_headers,
        json={
            "item_id": "bl-browser-1",
            "workspace_id": "ws-beta",
            "transcript_masked": "review memory vault backlog",
        },
    )
    assert r_browser.status_code == 201, r_browser.text

    # Operator without X-Agent-Id sees items from all origins when host_origin is omitted.
    listed = backlog_client.get("/api/backlog", headers=operator_headers)
    assert listed.status_code == 200, listed.text
    ids = {item["item_id"] for item in listed.json()["items"]}
    assert ids == {"bl-voice-1", "bl-browser-1"}

    # Operator can also filter explicitly by a foreign host_origin.
    filtered = backlog_client.get(
        "/api/backlog?host_origin=ears@workstation",
        headers=operator_headers,
    )
    assert filtered.status_code == 200, filtered.text
    assert [item["item_id"] for item in filtered.json()["items"]] == ["bl-voice-1"]

    # Operator passing an invalid/reserved host_origin gets 400 rather than widening to all origins.
    bad_origin = backlog_client.get(
        "/api/backlog?host_origin=!!!",
        headers=operator_headers,
    )
    assert bad_origin.status_code == 400
    assert bad_origin.json()["detail"]["error"] == "invalid_host_origin"

    # Operator can patch a voice-origin item to dispatched.
    patched = backlog_client.patch(
        "/api/backlog/bl-voice-1",
        headers=operator_headers,
        json={"status": "dispatched"},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["status"] == "dispatched"

    # Operator can delete a voice-origin item.
    deleted = backlog_client.delete("/api/backlog/bl-voice-1", headers=operator_headers)
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["deleted"] is True


def test_non_operator_and_agent_id_remain_strictly_owner_scoped(backlog_client):
    ears_headers = {
        "Authorization": "Bearer operator-secret-token",
        "X-Agent-Id": "ears",
        "X-Host": "workstation",
    }
    other_agent_header = {
        "Authorization": "Bearer operator-secret-token",
        "X-Agent-Id": "devin",
        "X-Host": "other-box",
    }
    agent_token_headers = {
        "Authorization": "Bearer agent-secret-token",
        "X-Host": "worker-box",
    }

    created = backlog_client.post(
        "/api/backlog",
        headers=ears_headers,
        json={"item_id": "bl-ears-only", "transcript_masked": "private voice note"},
    )
    assert created.status_code == 201, created.text

    for caller_headers in (other_agent_header, agent_token_headers):
        # Listing without filter only returns caller's own origin (empty here).
        own_list = backlog_client.get("/api/backlog", headers=caller_headers)
        assert own_list.status_code == 200
        assert own_list.json()["items"] == []

        # Requesting another origin explicitly returns 403 forbidden_owner_scope.
        cross_list = backlog_client.get(
            "/api/backlog?host_origin=ears@workstation",
            headers=caller_headers,
        )
        assert cross_list.status_code == 403
        assert cross_list.json()["detail"]["error"] == "forbidden_owner_scope"

        # Cross-origin PATCH and DELETE return 404 item_not_found.
        cross_patch = backlog_client.patch(
            "/api/backlog/bl-ears-only",
            headers=caller_headers,
            json={"status": "dismissed"},
        )
        assert cross_patch.status_code == 404

        cross_delete = backlog_client.delete(
            "/api/backlog/bl-ears-only",
            headers=caller_headers,
        )
        assert cross_delete.status_code == 404


def test_backlog_status_validation_rejects_promoted_accepts_dispatched(backlog_client):
    operator_headers = {"Authorization": "Bearer operator-secret-token"}

    created = backlog_client.post(
        "/api/backlog",
        headers=operator_headers,
        json={"item_id": "bl-status-1", "transcript_masked": "promote me"},
    )
    assert created.status_code == 201

    bad_list = backlog_client.get("/api/backlog?status=promoted", headers=operator_headers)
    assert bad_list.status_code == 400
    assert bad_list.json()["detail"]["error"] == "invalid_status"

    bad_patch = backlog_client.patch(
        "/api/backlog/bl-status-1",
        headers=operator_headers,
        json={"status": "promoted"},
    )
    assert bad_patch.status_code == 400
    assert bad_patch.json()["detail"]["error"] == "invalid_status"

    ok_patch = backlog_client.patch(
        "/api/backlog/bl-status-1",
        headers=operator_headers,
        json={"status": "dispatched"},
    )
    assert ok_patch.status_code == 200
    assert ok_patch.json()["status"] == "dispatched"
