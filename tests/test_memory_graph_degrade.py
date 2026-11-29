# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Regression tests: GET /api/memory/graph degrades per vault dir.

A scope directory that exists but whose SQLite index cannot be opened must
skip only that directory — never fail the whole graph response.
"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from botex import memory as memory_module
from botex.server import server_cloud


@pytest.fixture
def client(monkeypatch):
    """TestClient fixture with unauthenticated environment."""
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN", raising=False)
    with TestClient(server_cloud.app) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def _block_lifespan_project_migration(monkeypatch):
    """Stub the warmup backfill so TestClient lifespan never migrates the real vault."""
    monkeypatch.setattr(
        "botex.ops.migrate_projects.ensure_projects_migrated",
        lambda *args, **kwargs: {"ok": True, "roots": [], "total_updated": 0},
    )


def _unreadable_vault(path: Path) -> Path:
    """Create ``index.db`` as a directory: sqlite3.connect fails identically on every OS."""
    path.mkdir(parents=True, exist_ok=True)
    (path / "index.db").mkdir()
    return path


def _pin_scope_dirs(monkeypatch: pytest.MonkeyPatch, dirs: list) -> None:
    """Point the graph loop and the health audit at the same prepared dirs."""

    def _fake(*_args, **_kwargs):
        return list(dirs)

    monkeypatch.setattr(server_cloud, "_resolve_scope_dirs", _fake)
    monkeypatch.setattr(memory_module, "_resolve_scope_dirs", _fake)


def _seed_two_notes(client: TestClient, ws: Path) -> str:
    """Seed the real local vault (<ws>/.botex/memory) with two linked notes."""
    first = client.post(
        "/api/memory",
        json={
            "workspace_dir": str(ws),
            "title": "Node A",
            "content": "Links to [[node_b_target]].",
            "kind": "decision",
            "tags": ["alpha"],
            "scope": "local",
        },
    ).json()
    assert first.get("ok") is True

    second = client.post(
        "/api/memory",
        json={
            "workspace_dir": str(ws),
            "memory_id": "node_b_target",
            "title": "Node B",
            "content": f"Links back to [[{first.get('id')}]].",
            "kind": "lesson",
            "tags": ["beta"],
            "scope": "local",
        },
    ).json()
    assert second.get("ok") is True
    return str(first["id"])


def test_graph_skips_unreadable_scope_dir(client, monkeypatch, tmp_path):
    """Mixed scope: the healthy dir still serves nodes; the unreadable one is skipped."""
    node_a = _seed_two_notes(client, tmp_path)
    local_dir = tmp_path / ".botex" / "memory"
    assert local_dir.is_dir()
    broken_dir = _unreadable_vault(tmp_path / "broken_global_vault")
    _pin_scope_dirs(monkeypatch, [(local_dir, "local"), (broken_dir, "global")])

    resp = client.get(f"/api/memory/graph?workspace_dir={tmp_path}&scope=all")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    node_ids = {n["id"] for n in data["nodes"]}
    assert {node_a, "node_b_target"}.issubset(node_ids)
    assert len(data["edges"]) >= 2
    assert "health" in data
    assert broken_dir.name in data["skipped_dirs"]


def test_graph_all_dirs_unreadable_returns_empty_ok(client, monkeypatch, tmp_path):
    """Every scope dir unreadable still yields ok=True with empty lists, not a 500."""
    broken_local = _unreadable_vault(tmp_path / ".botex" / "memory")
    broken_global = _unreadable_vault(tmp_path / "broken_global_vault")
    _pin_scope_dirs(monkeypatch, [(broken_local, "local"), (broken_global, "global")])

    resp = client.get(f"/api/memory/graph?workspace_dir={tmp_path}&scope=all")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["nodes"] == []
    assert data["edges"] == []
    assert set(data["skipped_dirs"]) == {broken_local.name, broken_global.name}


def test_graph_unexpected_error_still_raises(client, monkeypatch, tmp_path):
    """Only OperationalError/OSError degrade — unexpected exceptions remain bugs."""
    local_dir = tmp_path / ".botex" / "memory"
    local_dir.mkdir(parents=True)
    _pin_scope_dirs(monkeypatch, [(local_dir, "local")])

    def _boom(_mem_dir):
        raise ValueError("index corrupt in an unexpected way")

    monkeypatch.setattr(server_cloud, "_get_index_db", _boom)

    with pytest.raises(ValueError, match="unexpected way"):
        client.get(f"/api/memory/graph?workspace_dir={tmp_path}&scope=local")


def test_graph_healthy_scope_response_shape_unchanged(client, monkeypatch, tmp_path):
    """Baseline: all dirs readable -> key set identical to the pre-change contract."""
    node_a = _seed_two_notes(client, tmp_path)
    local_dir = tmp_path / ".botex" / "memory"
    assert local_dir.is_dir()
    _pin_scope_dirs(monkeypatch, [(local_dir, "local")])

    resp = client.get(f"/api/memory/graph?workspace_dir={tmp_path}&scope=all")
    assert resp.status_code == 200
    data = resp.json()
    assert set(data.keys()) == {"ok", "nodes", "edges", "health"}
    assert {n["id"] for n in data["nodes"]} >= {node_a, "node_b_target"}
