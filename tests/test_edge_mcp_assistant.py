# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Contract tests for the default-closed Edge MCP tool assistant (Plan 130)."""

from __future__ import annotations

import asyncio

from botex.edge.mcp_assistant import (
    DEFAULT_MAX_RESPONSE_CHARS,
    MCPAssistantService,
    MCPToolPolicy,
)


class FakeBridge:
    def __init__(self, result="ok", *, delay_s: float = 0.0):
        self.result = result
        self.delay_s = delay_s
        self.calls: list[tuple[str, dict]] = []

    async def call_tool(self, name: str, arguments: dict):
        self.calls.append((name, dict(arguments)))
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


def test_default_closed_policy_and_contract_proposal_never_executes() -> None:
    policy = MCPToolPolicy(readonly_tools=frozenset({"custom_lookup"}))
    assert policy.classify(" search_docs ") == "readonly"
    assert policy.classify("list_events") == "readonly"
    assert policy.classify("CUSTOM_LOOKUP") == "readonly"
    for mutating in ("create_event", "delete_file", "send_email", "unknown_tool"):
        assert policy.classify(mutating) == "mutating"

    bridge = FakeBridge()
    svc = MCPAssistantService(bridge_client=bridge, policy=policy)
    for tool_name in ("create_event", "delete_file", "send_email"):
        outcome = asyncio.run(
            svc.execute_or_propose(
                tool_name,
                {"title": "x", "api_key": "sk-abcdefghijklmnopqrstuvwxyz"},
            )
        )
        assert outcome.status == "proposal"
        assert outcome.tool_name == tool_name
        assert outcome.approval_id.startswith("mcp-")
        assert "sk-abcdefghijklmnopqrstuvwxyz" not in outcome.masked_args_summary
    assert bridge.calls == []

    pending = svc.list_pending_proposals()
    assert len(pending) == 3
    assert all("arguments" not in item for item in pending)
    assert all(item["approval_id"].startswith("mcp-") for item in pending)


def test_readonly_tools_execute_with_secret_masking_timeout_and_size_cap() -> None:
    secret = "sk-abcdefghijklmnopqrstuvwxyz"
    bridge = FakeBridge((f"prefix {secret} " + "x" * 200, False))
    svc = MCPAssistantService(
        bridge_client=bridge,
        policy=MCPToolPolicy(timeout_s=1.0, max_response_chars=48),
    )
    outcome = asyncio.run(svc.execute_or_propose("search_docs", {"query": "botex"}))
    assert outcome.status == "executed"
    assert bridge.calls == [("search_docs", {"query": "botex"})]
    assert len(outcome.result_text) <= 48
    assert secret not in outcome.result_text

    string_bridge = FakeBridge("plain string result")
    svc_string = MCPAssistantService(bridge_client=string_bridge)
    plain = asyncio.run(svc_string.execute_or_propose("list_events", {}))
    assert plain.status == "executed"
    assert plain.result_text == "plain string result"

    slow_bridge = FakeBridge("too late", delay_s=0.2)
    slow_svc = MCPAssistantService(
        bridge_client=slow_bridge,
        policy=MCPToolPolicy(timeout_s=0.01),
    )
    timed_out = asyncio.run(slow_svc.execute_or_propose("get_status", {}))
    assert timed_out.status == "error"
    assert timed_out.error == "timeout"

    assert DEFAULT_MAX_RESPONSE_CHARS == 8000


def test_confirm_is_single_use_and_invalid_or_replayed_ids_fail_closed() -> None:
    bridge = FakeBridge(("mutated", False))
    svc = MCPAssistantService(bridge_client=bridge)
    proposal = asyncio.run(svc.execute_or_propose("create_event", {"title": "review"}))
    assert proposal.status == "proposal"

    invalid = asyncio.run(svc.confirm_tool("mcp-does-not-exist"))
    assert invalid.status == "rejected"
    assert invalid.error == "invalid_or_consumed_approval_id"
    assert bridge.calls == []

    confirmed = asyncio.run(svc.confirm_tool(proposal.approval_id))
    assert confirmed.status == "executed"
    assert confirmed.tool_name == "create_event"
    assert confirmed.result_text == "mutated"
    assert bridge.calls == [("create_event", {"title": "review"})]

    replayed = asyncio.run(svc.confirm_tool(proposal.approval_id))
    assert replayed.status == "rejected"
    assert replayed.error == "invalid_or_consumed_approval_id"
    assert len(bridge.calls) == 1


def test_cancel_and_unsafe_or_missing_bridge_paths_fail_closed() -> None:
    bridge = FakeBridge()
    svc = MCPAssistantService(bridge_client=bridge)
    proposal = asyncio.run(svc.execute_or_propose("delete_file", {"path": "a.txt"}))
    assert svc.cancel_proposal(proposal.approval_id) is True
    assert svc.cancel_proposal(proposal.approval_id) is False
    outcome = asyncio.run(svc.confirm_tool(proposal.approval_id))
    assert outcome.status == "rejected"
    assert bridge.calls == []

    unsafe = asyncio.run(svc.execute_or_propose("../bad_tool", {}))
    assert unsafe.status == "rejected"
    assert unsafe.error == "unsafe_tool_name"

    no_bridge = MCPAssistantService()
    missing = asyncio.run(no_bridge.execute_or_propose("search_docs", {}))
    assert missing.status == "error"
    assert missing.error == "bridge_client_unavailable"
