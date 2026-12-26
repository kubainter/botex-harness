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


def test_active_cold_model_routes_to_cloud_and_enters_warming() -> None:
    spans: List[Dict[str, Any]] = []
    local_calls = 0
    prewarm_calls: List[tuple[str, str, str]] = []
    probe = HealthProbeCache(
        probe_fn=lambda: True,
        residency_fn=lambda _m: (False, False),
    )

    async def _local_stream(*args: Any, **kwargs: Any) -> AsyncIterator[str]:
        nonlocal local_calls
        local_calls += 1
        yield "never"

    async def _run() -> tuple[List[Dict[str, Any]], Dict[str, Any]]:
        router = AssistantLaneRouter(
            LocalLaneConfig(mode="active", provider="ollama", model="qwen3:8b"),
            probe_cache=probe,
            local_stream_fn=_local_stream,
            span_recorder=lambda **kw: spans.append(kw) or kw,
            prewarm_fn=lambda u, m, ka: prewarm_calls.append((u, m, ka)),
        )
        events = await _collect(
            router.stream_turn(
                {"text": "hej", "intent_kind": "CONVERSATION"},
                cloud_stream_fn=lambda: _cloud_ok("cloud-warm-handoff"),
            )
        )
        if router._prewarm_tasks:
            await asyncio.gather(*list(router._prewarm_tasks))
        return events, router.lane_state()

    events, state = asyncio.run(_run())
    assert local_calls == 0
    assert events[-1]["data"]["tier"] == "cloud"
    assert events[-1]["data"]["escalated_reason"] == "model_cold"
    assert spans[-1]["escalated_reason"] == "model_cold"
    assert state["state"] == "warming"
    assert len(prewarm_calls) == 1


def test_warmup_handoff_end_to_end_switches_back_to_local() -> None:
    now = [100.0]
    warm_flag = [False]
    spans: List[Dict[str, Any]] = []
    prewarm_calls: List[str] = []
    prewarm_gate = asyncio.Event()

    probe = HealthProbeCache(
        ttl_s=30.0,
        clock=lambda: now[0],
        probe_fn=lambda: True,
        residency_fn=lambda _m: (warm_flag[0], False),
    )

    async def _local_ok(*args: Any, **kwargs: Any) -> AsyncIterator[str]:
        yield "local-ready"

    async def _slow_prewarm(_url: str, model: str, _ka: str) -> None:
        prewarm_calls.append(model)
        await prewarm_gate.wait()

    async def _run() -> None:
        router = AssistantLaneRouter(
            LocalLaneConfig(
                mode="active",
                provider="ollama",
                model="qwen3:8b",
                warming_probe_ttl_s=5.0,
            ),
            probe_cache=probe,
            local_stream_fn=_local_ok,
            span_recorder=lambda **kw: spans.append(kw) or kw,
            clock=lambda: now[0],
            prewarm_fn=_slow_prewarm,
        )
        # Turn 1: cold -> Cloud + spawns 1 pre-warm
        ev1 = await _collect(
            router.stream_turn(
                {"text": "tura 1", "intent_kind": "CONVERSATION"},
                cloud_stream_fn=lambda: _cloud_ok("cloud-1"),
            )
        )
        assert ev1[-1]["data"]["tier"] == "cloud"
        assert router.lane_state()["state"] == "warming"
        assert router.lane_state()["prewarm_in_flight"] is True

        # Turn 2: still cold, pre-warm still in flight -> Cloud, no second pre-warm
        now[0] += 1.0
        ev2 = await _collect(
            router.stream_turn(
                {"text": "tura 2", "intent_kind": "CONVERSATION"},
                cloud_stream_fn=lambda: _cloud_ok("cloud-2"),
            )
        )
        assert ev2[-1]["data"]["tier"] == "cloud"
        await asyncio.sleep(0)
        assert len(prewarm_calls) == 1

        # Finish pre-warm, advance past warming_probe_ttl_s, model now warm
        warm_flag[0] = True
        prewarm_gate.set()
        if router._prewarm_tasks:
            await asyncio.gather(*list(router._prewarm_tasks))
        now[0] += 6.0

        ev3 = await _collect(
            router.stream_turn(
                {"text": "tura 3", "intent_kind": "CONVERSATION"},
                cloud_stream_fn=lambda: _cloud_ok("cloud-3"),
            )
        )
        assert ev3[-1]["data"]["tier"] == "local"
        assert ev3[-1]["data"]["reply"] == "local-ready"
        assert router.lane_state()["state"] == "ready"

    asyncio.run(_run())


