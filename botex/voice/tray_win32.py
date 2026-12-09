"""Windows 11 System Tray icon (`Shell_NotifyIconW`) on a dedicated Win32 message thread."""

from __future__ import annotations

import atexit
import ctypes
import sys
import threading
from dataclasses import dataclass
from typing import Callable, Optional, Protocol

from botex.voice.types import ActivationMode

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004

MENU_ID_MODE_PTT = 1001
MENU_ID_MODE_WAKE_SOON = 1002
MENU_ID_MODE_MUTED = 1003
MENU_ID_DAEMON_STATUS = 1004
MENU_ID_QUIT = 1005
MENU_ID_SWARM_WATCH_DND = 1006
MENU_ID_SWARM_WATCH_PRIVACY = 1007
MENU_ID_HEADPHONE_MODE = 1008
MENU_ID_MULTI_TURN = 1009


@dataclass(frozen=True)
class TrayMenuItem:
    item_id: int
    label: str
    enabled: bool = True
    checked: bool = False


class TrayBackend(Protocol):
    def add_icon(self, tooltip: str) -> None: ...

    def update_tooltip(self, tooltip: str) -> None: ...

    def remove_icon(self) -> None: ...


class _NoopTrayBackend:
    def __init__(self) -> None:
        self.added = False
        self.removed = False
        self.tooltips: list[str] = []

    def add_icon(self, tooltip: str) -> None:
        self.added = True
        self.tooltips.append(tooltip)

    def update_tooltip(self, tooltip: str) -> None:
        self.tooltips.append(tooltip)

    def remove_icon(self) -> None:
        self.removed = True


