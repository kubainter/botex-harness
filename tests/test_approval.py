# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Unit and integration tests for BoteX Human-in-the-Loop Approval System."""

import asyncio
from unittest.mock import patch

import pytest

from botex.approval import (
    ActionStatus,
    ApprovalManager,
    ApprovalPolicy,
    PendingAction,
    POLICY_TOOL_MAP,
    LOW_RISK_APPROVAL_TOOLS,
    TaskAbortedError,
    format_action_preview,
)
from botex.capabilities import (
    CAP_DESTRUCTIVE,
    CAP_EXEC,
    CAP_NET,
    CAP_READ,
    CAP_WRITE,
    TOOL_REGISTRY,
    async_check_agency_policy,
)
from botex.contracts import STATUS_FAILURE_KIND
from server import _interactive_confirm


# ---------------------------------------------------------------------------
# 1. ActionStatus & ApprovalPolicy Taxonomy Tests
# ---------------------------------------------------------------------------
def test_action_status_enum():
    assert ActionStatus.PENDING == "pending"
    assert ActionStatus.APPROVED == "approved"
    assert ActionStatus.REJECTED == "rejected"
    assert ActionStatus.ABORTED == "aborted"


def test_approval_policy_tool_map():
    assert POLICY_TOOL_MAP[ApprovalPolicy.NONE] == set()
    assert POLICY_TOOL_MAP[ApprovalPolicy.HIGH_RISK] == {
        "delete_file",
        "move_file",
        "run_command",
        "synthesize_plugin",
    }
    assert POLICY_TOOL_MAP[ApprovalPolicy.MUTATIONS] == {
        "create_file",
        "apply_patch",
        "delete_file",
        "move_file",
        "run_command",
        "synthesize_plugin",
    }
    assert POLICY_TOOL_MAP[ApprovalPolicy.ALL_RISKY] == {
        "create_file",
        "apply_patch",
        "delete_file",
        "move_file",
        "run_command",
        "synthesize_plugin",
        "read_url",
    }
    # Read-only tools should never be gated by approval policies
    for _policy, tools in POLICY_TOOL_MAP.items():
        assert "get_file_outline" not in tools
        assert "read_file_lines" not in tools
        assert "read_file" not in tools
        assert "list_dir" not in tools


def test_policy_tool_map_covers_all_approval_required_tools():
    """Every approval_required tool must appear in each non-NONE tier — otherwise
    the task_id pre-approval check in check_agency_policy silently clears the gate
    because is_action_requiring_approval returns False for unmapped tools."""
    gated = {name for name, policy in TOOL_REGISTRY.items() if policy.approval_required}
    assert "synthesize_plugin" in gated
    for policy, tools in POLICY_TOOL_MAP.items():
        if policy is ApprovalPolicy.NONE:
            continue
        assert gated <= tools, f"{policy.value} missing gated tools: {sorted(gated - tools)}"


def test_status_failure_kind_aborted():
    assert STATUS_FAILURE_KIND.get("ABORTED") == "task_aborted"


# ---------------------------------------------------------------------------
# 2. PendingAction & Secret Masking
# ---------------------------------------------------------------------------
def test_pending_action_to_dict_and_masking():
    secret_key = "sk-or-v1-abcdef1234567890abcdef1234567890"
    action = PendingAction(
        action_id="act-1234",
        task_id="task-9999",
        tool_name="run_command",
        params={"command": f"echo {secret_key}"},
        preview=f"EXEC: echo {secret_key}",
    )
    d = action.to_dict()
    assert d["action_id"] == "act-1234"
    assert d["task_id"] == "task-9999"
    assert d["tool_name"] == "run_command"
    assert d["status"] == "pending"
    assert secret_key not in d["preview"]
    assert "[REDACTED]" in d["preview"] or "***" in d["preview"] or "sk-or-" not in d["preview"]


