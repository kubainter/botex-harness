"""Hermetic tests for Plan 074 Worker B — WebView2 JARVIS HUD & Assets."""

from __future__ import annotations

import json
from typing import Any, List

from botex.voice.hud_assets import HUD_CSP, build_hud_html
from botex.voice.osd_tk import TransientOSD
from botex.voice.osd_webview import (
    WS_EX_LAYERED,
    WS_EX_TRANSPARENT,
    WebViewOSD,
    apply_click_through_exstyle,
    create_osd,
    normalize_osd_backend,
    probe_webview2_environment,
)
from botex.voice.types import OSDContractCard, VoiceEventName


class _FakeUser32:
    def __init__(self, initial: int = 0) -> None:
        self.style = initial

    def GetWindowLongW(self, _hwnd: int, _index: int) -> int:
        return self.style

    def SetWindowLongW(self, _hwnd: int, _index: int, value: int) -> int:
        self.style = value
        return value


class _FakeWindow:
    def __init__(self) -> None:
        self.shown = False
        self.destroyed = False
        self.js_calls: List[str] = []

    def show(self) -> None:
        self.shown = True

    def hide(self) -> None:
        self.shown = False

    def destroy(self) -> None:
        self.destroyed = True

    def evaluate_js(self, script: str) -> None:
        self.js_calls.append(script)


def test_hud_html_enforces_strict_csp_and_escapes_badge():
    html_doc = build_hud_html(tts_badge="<script>alert(1)</script>")
    assert f'content="{HUD_CSP}"' in html_doc
    assert "http://" not in html_doc
    assert "https://" not in html_doc
    assert "<script>alert(1)</script>" not in html_doc
    assert "window.botexHud" in html_doc
    assert "textContent" in html_doc
    assert "innerHTML" not in html_doc


def test_normalize_osd_backend_allowlist():
    assert normalize_osd_backend("auto") == "auto"
    assert normalize_osd_backend("WEBVIEW2") == "webview"
    assert normalize_osd_backend("tkinter") == "tk"
    assert normalize_osd_backend("evil;rm -rf") == "auto"
    assert normalize_osd_backend(None) == "auto"


def test_apply_click_through_exstyle_toggles_ws_ex_transparent():
    user32 = _FakeUser32(initial=0x08000000)  # WS_EX_NOACTIVATE
    enabled = apply_click_through_exstyle(42, click_through=True, user32=user32)
    assert enabled & WS_EX_LAYERED
    assert enabled & WS_EX_TRANSPARENT
    assert enabled & 0x08000000

    disabled = apply_click_through_exstyle(42, click_through=False, user32=user32)
    assert disabled & WS_EX_LAYERED
    assert not (disabled & WS_EX_TRANSPARENT)
    assert disabled & 0x08000000


def test_webview_osd_state_machine_and_level_rate_limiting():
    clock = [100.0]
    osd = WebViewOSD(auto_hide_ms=0, level_interval_s=0.05, monotonic=lambda: clock[0])
    win = _FakeWindow()
    osd._window = win

    osd.post_card(
        OSDContractCard(
            state=VoiceEventName.LISTENING,
            title="Słucham…",
            body="Mów teraz",
        )
    )
    osd.post_level(0.45)
    clock[0] += 0.01  # within rate limit -> dropped
    osd.post_level(0.85)
    clock[0] += 0.06  # past rate limit -> accepted
    osd.post_level(1.7)  # clamped to 1.0
    osd.post_level(float("nan"))  # reset to 0.0 (zero always passes)

    rendered_cards: List[OSDContractCard] = []
    rendered_levels: List[float] = []
    count = osd.drain_once(renderer=rendered_cards.append, level_renderer=rendered_levels.append)

    assert count == 4
    assert osd.current_state is VoiceEventName.LISTENING
    assert len(rendered_cards) == 1
    assert rendered_levels == [0.45, 1.0, 0.0]
    assert win.shown is True
    assert any("updateCard(" in call for call in win.js_calls)
    assert any("setLevel(1.0000)" in call for call in win.js_calls)


def test_webview_osd_hide_and_shutdown_clears_state():
    osd = WebViewOSD(auto_hide_ms=0)
    win = _FakeWindow()
    osd._window = win

    osd.post_card(OSDContractCard(state=VoiceEventName.LISTENING, title="Mic"))
    osd.post_hide()
    osd.post_shutdown()
    osd.drain_once()

    assert osd.current_state is VoiceEventName.HIDDEN
    assert win.shown is False


def test_create_osd_selects_webview_or_falls_back_to_tk():
    tk_osd = create_osd(backend="tk")
    assert isinstance(tk_osd, TransientOSD)

    fallback_osd = create_osd(
        backend="auto",
        probe_fn=lambda: {"available": False, "detail": "missing"},
    )
    assert isinstance(fallback_osd, TransientOSD)

    webview_osd = create_osd(
        backend="auto",
        probe_fn=lambda: {"available": True, "detail": "ready"},
    )
    assert isinstance(webview_osd, WebViewOSD)


def test_probe_webview2_environment_returns_expected_keys():
    probe = probe_webview2_environment()
    assert set(probe.keys()) == {"available", "pywebview_installed", "webview2_runtime", "detail"}
    assert isinstance(probe["available"], bool)
    assert isinstance(probe["detail"], str)


def test_serialize_card_produces_valid_json():
    card = OSDContractCard(
        state=VoiceEventName.CONTRACT,
        title="Potwierdź",
        body="Edytuj plik",
        repo_hint="harness",
        target_label="botex",
        mode_label="edit",
        show_actions=True,
        order_id="voice-1234",
    )
    parsed: Any = json.loads(WebViewOSD._serialize_card(card))
    assert parsed["state"] == "contract"
    assert parsed["show_actions"] is True
    assert parsed["order_id"] == "voice-1234"
