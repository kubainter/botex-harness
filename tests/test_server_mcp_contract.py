from __future__ import annotations

from pydantic import TypeAdapter

from server import SubagentTaskResult


def test_subagent_task_result_accepts_null_failure_kind_on_done() -> None:
    adapter = TypeAdapter(SubagentTaskResult)
    payload = {
        "ok": True,
        "task_id": "8cf2b059",
        "status": "DONE",
        "failure_kind": None,
        "summary": "OK",
        "files_touched": [],
        "steps": 1,
        "duration_s": 5.22,
        "cost_usd": 0.00464,
        "lines_added": 0,
        "lines_removed": 0,
        "attempts": [
            {
                "model": "google/gemini-3.1-pro-preview",
                "task_id": "8cf2b059",
                "status": "DONE",
                "failure_kind": None,
                "duration_s": 5.22,
                "cost_usd": 0.00464,
                "rolled_back": False,
                "rollback_verified": None,
                "zdr_enforced": False,
            }
        ],
        "fallback_from": None,
        "zdr_enforced": False,
    }
    validated = adapter.validate_python(payload)
    assert validated["ok"] is True
    assert validated["failure_kind"] is None
    assert validated["attempts"][0]["failure_kind"] is None
    assert validated["attempts"][0]["rollback_verified"] is None


def test_subagent_task_result_accepts_null_rollback_verified_on_api_error() -> None:
    adapter = TypeAdapter(SubagentTaskResult)
    payload = {
        "ok": False,
        "task_id": "230fdfb0",
        "status": "API_ERROR",
        "failure_kind": "provider_policy_denied",
        "message": "Error code: 403",
        "files_touched": [],
        "rollback_verified": None,
        "steps": 1,
        "duration_s": 0.73,
        "cost_usd": 0.0,
    }
    validated = adapter.validate_python(payload)
    assert validated["ok"] is False
    assert validated["failure_kind"] == "provider_policy_denied"
    assert validated["rollback_verified"] is None


def test_subagent_task_result_json_schema_preserves_keys() -> None:
    schema = TypeAdapter(SubagentTaskResult).json_schema()
    props = schema["properties"]
    for key in (
        "ok",
        "task_id",
        "status",
        "failure_kind",
        "rollback_verified",
        "attempts",
        "fallback_from",
    ):
        assert key in props


def test_mcp_search_memory_receipt_filter_and_status_visibility(tmp_path) -> None:
    import asyncio

    import server as botex_server
    from botex.memory.memory import save_memory, set_memory_status

    ws = str(tmp_path)
    durable = save_memory(
        title="Durable auth decision",
        content="Always enforce bearer check on auth routes.",
        kind="decision",
        tags=["auth"],
        scope="local",
        workspace_dir=ws,
    )
    receipt = save_memory(
        title="Auto receipt for auth task",
        content="Task completed for auth routes.",
        kind="handoff",
        tags=["task-receipt", "auto-handoff", "auth"],
        scope="local",
        workspace_dir=ws,
    )
    dep = save_memory(
        title="Old deprecated auth note",
        content="Legacy auth notes for auth routes.",
        kind="context",
        tags=["auth"],
        scope="local",
        workspace_dir=ws,
    )
    set_memory_status(workspace_dir=ws, memory_id=dep["id"], status="deprecated", scope="local")

    # Default excludes task-receipts and inactive entries
    default_res = asyncio.run(botex_server.search_memory(workspace_dir=ws, scope="local"))
    default_ids = {m["id"] for m in default_res["memories"]}
    assert durable["id"] in default_ids
    assert receipt["id"] not in default_ids
    assert dep["id"] not in default_ids

    # Explicit exclude_receipts=False returns receipts
    with_receipts = asyncio.run(
        botex_server.search_memory(workspace_dir=ws, scope="local", exclude_receipts=False)
    )
    assert receipt["id"] in {m["id"] for m in with_receipts["memories"]}

    # Explicit tag="task-receipt" returns receipts even with default exclude_receipts=True
    by_tag = asyncio.run(
        botex_server.search_memory(workspace_dir=ws, scope="local", tag="task-receipt")
    )
    assert receipt["id"] in {m["id"] for m in by_tag["memories"]}

    # status="deprecated" surfaces deprecated entries; status="all" returns both
    dep_res = asyncio.run(
        botex_server.search_memory(workspace_dir=ws, scope="local", status="deprecated")
    )
    assert dep["id"] in {m["id"] for m in dep_res["memories"]}
    all_res = asyncio.run(botex_server.search_memory(workspace_dir=ws, scope="local", status="all"))
    all_ids = {m["id"] for m in all_res["memories"]}
    assert durable["id"] in all_ids
    assert dep["id"] in all_ids

    # Invalid status is rejected cleanly
    bad_res = asyncio.run(
        botex_server.search_memory(workspace_dir=ws, scope="local", status="not_a_status")
    )
    assert bad_res["ok"] is False


def test_gather_recall_context_excludes_receipts_by_default(tmp_path) -> None:
    from botex.memory.memory import gather_recall_context, save_memory

    ws = str(tmp_path)
    durable = save_memory(
        title="Cache invalidation architecture",
        content="Cache invalidation uses TTL and explicit lock-protected eviction.",
        kind="decision",
        tags=["cache"],
        scope="local",
        workspace_dir=ws,
    )
    receipt = save_memory(
        title="Task receipt cache invalidation",
        content="Cache invalidation task receipt completed cleanly.",
        kind="handoff",
        tags=["task-receipt", "auto-handoff", "cache"],
        scope="local",
        workspace_dir=ws,
    )

    ctx = gather_recall_context(workspace_dir=ws, query="cache invalidation", scope="local")
    assert ctx["ok"] is True
    node_ids = {n["id"] for n in ctx["nodes"]}
    assert durable["id"] in node_ids
    assert receipt["id"] not in node_ids

    # Explicit topic="task-receipt" still allows receipt lookup
    rcpt_ctx = gather_recall_context(
        workspace_dir=ws, query="cache", topic="task-receipt", scope="local"
    )
    assert receipt["id"] in {n["id"] for n in rcpt_ctx["nodes"]}
