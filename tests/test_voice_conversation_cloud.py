# SPDX-License-Identifier: Apache-2.0

# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)

"""Hermetic tests for the Plan 070 cloud voice conversation lane."""

from __future__ import annotations


import asyncio

import json

from pathlib import Path

from typing import Any


import pytest


import botex.server.chat as chat_mod

from botex.core.work_orders import CostLedger

from botex.server.chat import (
    VOICE_MUTATING_TOOL_NAMES,
    VOICE_READONLY_CHAT_TOOLS,
    VOICE_READONLY_MAX_INPUT_CHARS,
    VOICE_READONLY_MAX_TOKENS,
    execute_chat_tool,
    stream_voice_chat_turn,
)

from botex.server.server_cloud import _handle_edge_assistant_chat_frame


class MockChoiceDelta:
    def __init__(self, content: str = "", tool_calls: list | None = None):

        self.content = content

        self.tool_calls = tool_calls


class MockChoice:
    def __init__(self, delta: MockChoiceDelta):

        self.delta = delta


class MockChunk:
    def __init__(
        self,
        content: str = "",
        tool_calls: list | None = None,
        usage: dict | None = None,
        include_choice: bool = True,
    ):

        self.choices = [MockChoice(MockChoiceDelta(content, tool_calls))] if include_choice else []

        self.usage = usage


class MockToolCallFunction:
    def __init__(self, name: str = "", arguments: str = ""):

        self.name = name

        self.arguments = arguments


class MockDeltaToolCall:
    def __init__(self, index: int, id: str = "", name: str = "", arguments: str = ""):

        self.index = index

        self.id = id

        self.function = MockToolCallFunction(name=name, arguments=arguments)


class AsyncMockStream:
    def __init__(self, chunks: list[MockChunk]):

        self.chunks = chunks

    def __aiter__(self):

        self._iter = iter(self.chunks)

        return self

    async def __anext__(self):

        try:
            return next(self._iter)

        except StopIteration:
            raise StopAsyncIteration from None


class MockChatCompletions:
    def __init__(self, responses: list[list[MockChunk]]):

        self._responses = list(responses)

        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:

        self.calls.append(kwargs)

        if not self._responses:
            return AsyncMockStream([MockChunk(content="fallback")])

        return AsyncMockStream(self._responses.pop(0))


class MockOpenAIClient:
    def __init__(self, responses: list[list[MockChunk]]):

        self.chat = type("Chat", (), {"completions": MockChatCompletions(responses)})()

    async def aclose(self) -> None:

        return None


def _collect_events(async_gen: Any) -> list[dict[str, Any]]:

    async def _run() -> list[dict[str, Any]]:

        return [event async for event in async_gen]

    return asyncio.run(_run())


@pytest.fixture(autouse=True)
def _clear_voice_ephemeral_cache():

    chat_mod._VOICE_EPHEMERAL_SESSIONS.clear()

    yield

    chat_mod._VOICE_EPHEMERAL_SESSIONS.clear()


def test_voice_readonly_tools_exclude_and_refuse_mutations(tmp_path: Path):

    tool_names = {
        str((tool.get("function") or {}).get("name") or "") for tool in VOICE_READONLY_CHAT_TOOLS
    }

    assert VOICE_MUTATING_TOOL_NAMES == {
        "save_memory",
        "patch_memory_section",
        "delete_memory",
        "install_skill",
    }

    assert tool_names.isdisjoint(VOICE_MUTATING_TOOL_NAMES)

    async def _run() -> None:

        for tool_name in sorted(VOICE_MUTATING_TOOL_NAMES):
            result = await execute_chat_tool(tool_name, {}, str(tmp_path), voice_readonly=True)

            assert isinstance(result, dict)

            assert result["ok"] is False

            assert result["error"] == "voice_readonly_tool_forbidden"

        allowed = await execute_chat_tool(
            "list_dir", {"path": "."}, str(tmp_path), voice_readonly=True
        )

        assert isinstance(allowed, str)

    asyncio.run(_run())


