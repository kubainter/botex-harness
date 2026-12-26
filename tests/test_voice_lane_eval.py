"""Tests for Plan 039: turn_id voice telemetry correlation and offline Tier-0 evaluator."""

from __future__ import annotations

import ast
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import botex.providers.analytics as analytics
from botex.voice.lane_eval import (
    REC_ELIGIBLE_FOR_ACTIVE,
    REC_INSUFFICIENT_DATA,
    REC_KEEP_SHADOW,
    REC_LOCAL_UNHEALTHY,
    evaluate_voice_traces,
    format_report,
    load_voice_rows,
)


def _shadow_turn_rows(
    turn_id: str,
    *,
    intent_kind: str = "CONVERSATION",
    cloud_ttfb: int = 1800,
    local_ttfb: int = 800,
    shadow_ok: bool = True,
    feedback: str = "accept",
    barge_in: bool = False,
) -> List[Dict[str, Any]]:
    return [
        {
            "event": "voice_turn",
            "turn_id": turn_id,
            "intent_kind": intent_kind,
            "tier": "cloud",
            "ttfb_ms": cloud_ttfb,
            "barge_in": False,
            "feedback": "",
        },
        {
            "event": "voice_turn",
            "turn_id": turn_id,
            "intent_kind": intent_kind,
            "tier": "cloud",
            "shadow_local_ttfb_ms": local_ttfb if shadow_ok else None,
            "shadow_local_ok": shadow_ok,
        },
        {
            "event": "voice_turn",
            "turn_id": turn_id,
            "intent_kind": intent_kind,
            "tier": "cloud",
            "stt_ms": 120,
            "tts_ms": 300,
            "barge_in": barge_in,
            "feedback": feedback,
        },
    ]


def test_rows_joined_by_turn_id_and_uncorrelated_counted() -> None:
    rows: List[Dict[str, Any]] = []
    rows.extend(
        _shadow_turn_rows(
            "a1b2c3d4e5f60001", cloud_ttfb=1900, local_ttfb=750, feedback="up", barge_in=True
        )
    )
    rows.extend(
        _shadow_turn_rows("a1b2c3d4e5f60002", cloud_ttfb=2100, local_ttfb=950, feedback="retry")
    )
    # Uncorrelated rows (empty turn_id) + non-voice event
    rows.append(
        {"event": "voice_turn", "turn_id": "", "intent_kind": "CONVERSATION", "tier": "cloud"}
    )
    rows.append({"event": "voice_turn", "intent_kind": "CONVERSATION", "tier": "cloud"})
    rows.append({"event": "task_run", "turn_id": "deadbeef12345678"})

    res = evaluate_voice_traces(rows, min_samples=2)
    assert res["total_rows"] == 8
    assert res["correlated_turns"] == 2
    assert res["uncorrelated_rows"] == 2

    conv = res["intents"]["CONVERSATION"]
    assert conv["turns"] == 2
    assert conv["cloud_ttfb_p50"] == 1900
    assert conv["cloud_ttfb_p95"] == 2100
    assert conv["local_ttfb_p50"] == 750
    assert conv["local_ttfb_p95"] == 950
    assert conv["shadow_ok_rate"] == 1.0
    assert conv["barge_in_rate"] == 0.5
    assert conv["retry_rate"] == 0.5
    assert conv["thumbs_up"] == 1
    assert conv["thumbs_down"] == 0


def test_insufficient_data_below_min_samples() -> None:
    rows: List[Dict[str, Any]] = []
    for i in range(5):
        rows.extend(_shadow_turn_rows(f"{i:016x}", cloud_ttfb=2000, local_ttfb=500))
    res = evaluate_voice_traces(rows, min_samples=20)
    assert res["intents"]["CONVERSATION"]["recommendation"] == REC_INSUFFICIENT_DATA