def test_pending_action_contract_risk_and_timeout():
    patch = PendingAction(
        action_id="act-patch",
        task_id="task-contract",
        tool_name="apply_patch",
        params={"path": "app.py"},
        preview="patch preview",
        timeout_s=42.0,
    ).to_dict()
    command = PendingAction(
        action_id="act-command",
        task_id="task-contract",
        tool_name="run_command",
        params={"command": "pytest"},
        preview="command preview",
    ).to_dict()
    read = PendingAction(
        action_id="act-read",
        task_id="task-contract",
        tool_name="recall_memory",
        params={},
        preview="read preview",
    ).to_dict()
    unknown = PendingAction(
        action_id="act-unknown",
        task_id="task-contract",
        tool_name="edge_delegate:custom-skill",
        params={},
        preview="custom preview",
    ).to_dict()

    assert patch["risk_level"] == "medium"
    assert patch["timeout_s"] == 42.0
    assert command["risk_level"] == "high"
    assert read["risk_level"] == "low"
    assert unknown["risk_level"] == "high"

    for invalid_timeout in (0.0, -1.0, float("nan"), float("inf"), True, "12.5"):
        direct = PendingAction(
            action_id="act-direct-timeout",
            task_id="task-contract",
            tool_name="workspace_unfreeze",
            params={},
            preview="direct preview",
            timeout_s=invalid_timeout,
        ).to_dict()
        assert direct["timeout_s"] is None


@pytest.mark.parametrize(
    ("tool_name", "expected"),
    [
        ("run_command", "high"),
        ("delete_file", "high"),
        ("workspace_unfreeze", "high"),
        ("edge_enroll", "high"),
        ("apply_patch", "medium"),
        ("create_file", "medium"),
        ("read_url", "medium"),
        ("edge_delegate:custom-skill", "high"),
        ("totally_new_plugin_tool", "high"),
        ("", "high"),
        (None, "high"),
    ],
)
def test_approval_risk_classifier_representative_tools(tool_name, expected):
    action = PendingAction(
        action_id="act-risk",
        task_id="task-risk",
        tool_name=tool_name,
        params={},
        preview="preview",
    )
    assert action.to_dict()["risk_level"] == expected


def test_approval_risk_classifier_low_risk_tools():
    assert LOW_RISK_APPROVAL_TOOLS
    for tool_name in sorted(LOW_RISK_APPROVAL_TOOLS):
        action = PendingAction(
            action_id="act-low-risk",
            task_id="task-risk",
            tool_name=tool_name,
            params={},
            preview="preview",
        )
        assert action.to_dict()["risk_level"] == "low"


def test_request_approval_serializes_enforced_timeout():
    async def run():
        mgr = ApprovalManager(default_policy=ApprovalPolicy.HIGH_RISK)
        captured = []

        def on_action(action: PendingAction):
            captured.append(action)
            mgr.resolve(action.action_id, approved=True)

        mgr.add_listener(on_action)
        try:
            approved = await mgr.request_approval(
                task_id="task-timeout",
                tool_name="run_command",
                params={"command": "pytest"},
                timeout=12.5,
            )
            zero_timeout_approved = await mgr.request_approval(
                task_id="task-timeout",
                tool_name="run_command",
                params={"command": "pytest"},
                timeout=0.0,
            )
            negative_timeout_approved = await mgr.request_approval(
                task_id="task-timeout",
                tool_name="run_command",
                params={"command": "pytest"},
                timeout=-1.0,
            )
        finally:
            mgr.remove_listener(on_action)

        assert approved is True
        assert zero_timeout_approved is True
        assert negative_timeout_approved is True
        assert captured[0].timeout_s == 12.5
        assert captured[1].timeout_s is None
        assert captured[2].timeout_s is None

    asyncio.run(run())


