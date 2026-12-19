# SPDX-License-Identifier: Apache-2.0
"""Timeout and deterministic fallback tests for channel synthesis (Plan 132)."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from botex.core import swarm_store
from botex.ops.curator import channel_synthesis


def test_synthesize_channel_times_out_and_falls_back_deterministically(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    db_path = tmp_path / "swarm_store.db"
    created = swarm_store.create_channel(
        "arena-timeout",
        "Timeout Arena",
        topic="Plan 132 synthesis timeout",
        participants=["botex-google", "devin-swe2"],
        acl_mode="participants",
        db_path=db_path,
    )
    assert created["ok"] is True
    swarm_store.post_channel_message(
        "arena-timeout",
        "botex-google",
        "Proposal P1: keep fallback bounded with secret sk-1234567890abcdef1234567890",
        sender_origin="botex-google",
        db_path=db_path,
    )
    swarm_store.post_channel_message(
        "arena-timeout",
        "devin-swe2",
        "Consensus: agree on 45s synthesis ceiling.",
        sender_origin="devin-swe2",
        db_path=db_path,
    )

    saved_payloads: list[dict[str, Any]] = []

    def fake_save_memory(**kwargs: Any) -> dict[str, Any]:
        saved_payloads.append(kwargs)
        return {"ok": True, "id": "mem_timeout123"}

    async def slow_llm(_prompt: str) -> str:
        await asyncio.sleep(5.0)
        return "SUMMARY: never\nDECISION: never\nCONCLUSION: never"

    monkeypatch.setattr("botex.memory.save_memory", fake_save_memory)
    monkeypatch.setattr(channel_synthesis, "_generate_text_async", slow_llm)

    t0 = time.monotonic()
    res = channel_synthesis.synthesize_channel(
        "arena-timeout",
        db_path=db_path,
        llm_timeout_s=0.1,
    )
    elapsed = time.monotonic() - t0

    assert elapsed < 2.0
    assert res["ok"] is True
    assert res["status"] == "closed"
    assert res["tier"] == "deterministic"
    assert res["fallback"] is True
    assert res["fallback_used"] is True
    assert res["memory_id"] == "mem_timeout123"
    assert len(saved_payloads) == 1
    body = saved_payloads[0]["content"]
    assert "sk-1234567890abcdef1234567890" not in body
    assert "botex-google" in body
    assert "devin-swe2" in body
    assert "2 messages" in body

    updated = swarm_store.get_channel("arena-timeout", db_path=db_path)
    assert updated is not None
    assert updated["status"] == "closed"
    assert updated["memory_id"] == "mem_timeout123"


def test_default_timeouts_fit_under_mcp_budget() -> None:
    assert channel_synthesis._SYNTHESIS_TIMEOUT_S <= 45.0
    assert channel_synthesis._LOCAL_TIMEOUT_S <= 45.0
    assert channel_synthesis._CLOUD_TIMEOUT_S <= 45.0
