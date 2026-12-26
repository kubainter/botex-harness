# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Contract tests for privacy-safe voice telemetry and Edge Local Tier-0 lane (Plan 126)."""

from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List

import botex.providers.analytics as analytics
from botex.edge.assistant_lane import (
    AssistantLaneRouter,
    HealthProbeCache,
    LocalLaneConfig,
)


async def _collect(gen: AsyncIterator[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    async for item in gen:
        out.append(item)
    return out


async def _cloud_ok(reply: str = "cloud reply") -> AsyncIterator[Dict[str, Any]]:
    yield {"event": "delta", "data": {"delta": reply}}
    yield {"event": "done", "data": {"ok": True, "reply": reply, "model": "cloud-model"}}


def test_static_eligibility_gate_blocks_work_order() -> None:
    spans: List[Dict[str, Any]] = []
    probe = HealthProbeCache(probe_fn=lambda: True)

    async def _local_stream(*args: Any, **kwargs: Any) -> AsyncIterator[str]:
        yield "local-ok"

    router = AssistantLaneRouter(
        LocalLaneConfig(mode="active", provider="ollama", model="qwen3:8b"),
        probe_cache=probe,
        local_stream_fn=_local_stream,
        span_recorder=lambda **kw: spans.append(kw) or kw,
    )

    events_wo = asyncio.run(
        _collect(
            router.stream_turn(
                {"text": "fix tests", "intent_kind": "WORK_ORDER"},
                cloud_stream_fn=_cloud_ok,
            )
        )
    )
    assert events_wo[-1]["event"] == "done"
    assert events_wo[-1]["data"]["tier"] == "cloud"
    assert events_wo[-1]["data"]["escalated_reason"] == "ineligible"

    events_conv = asyncio.run(
        _collect(
            router.stream_turn(
                {"text": "czesc", "intent_kind": "CONVERSATION"},
                cloud_stream_fn=_cloud_ok,
            )
        )
    )
    assert events_conv[-1]["event"] == "done"
    assert events_conv[-1]["data"]["tier"] == "local"
    assert events_conv[-1]["data"]["reply"] == "local-ok"


def test_pre_first_delta_timeout_fails_over_and_invalidates_probe() -> None:
    probe = HealthProbeCache(probe_fn=lambda: True)
    probe.set_state(True, model_ids=["qwen3:8b"])
    spans: List[Dict[str, Any]] = []

    async def _slow_local(*args: Any, **kwargs: Any) -> AsyncIterator[str]:
        await asyncio.sleep(1.0)
        yield "too-late"

    router = AssistantLaneRouter(
        LocalLaneConfig(
            mode="active", provider="ollama", model="qwen3:8b", first_token_timeout_s=0.1
        ),
        probe_cache=probe,
        local_stream_fn=_slow_local,
        span_recorder=lambda **kw: spans.append(kw) or kw,
    )
    events = asyncio.run(
        _collect(
            router.stream_turn(
                {"text": "hej", "intent_kind": "CONVERSATION"},
                cloud_stream_fn=lambda: _cloud_ok("from-cloud"),
            )
        )
    )
    assert events[-1]["event"] == "done"
    assert events[-1]["data"]["tier"] == "cloud"
    assert events[-1]["data"]["reply"] == "from-cloud"
    assert events[-1]["data"]["escalated_reason"] == "pre_delta_timeout"
    assert probe._healthy is None


def test_mid_stream_failure_never_falls_back_to_cloud() -> None:
    cloud_called = False
    probe = HealthProbeCache(probe_fn=lambda: True)
    probe.set_state(True, model_ids=["qwen3:8b"])

    async def _failing_mid_stream(*args: Any, **kwargs: Any) -> AsyncIterator[str]:
        yield "chunk-1 "
        yield "chunk-2"
        raise RuntimeError("socket reset")

    async def _cloud_should_not_run() -> AsyncIterator[Dict[str, Any]]:
        nonlocal cloud_called
        cloud_called = True
        yield {"event": "done", "data": {"ok": True, "reply": "duplicate"}}

    router = AssistantLaneRouter(
        LocalLaneConfig(mode="active", provider="ollama", model="qwen3:8b"),
        probe_cache=probe,
        local_stream_fn=_failing_mid_stream,
        span_recorder=lambda **kw: kw,
    )
    events = asyncio.run(
        _collect(
            router.stream_turn(
                {"text": "hej", "intent_kind": "CONVERSATION"},
                cloud_stream_fn=_cloud_should_not_run,
            )
        )
    )
    assert not cloud_called
    assert [e["event"] for e in events] == ["delta", "delta", "error"]
    assert events[-1]["data"]["error"] == "local_stream_error"
    assert probe._healthy is None


def test_shadow_mode_returns_cloud_and_records_shadow_ttfb() -> None:
    spans: List[Dict[str, Any]] = []
    probe = HealthProbeCache(probe_fn=lambda: True)

    async def _local_fast(*args: Any, **kwargs: Any) -> AsyncIterator[str]:
        yield "shadow-hi"

    async def _run() -> List[Dict[str, Any]]:
        router = AssistantLaneRouter(
            LocalLaneConfig(mode="shadow", provider="ollama", model="qwen3:8b"),
            probe_cache=probe,
            local_stream_fn=_local_fast,
            span_recorder=lambda **kw: spans.append(kw) or kw,
        )
        events = await _collect(
            router.stream_turn(
                {"text": "test", "intent_kind": "CONVERSATION"},
                cloud_stream_fn=lambda: _cloud_ok("cloud-answer"),
            )
        )
        if router._shadow_tasks:
            await asyncio.gather(*list(router._shadow_tasks))
        return events

    events = asyncio.run(_run())
    assert events[-1]["event"] == "done"
    assert events[-1]["data"]["reply"] == "cloud-answer"
    assert events[-1]["data"]["tier"] == "cloud"
    assert any(s.get("shadow_local_ok") is True for s in spans)
    assert any(s.get("shadow_local_ttfb_ms") is not None for s in spans)


def test_shadow_mode_records_cloud_ttfb_and_correlates_turn_id() -> None:
    spans: List[Dict[str, Any]] = []
    probe = HealthProbeCache(probe_fn=lambda: True)
    turn_id = "a1b2c3d4e5f60718"

    async def _local_fast(*args: Any, **kwargs: Any) -> AsyncIterator[str]:
        yield "shadow-hi"

    async def _run() -> List[Dict[str, Any]]:
        router = AssistantLaneRouter(
            LocalLaneConfig(mode="shadow", provider="ollama", model="qwen3:8b"),
            probe_cache=probe,
            local_stream_fn=_local_fast,
            span_recorder=lambda **kw: spans.append(kw) or kw,
        )
        events = await _collect(
            router.stream_turn(
                {"text": "test", "intent_kind": "CONVERSATION", "turn_id": turn_id},
                cloud_stream_fn=lambda: _cloud_ok("cloud-answer"),
            )
        )
        if router._shadow_tasks:
            await asyncio.gather(*list(router._shadow_tasks))
        return events

    events = asyncio.run(_run())
    assert events[-1]["event"] == "done"
    assert events[-1]["data"]["turn_id"] == turn_id
    cloud_spans = [s for s in spans if "shadow_local_ok" not in s and s.get("tier") == "cloud"]
    shadow_spans = [s for s in spans if "shadow_local_ok" in s]
    assert len(cloud_spans) == 1
    assert cloud_spans[0].get("ttfb_ms") is not None
    assert cloud_spans[0].get("turn_id") == turn_id
    assert len(shadow_spans) == 1
    assert shadow_spans[0].get("turn_id") == turn_id


def test_local_active_done_event_contains_turn_id() -> None:
    spans: List[Dict[str, Any]] = []
    probe = HealthProbeCache(probe_fn=lambda: True)
    turn_id = "1122334455667788"

    async def _local_ok(*args: Any, **kwargs: Any) -> AsyncIterator[str]:
        yield "lokalna odpowiedz"

    async def _run() -> List[Dict[str, Any]]:
        router = AssistantLaneRouter(
            LocalLaneConfig(mode="active", provider="ollama", model="qwen3:8b"),
            probe_cache=probe,
            local_stream_fn=_local_ok,
            span_recorder=lambda **kw: spans.append(kw) or kw,
        )
        return await _collect(
            router.stream_turn(
                {"text": "cześć", "intent_kind": "CONVERSATION", "turn_id": turn_id},
                cloud_stream_fn=lambda: _cloud_ok("cloud-fallback"),
            )
        )

    events = asyncio.run(_run())
    assert events[-1]["event"] == "done"
    assert events[-1]["data"]["tier"] == "local"
    assert events[-1]["data"]["turn_id"] == turn_id
    assert len(spans) == 1
    assert spans[0]["turn_id"] == turn_id


def test_privacy_record_voice_span_and_thin_voice_client_ast(tmp_path: Path, monkeypatch) -> None:
    ledger = tmp_path / ".agent_analytics.jsonl"
    monkeypatch.setattr(analytics, "_ledger_jsonl", lambda: ledger)

    entry = analytics.record_voice_span(
        intent_kind="CONVERSATION",
        tier="local",
        local_model="ollama/qwen3:8b",
        stt_ms=142.4,
        ttfb_ms=210.2,
        tts_ms=330.9,
        barge_in=False,
        feedback="accept",
    )
    assert entry["event"] == "voice_turn"
    assert entry["stt_ms"] == 142
    assert entry["local_model"] == "qwen3:8b"
    raw = ledger.read_text(encoding="utf-8")
    parsed = json.loads(raw.strip())
    forbidden_keys = {"transcript", "text", "prompt", "reply", "audio"}
    assert forbidden_keys.isdisjoint(parsed.keys())

    # AST invariant: botex/voice/*.py must never import botex.providers
    voice_dir = Path("botex/voice")
    for py_file in voice_dir.glob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("botex.providers"), (
                        f"{py_file} imports {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("botex.providers"), (
                    f"{py_file} imports from {node.module}"
                )
