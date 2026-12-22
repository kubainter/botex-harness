# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Schema v10 migration tests — swarm channel lifecycle columns (plan 110)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

import botex  # noqa: F401  # ensures the legacy alias finder is installed
from botex.core import swarm_store

_CHANNEL_LIFECYCLE_COLS = {"status", "summary", "conclusion", "memory_id", "closed_at"}


def _channel_cols(conn: sqlite3.Connection) -> set:
    return {r[1] for r in conn.execute("PRAGMA table_info(channels);").fetchall()}


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "swarm_store_v10.db"
    yield path
    swarm_store.close_swarm_store_dbs()


def test_fresh_db_has_lifecycle_columns_and_v10(db_path):
    conn = swarm_store.get_swarm_store_conn(db_path)
    assert swarm_store.SWARM_SCHEMA_VERSION == 11
    assert conn.execute("PRAGMA user_version;").fetchone()[0] == 11
    assert _CHANNEL_LIFECYCLE_COLS <= _channel_cols(conn)

    res = swarm_store.create_channel("v10-fresh", "Fresh", db_path=db_path)
    assert res["ok"] is True and res["status"] == "open"
    row = swarm_store.get_channel("v10-fresh", db_path=db_path)
    assert row["status"] == "open"
    assert row["summary"] == "" and row["conclusion"] == ""
    assert row["memory_id"] == "" and row["closed_at"] == ""


def test_v9_shaped_db_migrates_to_v10_preserving_rows(tmp_path):
    db = tmp_path / "v9_upgrade.db"
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(swarm_store._SCHEMA_V1_SQL)
        conn.executescript(swarm_store._SCHEMA_V4_SQL)
        conn.execute(
            "INSERT INTO channels"
            " (channel_id, name, topic, participants_json, acl_mode,"
            "  created_by, created_at, updated_at)"
            " VALUES ('old-chan', 'Old Room', 'legacy', '[]', 'open', 'tester',"
            " '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');"
        )
        conn.execute("PRAGMA user_version = 9;")
        conn.commit()
        assert _CHANNEL_LIFECYCLE_COLS.isdisjoint(_channel_cols(conn))

        swarm_store.migrate_swarm_store(conn)

        assert conn.execute("PRAGMA user_version;").fetchone()[0] == 11
        assert _CHANNEL_LIFECYCLE_COLS <= _channel_cols(conn)
        row = conn.execute(
            "SELECT status, summary, conclusion, memory_id, closed_at"
            " FROM channels WHERE channel_id = 'old-chan';"
        ).fetchone()
        assert row["status"] == "open"
        assert row["summary"] == "" and row["conclusion"] == ""
        assert row["memory_id"] == "" and row["closed_at"] == ""
    finally:
        conn.close()
    swarm_store.close_swarm_store_dbs()


def test_migrate_v10_idempotent(db_path):
    conn = swarm_store.get_swarm_store_conn(db_path)
    swarm_store.migrate_swarm_store(conn)
    swarm_store.migrate_swarm_store(conn)
    assert conn.execute("PRAGMA user_version;").fetchone()[0] == 11
    assert _CHANNEL_LIFECYCLE_COLS <= _channel_cols(conn)
