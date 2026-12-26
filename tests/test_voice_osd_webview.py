"""Hermetic tests for Plan 074 Worker B — WebView2 JARVIS HUD & Assets."""

from __future__ import annotations

import json
from typing import Any, List

from botex.voice.hud_assets import HUD_CSP, build_hud_html
from botex.voice.osd_tk import TransientOSD
from botex.voice.osd_webview import (
    CARD_HEIGHT,
    CARD_WIDTH,
    HUD_TOP_MARGIN,
    HUD_WIDTH,
    PILL_HEIGHT,
    PILL_WIDTH,
    WS_EX_LAYERED,
    WS_EX_TRANSPARENT,
    HoverPeekController,
    WebViewOSD,
    WindowRegionController,
    _compute_window_position,
    _HudJsApi,
    apply_click_through_exstyle,
    apply_win11_corner_preferences,
    apply_window_geometry,
    compute_hud_geometry,
    create_osd,
    normalize_osd_backend,
    normalize_osd_position,
    probe_webview2_environment,
)
from botex.voice.types import OSDContractCard, VoiceEventName


class _FakeUser32:
    def __init__(self, initial: int = 0) -> None:
        self.style = initial
        self.pos_calls: List[tuple[int, int, int, int, int]] = []

    def GetWindowLongW(self, _hwnd: int, _index: int) -> int:
        return self.style

    def SetWindowLongW(self, _hwnd: int, _index: int, value: int) -> int:
        self.style = value
        return value

    def SetWindowPos(
        self, hwnd: int, _after: int, x: int, y: int, w: int, h: int, _flags: int
    ) -> int:
        self.pos_calls.append((hwnd, x, y, w, h))
        return 1


class _FakeDwmapi:
    def __init__(self, fail: bool = False) -> None:
        self.calls: List[tuple[int, int, int]] = []
        self._fail = fail

    def DwmSetWindowAttribute(self, hwnd: int, attribute: int, value, _size: int) -> int:
        if self._fail:
            return 0x80004005
        raw = getattr(value, "_obj", value)  # unwrap ctypes.byref()
        try:
            numeric = int(getattr(raw, "value", 0))
        except (TypeError, ValueError):
            numeric = 0
        self.calls.append((hwnd, attribute, numeric))
        return 0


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
    # JS-driven window sizing: surface height is content-driven and reported
    # back to Python with the rendered mode after every content change.
    # pywebview exposes js_api methods under raw Python names — a camelCase
    # call would fail the typeof guard and silently drop every report.
    assert "post_surface_resize" in html_doc
    assert "postSurfaceResize" not in html_doc
    assert "ResizeObserver" in html_doc
    assert "offsetHeight" in html_doc
    assert "height: auto" in html_doc
    assert "height: 100%" not in html_doc.split("hud-surface")[1].split("}")[0]
    # Opaque rounded-rect surface: the page must paint every window pixel
    # (no transparent leftovers) and match the Win11 DWM 8 px corner clip.
    assert html_doc.count("background: var(--surface);") >= 2  # html/body + shell
    assert "border-radius: 8px;" in html_doc
    assert 'hud-surface[data-mode="pill"]' in html_doc
    assert "chroma" not in html_doc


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

    # Verify osd_webview does not use the forbidden legacy helper name; the
    # DWM-based shape lives under apply_win11_corner_preferences instead.
    import botex.voice.osd_webview as mod

    assert not hasattr(mod, "apply_win11_rounded_corners")
    assert hasattr(mod, "apply_win11_corner_preferences")


def test_compute_hud_geometry_pill_and_card_modes():
    pill = compute_hud_geometry("pill", screen_w=1920)
    assert pill == {
        "x": (1920 - PILL_WIDTH) // 2,
        "y": HUD_TOP_MARGIN,
        "w": PILL_WIDTH,
        "h": PILL_HEIGHT,
    }

    card = compute_hud_geometry("card", surface_height=120, screen_w=1920)
    assert card["w"] == CARD_WIDTH
    assert card["h"] == 120
    assert card["x"] == (1920 - CARD_WIDTH) // 2

    # Unknown mode falls back to pill; card without height falls back to CARD_HEIGHT
    assert compute_hud_geometry("weird")["w"] == PILL_WIDTH
    assert compute_hud_geometry("card")["h"] == CARD_HEIGHT
    # Card never shrinks below the pill height
    assert compute_hud_geometry("card", surface_height=10)["h"] == PILL_HEIGHT


