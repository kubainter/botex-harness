# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)

from datetime import date, datetime
from pathlib import Path
from unittest.mock import MagicMock

from botex.voice.app import BotexEarsApp
from botex.voice.intent_router import VoiceIntentRouter, parse_voice_intent
from botex.voice.morning_digest import (
    compile_morning_digest,
    should_fire_scheduled_digest,
)
from botex.voice.swarm_watch import SwarmWatchPolicy
from botex.voice.types import IntentKind, VoiceEventName


def test_deterministic_output_and_tts_scrubbing(tmp_path: Path):
    sentinel = tmp_path / "ops-sentinel.md"
    sentinel.write_text(
        "---\nslug: ops-sentinel\n---\n\n"
        "Ops Sentinel (DEGRADED @ 2026-12-21 17:49 UTC). HEAD=aab9fc6; providers_ok=8; recent_12h_errors=3.\n",
        encoding="utf-8",
    )
    recall = (
        "---\ntags: [recall-brief]\n---\n"
        "# Ważne **decyzje** z [PR 234](https://github.com/example/pr/234)\n"
        "- Sprawdź `botex/voice/app.py` oraz https://example.com/status\n"
        "- Pamiętaj o kolejce HITL\n"
        "- Czwarty nagłówek nie powinien się pojawić\n"
    )
    digest = compile_morning_digest(
        sentinel_brief_path=sentinel,
        recall_brief_text=recall,
        pending_hitl_count=2,
        locale="pl-PL",
    )
    assert digest.sentinel_status == "DEGRADED"
    assert digest.pending_hitl_count == 2
    assert "### Ops Sentinel (DEGRADED)" in digest.markdown_body
    assert "### Najważniejsze z recall-brief" in digest.markdown_body
    assert "### Kolejka HITL" in digest.markdown_body
    assert "Oczekujące propozycje do zatwierdzenia: 2." in digest.markdown_body
    assert "Czwarty nagłówek" not in digest.markdown_body
    assert len(digest.markdown_body) >= 120

    # Piper TTS spoken summary must contain no markdown symbols or URLs.
    for forbidden in ("*", "#", "`", "http://", "https://"):
        assert forbidden not in digest.spoken_summary
    assert "DEGRADED" in digest.spoken_summary
    assert "2" in digest.spoken_summary


def test_missing_offline_artifacts_fallback(tmp_path: Path):
    digest = compile_morning_digest(
        sentinel_brief_path=tmp_path / "nonexistent.md",
        recall_brief_text="",
        pending_hitl_count=0,
        locale="pl-PL",
    )
    assert digest.sentinel_status == "MISSING"
    assert "Brak lokalnego briefu ops-sentinel" in digest.markdown_body
    assert digest.spoken_summary
    assert digest.markdown_body


def test_scheduled_digest_once_per_day_and_dnd_quiet_hours_gate():
    policy = SwarmWatchPolicy(quiet_hours_start="22:00", quiet_hours_end="07:00", dnd=False)
    today = date(2026, 12, 21)

    # Before target time
    assert (
        should_fire_scheduled_digest(
            now_local=datetime(2026, 12, 21, 8, 29),
            target_hhmm="08:30",
            last_fired_date=None,
            watch_policy=policy,
        )
        is False
    )
    # At/after target time, not yet fired today, outside quiet hours
    assert (
        should_fire_scheduled_digest(
            now_local=datetime(2026, 12, 21, 8, 30),
            target_hhmm="08:30",
            last_fired_date=None,
            watch_policy=policy,
        )
        is True
    )
    # Already fired today
    assert (
        should_fire_scheduled_digest(
            now_local=datetime(2026, 12, 21, 9, 0),
            target_hhmm="08:30",
            last_fired_date=today,
            watch_policy=policy,
        )
        is False
    )
    # DND blocks firing
    assert (
        should_fire_scheduled_digest(
            now_local=datetime(2026, 12, 21, 8, 45),
            target_hhmm="08:30",
            last_fired_date=None,
            watch_policy=SwarmWatchPolicy(dnd=True),
        )
        is False
    )
    # Quiet hours block firing
    assert (
        should_fire_scheduled_digest(
            now_local=datetime(2026, 12, 21, 6, 45),
            target_hhmm="06:30",
            last_fired_date=None,
            watch_policy=policy,
        )
        is False
    )


def test_router_dispatch_posts_sticky_dismissible_osd_card(tmp_path: Path):
    for phrase in (
        "poranny briefing",
        "poranne podsumowanie",
        "morning digest",
        "morning briefing",
    ):
        intent = parse_voice_intent(phrase)
        assert intent.kind == IntentKind.LOCAL_ACTION
        assert intent.local_action == "morning_digest"

    brief_dir = tmp_path / "bot_briefs"
    brief_dir.mkdir(parents=True)
    (brief_dir / "ops-sentinel.md").write_text(
        "Ops Sentinel (OK @ 2026-12-21 08:00 UTC). providers_ok=8.\n",
        encoding="utf-8",
    )

    osd = MagicMock()
    tts = MagicMock()
    controller = BotexEarsApp(
        swarm_home=tmp_path,
        osd=osd,
        tts=tts,
        stt=MagicMock(),
        recorder=MagicMock(),
        trigger=MagicMock(),
        tray=MagicMock(),
        router=VoiceIntentRouter(swarm_home=tmp_path),
        earcons=MagicMock(),
    )
    intent, outcome = controller.router.process("poranny briefing")
    assert outcome.status == "answered"
    assert outcome.detail == "morning_digest"
    controller._present_outcome(intent, outcome)

    osd.post_card.assert_called_once()
    card = osd.post_card.call_args.args[0]
    assert card.state == VoiceEventName.DISPATCHED
    assert card.sticky is True
    assert card.dismissible is True
    assert "OK" in card.body
    tts.speak.assert_called_once()