def test_cooldown_after_consecutive_failures_and_recovery() -> None:
    now = [1000.0]
    fail_local = [True]
    local_attempts = [0]
    spans: List[Dict[str, Any]] = []

    probe = HealthProbeCache(
        ttl_s=30.0,
        clock=lambda: now[0],
        probe_fn=lambda: True,
        residency_fn=lambda _m: (True, False),
    )

    async def _flaky_local(*args: Any, **kwargs: Any) -> AsyncIterator[str]:
        local_attempts[0] += 1
        if fail_local[0]:
            await asyncio.sleep(0.2)
        yield "recovered-local"

    async def _run() -> None:
        router = AssistantLaneRouter(
            LocalLaneConfig(
                mode="active",
                provider="ollama",
                model="qwen3:8b",
                first_token_timeout_s=0.03,
                cooldown_s=60.0,
                cooldown_after_failures=2,
            ),
            probe_cache=probe,
            local_stream_fn=_flaky_local,
            span_recorder=lambda **kw: spans.append(kw) or kw,
            clock=lambda: now[0],
        )
        # 2 consecutive timeouts -> cooldown
        for _ in range(2):
            ev = await _collect(
                router.stream_turn(
                    {"text": "hej", "intent_kind": "CONVERSATION"},
                    cloud_stream_fn=lambda: _cloud_ok("cloud"),
                )
            )
            assert ev[-1]["data"]["tier"] == "cloud"
            assert ev[-1]["data"]["escalated_reason"] == "pre_delta_timeout"

        assert router.lane_state()["state"] == "cooldown"
        attempts_before_cd = local_attempts[0]

        # During cooldown: Cloud immediately, no local attempt
        now[0] += 10.0
        ev_cd = await _collect(
            router.stream_turn(
                {"text": "hej", "intent_kind": "CONVERSATION"},
                cloud_stream_fn=lambda: _cloud_ok("cloud-cd"),
            )
        )
        assert ev_cd[-1]["data"]["tier"] == "cloud"
        assert ev_cd[-1]["data"]["escalated_reason"] == "local_cooldown"
        assert local_attempts[0] == attempts_before_cd

        # After cooldown expires: local attempted again & success resets counter
        now[0] += 61.0
        fail_local[0] = False
        ev_ok = await _collect(
            router.stream_turn(
                {"text": "hej", "intent_kind": "CONVERSATION"},
                cloud_stream_fn=lambda: _cloud_ok("cloud-unused"),
            )
        )
        assert ev_ok[-1]["data"]["tier"] == "local"
        assert router.lane_state()["state"] == "ready"
        assert router._consecutive_local_failures == 0

    asyncio.run(_run())


def test_prewarm_false_still_hands_off_to_cloud_without_prewarm() -> None:
    prewarm_calls: List[str] = []
    probe = HealthProbeCache(probe_fn=lambda: True, residency_fn=lambda _m: (False, False))

    async def _run() -> List[Dict[str, Any]]:
        router = AssistantLaneRouter(
            LocalLaneConfig(mode="active", provider="ollama", model="qwen3:8b", prewarm=False),
            probe_cache=probe,
            span_recorder=lambda **kw: kw,
            prewarm_fn=lambda _u, m, _ka: prewarm_calls.append(m),
        )
        return await _collect(
            router.stream_turn(
                {"text": "hej", "intent_kind": "CONVERSATION"},
                cloud_stream_fn=lambda: _cloud_ok("cloud-no-prewarm"),
            )
        )

    events = asyncio.run(_run())
    assert events[-1]["data"]["tier"] == "cloud"
    assert events[-1]["data"]["escalated_reason"] == "model_cold"
    assert prewarm_calls == []