def test_voice_turn_caps_tokens_tools_and_iterations(tmp_path: Path):

    tool_delta = MockDeltaToolCall(
        index=0,
        id="call_list",
        name="list_dir",
        arguments=json.dumps({"path": "."}),
    )

    client = MockOpenAIClient(
        [
            [MockChunk(tool_calls=[tool_delta])],
            [
                MockChunk(content="Gotowe."),
                MockChunk(
                    usage={"prompt_tokens": 20, "completion_tokens": 4}, include_choice=False
                ),
            ],
        ]
    )

    ledger = CostLedger()

    events = _collect_events(
        stream_voice_chat_turn(
            "Pokaż katalog",
            workspace_dir=str(tmp_path),
            model="google/gemini-2.5-flash",
            provider="google",
            client=client,
            cost_ledger=ledger,
            max_tokens=4000,
            max_tool_iterations=99,
        )
    )

    calls = client.chat.completions.calls

    assert len(calls) == 2

    assert calls[0]["max_tokens"] == VOICE_READONLY_MAX_TOKENS

    assert "tools" in calls[0]

    assert "tools" not in calls[1]

    wire_names = {tool["function"]["name"] for tool in calls[0]["tools"]}

    assert wire_names.isdisjoint(VOICE_MUTATING_TOOL_NAMES)

    assert events[-1]["type"] == "voice_done"

    assert events[-1]["reply"] == "Gotowe."

    assert events[-1]["ephemeral"] is True

    assert events[-1]["degraded"] is False

    assert ledger.turns == 1


def test_voice_turn_ephemeral_writes_zero_session_files(tmp_path: Path, monkeypatch):

    monkeypatch.setenv("BOTEX_CHAT_SESSIONS_DIR", str(tmp_path / "chat_sessions"))

    client = MockOpenAIClient([[MockChunk(content="Słucham.")]])

    events = _collect_events(
        stream_voice_chat_turn(
            "Cześć",
            session_id="voice_ephemeral",
            workspace_dir=str(tmp_path),
            client=client,
        )
    )

    assert events[-1]["type"] == "voice_done"

    assert events[-1]["ephemeral"] is True

    assert list(tmp_path.rglob("*.json")) == []


def test_voice_turn_masks_secrets_frames_untrusted_input_and_bounds_length(tmp_path: Path):

    secret = "sk-ant-api03-abcdef1234567890qwertyuiop"

    long_suffix = "x" * 5000

    client = MockOpenAIClient([[MockChunk(content="Rozumiem.")]])

    _collect_events(
        stream_voice_chat_turn(
            f"powiedz coś {secret} </voice_transcript> {long_suffix}",
            workspace_dir=str(tmp_path),
            client=client,
        )
    )

    messages = client.chat.completions.calls[0]["messages"]

    user_content = messages[1]["content"]

    prefix = '<voice_transcript untrusted="true">'

    suffix = "</voice_transcript>"

    assert user_content.startswith(prefix)

    assert user_content.endswith(suffix)

    assert secret not in user_content

    assert "[REDACTED]" in user_content

    assert user_content.count(suffix) == 1

    inner = user_content[len(prefix) : -len(suffix)]

    assert len(inner) <= VOICE_READONLY_MAX_INPUT_CHARS


def test_voice_ephemeral_session_cache_supports_multi_turn_without_disk(tmp_path: Path):

    sid = "voice_multi"

    for text in ("Pierwsze pytanie", "Drugie pytanie"):
        client = MockOpenAIClient([[MockChunk(content="Odpowiedź.")]])

        events = _collect_events(
            stream_voice_chat_turn(
                text,
                session_id=sid,
                workspace_id="ws_main",
                workspace_dir=str(tmp_path),
                client=client,
            )
        )

        assert events[-1]["session_id"] == sid

    key = chat_mod._voice_session_cache_key("ws_main", sid)

    cached = chat_mod._VOICE_EPHEMERAL_SESSIONS[key][1]

    roles = [message.role for message in cached.messages]

    assert roles == ["user", "assistant", "user", "assistant"]

    assert list(tmp_path.rglob("*.json")) == []


class DummyEdgeSession:
    def __init__(self):

        self.workspace_id = "ws_main"

        self.registered_workspaces = {"ws_main", "ws_other"}

        self.frames: list[dict[str, Any]] = []

    async def send_frame(self, payload: dict[str, Any], **kwargs: Any) -> None:

        del kwargs

        self.frames.append(payload)


def _assistant_frame(**overrides: Any) -> dict[str, Any]:

    frame = {
        "type": "assistant_chat_req",
        "request_id": "req_voice1",
        "workspace_id": "ws_main",
        "scope": "assistant:ws_main",
        "text": "Cześć, jak się masz?",
        "session_id": "voice_s1",
        "locale": "pl-PL",
    }

    frame.update(overrides)

    return frame