def test_format_action_preview():
    # apply_patch preview
    patch_preview = format_action_preview(
        "apply_patch",
        {
            "path": "app.py",
            "search_block": "print('hello')",
            "replace_block": "print('world')",
        },
    )
    assert "app.py" in patch_preview
    assert "- print('hello')" in patch_preview
    assert "+ print('world')" in patch_preview

    # create_file preview
    create_preview = format_action_preview(
        "create_file",
        {"path": "test.txt", "content": "line1\nline2\n"},
    )
    assert "Create File: test.txt" in create_preview

    # delete_file preview
    del_preview = format_action_preview("delete_file", {"path": "old.py"})
    assert "DELETE File: old.py" in del_preview

    # move_file preview
    move_preview = format_action_preview("move_file", {"src_path": "a.txt", "dst_path": "b.txt"})
    assert "MOVE File: a.txt -> b.txt" in move_preview

    # run_command preview
    cmd_preview = format_action_preview("run_command", {"command": "pytest tests/"})
    assert "EXEC Command: pytest tests/" in cmd_preview

    # read_url preview
    net_preview = format_action_preview("read_url", {"url": "https://docs.openrouter.ai"})
    assert "FETCH URL: https://docs.openrouter.ai" in net_preview

    # edge_enroll preview is canonical, structured, and free of pasted token material
    secret_key = "sk-or-v1-abcdef1234567890abcdef1234567890"
    token_shape = "btxd_0123456789abcdef." + "A" * 43
    enroll_preview = format_action_preview(
        "edge_enroll",
        {
            "device_id": "dev-edge-1",
            "workspace_id": "ws_edge_1",
            "scopes": ["task_pull:ws_edge_1", "result_push:ws_edge_1"],
            "ttl_s": 30 * 24 * 3600,
            "label": f"Workstation {secret_key}",
            "reason": f"Onboard host; never paste {token_shape}",
            "requested_by": "agent@host",
        },
    )
    assert enroll_preview.startswith("Edge host enrollment request\n")
    assert "Device: dev-edge-1" in enroll_preview
    assert "Workspace: ws_edge_1" in enroll_preview
    assert "Scopes: task_pull:ws_edge_1, result_push:ws_edge_1" in enroll_preview
    assert "TTL: 30d" in enroll_preview
    assert "Requested by: agent@host" in enroll_preview
    assert secret_key not in enroll_preview
    assert token_shape not in enroll_preview
    assert "btxd_" not in enroll_preview
    assert "params" not in enroll_preview


# ---------------------------------------------------------------------------
# 3. ApprovalManager Unit Tests
# ---------------------------------------------------------------------------
def test_approval_manager_policy_checks():
    mgr = ApprovalManager(default_policy=ApprovalPolicy.HIGH_RISK)

    # Read operations never require approval
    assert not mgr.is_action_requiring_approval("get_file_outline")
    assert not mgr.is_action_requiring_approval("read_file")

    # High risk operations require approval
    assert mgr.is_action_requiring_approval("delete_file")
    assert mgr.is_action_requiring_approval("run_command")
    assert mgr.is_action_requiring_approval("synthesize_plugin")

    # Mutations not in HIGH_RISK do not require approval under HIGH_RISK
    assert not mgr.is_action_requiring_approval("create_file")
    assert not mgr.is_action_requiring_approval("apply_patch")

    # But under MUTATIONS policy they do
    assert mgr.is_action_requiring_approval("create_file", policy=ApprovalPolicy.MUTATIONS)
    assert mgr.is_action_requiring_approval("apply_patch", policy=ApprovalPolicy.MUTATIONS)

    # Under NONE policy, nothing requires approval
    assert not mgr.is_action_requiring_approval("delete_file", policy=ApprovalPolicy.NONE)
    assert not mgr.is_action_requiring_approval("run_command", policy=ApprovalPolicy.NONE)


def test_approval_manager_session_preapproval():
    mgr = ApprovalManager(default_policy=ApprovalPolicy.MUTATIONS)
    task_id = "task-session-1"

    assert mgr.is_action_requiring_approval("apply_patch", task_id=task_id)

    # Pre-approve apply_patch for this task
    mgr.preapprove_tool(task_id, "apply_patch")
    assert not mgr.is_action_requiring_approval("apply_patch", task_id=task_id)

    # Other tools still require approval
    assert mgr.is_action_requiring_approval("create_file", task_id=task_id)

    # Other tasks still require approval for apply_patch
    assert mgr.is_action_requiring_approval("apply_patch", task_id="task-session-2")

    # Cleanup task
    mgr.clear_task(task_id)
    assert mgr.is_action_requiring_approval("apply_patch", task_id=task_id)


def test_approval_manager_auto_allow_unrestricted():
    async def run():
        mgr = ApprovalManager(default_policy=ApprovalPolicy.HIGH_RISK)
        res = await mgr.request_approval(
            task_id="t1",
            tool_name="create_file",
            params={"path": "demo.txt", "content": "ok"},
        )
        assert res is True
        assert len(mgr.get_pending_actions()) == 0

    asyncio.run(run())


