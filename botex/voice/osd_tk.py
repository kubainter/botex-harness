"""Non-focus-stealing Windows 11 transient OSD HUD (`botex-ears`).

Safety & threading invariants:
- Applies `WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW` to the top-level
  Tk window handle (`resolve_toplevel_hwnd`) via `SetWindowLongPtrW` (64-bit) or
  `SetWindowLongW` (32-bit fallback) followed by `SetWindowPos(SWP_FRAMECHANGED)`.
- Applies native Windows 11 rounded corners (`DWMWA_WINDOW_CORNER_PREFERENCE`)
  and dynamic accent border (`DWMWA_BORDER_COLOR`) via `dwmapi.dll` when available.
- `tkinter` widgets and lightweight orb/wave animation run strictly on the main
  UI thread; background threads push updates onto `self._ui_queue` and the main
  loop drains via `root.after()`.
"""

from __future__ import annotations

import ctypes
import logging
import math
import os
import queue
import sys
from typing import Any, Callable, Optional

from botex.voice.types import OSDContractCard, VoiceEventName

logger = logging.getLogger(__name__)

GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
OSD_EXSTYLE_FLAGS = WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW

HWND_TOPMOST = -1
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
OSD_SWP_FLAGS = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED

DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_BORDER_COLOR = 34
DWMWCP_ROUND = 2

DEFAULT_AUTO_HIDE_MS = 4500
DEFAULT_STICKY_CHAR_THRESHOLD = 120
ERROR_MAX_DWELL_MS = 12000


def sticky_char_threshold_from_env() -> int:
    raw = str(os.environ.get("BOTEX_EARS_OSD_STICKY_CHARS", "") or "").strip()
    if not raw:
        return DEFAULT_STICKY_CHAR_THRESHOLD
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_STICKY_CHAR_THRESHOLD


def should_card_stay_sticky(
    card: Optional[OSDContractCard],
    *,
    sticky_threshold: Optional[int] = None,
    pinned: bool = False,
) -> bool:
    """Return True when an OSD card must remain visible until dismissed or replaced."""
    if card is None:
        return False
    if pinned:
        return True
    if card.streaming or card.sticky:
        return True
    if card.state is VoiceEventName.ERROR:
        return False
    threshold = (
        sticky_char_threshold_from_env()
        if sticky_threshold is None
        else max(0, int(sticky_threshold))
    )
    if card.state is VoiceEventName.DISPATCHED and len(str(card.body or "").strip()) >= threshold:
        return True
    return False


AUTO_HIDE_STATES: frozenset[VoiceEventName] = frozenset(
    {
        VoiceEventName.DISPATCHED,
        VoiceEventName.QUEUED,
        VoiceEventName.BUFFERED_OFFLINE,
        VoiceEventName.ERROR,
    }
)

ANIMATED_STATES: frozenset[VoiceEventName] = frozenset(
    {
        VoiceEventName.LISTENING,
        VoiceEventName.PROCESSING,
    }
)

OSD_STATE_ACCENTS: dict[VoiceEventName, str] = {
    VoiceEventName.LISTENING: "#22C55E",
    VoiceEventName.PROCESSING: "#38BDF8",
    VoiceEventName.CONTRACT: "#F59E0B",
    VoiceEventName.DISPATCHED: "#10B981",
    VoiceEventName.QUEUED: "#60A5FA",
    VoiceEventName.BUFFERED_OFFLINE: "#A78BFA",
    VoiceEventName.ERROR: "#EF4444",
    VoiceEventName.HIDDEN: "#64748B",
}

OSD_STATE_HALOS: dict[VoiceEventName, str] = {
    VoiceEventName.LISTENING: "#14532D",
    VoiceEventName.PROCESSING: "#0C4A6E",
    VoiceEventName.CONTRACT: "#78350F",
    VoiceEventName.DISPATCHED: "#064E3B",
    VoiceEventName.QUEUED: "#1E3A8A",
    VoiceEventName.BUFFERED_OFFLINE: "#4C1D95",
    VoiceEventName.ERROR: "#7F1D1D",
    VoiceEventName.HIDDEN: "#1E293B",
}

