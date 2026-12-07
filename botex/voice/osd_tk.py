"""Non-focus-stealing Windows 11 transient OSD capsule (`botex-ears`).

Safety & threading invariants:
- Applies `WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW` to the top-level
  Tk window handle (`resolve_toplevel_hwnd`) via `SetWindowLongPtrW` (64-bit) or
  `SetWindowLongW` (32-bit fallback) followed by `SetWindowPos(SWP_FRAMECHANGED)`.
- `tkinter` widgets run strictly on the main UI thread; background threads push updates
  onto `self._ui_queue` and the main loop drains via `root.after()`.
"""

from __future__ import annotations

import ctypes
import logging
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

DEFAULT_AUTO_HIDE_MS = 4500

AUTO_HIDE_STATES: frozenset[VoiceEventName] = frozenset(
    {
        VoiceEventName.DISPATCHED,
        VoiceEventName.QUEUED,
        VoiceEventName.BUFFERED_OFFLINE,
        VoiceEventName.ERROR,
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

VALID_OSD_TRANSITIONS: dict[VoiceEventName, frozenset[VoiceEventName]] = {
    VoiceEventName.HIDDEN: frozenset({VoiceEventName.LISTENING, VoiceEventName.ERROR}),
    VoiceEventName.LISTENING: frozenset(
        {VoiceEventName.PROCESSING, VoiceEventName.HIDDEN, VoiceEventName.ERROR}
    ),
    VoiceEventName.PROCESSING: frozenset(
        {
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


def resolve_toplevel_hwnd(root: Any, *, user32: Any = None) -> int:
    """Resolve the Win32 top-level wrapper HWND for a Tk root window.

    Tk's `winfo_id()` returns the inner child widget HWND; applying Win32
    extended styles there leaves the top-level frame unmodified. Prefer
    `wm_frame()` or `GetParent(winfo_id())` when available.
    """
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
    """Thread-safe tkinter OSD capsule. Background threads only call `post_card()`."""

    def __init__(
        self,
        *,
        on_confirm: Optional[Callable[[], None]] = None,
        on_cancel: Optional[Callable[[], None]] = None,
        on_backlog: Optional[Callable[[], None]] = None,
        poll_ms: int = 50,
        auto_hide_ms: int = DEFAULT_AUTO_HIDE_MS,
        backend_label: str = "",
    ) -> None:
        self.machine = OSDStateMachine()
        self._ui_queue: queue.Queue[Optional[OSDContractCard]] = queue.Queue()
        self._on_confirm = on_confirm
        self._on_cancel = on_cancel
        self._on_backlog = on_backlog
        self._poll_ms = max(16, int(poll_ms))
        self._auto_hide_ms = max(0, int(auto_hide_ms))
        self._backend_label = str(backend_label or "").strip()
        self._root: Any = None
        self._title_var: Any = None
        self._body_var: Any = None
        self._meta_var: Any = None
        self._badge_var: Any = None
        self._accent_canvas: Any = None
        self._accent_dot: Any = None
        self._btn_row: Any = None
        self._btn_row_visible: bool = False
        self._auto_hide_after_id: Any = None
        self._running = False

    @property
    def backend_label(self) -> str:
        return self._backend_label

    def set_backend_label(self, label: str) -> None:
        """Thread-safe: update active TTS backend badge shown on the HUD."""
        self._backend_label = str(label or "").strip()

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
        delay_ms = (
            max(500, int(card.countdown_s * 1000)) if card.countdown_s > 0 else self._auto_hide_ms
        )
        self._auto_hide_after_id = self._root.after(delay_ms, self.post_hide)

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
        if self._accent_canvas is not None and self._accent_dot is not None:
            self._accent_canvas.itemconfig(self._accent_dot, fill=accent, outline=accent)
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
            self._meta_var.set(" | ".join(parts))
        if self._btn_row is not None:
            if card.show_actions and not self._btn_row_visible:
                self._btn_row.pack(fill="x", padx=14, pady=(2, 10))
                self._btn_row_visible = True
            elif not card.show_actions and self._btn_row_visible:
                self._btn_row.pack_forget()
                self._btn_row_visible = False
        self._schedule_auto_hide(card)
        self._root.deiconify()

    def run_mainloop(self) -> None:
        """Start the tkinter mainloop on the main thread."""
        import tkinter as tk

        bg = "#0F172A"
        border = "#334155"
        root = tk.Tk()
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        try:
            root.attributes("-alpha", 0.94)
        except Exception:
            pass
        root.configure(bg=border)
        width, height = 460, 148
        try:
            screen_w = int(root.winfo_screenwidth())
            x_pos = max(24, (screen_w - width) // 2)
        except Exception:
            x_pos = 40
        root.geometry(f"{width}x{height}+{x_pos}+36")
        root.withdraw()

        self._root = root
        self._title_var = tk.StringVar(value="")
        self._body_var = tk.StringVar(value="")
        self._meta_var = tk.StringVar(value="")
        self._badge_var = tk.StringVar(value=self._backend_label.upper())

        card_frame = tk.Frame(root, bg=bg)
        card_frame.pack(fill="both", expand=True, padx=1, pady=1)

        header = tk.Frame(card_frame, bg=bg)
        header.pack(fill="x", padx=14, pady=(10, 2))

        accent_canvas = tk.Canvas(header, width=12, height=12, bg=bg, highlightthickness=0, bd=0)
        accent_canvas.pack(side="left", padx=(0, 8), pady=3)
        self._accent_canvas = accent_canvas
        self._accent_dot = accent_canvas.create_oval(
            1, 1, 11, 11, fill="#38BDF8", outline="#38BDF8"
        )

        tk.Label(
            header,
            textvariable=self._title_var,
            fg="#F8FAFC",
            bg=bg,
            font=("Segoe UI", 11, "bold"),
            anchor="w",
        ).pack(side="left", fill="x", expand=True)

        tk.Label(
            header,
            textvariable=self._badge_var,
            fg="#94A3B8",
            bg="#1E293B",
            font=("Segoe UI", 8, "bold"),
            padx=6,
            pady=1,
        ).pack(side="right")

        tk.Label(
            card_frame,
            textvariable=self._meta_var,
            fg="#93C5FD",
            bg=bg,
            font=("Segoe UI", 9),
            anchor="w",
        ).pack(fill="x", padx=14)
        tk.Label(
            card_frame,
            textvariable=self._body_var,
            fg="#E2E8F0",
            bg=bg,
            font=("Segoe UI", 9),
            anchor="w",
            wraplength=428,
            justify="left",
        ).pack(fill="x", padx=14, pady=(4, 8))

        btn_row = tk.Frame(card_frame, bg=bg)
        self._btn_row = btn_row
        self._btn_row_visible = False
        tk.Button(
            btn_row,
            text="Confirm",
            bg="#10B981",
            fg="#0F172A",
            relief="flat",
            padx=10,
            pady=2,
            font=("Segoe UI", 9, "bold"),
            command=lambda: self._on_confirm() if self._on_confirm else None,
        ).pack(side="left", padx=(0, 6))
        tk.Button(
            btn_row,
            text="Backlog",
            bg="#334155",
            fg="#F8FAFC",
            relief="flat",
            padx=10,
            pady=2,
            font=("Segoe UI", 9),
            command=lambda: self._on_backlog() if self._on_backlog else None,
        ).pack(side="left", padx=(0, 6))
        tk.Button(
            btn_row,
            text="Cancel",
            bg="#475569",
            fg="#F8FAFC",
            relief="flat",
            padx=10,
            pady=2,
            font=("Segoe UI", 9),
            command=lambda: self._on_cancel() if self._on_cancel else None,
        ).pack(side="left")

        root.update_idletasks()
        hwnd = resolve_toplevel_hwnd(root)
        if hwnd > 0 and sys.platform == "win32":
            try:
                apply_noactivate_exstyle(hwnd)
            except Exception:
                logger.warning(
                    "Failed to apply WS_EX_NOACTIVATE to OSD hwnd=%s", hwnd, exc_info=True
                )

        self._running = True

        def _tick() -> None:
            self.drain_once()
            if self._running:
                root.after(self._poll_ms, _tick)

        root.after(self._poll_ms, _tick)
        root.mainloop()
        try:
            root.destroy()
        except Exception:
            pass


__all__ = [
    "AUTO_HIDE_STATES",
    "DEFAULT_AUTO_HIDE_MS",
    "GWL_EXSTYLE",
    "OSD_EXSTYLE_FLAGS",
    "OSD_STATE_ACCENTS",
    "OSD_SWP_FLAGS",
    "OSDStateMachine",
    "TransientOSD",
    "VALID_OSD_TRANSITIONS",
    "WS_EX_NOACTIVATE",
    "WS_EX_TOOLWINDOW",
    "WS_EX_TOPMOST",
    "apply_noactivate_exstyle",
    "resolve_toplevel_hwnd",
]
