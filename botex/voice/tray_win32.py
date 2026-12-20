"""Windows 11 System Tray icon (`Shell_NotifyIconW`) on a dedicated Win32 message thread."""

from __future__ import annotations

import atexit
import ctypes
import sys
import threading
from dataclasses import dataclass
from typing import Callable, Optional, Protocol

from botex.voice.audio_devices import (
    AudioDeviceInfo,
    clean_device_text,
    device_label_for_selection,
    is_default_selection,
    query_audio_devices,
)
from botex.voice.types import ActivationMode

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004

MENU_ID_QUICK_SETTINGS = 1000
MENU_ID_MODE_PTT = 1001
MENU_ID_MODE_WAKE_SOON = 1002
MENU_ID_MODE_MUTED = 1003
MENU_ID_DAEMON_STATUS = 1004
MENU_ID_QUIT = 1005
MENU_ID_SWARM_WATCH_DND = 1006
MENU_ID_SWARM_WATCH_PRIVACY = 1007
MENU_ID_HEADPHONE_MODE = 1008
MENU_ID_MULTI_TURN = 1009

MENU_ID_AUDIO_INPUT_SUBMENU = 1999
MENU_ID_AUDIO_INPUT_DEFAULT = 2000
MENU_ID_AUDIO_INPUT_DEVICE_BASE = 2001
MENU_ID_AUDIO_OUTPUT_SUBMENU = 3999
MENU_ID_AUDIO_OUTPUT_DEFAULT = 4000
MENU_ID_AUDIO_OUTPUT_DEVICE_BASE = 4001
MENU_ID_AUDIO_OUTPUT_SAPI_NOTE = 5999
MAX_AUDIO_MENU_DEVICES = 32

_MF_GRAYED = 0x0001
_MF_CHECKED = 0x0008
_MF_POPUP = 0x0010
_MF_SEPARATOR = 0x0800