OSD_STATE_LABELS: dict[VoiceEventName, str] = {
    VoiceEventName.LISTENING: "NASŁUCH",
    VoiceEventName.PROCESSING: "MYŚLĘ",
    VoiceEventName.CONTRACT: "ZLECENIE",
    VoiceEventName.DISPATCHED: "WYSŁANO",
    VoiceEventName.QUEUED: "KOLEJKA",
    VoiceEventName.BUFFERED_OFFLINE: "OFFLINE",
    VoiceEventName.ERROR: "UWAGA",
    VoiceEventName.HIDDEN: "",
}

VALID_OSD_TRANSITIONS: dict[VoiceEventName, frozenset[VoiceEventName]] = {
    VoiceEventName.HIDDEN: frozenset({VoiceEventName.LISTENING, VoiceEventName.ERROR}),
    VoiceEventName.LISTENING: frozenset(
        {VoiceEventName.PROCESSING, VoiceEventName.HIDDEN, VoiceEventName.ERROR}
    ),
    VoiceEventName.PROCESSING: frozenset(
        {
            VoiceEventName.PROCESSING,
            VoiceEventName.CONTRACT,
            VoiceEventName.DISPATCHED,
            VoiceEventName.QUEUED,
            VoiceEventName.BUFFERED_OFFLINE,
            VoiceEventName.ERROR,
            VoiceEventName.HIDDEN,
        }
    ),
    VoiceEventName.CONTRACT: frozenset(
        {
            VoiceEventName.DISPATCHED,
            VoiceEventName.QUEUED,
            VoiceEventName.BUFFERED_OFFLINE,
            VoiceEventName.ERROR,
            VoiceEventName.HIDDEN,
            VoiceEventName.LISTENING,
        }
    ),
    VoiceEventName.DISPATCHED: frozenset({VoiceEventName.HIDDEN, VoiceEventName.LISTENING}),
    VoiceEventName.QUEUED: frozenset({VoiceEventName.HIDDEN, VoiceEventName.LISTENING}),
    VoiceEventName.BUFFERED_OFFLINE: frozenset({VoiceEventName.HIDDEN, VoiceEventName.LISTENING}),
    VoiceEventName.ERROR: frozenset({VoiceEventName.HIDDEN, VoiceEventName.LISTENING}),
}


def hex_to_colorref(hex_color: str) -> int:
    """Convert `#RRGGBB` into a Win32 `0x00BBGGRR` COLORREF integer."""
    cleaned = str(hex_color or "").strip().lstrip("#")
    if len(cleaned) != 6:
        raise ValueError(f"Expected 6-digit hex color, got {hex_color!r}")
    r = int(cleaned[0:2], 16)
    g = int(cleaned[2:4], 16)
    b = int(cleaned[4:6], 16)
    return (b << 16) | (g << 8) | r


def resolve_toplevel_hwnd(root: Any, *, user32: Any = None) -> int:
    """Resolve the Win32 top-level wrapper HWND for a Tk root window."""
    wm_frame = getattr(root, "wm_frame", None)
    if callable(wm_frame):
        try:
            raw_frame = wm_frame()
            if isinstance(raw_frame, int) and raw_frame > 0:
                return raw_frame
            if isinstance(raw_frame, str) and raw_frame.strip():
                parsed = int(raw_frame.strip(), 0)
                if parsed > 0:
                    return parsed
        except (TypeError, ValueError):
            pass

    child_hwnd = int(root.winfo_id())
    if child_hwnd <= 0:
        return child_hwnd

    if user32 is None and sys.platform == "win32":
        user32 = ctypes.WinDLL("user32", use_last_error=True)

    if user32 is not None and hasattr(user32, "GetParent"):
        try:
            parent_hwnd = int(user32.GetParent(child_hwnd))
            if parent_hwnd > 0:
                return parent_hwnd
        except Exception:
            logger.warning(
                "GetParent(%s) failed; falling back to winfo_id", child_hwnd, exc_info=True
            )
    return child_hwnd


