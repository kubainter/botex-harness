"""Hermetic tests for Plan 074 Worker B — WebView2 JARVIS HUD & Assets."""

from __future__ import annotations

import json
from typing import Any, List

from botex.voice.hud_assets import HUD_CSP, build_hud_html
from botex.voice.osd_tk import TransientOSD
from botex.voice.osd_webview import (
    HUD_TOP_MARGIN,
    HUD_WIDTH,
    LWA_COLORKEY,
    TRANSPARENT_KEY_COLORREF,
    TRANSPARENT_KEY_HEX,
    WS_EX_LAYERED,
    WS_EX_TRANSPARENT,
    HoverPeekController,
    WebViewOSD,
    _compute_window_position,
    _HudJsApi,
    apply_click_through_exstyle,
    apply_transparent_colorkey,
    create_osd,
    normalize_osd_backend,
    normalize_osd_position,
    probe_webview2_environment,
)
from botex.voice.types import OSDContractCard, VoiceEventName


class _FakeUser32:
    def __init__(self, initial: int = 0) -> None:
        self.style = initial
        self.layered_calls: List[tuple[int, int, int, int]] = []

    def GetWindowLongW(self, _hwnd: int, _index: int) -> int:
        return self.style

    def SetWindowLongW(self, _hwnd: int, _index: int, value: int) -> int:
        self.style = value
        return value

    def SetLayeredWindowAttributes(self, hwnd: int, key: int, alpha: int, flags: int) -> int:
        self.layered_calls.append((hwnd, key, alpha, flags))
        return 1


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


def test_hud_html_has_no_tech_badges_and_supports_reduced_motion():
    html_doc = build_hud_html(tts_badge="<script>alert(1)</script>")
    assert "WEBVIEW2" not in html_doc
    assert "badge-live" not in html_doc
    assert "prefers-reduced-motion" in html_doc
    assert "setSpeaking" in html_doc
    assert "showPeek" in html_doc
    assert "<script>alert(1)</script>" not in html_doc


def test_compute_window_position_top_center_and_bottom_right():
    assert normalize_osd_position("top_center") == "top_center"
    assert normalize_osd_position("bottom-right") == "bottom_right"
    assert normalize_osd_position("invalid;payload") == "top_center"
    assert normalize_osd_position(None) == "top_center"

    assert _compute_window_position("top_center", screen_w=1920, screen_h=1080) == (
        (1920 - HUD_WIDTH) // 2,
        HUD_TOP_MARGIN,
    )
    bx, by = _compute_window_position("bottom_right", screen_w=1920, screen_h=1080)
    assert bx == 1920 - HUD_WIDTH - 24
    assert by > 700


def test_hover_peek_dwell_debounce_and_leave_auto_hide():
    clock = [10.0]
    osd = WebViewOSD(
        auto_hide_ms=0,
        position="top_center",
        hover_peek=True,
        hover_dwell_ms=180,
        hover_leave_ms=450,
        monotonic=lambda: clock[0],
    )
    osd._hover_controller.configure_geometry(screen_w=1920, win_x=720, win_y=8)
    win = _FakeWindow()
    osd._window = win

    # Brief brush (< 180ms) must NOT trigger peek
    assert osd.poll_hover(cursor_pos=(960, 2), now=10.0) is None
    assert osd.poll_hover(cursor_pos=(960, 2), now=10.10) is None
    assert osd.poll_hover(cursor_pos=(960, 400), now=10.12) is None
    assert win.shown is False

    # Sustained dwell (>= 180ms) reveals peek pill with interactive click-through disabled
    assert osd.poll_hover(cursor_pos=(960, 3), now=11.0) is None
    assert osd.poll_hover(cursor_pos=(960, 3), now=11.20) == "show_peek"
    assert win.shown is True
    assert osd._last_click_through is False
    assert any("showPeek(" in call for call in win.js_calls)

    # Hovering over the pill keeps it visible
    assert osd.poll_hover(cursor_pos=(960, 35), now=11.80) is None
    assert win.shown is True

    # Leaving for >= 450ms hides peek and restores click-through
    assert osd.poll_hover(cursor_pos=(960, 400), now=12.0) is None
    assert osd.poll_hover(cursor_pos=(960, 400), now=12.50) == "hide_peek"
    assert win.shown is False
    assert osd._last_click_through is True


def test_speaking_signal_pauses_and_resumes_auto_hide():
    osd = WebViewOSD(auto_hide_ms=5000, hover_peek=False)
    win = _FakeWindow()
    osd._window = win

    osd.post_card(OSDContractCard(state=VoiceEventName.LISTENING, title="Mic"))
    osd.post_card(OSDContractCard(state=VoiceEventName.PROCESSING, title="Think"))
    osd.post_card(OSDContractCard(state=VoiceEventName.DISPATCHED, title="Reply", body="Done"))
    osd.drain_once()
    assert osd._hide_timer is not None

    osd.post_speaking(True)
    osd.drain_once()
    assert osd.is_speaking is True
    assert osd._hide_timer is None
    assert any("setSpeaking(true)" in call for call in win.js_calls)

    osd.post_speaking(False)
    osd.drain_once()
    assert osd.is_speaking is False
    assert osd._hide_timer is not None
    assert any("setSpeaking(false)" in call for call in win.js_calls)
    osd._cancel_hide_timer()


def test_hover_over_active_terminal_card_pauses_auto_hide():
    osd = WebViewOSD(auto_hide_ms=5000, position="top_center", hover_peek=True)
    osd._hover_controller.configure_geometry(screen_w=1920, win_x=720, win_y=8)
    osd._window = _FakeWindow()

    osd.post_card(OSDContractCard(state=VoiceEventName.LISTENING, title="Mic"))
    osd.post_card(OSDContractCard(state=VoiceEventName.PROCESSING, title="Think"))
    osd.post_card(OSDContractCard(state=VoiceEventName.DISPATCHED, title="Reply", body="Body"))
    osd.drain_once()
    assert osd._hide_timer is not None

    # Moving cursor onto the visible card pauses auto-hide
    osd.poll_hover(cursor_pos=(960, 60), now=20.0)
    assert osd._hide_timer is None

    # Moving cursor away resumes auto-hide
    osd.poll_hover(cursor_pos=(100, 600), now=20.5)
    assert osd._hide_timer is not None
    osd._cancel_hide_timer()


def test_hud_js_api_listen_callback_and_no_dwm_border_on_transparent_window():
    called = []
    api = _HudJsApi(on_trigger_listen=lambda: called.append("listen"))
    api.listen()
    assert called == ["listen"]

    ctrl = HoverPeekController(screen_w=1920, win_x=720, win_y=8)
    assert ctrl.is_in_trigger_strip((960, 0)) is True
    assert ctrl.is_in_trigger_strip((960, 10)) is False

    # Verify osd_webview does not import or call apply_win11_rounded_corners
    import botex.voice.osd_webview as mod

    assert not hasattr(mod, "apply_win11_rounded_corners")


def test_apply_transparent_colorkey_sets_layered_and_chroma_key():
    user32 = _FakeUser32(initial=0x08000000)
    ok = apply_transparent_colorkey(99, user32=user32)
    assert ok is True
    assert user32.style & WS_EX_LAYERED
    assert user32.layered_calls == [(99, TRANSPARENT_KEY_COLORREF, 255, LWA_COLORKEY)]
    assert TRANSPARENT_KEY_HEX in build_hud_html()
