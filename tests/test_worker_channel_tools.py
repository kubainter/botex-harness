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


def test_channel_id_wired_through_run_botex_task_mcp_and_cloud(monkeypatch, tmp_path: Path) -> None:
    """Caller-supplied channel_id and channel_sender_slug reach _run_botex_task_once across all surfaces."""
    from unittest.mock import AsyncMock

    import server as botex_server
    from botex.server import server_cloud

    # 1. run_botex_task forwards channel_id and channel_sender_slug.
    captured_once: dict = {}

    async def _fake_once(**kwargs):
        captured_once.update(kwargs)
        return {"ok": True, "status": "DONE", "summary": "ok"}

    monkeypatch.setattr(engine, "_run_botex_task_once", _fake_once)
    monkeypatch.setattr(engine, "resolve_workspace", lambda ws="": str(tmp_path))
    monkeypatch.setattr(engine, "workspace_unmappable_reason", lambda ws="": None)
    monkeypatch.setattr(engine, "_active_workspace_freeze", lambda *a, **k: None)
    monkeypatch.setattr(
        engine,
        "resolve_provider",
        lambda prov="": ("nvidia", {"models": ["mock/model"]}),
    )
    res = asyncio.run(
        engine.run_botex_task(
            task="join arena",
            workspace_dir=str(tmp_path),
            provider="nvidia",
            model="mock/model",
            channel_id="  arena-wired  ",
            channel_sender_slug="  botex-arena  ",
        )
    )
    assert res["ok"] is True
    assert captured_once["channel_id"] == "arena-wired"
    assert captured_once["channel_sender_slug"] == "botex-arena"

    # 2. run_subagent forwards both fields to run_botex_task.
    captured_sub: dict = {}

    async def _fake_run_botex_task(**kwargs):
        captured_sub.update(kwargs)
        return {"ok": True, "status": "DONE", "summary": "ok"}

    monkeypatch.setattr(botex_server, "run_botex_task", _fake_run_botex_task)
    monkeypatch.setattr(botex_server, "resolve_workspace", lambda ws="": str(tmp_path))
    monkeypatch.setattr(botex_server, "_resolve_edge_or_miss", lambda *a, **k: (None, None))
    monkeypatch.setattr(botex_server, "_workspace_unmappable_or_none", lambda *a, **k: None)
    monkeypatch.setattr(
        botex_server,
        "resolve_provider",
        lambda p="": ("nvidia", {"models": ["mock/model"]}),
    )
    out = asyncio.run(
        botex_server.run_subagent(
            task="join arena",
            workspace_dir=str(tmp_path),
            provider="nvidia",
            mode="readonly",
            channel_id="arena-wired",
            channel_sender_slug="botex-arena",
        )
    )
    assert out.structured_content["ok"] is True
    assert captured_sub["channel_id"] == "arena-wired"
    assert captured_sub["channel_sender_slug"] == "botex-arena"

    # 3. start_task persists and schedules both fields for _background_task.
    started: dict = {}

    async def _fake_bg(task_id: str, kwargs: dict):
        started.update(kwargs)

    monkeypatch.setattr(botex_server, "_background_task", _fake_bg)
    monkeypatch.setattr(botex_server, "_persist_task_entry", AsyncMock())
    monkeypatch.setattr(botex_server, "_cleanup_tasks", lambda: None)

    async def _exercise_start():
        payload = await botex_server.start_task(
            task="join arena",
            workspace_dir=str(tmp_path),
            provider="nvidia",
            mode="readonly",
            channel_id="arena-wired",
            channel_sender_slug="botex-arena",
        )
        tid = payload["task_id"]
        try:
            task_obj = botex_server._TASKS[tid]["async_task"]
            await task_obj
        finally:
            botex_server._TASKS.pop(tid, None)

    asyncio.run(_exercise_start())
    assert started["channel_id"] == "arena-wired"
    assert started["channel_sender_slug"] == "botex-arena"

    # 4. Cloud TaskCreateRequest + _run_task_worker forward both fields.
    captured_cloud: dict = {}

    async def _fake_cloud_run(**kwargs):
        captured_cloud.update(kwargs)
        return {"ok": True, "status": "DONE", "summary": "ok"}

    req = server_cloud.TaskCreateRequest(
        task="join arena",
        provider="nvidia",
        mode="readonly",
        channel_id="arena-wired",
        channel_sender_slug="botex-arena",
    )
    tid = "chanwire01"
    server_cloud._TASKS[tid] = {
        "task_id": tid,
        "task": req.task,
        "request": req.model_dump(exclude_none=True),
        "status": "QUEUED",
        "created_at": 0.0,
        "finished_at": None,
        "result": None,
        "result_data": None,
        "async_task": None,
    }
    monkeypatch.setattr(server_cloud, "run_botex_task", _fake_cloud_run)
    monkeypatch.setattr(server_cloud, "_save_task_persistent", lambda *a, **k: None)
    try:
        asyncio.run(server_cloud._run_task_worker(tid, req))
    finally:
        server_cloud._TASKS.pop(tid, None)
    assert captured_cloud["channel_id"] == "arena-wired"
    assert captured_cloud["channel_sender_slug"] == "botex-arena"


