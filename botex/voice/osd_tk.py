"""Non-focus-stealing Windows 11 transient OSD capsule (`botex-ears`).

Safety & threading invariants:
- Applies `WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW` via `SetWindowLongPtrW`
  (64-bit) or `SetWindowLongW` (32-bit fallback) followed by `SetWindowPos(SWP_FRAMECHANGED)`.
- `tkinter` widgets run strictly on the main UI thread; background threads push updates
  onto `self._ui_queue` and the main loop drains via `root.after()`.
"""

from __future__ import annotations

import ctypes
import queue
import sys
from typing import Any, Callable, Optional

from botex.voice.types import OSDContractCard, VoiceEventName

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
    ) -> None:
        self.machine = OSDStateMachine()
        self._ui_queue: queue.Queue[Optional[OSDContractCard]] = queue.Queue()
        self._on_confirm = on_confirm
        self._on_cancel = on_cancel
        self._on_backlog = on_backlog
        self._poll_ms = max(16, int(poll_ms))
        self._root: Any = None
        self._title_var: Any = None
        self._body_var: Any = None
        self._meta_var: Any = None
        self._running = False

    def post_card(self, card: OSDContractCard) -> None:
        """Thread-safe: enqueue an OSD card for the main UI thread."""
        self._ui_queue.put(card)

    def post_hide(self) -> None:
        self._ui_queue.put(OSDContractCard(state=VoiceEventName.HIDDEN, title=""))

    def post_shutdown(self) -> None:
        self._ui_queue.put(None)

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
                if self._root is not None:
                    self._root.quit()
                processed += 1
                break
            if self.machine.transition(item):
                if renderer is not None:
                    renderer(item)
                elif self._root is not None:
                    self._render_tk(item)
            processed += 1
        return processed

    def _render_tk(self, card: OSDContractCard) -> None:
        if self._root is None:
            return
        if card.state == VoiceEventName.HIDDEN:
            self._root.withdraw()
            return
        if self._title_var is not None:
            self._title_var.set(card.title)
        if self._body_var is not None:
            self._body_var.set(card.body)
        if self._meta_var is not None:
            parts = [p for p in (card.repo_hint, card.target_label, card.mode_label) if p]
            if card.countdown_s > 0:
                parts.append(f"{card.countdown_s}s")
            self._meta_var.set(" | ".join(parts))
        self._root.deiconify()

    def run_mainloop(self) -> None:
        """Start the tkinter mainloop on the main thread."""
        import tkinter as tk

        root = tk.Tk()
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.configure(bg="#111827")
        root.geometry("420x132+40+40")
        root.withdraw()

        self._root = root
        self._title_var = tk.StringVar(value="")
        self._body_var = tk.StringVar(value="")
        self._meta_var = tk.StringVar(value="")

        tk.Label(
            root,
            textvariable=self._title_var,
            fg="#F9FAFB",
            bg="#111827",
            font=("Segoe UI", 11, "bold"),
            anchor="w",
        ).pack(fill="x", padx=12, pady=(10, 2))
        tk.Label(
            root,
            textvariable=self._meta_var,
            fg="#93C5FD",
            bg="#111827",
            font=("Segoe UI", 9),
            anchor="w",
        ).pack(fill="x", padx=12)
        tk.Label(
            root,
            textvariable=self._body_var,
            fg="#E5E7EB",
            bg="#111827",
            font=("Segoe UI", 9),
            anchor="w",
            wraplength=396,
            justify="left",
        ).pack(fill="x", padx=12, pady=(4, 8))

        btn_row = tk.Frame(root, bg="#111827")
        btn_row.pack(fill="x", padx=12, pady=(0, 8))
        tk.Button(
            btn_row,
            text="Confirm",
            command=lambda: self._on_confirm() if self._on_confirm else None,
        ).pack(side="left", padx=(0, 6))
        tk.Button(
            btn_row,
            text="Backlog",
            command=lambda: self._on_backlog() if self._on_backlog else None,
        ).pack(side="left", padx=(0, 6))
        tk.Button(
            btn_row,
            text="Cancel",
            command=lambda: self._on_cancel() if self._on_cancel else None,
        ).pack(side="left")

        root.update_idletasks()
        hwnd = int(root.winfo_id())
        if hwnd > 0 and sys.platform == "win32":
            try:
                apply_noactivate_exstyle(hwnd)
            except Exception:
                pass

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
    "GWL_EXSTYLE",
    "OSD_EXSTYLE_FLAGS",
    "OSD_SWP_FLAGS",
    "OSDStateMachine",
    "TransientOSD",
    "VALID_OSD_TRANSITIONS",
    "WS_EX_NOACTIVATE",
    "WS_EX_TOOLWINDOW",
    "WS_EX_TOPMOST",
    "apply_noactivate_exstyle",
]
