# SPDX-License-Identifier: Apache-2.0

# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)

"""Hermetic tests for Plan 072 - Proactive Swarm Watch (policy, filter, cloud, edge, ears)."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest
from fastapi.testclient import TestClient

import botex  # noqa: F401  # legacy alias graft must be installed first
import botex.server.server_cloud as server_cloud
from botex.core.device_tokens import DeviceTokenStore
from botex.edge.runner import EdgeHostDaemon, _SWARM_WATCH_QUEUE_MAX
from botex.server.server_cloud import (
    _EDGE_SESSIONS,
    _GATEWAY_RATE_LIMITER,
    _emit_swarm_watch_to_edge,
    _maybe_emit_swarm_watch_from_broadcast,
    get_swarm_watch_policy,
    save_swarm_watch_policy,
)
from botex.voice.app import ActivationMode, BotexEarsApp
from botex.voice.intent_router import VoiceIntentRouter
from botex.voice.osd_tk import TransientOSD
from botex.voice.swarm_watch import (
    ALLOWED_WATCH_KINDS,
    BYSTANDER_GENERIC_PL,
    DEFAULT_RATE_LIMIT_SECONDS,
    MAX_DIGEST_BUFFER,
    MAX_RATE_LIMIT_SECONDS,
    MAX_SUMMARY_CHARS,
    MAX_TITLE_CHARS,
    MIN_RATE_LIMIT_SECONDS,
    SwarmWatchEvent,
    SwarmWatchFilter,
    SwarmWatchPolicy,
    build_safe_pwa_url,
    is_in_quiet_hours,
    sanitize_deep_link_hash,
)
from botex.voice.tray_win32 import (
    MENU_ID_SWARM_WATCH_DND,
    MENU_ID_SWARM_WATCH_PRIVACY,
    Win32TrayController,
)
from botex.voice.types import OSDContractCard, VoiceEventName

_SK = "sk-abcdefghijklmnopqrstuvwxyz1234567890"
_AIZA = "AIzaSyA1234567890abcdefghijklmnopqr123"
_PWA = "https://pwa.example.com"


@pytest.fixture(autouse=True)
def _watch_env(monkeypatch, tmp_path: Path) -> Iterator[Dict[str, Any]]:
    """Pin the policy file, Cloud state and edge sessions into tmp_path."""
    monkeypatch.setenv("BOTEX_SWARM_WATCH_POLICY_PATH", str(tmp_path / "policy.json"))
    monkeypatch.delenv("BOTEX_PWA_URL", raising=False)
    monkeypatch.setattr(server_cloud, "_SWARM_WATCH_POLICY_CACHE", None)
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN_HASH", raising=False)
    monkeypatch.delenv("BOTEX_STRICT_AUTH", raising=False)
    monkeypatch.setenv("BOTEX_GATEWAY_RPM", "240")
    monkeypatch.setenv("BOTEX_SWARM_STORE_DB", str(tmp_path / "swarm_store.db"))
    _GATEWAY_RATE_LIMITER.reset()
    saved_sessions = dict(_EDGE_SESSIONS)
    _EDGE_SESSIONS.clear()
    monkeypatch.setattr(
        "botex.ops.migrate_projects.ensure_projects_migrated",
        lambda *args, **kwargs: {"ok": True, "roots": [], "total_updated": 0},
    )
    ws_dir = tmp_path / "cloud_ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    store = DeviceTokenStore(ws_dir / ".botex" / "device_tokens.json")
    monkeypatch.setattr(server_cloud, "_edge_token_store", lambda: store)
    monkeypatch.setattr(server_cloud, "resolve_workspace", lambda value="": str(ws_dir))
    yield {"policy_path": tmp_path / "policy.json", "store": store}
    _EDGE_SESSIONS.clear()
    _EDGE_SESSIONS.update(saved_sessions)
    _GATEWAY_RATE_LIMITER.reset()
    from botex.core import swarm_store

    swarm_store.close_swarm_store_dbs()


class _FakeEdgeSession:
    def __init__(self, device_id: str, *, live: bool = True, raises: bool = False) -> None:
        self.device_id = device_id
        self.live = live
        self.raises = raises
        self.frames: List[Tuple[Dict[str, Any], Optional[int]]] = []

    def is_live(self) -> bool:
        return self.live

    def enqueue_frame(self, payload: Dict[str, Any], *, priority: Optional[int] = None) -> Any:
        if self.raises:
            raise RuntimeError("outbox down")
        self.frames.append((dict(payload), priority))


def _policy_path_env() -> str:
    return str(os.environ["BOTEX_SWARM_WATCH_POLICY_PATH"])


def _event(kind: str = "order_done", **overrides: Any) -> SwarmWatchEvent:
    base: Dict[str, Any] = {
        "event_id": "sw_1",
        "kind": kind,
        "severity": "info",
        "title": f"{kind} title",
        "summary": "summary",
        "deep_link_hash": "#tasks?order=wo_123",
        "order_id": "wo_123",
        "created_at": 1.0,
    }
    base.update(overrides)
    return SwarmWatchEvent.from_dict(base)  # type: ignore[return-value]


# ---------------------------------------------------------------- policy engine


def test_policy_defaults_and_round_trip() -> None:
    pol = SwarmWatchPolicy.from_dict(None)
    assert pol == SwarmWatchPolicy()
    assert pol.to_dict() == {
        "enabled": True,
        "dnd": False,
        "delivery_mode": "silent_osd",
        "bystander_privacy": False,
        "quiet_hours_start": None,
        "quiet_hours_end": None,
        "rate_limit_seconds": DEFAULT_RATE_LIMIT_SECONDS,
        "allowed_kinds": list(ALLOWED_WATCH_KINDS),
    }
    full = SwarmWatchPolicy.from_dict(
        {
            "enabled": False,
            "dnd": True,
            "delivery_mode": " Spoken ",
            "bystander_privacy": True,
            "quiet_hours_start": "22:00",
            "quiet_hours_end": "08:30",
            "rate_limit_seconds": "45",
            "allowed_kinds": ["approval_required"],
        }
    )
    assert full.delivery_mode == "spoken"
    assert full.rate_limit_seconds == 45
    assert full.allowed_kinds == ("approval_required",)
    assert SwarmWatchPolicy.from_dict(full.to_dict()) == full


@pytest.mark.parametrize(
    "raw, expected",
    [
        (None, DEFAULT_RATE_LIMIT_SECONDS),
        (True, DEFAULT_RATE_LIMIT_SECONDS),
        ("abc", DEFAULT_RATE_LIMIT_SECONDS),
        (1.9, MIN_RATE_LIMIT_SECONDS),
        (-100, MIN_RATE_LIMIT_SECONDS),
        (9999, MAX_RATE_LIMIT_SECONDS),
        ("120", 120),
    ],
)
def test_policy_rate_limit_is_clamped(raw: Any, expected: int) -> None:
    assert SwarmWatchPolicy.from_dict({"rate_limit_seconds": raw}).rate_limit_seconds == expected
    assert SwarmWatchPolicy(rate_limit_seconds=10_000).to_dict()["rate_limit_seconds"] == (
        MAX_RATE_LIMIT_SECONDS
    )


def test_policy_normalizes_modes_kinds_and_quiet_hours() -> None:
    pol = SwarmWatchPolicy.from_dict(
        {
            "delivery_mode": "yelling",
            "allowed_kinds": ["ORDER_DONE", " order_done ", "junk", None, "order_blocked"],
            "quiet_hours_start": " 24:00",
            "quiet_hours_end": "",
        }
    )
    assert pol.delivery_mode == "silent_osd"
    assert pol.allowed_kinds == ("order_done", "order_blocked")
    assert pol.quiet_hours_start is None
    assert pol.quiet_hours_end is None

    assert SwarmWatchPolicy.from_dict({"allowed_kinds": "order_done"}).allowed_kinds == (
        ALLOWED_WATCH_KINDS
    )
    assert SwarmWatchPolicy.from_dict({"allowed_kinds": []}).allowed_kinds == ()
    assert SwarmWatchPolicy(allowed_kinds=("order_done", "junk")).to_dict()["allowed_kinds"] == [
        "order_done"
    ]


@pytest.mark.parametrize(
    "start, end, now, expected",
    [
        ("09:00", "17:00", 9 * 60, True),
        ("09:00", "17:00", 12 * 60 + 30, True),
        ("09:00", "17:00", 17 * 60, False),
        ("09:00", "17:00", 8 * 60 + 59, False),
        ("22:00", "08:00", 23 * 60, True),
        ("22:00", "08:00", 0, True),
        ("22:00", "08:00", 7 * 60 + 59, True),
        ("22:00", "08:00", 8 * 60, False),
        ("22:00", "08:00", 12 * 60, False),
        ("22:00", "08:00", 24 * 60 + 23 * 60, True),
        ("22:00", "22:00", 23 * 60, False),
        (None, "08:00", 0, False),
        ("22:00", "nope", 0, False),
    ],
)
def test_is_in_quiet_hours(
    start: Optional[str], end: Optional[str], now: int, expected: bool
) -> None:
    assert is_in_quiet_hours(start, end, now_minutes=now) is expected


# ------------------------------------------------------- deep-link sanitization


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("#tasks?order=wo_123", "#tasks?order=wo_123"),
        ("tasks?order=wo_123", "#tasks?order=wo_123"),
        ("#approvals?id=act_1", "#approvals?id=act_1"),
        ("#truth", "#truth"),
        ("#TASKS?ORDER=a.b_c-9", "#tasks?order=a.b_c-9"),
        ("#tasks?task=t_1", "#tasks?task=t_1"),
        ("#tasks?order=" + "a" * 80, "#tasks?order=" + "a" * 80),
        ("javascript:alert(1)", ""),
        ("file:///etc/passwd", ""),
        ("//evil.com", ""),
        ("../tasks", ""),
        ("#orders", ""),
        ("#tasks?evil=1", "#tasks"),
        ("#tasks?order=a b", ""),
        ("#tasks?order=<script>", "#tasks"),
        ("#tasks?order=abc&x=1", "#tasks"),
        ("#tasks?order=" + "a" * 81, "#tasks"),
        ("  #tasks\n", "#tasks"),
        ("#ta\nsks", ""),
        ("#tasks?order=abc%0d%0a", "#tasks"),
        (None, ""),
        ("", ""),
    ],
)
def test_sanitize_deep_link_hash(raw: Any, expected: str) -> None:
    assert sanitize_deep_link_hash(raw) == expected


@pytest.mark.parametrize(
    "base, deep_link, expected",
    [
        (_PWA, "#tasks?order=wo_123", f"{_PWA}/#tasks?order=wo_123"),
        (_PWA + "/app/", "#approvals?id=act_1", f"{_PWA}/app/#approvals?id=act_1"),
        (_PWA + "/#junk", "#truth", f"{_PWA}/#truth"),
        (_PWA, "javascript:alert(1)", _PWA),
        (_PWA, "", _PWA),
        ("javascript:alert(1)", "#tasks", ""),
        ("file:///etc/passwd", "#tasks", ""),
        ("//evil.com", "#tasks", ""),
        ("", "#tasks", ""),
    ],
)
def test_build_safe_pwa_url(base: str, deep_link: str, expected: str) -> None:
    assert build_safe_pwa_url(base, deep_link) == expected


# ----------------------------------------------------------------- event model


def test_event_from_dict_masks_caps_and_sanitizes() -> None:
    event = SwarmWatchEvent.from_dict(
        {
            "event_id": "sw_9",
            "kind": " ORDER_DONE ",
            "severity": "BOGUS",
            "title": f"Done  {_SK}\n\tline2",
            "summary": f"{_AIZA} " + "lorem ipsum " * 100,
            "deep_link_hash": "javascript:alert(1)",
            "order_id": "wo_9",
            "created_at": 12.5,
        }
    )
    assert event is not None
    assert event.kind == "order_done"
    assert event.severity == "info"
    assert event.title == "Done [REDACTED] line2"
    assert _SK not in event.title
    assert event.summary.startswith("[REDACTED] lorem")
    assert event.summary.endswith("…")
    assert _AIZA not in event.summary
    assert MAX_SUMMARY_CHARS - 1 <= len(event.summary) <= MAX_SUMMARY_CHARS
    assert event.deep_link_hash == ""
    assert event.created_at == 12.5
    out = event.to_dict()
    assert out["type"] == "swarm_watch_event"
    assert out["order_id"] == "wo_9"
    assert SwarmWatchEvent.from_dict(out) == event

    long_title = SwarmWatchEvent.from_dict({"kind": "order_done", "title": "za długo " * 100})
    assert long_title is not None
    assert len(long_title.title) == MAX_TITLE_CHARS
    assert long_title.title.endswith("…")
    assert long_title.event_id.startswith("sw_")
    assert long_title.summary == ""


@pytest.mark.parametrize(
    "data",
    [
        None,
        "text",
        [],
        {"kind": "order_running", "title": "x"},
        {"title": "x"},
        {"kind": "order_done"},
    ],
)
def test_event_from_dict_rejects_invalid(data: Any) -> None:
    assert SwarmWatchEvent.from_dict(data) is None


def test_event_from_dict_tolerates_bad_timestamp_and_whitespace_title() -> None:
    event = SwarmWatchEvent.from_dict(
        {"kind": "order_done", "title": "ok", "created_at": "not-a-number"}
    )
    assert event is not None and event.created_at == 0.0
    assert SwarmWatchEvent.from_dict({"kind": "order_done", "title": "   \n "}) is None


# ----------------------------------------------------------------------- filter


@pytest.mark.parametrize(
    "policy, kind, now_minutes, reason",
    [
        (SwarmWatchPolicy(enabled=False), "order_done", None, "disabled"),
        (SwarmWatchPolicy(enabled=False, dnd=True), "junk", None, "disabled"),
        (SwarmWatchPolicy(allowed_kinds=("order_blocked",)), "order_done", None, "kind_filtered"),
        (SwarmWatchPolicy(dnd=True), "order_done", None, "dnd"),
        (
            SwarmWatchPolicy(quiet_hours_start="22:00", quiet_hours_end="08:00"),
            "order_done",
            300,
            "quiet_hours",
        ),
        (
            SwarmWatchPolicy(quiet_hours_start="09:00", quiet_hours_end="17:00"),
            "order_done",
            600,
            "quiet_hours",
        ),
    ],
)
def test_filter_suppression_reasons(
    policy: SwarmWatchPolicy, kind: str, now_minutes: Optional[int], reason: str
) -> None:
    flt = SwarmWatchFilter(policy)
    decision = flt.evaluate(_event(kind), now_ts=1000.0, now_minutes=now_minutes)
    assert decision.deliver is False
    assert decision.reason == reason
    assert decision.tts_text == ""
    assert decision.osd_title == ""


def test_filter_outside_quiet_hours_delivers() -> None:
    flt = SwarmWatchFilter(SwarmWatchPolicy(quiet_hours_start="09:00", quiet_hours_end="17:00"))
    assert flt.evaluate(_event(), now_ts=1.0, now_minutes=8 * 60).deliver is True
    assert flt.evaluate(_event(), now_ts=60.0, now_minutes=17 * 60).deliver is True
    assert flt.evaluate(_event(), now_ts=61.0, now_minutes=16 * 60 + 59).reason == "quiet_hours"


@pytest.mark.parametrize("mode", ["silent_osd", "chime_osd"])
def test_filter_delivers_non_spoken_decision(mode: str) -> None:
    flt = SwarmWatchFilter(SwarmWatchPolicy(delivery_mode=mode))
    decision = flt.evaluate(_event("order_blocked"), now_ts=5.0)
    assert decision.deliver is True
    assert decision.reason == "ok"
    assert decision.delivery_mode == mode
    assert decision.bundled_count == 1
    assert decision.osd_title == "order_blocked title"
    assert decision.osd_body == "summary"
    assert decision.tts_text == ""
    assert decision.deep_link_hash == "#tasks?order=wo_123"
    assert decision.metadata == {"event_id": "sw_1", "kind": "order_blocked", "order_id": "wo_123"}


def test_filter_spoken_uses_title_and_sanitizes_decision_link() -> None:
    flt = SwarmWatchFilter(SwarmWatchPolicy(delivery_mode="spoken"))
    decision = flt.evaluate(_event(deep_link_hash="javascript:alert(1)"), now_ts=5.0)
    assert decision.deliver is True
    assert decision.tts_text == "order_done title"
    assert decision.deep_link_hash == ""


def test_filter_rate_limit_and_digest_bundling() -> None:
    flt = SwarmWatchFilter(SwarmWatchPolicy(delivery_mode="spoken", rate_limit_seconds=30))

    first = flt.evaluate(_event("order_done", event_id="event_1"), now_ts=0.0)
    assert (first.deliver, first.reason, first.bundled_count) == (True, "ok", 1)

    limited = flt.evaluate(_event("order_done", event_id="event_2"), now_ts=10.0)
    assert (limited.deliver, limited.reason, limited.bundled_count) == (False, "rate_limited", 1)
    limited = flt.evaluate(_event("order_done", event_id="event_3"), now_ts=29.9)
    assert (limited.deliver, limited.bundled_count) == (False, 2)
    assert flt.pending_digest_count("order_done") == 2
    assert flt.pending_digest_count() == 2

    digest = flt.evaluate(_event("order_done", event_id="event_4"), now_ts=30.0)
    assert digest.deliver is True
    assert digest.reason == "digest"
    assert digest.bundled_count == 3
    assert digest.osd_title == "Rój: 3 nowych zdarzeń"
    assert digest.osd_body == "order_done title"
    assert digest.tts_text == "Masz 3 nowych zdarzeń w roju."
    assert digest.metadata["event_id"] == "event_4"
    assert flt.pending_digest_count() == 0


def test_filter_digest_buffer_is_capped() -> None:
    flt = SwarmWatchFilter(SwarmWatchPolicy(rate_limit_seconds=300))
    assert flt.evaluate(_event(), now_ts=0.0).deliver is True
    for i in range(MAX_DIGEST_BUFFER + 5):
        decision = flt.evaluate(_event(), now_ts=1.0 + i)
        assert decision.reason == "rate_limited"
        assert decision.bundled_count <= MAX_DIGEST_BUFFER
    assert flt.pending_digest_count() == MAX_DIGEST_BUFFER
    digest = flt.evaluate(_event(), now_ts=1000.0)
    assert digest.bundled_count == MAX_DIGEST_BUFFER + 1


def test_filter_rate_limit_is_per_category_and_uses_monotonic_clock() -> None:
    flt = SwarmWatchFilter(SwarmWatchPolicy(rate_limit_seconds=60))
    assert flt.evaluate(_event("order_done"), now_ts=0.0).deliver is True
    assert flt.evaluate(_event("order_blocked"), now_ts=1.0).deliver is True
    assert flt.evaluate(_event("approval_required"), now_ts=2.0).deliver is True
    assert flt.evaluate(_event("order_done"), now_ts=59.0).reason == "rate_limited"
    assert flt.evaluate(_event("order_done"), now_ts=60.0).reason == "digest"
    # default clock path (no explicit now_ts) must not raise
    assert SwarmWatchFilter().evaluate(_event()).deliver is True


@pytest.mark.parametrize("bundled", [False, True])
def test_filter_bystander_privacy_keeps_details_out_of_tts(bundled: bool) -> None:
    flt = SwarmWatchFilter(
        SwarmWatchPolicy(delivery_mode="spoken", bystander_privacy=True, rate_limit_seconds=30)
    )
    secret_title = f"wo_123 top secret {_SK} done"
    if bundled:
        assert flt.evaluate(_event(title=secret_title), now_ts=0.0).deliver is True
        assert flt.evaluate(_event(title=secret_title), now_ts=1.0).reason == "rate_limited"
    decision = flt.evaluate(_event(title=secret_title), now_ts=35.0)
    assert decision.deliver is True
    assert decision.bundled_count == (2 if bundled else 1)
    assert decision.tts_text == BYSTANDER_GENERIC_PL
    for leak in ("wo_123", "top secret", _SK, "[REDACTED]"):
        assert leak not in decision.tts_text
    # the visual card may still show the (masked) title
    if bundled:
        assert decision.osd_title == "Rój: 2 nowych zdarzeń"
    else:
        assert decision.osd_title.endswith("done")
    assert _SK not in decision.osd_title


def test_filter_update_policy_and_policy_property() -> None:
    flt = SwarmWatchFilter()
    assert flt.policy == SwarmWatchPolicy()
    flt.update_policy(SwarmWatchPolicy(dnd=True))
    assert flt.policy.dnd is True
    assert flt.evaluate(_event(), now_ts=1.0).reason == "dnd"


# ---------------------------------------------------------------- BoteX Cloud


def test_swarm_watch_policy_store_persists_normalized_json() -> None:
    policy_path = Path(_policy_path_env())
    assert get_swarm_watch_policy() == SwarmWatchPolicy().to_dict()
    assert not policy_path.exists()

    saved = save_swarm_watch_policy({"dnd": True, "rate_limit_seconds": 5_000, "junk": "x"})
    assert saved["dnd"] is True
    assert saved["rate_limit_seconds"] == MAX_RATE_LIMIT_SECONDS
    assert "junk" not in saved
    assert policy_path.is_file()
    assert json.loads(policy_path.read_text(encoding="utf-8")) == saved
    assert get_swarm_watch_policy() == saved

    merged = save_swarm_watch_policy({"delivery_mode": "spoken"})
    assert merged["dnd"] is True
    assert merged["delivery_mode"] == "spoken"

    # corrupt file degrades to defaults instead of raising
    policy_path.write_text("{not json", encoding="utf-8")
    assert get_swarm_watch_policy() == SwarmWatchPolicy().to_dict()


def _emit_setup(monkeypatch, sessions: List[_FakeEdgeSession]) -> List[_FakeEdgeSession]:
    for sess in sessions:
        monkeypatch.setitem(_EDGE_SESSIONS, f"{sess.device_id}:ws-{id(sess)}", sess)
    return sessions


def test_emit_swarm_watch_to_edge_masks_dedupes_and_skips_dead_sessions(monkeypatch) -> None:
    sessions = _emit_setup(
        monkeypatch,
        [
            _FakeEdgeSession("dev1"),
            _FakeEdgeSession("dev1"),  # same device, second workspace
            _FakeEdgeSession("dev2"),
            _FakeEdgeSession("dev3", live=False),
            _FakeEdgeSession("dev4", raises=True),
        ],
    )

    async def _run() -> bool:
        return _emit_swarm_watch_to_edge(
            kind="order_done",
            severity="info",
            title=f"Zlecenie ukończone: wo_1 {_SK}",
            summary=f"reason {_AIZA}",
            deep_link_hash="#tasks?order=wo_1",
            order_id="wo_1",
        )

    assert asyncio.run(_run()) is True
    frames = [s.frames for s in sessions]
    assert [len(f) for f in frames] == [1, 0, 1, 0, 0]
    frame, priority = frames[0][0]
    assert frame["type"] == "swarm_watch_event"
    assert frame["kind"] == "order_done"
    assert frame["severity"] == "info"
    assert frame["title"] == "Zlecenie ukończone: wo_1 [REDACTED]"
    assert frame["summary"] == "reason [REDACTED]"
    assert frame["deep_link_hash"] == "#tasks?order=wo_1"
    assert frame["order_id"] == "wo_1"
    assert frame["event_id"].startswith("sw_")
    assert frame["created_at"] > 0
    assert priority == 1
    dumped = json.dumps([f[0][0] for f in frames if f])
    assert _SK not in dumped
    assert _AIZA not in dumped


def _emit_in_loop(**kwargs: Any) -> bool:
    async def _run() -> bool:
        return _emit_swarm_watch_to_edge(**kwargs)

    return asyncio.run(_run())


def test_emit_swarm_watch_to_edge_honors_policy_gates(monkeypatch) -> None:
    (only_dev,) = _emit_setup(monkeypatch, [_FakeEdgeSession("dev1")])
    save_swarm_watch_policy({"enabled": False})
    assert not _emit_in_loop(kind="order_done", severity="info", title="t")

    save_swarm_watch_policy({"enabled": True, "allowed_kinds": ["order_blocked"]})
    assert not _emit_in_loop(kind="order_done", severity="info", title="t")
    assert only_dev.frames == []
    assert _emit_in_loop(kind="order_blocked", severity="warning", title="t")
    assert len(only_dev.frames) == 1


def test_emit_swarm_watch_to_edge_without_sessions_or_loop_is_noop(monkeypatch) -> None:
    (dev,) = _emit_setup(monkeypatch, [_FakeEdgeSession("dev1")])
    # no running event loop and no sessions both fail closed
    assert not _emit_swarm_watch_to_edge(kind="order_done", severity="info", title="t")
    _EDGE_SESSIONS.clear()
    assert not _emit_in_loop(kind="order_done", severity="info", title="t")
    # blank title yields no event
    _emit_setup(monkeypatch, [dev])
    assert not _emit_in_loop(kind="order_done", severity="info", title="   ", summary="s")
    assert dev.frames == []


def test_maybe_emit_from_broadcast_maps_order_status(monkeypatch) -> None:
    (dev,) = _emit_setup(monkeypatch, [_FakeEdgeSession("dev1")])

    async def _run(payloads: List[Tuple[str, Dict[str, Any]]]) -> None:
        for event_type, payload in payloads:
            _maybe_emit_swarm_watch_from_broadcast(event_type, payload)

    asyncio.run(
        _run(
            [
                ("work_order_update", {"status": "DONE", "order_id": "wo_123"}),
                (
                    "order_update",
                    {
                        "status": " blocked ",
                        "order_id": "wo_124",
                        "order": {"status_reason": f"quota {_SK}"},
                    },
                ),
                ("work_order_update", {"status": "needs_human", "order_id": "wo_125"}),
                ("work_order_update", {"status": "RUNNING", "order_id": "wo_126"}),
                ("work_order_update", {"order_id": "wo_127"}),
                ("bot_paused", {"status": "DONE", "order_id": "wo_128"}),
                ("work_order_update", {"status": "DONE", "order_id": "../evil"}),
            ]
        )
    )

    frames = [f[0] for f in dev.frames]
    assert [(f["kind"], f["severity"], f["title"]) for f in frames] == [
        ("order_done", "info", "Zlecenie ukończone: wo_123"),
        ("order_blocked", "warning", "Zlecenie zablokowane: wo_124"),
        ("approval_required", "action", "Zlecenie wymaga zatwierdzenia: wo_125"),
        ("order_done", "info", "Zlecenie ukończone"),  # unsafe order_id is dropped
    ]
    assert [f["deep_link_hash"] for f in frames] == [
        "#tasks?order=wo_123",
        "#tasks?order=wo_124",
        "#tasks?order=wo_125",
        "#tasks",
    ]
    assert frames[-1]["order_id"] == ""
    assert frames[1]["summary"] == "quota [REDACTED]"
    assert _SK not in json.dumps(frames)


def test_broadcast_approval_request_emits_masked_watch_event(monkeypatch) -> None:
    (dev,) = _emit_setup(monkeypatch, [_FakeEdgeSession("dev1")])
    action = SimpleNamespace(
        to_dict=lambda: {"id": "act_1", "tool": "run_command", "reason": f"cmd with {_SK}"}
    )

    async def _run() -> None:
        server_cloud._broadcast_approval_request(action)

    asyncio.run(_run())
    frame = dev.frames[0][0]
    assert frame["type"] == "swarm_watch_event"
    assert frame["kind"] == "approval_required"
    assert frame["severity"] == "action"
    assert frame["title"] == "Wymagane zatwierdzenie: run_command"
    assert frame["summary"] == "cmd with [REDACTED]"
    assert frame["deep_link_hash"] == "#approvals?id=act_1"
    assert frame["order_id"] == "act_1"
    assert _SK not in json.dumps(frame)


@pytest.mark.parametrize("legacy_field", ["description", "reason"])
def test_broadcast_approval_request_legacy_summary_fallbacks(monkeypatch, legacy_field) -> None:
    (dev,) = _emit_setup(monkeypatch, [_FakeEdgeSession("dev1")])
    action = SimpleNamespace(
        to_dict=lambda: {
            "action_id": f"act_{legacy_field}",
            "tool_name": "run_command",
            legacy_field: f"legacy summary with {_SK}",
        }
    )

    async def _run() -> None:
        server_cloud._broadcast_approval_request(action)

    asyncio.run(_run())

    frame = dev.frames[0][0]
    assert frame["summary"] == "legacy summary with [REDACTED]"
    assert _SK not in json.dumps(frame)


def test_broadcast_approval_request_defensive_identity_and_empty_summary_fallbacks(
    monkeypatch,
) -> None:
    (dev,) = _emit_setup(monkeypatch, [_FakeEdgeSession("dev1")])

    cases = [
        ({"tool": "legacy_tool"}, "legacy_tool"),
        ({"name": "legacy_name"}, "legacy_name"),
        ({}, "akcja"),
    ]
    for payload, expected_tool in cases:
        action = SimpleNamespace(to_dict=lambda data=payload: data)

        async def _run(action=action) -> None:
            server_cloud._broadcast_approval_request(action)

        asyncio.run(_run())
        frame = dev.frames[-1][0]
        assert frame["title"] == f"Wymagane zatwierdzenie: {expected_tool}"
        assert frame["summary"] == ""
        assert frame["deep_link_hash"] == "#approvals"
        assert frame["order_id"] == ""


def test_broadcast_approval_request_ignores_non_dict_params(monkeypatch) -> None:
    (dev,) = _emit_setup(monkeypatch, [_FakeEdgeSession("dev1")])
    action = SimpleNamespace(
        to_dict=lambda: {
            "action_id": "act_bad_params",
            "tool_name": "run_command",
            "params": "not-a-dict",
        }
    )

    async def _run() -> None:
        server_cloud._broadcast_approval_request(action)

    asyncio.run(_run())
    frame = dev.frames[0][0]
    assert frame["title"] == "Wymagane zatwierdzenie: run_command"
    assert frame["summary"] == ""


def test_broadcast_approval_request_uses_real_contract_keys_and_bounded_summary(
    monkeypatch,
) -> None:
    (dev,) = _emit_setup(monkeypatch, [_FakeEdgeSession("dev1")])
    preview = f"first line with {_SK}\nsecond line " + "x" * 300
    action = SimpleNamespace(
        to_dict=lambda: {
            "action_id": "act_real",
            "tool_name": "apply_patch",
            "preview": preview,
            "params": {"command": "fallback must not win"},
        }
    )

    async def _run() -> None:
        server_cloud._broadcast_approval_request(action)

    asyncio.run(_run())

    frame = dev.frames[0][0]
    assert frame["title"] == "Wymagane zatwierdzenie: apply_patch"
    assert frame["summary"].startswith("first line with [REDACTED] second line")
    assert "\n" not in frame["summary"]
    assert len(frame["summary"]) <= 240
    assert frame["deep_link_hash"] == "#approvals?id=act_real"
    assert _SK not in json.dumps(frame)

    dev.frames.clear()
    command_action = SimpleNamespace(
        to_dict=lambda: {
            "action_id": "act_command",
            "tool_name": "run_command",
            "params": {"command": "pytest -q"},
        }
    )

    async def _run_command() -> None:
        server_cloud._broadcast_approval_request(command_action)

    asyncio.run(_run_command())
    command_frame = dev.frames[0][0]
    assert command_frame["title"] == "Wymagane zatwierdzenie: run_command"
    assert command_frame["summary"] == "pytest -q"

    dev.frames.clear()
    legacy_exec_action = SimpleNamespace(
        to_dict=lambda: {
            "action_id": "act_legacy_exec",
            "tool_name": "exec_command",
            "params": {"command": "npm test"},
        }
    )

    async def _run_legacy_exec() -> None:
        server_cloud._broadcast_approval_request(legacy_exec_action)

    asyncio.run(_run_legacy_exec())
    legacy_exec_frame = dev.frames[0][0]
    assert legacy_exec_frame["title"] == "Wymagane zatwierdzenie: exec_command"
    assert legacy_exec_frame["summary"] == "npm test"


def test_rest_policy_endpoints_auth_validation_and_persistence() -> None:
    policy_path = Path(_policy_path_env())
    with TestClient(server_cloud.app) as client:
        assert client.get("/api/swarm/watch/policy").status_code == 200
        assert client.get("/api/swarm/watch/policy").json() == {
            "ok": True,
            "policy": SwarmWatchPolicy().to_dict(),
        }

        resp = client.put("/api/swarm/watch/policy", json={"delivery_mode": "bogus"})
        assert resp.status_code == 200
        assert resp.json()["policy"]["delivery_mode"] == "silent_osd"

        assert (
            client.put("/api/swarm/watch/policy", json={"rate_limit_seconds": "abc"}).status_code
            == 422
        )
        assert client.put("/api/swarm/watch/policy", json={"dnd": "maybe"}).status_code == 422
        assert (
            client.put("/api/swarm/watch/policy", json={"allowed_kinds": "order_done"}).status_code
            == 422
        )

        resp = client.put(
            "/api/swarm/watch/policy",
            json={
                "enabled": True,
                "dnd": True,
                "delivery_mode": "spoken",
                "bystander_privacy": True,
                "quiet_hours_start": "22:00",
                "quiet_hours_end": "08:00",
                "rate_limit_seconds": 45,
                "allowed_kinds": ["order_done", "junk", "approval_required", "order_done"],
            },
        )
        assert resp.status_code == 200
        expected = {
            "enabled": True,
            "dnd": True,
            "delivery_mode": "spoken",
            "bystander_privacy": True,
            "quiet_hours_start": "22:00",
            "quiet_hours_end": "08:00",
            "rate_limit_seconds": 45,
            "allowed_kinds": ["order_done", "approval_required"],
        }
        assert resp.json() == {"ok": True, "policy": expected}
        assert client.get("/api/swarm/watch/policy").json()["policy"] == expected
        assert json.loads(policy_path.read_text(encoding="utf-8")) == expected


def test_rest_policy_requires_token_when_configured(monkeypatch) -> None:
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "swarm-watch-secret")
    with TestClient(server_cloud.app) as client:
        assert client.get("/api/swarm/watch/policy").status_code == 401
        assert (
            client.get(
                "/api/swarm/watch/policy", headers={"Authorization": "Bearer wrong"}
            ).status_code
            == 401
        )
        assert client.put("/api/swarm/watch/policy", json={"dnd": True}).status_code == 401
        assert get_swarm_watch_policy()["dnd"] is False

        headers = {"Authorization": "Bearer swarm-watch-secret"}
        assert client.get("/api/swarm/watch/policy", headers=headers).status_code == 200
        assert (
            client.put("/api/swarm/watch/policy", headers=headers, json={"dnd": True}).status_code
            == 200
        )
        assert (
            client.get("/api/swarm/watch/policy", headers=headers).json()["policy"]["dnd"] is True
        )


def test_rest_policy_put_pushes_policy_frame_to_live_edge(monkeypatch) -> None:
    (dev,) = _emit_setup(monkeypatch, [_FakeEdgeSession("dev1")])
    with TestClient(server_cloud.app) as client:
        resp = client.put(
            "/api/swarm/watch/policy", json={"dnd": True, "delivery_mode": "chime_osd"}
        )
    assert resp.status_code == 200
    frames = [f[0] for f in dev.frames]
    assert len(frames) == 1
    assert frames[0]["type"] == "swarm_watch_policy"
    assert frames[0]["policy"]["dnd"] is True
    assert frames[0]["policy"]["delivery_mode"] == "chime_osd"


def test_edge_ws_relays_watch_policy_get_and_set(_watch_env: Dict[str, Any]) -> None:
    store: DeviceTokenStore = _watch_env["store"]
    raw_token, _ = store.issue_token(
        "edge-watch", "ws1", scopes=["task_pull:ws1", "result_push:ws1"]
    )
    with TestClient(server_cloud.app) as client:
        with client.websocket_connect(
            "/api/edge/ws", headers={"Authorization": f"Bearer {raw_token}"}
        ) as ws:
            ws.send_json(
                {
                    "type": "hello",
                    "device_id": "edge-watch",
                    "workspace_id": "ws1",
                    "capabilities": {"allow_exec": False, "max_output_bytes": 8192},
                    "protocol_version": "1.0",
                    "client_version": "2.1.0",
                }
            )

            def _roundtrip(frame: Dict[str, Any]) -> Dict[str, Any]:
                ws.send_json(frame)
                for _ in range(10):
                    received = ws.receive_json()
                    if received.get("type") == "swarm_watch_policy_res":
                        return received
                raise AssertionError("no swarm_watch_policy_res frame")

            got = _roundtrip(
                {"type": "swarm_watch_policy_req", "request_id": "swp_1", "action": "get"}
            )
            assert got["request_id"] == "swp_1"
            assert got["ok"] is True
            assert got["policy"] == SwarmWatchPolicy().to_dict()

            set_frame = _roundtrip(
                {
                    "type": "swarm_watch_policy_req",
                    "request_id": "swp_2",
                    "action": "set",
                    "policy": {"dnd": True, "rate_limit_seconds": 90},
                }
            )
            assert set_frame["request_id"] == "swp_2"
            assert set_frame["policy"]["dnd"] is True
            assert set_frame["policy"]["rate_limit_seconds"] == 90
            assert get_swarm_watch_policy()["dnd"] is True

            default_get = _roundtrip({"type": "swarm_watch_policy_req", "request_id": "swp_3"})
            assert default_get["policy"]["rate_limit_seconds"] == 90


# ---------------------------------------------------------------- Edge daemon


def _daemon() -> EdgeHostDaemon:
    daemon = EdgeHostDaemon.__new__(EdgeHostDaemon)
    daemon._watch_subscribers = set()
    daemon._watch_queue_max = _SWARM_WATCH_QUEUE_MAX
    daemon._watch_policy_cache = None
    daemon._pending_watch_policy_reqs = {}
    daemon._pending_assistant_chats = {}
    daemon._draining = False
    return daemon


def _drain(q: "asyncio.Queue[Dict[str, Any]]") -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    while not q.empty():
        items.append(q.get_nowait())
    return items


def test_daemon_watch_event_fans_out_to_all_subscribers() -> None:
    async def _run() -> None:
        daemon = _daemon()
        frame = {"type": "swarm_watch_event", "kind": "order_done", "title": "t", "x": {"a": 1}}
        assert daemon._publish_swarm_watch_frame(frame) == 0

        q1: "asyncio.Queue[Dict[str, Any]]" = asyncio.Queue()
        q2: "asyncio.Queue[Dict[str, Any]]" = asyncio.Queue()
        daemon._watch_subscribers.update({q1, q2})
        daemon._on_assistant_frame(object(), dict(frame))
        assert daemon._pending_assistant_chats == {}
        assert _drain(q1) == [frame]
        assert _drain(q2) == [frame]

        # each subscriber gets its own top-level frame copy
        daemon._on_assistant_frame(object(), dict(frame))
        got1, got2 = q1.get_nowait(), q2.get_nowait()
        assert got1 is not got2
        got1["title"] = "mutated"
        assert got2["title"] == "t" and frame["title"] == "t"

    asyncio.run(_run())


def test_daemon_publish_drop_oldest_on_backpressure_and_skips_broken_queue() -> None:
    class _BrokenQueue:
        def full(self) -> bool:
            return False

        def put_nowait(self, _item: Any) -> None:
            raise RuntimeError("subscriber gone")

    async def _run() -> None:
        daemon = _daemon()
        q: "asyncio.Queue[Dict[str, Any]]" = asyncio.Queue(maxsize=3)
        daemon._watch_subscribers = {q, _BrokenQueue()}  # type: ignore[arg-type]
        for i in range(3):
            q.put_nowait({"type": "swarm_watch_event", "event_id": f"sw_{i}"})
        assert q.full()

        for i in range(3, 5):
            # the blocked consumer cannot be counted twice, only the healthy queue is
            assert (
                daemon._publish_swarm_watch_frame(
                    {"type": "swarm_watch_event", "event_id": f"sw_{i}"}
                )
                == 1
            )
        assert q.qsize() == 3
        assert [item["event_id"] for item in _drain(q)] == ["sw_2", "sw_3", "sw_4"]

    asyncio.run(_run())


def test_daemon_watch_policy_frame_updates_cache_and_fans_out() -> None:
    async def _run() -> None:
        daemon = _daemon()
        q: "asyncio.Queue[Dict[str, Any]]" = asyncio.Queue()
        daemon._watch_subscribers.add(q)
        daemon._on_assistant_frame(
            object(), {"type": "swarm_watch_policy", "policy": {"dnd": True}}
        )
        assert daemon._watch_policy_cache == {"dnd": True}
        assert _drain(q) == [{"type": "swarm_watch_policy", "policy": {"dnd": True}}]

        daemon._on_assistant_frame(object(), {"type": "swarm_watch_policy", "policy": "junk"})
        assert daemon._watch_policy_cache == {"dnd": True}
        assert _drain(q) == [{"type": "swarm_watch_policy", "policy": "junk"}]

    asyncio.run(_run())


def test_daemon_policy_res_settles_pending_future_only() -> None:
    async def _run() -> None:
        daemon = _daemon()
        loop = asyncio.get_running_loop()
        fut: "asyncio.Future[Dict[str, Any]]" = loop.create_future()
        daemon._pending_watch_policy_reqs["swp_1"] = fut
        daemon._on_assistant_frame(
            object(),
            {"type": "swarm_watch_policy_res", "request_id": "swp_unknown", "policy": {"dnd": 1}},
        )
        assert daemon._pending_watch_policy_reqs == {"swp_1": fut}
        assert not fut.done()
        # a dict policy is cached even when it answers an unknown request
        assert daemon._watch_policy_cache == {"dnd": 1}

        res = {
            "type": "swarm_watch_policy_res",
            "request_id": "swp_1",
            "ok": True,
            "policy": {"dnd": True},
        }
        daemon._on_assistant_frame(object(), dict(res))
        assert await fut == res
        assert daemon._watch_policy_cache == {"dnd": True}

        done_fut: "asyncio.Future[Dict[str, Any]]" = loop.create_future()
        done_fut.set_result({"already": True})
        daemon._pending_watch_policy_reqs["swp_done"] = done_fut
        daemon._on_assistant_frame(
            object(), {"type": "swarm_watch_policy_res", "request_id": "swp_done"}
        )
        assert await done_fut == {"already": True}

    asyncio.run(_run())


class _FakeWriter:
    """Loopback stream writer stub; ``drain`` stalls after ``block_after`` calls."""

    def __init__(self, block_after: int = 0) -> None:
        self.chunks: List[bytes] = []
        self.gate: "asyncio.Event" = asyncio.Event()
        self.block_after = block_after
        self.drains = 0
        self.released = False

    def release(self) -> None:
        self.released = True
        self.gate.set()

    def write(self, data: bytes) -> None:
        self.chunks.append(data)

    async def drain(self) -> None:
        self.drains += 1
        if self.block_after and self.drains > self.block_after and not self.released:
            self.gate.clear()
            await self.gate.wait()


async def _settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


async def _stop(task: "asyncio.Task[Any]") -> None:
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def test_daemon_sse_handler_streams_events_and_drops_oldest_when_consumer_lags() -> None:
    async def _run() -> None:
        daemon = _daemon()
        daemon._watch_queue_max = 3
        writer = _FakeWriter(block_after=1)  # headers flush passes, event flushes stall
        task = asyncio.create_task(daemon._handle_loopback_assistant_events(writer))
        await _settle()
        (q,) = daemon._watch_subscribers
        assert q.maxsize == 3
        assert b"HTTP/1.1 200 OK" in writer.chunks[0]
        assert b"text/event-stream" in writer.chunks[0]

        def _frame(chunk: bytes) -> Dict[str, Any]:
            return json.loads(chunk.split(b"data: ", 1)[1].split(b"\n", 1)[0])

        daemon._on_assistant_frame(object(), {"type": "swarm_watch_event", "event_id": "sw_0"})
        await _settle()
        assert [_frame(c)["event_id"] for c in writer.chunks[1:]] == ["sw_0"]  # parked in drain

        for i in range(1, 5):
            daemon._on_assistant_frame(
                object(), {"type": "swarm_watch_event", "event_id": f"sw_{i}"}
            )
        assert q.qsize() == 3  # bounded by _watch_queue_max; contents verified via stream below
        assert len(writer.chunks) == 2

        writer.release()
        await _settle()
        assert len(writer.chunks) == 5  # buffered frames flushed, consumer idle again
        daemon._on_assistant_frame(
            object(), {"type": "swarm_watch_policy", "policy": {"dnd": True}}
        )
        await _settle()
        chunks = writer.chunks[1:]
        assert [(_frame(c)["type"], _frame(c)["event_id"]) for c in chunks[:-1]] == [
            ("swarm_watch_event", "sw_0"),
            ("swarm_watch_event", "sw_2"),
            ("swarm_watch_event", "sw_3"),
            ("swarm_watch_event", "sw_4"),
        ]
        assert all(c.startswith(b"event: swarm_watch_event\ndata: ") for c in chunks[:-1])
        policy_chunk = chunks[-1]
        assert policy_chunk.startswith(b"event: swarm_watch_policy\ndata: ")
        assert _frame(policy_chunk)["policy"] == {"dnd": True}

        task.cancel()
        await task  # cancellation is swallowed by the handler's teardown
        assert daemon._watch_subscribers == set()

    asyncio.run(_run())


def test_daemon_sse_handler_emits_cached_policy_and_exits_on_disconnect() -> None:
    async def _run() -> None:
        daemon = _daemon()
        daemon._watch_policy_cache = {"dnd": True}
        writer = _FakeWriter()
        task = asyncio.create_task(daemon._handle_loopback_assistant_events(writer))
        await _settle()
        body = b"".join(writer.chunks)
        assert b"event: swarm_watch_policy\ndata:" in body
        assert json.loads(body.split(b"data: ", 1)[1].split(b"\n", 1)[0].decode("utf-8")) == {
            "type": "swarm_watch_policy",
            "policy": {"dnd": True},
        }
        await _stop(task)
        assert daemon._watch_subscribers == set()

        # a dead client (write error) unsubscribes instead of leaking the queue
        class _DeadWriter(_FakeWriter):
            def write(self, data: bytes) -> None:
                raise ConnectionError("client gone")

        task = asyncio.create_task(daemon._handle_loopback_assistant_events(_DeadWriter()))
        await asyncio.sleep(0.05)
        assert task.done()
        assert daemon._watch_subscribers == set()

    asyncio.run(_run())


# -------------------------------------------------------------------- Win32 tray


def test_tray_menu_lists_watch_toggles_unchecked_by_default() -> None:
    tray = Win32TrayController()
    menu = {item.item_id: item for item in tray.build_menu()}
    assert menu[MENU_ID_SWARM_WATCH_DND].checked is False
    assert menu[MENU_ID_SWARM_WATCH_PRIVACY].checked is False
    assert menu[MENU_ID_SWARM_WATCH_DND].enabled is True
    assert menu[MENU_ID_SWARM_WATCH_PRIVACY].enabled is True
    assert "Do Not Disturb" in menu[MENU_ID_SWARM_WATCH_DND].label
    assert "Bystander Privacy" in menu[MENU_ID_SWARM_WATCH_PRIVACY].label
    assert tray.dnd is False and tray.bystander_privacy is False


def test_tray_watch_toggles_flip_state_and_notify() -> None:
    dnd_calls: List[bool] = []
    privacy_calls: List[bool] = []
    tray = Win32TrayController(
        on_dnd_toggle=dnd_calls.append, on_privacy_toggle=privacy_calls.append
    )
    assert tray.handle_menu_command(MENU_ID_SWARM_WATCH_DND) is True
    assert dnd_calls == [True]
    assert tray.dnd is True
    assert tray.bystander_privacy is False
    assert tray.handle_menu_command(MENU_ID_SWARM_WATCH_PRIVACY) is True
    assert privacy_calls == [True]
    assert tray.bystander_privacy is True

    assert tray.handle_menu_command(MENU_ID_SWARM_WATCH_DND) is True
    assert dnd_calls == [True, False]
    assert tray.dnd is False

    menu = {item.item_id: item for item in tray.build_menu()}
    assert menu[MENU_ID_SWARM_WATCH_DND].checked is False
    assert menu[MENU_ID_SWARM_WATCH_PRIVACY].checked is True

    tray.set_dnd(True)
    tray.set_bystander_privacy(False)
    assert (tray.dnd, tray.bystander_privacy) == (True, False)
    assert tray.handle_menu_command(999999) is False


def test_tray_watch_toggles_without_callbacks() -> None:
    tray = Win32TrayController()
    assert tray.handle_menu_command(MENU_ID_SWARM_WATCH_DND) is True
    assert tray.handle_menu_command(MENU_ID_SWARM_WATCH_PRIVACY) is True
    assert (tray.dnd, tray.bystander_privacy) == (True, True)


# ------------------------------------------------------------------------ OSD


def _link_card(deep_link_hash: str) -> OSDContractCard:
    return OSDContractCard(
        state=VoiceEventName.DISPATCHED,
        title="Zlecenie ukończone",
        body="",
        order_id="wo_123",
        metadata={"swarm_watch": True, "deep_link_hash": deep_link_hash},
    )


def test_osd_trigger_open_link_invokes_callback_with_hash() -> None:
    opened: List[str] = []
    osd = TransientOSD()
    assert osd.trigger_open_link(_link_card("#tasks?order=wo_123")) is False
    assert opened == []

    osd.set_on_open_link(opened.append)
    assert osd.trigger_open_link(_link_card("#tasks?order=wo_123")) is True
    assert opened == ["#tasks?order=wo_123"]
    # no card and no active card
    assert osd.trigger_open_link(None) is False

    osd.machine.card = _link_card("#approvals?id=act_1")
    assert osd.trigger_open_link() is True
    assert opened[-1] == "#approvals?id=act_1"

    osd.machine.card = _link_card("")
    assert osd.trigger_open_link() is False
    osd.machine.card = _link_card("   ")
    assert osd.trigger_open_link() is False
    assert len(opened) == 2

    osd.set_on_open_link(None)
    osd.machine.card = _link_card("#truth")
    assert osd.trigger_open_link() is False
    assert len(opened) == 2


# ----------------------------------------------------------------- BotexEarsApp


class _RecordingOSD:
    def __init__(self) -> None:
        self.cards: List[OSDContractCard] = []
        self.on_open_link = None

    def post_card(self, card: OSDContractCard) -> None:
        self.cards.append(card)

    def set_on_open_link(self, cb: Any) -> None:
        self.on_open_link = cb


class _RecordingTTS:
    def __init__(self) -> None:
        self.spoken: List[str] = []
        self.cancelled = 0

    def speak(self, text: str) -> None:
        self.spoken.append(text)

    def cancel(self) -> None:
        self.cancelled += 1


def _ears_app(
    tmp_path: Path,
    policy: Optional[Dict[str, Any]] = None,
    *,
    tts: Any = None,
    pwa_base_url: str = "",
    open_url_fn: Any = None,
    own_tray: bool = False,
) -> Tuple[BotexEarsApp, _RecordingOSD, List[str]]:
    osd = _RecordingOSD()
    chimes: List[str] = []
    app = BotexEarsApp(
        swarm_home=tmp_path,
        router=VoiceIntentRouter(swarm_home=tmp_path),
        osd=osd,
        tts=tts,
        trigger=SimpleNamespace(),
        recorder=SimpleNamespace(is_recording=False),
        stt=SimpleNamespace(),
        tray=None if own_tray else Win32TrayController(),
        earcons=SimpleNamespace(play=chimes.append),
        swarm_watch_policy=policy,
        pwa_base_url=pwa_base_url,
        open_url_fn=open_url_fn,
    )
    return app, osd, chimes


def _watch_frame(kind: str = "order_done", **overrides: Any) -> Dict[str, Any]:
    frame: Dict[str, Any] = _event(kind).to_dict()
    frame.update(overrides)
    return frame


@pytest.mark.parametrize(
    "kind, state",
    [
        ("order_done", VoiceEventName.DISPATCHED),
        ("order_blocked", VoiceEventName.ERROR),
        ("approval_required", VoiceEventName.CONTRACT),
    ],
)
def test_ears_app_silent_event_posts_osd_card(
    tmp_path: Path, kind: str, state: VoiceEventName
) -> None:
    app, osd, chimes = _ears_app(tmp_path)
    tts = _RecordingTTS()
    app.tts = tts
    decision = app.handle_swarm_watch_frame(_watch_frame(kind), now_ts=10.0, now_minutes=600)

    assert decision is not None and decision.deliver is True
    assert len(osd.cards) == 1
    card = osd.cards[0]
    assert card.state is state
    assert card.title == f"{kind} title"
    assert card.body == "summary"
    assert card.order_id == "wo_123"
    assert card.metadata == {
        "swarm_watch": True,
        "kind": kind,
        "deep_link_hash": "#tasks?order=wo_123",
        "bundled_count": 1,
    }
    assert chimes == []
    assert tts.spoken == []


def test_ears_app_chime_mode_plays_earcon_without_tts(tmp_path: Path) -> None:
    tts = _RecordingTTS()
    app, osd, chimes = _ears_app(tmp_path, {"delivery_mode": "chime_osd"}, tts=tts)
    assert app.handle_swarm_watch_frame(_watch_frame("order_done"), now_ts=1.0).deliver is True
    assert app.handle_swarm_watch_frame(_watch_frame("order_blocked"), now_ts=2.0).deliver is True
    assert chimes == ["done", "error"]
    assert tts.spoken == []
    assert len(osd.cards) == 2


def test_ears_app_spoken_mode_speaks_title(tmp_path: Path) -> None:
    tts = _RecordingTTS()
    app, osd, chimes = _ears_app(tmp_path, {"delivery_mode": "spoken"}, tts=tts)
    app.handle_swarm_watch_frame(_watch_frame("order_done"), now_ts=1.0)
    assert tts.spoken == ["order_done title"]
    assert chimes == ["done"]
    assert len(osd.cards) == 1


def test_ears_app_spoken_mode_bystander_privacy_redacts_tts(tmp_path: Path) -> None:
    tts = _RecordingTTS()
    app, _, _ = _ears_app(tmp_path, {"delivery_mode": "spoken", "bystander_privacy": True}, tts=tts)
    frame = _watch_frame("order_blocked", title="wo_999 secret summary", summary="s")
    app.handle_swarm_watch_frame(frame, now_ts=1.0)
    assert tts.spoken == [BYSTANDER_GENERIC_PL]
    for leak in ("wo_999", "secret"):
        assert leak not in tts.spoken[0]


def test_ears_app_muted_mode_suppresses_audio_only(tmp_path: Path) -> None:
    tts = _RecordingTTS()
    app, osd, chimes = _ears_app(tmp_path, {"delivery_mode": "spoken"}, tts=tts)
    app.set_mode(ActivationMode.MUTED)
    assert app.handle_swarm_watch_frame(_watch_frame(), now_ts=1.0).deliver is True
    assert tts.spoken == []
    assert chimes == []
    assert len(osd.cards) == 1


def test_ears_app_suppressed_event_posts_nothing(tmp_path: Path) -> None:
    tts = _RecordingTTS()
    app, osd, chimes = _ears_app(tmp_path, {"dnd": True}, tts=tts)
    decision = app.handle_swarm_watch_frame(_watch_frame(), now_ts=1.0)
    assert decision is not None and decision.deliver is False
    assert decision.reason == "dnd"
    assert (osd.cards, chimes, tts.spoken) == ([], [], [])


@pytest.mark.parametrize(
    "frame",
    ["text", None, {"type": "other"}, {"type": "swarm_watch_event", "kind": "junk"}],
)
def test_ears_app_ignores_unknown_or_invalid_frames(tmp_path: Path, frame: Any) -> None:
    app, osd, _ = _ears_app(tmp_path)
    assert app.handle_swarm_watch_frame(frame) is None
    assert osd.cards == []


def test_ears_app_policy_frame_updates_filter_and_tray(tmp_path: Path) -> None:
    app, osd, _ = _ears_app(tmp_path)
    assert (
        app.handle_swarm_watch_frame(
            {
                "type": "swarm_watch_policy",
                "policy": {
                    "dnd": True,
                    "bystander_privacy": True,
                    "delivery_mode": "spoken",
                    "rate_limit_seconds": 120,
                    "allowed_kinds": ["order_blocked"],
                },
            }
        )
        is None
    )
    assert app.swarm_watch.policy.delivery_mode == "spoken"
    assert app.swarm_watch.policy.rate_limit_seconds == 120
    assert app.tray.dnd is True
    assert app.tray.bystander_privacy is True
    menu = {item.item_id: item.checked for item in app.tray.build_menu()}
    assert menu[MENU_ID_SWARM_WATCH_DND] is True
    assert menu[MENU_ID_SWARM_WATCH_PRIVACY] is True
    # allowlist is evaluated before DND
    assert app.handle_swarm_watch_frame(_watch_frame(), now_ts=1.0).reason == "kind_filtered"
    assert app.handle_swarm_watch_frame(_watch_frame("order_blocked"), now_ts=1.0).reason == "dnd"

    app.handle_swarm_watch_frame({"type": "swarm_watch_policy", "policy": {"dnd": False}})
    assert app.tray.dnd is False
    assert app.swarm_watch.policy.delivery_mode == "silent_osd"
    decision = app.handle_swarm_watch_frame(_watch_frame("order_blocked"), now_ts=2.0)
    assert decision is not None and decision.deliver is True

    before = app.swarm_watch.policy
    app.handle_swarm_watch_frame({"type": "swarm_watch_policy", "policy": "junk"})
    app.handle_swarm_watch_frame({"type": "swarm_watch_policy"})
    assert app.swarm_watch.policy == before
    assert osd.cards[-1].state is VoiceEventName.ERROR


def test_ears_app_policy_from_dict_injection(tmp_path: Path) -> None:
    app, _, _ = _ears_app(
        tmp_path,
        {"delivery_mode": "spoken", "quiet_hours_start": "09:00", "quiet_hours_end": "17:00"},
    )
    assert app.swarm_watch.policy.delivery_mode == "spoken"
    assert app.handle_swarm_watch_frame(_watch_frame(), now_ts=1.0, now_minutes=600).reason == (
        "quiet_hours"
    )


def test_ears_app_tray_toggles_update_policy_and_menu(tmp_path: Path) -> None:
    app, _, _ = _ears_app(tmp_path, own_tray=True)
    assert isinstance(app.tray, Win32TrayController)

    assert app.tray.handle_menu_command(MENU_ID_SWARM_WATCH_DND) is True
    assert app.swarm_watch.policy.dnd is True
    assert app.tray.dnd is True
    assert app.handle_swarm_watch_frame(_watch_frame(), now_ts=1.0).reason == "dnd"

    assert app.tray.handle_menu_command(MENU_ID_SWARM_WATCH_PRIVACY) is True
    assert app.swarm_watch.policy.bystander_privacy is True
    assert app.tray.bystander_privacy is True

    assert app.tray.handle_menu_command(MENU_ID_SWARM_WATCH_DND) is True
    assert app.swarm_watch.policy.dnd is False
    assert app.handle_swarm_watch_frame(_watch_frame(), now_ts=2.0).deliver is True


def test_ears_app_wires_osd_open_link_to_watch_link_opener(tmp_path: Path) -> None:
    opened: List[str] = []
    app, osd, _ = _ears_app(tmp_path, pwa_base_url=_PWA + "/app/", open_url_fn=opened.append)
    assert callable(osd.on_open_link)
    assert osd.on_open_link("#tasks?order=wo_123") is True
    assert opened == [f"{_PWA}/app/#tasks?order=wo_123"]


@pytest.mark.parametrize(
    "base_url, deep_link, opened_urls, expected_result",
    [
        (_PWA, "#tasks?order=wo_123", [f"{_PWA}/#tasks?order=wo_123"], True),
        (_PWA + "/app/", "#approvals?id=act_1", [f"{_PWA}/app/#approvals?id=act_1"], True),
        (_PWA, "javascript:alert(1)", [_PWA], True),
        ("javascript:alert(1)//#tasks", "#tasks", [], False),
        ("file:///etc/passwd", "#tasks", [], False),
        ("//evil.com/pwa", "#tasks", [], False),
        ("", "#tasks", [], False),
    ],
)
def test_ears_app_open_swarm_watch_link_rejects_unsafe_base_urls(
    tmp_path: Path,
    base_url: str,
    deep_link: str,
    opened_urls: List[str],
    expected_result: bool,
) -> None:
    opened: List[str] = []
    app, _, _ = _ears_app(tmp_path, pwa_base_url=base_url, open_url_fn=opened.append)
    assert app.open_swarm_watch_link(deep_link) is expected_result
    assert opened == opened_urls
