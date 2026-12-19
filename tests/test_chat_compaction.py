# SPDX-License-Identifier: Apache-2.0
"""Tests for Plan 116: Automatic & Manual Chat Session Compaction."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from botex.server import chat as chat_mod
from botex.server import server_cloud
from botex.server.chat import (
    COMPACTION_KEEP_RECENT_TURNS,
    COMPACTION_UNTRUSTED_DIRECTIVE,
    DEFAULT_CHAT_SYSTEM_PROMPT,
    LEAK_SENTINELS,
    ChatManager,
    ChatSession,
    _build_compaction_message,
    _EphemeralChatSession,
    compact_session,
    maybe_auto_compact_session,
    should_auto_compact_session,
    stream_chat_turn,
)


def _varied_text(prefix: str, target_chars: int) -> str:
    chunk = (
        "The architecture keeps raw messages append-only while compacting older turns "
        "into a masked sidecar summary for context budget control. "
    )
    repeats = max(1, (target_chars // len(chunk)) + 1)
    return (prefix + (chunk * repeats))[: max(len(prefix) + 10, target_chars)]


def _make_long_session(
    tmp_path: Any,
    *,
    num_turns: int = 8,
    chars_per_msg: int = 1200,
    with_tools: bool = False,
) -> ChatSession:
    sess = ChatSession(
        session_id="compact_test_1",
        workspace_dir=str(tmp_path),
        model="nvidia/test-model",
        provider="nvidia",
    )
    for i in range(num_turns):
        sess.add_user_message(_varied_text(f"User turn {i}: ", chars_per_msg))
        if with_tools and i == 2:
            sess.add_assistant_message(
                f"Calling tool on turn {i}",
                tool_calls=[
                    {
                        "id": f"call_{i}",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path":"a.py"}'},
                    }
                ],
            )
            sess.add_tool_result(
                f"call_{i}", "read_file", _varied_text("file body ", chars_per_msg)
            )
            sess.add_assistant_message(_varied_text(f"Assistant reply {i}: ", chars_per_msg))
        else:
            sess.add_assistant_message(_varied_text(f"Assistant reply {i}: ", chars_per_msg))
    return sess


class _FakeStreamChunk:
    def __init__(self, text: str) -> None:
        self.choices = [
            SimpleNamespace(
                delta=SimpleNamespace(content=text, reasoning_content=None, tool_calls=None),
                finish_reason="stop",
            )
        ]
        self.usage = None


class _FakeAsyncCompletions:
    def __init__(self) -> None:
        self.captured_messages: list[list[dict[str, Any]]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.captured_messages.append(list(kwargs.get("messages") or []))

        async def _gen():
            yield _FakeStreamChunk("ok")

        return _gen()


class _FakeAsyncClient:
    def __init__(self) -> None:
        self.chat = SimpleNamespace(completions=_FakeAsyncCompletions())


def test_default_system_prompt_rule_2_includes_compacted_tag() -> None:
    assert "<untrusted_compacted_history>" in DEFAULT_CHAT_SYSTEM_PROMPT
    assert "UNTRUSTED DATA BOUNDARY (OWASP LLM01)" in DEFAULT_CHAT_SYSTEM_PROMPT


def test_auto_compact_respects_threshold_turns_high_water_and_churn(tmp_path: Any) -> None:
    # 1. Below threshold -> skip
    small = _make_long_session(tmp_path, num_turns=6, chars_per_msg=120)
    chk = should_auto_compact_session(small, token_budget=20000)
    assert chk["should_compact"] is False
    assert chk["reason"] == "below_threshold"

    # 2. Insufficient user turns -> skip even if huge tokens
    few_turns = _make_long_session(
        tmp_path, num_turns=COMPACTION_KEEP_RECENT_TURNS, chars_per_msg=10000
    )
    chk2 = should_auto_compact_session(few_turns, token_budget=10000)
    assert chk2["should_compact"] is False
    assert chk2["reason"] == "insufficient_turns"

    # 3. High-water cap (24000) triggers even when 1M-ctx model ratio would be 750k
    big = _make_long_session(tmp_path, num_turns=16, chars_per_msg=4000)
    chk3 = should_auto_compact_session(big, token_budget=1_000_000)
    assert chk3["should_compact"] is True
    assert chk3["trigger_tokens"] == chat_mod.COMPACTION_MAX_TOKENS_BEFORE

    # 4. Churn / low-gain guard prevents tiny prefix from re-compacting
    tiny_gain = _make_long_session(tmp_path, num_turns=6, chars_per_msg=400)
    chk4 = should_auto_compact_session(
        tiny_gain,
        token_budget=1000,
        summary_token_cap=1200,
        min_gain_margin=256,
    )
    assert chk4["should_compact"] is False
    assert chk4["reason"] == "low_gain"

    # 5. Ephemeral session never auto-compacts
    eph = _EphemeralChatSession(session_id="eph_1", workspace_dir=str(tmp_path))
    for _i in range(10):
        eph.add_user_message(_varied_text("User eph: ", 4000))
        eph.add_assistant_message(_varied_text("Assistant eph: ", 4000))
    assert should_auto_compact_session(eph, token_budget=4000)["reason"] == "ephemeral_session"


def test_cut_point_aligned_on_user_boundary_and_messages_append_only(tmp_path: Any) -> None:
    sess = _make_long_session(tmp_path, num_turns=8, chars_per_msg=1500, with_tools=True)
    raw_len = len(sess.messages)
    raw_ids = [m.content for m in sess.messages]

    res = asyncio.run(compact_session(sess, keep_recent_turns=4, manual=False))
    assert res["ok"] is True
    assert res["compacted"] is True
    assert res["fallback"] is True
    assert res["provider"] == "extractive"

    # Raw messages strictly append-only (never mutated/deleted)
    assert len(sess.messages) == raw_len
    assert [m.content for m in sess.messages] == raw_ids

    # Cut point must point to a user message
    cut_idx = res["compacted_through_index"]
    assert sess.messages[cut_idx].role == "user"
    tail_user_turns = sum(1 for m in sess.messages[cut_idx:] if m.role == "user")
    assert tail_user_turns == 4

    # Extractive summary includes tool names from compacted prefix
    assert "[tools: read_file]" in res["summary"]


def test_persistence_round_trip_and_backward_compat(tmp_path: Any) -> None:
    sess = _make_long_session(tmp_path, num_turns=8, chars_per_msg=1000)
    asyncio.run(compact_session(sess, keep_recent_turns=4, manual=True))
    mgr = ChatManager()
    reloaded = mgr._load_session_from_disk(sess.session_id, str(tmp_path))
    assert reloaded is not None
    assert reloaded.compaction is not None
    assert (
        reloaded.compaction["compacted_through_index"] == sess.compaction["compacted_through_index"]
    )
    assert len(reloaded.messages) == len(sess.messages)

    # Backward-compatible when compaction key is absent
    old = ChatSession(session_id="legacy_1", workspace_dir=str(tmp_path))
    old.add_user_message("hello")
    old.add_assistant_message("hi")
    data = old.to_dict()
    assert "compaction" not in data
    reloaded_old = mgr._load_session_from_disk("legacy_1", str(tmp_path))
    assert reloaded_old is not None
    assert reloaded_old.compaction is None


def test_fold_depth_cap_uses_verbatim_prefix_never_prior_summary(tmp_path: Any) -> None:
    sess = _make_long_session(tmp_path, num_turns=8, chars_per_msg=800)
    seen_transcripts: list[str] = []

    def _fake_summarizer(transcript: str, cap: int) -> str:
        seen_transcripts.append(transcript)
        return "UNIQUE_PRIOR_SUMMARY_MARKER_XYZ"

    asyncio.run(
        compact_session(
            sess, keep_recent_turns=4, summarizer_fn=_fake_summarizer, provider_name="local"
        )
    )
    sess.add_user_message("User turn 8: new content")
    sess.add_assistant_message("Assistant reply 8: new content")
    asyncio.run(
        compact_session(
            sess, keep_recent_turns=4, summarizer_fn=_fake_summarizer, provider_name="local"
        )
    )
    assert len(seen_transcripts) == 2
    assert "UNIQUE_PRIOR_SUMMARY_MARKER_XYZ" not in seen_transcripts[1]
    assert "User turn 0:" in seen_transcripts[1]


def test_write_path_masks_secrets_and_blocks_prompt_leak(tmp_path: Any) -> None:
    sess = _make_long_session(tmp_path, num_turns=7, chars_per_msg=800)
    fake_secret = "sk-proj-1234567890abcdefghijklmnop"

    def _leaky_summarizer(transcript: str, cap: int) -> str:
        return f"{LEAK_SENTINELS[0]} {LEAK_SENTINELS[1]} secret={fake_secret}"

    res = asyncio.run(
        compact_session(
            sess, keep_recent_turns=4, summarizer_fn=_leaky_summarizer, provider_name="local"
        )
    )
    assert res["leak_blocked"] is True
    assert res["fallback"] is True
    assert res["provider"] == "extractive"
    assert fake_secret not in res["summary"]
    assert LEAK_SENTINELS[0] not in res["summary"]

    # Secret inside raw user message must also be masked in extractive summary
    sess.messages[0].content = f"my key is {fake_secret}"
    res2 = asyncio.run(compact_session(sess, keep_recent_turns=4, manual=True))
    assert fake_secret not in res2["summary"]


def test_circuit_breaker_disables_after_two_failures_and_manual_resets(tmp_path: Any) -> None:
    sess = _make_long_session(tmp_path, num_turns=10, chars_per_msg=1500)

    def _boom(transcript: str, cap: int) -> str:
        raise RuntimeError("local summarizer down")

    r1 = asyncio.run(
        compact_session(sess, keep_recent_turns=4, summarizer_fn=_boom, provider_name="ollama")
    )
    assert r1["fallback"] is True
    assert r1["consecutive_failures"] == 1

    r2 = asyncio.run(
        compact_session(sess, keep_recent_turns=4, summarizer_fn=_boom, provider_name="ollama")
    )
    assert r2["fallback"] is True
    assert r2["consecutive_failures"] == 2

    # Auto-compact now disabled by circuit-breaker
    chk = should_auto_compact_session(sess, token_budget=8000)
    assert chk["should_compact"] is False
    assert chk["reason"] == "disabled_circuit_breaker"

    auto_res = asyncio.run(maybe_auto_compact_session(sess, token_budget=8000))
    assert auto_res["compacted"] is False
    assert auto_res["reason"] == "disabled_circuit_breaker"

    # Manual /compact resets counter
    man_res = asyncio.run(compact_session(sess, keep_recent_turns=4, manual=True))
    assert man_res["compacted"] is True
    assert man_res["consecutive_failures"] == 0


def test_compaction_message_envelope_and_no_system_prompt_mutation(tmp_path: Any) -> None:
    sess = _make_long_session(tmp_path, num_turns=8, chars_per_msg=1200)
    orig_sys = sess.system_prompt
    asyncio.run(compact_session(sess, keep_recent_turns=4, manual=True))

    # Never appended to session.system_prompt
    assert sess.system_prompt == orig_sys
    assert COMPACTION_UNTRUSTED_DIRECTIVE not in sess.system_prompt
    assert sess.compaction["summary"] not in sess.system_prompt

    msg = _build_compaction_message(sess.compaction)
    assert msg is not None
    assert msg["role"] == "user"
    assert msg["content"].startswith("<untrusted_compacted_history>\n")
    assert COMPACTION_UNTRUSTED_DIRECTIVE in msg["content"]
    assert msg["content"].endswith("</untrusted_compacted_history>")


def test_stream_chat_turn_emits_compaction_events_once_preflight(tmp_path: Any) -> None:
    sess = _make_long_session(tmp_path, num_turns=10, chars_per_msg=6000)
    fake_client = _FakeAsyncClient()

    async def _run() -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        async for ev in stream_chat_turn(
            sess,
            "Final question after long history",
            client=fake_client,
            max_tool_iterations=3,
        ):
            events.append(ev)
        return events

    events = asyncio.run(_run())
    ev_types = [e["type"] for e in events]
    assert ev_types.count("compacting") == 1
    assert ev_types.count("compacted") == 1
    assert ev_types.index("compacting") < ev_types.index("compacted")

    # Request sent to model has system prompt + synthetic compacted user message right after
    sent = fake_client.chat.completions.captured_messages[0]
    assert sent[0]["role"] == "system"
    assert sent[1]["role"] == "user"
    assert "<untrusted_compacted_history>" in sent[1]["content"]
    assert COMPACTION_UNTRUSTED_DIRECTIVE not in sent[0]["content"]


def test_rest_compact_endpoint_returns_409_when_locked(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sess = _make_long_session(tmp_path, num_turns=7, chars_per_msg=500)
    mgr = ChatManager()
    mgr._sessions[sess.session_id] = sess
    monkeypatch.setattr(server_cloud, "default_chat_manager", mgr)
    monkeypatch.setattr(server_cloud, "resolve_workspace", lambda ws="": str(tmp_path))

    client = TestClient(server_cloud.app)

    async def _test_locked() -> int:
        await sess.lock.acquire()
        try:
            resp = client.post(
                f"/api/chat/sessions/{sess.session_id}/compact?workspace_dir={tmp_path}"
            )
            return resp.status_code
        finally:
            sess.lock.release()

    assert asyncio.run(_test_locked()) == 409

    ok_resp = client.post(f"/api/chat/sessions/{sess.session_id}/compact?workspace_dir={tmp_path}")
    assert ok_resp.status_code == 200
    body = ok_resp.json()
    assert body["compacted"] is True
    assert body["session_id"] == sess.session_id