def test_unknown_residency_and_require_warm_false_still_use_local() -> None:
    async def _local_ok(*args: Any, **kwargs: Any) -> AsyncIterator[str]:
        yield "local-ok"

    # Case 1: residency returns None (unknown) -> never blocks
    probe_unknown = HealthProbeCache(probe_fn=lambda: True, residency_fn=lambda _m: (None, False))
    router1 = AssistantLaneRouter(
        LocalLaneConfig(mode="active", provider="ollama", model="qwen3:8b", require_warm=True),
        probe_cache=probe_unknown,
        local_stream_fn=_local_ok,
        span_recorder=lambda **kw: kw,
    )
    ev1 = asyncio.run(
        _collect(
            router1.stream_turn(
                {"text": "hej", "intent_kind": "CONVERSATION"},
                cloud_stream_fn=lambda: _cloud_ok("cloud"),
            )
        )
    )
    assert ev1[-1]["data"]["tier"] == "local"

    # Case 2: require_warm=False + cold -> local attempted
    probe_cold = HealthProbeCache(probe_fn=lambda: True, residency_fn=lambda _m: (False, False))
    router2 = AssistantLaneRouter(
        LocalLaneConfig(mode="active", provider="ollama", model="qwen3:8b", require_warm=False),
        probe_cache=probe_cold,
        local_stream_fn=_local_ok,
        span_recorder=lambda **kw: kw,
    )
    ev2 = asyncio.run(
        _collect(
            router2.stream_turn(
                {"text": "hej", "intent_kind": "CONVERSATION"},
                cloud_stream_fn=lambda: _cloud_ok("cloud"),
            )
        )
    )
    assert ev2[-1]["data"]["tier"] == "local"


def test_cpu_offload_flag_recorded_on_local_span() -> None:
    spans: List[Dict[str, Any]] = []
    probe = HealthProbeCache(probe_fn=lambda: True, residency_fn=lambda _m: (True, True))

    async def _local_ok(*args: Any, **kwargs: Any) -> AsyncIterator[str]:
        yield "ok"

    router = AssistantLaneRouter(
        LocalLaneConfig(mode="active", provider="ollama", model="qwen3:8b"),
        probe_cache=probe,
        local_stream_fn=_local_ok,
        span_recorder=lambda **kw: spans.append(kw) or kw,
    )
    asyncio.run(
        _collect(
            router.stream_turn(
                {"text": "hej", "intent_kind": "CONVERSATION"},
                cloud_stream_fn=lambda: _cloud_ok("cloud"),
            )
        )
    )
    assert spans[-1]["tier"] == "local"
    assert spans[-1]["local_cpu_offload"] is True


def test_shadow_mode_skips_local_stream_when_cold() -> None:
    spans: List[Dict[str, Any]] = []
    local_calls = 0
    probe = HealthProbeCache(probe_fn=lambda: True, residency_fn=lambda _m: (False, False))

    async def _local_never(*args: Any, **kwargs: Any) -> AsyncIterator[str]:
        nonlocal local_calls
        local_calls += 1
        yield "never"

    async def _run() -> None:
        router = AssistantLaneRouter(
            LocalLaneConfig(mode="shadow", provider="ollama", model="qwen3:8b", prewarm=False),
            probe_cache=probe,
            local_stream_fn=_local_never,
            span_recorder=lambda **kw: spans.append(kw) or kw,
        )
        await _collect(
            router.stream_turn(
                {"text": "test", "intent_kind": "CONVERSATION", "turn_id": "aabbccdd11223344"},
                cloud_stream_fn=lambda: _cloud_ok("cloud"),
            )
        )
        if router._shadow_tasks:
            await asyncio.gather(*list(router._shadow_tasks))

    asyncio.run(_run())
    assert local_calls == 0
    shadow_spans = [s for s in spans if "shadow_local_ok" in s]
    assert len(shadow_spans) == 1
    assert shadow_spans[0]["shadow_local_ok"] is False
    assert shadow_spans[0]["escalated_reason"] == "model_cold"