def apply_noactivate_exstyle(
    hwnd: int,
    *,
    user32: Any = None,
    is_64bit: Optional[bool] = None,
) -> int:
    """Apply `WS_EX_TOPMOST|WS_EX_NOACTIVATE|WS_EX_TOOLWINDOW` + `SWP_FRAMECHANGED`."""
    if hwnd <= 0:
        raise ValueError("hwnd must be a positive window handle")
    if user32 is None:
        if sys.platform != "win32":
            return OSD_EXSTYLE_FLAGS
        user32 = ctypes.WinDLL("user32", use_last_error=True)

    use_ptr = (sys.maxsize > 2**32) if is_64bit is None else bool(is_64bit)
    if use_ptr:
        get_fn = user32.GetWindowLongPtrW
        set_fn = user32.SetWindowLongPtrW
        if hasattr(get_fn, "argtypes") and hasattr(ctypes, "c_ssize_t"):
            from ctypes import wintypes

            get_fn.argtypes = [wintypes.HWND, ctypes.c_int]
            get_fn.restype = ctypes.c_ssize_t
            set_fn.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
            set_fn.restype = ctypes.c_ssize_t
    else:
        get_fn = user32.GetWindowLongW
        set_fn = user32.SetWindowLongW

    current = int(get_fn(hwnd, GWL_EXSTYLE))
    updated = current | OSD_EXSTYLE_FLAGS
    set_fn(hwnd, GWL_EXSTYLE, updated)
    user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, OSD_SWP_FLAGS)
    return updated


def apply_win11_rounded_corners(
    hwnd: int,
    *,
    border_hex: Optional[str] = None,
    dwmapi: Any = None,
) -> bool:
    """Apply Windows 11 DWM rounded corners and optional accent border color."""
    if hwnd <= 0:
        return False
    if dwmapi is None:
        if sys.platform != "win32":
            return False
        try:
            dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        except Exception:
            return False
    set_attr = getattr(dwmapi, "DwmSetWindowAttribute", None)
    if set_attr is None:
        return False

    pref = ctypes.c_int(DWMWCP_ROUND)
    hr = int(
        set_attr(
            hwnd,
            DWMWA_WINDOW_CORNER_PREFERENCE,
            ctypes.byref(pref),
            ctypes.sizeof(pref),
        )
    )
    if border_hex:
        try:
            color = ctypes.c_uint32(hex_to_colorref(border_hex))
            set_attr(hwnd, DWMWA_BORDER_COLOR, ctypes.byref(color), ctypes.sizeof(color))
        except Exception:
            pass
    return hr == 0


class OSDStateMachine:
    """Pure state machine for the transient OSD capsule (headless-testable)."""

    def __init__(self) -> None:
        self.state: VoiceEventName = VoiceEventName.HIDDEN
        self.card: Optional[OSDContractCard] = None
        self.history: list[VoiceEventName] = [VoiceEventName.HIDDEN]

    def transition(self, card: OSDContractCard) -> bool:
        target = card.state
        if target == self.state:
            self.card = card
            return True
        allowed = VALID_OSD_TRANSITIONS.get(self.state, frozenset())
        if target not in allowed:
            return False
        self.state = target
        self.card = None if target == VoiceEventName.HIDDEN else card
        self.history.append(target)
        return True


