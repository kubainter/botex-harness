# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Tests for the caller-facing Swarm Channel MCP tools in server.py."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

import botex  # noqa: F401  # legacy alias graft must be installed first
import server as botex_server
from botex.core import swarm_store
from botex.server import config as server_config


@pytest.fixture(autouse=True)
def _isolated_swarm_env(monkeypatch, tmp_path: Path):
    """Redirect the swarm store into the pytest tmp tree."""
    monkeypatch.setenv("BOTEX_SWARM_STORE_DB", str(tmp_path / "swarm_store.db"))
    server_config.load_config(reload=True)
    yield
    monkeypatch.delenv("BOTEX_SWARM_STORE_DB", raising=False)
    swarm_store.close_swarm_store_dbs()
    server_config.load_config(reload=True)


def _create(channel_id: str = "chan_alpha", **kwargs) -> dict:
    args = {
        "name": "Alpha Room",
        "topic": "release coordination",
        "participants": ["devin", "zcode"],
    }
    args.update(kwargs)
    return asyncio.run(botex_server.swarm_channel_create(channel_id, **args))


def test_create_channel_happy_path():
    res = _create()
    assert res["ok"] is True
    assert res["channel_id"] == "chan_alpha"
    assert res["participants"] == ["devin", "zcode"]


def test_create_channel_duplicate_id():
    first = _create()
    assert first["ok"] is True
    dup = _create()
    assert dup["ok"] is False
    assert dup["error"] == "CHANNEL_EXISTS"
    assert dup["channel_id"] == "chan_alpha"
    assert "swarm_channel_list" in dup["message"]


def test_list_channels_returns_created_and_topic_filter_narrows():
    _create("chan_alpha", topic="release coordination")
    _create("chan_beta", name="Beta Room", topic="incident triage")
    all_res = asyncio.run(botex_server.swarm_channel_list())
    assert all_res["ok"] is True
    assert all_res["count"] == 2
    ids = {c["channel_id"] for c in all_res["channels"]}
    assert ids == {"chan_alpha", "chan_beta"}

    narrow = asyncio.run(botex_server.swarm_channel_list(topic="incident"))
    assert narrow["ok"] is True
    assert narrow["count"] == 1
    assert narrow["channels"][0]["channel_id"] == "chan_beta"

    participant = asyncio.run(botex_server.swarm_channel_list(participant="devin"))
    assert participant["ok"] is True
    assert participant["count"] == 2

    status = asyncio.run(botex_server.swarm_channel_list(status="open"))
    assert status["ok"] is True
    assert status["count"] == 2


def test_list_limit_is_clamped_to_valid_range():
    _create("chan_alpha")
    _create("chan_beta", name="Beta Room", topic="incident triage")

    low = asyncio.run(botex_server.swarm_channel_list(limit=0))
    assert low["ok"] is True
    assert low["count"] == 1

    high = asyncio.run(botex_server.swarm_channel_list(limit=999))
    assert high["ok"] is True
    assert high["count"] == 2


def test_post_then_messages_roundtrip_with_untrusted_wrapper():
    _create()
    posted = asyncio.run(
        botex_server.swarm_channel_post(
            "chan_alpha", "devin", "hello room", sender_origin="devin@test"
        )
    )
    assert posted["ok"] is True
    assert "</untrusted_channel_message>" in posted["message"]["content"]
    assert posted["message"]["untrusted"] is True

    msgs = asyncio.run(botex_server.swarm_channel_messages("chan_alpha"))
    assert msgs["ok"] is True
    assert msgs["count"] == 1
    assert "</untrusted_channel_message>" in msgs["messages"][0]["content"]
    assert "hello room" in msgs["messages"][0]["content"]


def test_messages_unknown_channel_returns_not_found():
    res = asyncio.run(botex_server.swarm_channel_messages("chan_missing"))
    assert res["ok"] is False
    assert res["error"] == "CHANNEL_NOT_FOUND"
    assert res["channel_id"] == "chan_missing"


def test_post_acl_denied_for_non_participant():
    _create()
    res = asyncio.run(botex_server.swarm_channel_post("chan_alpha", "outsider", "intruder"))
    assert res["ok"] is False
    assert res["error"] == "ACL_DENIED"


def test_post_unknown_channel_returns_not_found():
    res = asyncio.run(botex_server.swarm_channel_post("chan_missing", "devin", "hello"))
    assert res["ok"] is False
    assert res["error"] == "CHANNEL_NOT_FOUND"


def test_finalize_channel_synthesizes_and_closes(monkeypatch, tmp_path: Path):
    from botex import memory as mem_mod
    from botex.ops.curator import channel_synthesis

    global_dir = tmp_path / "global_mem"
    global_dir.mkdir()
    monkeypatch.setenv("BOTEX_GLOBAL_MEMORY_DIR", str(global_dir))
    server_config.load_config(reload=True)
    mem_mod.reset_memory_index_cache()
    monkeypatch.setattr(channel_synthesis, "_generate_text", lambda prompt: None)
    try:
        _create()
        asyncio.run(botex_server.swarm_channel_post("chan_alpha", "devin", "hello room"))
        res = asyncio.run(botex_server.swarm_channel_finalize("chan_alpha"))
        assert res["ok"] is True
        assert res["already"] is False
        assert res["memory_id"].startswith("mem_")
        assert res["tier"] == "deterministic"
        closed = asyncio.run(botex_server.swarm_channel_list(status="closed"))
        assert closed["count"] == 1
        assert closed["channels"][0]["channel_id"] == "chan_alpha"

        again = asyncio.run(botex_server.swarm_channel_finalize("chan_alpha"))
        assert again["ok"] is True
        assert again["already"] is True
        assert again["memory_id"] == res["memory_id"]
    finally:
        mem_mod.reset_memory_index_cache()
        server_config.load_config(reload=True)


def test_finalize_empty_channel_returns_channel_empty():
    _create()
    res = asyncio.run(botex_server.swarm_channel_finalize("chan_alpha"))
    assert res["ok"] is False
    assert res["error"] == "CHANNEL_EMPTY"
    assert res["channel_id"] == "chan_alpha"


def test_finalize_unknown_channel_returns_not_found():
    res = asyncio.run(botex_server.swarm_channel_finalize("chan_missing"))
    assert res["ok"] is False
    assert res["error"] == "CHANNEL_NOT_FOUND"
    assert res["channel_id"] == "chan_missing"