def test_apply_window_geometry_moves_window_without_zorder_touch():
    user32 = _FakeUser32()
    ok = apply_window_geometry(77, x=100, y=8, w=PILL_WIDTH, h=PILL_HEIGHT, user32=user32)
    assert ok is True
    assert user32.pos_calls == [(77, 100, 8, PILL_WIDTH, PILL_HEIGHT)]

    assert apply_window_geometry(0, x=0, y=0, w=10, h=10) is False


def test_apply_win11_corner_preferences_sets_round_and_borderless():
    dwm = _FakeDwmapi()
    ok = apply_win11_corner_preferences(55, dwmapi=dwm)
    assert ok is True
    assert dwm.calls == [
        (55, 33, 2),  # DWMWA_WINDOW_CORNER_PREFERENCE = DWMWCP_ROUND
        (55, 34, 0xFFFFFFFE),  # DWMWA_BORDER_COLOR = DWMWA_COLOR_NONE
    ]

    # A failing DWM call surfaces as False
    assert apply_win11_corner_preferences(56, dwmapi=_FakeDwmapi(fail=True)) is False
    assert apply_win11_corner_preferences(0, dwmapi=dwm) is False


def test_window_region_controller_immediate_apply_dedup_and_reset():
    calls: List[dict] = []
    ctrl = WindowRegionController(
        hwnd=1,
        screen_w=1920,
        region_fn=lambda hwnd, **geo: calls.append(geo) or True,
    )

    # Pill request applies immediately
    ctrl.request("pill")
    assert len(calls) == 1
    assert calls[0]["w"] == PILL_WIDTH
    assert calls[0]["h"] == PILL_HEIGHT

    # Card request with measured height applies immediately
    ctrl.request("card", surface_height=132)
    assert len(calls) == 2
    assert calls[1]["w"] == CARD_WIDTH
    assert calls[1]["h"] == 132

    # Duplicate request is a no-op
    assert ctrl.request("card", surface_height=132) is True
    assert len(calls) == 2

    # Back to pill shrinks the window again (peek / pill-mode card)
    ctrl.request("pill")
    assert len(calls) == 3
    assert calls[2]["w"] == PILL_WIDTH

    # reset() forces the next request to re-apply
    ctrl.reset()
    ctrl.request("pill")
    assert len(calls) == 4

    # Without hwnd nothing is applied but the request is not lost
    ctrl.set_hwnd(0)
    ctrl.reset()
    assert ctrl.request("pill") is False
    assert len(calls) == 4


def test_surface_resize_event_flows_from_js_api_through_drain():
    events: List[tuple[str, str]] = []
    api = _HudJsApi(on_surface_resize=lambda mode, h: events.append((mode, h)))
    api.post_surface_resize("card", "132")
    assert events == [("card", "132")]

    osd = WebViewOSD(auto_hide_ms=0)
    win = _FakeWindow()
    osd._window = win
    applied: List[dict] = []
    osd._region = WindowRegionController(
        hwnd=1,
        screen_w=1920,
        region_fn=lambda hwnd, **geo: applied.append(geo) or True,
    )
    # A card render alone must NOT resize the window: the in-page HUD reports
    # the rendered mode + height afterwards (JS is the single source of truth).
    osd.post_card(OSDContractCard(state=VoiceEventName.LISTENING, title="Mic"))
    osd.drain_once()
    assert applied == []

    osd._queue.put(("resize", ("pill", "48")))
    osd.drain_once()
    assert applied == [
        {
            "x": (1920 - PILL_WIDTH) // 2,
            "y": HUD_TOP_MARGIN,
            "w": PILL_WIDTH,
            "h": PILL_HEIGHT,
        }
    ]

    osd._queue.put(("resize", ("card", "150")))
    osd.drain_once()
    assert applied[-1]["w"] == CARD_WIDTH
    assert applied[-1]["h"] == 150

    # Malformed payloads are ignored, not fatal
    osd._queue.put(("resize", ("card", "NaN")))
    osd._queue.put(("resize", (None, None)))
    osd.drain_once()
    assert len(applied) == 2