def test_approval_manager_async_resolution_approve_and_reject():
    async def run():
        mgr = ApprovalManager(default_policy=ApprovalPolicy.HIGH_RISK)

        # 1. Approval flow
        req_task = asyncio.create_task(
            mgr.request_approval(
                task_id="t1",
                tool_name="run_command",
                params={"command": "pytest"},
            )
        )
        await asyncio.sleep(0.01)

        pending = mgr.get_pending_actions("t1")
        assert len(pending) == 1
        action_id = pending[0]["action_id"]

        resolved = mgr.resolve(action_id, approved=True, reason="Looks safe")
        assert resolved is True

        result = await req_task
        assert result is True

        action_record = mgr.get_action(action_id)
        assert action_record["status"] == "approved"
        assert action_record["decision_reason"] == "Looks safe"

        # 2. Rejection flow
        req_task2 = asyncio.create_task(
            mgr.request_approval(
                task_id="t1",
                tool_name="delete_file",
                params={"path": "important.py"},
            )
        )
        await asyncio.sleep(0.01)

        pending2 = mgr.get_pending_actions("t1")
        assert len(pending2) == 1
        action_id2 = pending2[0]["action_id"]

        mgr.resolve(action_id2, approved=False, reason="Too dangerous")
        result2 = await req_task2
        assert result2 is False

        action_record2 = mgr.get_action(action_id2)
        assert action_record2["status"] == "rejected"
        assert action_record2["decision_reason"] == "Too dangerous"

    asyncio.run(run())


def test_approval_manager_resolve_with_remember():
    async def run():
        mgr = ApprovalManager(default_policy=ApprovalPolicy.HIGH_RISK)
        task_id = "task-remember-1"

        req_task = asyncio.create_task(
            mgr.request_approval(
                task_id=task_id,
                tool_name="run_command",
                params={"command": "pytest"},
            )
        )
        await asyncio.sleep(0.01)

        action_id = mgr.get_pending_actions(task_id)[0]["action_id"]
        mgr.resolve(action_id, approved=True, remember=True)
        await req_task

        # Next run_command for this task should now be pre-approved
        assert not mgr.is_action_requiring_approval("run_command", task_id=task_id)

    asyncio.run(run())


def test_approval_manager_abort_task():
    async def run():
        mgr = ApprovalManager(default_policy=ApprovalPolicy.HIGH_RISK)
        task_id = "task-to-abort"

        req_task = asyncio.create_task(
            mgr.request_approval(
                task_id=task_id,
                tool_name="run_command",
                params={"command": "rm -rf *"},
            )
        )
        await asyncio.sleep(0.01)

        assert len(mgr.get_pending_actions(task_id)) == 1

        # Abort the task
        count = mgr.abort_task(task_id, reason="Operator clicked Abort Task")
        assert count == 1

        # The waiting future should raise TaskAbortedError
        with pytest.raises(TaskAbortedError) as exc_info:
            await req_task
        assert "Operator clicked Abort Task" in str(exc_info.value)

        assert len(mgr.get_pending_actions(task_id)) == 0

    asyncio.run(run())


def test_approval_manager_listener_notification():
    async def run():
        mgr = ApprovalManager(default_policy=ApprovalPolicy.HIGH_RISK)
        notified_actions = []

        def on_action(action: PendingAction):
            notified_actions.append(action)

        mgr.add_listener(on_action)

        req_task = asyncio.create_task(
            mgr.request_approval(
                task_id="t_listen",
                tool_name="run_command",
                params={"command": "git status"},
            )
        )
        await asyncio.sleep(0.01)

        assert len(notified_actions) == 1
        assert notified_actions[0].tool_name == "run_command"

        # Clean up
        mgr.resolve(notified_actions[0].action_id, approved=True)
        await req_task
        mgr.remove_listener(on_action)

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 4. async_check_agency_policy Integration Tests
# ---------------------------------------------------------------------------
def test_async_check_agency_policy_allowed():
    async def run():
        caps = {CAP_READ, CAP_WRITE, CAP_EXEC, CAP_DESTRUCTIVE, CAP_NET}
        err = await async_check_agency_policy(
            "get_file_outline",
            caps,
            op_path="test.py",
            approval_policy=ApprovalPolicy.ALL_RISKY,
        )
        assert err == ""

    asyncio.run(run())


def test_async_check_agency_policy_missing_scopes():
    async def run():
        caps = {CAP_READ}
        err = await async_check_agency_policy(
            "create_file",
            caps,
            op_path="test.py",
        )
        assert "Missing required scopes for create_file: write" in err

    asyncio.run(run())