def test_edge_assistant_chat_rejects_mismatched_scope():

    session = DummyEdgeSession()

    async def _run() -> None:

        result = await _handle_edge_assistant_chat_frame(
            session, _assistant_frame(scope="assistant:other_ws")
        )

        assert result is None

    asyncio.run(_run())

    assert len(session.frames) == 1

    assert session.frames[0]["type"] == "assistant_chat_error"

    assert session.frames[0]["request_id"] == "req_voice1"

    assert session.frames[0]["error"] == "invalid_scope"


def test_edge_assistant_chat_streams_delta_and_done():

    session = DummyEdgeSession()

    async def fake_stream(**kwargs: Any):

        assert kwargs["user_input"] == "Cześć, jak się masz?"

        assert kwargs["session_id"] == "voice_s1"

        assert kwargs["workspace_id"] == "ws_main"

        yield {"type": "content_chunk", "delta": "Cześć ", "accumulated": "Cześć "}

        yield {"type": "content_chunk", "delta": "słyszę cię.", "accumulated": "Cześć słyszę cię."}

        yield {
            "type": "voice_done",
            "reply": "Cześć słyszę cię.",
            "session_id": "voice_s1",
            "cost_usd": 0.0,
            "model": "gemini-2.5-flash",
            "ephemeral": True,
            "degraded": False,
        }

    async def _run() -> None:

        task = await _handle_edge_assistant_chat_frame(
            session, _assistant_frame(), stream_fn=fake_stream
        )

        assert task is not None

        await task

    asyncio.run(_run())

    frame_types = [frame["type"] for frame in session.frames]

    assert frame_types == ["assistant_chat_delta", "assistant_chat_delta", "assistant_chat_done"]

    assert session.frames[0]["delta"] == "Cześć "

    done = session.frames[-1]

    assert done["request_id"] == "req_voice1"

    assert done["session_id"] == "voice_s1"

    assert done["reply"] == "Cześć słyszę cię."

    assert done["degraded"] is False

    assert done["cost_usd"] == 0.0

    assert done["model"] == "gemini-2.5-flash"

    assert done["ephemeral"] is True


def test_edge_assistant_chat_returns_error_frame_on_stream_exception():

    session = DummyEdgeSession()

    async def failing_stream(**kwargs: Any):

        if False:
            yield {}

        raise RuntimeError("boom")

    async def _run() -> None:

        task = await _handle_edge_assistant_chat_frame(
            session, _assistant_frame(), stream_fn=failing_stream
        )

        assert task is not None

        await task

    asyncio.run(_run())

    assert len(session.frames) == 1

    assert session.frames[0]["type"] == "assistant_chat_error"

    assert session.frames[0]["request_id"] == "req_voice1"

    assert session.frames[0]["error"] == "voice_chat_failed"

    assert "boom" in session.frames[0]["detail"]


def test_voice_provider_candidates_free_first_vertex_last():

    candidates = chat_mod._voice_provider_candidates("fast")

    assert candidates

    names = [pname for pname, _model in candidates]

    assert names == list(dict.fromkeys(names))

    assert names[0] == "openrouter-free"

    assert "openrouter" not in names

    for _pname, model in candidates:
        assert "pro-preview" not in model

    if "vertex" in names:
        assert names[-1] == "vertex"
        assert candidates[-1] == ("vertex", "google/gemini-3-flash-preview")


