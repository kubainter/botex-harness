# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Regression tests: GET /api/memory/graph degrades per vault dir.

A scope directory that exists but whose SQLite index cannot be read must be
skipped as a whole — never fail the graph response, never contribute partial
nodes, and never leak server paths or raw exception text.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from botex import memory as memory_module
from botex.server import server_cloud

HEALTH_KEYS = {
    "total_nodes",
    "total_edges",
    "broken_count",
    "orphan_count",
    "cycle_count",
    "is_healthy",
}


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
    """Create ``index.db`` as a directory: sqlite3 fails identically on every OS."""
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


def _sqlite_error(tmp_path: Path, build) -> sqlite3.Error:
    """Produce a genuine sqlite3 error (keeps sqlite_errorname) by running ``build``."""
    with pytest.raises(sqlite3.Error) as info:
        build()
    return info.value


def _not_a_db_error(tmp_path: Path) -> sqlite3.Error:
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"this is not a sqlite database" * 16)

    def _open():
        sqlite3.connect(junk).execute("SELECT * FROM sqlite_master").fetchall()

    return _sqlite_error(tmp_path, _open)


def _schema_error(tmp_path: Path) -> sqlite3.Error:
    def _query():
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE a(x)")
        conn.execute("SELECT 1 FROM missing_table").fetchall()

    return _sqlite_error(tmp_path, _query)


def _dir_open_error(tmp_path: Path) -> sqlite3.Error:
    """The regression scenario itself (index.db is a directory): SQLITE_CANTOPEN_ISDIR."""
    as_dir = tmp_path / "as_dir" / "index.db"
    as_dir.mkdir(parents=True)
    return _sqlite_error(
        tmp_path, lambda: sqlite3.connect(as_dir).execute("SELECT * FROM sqlite_master").fetchall()
    )


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _ConnFailingOnEdges:
    """Serves the nodes query, then raises ``exc`` on the edges query."""

    def __init__(self, exc: Exception):
        self._exc = exc

    def execute(self, sql):
        if "memories_meta" in sql:
            return _Result(
                [
                    {
                        "id": "ghost_node",
                        "title": "Ghost",
                        "kind": "context",
                        "tags": "",
                        "status": "active",
                        "compiled_truth": 0,
                        "timestamp": "",
                        "project": "",
                    }
                ]
            )
        raise self._exc

    def close(self):
        pass


def test_graph_skips_unreadable_scope_dir(client, monkeypatch, tmp_path):
    """Mixed scope: the healthy dir still serves nodes; the unreadable one is skipped."""
    node_a = _seed_two_notes(client, tmp_path)
    local_dir = tmp_path / ".botex" / "memory"
    assert local_dir.is_dir()
    broken_dir = _unreadable_vault(tmp_path / "home" / ".botex" / "memory")
    _pin_scope_dirs(monkeypatch, [(local_dir, "local"), (broken_dir, "global")])

    resp = client.get(f"/api/memory/graph?workspace_dir={tmp_path}&scope=all")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    node_ids = {n["id"] for n in data["nodes"]}
    assert {node_a, "node_b_target"}.issubset(node_ids)
    assert len(data["edges"]) >= 2
    assert data["skipped_dirs"] == ["global:memory"]


def test_graph_all_dirs_unreadable_returns_empty_ok(client, monkeypatch, tmp_path):
    """Every scope dir unreadable still yields ok=True with empty lists, not a 500."""
    broken_local = _unreadable_vault(tmp_path / ".botex" / "memory")
    broken_global = _unreadable_vault(tmp_path / "home" / ".botex" / "memory")
    _pin_scope_dirs(monkeypatch, [(broken_local, "local"), (broken_global, "global")])

    resp = client.get(f"/api/memory/graph?workspace_dir={tmp_path}&scope=all")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["nodes"] == []
    assert data["edges"] == []
    # Default layout: both vaults are literally named "memory" — scope tells them apart.
    assert set(data["skipped_dirs"]) == {"local:memory", "global:memory"}