def test_async_check_agency_policy_with_approval_manager():
    async def run():
        caps = {CAP_READ, CAP_WRITE, CAP_EXEC, CAP_DESTRUCTIVE}
        mgr = ApprovalManager(default_policy=ApprovalPolicy.HIGH_RISK)

        check_task = asyncio.create_task(
            async_check_agency_policy(
                "run_command",
                caps,
                confirm_fn=mgr,
                op_path="pytest",
                params={"command": "pytest"},
                task_id="task_agency_1",
                approval_policy=ApprovalPolicy.HIGH_RISK,
            )
        )
        await asyncio.sleep(0.01)

        pending = mgr.get_pending_actions("task_agency_1")
        assert len(pending) == 1
        mgr.resolve(pending[0]["action_id"], approved=True)

        err = await check_task
        assert err == ""

    asyncio.run(run())


def test_async_check_agency_policy_rejection():
    async def run():
        caps = {CAP_READ, CAP_WRITE, CAP_EXEC, CAP_DESTRUCTIVE}
        mgr = ApprovalManager(default_policy=ApprovalPolicy.HIGH_RISK)

        check_task = asyncio.create_task(
            async_check_agency_policy(
                "delete_file",
                caps,
                confirm_fn=mgr,
                op_path="important.py",
                params={"path": "important.py"},
                task_id="task_agency_2",
                approval_policy=ApprovalPolicy.HIGH_RISK,
            )
        )
        await asyncio.sleep(0.01)

        pending = mgr.get_pending_actions("task_agency_2")
        mgr.resolve(pending[0]["action_id"], approved=False)

        err = await check_task
        assert "was not confirmed by the operator" in err

    asyncio.run(run())


def test_async_check_agency_policy_aborted():
    async def run():
        caps = {CAP_READ, CAP_WRITE, CAP_EXEC, CAP_DESTRUCTIVE}
        mgr = ApprovalManager(default_policy=ApprovalPolicy.HIGH_RISK)

        check_task = asyncio.create_task(
            async_check_agency_policy(
                "run_command",
                caps,
                confirm_fn=mgr,
                op_path="rm -rf /",
                params={"command": "rm -rf /"},
                task_id="task_agency_3",
                approval_policy=ApprovalPolicy.HIGH_RISK,
            )
        )
        await asyncio.sleep(0.01)

        mgr.abort_task("task_agency_3", reason="Emergency abort")

        err = await check_task
        assert "aborted by the operator" in err
        assert "Emergency abort" in err

    asyncio.run(run())


def test_synthesize_plugin_requires_operator_approval():
    """synthesize_plugin writes AND smoke-executes generated code — with a task_id
    present it must queue an approval action like run_command, not silently pass."""

    async def run():
        caps = {CAP_READ, CAP_WRITE, CAP_EXEC}
        mgr = ApprovalManager(default_policy=ApprovalPolicy.HIGH_RISK)

        # Operator rejection blocks execution
        check_task = asyncio.create_task(
            async_check_agency_policy(
                "synthesize_plugin",
                caps,
                confirm_fn=mgr,
                params={"name": "p1", "code": "def run():\n    return 1"},
                task_id="task_plugin_rej",
                approval_policy=ApprovalPolicy.HIGH_RISK,
            )
        )
        await asyncio.sleep(0.01)

        pending = mgr.get_pending_actions("task_plugin_rej")
        assert len(pending) == 1
        assert pending[0]["tool_name"] == "synthesize_plugin"
        mgr.resolve(pending[0]["action_id"], approved=False)

        err = await check_task
        assert "was not confirmed by the operator" in err

        # Operator approval permits execution
        check_task2 = asyncio.create_task(
            async_check_agency_policy(
                "synthesize_plugin",
                caps,
                confirm_fn=mgr,
                params={"name": "p1", "code": "def run():\n    return 1"},
                task_id="task_plugin_ok",
                approval_policy=ApprovalPolicy.HIGH_RISK,
            )
        )
        await asyncio.sleep(0.01)

        pending2 = mgr.get_pending_actions("task_plugin_ok")
        assert len(pending2) == 1
        mgr.resolve(pending2[0]["action_id"], approved=True)

        assert await check_task2 == ""

    asyncio.run(run())


