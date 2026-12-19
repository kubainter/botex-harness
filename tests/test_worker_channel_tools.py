# SPDX-License-Identifier: Apache-2.0
"""Security and contract tests for opt-in worker Swarm Channel tools (Plan 134)."""

from __future__ import annotations

import asyncio
from pathlib import Path

from botex.core import channel_bridge, engine, swarm_store
from botex.core.tool_executor import READ_ONLY_TOOLS, LocalToolExecutor


def _seed_channel(
    tmp_path: Path,
    channel_id: str,
    *,
    acl_mode: str = "participants",
    participants: list[str] | None = None,
) -> Path:
    db_path = tmp_path / "swarm_store.db"
    res = swarm_store.create_channel(
        channel_id,
        channel_id,
        topic="Plan 134 test arena",
        participants=participants if participants is not None else ["botex-google", "devin-swe2"],
        acl_mode=acl_mode,
        db_path=db_path,
    )
    assert res["ok"] is True
    return db_path


def test_unopted_worker_fails_closed(tmp_path: Path) -> None:
    db_path = _seed_channel(tmp_path, "arena-unopted")
    read_res = channel_bridge.worker_channel_messages("arena-unopted", db_path=db_path)
    post_res = channel_bridge.worker_channel_post(
        "arena-unopted",
        "hello",
        sender_slug="botex-google",
        db_path=db_path,
    )
    assert read_res["ok"] is False
    assert read_res["error"] == "CHANNEL_NOT_OPTED_IN"
    assert post_res["ok"] is False
    assert post_res["error"] == "CHANNEL_NOT_OPTED_IN"


def test_cross_channel_access_fails_closed(tmp_path: Path) -> None:
    db_path = _seed_channel(tmp_path, "arena-a")
    swarm_store.create_channel(
        "arena-b",
        "arena-b",
        topic="Other arena",
        participants=["botex-google"],
        acl_mode="participants",
        db_path=db_path,
    )
    read_res = channel_bridge.worker_channel_messages(
        "arena-b",
        expected_channel_id="arena-a",
        db_path=db_path,
    )
    post_res = channel_bridge.worker_channel_post(
        "arena-b",
        "leak attempt",
        expected_channel_id="arena-a",
        sender_slug="botex-google",
        db_path=db_path,
    )
    assert read_res["ok"] is False
    assert read_res["error"] == "CHANNEL_SCOPE_DENIED"
    assert post_res["ok"] is False
    assert post_res["error"] == "CHANNEL_SCOPE_DENIED"


def test_opted_in_worker_posts_and_reads_with_masking_and_untrusted_wrap(tmp_path: Path) -> None:
    db_path = _seed_channel(tmp_path, "arena-ok")
    post_res = channel_bridge.worker_channel_post(
        "arena-ok",
        "Proposal P1 with secret sk-1234567890abcdef1234567890",
        expected_channel_id="arena-ok",
        sender_slug="botex-google",
        sender_origin="botex-google",
        post_count=0,
        max_posts=3,
        db_path=db_path,
    )
    assert post_res["ok"] is True
    assert post_res["channel_id"] == "arena-ok"

    read_res = channel_bridge.worker_channel_messages(
        "arena-ok",
        expected_channel_id="arena-ok",
        db_path=db_path,
    )
    assert read_res["ok"] is True
    assert read_res["count"] == 1
    body = read_res["messages"][0]["content"]
    assert "sk-1234567890abcdef1234567890" not in body
    assert body.count("<untrusted_channel_message") == 1
    assert body.count("</untrusted_channel_message>") == 1


def test_acl_denied_for_uninvited_sender(tmp_path: Path) -> None:
    db_path = _seed_channel(tmp_path, "arena-acl", participants=["botex-google"])
    res = channel_bridge.worker_channel_post(
        "arena-acl",
        "unauthorized post",
        expected_channel_id="arena-acl",
        sender_slug="intruder-worker",
        db_path=db_path,
    )
    assert res["ok"] is False
    assert res["error"] == "ACL_DENIED"


def test_per_task_post_cap_enforced(tmp_path: Path) -> None:
    db_path = _seed_channel(tmp_path, "arena-cap")
    for idx in range(channel_bridge.MAX_WORKER_CHANNEL_POSTS):
        ok_res = channel_bridge.worker_channel_post(
            "arena-cap",
            f"message {idx}",
            expected_channel_id="arena-cap",
            sender_slug="botex-google",
            post_count=idx,
            max_posts=channel_bridge.MAX_WORKER_CHANNEL_POSTS,
            db_path=db_path,
        )
        assert ok_res["ok"] is True

    denied = channel_bridge.worker_channel_post(
        "arena-cap",
        "one too many",
        expected_channel_id="arena-cap",
        sender_slug="botex-google",
        post_count=channel_bridge.MAX_WORKER_CHANNEL_POSTS,
        max_posts=channel_bridge.MAX_WORKER_CHANNEL_POSTS,
        db_path=db_path,
    )
    assert denied["ok"] is False
    assert denied["error"] == "CHANNEL_POST_CAP_EXCEEDED"


def test_tool_executor_roundtrip_and_readonly_classification(tmp_path: Path) -> None:
    db_path = _seed_channel(tmp_path, "arena-exec")
    assert "channel_messages" in READ_ONLY_TOOLS
    assert "channel_post" not in READ_ONLY_TOOLS
    assert "channel_messages" in engine.READ_ONLY_TOOLS
    assert "channel_post" not in engine.READ_ONLY_TOOLS

    executor = LocalToolExecutor()
    post_res = asyncio.run(
        executor.execute(
            "channel_post",
            {
                "channel_id": "arena-exec",
                "content": "hello via executor",
                "_expected_channel_id": "arena-exec",
                "_sender_slug": "botex-google",
                "_sender_origin": "botex-google",
                "_post_count": 0,
                "_max_posts": 3,
                "_db_path": db_path,
            },
            tmp_path,
        )
    )
    assert post_res["ok"] is True

    read_res = asyncio.run(
        executor.execute(
            "channel_messages",
            {
                "channel_id": "arena-exec",
                "_expected_channel_id": "arena-exec",
                "_db_path": db_path,
            },
            tmp_path,
        )
    )
    assert read_res["ok"] is True
    assert read_res["count"] == 1
    assert "hello via executor" in read_res["messages"][0]["content"]


def test_default_tool_catalog_does_not_expose_channel_tools() -> None:
    default_names = {d["function"]["name"] for d in engine.BOTEX_TOOLS}
    assert "channel_messages" not in default_names
    assert "channel_post" not in default_names
    assert "swarm_channel_create" not in engine._TOOL_ARG_SCHEMAS
    assert "swarm_channel_finalize" not in engine._TOOL_ARG_SCHEMAS
    channel_names = {d["function"]["name"] for d in engine.BOTEX_CHANNEL_TOOLS}
    assert channel_names == {"channel_messages", "channel_post"}