class _Win32ShellNotifyBackend:
    """Minimal `Shell_NotifyIconW` backend for Windows 11 (RegisterClassExW + WNDPROC)."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Win32 System Tray requires Windows")
        from ctypes import wintypes

        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)

        lresult_t = ctypes.c_ssize_t
        wparam_t = ctypes.c_size_t
        lparam_t = ctypes.c_ssize_t
        wndproc_t = ctypes.WINFUNCTYPE(lresult_t, wintypes.HWND, wintypes.UINT, wparam_t, lparam_t)

        self._kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        self._kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        self._user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wparam_t, lparam_t]
        self._user32.DefWindowProcW.restype = lresult_t
        self._user32.RegisterClassExW.restype = wintypes.ATOM
        self._user32.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
        self._user32.LoadIconW.restype = wintypes.HICON
        self._user32.CreateWindowExW.argtypes = [
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            wintypes.HMENU,
            wintypes.HINSTANCE,
            wintypes.LPVOID,
        ]
        self._user32.CreateWindowExW.restype = wintypes.HWND
        self._user32.DestroyWindow.argtypes = [wintypes.HWND]
        self._user32.DestroyWindow.restype = wintypes.BOOL
        self._shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, wintypes.LPVOID]
        self._shell32.Shell_NotifyIconW.restype = wintypes.BOOL

        class WNDCLASSEXW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.UINT),
                ("style", wintypes.UINT),
                ("lpfnWndProc", wndproc_t),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR),
                ("hIconSm", wintypes.HICON),
            ]

        self._wnd_proc_ref = wndproc_t(
            lambda hwnd, msg, wp, lp: self._user32.DefWindowProcW(hwnd, msg, wp, lp)
        )
        hinst = self._kernel32.GetModuleHandleW(None)
        class_name = f"BoteXEarsTray_{id(self)}"
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wnd_proc_ref
        wc.hInstance = hinst
        wc.lpszClassName = class_name
        self._user32.RegisterClassExW(ctypes.byref(wc))
        self._hwnd = self._user32.CreateWindowExW(
            0, class_name, "BoteX Ears", 0, 0, 0, 0, 0, None, None, hinst, None
        )
        self._uid = 1

    def _build_nid(self, tooltip: str):
        from ctypes import wintypes

        class NOTIFYICONDATAW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("hWnd", wintypes.HWND),
                ("uID", wintypes.UINT),
                ("uFlags", wintypes.UINT),
                ("uCallbackMessage", wintypes.UINT),
                ("hIcon", wintypes.HICON),
                ("szTip", wintypes.WCHAR * 128),
                ("dwState", wintypes.DWORD),
                ("dwStateMask", wintypes.DWORD),
                ("szInfo", wintypes.WCHAR * 256),
                ("uVersion", wintypes.UINT),
                ("szInfoTitle", wintypes.WCHAR * 64),
                ("dwInfoFlags", wintypes.DWORD),
                ("guidItem", ctypes.c_byte * 16),
                ("hBalloonIcon", wintypes.HICON),
            ]

        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = self._uid
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = 0x8001  # WM_APP + 1
        nid.hIcon = self._user32.LoadIconW(None, 32512)  # IDI_APPLICATION
        nid.szTip = str(tooltip or "BoteX Ears")[:127]
        return nid

    def add_icon(self, tooltip: str) -> None:
        nid = self._build_nid(tooltip)
        self._shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))

    def update_tooltip(self, tooltip: str) -> None:
        nid = self._build_nid(tooltip)
        self._shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def remove_icon(self) -> None:
        nid = self._build_nid("")
        self._shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
        if self._hwnd:
            self._user32.DestroyWindow(self._hwnd)
            self._hwnd = 0


class Win32TrayController:
    """Manages tray tooltip state, mode toggles, and context-menu commands."""

    def __init__(
        self,
        *,
        on_mode_change: Optional[Callable[[ActivationMode], None]] = None,
        on_daemon_status: Optional[Callable[[], None]] = None,
        on_quit: Optional[Callable[[], None]] = None,
        on_dnd_toggle: Optional[Callable[[bool], None]] = None,
        on_privacy_toggle: Optional[Callable[[bool], None]] = None,
        on_headphone_toggle: Optional[Callable[[bool], None]] = None,
        on_multi_turn_toggle: Optional[Callable[[bool], None]] = None,
        backend: Optional[TrayBackend] = None,
    ) -> None:
        self._on_mode_change = on_mode_change
        self._on_daemon_status = on_daemon_status
        self._on_quit = on_quit
        self._on_dnd_toggle = on_dnd_toggle
        self._on_privacy_toggle = on_privacy_toggle
        self._on_headphone_toggle = on_headphone_toggle
        self._on_multi_turn_toggle = on_multi_turn_toggle
        self._backend = backend
        self._lock = threading.Lock()
        self._mode: ActivationMode = ActivationMode.PTT
        self._daemon_connected: bool = False
        self._dnd: bool = False
        self._bystander_privacy: bool = False
        self._headphone_mode: bool = False
        self._multi_turn_enabled: bool = False
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def dnd(self) -> bool:
        with self._lock:
            return self._dnd

    @property
    def bystander_privacy(self) -> bool:
        with self._lock:
            return self._bystander_privacy

    @property
    def headphone_mode(self) -> bool:
        with self._lock:
            return self._headphone_mode

    @property
    def multi_turn_enabled(self) -> bool:
        with self._lock:
            return self._multi_turn_enabled

    def set_dnd(self, enabled: bool) -> None:
        with self._lock:
            self._dnd = bool(enabled)

    def set_bystander_privacy(self, enabled: bool) -> None:
        with self._lock:
            self._bystander_privacy = bool(enabled)

    def set_headphone_mode(self, enabled: bool) -> None:
        with self._lock:
            self._headphone_mode = bool(enabled)

    def set_multi_turn_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._multi_turn_enabled = bool(enabled)

    @property
    def mode(self) -> ActivationMode:
        with self._lock:
            return self._mode

    @property
    def daemon_connected(self) -> bool:
        with self._lock:
            return self._daemon_connected

    def current_tooltip(self) -> str:
        with self._lock:
            if self._mode == ActivationMode.MUTED:
                return "BoteX Ears — Muted"
            if self._daemon_connected:
                return "BoteX Ears — Connected"
            return "BoteX Ears — Daemon Offline"

    def build_menu(self) -> list[TrayMenuItem]:
        with self._lock:
            mode = self._mode
            connected = self._daemon_connected
            dnd = self._dnd
            privacy = self._bystander_privacy
            headphone = self._headphone_mode
            multi_turn = self._multi_turn_enabled
        return [
            TrayMenuItem(
                MENU_ID_MODE_PTT,
                "Mode: Push-To-Talk (Ctrl+Alt+Space)",
                enabled=True,
                checked=(mode == ActivationMode.PTT),
            ),
            TrayMenuItem(
                MENU_ID_MODE_WAKE_SOON,
                "Mode: Wake-Word 'BoteX' (Opt-In)",
                enabled=False,
                checked=False,
            ),
            TrayMenuItem(
                MENU_ID_MODE_MUTED,
                "Mode: Muted",
                enabled=True,
                checked=(mode == ActivationMode.MUTED),
            ),
            TrayMenuItem(
                MENU_ID_HEADPHONE_MODE,
                "Duplex: Headphone Mode (Echo-Gate Bypass)",
                enabled=True,
                checked=headphone,
            ),
            TrayMenuItem(
                MENU_ID_MULTI_TURN,
                "Duplex: Multi-Turn Follow-Up Window",
                enabled=True,
                checked=multi_turn,
            ),
            TrayMenuItem(
                MENU_ID_SWARM_WATCH_DND,
                "Swarm Watch: Do Not Disturb",
                enabled=True,
                checked=dnd,
            ),
            TrayMenuItem(
                MENU_ID_SWARM_WATCH_PRIVACY,
                "Swarm Watch: Bystander Privacy",
                enabled=True,
                checked=privacy,
            ),
            TrayMenuItem(
                MENU_ID_DAEMON_STATUS,
                f"Daemon Status: {'Connected' if connected else 'Offline'}",
                enabled=True,
            ),
            TrayMenuItem(MENU_ID_QUIT, "Quit", enabled=True),
        ]

    def _get_backend(self) -> TrayBackend:
        if self._backend is None:
            if sys.platform == "win32":
                self._backend = _Win32ShellNotifyBackend()
            else:
                self._backend = _NoopTrayBackend()
        return self._backend

    def set_daemon_connected(self, connected: bool) -> None:
        with self._lock:
            self._daemon_connected = bool(connected)
        tip = self.current_tooltip()
        if self._backend is not None:
            self._backend.update_tooltip(tip)

    def handle_menu_command(self, item_id: int) -> bool:
        if item_id == MENU_ID_MODE_WAKE_SOON:
            return False
        if item_id == MENU_ID_MODE_PTT:
            with self._lock:
                self._mode = ActivationMode.PTT
            if self._backend is not None:
                self._backend.update_tooltip(self.current_tooltip())
            if self._on_mode_change is not None:
                self._on_mode_change(ActivationMode.PTT)
            return True
        if item_id == MENU_ID_MODE_MUTED:
            with self._lock:
                self._mode = ActivationMode.MUTED
            if self._backend is not None:
                self._backend.update_tooltip(self.current_tooltip())
            if self._on_mode_change is not None:
                self._on_mode_change(ActivationMode.MUTED)
            return True
        if item_id == MENU_ID_SWARM_WATCH_DND:
            with self._lock:
                self._dnd = not self._dnd
                new_val = self._dnd
            if self._on_dnd_toggle is not None:
                self._on_dnd_toggle(new_val)
            return True
        if item_id == MENU_ID_SWARM_WATCH_PRIVACY:
            with self._lock:
                self._bystander_privacy = not self._bystander_privacy
                new_val = self._bystander_privacy
            if self._on_privacy_toggle is not None:
                self._on_privacy_toggle(new_val)
            return True
        if item_id == MENU_ID_HEADPHONE_MODE:
            with self._lock:
                self._headphone_mode = not self._headphone_mode
                new_val = self._headphone_mode
            if self._on_headphone_toggle is not None:
                self._on_headphone_toggle(new_val)
            return True
        if item_id == MENU_ID_MULTI_TURN:
            with self._lock:
                self._multi_turn_enabled = not self._multi_turn_enabled
                new_val = self._multi_turn_enabled
            if self._on_multi_turn_toggle is not None:
                self._on_multi_turn_toggle(new_val)
            return True
        if item_id == MENU_ID_DAEMON_STATUS:
            if self._on_daemon_status is not None:
                self._on_daemon_status()
            return True
        if item_id == MENU_ID_QUIT:
            if self._on_quit is not None:
                self._on_quit()
            return True
        return False

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="botex-ears-tray-loop",
            daemon=True,
        )
        self._thread.start()
        atexit.register(self.stop)

    def _run_loop(self) -> None:
        backend = self._get_backend()
        backend.add_icon(self.current_tooltip())
        try:
            self._stop_event.wait()
        finally:
            backend.remove_icon()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)


__all__ = [
    "MENU_ID_DAEMON_STATUS",
    "MENU_ID_HEADPHONE_MODE",
    "MENU_ID_MODE_MUTED",
    "MENU_ID_MODE_PTT",
    "MENU_ID_MODE_WAKE_SOON",
    "MENU_ID_MULTI_TURN",
    "MENU_ID_QUIT",
    "MENU_ID_SWARM_WATCH_DND",
    "MENU_ID_SWARM_WATCH_PRIVACY",
    "TrayBackend",
    "TrayMenuItem",
    "Win32TrayController",
]