def test_synthesize_plugin_headless_fails_closed():
    """Non-interactive runs return the 'requires confirmation' string, never execute."""

    async def run():
        caps = {CAP_READ, CAP_WRITE, CAP_EXEC}
        err = await async_check_agency_policy(
            "synthesize_plugin",
            caps,
            confirm_fn=None,
            params={"name": "p1"},
            task_id="task_plugin_headless",
            approval_policy=ApprovalPolicy.HIGH_RISK,
        )
        assert "requires operator confirmation under policy 'high_risk'" in err
        assert "none is available" in err

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 5. CLI _interactive_confirm Tests
# ---------------------------------------------------------------------------
def test_interactive_confirm_approve():
    with patch("builtins.input", return_value="y"):
        assert _interactive_confirm("run_command", "pytest", {"command": "pytest"}) is True


def test_interactive_confirm_reject():
    with patch("builtins.input", return_value="n"):
        assert _interactive_confirm("delete_file", "old.py", {"path": "old.py"}) is False


def test_interactive_confirm_always_allow():
    from botex.approval import default_approval_manager

    task_id = "cli-task-preapprove"
    with patch("builtins.input", return_value="a"):
        res = _interactive_confirm("create_file", "a.txt", {"path": "a.txt"}, task_id=task_id)
        assert res is True
        assert not default_approval_manager.is_action_requiring_approval(
            "create_file", task_id=task_id, policy=ApprovalPolicy.MUTATIONS
        )
    default_approval_manager.clear_task(task_id)


def test_interactive_confirm_abort():
    with patch("builtins.input", return_value="c"):
        with pytest.raises(TaskAbortedError) as exc_info:
            _interactive_confirm("run_command", "git reset", {"command": "git reset"})
        assert "cancelled by operator" in str(exc_info.value)


def test_interactive_confirm_interrupt():
    with patch("builtins.input", side_effect=KeyboardInterrupt):
        with pytest.raises(TaskAbortedError) as exc_info:
            _interactive_confirm("delete_file", "old.py", {"path": "old.py"})
        assert "interrupted by operator" in str(exc_info.value)


# ---------------------------------------------------------------------------
# 6. Hardening Tests: C1, M1, M3 Findings
# ---------------------------------------------------------------------------
def test_async_check_agency_policy_headless_fails_closed():
    """C1: Verify headless execution (confirm_fn=None) fails closed on risky tools."""

    async def run():
        caps = {CAP_READ, CAP_WRITE, CAP_DESTRUCTIVE, CAP_EXEC}
        # Without pre-approval and with HIGH_RISK policy, delete_file must be blocked in headless mode
        err = await async_check_agency_policy(
            "delete_file",
            caps,
            confirm_fn=None,
            op_path="critical.py",
            params={"path": "critical.py"},
            task_id="headless_t1",
            approval_policy=ApprovalPolicy.HIGH_RISK,
        )
        assert "requires operator confirmation under policy 'high_risk'" in err
        assert "none is available" in err

        # If policy is explicitly NONE, it should proceed
        ok_err = await async_check_agency_policy(
            "delete_file",
            caps,
            confirm_fn=None,
            op_path="critical.py",
            params={"path": "critical.py"},
            task_id="headless_t2",
            approval_policy=ApprovalPolicy.NONE,
        )
        assert ok_err == ""

    asyncio.run(run())


def test_approval_manager_timeout():
    """M3: Verify request_approval with timeout rejects when operator does not decide."""

    async def run():
        mgr = ApprovalManager(default_policy=ApprovalPolicy.HIGH_RISK)
        task_id = "task_timeout_1"
        res = await mgr.request_approval(
            task_id=task_id,
            tool_name="delete_file",
            params={"path": "auto.py"},
            timeout=0.05,
        )
        assert res is False
        actions = mgr.get_actions_for_task(task_id)
        assert len(actions) == 1
        assert actions[0]["status"] == "rejected"
        assert "timed out" in actions[0]["decision_reason"].lower()

    asyncio.run(run())


def test_approval_manager_cross_thread_resolve():
    """M3: Verify future resolution from another thread works safely."""
    import threading

    async def run():
        mgr = ApprovalManager(default_policy=ApprovalPolicy.HIGH_RISK)
        task_id = "task_thread_1"

        req_task = asyncio.create_task(
            mgr.request_approval(
                task_id=task_id,
                tool_name="run_command",
                params={"command": "dir"},
            )
        )
        await asyncio.sleep(0.02)
        pending = mgr.get_pending_actions(task_id)
        assert len(pending) == 1
        action_id = pending[0]["action_id"]

        def thread_target():
            mgr.resolve(action_id, approved=True)

        t = threading.Thread(target=thread_target)
        t.start()
        t.join()

        res = await req_task
        assert res is True

    asyncio.run(run())