def test_sticky_card_threshold_and_streaming_dwell():
    from botex.voice.osd_tk import should_card_stay_sticky

    short_card = OSDContractCard(state=VoiceEventName.DISPATCHED, title="OK", body="Gotowe.")
    long_card = OSDContractCard(state=VoiceEventName.DISPATCHED, title="OK", body="x" * 130)
    stream_card = OSDContractCard(
        state=VoiceEventName.PROCESSING,
        title="BoteX",
        body="część",
        streaming=True,
        dismissible=True,
    )
    err_card = OSDContractCard(state=VoiceEventName.ERROR, title="Błąd", body="x" * 200)

    assert should_card_stay_sticky(short_card) is False
    assert should_card_stay_sticky(long_card) is True
    assert should_card_stay_sticky(stream_card) is True
    assert should_card_stay_sticky(err_card) is False
    assert should_card_stay_sticky(err_card, pinned=True) is True

    osd = WebViewOSD(auto_hide_ms=4500)
    osd._window = _FakeWindow()
    osd.post_card(OSDContractCard(state=VoiceEventName.LISTENING, title="Mic"))
    osd.post_card(stream_card)
    # In-place streaming self-transition PROCESSING -> PROCESSING must be allowed.
    osd.post_card(
        OSDContractCard(
            state=VoiceEventName.PROCESSING,
            title="BoteX",
            body="część druga",
            streaming=True,
            dismissible=True,
        )
    )
    osd.drain_once()
    assert osd.current_state is VoiceEventName.PROCESSING
    assert osd._hide_timer is None
    assert osd._last_click_through is False

    osd.post_card(long_card)
    osd.drain_once()
    assert osd.current_state is VoiceEventName.DISPATCHED
    assert osd._hide_timer is None
    assert osd._last_click_through is False

    osd.post_card(OSDContractCard(state=VoiceEventName.LISTENING, title="Mic"))
    osd.post_card(stream_card)
    osd.post_card(err_card)
    osd.drain_once()
    assert osd.current_state is VoiceEventName.ERROR
    assert osd._hide_timer is not None
    osd._cancel_hide_timer()


def test_pin_copy_dismiss_api_and_hud_chrome():
    from botex.voice.hud_assets import build_hud_html

    html_doc = build_hud_html()
    assert 'id="btnPin"' in html_doc
    assert 'id="btnCopy"' in html_doc
    assert 'id="btnDismiss"' in html_doc
    assert "max-height: 260px" in html_doc
    assert "Skopiowano" in html_doc

    osd = WebViewOSD(auto_hide_ms=4500)
    osd._window = _FakeWindow()
    osd.post_card(OSDContractCard(state=VoiceEventName.LISTENING, title="Mic"))
    osd.post_card(OSDContractCard(state=VoiceEventName.PROCESSING, title="Think"))
    osd.post_card(OSDContractCard(state=VoiceEventName.DISPATCHED, title="OK", body="Krótkie."))
    osd.drain_once()
    assert osd._hide_timer is not None

    assert osd.toggle_pin() is True
    assert osd._hide_timer is None

    assert osd.toggle_pin() is False
    assert osd._hide_timer is not None

    # Pin again, then verify LISTENING resets _is_pinned.
    assert osd.toggle_pin() is True
    osd.post_card(OSDContractCard(state=VoiceEventName.LISTENING, title="Mic"))
    osd.drain_once()
    assert osd._is_pinned is False

    # Hide restores click-through and clears active card/pin.
    osd.post_hide()
    osd.drain_once()
    assert osd._last_click_through is True
    assert osd._active_card is None


def test_parse_dismiss_hotkey_defaults_and_refuses_bare_esc(monkeypatch):
    from botex.voice.triggers import parse_dismiss_hotkey

    monkeypatch.delenv("BOTEX_EARS_DISMISS_HOTKEY", raising=False)
    binding = parse_dismiss_hotkey()
    assert binding is not None
    assert binding.label == "Ctrl+Shift+X"

    assert parse_dismiss_hotkey("none") is None
    assert parse_dismiss_hotkey("Esc") is None
    assert parse_dismiss_hotkey("Escape") is None
    assert parse_dismiss_hotkey("X") is None
    alt_esc = parse_dismiss_hotkey("Ctrl+Alt+Esc")
    assert alt_esc is not None