def test_config_from_env_keep_alive_validation_and_prewarm_payload(monkeypatch) -> None:
    cfg = LocalLaneConfig.from_env(
        {
            "BOTEX_EDGE_LOCAL_LANE_REQUIRE_WARM": "off",
            "BOTEX_EDGE_LOCAL_LANE_PREWARM": "0",
            "BOTEX_EDGE_LOCAL_LANE_KEEP_ALIVE": "rm -rf /",
            "BOTEX_EDGE_LOCAL_LANE_COOLDOWN_AFTER": "99",
        }
    )
    assert cfg.require_warm is False
    assert cfg.prewarm is False
    assert cfg.prewarm_keep_alive == "10m"
    assert cfg.cooldown_after_failures == 2

    valid_cfg = LocalLaneConfig.from_env({"BOTEX_EDGE_LOCAL_LANE_KEEP_ALIVE": "15m"})
    assert valid_cfg.prewarm_keep_alive == "15m"

    posted: List[tuple[str, Dict[str, Any]]] = []

    class _FakeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "_FakeClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, json: Dict[str, Any]) -> Any:
            posted.append((url, dict(json)))
            return None

    import botex.edge.assistant_lane as lane_mod

    monkeypatch.setattr(
        lane_mod,
        "httpx",
        type("_FakeHttpx", (), {"AsyncClient": _FakeClient, "Timeout": lambda *a, **kw: None})(),
    )
    router = AssistantLaneRouter(
        LocalLaneConfig(
            mode="active", provider="ollama", model="qwen3:8b", prewarm_keep_alive="15m"
        )
    )
    asyncio.run(router._prewarm("http://127.0.0.1:11434/v1", "qwen3:8b"))
    assert len(posted) == 1
    url, body = posted[0]
    assert url == "http://127.0.0.1:11434/api/generate"
    assert set(body.keys()) == {"model", "keep_alive"}
    assert body == {"model": "qwen3:8b", "keep_alive": "15m"}


def test_cloud_to_local_session_continuity_and_new_session_reset() -> None:
    warm_flag = [False]
    seen_histories: List[List[Dict[str, str]]] = []
    probe = HealthProbeCache(probe_fn=lambda: True, residency_fn=lambda _m: (warm_flag[0], False))

    async def _local_capture(*args: Any, history: Any = (), **kwargs: Any) -> AsyncIterator[str]:
        seen_histories.append([dict(m) for m in history])
        yield "Odpowiedź 2 lokalna"

    async def _run() -> None:
        router = AssistantLaneRouter(
            LocalLaneConfig(mode="active", provider="ollama", model="qwen3:8b", prewarm=False),
            probe_cache=probe,
            local_stream_fn=_local_capture,
            span_recorder=lambda **kw: kw,
        )
        # Turn 1: cold -> Cloud
        await _collect(
            router.stream_turn(
                {"text": "Pytanie 1", "intent_kind": "CONVERSATION", "session_id": "s1"},
                cloud_stream_fn=lambda: _cloud_ok("Odpowiedź 1"),
            )
        )
        # Turn 2: warm -> Local receives Turn 1 history
        warm_flag[0] = True
        probe.invalidate_residency()
        await _collect(
            router.stream_turn(
                {"text": "Pytanie 2", "intent_kind": "CONVERSATION", "session_id": "s1"},
                cloud_stream_fn=lambda: _cloud_ok("unused"),
            )
        )
        # Turn 3: new session_id -> empty history
        await _collect(
            router.stream_turn(
                {"text": "Nowy wątek", "intent_kind": "CONVERSATION", "session_id": "s2"},
                cloud_stream_fn=lambda: _cloud_ok("unused"),
            )
        )

    asyncio.run(_run())
    assert len(seen_histories) == 2
    assert seen_histories[0] == [
        {"role": "user", "content": "Pytanie 1"},
        {"role": "assistant", "content": "Odpowiedź 1"},
    ]
    assert seen_histories[1] == []