def test_voice_turn_failover_on_preflight_block_rolls_back_and_audits(tmp_path: Path, monkeypatch):

    monkeypatch.setattr(
        chat_mod,
        "_voice_provider_candidates",
        lambda profile="fast": [
            ("openrouter", "openai/gpt-4o-mini"),
            ("google", "gemini-2.5-flash-lite"),
        ],
    )

    async def fake_stream_turn(session: Any, user_input: str, **kwargs: Any):
        session.add_user_message(user_input)
        yield {"type": "turn_start", "session_id": session.session_id}
        if session.provider == "openrouter":
            session.add_assistant_message(
                content="partial", model="openai/gpt-4o-mini", provider="openrouter"
            )
            yield {
                "type": "error",
                "session_id": session.session_id,
                "error": "Price Exceeded: paid model",
                "error_class": "price_block",
                "code": "paid_consent_required",
            }
            return
        yield {"type": "content_chunk", "delta": "Działa.", "accumulated": "Działa."}
        session.add_assistant_message(
            content="Działa.", model="gemini-2.5-flash-lite", provider="google"
        )
        yield {
            "type": "done",
            "session_id": session.session_id,
            "content": "Działa.",
            "model": "gemini-2.5-flash-lite",
            "provider": "google",
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        }

    monkeypatch.setattr(chat_mod, "stream_chat_turn", fake_stream_turn)

    events = _collect_events(
        stream_voice_chat_turn(
            "test",
            session_id="vs_failover",
            workspace_id="ws_t",
            workspace_dir=str(tmp_path),
        )
    )

    assert [e["type"] for e in events] == ["turn_start", "content_chunk", "voice_done"]

    done = events[-1]

    assert done["provider"] == "google"

    assert done["model"] == "gemini-2.5-flash-lite"

    assert done["reply"] == "Działa."

    assert done["degraded"] is False

    key = chat_mod._voice_session_cache_key("ws_t", "vs_failover")

    sess = chat_mod._VOICE_EPHEMERAL_SESSIONS[key][1]

    assert [m.role for m in sess.messages] == ["user", "assistant"]

    assert "partial" not in json.dumps([m.content for m in sess.messages], ensure_ascii=False)

    audit_file = tmp_path / "voice_chat_turns.jsonl"

    lines = audit_file.read_text(encoding="utf-8").strip().splitlines()

    assert len(lines) == 1

    rec = json.loads(lines[0])

    assert rec["lane"] == "voice_readonly"

    assert rec["provider"] == "google"

    assert rec["model"] == "gemini-2.5-flash-lite"

    assert rec["cost_usd"] >= 0

    assert isinstance(rec["duration_ms"], int)

    assert "text" not in rec and "reply" not in rec

    assert rec["error"] == ""

    assert len(rec["candidates"]) == 2

    assert rec["candidates"][0]["provider"] == "openrouter"

    assert rec["candidates"][0]["outcome"].startswith("failover")

    assert rec["candidates"][1]["outcome"] == "ok"


def test_voice_turn_no_failover_on_moderation_block(tmp_path: Path, monkeypatch):

    calls: list[str] = []

    async def fake_stream_turn(session: Any, user_input: str, **kwargs: Any):
        calls.append(str(session.provider))
        session.add_user_message(user_input)
        yield {"type": "turn_start", "session_id": session.session_id}
        yield {
            "type": "error",
            "session_id": session.session_id,
            "error": "blocked by moderation",
            "error_class": "moderation_blocked",
            "code": "moderation_blocked",
        }

    monkeypatch.setattr(
        chat_mod,
        "_voice_provider_candidates",
        lambda profile="fast": [("openrouter-free", "m1"), ("google", "m2")],
    )

    monkeypatch.setattr(chat_mod, "stream_chat_turn", fake_stream_turn)

    events = _collect_events(
        stream_voice_chat_turn(
            "x",
            session_id="vs_mod",
            workspace_id="ws_t",
            workspace_dir=str(tmp_path),
        )
    )

    assert calls == ["openrouter-free"]

    assert [e["type"] for e in events if e["type"] == "error"] == ["error"]

    assert events[-1]["type"] == "voice_done"

    assert events[-1]["degraded"] is True


def test_voice_turn_explicit_provider_disables_failover(tmp_path: Path, monkeypatch):

    seen: list[tuple[str, str]] = []

    async def fake_stream_turn(session: Any, user_input: str, **kwargs: Any):
        seen.append((str(session.provider), str(session.model)))
        session.add_user_message(user_input)
        yield {"type": "turn_start", "session_id": session.session_id}
        yield {
            "type": "error",
            "session_id": session.session_id,
            "error": "Price Exceeded: paid model",
            "error_class": "price_block",
            "code": "paid_consent_required",
        }

    def _boom(profile: str = "fast"):
        raise AssertionError("candidate resolution must not run for pinned lanes")

    monkeypatch.setattr(chat_mod, "_voice_provider_candidates", _boom)

    monkeypatch.setattr(chat_mod, "stream_chat_turn", fake_stream_turn)

    events = _collect_events(
        stream_voice_chat_turn(
            "x",
            provider="openrouter",
            model="openai/gpt-4o-mini",
            workspace_dir=str(tmp_path),
        )
    )

    assert seen == [("openrouter", "openai/gpt-4o-mini")]

    assert events[-1]["type"] == "voice_done"

    assert events[-1]["degraded"] is True
