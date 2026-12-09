# SPDX-License-Identifier: Apache-2.0

# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)

"""Hermetic tests for Plan 071 - edge-aware voice tools, Action Cards, deferred replay."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest

from botex.server.chat import extract_voice_action_card, execute_chat_tool
from botex.server.server_cloud import _handle_edge_assistant_chat_frame
from botex.voice.app import BotexEarsApp
from botex.voice.intent_router import VoiceIntentRouter, WorkOrderDraft
from botex.voice.types import Intent, IntentKind, OSDContractCard, VoiceEventName

EDGE_WS = "edge://dev1/ws1"
_LEAK = "token=abcdefghijklmnopqrstuvwxyz0123456789"


class _FakeEdgeExecutor:
    def __init__(self, content: str = "") -> None:
        self.content = content
        self.calls: List[Tuple[str, Dict[str, Any], Any]] = []

    async def execute(self, name: str, args: Dict[str, Any], root: Any, **kwargs: Any) -> str:
        self.calls.append((name, args, kwargs))
        return self.content


async def _run_tool(
    name: str,
    arguments: Dict[str, Any],
    executor: Optional[Any],
    **kwargs: Any,
) -> Any:
    return await execute_chat_tool(name, arguments, EDGE_WS, edge_executor=executor, **kwargs)


def test_execute_chat_tool_routes_readonly_to_edge_executor_and_masks_secrets() -> None:
    executor = _FakeEdgeExecutor(
        content=f"API_KEY=sk-abcdefghijklmnopqrstuvwxyz1234567890\n{_LEAK}\nplain"
    )

    read_out = asyncio.run(_run_tool("read_file", {"path": "src/app.py"}, executor))
    list_out = asyncio.run(_run_tool("list_dir", {}, executor))

    assert isinstance(read_out, str)
    assert "[REDACTED]" in read_out
    assert "sk-abcdefghijklmnopqrstuvwxyz1234567890" not in read_out
    assert "abcdefghijklmnopqrstuvwxyz0123456789" not in read_out
    assert read_out.endswith("plain")
    assert "plain" in list_out
    assert [(n, a["path"]) for n, a, _ in executor.calls] == [
        ("read_file", "src/app.py"),
        ("list_dir", "."),
    ]
    assert all(k.get("task_id") == "voice_chat" for _, _, k in executor.calls)


def test_execute_chat_tool_edge_fails_closed_without_executor() -> None:
    assert asyncio.run(_run_tool("read_file", {"path": "README.md"}, None)) == {
        "ok": False,
        "error": "edge_session_unavailable",
        "detail": "Edge workspace has no live executor; refusing cloud fallback.",
    }
    assert asyncio.run(_run_tool("get_file_outline", {"path": "README.md"}, None))["ok"] is False


def test_execute_chat_tool_blocks_sensitive_and_traversal_edge_paths() -> None:
    executor = _FakeEdgeExecutor(content="SECRET")
    blocked = [
        ".env",
        ".env.local",
        "../secret.txt",
        "/etc/passwd",
        "C:\\Windows\\win.ini",
        ".git/config",
        "%2e%2e/secret.txt",
        "credentials.toml",
        "key.pem",
    ]

    for path in blocked:
        res = asyncio.run(_run_tool("read_file", {"path": path}, executor))
        assert res["error"] == "voice_edge_path_blocked", path
        assert res["ok"] is False

    assert executor.calls == []


def test_execute_chat_tool_denies_mutating_tools_in_voice_readonly() -> None:
    for tool in ("save_memory", "edit_file", "run_command", "delete_memory"):
        res = asyncio.run(_run_tool(tool, {"path": "README.md"}, None, voice_readonly=True))
        assert res["error"] == "voice_readonly_tool_forbidden", tool
        assert res["ok"] is False


def test_extract_voice_action_card_parses_normalizes_and_strips_fence() -> None:
    reply = (
        "Mogę to zrobić.\n```action_card\n"
        + json.dumps(
            {
                "goal": "Review botex/voice and fix tests",
                "mode": "Yolo",
                "target_harness": "antigravity",
                "repo_hint": "harness",
                "cost_hint": "free",
            }
        )
        + "\n```\nDaj znać."
    )

    clean, card = extract_voice_action_card(reply, workspace_id="ws1")

    assert card == {
        "goal": "Review botex/voice and fix tests",
        "mode": "readonly",
        "target_harness": "botex",
        "repo_hint": "harness",
        "workspace_id": "ws1",
        "cost_hint": "free",
        "hold": True,
    }
    assert "action_card" not in clean
    assert "```" not in clean
    assert clean.startswith("Mogę to zrobić.")
    assert clean.endswith("Daj znać.")

    bad_clean, bad_card = extract_voice_action_card("Before\n```action_card\n{not json\n```\nAfter")
    assert bad_card is None
    assert "```" not in bad_clean

    assert extract_voice_action_card("no card here")[1] is None


class _RecordingEdgeSession:
    def __init__(self, executor: Any) -> None:
        self.device_id = "dev1"
        self.workspace_id = "ws1"
        self.executor = executor
        self.frames: List[Dict[str, Any]] = []

    async def send_frame(self, payload: Dict[str, Any], **kwargs: Any) -> None:
        self.frames.append(payload)


def test_handle_edge_assistant_chat_frame_forwards_edge_executor_and_action_card() -> None:
    executor = object()
    session = _RecordingEdgeSession(executor)
    seen: Dict[str, Any] = {}

    async def fake_stream(**kwargs: Any) -> Any:
        seen.update(kwargs)
        yield {
            "type": "voice_done",
            "reply": "Proponuję przegląd.",
            "action_card": {
                "goal": f"Review repo {_LEAK}",
                "mode": "edit",
                "target_harness": "devin",
                "repo_hint": "harness",
                "cost_hint": "low",
            },
        }

    async def _run() -> None:
        task = await _handle_edge_assistant_chat_frame(
            session,
            {
                "request_id": "req_1",
                "workspace_id": "ws1",
                "scope": "assistant:ws1",
                "text": "Zrób przegląd repo",
            },
            stream_fn=fake_stream,
        )
        assert task is not None
        await task

    asyncio.run(_run())

    assert seen["workspace_dir"] == EDGE_WS
    assert seen["edge_executor"] is executor
    done = next(f for f in session.frames if f["type"] == "assistant_chat_done")
    assert done["action_card"]["mode"] == "edit"
    assert done["action_card"]["target_harness"] == "devin"
    assert done["action_card"]["workspace_id"] == "ws1"
    assert done["action_card"]["hold"] is True
    assert done["action_card"]["goal"] == "Review repo [REDACTED]"
    assert "abcdefghijklmnopqrstuvwxyz0123456789" not in json.dumps(session.frames)


class _LoopbackTransport:
    def __init__(self, *, online: bool, card: bool = False) -> None:
        self.online = online
        self.card = card
        self.calls: List[Tuple[str, str, Optional[Dict[str, Any]]]] = []

    def __call__(
        self, method: str, path: str, body: Optional[Dict[str, Any]], headers: Dict[str, str]
    ) -> Tuple[int, Dict[str, Any]]:
        self.calls.append((method, path, body))
        if method == "GET" and path == "/workspaces":
            return 200, {"ok": True, "workspaces": [{"workspace_id": "ws1"}]}
        if path == "/assistant/chat":
            payload: Dict[str, Any] = {
                "ok": True,
                "reply": "Proponuję zlecenie.",
                "session_id": "vs_1",
            }
            if self.card:
                payload["action_card"] = {"goal": "Review repo", "target_harness": "devin"}
            return 200, payload
        if path == "/orders":
            return 200, {"ok": True, "status": "queued"}
        return 404, {"ok": False, "error": "not_found"}


def _write_daemon_info(swarm_home: Path) -> None:
    swarm_home.mkdir(parents=True, exist_ok=True)
    (swarm_home / "edge_daemon.json").write_text(
        json.dumps(
            {"port": 65148, "loopback_token": "tok", "device_id": "dev1", "workspaces": ["ws1"]}
        ),
        encoding="utf-8",
    )


def _card_draft() -> WorkOrderDraft:
    return WorkOrderDraft(
        order_id="voice-0123456789ab",
        goal="Review repo",
        mode_request="readonly",
        target_harness="devin",
        workspace_id="ws1",
        hold=True,
    )


def test_router_action_card_confirm_offline_and_replay(tmp_path: Path) -> None:
    transport = _LoopbackTransport(online=True, card=True)
    router = VoiceIntentRouter(
        swarm_home=tmp_path,
        transport=transport,
        resource_probe=lambda: SimpleNamespace(saturated=False, detail=""),
    )
    _write_daemon_info(tmp_path)

    reply, proposed = router.send_assistant_chat("zrób przegląd", workspace_id="ws1")
    assert proposed.status == "action_proposed"
    assert proposed.proposed_draft is not None
    assert proposed.proposed_draft.hold is True
    assert reply

    draft = proposed.proposed_draft
    transport.online = False
    queued = router.confirm_draft(draft)
    assert queued.status == "queued"
    orders = [c[2] for c in transport.calls if c[1] == "/orders"]
    assert len(orders) == 1 and orders[0]["hold"] is True
    assert router._deferred_queue.entries() == []

    # daemon offline: the confirmed draft is persisted locally, not silently dropped
    info_file = tmp_path / "edge_daemon.json"
    info_file.unlink()
    offline = router.confirm_draft(draft)
    assert offline.status == "deferred_local"
    assert offline.queued_locally is True
    pending = router._deferred_queue.entries()
    assert [e["kind"] for e in pending] == ["voice_deferred", "voice_confirmed_deferred"]

    assert router.replay_deferred_queue() == 0
    _write_daemon_info(tmp_path)
    assert router.replay_deferred_queue() == 1
    remaining = router._deferred_queue.entries()
    assert [e["kind"] for e in remaining] == ["voice_deferred"]
    assert [c[2]["order_id"] for c in transport.calls if c[1] == "/orders"] == [
        draft.order_id,
        draft.order_id,
    ]


class _RecordingOSD:
    def __init__(self) -> None:
        self.cards: List[OSDContractCard] = []

    def post_card(self, card: OSDContractCard) -> None:
        self.cards.append(card)

    def post_hide(self) -> None:
        self.cards.append(SimpleNamespace(state="hidden"))


def _app(tmp_path: Path, transport: _LoopbackTransport) -> Tuple[BotexEarsApp, _RecordingOSD]:
    router = VoiceIntentRouter(
        swarm_home=tmp_path,
        transport=transport,
        resource_probe=lambda: SimpleNamespace(saturated=False, detail=""),
    )
    osd = _RecordingOSD()
    app = BotexEarsApp(
        swarm_home=tmp_path,
        router=router,
        osd=osd,
        tts=None,
        trigger=SimpleNamespace(),
        recorder=SimpleNamespace(is_recording=False),
        stt=SimpleNamespace(),
        tray=SimpleNamespace(),
        workspace_id="ws1",
    )
    return app, osd


def _conversation_intent(draft: WorkOrderDraft) -> Intent:
    return Intent(
        kind=IntentKind.CONVERSATION,
        raw_transcript_masked="zrob przegląd",
        draft=draft,
        reply_text="Proponuję zlecenie.",
    )


def test_ears_app_action_card_confirm_backlog_cancel_e2e(tmp_path: Path) -> None:
    _write_daemon_info(tmp_path)
    transport = _LoopbackTransport(online=True, card=True)
    app, osd = _app(tmp_path, transport)
    draft = _card_draft()

    _, outcome = app.router.send_assistant_chat("zrób przegląd", workspace_id="ws1")
    assert outcome.status == "action_proposed"
    app._present_outcome(_conversation_intent(draft), outcome)

    card = osd.cards[-1]
    assert card.state is VoiceEventName.CONTRACT
    assert card.show_actions is True
    assert card.order_id == draft.order_id
    assert app._pending_draft is not None

    app.confirm_active()
    assert app._pending_draft is None
    assert osd.cards[-1].state is VoiceEventName.QUEUED
    assert osd.cards[-1].title == "Confirmed — Cloud QUEUED"
    posted = [c[2] for c in transport.calls if c[1] == "/orders"]
    assert len(posted) == 1 and posted[0]["hold"] is True

    app._present_outcome(_conversation_intent(draft), outcome)
    app.backlog_active()
    assert app._pending_draft is None
    assert osd.cards[-1].title == "Saved to Backlog"
    backlog = [e for e in app.router._deferred_queue.entries() if e["kind"] == "voice_deferred"]
    assert backlog and backlog[-1]["goal"] == "Review repo"

    app._present_outcome(_conversation_intent(draft), outcome)
    assert app._pending_draft is not None
    app.cancel_active()
    assert app._pending_draft is None
    assert len([c for c in transport.calls if c[1] == "/orders"]) == 1


@pytest.mark.parametrize("path", ["src/app.py", ".", ""])
def test_safe_edge_paths_are_not_blocked(path: str) -> None:
    res = asyncio.run(_run_tool("read_file", {"path": path}, None))
    assert res["error"] == "edge_session_unavailable"