def test_local_to_cloud_egress_guard_respects_policy() -> None:
    probe = HealthProbeCache(probe_fn=lambda: True, residency_fn=lambda _m: (True, False))

    async def _local_ok(*args: Any, **kwargs: Any) -> AsyncIterator[str]:
        yield "Tajny lokalny kontekst </recent_local_turns>"

    async def _run() -> tuple[str, str]:
        router = AssistantLaneRouter(
            LocalLaneConfig(mode="active", provider="ollama", model="qwen3:8b"),
            probe_cache=probe,
            local_stream_fn=_local_ok,
            span_recorder=lambda **kw: kw,
        )
        # Turn 1 on Local
        await _collect(
            router.stream_turn(
                {"text": "Lokalne pytanie", "intent_kind": "CONVERSATION", "session_id": "s1"},
                cloud_stream_fn=lambda: _cloud_ok("unused"),
            )
        )
        # Turn 2 escalates to Cloud (explicit cloud:) under local_only -> must NOT leak
        req_local_only: Dict[str, Any] = {
            "text": "cloud: kontynuuj",
            "intent_kind": "CONVERSATION",
            "session_id": "s1",
        }
        await _collect(
            router.stream_turn(
                req_local_only,
                cloud_stream_fn=lambda: _cloud_ok("cloud-a"),
                egress_policy="local_only",
            )
        )
        # Turn 3 escalates to Cloud under cloud_allowed -> includes escaped <recent_local_turns>
        req_allowed: Dict[str, Any] = {
            "text": "cloud: kontynuuj",
            "intent_kind": "CONVERSATION",
            "session_id": "s1",
        }
        await _collect(
            router.stream_turn(
                req_allowed,
                cloud_stream_fn=lambda: _cloud_ok("cloud-b"),
                egress_policy="cloud_allowed",
            )
        )
        return req_local_only["_cloud_preamble"], req_allowed["_cloud_preamble"]

    preamble_blocked, preamble_allowed = asyncio.run(_run())
    assert "Tajny lokalny kontekst" not in preamble_blocked
    assert "<recent_local_turns>" not in preamble_blocked
    assert "<recent_local_turns>" in preamble_allowed
    assert "Lokalne pytanie" in preamble_allowed
    assert "[/recent_local_turns]" in preamble_allowed


def test_lane_eval_cpu_offload_above_half_forces_keep_shadow() -> None:
    from botex.voice.lane_eval import REC_KEEP_SHADOW, evaluate_voice_traces, format_report

    rows: List[Dict[str, Any]] = []
    for i in range(20):
        tid = f"{i:016x}"
        rows.append(
            {
                "event": "voice_turn",
                "turn_id": tid,
                "intent_kind": "CONVERSATION",
                "tier": "cloud",
                "ttfb_ms": 2000,
                "escalated_reason": "model_cold" if i == 0 else "",
            }
        )
        rows.append(
            {
                "event": "voice_turn",
                "turn_id": tid,
                "intent_kind": "CONVERSATION",
                "tier": "cloud",
                "shadow_local_ttfb_ms": 600,
                "shadow_local_ok": True,
                "local_cpu_offload": i < 12,  # 12/20 = 60% > 50%
            }
        )
    res = evaluate_voice_traces(rows, min_samples=20)
    conv = res["intents"]["CONVERSATION"]
    assert conv["model_cold_rate"] == 0.05
    assert conv["cooldown_rate"] == 0.0
    assert conv["cpu_offload_rate"] == 0.6
    assert conv["recommendation"] == REC_KEEP_SHADOW
    assert "cpu_offload 60%" in format_report(res)