@dataclass(frozen=True)
class TrayMenuItem:
    item_id: int
    label: str
    enabled: bool = True
    checked: bool = False
    children: tuple["TrayMenuItem", ...] = ()
    separator: bool = False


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
    """Windows 11 `Shell_NotifyIconW` backend with dedicated message-pump thread & popup menu."""

    def __init__(
        self,
        *,
        menu_provider: Optional[Callable[[], list[TrayMenuItem]]] = None,
        on_menu_command: Optional[Callable[[int], bool]] = None,
        on_left_click: Optional[Callable[[], None]] = None,
    ) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Win32 System Tray requires Windows")
        from ctypes import wintypes

        self._menu_provider = menu_provider
        self._on_menu_command = on_menu_command
        self._on_left_click = on_left_click
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)

        lresult_t = ctypes.c_ssize_t
        wparam_t = ctypes.c_size_t
        lparam_t = ctypes.c_ssize_t
        self._wndproc_t = ctypes.WINFUNCTYPE(
            lresult_t, wintypes.HWND, wintypes.UINT, wparam_t, lparam_t
        )

        self._kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        self._kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        self._user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wparam_t, lparam_t]
        self._user32.DefWindowProcW.restype = lresult_t
        self._user32.RegisterClassExW.restype = wintypes.ATOM
        self._user32.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
        self._user32.LoadIconW.restype = wintypes.HICON
        self._user32.LoadImageW.argtypes = [
            wintypes.HINSTANCE,
            wintypes.LPCWSTR,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        self._user32.LoadImageW.restype = wintypes.HICON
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
        self._user32.CreatePopupMenu.restype = wintypes.HMENU
        self._user32.DestroyMenu.argtypes = [wintypes.HMENU]
        self._user32.AppendMenuW.argtypes = [
            wintypes.HMENU,
            wintypes.UINT,
            ctypes.c_size_t,
            wintypes.LPCWSTR,
        ]
        self._user32.TrackPopupMenu.argtypes = [
            wintypes.HMENU,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            wintypes.LPVOID,
        ]
        self._user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        self._user32.GetCursorPos.argtypes = [wintypes.LPVOID]
        self._user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wparam_t, lparam_t]
        self._user32.PostQuitMessage.argtypes = [ctypes.c_int]
        self._shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, wintypes.LPVOID]
        self._shell32.Shell_NotifyIconW.restype = wintypes.BOOL

        self._hwnd = 0
        self._uid = 1
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._wnd_proc_ref = None

    def _load_tray_icon(self) -> int:
        from pathlib import Path

        repo_root = Path(__file__).resolve().parents[2]
        ico_path = repo_root / "web" / "public" / "favicon.ico"
        if ico_path.is_file():
            # IMAGE_ICON (1), LR_LOADFROMFILE (0x10) | LR_DEFAULTSIZE (0x40)
            hicon = self._user32.LoadImageW(None, str(ico_path), 1, 0, 0, 0x50)
            if hicon:
                return int(hicon)
        return int(self._user32.LoadIconW(None, 32512) or 0)  # IDI_APPLICATION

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
        nid.hIcon = self._load_tray_icon()
        nid.szTip = str(tooltip or "BoteX Ears")[:127]
        return nid

    def _append_items(
        self, menu: int, items: list[TrayMenuItem] | tuple[TrayMenuItem, ...]
    ) -> None:
        for item in items:
            if item.separator:
                self._user32.AppendMenuW(menu, _MF_SEPARATOR, 0, None)
                continue
            flags = 0
            if not item.enabled:
                flags |= _MF_GRAYED
            if item.checked:
                flags |= _MF_CHECKED
            if item.children:
                submenu = self._user32.CreatePopupMenu()
                if not submenu:
                    continue
                attached = False
                try:
                    self._append_items(submenu, item.children)
                    attached = bool(
                        self._user32.AppendMenuW(menu, flags | _MF_POPUP, submenu, str(item.label))
                    )
                finally:
                    if not attached:
                        self._user32.DestroyMenu(submenu)
                continue
            self._user32.AppendMenuW(menu, flags, int(item.item_id), str(item.label))

    def _show_popup_menu(self, hwnd: int) -> None:
        from ctypes import wintypes

        if self._menu_provider is None:
            return
        items = self._menu_provider()
        self._user32.SetForegroundWindow(hwnd)
        menu = self._user32.CreatePopupMenu()
        if not menu:
            return
        try:
            self._append_items(menu, items)
            pt = wintypes.POINT()
            self._user32.GetCursorPos(ctypes.byref(pt))
            # TPM_RETURNCMD (0x0100) | TPM_NONOTIFY (0x0080)
            cmd = int(self._user32.TrackPopupMenu(menu, 0x0180, pt.x, pt.y, 0, hwnd, None))
        finally:
            self._user32.DestroyMenu(menu)
        if cmd and self._on_menu_command is not None:
            self._on_menu_command(cmd)

    def _run_message_loop(self, initial_tooltip: str) -> None:
        from ctypes import wintypes

        class WNDCLASSEXW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.UINT),
                ("style", wintypes.UINT),
                ("lpfnWndProc", self._wndproc_t),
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

        def _wnd_proc(hwnd, msg, wp, lp):
            if msg == 0x8001 and lp == 0x0202:  # WM_TRAY + WM_LBUTTONUP
                if self._on_left_click is not None:
                    self._on_left_click()
                return 0
            if msg == 0x8001 and lp == 0x0205:  # WM_TRAY + WM_RBUTTONUP
                self._show_popup_menu(hwnd)
                return 0
            if msg == 0x0010:  # WM_CLOSE
                self._user32.DestroyWindow(hwnd)
                return 0
            if msg == 0x0002:  # WM_DESTROY
                self._user32.PostQuitMessage(0)
                return 0
            return self._user32.DefWindowProcW(hwnd, msg, wp, lp)

        self._wnd_proc_ref = self._wndproc_t(_wnd_proc)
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
        if self._hwnd:
            nid = self._build_nid(initial_tooltip)
            self._shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))
        self._ready.set()

        msg = wintypes.MSG()
        while self._hwnd and self._user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            self._user32.TranslateMessage(ctypes.byref(msg))
            self._user32.DispatchMessageW(ctypes.byref(msg))

        if self._hwnd:
            nid = self._build_nid("")
            self._shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
            self._hwnd = 0

    def add_icon(self, tooltip: str) -> None:
        if self._thread is not None and self._thread.is_alive():
            self.update_tooltip(tooltip)
            return
        self._ready.clear()
        self._thread = threading.Thread(
            target=self._run_message_loop,
            args=(tooltip,),
            name="botex-ears-tray-loop",
            daemon=True,
        )
        self._thread.start()
        self._ready.wait(timeout=2.0)

    def update_tooltip(self, tooltip: str) -> None:
        if not self._hwnd:
            return
        nid = self._build_nid(tooltip)
        self._shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def remove_icon(self) -> None:
        hwnd = self._hwnd
        if hwnd:
            nid = self._build_nid("")
            self._shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
            self._user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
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
        on_audio_input_change: Optional[Callable[[str], None]] = None,
        on_audio_output_change: Optional[Callable[[str], None]] = None,
        on_open_quick_settings: Optional[Callable[[], None]] = None,
        audio_input_provider: Optional[Callable[[], list[AudioDeviceInfo]]] = None,
        audio_output_provider: Optional[Callable[[], list[AudioDeviceInfo]]] = None,
        audio_input_device: str = "",
        audio_output_device: str = "",
        backend: Optional[TrayBackend] = None,
    ) -> None:
        self._on_mode_change = on_mode_change
        self._on_daemon_status = on_daemon_status
        self._on_quit = on_quit
        self._on_dnd_toggle = on_dnd_toggle
        self._on_privacy_toggle = on_privacy_toggle
        self._on_headphone_toggle = on_headphone_toggle
        self._on_multi_turn_toggle = on_multi_turn_toggle
        self._on_audio_input_change = on_audio_input_change
        self._on_audio_output_change = on_audio_output_change
        self._on_open_quick_settings = on_open_quick_settings
        self._audio_input_provider = audio_input_provider or (lambda: query_audio_devices("input"))
        self._audio_output_provider = audio_output_provider or (
            lambda: query_audio_devices("output")
        )
        self._backend = backend
        self._lock = threading.Lock()
        self._mode: ActivationMode = ActivationMode.PTT
        self._daemon_connected: bool = False
        self._dnd: bool = False
        self._bystander_privacy: bool = False
        self._headphone_mode: bool = False
        self._multi_turn_enabled: bool = False
        self._audio_input_device: str = clean_device_text(audio_input_device)
        self._audio_output_device: str = clean_device_text(audio_output_device)
        self._input_command_map: dict[int, str] = {}
        self._output_command_map: dict[int, str] = {}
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
    def audio_input_device(self) -> str:
        with self._lock:
            return self._audio_input_device

    @property
    def audio_output_device(self) -> str:
        with self._lock:
            return self._audio_output_device

    def set_audio_input_device(self, selection: str) -> None:
        with self._lock:
            self._audio_input_device = clean_device_text(selection)

    def set_audio_output_device(self, selection: str) -> None:
        with self._lock:
            self._audio_output_device = clean_device_text(selection)

    def _safe_query_devices(
        self,
        provider: Callable[[], list[AudioDeviceInfo]],
    ) -> list[AudioDeviceInfo]:
        try:
            items = list(provider() or [])
        except Exception:
            return []
        return items[:MAX_AUDIO_MENU_DEVICES]

    @staticmethod
    def _build_audio_submenu(
        *,
        direction: str,
        devices: list[AudioDeviceInfo],
        selected_key: str,
    ) -> tuple[tuple[TrayMenuItem, ...], dict[int, str]]:
        is_input = direction == "input"
        default_id = MENU_ID_AUDIO_INPUT_DEFAULT if is_input else MENU_ID_AUDIO_OUTPUT_DEFAULT
        base_id = MENU_ID_AUDIO_INPUT_DEVICE_BASE if is_input else MENU_ID_AUDIO_OUTPUT_DEVICE_BASE
        cmd_map: dict[int, str] = {default_id: ""}
        children: list[TrayMenuItem] = [
            TrayMenuItem(
                default_id,
                "System default",
                enabled=True,
                checked=is_default_selection(selected_key),
            )
        ]
        for pos, dev in enumerate(devices):
            cmd_id = base_id + pos
            key = dev.selection_key
            cmd_map[cmd_id] = key
            label = clean_device_text(dev.name, max_len=42) or key
            is_os_default = dev.is_default_input if is_input else dev.is_default_output
            if is_os_default:
                label = f"{label} (default)"
            children.append(
                TrayMenuItem(
                    cmd_id,
                    label,
                    enabled=True,
                    checked=(
                        not is_default_selection(selected_key)
                        and dev.matches_selection(selected_key)
                    ),
                )
            )
        if not is_input:
            children.append(
                TrayMenuItem(
                    MENU_ID_AUDIO_OUTPUT_SAPI_NOTE,
                    "SAPI5 fallback uses Windows default",
                    enabled=False,
                    checked=False,
                )
            )
        return tuple(children), cmd_map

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
            input_sel = self._audio_input_device
            output_sel = self._audio_output_device
        in_devices = self._safe_query_devices(self._audio_input_provider)
        out_devices = self._safe_query_devices(self._audio_output_provider)
        in_children, in_map = self._build_audio_submenu(
            direction="input",
            devices=in_devices,
            selected_key=input_sel,
        )
        out_children, out_map = self._build_audio_submenu(
            direction="output",
            devices=out_devices,
            selected_key=output_sel,
        )
        with self._lock:
            self._input_command_map = in_map
            self._output_command_map = out_map
        input_label = f"Audio Input: {device_label_for_selection(input_sel)}"
        output_label = f"Audio Output: {device_label_for_selection(output_sel)}"
        items: list[TrayMenuItem] = []
        if self._on_open_quick_settings is not None:
            items.append(TrayMenuItem(MENU_ID_QUICK_SETTINGS, "Quick Settings\u2026", enabled=True))
            items.append(TrayMenuItem(0, "", enabled=False, separator=True))
        items.extend(
            [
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
                    MENU_ID_AUDIO_INPUT_SUBMENU,
                    input_label,
                    enabled=True,
                    children=in_children,
                ),
                TrayMenuItem(
                    MENU_ID_AUDIO_OUTPUT_SUBMENU,
                    output_label,
                    enabled=True,
                    children=out_children,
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
        )
        return items

    def _handle_left_click(self) -> None:
        if self._on_open_quick_settings is not None:
            self._on_open_quick_settings()

    def _get_backend(self) -> TrayBackend:
        if self._backend is None:
            if sys.platform == "win32":
                self._backend = _Win32ShellNotifyBackend(
                    menu_provider=self.build_menu,
                    on_menu_command=self.handle_menu_command,
                    on_left_click=self._handle_left_click,
                )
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
        if item_id == MENU_ID_QUICK_SETTINGS:
            if self._on_open_quick_settings is not None:
                self._on_open_quick_settings()
                return True
            return False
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
        if item_id == MENU_ID_AUDIO_OUTPUT_SAPI_NOTE:
            return False
        with self._lock:
            input_sel = self._input_command_map.get(item_id)
            output_sel = self._output_command_map.get(item_id)
        if input_sel is not None:
            with self._lock:
                self._audio_input_device = input_sel
            if self._on_audio_input_change is not None:
                self._on_audio_input_change(input_sel)
            return True
        if output_sel is not None:
            with self._lock:
                self._audio_output_device = output_sel
            if self._on_audio_output_change is not None:
                self._on_audio_output_change(output_sel)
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
