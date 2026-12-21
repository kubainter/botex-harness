"""Win32 global hotkey trigger (`HotkeyTrigger`) and wake-word slot (`WakeWordTrigger`).

Threading contract:
- `HotkeyTrigger` owns a dedicated Win32 message-loop thread for `RegisterHotKey`
  and `GetMessageW`, plus a short-lived release-polling thread (`GetAsyncKeyState`)
  because `WM_HOTKEY` only fires on key press.
- `ctypes` Win32 calls stay strictly inside their owning thread; UI updates are
  marshalled via the caller's `on_trigger` callback (which posts to a queue).
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional, Protocol

from botex.voice.types import TriggerEvent, TriggerKind

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
ERROR_HOTKEY_ALREADY_REGISTERED = 1409

DEFAULT_PTT_MODIFIERS = MOD_CONTROL | MOD_ALT | MOD_NOREPEAT
DEFAULT_PTT_VK = 0x20  # VK_SPACE (Ctrl+Alt+Space)
DEFAULT_CONFIRM_MODIFIERS = MOD_CONTROL | MOD_ALT | MOD_NOREPEAT
DEFAULT_CONFIRM_VK = 0x0D  # VK_RETURN (Ctrl+Alt+Enter)
DEFAULT_CANCEL_MODIFIERS = MOD_CONTROL | MOD_ALT | MOD_NOREPEAT
DEFAULT_CANCEL_VK = 0x1B  # VK_ESCAPE (Ctrl+Alt+Esc)
DEFAULT_DISMISS_MODIFIERS = MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT
DEFAULT_DISMISS_VK = 0x58  # 'X' (Ctrl+Shift+X)
DEFAULT_DRAWER_MODIFIERS = MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT
DEFAULT_DRAWER_VK = 0x20  # VK_SPACE (Ctrl+Shift+Space)

HOTKEY_ID_PTT = 1
HOTKEY_ID_CONFIRM = 2
HOTKEY_ID_CANCEL = 3
HOTKEY_ID_DISMISS = 4
HOTKEY_ID_DRAWER = 5

MIN_PTT_HOLD_S = 0.25


def parse_drawer_hotkey(spec: Optional[str] = None) -> Optional[HotkeyBinding]:
    """Parse ``BOTEX_EARS_DRAWER_HOTKEY`` (default ``Ctrl+Shift+Space``).

    Returns ``None`` for ``none``/``off``/``disabled``.
    """
    import os

    raw = (
        str(os.environ.get("BOTEX_EARS_DRAWER_HOTKEY", "") or "").strip()
        if spec is None
        else str(spec).strip()
    )
    if raw.lower() in ("none", "off", "disabled"):
        return None
    if not raw:
        return HotkeyBinding(
            HOTKEY_ID_DRAWER, DEFAULT_DRAWER_MODIFIERS, DEFAULT_DRAWER_VK, "Ctrl+Shift+Space"
        )
    parts = [p.strip().upper() for p in raw.split("+") if p.strip()]
    mods = MOD_NOREPEAT
    vk = 0
    for part in parts:
        if part in ("CTRL", "CONTROL"):
            mods |= MOD_CONTROL
        elif part == "SHIFT":
            mods |= MOD_SHIFT
        elif part == "ALT":
            mods |= MOD_ALT
        elif part == "WIN":
            mods |= MOD_WIN
        elif part == "SPACE":
            vk = 0x20
        elif len(part) == 1 and ("A" <= part <= "Z" or "0" <= part <= "9"):
            vk = ord(part)
    if vk == 0 or mods == MOD_NOREPEAT:
        return None
    return HotkeyBinding(HOTKEY_ID_DRAWER, mods, vk, raw)


def parse_dismiss_hotkey(spec: Optional[str] = None) -> Optional[HotkeyBinding]:
    """Parse ``BOTEX_EARS_DISMISS_HOTKEY`` (default ``Ctrl+Shift+X``).

    Returns ``None`` for ``none``/``off``/``disabled``. Refuses bare ``Esc``
    without modifiers so BoteX never steals Escape system-wide.
    """
    import os

    raw = (
        str(os.environ.get("BOTEX_EARS_DISMISS_HOTKEY", "") or "").strip()
        if spec is None
        else str(spec).strip()
    )
    if not raw:
        return HotkeyBinding(
            HOTKEY_ID_DISMISS, DEFAULT_DISMISS_MODIFIERS, DEFAULT_DISMISS_VK, "Ctrl+Shift+X"
        )
    lowered = raw.lower()
    if lowered in {"none", "off", "disabled", "0", "false"}:
        return None
    parts = [p.strip().lower() for p in raw.split("+") if p.strip()]
    if not parts:
        return None
    key_name = parts[-1]
    mods = MOD_NOREPEAT
    mod_count = 0
    for token in parts[:-1]:
        if token in {"ctrl", "control"}:
            mods |= MOD_CONTROL
            mod_count += 1
        elif token == "alt":
            mods |= MOD_ALT
            mod_count += 1
        elif token == "shift":
            mods |= MOD_SHIFT
            mod_count += 1
        elif token in {"win", "super", "meta"}:
            mods |= MOD_WIN
            mod_count += 1
    if key_name in {"esc", "escape"} and mod_count == 0:
        return None
    vk_map = {"esc": 0x1B, "escape": 0x1B, "space": 0x20, "enter": 0x0D, "return": 0x0D}
    if key_name in vk_map:
        vk = vk_map[key_name]
    elif len(key_name) == 1 and key_name.isalnum():
        vk = ord(key_name.upper())
    else:
        return None
    if mod_count == 0:
        return None
    return HotkeyBinding(HOTKEY_ID_DISMISS, mods, vk, raw)


class HotkeyRegistrationError(RuntimeError):
    """Raised when `RegisterHotKey` fails (e.g. Win32 error 1409 already registered)."""

    def __init__(self, message: str, *, error_code: int = 0) -> None:
        super().__init__(message)
        self.error_code = error_code


@dataclass(frozen=True)
class HotkeyBinding:
    hotkey_id: int
    modifiers: int
    vk_code: int
    label: str


class Win32HotkeyAPI(Protocol):
    def register_hotkey(self, hotkey_id: int, modifiers: int, vk_code: int) -> tuple[bool, int]: ...

    def unregister_hotkey(self, hotkey_id: int) -> bool: ...

    def get_async_key_state(self, vk_code: int) -> int: ...

    def get_current_thread_id(self) -> int: ...

    def post_quit(self, thread_id: int) -> bool: ...

    def poll_hotkey_id(self) -> Optional[int]: ...


class _CtypesWin32HotkeyAPI:
    """Thin ctypes wrapper around user32/kernel32 for Win32 global hotkeys."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Win32 global hotkeys require Windows")
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    def register_hotkey(self, hotkey_id: int, modifiers: int, vk_code: int) -> tuple[bool, int]:
        ctypes.set_last_error(0)
        ok = bool(self._user32.RegisterHotKey(None, hotkey_id, modifiers, vk_code))
        err = ctypes.get_last_error() if not ok else 0
        return ok, int(err)

    def unregister_hotkey(self, hotkey_id: int) -> bool:
        return bool(self._user32.UnregisterHotKey(None, hotkey_id))

    def get_async_key_state(self, vk_code: int) -> int:
        return int(self._user32.GetAsyncKeyState(vk_code))

    def get_current_thread_id(self) -> int:
        return int(self._kernel32.GetCurrentThreadId())

    def post_quit(self, thread_id: int) -> bool:
        return bool(self._user32.PostThreadMessageW(thread_id, WM_QUIT, 0, 0))

    def poll_hotkey_id(self) -> Optional[int]:
        from ctypes import wintypes

        msg = wintypes.MSG()
        ret = self._user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
        if ret <= 0:
            return None
        if msg.message == WM_HOTKEY:
            return int(msg.wParam)
        return -1