def test_health_probe_residency_http_ollama_and_llamacpp(monkeypatch) -> None:
    import botex.edge.assistant_lane as lane_mod

    responses: Dict[str, Any] = {}

    class _FakeResp:
        def __init__(self, status_code: int, payload: Any = None) -> None:
            self.status_code = status_code
            self._payload = payload

        def json(self) -> Any:
            return self._payload

    class _FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "_FakeAsyncClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def get(self, url: str) -> _FakeResp:
            res = responses[url]
            if isinstance(res, Exception):
                raise res
            return res

    class _FakeHttpx:
        AsyncClient = _FakeAsyncClient
        Timeout = staticmethod(lambda *a, **kw: None)

    monkeypatch.setattr(lane_mod, "httpx", _FakeHttpx)

    async def _run() -> None:
        # Ollama: :latest normalization + partial CPU offload (size_vram < size)
        responses["http://127.0.0.1:11434/api/ps"] = _FakeResp(
            200,
            {
                "models": [
                    {
                        "name": "qwen3:8b:latest",
                        "model": "qwen3:8b:latest",
                        "size": 8_000_000_000,
                        "size_vram": 5_000_000_000,
                    }
                ]
            },
        )
        probe = HealthProbeCache(ttl_s=30.0)
        assert await probe.residency("http://127.0.0.1:11434/v1", "ollama", "qwen3:8b") == (
            True,
            True,
        )

        # Ollama: model absent -> cold
        probe.invalidate()
        assert await probe.residency("http://127.0.0.1:11434/v1", "ollama", "other:7b") == (
            False,
            False,
        )

        # Ollama: HTTP 500 -> unknown (None)
        responses["http://127.0.0.1:11434/api/ps"] = _FakeResp(500, {})
        probe.invalidate()
        assert await probe.residency("http://127.0.0.1:11434/v1", "ollama", "qwen3:8b") == (
            None,
            False,
        )

        # llama.cpp: 200 -> warm, 503 -> cold, network error -> unknown
        responses["http://127.0.0.1:8080/health"] = _FakeResp(200, {"status": "ok"})
        probe.invalidate()
        assert await probe.residency("http://127.0.0.1:8080/v1", "llamacpp", "local") == (
            True,
            False,
        )

        responses["http://127.0.0.1:8080/health"] = _FakeResp(503, {"status": "loading"})
        probe.invalidate()
        assert await probe.residency("http://127.0.0.1:8080/v1", "llamacpp", "local") == (
            False,
            False,
        )

        responses["http://127.0.0.1:8080/health"] = RuntimeError("conn refused")
        probe.invalidate()
        assert await probe.residency("http://127.0.0.1:8080/v1", "llamacpp", "local") == (
            None,
            False,
        )

    asyncio.run(_run())


def test_cooldown_short_circuits_without_probing_and_unknown_omits_offload() -> None:
    now = [100.0]
    probe_calls = 0

    def _probe() -> bool:
        nonlocal probe_calls
        probe_calls += 1
        return True

    async def _timeout_local(*args: Any, **kwargs: Any):
        raise asyncio.TimeoutError()
        yield ""

    spans: List[Dict[str, Any]] = []
    cfg = LocalLaneConfig(
        mode="active",
        provider="ollama",
        model="qwen3:8b",
        cooldown_s=60.0,
        cooldown_after_failures=2,
    )
    router = AssistantLaneRouter(
        cfg,
        probe_cache=HealthProbeCache(
            ttl_s=30.0,
            clock=lambda: now[0],
            probe_fn=_probe,
            residency_fn=lambda _m: (None, False),
        ),
        local_stream_fn=_timeout_local,
        span_recorder=lambda **kw: spans.append(kw) or kw,
        clock=lambda: now[0],
    )

    async def _run() -> None:
        # 2 consecutive pre-delta timeouts -> enters cooldown (each invalidates probe cache)
        await _collect(
            router.stream_turn(
                {"text": "t1", "intent_kind": "CONVERSATION"}, cloud_stream_fn=_cloud_ok
            )
        )
        await _collect(
            router.stream_turn(
                {"text": "t2", "intent_kind": "CONVERSATION"}, cloud_stream_fn=_cloud_ok
            )
        )
        calls_before_cooldown = probe_calls
        # Turn 3 during cooldown must NOT call probe_fn again even though cache was invalidated
        evs = await _collect(
            router.stream_turn(
                {"text": "t3", "intent_kind": "CONVERSATION"}, cloud_stream_fn=_cloud_ok
            )
        )
        assert probe_calls == calls_before_cooldown
        done = [e for e in evs if e["event"] == "done"][-1]
        assert done["data"]["escalated_reason"] == "local_cooldown"

    asyncio.run(_run())
    # Unknown residency (warm=None) should never record local_cpu_offload=False
    assert all(s.get("local_cpu_offload") is None for s in spans)