def test_graph_skipped_dir_contributes_nothing_on_mid_scan_failure(client, monkeypatch, tmp_path):
    """A vault that fails after its nodes were read is skipped atomically."""
    node_a = _seed_two_notes(client, tmp_path)
    local_dir = tmp_path / ".botex" / "memory"
    broken_dir = tmp_path / "home" / ".botex" / "memory"
    broken_dir.mkdir(parents=True)
    _pin_scope_dirs(monkeypatch, [(local_dir, "local"), (broken_dir, "global")])

    real_get = server_cloud._get_index_db
    failing = _ConnFailingOnEdges(_not_a_db_error(tmp_path))
    monkeypatch.setattr(
        server_cloud,
        "_get_index_db",
        lambda mem_dir: failing if Path(mem_dir) == broken_dir else real_get(mem_dir),
    )

    data = client.get(f"/api/memory/graph?workspace_dir={tmp_path}&scope=all").json()
    node_ids = {n["id"] for n in data["nodes"]}
    assert "ghost_node" not in node_ids
    assert {node_a, "node_b_target"}.issubset(node_ids)
    assert data["skipped_dirs"] == ["global:memory"]


def test_graph_damaged_index_degrades(client, monkeypatch, tmp_path):
    """A real 'file is not a database' index is an environment failure, not a 500."""
    node_a = _seed_two_notes(client, tmp_path)
    local_dir = tmp_path / ".botex" / "memory"
    damaged_dir = tmp_path / "home" / ".botex" / "memory"
    damaged_dir.mkdir(parents=True)
    (damaged_dir / "index.db").write_bytes(b"this is not a sqlite database" * 16)
    _pin_scope_dirs(monkeypatch, [(local_dir, "local"), (damaged_dir, "global")])

    resp = client.get(f"/api/memory/graph?workspace_dir={tmp_path}&scope=all")
    assert resp.status_code == 200
    data = resp.json()
    assert {n["id"] for n in data["nodes"]} >= {node_a, "node_b_target"}
    assert data["skipped_dirs"] == ["global:memory"]


def test_graph_schema_error_still_raises(client, monkeypatch, tmp_path):
    """Schema/code defects (plain SQLITE_ERROR) are bugs and must not be swallowed."""
    local_dir = tmp_path / ".botex" / "memory"
    local_dir.mkdir(parents=True)
    _pin_scope_dirs(monkeypatch, [(local_dir, "local")])
    monkeypatch.setattr(
        server_cloud, "_get_index_db", lambda _mem_dir: _ConnFailingOnEdges(_schema_error(tmp_path))
    )

    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        client.get(f"/api/memory/graph?workspace_dir={tmp_path}&scope=local")


def test_graph_unexpected_error_still_raises(client, monkeypatch, tmp_path):
    """Non-database exceptions remain bugs."""
    local_dir = tmp_path / ".botex" / "memory"
    local_dir.mkdir(parents=True)
    _pin_scope_dirs(monkeypatch, [(local_dir, "local")])

    def _boom(_mem_dir):
        raise ValueError("index corrupt in an unexpected way")

    monkeypatch.setattr(server_cloud, "_get_index_db", _boom)

    with pytest.raises(ValueError, match="unexpected way"):
        client.get(f"/api/memory/graph?workspace_dir={tmp_path}&scope=local")


def test_graph_degraded_response_has_declared_shape_and_no_leaks(client, monkeypatch, tmp_path):
    """Degraded responses keep the published health shape and carry no paths/raw errors."""
    _seed_two_notes(client, tmp_path)
    local_dir = tmp_path / ".botex" / "memory"
    broken_dir = _unreadable_vault(tmp_path / "home" / ".botex" / "memory")
    _pin_scope_dirs(monkeypatch, [(local_dir, "local"), (broken_dir, "global")])

    resp = client.get(f"/api/memory/graph?workspace_dir={tmp_path}&scope=all")
    data = resp.json()
    assert HEALTH_KEYS <= set(data["health"])
    assert "error" not in data["health"]
    assert str(tmp_path) not in resp.text
    assert "Graph health check failed" not in resp.text
    assert "unable to open" not in resp.text


def test_unreadable_index_error_classification(tmp_path):
    """Only environment-type failures degrade; code defects stay loud."""
    assert server_cloud._is_unreadable_index_error(_not_a_db_error(tmp_path)) is True
    assert server_cloud._is_unreadable_index_error(_schema_error(tmp_path)) is False
    assert server_cloud._is_unreadable_index_error(PermissionError("denied")) is True
    # Extended codes belong to the same family as their primary code.
    assert server_cloud._is_unreadable_index_error(_dir_open_error(tmp_path)) is True
    # An error without a code (e.g. hand-constructed) is not trusted as environmental.
    assert server_cloud._is_unreadable_index_error(sqlite3.OperationalError("mystery")) is False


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
    assert HEALTH_KEYS <= set(data["health"])