class HotkeyTrigger:
    """Win32 global Push-To-Talk + Confirm/Cancel trigger implementing `TriggerSource`."""

    def __init__(
        self,
        *,
        ptt_binding: HotkeyBinding = HotkeyBinding(
            HOTKEY_ID_PTT, DEFAULT_PTT_MODIFIERS, DEFAULT_PTT_VK, "Ctrl+Alt+Space"
        ),
        confirm_binding: HotkeyBinding = HotkeyBinding(
            HOTKEY_ID_CONFIRM, DEFAULT_CONFIRM_MODIFIERS, DEFAULT_CONFIRM_VK, "Ctrl+Alt+Enter"
        ),
        cancel_binding: HotkeyBinding = HotkeyBinding(
            HOTKEY_ID_CANCEL, DEFAULT_CANCEL_MODIFIERS, DEFAULT_CANCEL_VK, "Ctrl+Alt+Esc"
        ),
        min_hold_s: float = MIN_PTT_HOLD_S,
        release_poll_interval_s: float = 0.02,
        max_hold_s: float = 30.0,
        register_confirm: bool = False,
        win32_api: Optional[Win32HotkeyAPI] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ptt = ptt_binding
        self._confirm = confirm_binding
        self._register_confirm = bool(register_confirm)
        self._cancel = cancel_binding
        self._min_hold_s = max(0.0, float(min_hold_s))
        self._poll_interval_s = max(0.005, float(release_poll_interval_s))
        self._max_hold_s = max(1.0, float(max_hold_s))
        self._api = win32_api
        self._clock = clock

        self._on_trigger: Optional[Callable[[TriggerEvent], None]] = None
        self._stop_event = threading.Event()
        self._ready_event = threading.Event()
        self._start_error: Optional[BaseException] = None
        self._loop_thread: Optional[threading.Thread] = None
        self._loop_tid: int = 0
        self._ptt_active = threading.Lock()
        self._poll_thread: Optional[threading.Thread] = None

    def register_handlers(
        self,
        *,
        on_trigger: Callable[[TriggerEvent], None],
    ) -> None:
        self._on_trigger = on_trigger

    def _emit(self, event: TriggerEvent) -> None:
        cb = self._on_trigger
        if cb is not None:
            cb(event)

    def _get_api(self) -> Win32HotkeyAPI:
        if self._api is None:
            self._api = _CtypesWin32HotkeyAPI()
        return self._api

    def start(self) -> None:
        if self._loop_thread is not None and self._loop_thread.is_alive():
            return
        self._stop_event.clear()
        self._ready_event.clear()
        self._start_error = None
        self._loop_thread = threading.Thread(
            target=self._run_message_loop,
            name="botex-ears-hotkey-loop",
            daemon=True,
        )
        self._loop_thread.start()
        self._ready_event.wait(timeout=5.0)
        if self._start_error is not None:
            err = self._start_error
            self._start_error = None
            raise err

    def stop(self) -> None:
        self._stop_event.set()
        api = self._api
        if api is not None and self._loop_tid:
            try:
                api.post_quit(self._loop_tid)
            except Exception:
                pass
        if self._loop_thread is not None and self._loop_thread.is_alive():
            self._loop_thread.join(timeout=2.0)
        if self._poll_thread is not None and self._poll_thread.is_alive():
            self._poll_thread.join(timeout=1.0)
        self._poll_thread = None

    def _run_message_loop(self) -> None:
        registered: list[int] = []
        api: Optional[Win32HotkeyAPI] = None
        try:
            api = self._get_api()
            self._loop_tid = api.get_current_thread_id()
            bindings = (
                (self._ptt, self._confirm, self._cancel)
                if self._register_confirm
                else (self._ptt, self._cancel)
            )
            for binding in bindings:
                ok, err = api.register_hotkey(binding.hotkey_id, binding.modifiers, binding.vk_code)
                if not ok:
                    if err == ERROR_HOTKEY_ALREADY_REGISTERED:
                        raise HotkeyRegistrationError(
                            f"Hotkey {binding.label} is already registered by another app "
                            f"(Win32 error {ERROR_HOTKEY_ALREADY_REGISTERED}). "
                            "Rebind in botex-ears settings or close the conflicting app.",
                            error_code=err,
                        )
                    raise HotkeyRegistrationError(
                        f"Failed to register hotkey {binding.label} (Win32 error {err}).",
                        error_code=err,
                    )
                registered.append(binding.hotkey_id)
        except BaseException as exc:
            if api is not None:
                for hid in registered:
                    try:
                        api.unregister_hotkey(hid)
                    except Exception:
                        pass
            self._start_error = exc
            self._ready_event.set()
            return

        self._ready_event.set()
        try:
            while not self._stop_event.is_set():
                hid = api.poll_hotkey_id()
                if hid is None:
                    break
                if hid < 0:
                    continue
                self.handle_hotkey_id(hid)
        finally:
            for hid in registered:
                try:
                    api.unregister_hotkey(hid)
                except Exception:
                    pass

    def handle_hotkey_id(self, hotkey_id: int) -> None:
        """Process a received `WM_HOTKEY` id (also callable directly in tests)."""
        now = self._clock()
        if hotkey_id == self._confirm.hotkey_id:
            self._emit(TriggerEvent(kind=TriggerKind.CONFIRM, timestamp_s=now))
            return
        if hotkey_id == self._cancel.hotkey_id:
            self._emit(TriggerEvent(kind=TriggerKind.CANCEL, timestamp_s=now))
            return
        if hotkey_id == self._ptt.hotkey_id:
            if not self._ptt_active.acquire(blocking=False):
                return
            t = threading.Thread(
                target=self._poll_ptt_release,
                args=(now,),
                name="botex-ears-ptt-release",
                daemon=True,
            )
            self._poll_thread = t
            t.start()

    def _poll_ptt_release(self, pressed_at: float) -> None:
        api = self._get_api()
        emitted_press = False
        try:
            while not self._stop_event.is_set():
                elapsed = self._clock() - pressed_at
                key_down = bool(api.get_async_key_state(self._ptt.vk_code) & 0x8000)
                if not emitted_press and elapsed >= self._min_hold_s and key_down:
                    emitted_press = True
                    self._emit(
                        TriggerEvent(
                            kind=TriggerKind.PTT_PRESS,
                            timestamp_s=pressed_at,
                            hold_duration_s=elapsed,
                        )
                    )
                if not key_down or elapsed >= self._max_hold_s:
                    if emitted_press:
                        self._emit(
                            TriggerEvent(
                                kind=TriggerKind.PTT_RELEASE,
                                timestamp_s=self._clock(),
                                hold_duration_s=elapsed,
                            )
                        )
                    break
                time.sleep(self._poll_interval_s)
        finally:
            self._ptt_active.release()


class WakeWordDetectorProtocol(Protocol):
    """Pluggable local wake-word scorer (e.g. openWakeWord ONNX or test stub)."""

    def score(self, pcm_frame: Any) -> float: ...

    def reset(self) -> None: ...


class OpenWakeWordAdapter:
    """Lazy-imported optional `openwakeword` ONNX adapter.

    Never imports `openwakeword` at module import time so CI and non-wake-word
    installations stay zero-dependency.
    """

    def __init__(self, *, model_paths: Optional[list[str]] = None) -> None:
        self._model_paths = list(model_paths) if model_paths else None
        self._model: Any = None
        self._available: Optional[bool] = None
        self._last_error: str = ""

    @property
    def last_error(self) -> str:
        return self._last_error

    @classmethod
    def is_package_installed(cls) -> bool:
        try:
            import importlib.util

            return importlib.util.find_spec("openwakeword") is not None
        except Exception:
            return False

    def _ensure_model(self) -> Any:
        if self._model is not None:
            return self._model
        try:
            from openwakeword.model import Model as _OWWModel  # type: ignore[import-not-found]

            kwargs: dict[str, Any] = {}
            if self._model_paths:
                kwargs["wakeword_models"] = self._model_paths
            self._model = _OWWModel(**kwargs)
            self._available = True
            return self._model
        except Exception as exc:
            self._available = False
            self._last_error = f"{type(exc).__name__}: {exc}"
            return None

    def score(self, pcm_frame: Any) -> float:
        model = self._ensure_model()
        if model is None:
            return 0.0
        try:
            preds = model.predict(pcm_frame)
            if isinstance(preds, dict) and preds:
                return float(max(float(v) for v in preds.values()))
        except Exception as exc:
            self._last_error = f"{type(exc).__name__}: {exc}"
        return 0.0

    def reset(self) -> None:
        if self._model is not None and hasattr(self._model, "reset"):
            try:
                self._model.reset()
            except Exception:
                pass


class WakeWordTrigger:
    """Optional, opt-in local `"BoteX"` wake-word trigger (Phase 3.1 / Plan 073).

    Disabled by default (`enabled=False`) so PTT always remains the primary
    low-CPU trigger. Respects `echo_gate` (when supplied) so TTS playback cannot
    self-trigger wake-word detection without explicit headphone/AEC mode.
    """

    def __init__(
        self,
        phrase: str = "BoteX",
        *,
        enabled: bool = False,
        threshold: float = 0.55,
        cooldown_s: float = 1.5,
        detector: Optional[WakeWordDetectorProtocol] = None,
        echo_gate: Any = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.phrase = (phrase or "BoteX").strip() or "BoteX"
        self._enabled = bool(enabled)
        self._threshold = max(0.05, min(0.99, float(threshold)))
        self._cooldown_s = max(0.2, float(cooldown_s))
        self._detector: Optional[WakeWordDetectorProtocol] = detector
        self._echo_gate = echo_gate
        self._clock = clock
        self._on_trigger: Optional[Callable[[TriggerEvent], None]] = None
        self._running = False
        self._last_trigger_ts: float = -1e9
        self._suppressed_by_echo_gate: int = 0
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def suppressed_by_echo_gate(self) -> int:
        with self._lock:
            return self._suppressed_by_echo_gate

    def register_handlers(
        self,
        *,
        on_trigger: Callable[[TriggerEvent], None],
    ) -> None:
        self._on_trigger = on_trigger

    def start(self) -> bool:
        """Start wake-word listener when opt-in enabled and a detector is available."""
        with self._lock:
            if not self._enabled:
                self._running = False
                return False
            if self._detector is None:
                if not OpenWakeWordAdapter.is_package_installed():
                    self._running = False
                    return False
                self._detector = OpenWakeWordAdapter()
            self._running = True
            return True

    def stop(self) -> None:
        with self._lock:
            self._running = False
            det = self._detector
        if det is not None:
            try:
                det.reset()
            except Exception:
                pass

    def process_audio_frame(self, pcm_frame: Any) -> bool:
        """Score one audio frame; emit `TriggerKind.WAKE_WORD` on gated hit."""
        with self._lock:
            if not self._enabled or not self._running or self._detector is None:
                return False
            detector = self._detector

        if self._echo_gate is not None and not self._echo_gate.allow_mic_capture():
            with self._lock:
                self._suppressed_by_echo_gate += 1
            return False

        now = self._clock()
        with self._lock:
            if (now - self._last_trigger_ts) < self._cooldown_s:
                return False

        try:
            score = float(detector.score(pcm_frame))
        except Exception:
            return False
        if score < self._threshold:
            return False

        with self._lock:
            self._last_trigger_ts = now
        cb = self._on_trigger
        if cb is not None:
            cb(
                TriggerEvent(
                    kind=TriggerKind.WAKE_WORD,
                    timestamp_s=now,
                    detail=f"{self.phrase}:{score:.2f}",
                )
            )
        return True


__all__ = [
    "DEFAULT_CANCEL_MODIFIERS",
    "DEFAULT_CANCEL_VK",
    "DEFAULT_CONFIRM_MODIFIERS",
    "DEFAULT_CONFIRM_VK",
    "DEFAULT_PTT_MODIFIERS",
    "DEFAULT_PTT_VK",
    "ERROR_HOTKEY_ALREADY_REGISTERED",
    "HOTKEY_ID_CANCEL",
    "HOTKEY_ID_CONFIRM",
    "HOTKEY_ID_PTT",
    "HotkeyBinding",
    "HotkeyRegistrationError",
    "HotkeyTrigger",
    "MIN_PTT_HOLD_S",
    "OpenWakeWordAdapter",
    "WakeWordDetectorProtocol",
    "WakeWordTrigger",
    "Win32HotkeyAPI",
]