def test_hud_js_api_rate_reply_normalizes_and_rejects_invalid():
    from botex.voice.osd_webview import _HudJsApi

    seen = []
    api = _HudJsApi(on_rate_reply=lambda val: (seen.append(val), True)[1])
    assert api.rate_reply("up") is True
    assert api.rate_reply("UP ") is True
    assert api.rate_reply("Down") is True
    assert api.rate_reply("<x>") is False
    assert api.rate_reply("") is False
    assert seen == ["up", "up", "down"]


def test_hud_html_rating_buttons_use_inline_svg_and_no_inline_onclick():
    from botex.voice.hud_assets import build_hud_html

    html_doc = build_hud_html()
    assert 'id="btnUp"' in html_doc
    assert 'id="btnDown"' in html_doc
    assert 'aria-label="Dobra odpowiedź"' in html_doc
    assert 'aria-label="Słaba odpowiedź"' in html_doc
    assert "hidden><svg" in html_doc
    assert "onclick=" not in html_doc.lower()


def test_serialize_card_ratable_and_active_rating_reset():
    import json

    streaming_card = OSDContractCard(
        state=VoiceEventName.PROCESSING,
        title="BoteX Assistant",
        body="Piszę odpowiedź...",
        streaming=True,
        dismissible=True,
    )
    finished_card = OSDContractCard(
        state=VoiceEventName.DISPATCHED,
        title="BoteX Assistant",
        body="Gotowa odpowiedź asystenta.",
        streaming=False,
        dismissible=True,
    )
    s_data = json.loads(WebViewOSD._serialize_card(streaming_card))
    f_data = json.loads(WebViewOSD._serialize_card(finished_card))
    assert s_data["ratable"] is False
    assert f_data["ratable"] is True
    assert f_data["rated"] == ""

    seen = []
    osd = WebViewOSD(auto_hide_ms=4500, on_rate_reply=lambda v: (seen.append(v), True)[1])
    osd._window = _FakeWindow()
    osd.post_card(finished_card)
    osd.drain_once()
    assert osd.rate_active_reply("up") is True
    assert osd._active_rating == "up"
    # Second rating on same active card is ignored
    assert osd.rate_active_reply("down") is False
    assert seen == ["up"]
    # New card resets active rating
    osd.post_card(OSDContractCard(state=VoiceEventName.LISTENING, title="Mic"))
    osd.drain_once()
    assert osd._active_rating == ""

    # Non-assistant DISPATCHED cards must not expose reply rating buttons
    digest_card = OSDContractCard(
        state=VoiceEventName.DISPATCHED,
        title="Poranny skrót",
        body="Podsumowanie poranne.",
        mode_label="local",
        sticky=True,
        dismissible=True,
    )
    research_card = OSDContractCard(
        state=VoiceEventName.DISPATCHED,
        title="Deep Research",
        body="Wynik badań.",
        mode_label="research",
        sticky=True,
        dismissible=True,
    )
    mcp_card = OSDContractCard(
        state=VoiceEventName.DISPATCHED,
        title="MCP Tool Executed",
        body="Wykonano narzędzie.",
        mode_label="mcp",
        order_id="mcp_1",
        sticky=True,
        dismissible=True,
    )
    voice_reply_card = OSDContractCard(
        state=VoiceEventName.DISPATCHED,
        title="BoteX Assistant",
        body="Odpowiedź głosowa.",
        mode_label="voice",
        streaming=False,
        dismissible=True,
    )
    assert json.loads(WebViewOSD._serialize_card(digest_card))["ratable"] is False
    assert json.loads(WebViewOSD._serialize_card(research_card))["ratable"] is False
    assert json.loads(WebViewOSD._serialize_card(mcp_card))["ratable"] is False
    assert json.loads(WebViewOSD._serialize_card(voice_reply_card))["ratable"] is True