def test_channel_tools_registered_in_capabilities_for_readonly_mode() -> None:
    from botex.core.capabilities import (
        MODES,
        TOOL_REGISTRY,
        async_check_agency_policy,
        check_agency_policy,
    )

    for tool_name in ("channel_messages", "channel_post"):
        assert tool_name in TOOL_REGISTRY
        for mode in ("readonly", "edit"):
            caps = MODES[mode]
            assert check_agency_policy(tool_name, caps, confirm_fn=None) == ""
            assert asyncio.run(async_check_agency_policy(tool_name, caps, confirm_fn=None)) == ""


def test_engine_dispatches_channel_messages_and_channel_post_end_to_end(
    monkeypatch, tmp_path: Path
) -> None:
    """Real engine loop + LocalToolExecutor read and post inside a readonly channel worker."""
    import json
    from types import SimpleNamespace

    db_path = _seed_channel(tmp_path, "arena-e2e", acl_mode="open", participants=["botex-e2e"])
    swarm_store.post_channel_message(
        "arena-e2e",
        "antigravity",
        "opening brief for e2e test",
        sender_origin="antigravity@test",
        db_path=db_path,
    )
    monkeypatch.setattr(swarm_store, "_swarm_store_db_path", lambda: db_path)

    seen_prompts: list[str] = []
    responses = [
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content="",
                        tool_calls=[
                            SimpleNamespace(
                                id="call_read",
                                function=SimpleNamespace(
                                    name="channel_messages",
                                    arguments=json.dumps({"channel_id": "arena-e2e", "limit": 10}),
                                ),
                            )
                        ],
                    ),
                    finish_reason="tool_calls",
                )
            ],
            usage=None,
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content="",
                        tool_calls=[
                            SimpleNamespace(
                                id="call_post",
                                function=SimpleNamespace(
                                    name="channel_post",
                                    arguments=json.dumps(
                                        {
                                            "channel_id": "arena-e2e",
                                            "content": "native post from readonly worker",
                                        }
                                    ),
                                ),
                            )
                        ],
                    ),
                    finish_reason="tool_calls",
                )
            ],
            usage=None,
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content="STATUS: DONE\nposted natively to arena-e2e",
                        tool_calls=None,
                    ),
                    finish_reason="stop",
                )
            ],
            usage=None,
        ),
    ]

    class _FakeClient:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        async def _create(self, **kwargs):
            seen_prompts.append(json.dumps(kwargs.get("messages", []), ensure_ascii=False))
            return responses.pop(0)

    monkeypatch.setattr(engine, "build_async_client", lambda *a, **k: _FakeClient())
    monkeypatch.setattr(
        engine,
        "resolve_provider",
        lambda prov="": ("nvidia", {"models": ["mock/model"]}),
    )
    monkeypatch.setattr(engine, "resolve_model_candidates", lambda *a, **k: ["mock/model"])
    monkeypatch.setattr(engine, "check_model_price", lambda *a, **k: (True, ""))
    monkeypatch.setattr(engine, "check_model_tools", lambda *a, **k: (True, ""))
    monkeypatch.setattr(engine, "check_budget_limit", lambda *a, **k: (False, 0.0))
    monkeypatch.setattr(engine, "log_run", lambda **kw: {"cost_usd": 0.0})
    monkeypatch.setattr(engine, "print_run_summary", lambda *a, **k: None)
    monkeypatch.setattr(engine, "resolve_workspace", lambda ws="": str(tmp_path))
    monkeypatch.setattr(engine, "workspace_unmappable_reason", lambda ws="": None)
    monkeypatch.setattr(engine, "_active_workspace_freeze", lambda *a, **k: None)
    monkeypatch.setattr(
        engine,
        "load_config",
        lambda *a, **k: {
            "engine": {"require_zdr": False},
            "providers": {"nvidia": {"models": ["mock/model"]}},
        },
    )

    res = asyncio.run(
        engine.run_botex_task(
            task="Read arena-e2e and post one reply.",
            workspace_dir=str(tmp_path),
            provider="nvidia",
            model="mock/model",
            api_key="test-key",
            allow_non_zdr=True,
            mode="readonly",
            max_turns=4,
            channel_id="arena-e2e",
            channel_sender_slug="botex-e2e",
        )
    )
    assert res["ok"] is True, res
    assert res["status"] == "DONE"
    assert len(seen_prompts) >= 2
    assert "opening brief for e2e test" in seen_prompts[1]
    assert "untrusted_channel_message" in seen_prompts[1]
    assert "native post from readonly worker" in seen_prompts[2]

    msgs = swarm_store.list_channel_messages("arena-e2e", limit=10, db_path=db_path)
    assert len(msgs) == 2
    assert msgs[1]["sender_slug"] == "botex-e2e"
    assert "native post from readonly worker" in msgs[1]["content"]
