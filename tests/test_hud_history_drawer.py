# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Contract tests for Dual-Mode WebView2 HUD History Drawer & focus safety (Plan 129)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from botex.voice.hud_assets import build_hud_html
from botex.voice.osd_tk import WS_EX_NOACTIVATE
from botex.voice.osd_webview import (
    WS_EX_TRANSPARENT,
    TurnHistoryRing,
    WebViewOSD,
    apply_interactive_focus_exstyle,
    compute_hud_geometry,
)
from botex.voice.triggers import parse_drawer_hotkey
from botex.voice.intent_router import DispatchOutcome, Intent, IntentKind


class _FakeUser32:
    def __init__(self, initial: int = WS_EX_NOACTIVATE | WS_EX_TRANSPARENT) -> None:
        self.exstyle = initial
        self.foreground_calls = 0
        self.pos_calls = 0

    def GetWindowLongW(self, hwnd: int, idx: int) -> int:
        return self.exstyle

    def SetWindowLongW(self, hwnd: int, idx: int, val: int) -> int:
        self.exstyle = int(val)
        return self.exstyle

    def SetWindowPos(self, *args) -> bool:
        self.pos_calls += 1
        return True

    def SetForegroundWindow(self, hwnd: int) -> bool:
        self.foreground_calls += 1
        return True


def test_focus_mode_contract_clears_and_restores_noactivate() -> None:
    user32 = _FakeUser32()
    assert user32.exstyle & WS_EX_NOACTIVATE

    updated_on = apply_interactive_focus_exstyle(42, interactive=True, user32=user32)
    assert not (updated_on & WS_EX_NOACTIVATE)
    assert not (updated_on & WS_EX_TRANSPARENT)
    assert user32.foreground_calls == 1
    assert user32.pos_calls == 1

    updated_off = apply_interactive_focus_exstyle(42, interactive=False, user32=user32)
    assert updated_off & WS_EX_NOACTIVATE
    assert user32.foreground_calls == 1


def test_history_ring_caps_at_20_newest_turns() -> None:
    ring = TurnHistoryRing(maxlen=20)
    for i in range(25):
        ring.append("user" if i % 2 == 0 else "assistant", f"turn-{i}", tier="local")
    snap = ring.snapshot()
    assert len(snap) == 20
    assert snap[0]["text"] == "turn-5"
    assert snap[-1]["text"] == "turn-24"


def test_hud_html_escapes_before_markdown_formatting() -> None:
    html_doc = build_hud_html()
    assert "innerHTML" not in html_doc
    assert "function renderSafeMarkdown" in html_doc
    assert "document.createElement" in html_doc
    assert "document.createTextNode" in html_doc
    assert "textContent" in html_doc
    assert "request_input_focus" in html_doc
    assert "btnHistory" in html_doc
    assert "btnOpenPwa" in html_doc


def test_drawer_geometry_and_hotkey_parser() -> None:
    geo = compute_hud_geometry("drawer", surface_height=700, screen_w=1920)
    assert geo["h"] == 520
    assert geo["w"] == 432
    assert parse_drawer_hotkey("none") is None
    binding = parse_drawer_hotkey("Ctrl+Shift+Space")
    assert binding is not None
    assert binding.vk_code == 0x20


def test_silent_text_followup_skips_stt_and_records_history() -> None:
    from botex.voice.app import BotexEarsApp

    fake_stt = MagicMock()
    fake_router = MagicMock()
    fake_router.process.return_value = (
        Intent(
            kind=IntentKind.STATUS_QUERY,
            raw_transcript_masked="jaki status?",
            status_answer="All green",
        ),
        DispatchOutcome(status="answered", detail="All green"),
    )
    fake_osd = WebViewOSD()
    app = SimpleNamespace(
        stt=fake_stt,
        router=fake_router,
        osd=fake_osd,
        _foreground_title_fn=lambda: "VS Code",
        _workspace_id="ws_1",
        _workspace_is_git=True,
        last_intent=None,
        last_outcome=None,
        _speak_reply=MagicMock(),
    )
    outcome = BotexEarsApp.submit_text_followup(app, "jaki status?")  # type: ignore[arg-type]
    assert outcome is not None and outcome.status == "answered"
    fake_stt.transcribe.assert_not_called()
    app._speak_reply.assert_not_called()
    snap = fake_osd.history_ring.snapshot()
    assert [t["role"] for t in snap] == ["user", "assistant"]
    assert snap[0]["text"] == "jaki status?"
    assert snap[1]["text"] == "All green"


def test_open_pwa_rejects_unsafe_scheme(monkeypatch) -> None:
    osd = WebViewOSD(pwa_base_url="javascript:alert(1)")
    assert osd.open_pwa() is False