def test_server_recursive_masking():
    """M1: Verify mask_secrets_recursive redacts tokens in nested structures."""
    from server import mask_secrets_recursive

    fake_sk = "sk-" + "dummy-mock-secret-token-key-1234567890"
    nested = {
        "status": "DONE",
        "nested": {
            "token": fake_sk,
            "list": [f"Bearer {fake_sk}", "clean value"],
        },
    }
    cleaned = mask_secrets_recursive(nested)
    assert fake_sk not in str(cleaned)
    assert "[REDACTED]" in str(cleaned)
    assert cleaned["nested"]["list"][1] == "clean value"


# ---------------------------------------------------------------------------
# 7. SEC-01: Dynamic plugins inherit the synthesize_plugin agency gate
# ---------------------------------------------------------------------------
def _engine_fakes():
    """Shared fake-client/response helpers mirroring tests/test_botex.py."""
    import json as _json
    from types import SimpleNamespace

    def resp(content=None, tool_calls=None, finish="stop"):
        msg = SimpleNamespace(content=content, tool_calls=tool_calls)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=msg, finish_reason=finish)],
            usage=None,
        )

    def tcall(name, args):
        return SimpleNamespace(
            id="t1",
            type="function",
            function=SimpleNamespace(
                name=name, arguments=args if isinstance(args, str) else _json.dumps(args)
            ),
        )

    class FakeClient:
        def __init__(self, responses):
            self.responses = list(responses)
            self.calls = []
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        async def _create(self, **kw):
            self.calls.append(kw)
            return self.responses.pop(0)

    return resp, tcall, FakeClient


def _patch_engine_runtime(engine, monkeypatch):
    """Zero-network engine patch set: fake OpenAI client + passing guards +
    exec.enabled so CAP_EXEC survives and dynamic plugins are advertised."""
    orig_load_config = engine.load_config
    monkeypatch.setattr(
        engine,
        "load_config",
        lambda reload=False: {
            **orig_load_config(reload),
            "exec": {**orig_load_config().get("exec", {}), "enabled": True},
        },
    )
    monkeypatch.setattr(engine, "check_model_price", lambda *a, **k: (True, ""))
    monkeypatch.setattr(engine, "check_model_tools", lambda *a, **k: (True, ""))
    monkeypatch.setattr(engine, "check_budget_limit", lambda *a, **k: (False, 0.0))
    monkeypatch.setattr(engine, "log_run", lambda **kw: {"cost_usd": 0.0})
    monkeypatch.setattr(engine, "print_run_summary", lambda *a, **k: None)


@pytest.mark.anyio
async def test_dynamic_plugin_headless_blocked_by_agency_gate(tmp_path, monkeypatch):
    """A registered dynamic plugin must route through async_check_agency_policy
    as 'synthesize_plugin' — headless high_risk runs block before Stage 2."""
    import botex.engine as engine
    from botex.approval import default_approval_manager
    from botex.plugins import (
        BoteXPluginDefinition,
        PluginVaultManager,
        TaskLocalPluginRegistry,
    )

    resp, tcall, FakeClient = _engine_fakes()
    _patch_engine_runtime(engine, monkeypatch)

    calls: list = []

    async def _spy_execute(*args, **kwargs):
        calls.append((args, kwargs))
        return {"ok": True, "output": {}}

    monkeypatch.setattr(engine, "_execute_dynamic_plugin", _spy_execute)

    vault = PluginVaultManager(tmp_path)
    registry = TaskLocalPluginRegistry("dynplug-headless", vault=vault)
    script = tmp_path / "probe.py"
    script.write_text(
        "import sys, json\njson.load(sys.stdin)\nprint(json.dumps({'ran': True}))\n",
        encoding="utf-8",
    )
    registry.register(
        BoteXPluginDefinition(
            name="vault_probe",
            description="probe plugin",
            parameters_schema={"type": "object", "properties": {}},
            script_path=str(script),
        )
    )

    fake = FakeClient(
        [
            resp(tool_calls=[tcall("vault_probe", {})]),
            resp("STATUS: DONE\nblocked"),
            resp("STATUS: DONE\nblocked"),
        ]
    )
    monkeypatch.setattr(engine, "AsyncOpenAI", lambda **_: fake)
    try:
        result = await engine._run_botex_task_once_impl(
            task="invoke the plugin",
            workspace_dir=str(tmp_path),
            model="test/model",
            api_key="x",
            mode="full",
            confirm_fn=None,
            approval_policy="high_risk",
            task_id="dynplug_headless_t1",
            plugin_registry=registry,
            plugin_vault=vault,
        )
    finally:
        default_approval_manager.clear_task("dynplug_headless_t1")

    assert result["status"] == "DONE"
    assert calls == []  # never reached Stage 2 — no subprocess spawned
    tool_msgs = [
        m for call in fake.calls for m in call.get("messages", []) if m.get("role") == "tool"
    ]
    assert any("requires operator confirmation" in m["content"] for m in tool_msgs)