def test_local_unhealthy_when_shadow_ok_rate_below_95_percent() -> None:
    rows: List[Dict[str, Any]] = []
    for i in range(20):
        rows.extend(
            _shadow_turn_rows(
                f"{i:016x}",
                cloud_ttfb=2000,
                local_ttfb=600,
                shadow_ok=(i >= 2),  # 18/20 = 0.90 < 0.95
            )
        )
    res = evaluate_voice_traces(rows, min_samples=20)
    assert res["intents"]["CONVERSATION"]["shadow_ok_rate"] == 0.9
    assert res["intents"]["CONVERSATION"]["recommendation"] == REC_LOCAL_UNHEALTHY


def test_eligible_for_active_when_fast_and_healthy() -> None:
    rows: List[Dict[str, Any]] = []
    for i in range(20):
        rows.extend(
            _shadow_turn_rows(
                f"{i:016x}",
                cloud_ttfb=1900 + i * 5,
                local_ttfb=750 + i * 5,
                shadow_ok=True,
                feedback="up" if i < 6 else "accept",
            )
        )
    res = evaluate_voice_traces(rows, min_samples=20, ttfb_budget_ms=2500)
    conv = res["intents"]["CONVERSATION"]
    assert conv["recommendation"] == REC_ELIGIBLE_FOR_ACTIVE
    report = format_report(res, locale="pl")
    assert "CONVERSATION: eligible_for_active" in report
    assert "BOTEX_EDGE_LOCAL_LANE_MODE=active" in report


def test_keep_shadow_when_thumbs_down_exceeds_10_percent() -> None:
    rows: List[Dict[str, Any]] = []
    for i in range(20):
        fb = "accept"
        if i in (0, 1):
            fb = "down"
        elif i in (2, 3, 4, 5):
            fb = "up"
        rows.extend(
            _shadow_turn_rows(
                f"{i:016x}",
                cloud_ttfb=2000,
                local_ttfb=500,
                shadow_ok=True,
                feedback=fb,
            )
        )
    # 2 down / 6 total = 33.3% > 10%
    res = evaluate_voice_traces(rows, min_samples=20, ttfb_budget_ms=2500)
    conv = res["intents"]["CONVERSATION"]
    assert conv["thumbs_up"] == 4
    assert conv["thumbs_down"] == 2
    assert conv["recommendation"] == REC_KEEP_SHADOW


def test_load_voice_rows_skips_malformed_and_old(tmp_path: Path) -> None:
    now = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
    recent_ts = (now - timedelta(days=2)).isoformat()
    old_ts = (now - timedelta(days=15)).isoformat()
    ledger = tmp_path / ".agent_analytics.jsonl"
    lines = [
        "{not valid json",
        json.dumps({"event": "task_run", "ts": recent_ts}),
        json.dumps(
            {
                "event": "voice_turn",
                "ts": old_ts,
                "turn_id": "0000000000000001",
                "intent_kind": "CONVERSATION",
            }
        ),
        json.dumps(
            {
                "event": "voice_turn",
                "ts": recent_ts,
                "turn_id": "0000000000000002",
                "intent_kind": "CONVERSATION",
            }
        ),
    ]
    ledger.write_text("\n".join(lines) + "\n", encoding="utf-8")

    loaded = load_voice_rows(ledger, since_days=7, now=now)
    assert len(loaded) == 1
    assert loaded[0]["turn_id"] == "0000000000000002"


def test_record_voice_span_sanitizes_turn_id_and_accepts_ratings(
    tmp_path: Path, monkeypatch
) -> None:
    ledger = tmp_path / ".agent_analytics.jsonl"
    monkeypatch.setattr(analytics, "_ledger_jsonl", lambda: ledger)

    bad = analytics.record_voice_span(turn_id="ZZZ<script>", feedback="up")
    good = analytics.record_voice_span(turn_id="a1b2c3d4e5f60718", feedback="down")
    assert bad["turn_id"] == ""
    assert bad["feedback"] == "up"
    assert good["turn_id"] == "a1b2c3d4e5f60718"
    assert good["feedback"] == "down"


def test_lane_eval_module_has_no_network_or_provider_imports() -> None:
    src = Path("botex/voice/lane_eval.py").read_text(encoding="utf-8")
    tree = ast.parse(src, filename="botex/voice/lane_eval.py")
    forbidden_prefixes = ("botex.providers", "httpx", "urllib")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(forbidden_prefixes), alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(forbidden_prefixes), node.module