class TransientOSD:
    """Thread-safe tkinter OSD HUD. Background threads only call `post_card()`."""

    def __init__(
        self,
        *,
        on_confirm: Optional[Callable[[], None]] = None,
        on_cancel: Optional[Callable[[], None]] = None,
        on_backlog: Optional[Callable[[], None]] = None,
        on_open_link: Optional[Callable[[str], None]] = None,
        poll_ms: int = 50,
        auto_hide_ms: int = DEFAULT_AUTO_HIDE_MS,
        backend_label: str = "",
    ) -> None:
        self.machine = OSDStateMachine()
        self._ui_queue: queue.Queue[Optional[OSDContractCard]] = queue.Queue()
        self._on_confirm = on_confirm
        self._on_cancel = on_cancel
        self._on_backlog = on_backlog
        self._on_open_link = on_open_link
        self._poll_ms = max(16, int(poll_ms))
        self._auto_hide_ms = max(0, int(auto_hide_ms))
        self._backend_label = str(backend_label or "").strip()
        self._root: Any = None
        self._hwnd: int = 0
        self._title_var: Any = None
        self._body_var: Any = None
        self._meta_var: Any = None
        self._badge_var: Any = None
        self._state_pill_var: Any = None
        self._state_pill_label: Any = None
        self._accent_canvas: Any = None
        self._accent_dot: Any = None
        self._orb_halo: Any = None
        self._orb_ring: Any = None
        self._wave_canvas: Any = None
        self._wave_bars: list[Any] = []
        self._accent_strip: Any = None
        self._btn_row: Any = None
        self._btn_row_visible: bool = False
        self._auto_hide_after_id: Any = None
        self._anim_phase: float = 0.0
        self._running = False

    @property
    def backend_label(self) -> str:
        return self._backend_label

    def set_backend_label(self, label: str) -> None:
        """Thread-safe: update active TTS backend badge shown on the HUD."""
        self._backend_label = str(label or "").strip()

    def set_on_open_link(self, cb: Optional[Callable[[str], None]]) -> None:
        self._on_open_link = cb

    def trigger_open_link(self, card: Optional[OSDContractCard] = None) -> bool:
        """Invoke ``on_open_link`` if the active (or given) card carries a ``deep_link_hash``."""
        target_card = card if card is not None else self.machine.card
        if target_card is None or self._on_open_link is None:
            return False
        deep_link = str((target_card.metadata or {}).get("deep_link_hash") or "").strip()
        if not deep_link:
            return False
        self._on_open_link(deep_link)
        return True

    def post_card(self, card: OSDContractCard) -> None:
        """Thread-safe: enqueue an OSD card for the main UI thread."""
        self._ui_queue.put(card)

    def post_hide(self) -> None:
        self._ui_queue.put(OSDContractCard(state=VoiceEventName.HIDDEN, title=""))

    def post_shutdown(self) -> None:
        self._ui_queue.put(None)

    def _cancel_auto_hide(self) -> None:
        if self._root is not None and self._auto_hide_after_id is not None:
            try:
                self._root.after_cancel(self._auto_hide_after_id)
            except Exception:
                pass
        self._auto_hide_after_id = None

    def _schedule_auto_hide(self, card: OSDContractCard) -> None:
        self._cancel_auto_hide()
        if self._root is None or self._auto_hide_ms <= 0:
            return
        if card.state not in AUTO_HIDE_STATES:
            return
        if should_card_stay_sticky(card):
            return
        if card.state is VoiceEventName.ERROR:
            delay_ms = min(max(self._auto_hide_ms, 8000), ERROR_MAX_DWELL_MS)
        elif card.countdown_s > 0:
            delay_ms = max(500, int(card.countdown_s * 1000))
        else:
            delay_ms = self._auto_hide_ms
        self._auto_hide_after_id = self._root.after(delay_ms, self.post_hide)

    def _animate_step(self) -> None:
        """Advance BoteX orb pulse and equalizer bars on the UI thread."""
        state = self.machine.state
        if state not in ANIMATED_STATES:
            return
        self._anim_phase += 0.35 if state == VoiceEventName.LISTENING else 0.55
        if self._accent_canvas is not None and self._orb_halo is not None:
            pulse = 3.0 * (0.5 + 0.5 * math.sin(self._anim_phase))
            self._accent_canvas.coords(
                self._orb_halo,
                4.0 - pulse * 0.5,
                4.0 - pulse * 0.5,
                44.0 + pulse * 0.5,
                44.0 + pulse * 0.5,
            )
        if self._wave_canvas is not None and self._wave_bars:
            accent = OSD_STATE_ACCENTS.get(state, "#38BDF8")
            for idx, bar_id in enumerate(self._wave_bars):
                wave = 0.5 + 0.5 * math.sin(self._anim_phase + idx * 0.85)
                bar_h = 4.0 + wave * 12.0
                y0 = 10.0 - bar_h * 0.5
                y1 = 10.0 + bar_h * 0.5
                x0 = idx * 6 + 1
                self._wave_canvas.coords(bar_id, x0, y0, x0 + 3, y1)
                self._wave_canvas.itemconfig(bar_id, fill=accent)

    def drain_once(self, *, renderer: Optional[Callable[[OSDContractCard], None]] = None) -> int:
        """Drain queued cards on the UI thread (callable directly in headless tests)."""
        processed = 0
        while True:
            try:
                item = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            if item is None:
                self._running = False
                self._cancel_auto_hide()
                if self._root is not None:
                    self._root.quit()
                processed += 1
                break
            if self.machine.transition(item):
                if renderer is not None:
                    renderer(item)
                elif self._root is not None:
                    self._render_tk(item)
            else:
                logger.warning(
                    "Rejected invalid OSD transition: %s -> %s (title=%r)",
                    self.machine.state.value,
                    item.state.value,
                    item.title,
                )
            processed += 1
        return processed

    def _render_tk(self, card: OSDContractCard) -> None:
        if self._root is None:
            return
        if card.state == VoiceEventName.HIDDEN:
            self._cancel_auto_hide()
            self._root.withdraw()
            return
        accent = OSD_STATE_ACCENTS.get(card.state, "#38BDF8")
        halo = OSD_STATE_HALOS.get(card.state, "#0C4A6E")
        if self._accent_canvas is not None:
            if self._orb_halo is not None:
                self._accent_canvas.itemconfig(self._orb_halo, fill=halo, outline=halo)
            if self._orb_ring is not None:
                self._accent_canvas.itemconfig(self._orb_ring, outline=accent)
            if self._accent_dot is not None:
                self._accent_canvas.itemconfig(self._accent_dot, fill=accent, outline=accent)
        if self._accent_strip is not None:
            self._accent_strip.configure(bg=accent)
        if self._state_pill_var is not None:
            self._state_pill_var.set(OSD_STATE_LABELS.get(card.state, ""))
        if self._state_pill_label is not None:
            self._state_pill_label.configure(fg=accent, bg=halo)
        if self._wave_canvas is not None and self._wave_bars and card.state not in ANIMATED_STATES:
            for idx, bar_id in enumerate(self._wave_bars):
                x0 = idx * 6 + 1
                self._wave_canvas.coords(bar_id, x0, 8, x0 + 3, 12)
                self._wave_canvas.itemconfig(bar_id, fill="#334155")
        if self._title_var is not None:
            self._title_var.set(card.title)
        if self._badge_var is not None:
            self._badge_var.set(self._backend_label.upper() if self._backend_label else "")
        if self._body_var is not None:
            self._body_var.set(card.body)
        if self._meta_var is not None:
            parts = [p for p in (card.repo_hint, card.target_label, card.mode_label) if p]
            if card.countdown_s > 0:
                parts.append(f"{card.countdown_s}s")
            self._meta_var.set("  ·  ".join(parts))
        if self._btn_row is not None:
            if card.show_actions and not self._btn_row_visible:
                self._btn_row.pack(fill="x", padx=16, pady=(4, 12))
                self._btn_row_visible = True
            elif not card.show_actions and self._btn_row_visible:
                self._btn_row.pack_forget()
                self._btn_row_visible = False
        if self._hwnd > 0 and sys.platform == "win32":
            apply_win11_rounded_corners(self._hwnd, border_hex=accent)
        self._schedule_auto_hide(card)
        self._root.deiconify()

    def run_mainloop(self) -> None:
        """Start the tkinter mainloop on the main thread."""
        import tkinter as tk

        surface = "#0B1120"
        border = "#1E293B"
        badge_bg = "#162033"

        root = tk.Tk()
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        try:
            root.attributes("-alpha", 0.95)
        except Exception:
            pass
        root.configure(bg=border)

        width, height = 500, 152
        try:
            screen_w = int(root.winfo_screenwidth())
            x_pos = max(24, (screen_w - width) // 2)
        except Exception:
            x_pos = 40
        root.geometry(f"{width}x{height}+{x_pos}+32")
        root.withdraw()

        self._root = root
        self._title_var = tk.StringVar(value="")
        self._body_var = tk.StringVar(value="")
        self._meta_var = tk.StringVar(value="")
        self._badge_var = tk.StringVar(value=self._backend_label.upper())
        self._state_pill_var = tk.StringVar(value="")

        shell = tk.Frame(root, bg=surface)
        shell.pack(fill="both", expand=True, padx=1, pady=1)
        shell.bind("<Button-1>", lambda _ev: self.trigger_open_link())

        accent_strip = tk.Frame(shell, bg="#38BDF8", height=3)
        accent_strip.pack(fill="x", side="top")
        self._accent_strip = accent_strip

        main_row = tk.Frame(shell, bg=surface)
        main_row.pack(fill="both", expand=True, padx=14, pady=(10, 6))

        # Left column: glowing BoteX Assistant orb
        orb_canvas = tk.Canvas(
            main_row, width=48, height=48, bg=surface, highlightthickness=0, bd=0
        )
        orb_canvas.pack(side="left", anchor="n", padx=(0, 14), pady=2)
        self._accent_canvas = orb_canvas
        self._orb_halo = orb_canvas.create_oval(4, 4, 44, 44, fill="#0C4A6E", outline="#0C4A6E")
        self._orb_ring = orb_canvas.create_oval(
            10, 10, 38, 38, fill=surface, outline="#38BDF8", width=2
        )
        self._accent_dot = orb_canvas.create_oval(18, 18, 30, 30, fill="#38BDF8", outline="#38BDF8")

        # Right column: header chips + title + meta + 2-line body
        content = tk.Frame(main_row, bg=surface)
        content.pack(side="left", fill="both", expand=True)

        eyebrow = tk.Frame(content, bg=surface)
        eyebrow.pack(fill="x", pady=(0, 3))

        tk.Label(
            eyebrow,
            text="BOTEX",
            fg="#64748B",
            bg=surface,
            font=("Segoe UI", 8, "bold"),
        ).pack(side="left", padx=(0, 8))

        state_pill = tk.Label(
            eyebrow,
            textvariable=self._state_pill_var,
            fg="#38BDF8",
            bg="#0C4A6E",
            font=("Segoe UI", 7, "bold"),
            padx=7,
            pady=1,
        )
        state_pill.pack(side="left", padx=(0, 8))
        self._state_pill_label = state_pill

        wave_canvas = tk.Canvas(
            eyebrow, width=32, height=20, bg=surface, highlightthickness=0, bd=0
        )
        wave_canvas.pack(side="left", padx=(0, 6))
        self._wave_canvas = wave_canvas
        self._wave_bars = [
            wave_canvas.create_rectangle(i * 6 + 1, 8, i * 6 + 4, 12, fill="#334155", outline="")
            for i in range(5)
        ]

        tk.Label(
            eyebrow,
            textvariable=self._badge_var,
            fg="#94A3B8",
            bg=badge_bg,
            font=("Segoe UI", 7, "bold"),
            padx=7,
            pady=1,
        ).pack(side="right")

        tk.Label(
            content,
            textvariable=self._title_var,
            fg="#F8FAFC",
            bg=surface,
            font=("Segoe UI", 11, "bold"),
            anchor="w",
        ).pack(fill="x")

        tk.Label(
            content,
            textvariable=self._meta_var,
            fg="#7DD3FC",
            bg=surface,
            font=("Segoe UI", 8),
            anchor="w",
        ).pack(fill="x", pady=(1, 2))

        tk.Label(
            content,
            textvariable=self._body_var,
            fg="#CBD5E1",
            bg=surface,
            font=("Segoe UI", 9),
            anchor="w",
            wraplength=400,
            justify="left",
        ).pack(fill="x")

        btn_row = tk.Frame(shell, bg=surface)
        self._btn_row = btn_row
        self._btn_row_visible = False
        tk.Button(
            btn_row,
            text="✓  Confirm",
            bg="#10B981",
            fg="#052E16",
            activebackground="#34D399",
            activeforeground="#052E16",
            relief="flat",
            bd=0,
            padx=12,
            pady=3,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
            command=lambda: self._on_confirm() if self._on_confirm else None,
        ).pack(side="left", padx=(0, 8))
        tk.Button(
            btn_row,
            text="Backlog",
            bg="#1E293B",
            fg="#E2E8F0",
            activebackground="#334155",
            activeforeground="#F8FAFC",
            relief="flat",
            bd=0,
            padx=12,
            pady=3,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
            command=lambda: self._on_backlog() if self._on_backlog else None,
        ).pack(side="left", padx=(0, 8))
        tk.Button(
            btn_row,
            text="✕  Cancel",
            bg="#3F1D2B",
            fg="#FCA5A5",
            activebackground="#7F1D1D",
            activeforeground="#FEE2E2",
            relief="flat",
            bd=0,
            padx=12,
            pady=3,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
            command=lambda: self._on_cancel() if self._on_cancel else None,
        ).pack(side="left")

        root.update_idletasks()
        hwnd = resolve_toplevel_hwnd(root)
        self._hwnd = hwnd
        if hwnd > 0 and sys.platform == "win32":
            try:
                apply_noactivate_exstyle(hwnd)
            except Exception:
                logger.warning(
                    "Failed to apply WS_EX_NOACTIVATE to OSD hwnd=%s", hwnd, exc_info=True
                )
            apply_win11_rounded_corners(hwnd, border_hex="#38BDF8")

        self._running = True

        def _tick() -> None:
            self.drain_once()
            self._animate_step()
            if self._running:
                root.after(self._poll_ms, _tick)

        root.after(self._poll_ms, _tick)
        root.mainloop()
        try:
            root.destroy()
        except Exception:
            pass


__all__ = [
    "ANIMATED_STATES",
    "AUTO_HIDE_STATES",
    "DEFAULT_AUTO_HIDE_MS",
    "DWMWA_BORDER_COLOR",
    "DWMWA_WINDOW_CORNER_PREFERENCE",
    "DWMWCP_ROUND",
    "GWL_EXSTYLE",
    "OSD_EXSTYLE_FLAGS",
    "OSD_STATE_ACCENTS",
    "OSD_STATE_HALOS",
    "OSD_STATE_LABELS",
    "OSD_SWP_FLAGS",
    "OSDStateMachine",
    "TransientOSD",
    "VALID_OSD_TRANSITIONS",
    "WS_EX_NOACTIVATE",
    "WS_EX_TOOLWINDOW",
    "WS_EX_TOPMOST",
    "apply_noactivate_exstyle",
    "apply_win11_rounded_corners",
    "hex_to_colorref",
    "resolve_toplevel_hwnd",
]