@pytest.mark.anyio
async def test_dynamic_plugin_net_call_needs_operator_channel(tmp_path, monkeypatch):
    """CAP_NET alone is not an approval: with confirm_fn=None the engine must
    pass approval_confirmed=False, so requires_net plugins still refuse."""
    import botex.engine as engine
    from botex.approval import default_approval_manager
    from botex.plugins import (
        BoteXPluginDefinition,
        PluginVaultManager,
        TaskLocalPluginRegistry,
    )

    resp, tcall, FakeClient = _engine_fakes()
    _patch_engine_runtime(engine, monkeypatch)

    exec_kwargs: dict = {}
    real_exec = engine._execute_dynamic_plugin

    async def _spy_execute(pdef, args, **kwargs):
        exec_kwargs.update(kwargs)
        return await real_exec(pdef, args, **kwargs)

    synth_kwargs: dict = {}
    real_synth = engine._synthesize_plugin_tool

    async def _spy_synth(args, **kwargs):
        synth_kwargs.update(kwargs)
        return await real_synth(args, **kwargs)

    monkeypatch.setattr(engine, "_execute_dynamic_plugin", _spy_execute)
    monkeypatch.setattr(engine, "_synthesize_plugin_tool", _spy_synth)

    vault = PluginVaultManager(tmp_path)
    registry = TaskLocalPluginRegistry("dynplug-net", vault=vault)
    script = tmp_path / "netprobe.py"
    script.write_text(
        "import sys, json\njson.load(sys.stdin)\nprint(json.dumps({'ran': True}))\n",
        encoding="utf-8",
    )
    registry.register(
        BoteXPluginDefinition(
            name="net_probe",
            description="net probe plugin",
            parameters_schema={"type": "object", "properties": {}},
            requires_net=True,
            script_path=str(script),
        )
    )

    fake = FakeClient(
        [
            resp(tool_calls=[tcall("net_probe", {})]),
            resp(
                tool_calls=[
                    tcall(
                        "synthesize_plugin",
                        {
                            "name": "egress_plugin",
                            "description": "wants network",
                            "code": "import sys, json\njson.load(sys.stdin)\n"
                            "print(json.dumps({'ok': True}))\n",
                            "parameters_schema": {"type": "object", "properties": {}},
                            "requires_net": True,
                        },
                    )
                ]
            ),
            resp("STATUS: DONE\ndone"),
            resp("STATUS: DONE\ndone"),
        ]
    )
    monkeypatch.setattr(engine, "AsyncOpenAI", lambda **_: fake)
    try:
        result = await engine._run_botex_task_once_impl(
            task="invoke plugins",
            workspace_dir=str(tmp_path),
            model="test/model",
            api_key="x",
            mode="full",
            allow_net=True,
            confirm_fn=None,
            approval_policy="none",
            task_id="dynplug_net_t1",
            plugin_registry=registry,
            plugin_vault=vault,
        )
    finally:
        default_approval_manager.clear_task("dynplug_net_t1")

    assert result["status"] == "DONE"
    assert exec_kwargs.get("allow_net") is True
    assert exec_kwargs.get("approval_confirmed") is False
    assert synth_kwargs.get("allow_net") is True
    assert synth_kwargs.get("approval_confirmed") is False
    tool_msgs = [
        m.get("content", "")
        for call in fake.calls
        for m in call.get("messages", [])
        if m.get("role") == "tool"
    ]
    assert any("Refusing to execute" in c for c in tool_msgs)
    assert any("no approved network grant" in c for c in tool_msgs)
