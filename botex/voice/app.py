"""Main controller and `--doctor` probe for `botex ears` (Windows 11 voice assistant)."""

from __future__ import annotations

import ctypes
import json
import logging
import os
import secrets
import shutil
import sys
import threading
import time
from datetime import date, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from botex.edge.runner import default_swarm_home
from botex.server.config import load_config, set_local_config
from botex.voice import check_voice_environment, require_voice_environment
from botex.voice.audio_devices import (
    clean_device_text,
    is_default_selection,
    query_audio_devices,
    resolve_audio_device,
)
from botex.voice.capture import MicrophoneRecorder, compute_rms_level, preprocess_audio_for_stt
from botex.voice.earcons import EarconPlayer, earcons_enabled_from_env
from botex.voice.intent_router import (
    DEFERRED_QUEUE_FILENAME,
    DispatchOutcome,
    LocalDeferredQueue,
    VoiceIntentRouter,
    check_host_resources,
    discover_edge_daemon,
    localize_status_pl,
)
from botex.voice.morning_digest import (
    MorningDigestResult,
    compile_morning_digest,
    should_fire_scheduled_digest,
)
from botex.voice.osd_tk import TransientOSD, sticky_char_threshold_from_env
from botex.voice.osd_webview import (
    WebViewOSD,
    create_osd,
    normalize_osd_backend,
    probe_webview2_environment,
)
from botex.voice.quick_settings_webview import QuickSettingsPopover
from botex.voice.stt import STTConfig, WhisperSTT, normalize_stt_languages
from botex.voice.tray_win32 import Win32TrayController
from botex.voice.triggers import HotkeyRegistrationError, HotkeyTrigger
from botex.voice.tts_win32 import Win32SapiTTS
from botex.voice.types import (
    ActivationMode,
    Intent,
    IntentKind,
    OSDContractCard,
    STTResult,
    TriggerEvent,
    TriggerKind,
    TriggerSource,
    TTSProtocol,
    VoiceEventName,
    WorkOrderDraft,
)

try:
    from botex.voice.tts_piper import (
        DEFAULT_PIPER_VOICE,
        HybridVoiceTTS,
        probe_piper_environment,
    )
except ImportError:
    DEFAULT_PIPER_VOICE = "pl_PL-gosia-medium"
    HybridVoiceTTS = None
    probe_piper_environment = None

log = logging.getLogger(__name__)

_STT_REJECTION_HINTS = {
    "low_logprob": "speech was too unclear; move closer to the mic or reduce background noise",
    "no_speech_prob": "mostly silence detected; check the microphone",
    "empty_transcript": "no usable speech transcript was produced",
    "empty_audio": "no microphone samples were captured",
}


def configure_voice_logging(log_dir: Optional[Path] = None) -> Optional[Path]:
    """Attach a compact rotating local log without recording speech or transcripts."""
    try:
        target_dir = Path(log_dir) if log_dir is not None else Path.home() / ".botex" / "logs"
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / "botex-ears.log"
        logger = logging.getLogger("botex.voice")
        target_abs = str(target.resolve())
        for handler in logger.handlers:
            if (
                isinstance(handler, RotatingFileHandler)
                and str(Path(getattr(handler, "baseFilename", "")).resolve()) == target_abs
            ):
                return target
        handler = RotatingFileHandler(
            target,
            maxBytes=512 * 1024,
            backupCount=2,
            encoding="utf-8",
        )
        handler.setLevel(logging.INFO)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logger.addHandler(handler)
        if logger.level == logging.NOTSET or logger.level > logging.INFO:
            logger.setLevel(logging.INFO)
        return target
    except Exception:
        return None


def get_foreground_window_title() -> str:
    """Read active Win32 foreground window title without stealing focus."""
    if sys.platform != "win32":
        return ""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ""
        length = int(user32.GetWindowTextLengthW(hwnd))
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(min(length + 1, 256))
        user32.GetWindowTextW(hwnd, buf, len(buf))
        return str(buf.value or "").strip()
    except Exception:
        return ""


def _build_default_tts(
    *,
    backend: str,
    voice: str,
    model_path: Optional[str],
    output_device: Optional[int | str] = None,
) -> Optional[TTSProtocol]:
    """Prefer local-only piper when importable; SAPI5 remains the offline fallback."""
    if HybridVoiceTTS is not None:
        try:
            return HybridVoiceTTS(
                backend=backend,
                voice=voice,
                model_path=model_path,
                output_device=output_device,
            )
        except Exception:
            pass
    return Win32SapiTTS()


def _read_local_bot_slugs(swarm_home: Optional[Path] = None) -> list[str]:
    home = Path(swarm_home) if swarm_home is not None else default_swarm_home()
    briefs_dir = home / "bot_briefs"
    if not briefs_dir.is_dir():
        return []
    return sorted(p.stem for p in briefs_dir.glob("*.md") if p.is_file())


class BotexEarsApp:
    """Coordinates trigger -> capture -> STT -> intent router -> OSD/TTS/Tray."""

    def __init__(
        self,
        *,
        trigger: Optional[TriggerSource] = None,
        recorder: Optional[MicrophoneRecorder] = None,
        stt: Optional[WhisperSTT] = None,
        router: Optional[VoiceIntentRouter] = None,
        osd: Optional[TransientOSD | WebViewOSD] = None,
        tts: Optional[TTSProtocol] = None,
        tray: Optional[Win32TrayController] = None,
        foreground_title_fn: Callable[[], str] = get_foreground_window_title,
        workspace_id: str = "",
        workspace_is_git: Optional[bool] = None,
        swarm_home: Optional[Path] = None,
        tts_backend: str = "auto",
        tts_voice: str = DEFAULT_PIPER_VOICE,
        piper_model_path: Optional[str] = None,
        audio_input_device: str = "",
        audio_output_device: str = "",
        osd_backend: Optional[str] = None,
        earcons: Optional[EarconPlayer] = None,
        swarm_watch_policy: Optional[Any] = None,
        pwa_base_url: str = "",
        open_url_fn: Optional[Callable[[str], None]] = None,
        duplex_policy: Optional[Any] = None,
        wake_word_trigger: Optional[Any] = None,
    ) -> None:
        from botex.voice.duplex import (
            DuplexPolicy,
            EchoGate,
            MultiTurnWindow,
            TTSQueuePlayer,
        )
        from botex.voice.swarm_watch import SwarmWatchFilter, SwarmWatchPolicy
        from botex.voice.triggers import WakeWordTrigger

        self.swarm_home = Path(swarm_home) if swarm_home is not None else default_swarm_home()
        if isinstance(duplex_policy, DuplexPolicy):
            self.duplex_policy = duplex_policy
        else:
            self.duplex_policy = DuplexPolicy.from_env()
        self.echo_gate = EchoGate(
            headphone_mode=self.duplex_policy.headphone_mode,
            aec_verified=self.duplex_policy.aec_verified,
        )
        self.multi_turn = MultiTurnWindow(
            enabled=self.duplex_policy.multi_turn_enabled,
            window_s=self.duplex_policy.multi_turn_window_s,
            max_auto_turns=self.duplex_policy.max_auto_turns,
        )
        if isinstance(swarm_watch_policy, SwarmWatchPolicy):
            sw_policy = swarm_watch_policy
        elif isinstance(swarm_watch_policy, dict):
            sw_policy = SwarmWatchPolicy.from_dict(swarm_watch_policy)
        else:
            sw_policy = SwarmWatchPolicy()
        self.swarm_watch = SwarmWatchFilter(sw_policy)
        self._pwa_base_url = str(pwa_base_url or os.environ.get("BOTEX_PWA_URL") or "").strip()
        self._open_url_fn = open_url_fn
        self._watch_thread: Optional[threading.Thread] = None
        self._morning_digest_hhmm = str(
            os.environ.get("BOTEX_EARS_MORNING_DIGEST_HHMM", "") or ""
        ).strip()
        self._morning_digest_last_date: Optional[date] = None
        self._digest_thread: Optional[threading.Thread] = None
        self._last_turn_id: str = ""
        self._rated_turn_ids: list[str] = []
        self._audio_input_device = clean_device_text(audio_input_device)
        self._audio_output_device = clean_device_text(audio_output_device)
        resolved_input = self._resolve_device_or_warn(self._audio_input_device, "input")
        resolved_output = self._resolve_device_or_warn(self._audio_output_device, "output")
        self.trigger: TriggerSource = trigger or HotkeyTrigger()
        self.recorder = recorder or MicrophoneRecorder(device=resolved_input)
        if recorder is not None and hasattr(self.recorder, "set_device"):
            self.recorder.set_device(resolved_input)
        self.stt = stt or WhisperSTT(bot_slugs=_read_local_bot_slugs(self.swarm_home))
        self.router = router or VoiceIntentRouter(swarm_home=self.swarm_home)
        self.tts: Optional[TTSProtocol] = tts or _build_default_tts(
            backend=tts_backend,
            voice=tts_voice,
            model_path=piper_model_path,
            output_device=resolved_output,
        )
        if tts is not None and hasattr(self.tts, "set_output_device"):
            self.tts.set_output_device(resolved_output)
        self.tts_queue: Optional[TTSQueuePlayer] = (
            TTSQueuePlayer(
                self.tts,
                echo_gate=self.echo_gate,
                on_playback_done=self._on_tts_playback_done,
            )
            if self.tts is not None
            else None
        )
        self.wake_word_trigger: Optional[WakeWordTrigger] = wake_word_trigger or (
            WakeWordTrigger(
                phrase=self.duplex_policy.wake_word_phrase,
                enabled=self.duplex_policy.wake_word_enabled,
                echo_gate=self.echo_gate,
            )
        )
        if earcons is None:
            default_earcons_on = earcons_enabled_from_env() and not os.environ.get(
                "PYTEST_CURRENT_TEST"
            )
            self.earcons = EarconPlayer(
                enabled=default_earcons_on,
                output_device=resolved_output,
            )
        else:
            self.earcons = earcons
            if hasattr(self.earcons, "set_output_device"):
                self.earcons.set_output_device(resolved_output)
        active_tts = (
            str(self.tts.active_backend)
            if self.tts is not None and hasattr(self.tts, "active_backend")
            else ""
        )
        if osd is None:
            self.osd = create_osd(
                backend=osd_backend or _voice_osd_backend(),
                on_confirm=self.confirm_active,
                on_backlog=self.backlog_active,
                on_cancel=self.cancel_active,
                on_trigger_listen=self._on_hud_listen_click,
                on_rate_reply=self._on_rate_reply,
                tts_badge=active_tts,
            )
        else:
            self.osd = osd
        if active_tts and hasattr(self.osd, "set_backend_label"):
            self.osd.set_backend_label(active_tts)
        if hasattr(self.osd, "set_on_open_link"):
            self.osd.set_on_open_link(self.open_swarm_watch_link)
        if hasattr(self.recorder, "set_on_level") and hasattr(self.osd, "post_level"):
            self.recorder.set_on_level(self.osd.post_level)
        self.quick_settings: Optional[QuickSettingsPopover] = None
        if tray is None and probe_webview2_environment().get("available"):
            self.quick_settings = QuickSettingsPopover(
                get_state=self.get_quick_settings_state,
                on_set_input=self.set_audio_input_device,
                on_set_output=self.set_audio_output_device,
                on_test_output=self.test_audio_output,
                on_set_mode=self._on_quick_settings_mode,
                on_set_toggle=self._on_quick_settings_toggle,
                on_set_egress_policy=self.set_egress_policy,
                on_quit=self.stop,
                is_capture_active=lambda: bool(getattr(self.recorder, "is_recording", False)),
            )
        self.tray = tray or Win32TrayController(
            on_mode_change=self.set_mode,
            on_daemon_status=self.refresh_daemon_status,
            on_quit=self.stop,
            on_dnd_toggle=self.set_swarm_watch_dnd,
            on_privacy_toggle=self.set_swarm_watch_privacy,
            on_headphone_toggle=self.set_headphone_mode,
            on_multi_turn_toggle=self.set_multi_turn_enabled,
            on_audio_input_change=self.set_audio_input_device,
            on_audio_output_change=self.set_audio_output_device,
            on_open_quick_settings=(
                self.open_quick_settings if self.quick_settings is not None else None
            ),
            audio_input_device=self._audio_input_device,
            audio_output_device=self._audio_output_device,
        )
        if hasattr(self.tray, "set_audio_input_device"):
            self.tray.set_audio_input_device(self._audio_input_device)
        if hasattr(self.tray, "set_audio_output_device"):
            self.tray.set_audio_output_device(self._audio_output_device)
        if hasattr(self.tray, "set_headphone_mode"):
            self.tray.set_headphone_mode(self.duplex_policy.headphone_mode)
        if hasattr(self.tray, "set_multi_turn_enabled"):
            self.tray.set_multi_turn_enabled(self.duplex_policy.multi_turn_enabled)
        self._foreground_title_fn = foreground_title_fn
        self._workspace_id = workspace_id
        self._workspace_is_git = workspace_is_git
        self._mode = ActivationMode.PTT
        self._lock = threading.Lock()
        self._stopped = threading.Event()
        self._pending_draft: Optional[Dict[str, str]] = None
        self.last_intent: Optional[Intent] = None
        self.last_outcome: Optional[DispatchOutcome] = None

    @property
    def mode(self) -> ActivationMode:
        with self._lock:
            return self._mode

    def set_mode(self, mode: ActivationMode) -> None:
        with self._lock:
            self._mode = mode
        if mode == ActivationMode.MUTED and self.tts is not None:
            self.tts.cancel()

    def refresh_daemon_status(self) -> bool:
        probe = self.router.probe_daemon()
        connected = probe.status == "ok"
        if connected:
            try:
                self.router.replay_deferred_queue()
            except Exception:
                pass
        self.tray.set_daemon_connected(connected)
        return connected

    def set_headphone_mode(self, enabled: bool) -> None:
        self.echo_gate.set_headphone_mode(bool(enabled))
        if hasattr(self.tray, "set_headphone_mode"):
            self.tray.set_headphone_mode(bool(enabled))

    def set_multi_turn_enabled(self, enabled: bool) -> None:
        self.multi_turn.set_enabled(bool(enabled))
        if hasattr(self.tray, "set_multi_turn_enabled"):
            self.tray.set_multi_turn_enabled(bool(enabled))

    @staticmethod
    def _resolve_device_or_warn(selection: str, direction: str) -> Optional[int]:
        if is_default_selection(selection):
            return None
        try:
            resolved = resolve_audio_device(selection, direction)
        except Exception:
            resolved = None
        if resolved is None:
            log.warning(
                "Configured audio %s device is unavailable; falling back to system default",
                direction,
            )
        return resolved

    @staticmethod
    def _persist_audio_setting(dotted_key: str, selection: str) -> None:
        try:
            set_local_config(dotted_key, selection)
        except Exception:
            log.warning("Failed to persist %s in local config", dotted_key, exc_info=True)

    def set_audio_input_device(self, selection: str) -> None:
        cleaned = clean_device_text(selection)
        self._audio_input_device = cleaned
        resolved = self._resolve_device_or_warn(cleaned, "input")
        if hasattr(self.recorder, "set_device"):
            self.recorder.set_device(resolved)
        if hasattr(self.tray, "set_audio_input_device"):
            self.tray.set_audio_input_device(cleaned)
        self._persist_audio_setting("voice.audio_input_device", cleaned)

    def set_audio_output_device(self, selection: str) -> None:
        cleaned = clean_device_text(selection)
        self._audio_output_device = cleaned
        resolved = self._resolve_device_or_warn(cleaned, "output")
        if self.tts is not None and hasattr(self.tts, "set_output_device"):
            self.tts.set_output_device(resolved)
        if self.earcons is not None and hasattr(self.earcons, "set_output_device"):
            self.earcons.set_output_device(resolved)
        if hasattr(self.tray, "set_audio_output_device"):
            self.tray.set_audio_output_device(cleaned)
        self._persist_audio_setting("voice.audio_output_device", cleaned)

    def get_quick_settings_state(self) -> Dict[str, Any]:
        return {
            "input_device": self._audio_input_device,
            "output_device": self._audio_output_device,
            "daemon_connected": bool(getattr(self.tray, "daemon_connected", False)),
            "mode": "muted" if self._mode == ActivationMode.MUTED else "ptt",
            "egress_policy": str(getattr(self, "_egress_policy", "local_only")),
            "toggles": {
                "multi_turn": bool(getattr(self.multi_turn, "enabled", False)),
                "dnd": bool(getattr(self.tray, "dnd", False)),
                "privacy": bool(getattr(self.tray, "bystander_privacy", False)),
                "headphone": bool(getattr(self.tray, "headphone_mode", False)),
            },
        }

    def open_quick_settings(self) -> None:
        if self.quick_settings is not None:
            self.quick_settings.toggle()

    def test_audio_output(self) -> None:
        if self.earcons is not None:
            self.earcons.play("success")

    def _on_quick_settings_mode(self, mode: str) -> None:
        self.set_mode(ActivationMode.MUTED if mode == "muted" else ActivationMode.PTT)

    def _on_quick_settings_toggle(self, name: str, enabled: bool) -> None:
        if name == "multi_turn":
            self.set_multi_turn_enabled(enabled)
        elif name == "dnd":
            self.set_swarm_watch_dnd(enabled)
        elif name == "privacy":
            self.set_swarm_watch_privacy(enabled)
        elif name == "headphone":
            self.set_headphone_mode(enabled)

    def set_egress_policy(self, policy: str) -> None:
        """Update Memory Context Egress policy and sync it to Edge Daemon loopback."""
        import urllib.request

        allowed = {"off": "off", "local_only": "local_only", "cloud_allowed": "cloud_allowed"}
        norm = allowed.get(str(policy or "").strip().lower(), "local_only")
        self._egress_policy = norm
        home = getattr(self, "swarm_home", None)
        if home is None:
            return
        info = discover_edge_daemon(home)
        if info is None:
            return
        try:
            data = json.dumps({"egress_policy": norm}).encode("utf-8")
            req = urllib.request.Request(
                f"http://127.0.0.1:{info.port}/assistant/egress-policy",
                data=data,
                method="PUT",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {info.token}",
                },
            )
            with urllib.request.urlopen(req, timeout=3.0):
                pass
        except Exception:
            pass

    def _set_osd_speaking(self, active: bool) -> None:
        if hasattr(self.osd, "post_speaking"):
            try:
                self.osd.post_speaking(bool(active))
            except Exception:
                log.debug("OSD post_speaking failed", exc_info=True)

    def _on_hud_listen_click(self) -> None:
        if self.mode == ActivationMode.MUTED:
            return

        def _dispatch() -> None:
            try:
                self.handle_trigger_event(
                    TriggerEvent(
                        kind=TriggerKind.PTT_PRESS,
                        timestamp_s=time.monotonic(),
                        detail="hud_peek",
                    )
                )
            except Exception:
                log.debug("HUD listen click dispatch failed", exc_info=True)

        threading.Thread(target=_dispatch, daemon=True, name="botex-hud-listen").start()

    def barge_in(self) -> bool:
        """Interrupt active/queued TTS immediately and release the echo gate."""
        was_speaking = self.echo_gate.is_speaking or (
            self.tts_queue is not None and self.tts_queue.is_speaking
        )
        self.multi_turn.close()
        self._pending_draft = None
        if self.tts_queue is not None:
            self.tts_queue.cancel()
        elif self.tts is not None:
            self.tts.cancel()
        self.echo_gate.set_speaking(False)
        self._set_osd_speaking(False)
        return was_speaking

    def _on_tts_playback_done(self, cancelled: bool) -> None:
        self._set_osd_speaking(False)
        if cancelled:
            self._last_barge_in = True
            self._emit_voice_telemetry(
                intent_kind=getattr(getattr(self, "last_intent", None), "kind", "CONVERSATION"),
                barge_in=True,
                feedback="cancel",
            )
        if cancelled or self.mode == ActivationMode.MUTED:
            self.multi_turn.close()
            return
        if self.multi_turn.open():
            self.osd.post_card(
                OSDContractCard(
                    state=VoiceEventName.LISTENING,
                    title="BoteX — Słucham dalej…",
                    body="Powiedz kolejne pytanie lub poczekaj na zakończenie.",
                    countdown_s=int(round(self.multi_turn.window_s)),
                    metadata={"multi_turn_followup": True},
                )
            )

    def cancel_active(self) -> None:
        if self.recorder.is_recording:
            self.recorder.stop()
        self.barge_in()
        self.osd.post_hide()

    def confirm_active(self) -> None:
        """OSD Confirm callback: promote pending Action Card draft into a real QUEUED WorkOrder."""
        draft = self._pending_draft
        self._pending_draft = None
        if draft is None:
            return
        mcp_approval_id = str(draft.get("mcp_approval_id") or "").strip()
        if mcp_approval_id:
            outcome = self.router.confirm_mcp_tool(mcp_approval_id)
            if outcome.status == "executed":
                self.earcons.play("success")
                self.osd.post_card(
                    OSDContractCard(
                        state=VoiceEventName.DISPATCHED,
                        title="MCP Tool Executed",
                        body=outcome.detail or "Zatwierdzone narzędzie MCP wykonane.",
                        mode_label="mcp",
                        order_id=mcp_approval_id,
                        dismissible=True,
                        sticky=True,
                    )
                )
                self._speak_reply("Zatwierdzone narzędzie MCP zostało wykonane.")
            else:
                self.earcons.play("error")
                self.osd.post_card(
                    OSDContractCard(
                        state=VoiceEventName.ERROR,
                        title="MCP Confirm Failed",
                        body=outcome.detail or outcome.status,
                        mode_label="mcp",
                        order_id=mcp_approval_id,
                    )
                )
                self._speak_reply("Nie udało się wykonać narzędzia MCP.")
            return
        work_order_draft = draft.get("draft")
        if isinstance(work_order_draft, WorkOrderDraft):
            outcome = self.router.confirm_draft(work_order_draft)
            repo = work_order_draft.repo_hint
            target = work_order_draft.target_harness
            mode = work_order_draft.mode_request
            if outcome.status in ("queued", "dispatched"):
                self.earcons.play("success")
                self.osd.post_card(
                    OSDContractCard(
                        state=VoiceEventName.QUEUED,
                        title="Confirmed — Cloud QUEUED",
                        body=outcome.detail or f"Order {outcome.order_id} queued",
                        repo_hint=repo,
                        target_label=target,
                        mode_label=mode,
                        order_id=outcome.order_id,
                    )
                )
                self._speak_reply(f"Zlecenie potwierdzone i dodane do kolejki dla {target}.")
            elif outcome.status in ("buffered_offline", "deferred_local"):
                self.earcons.play("offline")
                self.osd.post_card(
                    OSDContractCard(
                        state=VoiceEventName.BUFFERED_OFFLINE,
                        title="Confirmed — Buffered Offline",
                        body="Will register to Cloud QUEUED on reconnect",
                        repo_hint=repo,
                        target_label=target,
                        mode_label=mode,
                        order_id=outcome.order_id,
                    )
                )
                self._speak_reply(
                    "Zlecenie potwierdzone i zapisane lokalnie do wysłania po powrocie sieci."
                )
            else:
                self.earcons.play("error")
                self.osd.post_card(
                    OSDContractCard(
                        state=VoiceEventName.ERROR,
                        title="Confirm Failed",
                        body=outcome.detail or outcome.status,
                        repo_hint=repo,
                        target_label=target,
                        mode_label=mode,
                    )
                )
                self._speak_reply(
                    f"Nie udało się dodać zlecenia: {outcome.detail or outcome.status}"
                )
            return

        body = f"{draft['mode']} -> {draft['target']}" + (
            f" ({draft['repo']})" if draft["repo"] else ""
        )
        self.osd.post_card(
            OSDContractCard(
                state=VoiceEventName.DISPATCHED,
                title="Confirmed — Dispatched",
                body=body,
                repo_hint=draft["repo"],
                target_label=draft["target"],
                mode_label=draft["mode"],
            )
        )
        if self.tts is not None:
            self.tts.speak(f"Zlecenie potwierdzone i wysłane do {draft['target']}.")

    def backlog_active(self) -> None:
        """OSD Backlog callback: defer the pending draft to the local spool (Fix E5)."""
        draft = self._pending_draft
        self._pending_draft = None
        if draft is None:
            return
        mcp_approval_id = str(draft.get("mcp_approval_id") or "").strip()
        if mcp_approval_id:
            self.router.confirm_mcp_tool(mcp_approval_id, cancel=True)
            self.osd.post_hide()
            return
        LocalDeferredQueue(self.swarm_home / DEFERRED_QUEUE_FILENAME).append(
            {
                "kind": "voice_deferred",
                "goal": draft["goal"],
                "repo_hint": draft["repo"],
                "target_harness": draft["target"],
                "mode_request": draft["mode"],
            }
        )
        self.osd.post_card(
            OSDContractCard(
                state=VoiceEventName.QUEUED,
                title="Saved to Backlog",
                body="Draft deferred locally; dispatch it later from the queue",
                repo_hint=draft["repo"],
                target_label=draft["target"],
                mode_label=draft["mode"],
            )
        )
        if self.tts is not None:
            self.tts.speak("Zapisano zlecenie w lokalnym backlogu.")

    def handle_trigger_event(self, event: TriggerEvent) -> Optional[DispatchOutcome]:
        """Handle a trigger event synchronously (usable directly in headless E2E tests)."""
        if event.kind == TriggerKind.CANCEL:
            self.cancel_active()
            return None
        if self.mode == ActivationMode.MUTED:
            return None

        if event.kind == TriggerKind.PTT_PRESS:
            self.barge_in()
            self.multi_turn.reset_session()
            self.earcons.play("listen_start")
            self.osd.post_card(
                OSDContractCard(
                    state=VoiceEventName.LISTENING,
                    title="BoteX Ears — Listening",
                    body="Release hotkey to transcribe...",
                )
            )
            self.recorder.start()
            return None

        if event.kind == TriggerKind.WAKE_WORD:
            if not self.echo_gate.allow_mic_capture():
                return None
            self.barge_in()
            self.multi_turn.reset_session()
            self.earcons.play("listen_start")
            self.osd.post_card(
                OSDContractCard(
                    state=VoiceEventName.LISTENING,
                    title="BoteX — Słucham (Wake-Word)",
                    body="Mów teraz…",
                )
            )
            self.recorder.start()
            return None

        if event.kind == TriggerKind.PTT_RELEASE:
            samples = self.recorder.stop()
            self.earcons.play("processing")
            self.osd.post_card(
                OSDContractCard(
                    state=VoiceEventName.PROCESSING,
                    title="BoteX Ears — Processing",
                    body="Running local STT & intent routing...",
                )
            )
            prepared = preprocess_audio_for_stt(samples) if samples else samples
            sample_rate_hz = getattr(getattr(self.recorder, "ring", None), "sample_rate_hz", 16000)
            log.info(
                "STT input duration_s=%.2f prepared_duration_s=%.2f raw_rms=%.4f prepared_rms=%.4f",
                len(samples) / float(sample_rate_hz) if samples else 0.0,
                len(prepared) / float(sample_rate_hz) if prepared else 0.0,
                compute_rms_level(samples),
                compute_rms_level(prepared),
            )
            stt_t0 = time.monotonic()
            stt_res = self.stt.transcribe(prepared)
            self._last_stt_ms = (time.monotonic() - stt_t0) * 1000.0
            return self.process_stt_result(stt_res, _already_processing=True)

        return None

    def process_stt_result(
        self, stt_res: STTResult, *, _already_processing: bool = False
    ) -> DispatchOutcome:
        if not stt_res.accepted:
            reason = stt_res.rejected_reason or "empty_transcript"
            hint = _STT_REJECTION_HINTS.get(reason, "")
            body = f"Speech rejected ({reason})" + (f" — {hint}" if hint else "")
            log.info(
                "STT rejected reason=%s language=%s lang_prob=%.2f duration_s=%.2f avg_logprob=%.2f no_speech_prob=%.2f compression_ratio=%.2f",
                reason,
                stt_res.language,
                stt_res.language_probability,
                stt_res.duration_s,
                stt_res.avg_logprob,
                stt_res.no_speech_prob,
                stt_res.compression_ratio,
            )
            self.osd.post_card(
                OSDContractCard(
                    state=VoiceEventName.ERROR,
                    title="BoteX Ears — Ignored",
                    body=body,
                )
            )
            outcome = DispatchOutcome(status="rejected", detail=reason)
            self.last_outcome = outcome
            return outcome

        fg_title = self._foreground_title_fn()
        if not _already_processing:
            preview = (stt_res.text or "").strip()[:140]
            self.osd.post_card(
                OSDContractCard(
                    state=VoiceEventName.PROCESSING,
                    title="BoteX — Myślę…",
                    body=preview,
                )
            )
        turn_id = secrets.token_hex(8)
        intent, outcome = self.router.process(
            stt_res,
            foreground_window_title=fg_title,
            workspace_id=self._workspace_id,
            workspace_is_git=self._workspace_is_git,
            turn_id=turn_id,
        )
        if intent.kind != IntentKind.REJECTED:
            self._last_turn_id = turn_id
        self.last_intent = intent
        self.last_outcome = outcome
        self._present_outcome(intent, outcome)
        return outcome

    def submit_text_followup(self, text: str) -> Optional[DispatchOutcome]:
        """Route a silent typed HUD follow-up through IntentRouter without invoking STT (Plan 129)."""
        cleaned = (text or "").strip()
        if not cleaned:
            return None
        push_hist = getattr(self.osd, "push_history_turn", None)
        if callable(push_hist):
            push_hist("user", cleaned)
        synth_stt = STTResult(
            text=cleaned,
            language="pl",
            duration_s=0.0,
            confidence=1.0,
            avg_logprob=0.0,
            no_speech_prob=0.0,
            compression_ratio=1.0,
            language_probability=1.0,
        )
        fg_title = self._foreground_title_fn()
        turn_id = secrets.token_hex(8)
        self._last_turn_id = turn_id
        intent, outcome = self.router.process(
            synth_stt,
            foreground_window_title=fg_title,
            workspace_id=self._workspace_id,
            workspace_is_git=self._workspace_is_git,
            turn_id=turn_id,
        )
        self.last_intent = intent
        self.last_outcome = outcome
        reply_text = intent.reply_text or intent.status_answer or outcome.detail or ""
        if callable(push_hist) and reply_text:
            push_hist("assistant", reply_text)
        self.osd.post_card(
            OSDContractCard(
                state=VoiceEventName.DISPATCHED,
                title="BoteX Assistant",
                body=reply_text,
                sticky=len(reply_text) >= 120,
                dismissible=True,
            )
        )
        if os.environ.get("BOTEX_EARS_TEXT_TTS", "0") == "1" and reply_text:
            self._speak_reply(reply_text)
        return outcome

    def _speak_reply(self, text: str) -> None:
        if self.tts is None:
            return
        cleaned = (text or "").strip()
        if not cleaned:
            return
        self.echo_gate.set_speaking(True)
        self._set_osd_speaking(True)
        tts_t0 = time.monotonic()
        try:
            self.tts.speak(cleaned)
        finally:
            self._last_tts_ms = (time.monotonic() - tts_t0) * 1000.0
            self.echo_gate.set_speaking(False)
            self._set_osd_speaking(False)
        now = time.monotonic()
        prev_ts = float(getattr(self, "_last_turn_ts", 0.0) or 0.0)
        self._last_turn_ts = now
        feedback = "retry" if (prev_ts > 0.0 and (now - prev_ts) <= 10.0) else "accept"
        last_intent = getattr(self, "last_intent", None)
        kind_val = getattr(getattr(last_intent, "kind", None), "value", None) or "CONVERSATION"
        self._emit_voice_telemetry(
            intent_kind=str(kind_val),
            barge_in=bool(getattr(self, "_last_barge_in", False)),
            feedback=feedback,
        )
        self._last_barge_in = False
        self._on_tts_playback_done(False)

    def stream_conversation_turn(
        self,
        text: str,
        *,
        workspace_id: str = "",
        locale: str = "pl-PL",
    ) -> Tuple[str, DispatchOutcome]:
        """Stream a conversational reply into sentence-chunked TTS playback."""
        from botex.voice.duplex import SentenceStreamBuffer

        turn_id = secrets.token_hex(8)
        self._last_turn_id = turn_id

        buf = SentenceStreamBuffer(
            min_chars=self.duplex_policy.min_sentence_chars,
            max_chars=self.duplex_policy.max_sentence_chars,
        )
        gen: Optional[int] = None
        if self.tts_queue is not None and self.duplex_policy.streaming_tts:
            gen = self.tts_queue.start_stream()

        chunks: list[str] = []
        last_emit_ts = 0.0

        def _on_delta(piece: str) -> None:
            nonlocal last_emit_ts
            if piece:
                chunks.append(piece)
                now = time.monotonic()
                if now - last_emit_ts >= 0.15:
                    last_emit_ts = now
                    try:
                        self.osd.post_card(
                            OSDContractCard(
                                state=VoiceEventName.PROCESSING,
                                title="BoteX Assistant",
                                body="".join(chunks),
                                streaming=True,
                                dismissible=True,
                            )
                        )
                    except Exception:
                        pass
            if gen is None or self.tts_queue is None:
                return
            for sentence in buf.feed(piece):
                self.tts_queue.enqueue(sentence, generation=gen)

        reply, outcome = self.router.send_assistant_chat_stream(
            text,
            on_delta=_on_delta,
            workspace_id=workspace_id or self._workspace_id,
            locale=locale,
            turn_id=turn_id,
        )
        if gen is not None and self.tts_queue is not None:
            for tail in buf.flush():
                self.tts_queue.enqueue(tail, generation=gen)
            self.tts_queue.finish_stream(gen)
        elif reply and self.tts is not None:
            self._speak_reply(reply)
        return reply, outcome

    def _present_outcome(self, intent: Intent, outcome: DispatchOutcome) -> None:
        if intent.kind == IntentKind.LOCAL_ACTION:
            if intent.local_action in ("cancel_tts", "cancel"):
                self.cancel_active()
                return
            if intent.local_action == "morning_digest":
                self.trigger_morning_digest()
                return
            reply = intent.reply_text or "Gotowe."
            self.earcons.play("success")
            self.osd.post_card(
                OSDContractCard(
                    state=VoiceEventName.DISPATCHED,
                    title="BoteX Assistant",
                    body=reply,
                    mode_label="local",
                )
            )
            self._speak_reply(reply)
            return

        if intent.kind == IntentKind.WORK_ORDER and intent.local_action == "deep_research":
            reply = intent.reply_text or outcome.detail or "Deep research zakończony."
            if outcome.status == "answered":
                self.earcons.play("success")
                self.osd.post_card(
                    OSDContractCard(
                        state=VoiceEventName.DISPATCHED,
                        title="Deep Research",
                        body=reply,
                        target_label=outcome.detail or "proposal",
                        mode_label="research",
                        sticky=True,
                        dismissible=True,
                    )
                )
                self._speak_reply(reply)
            elif outcome.status == "offline":
                self.earcons.play("offline")
                self.osd.post_card(
                    OSDContractCard(
                        state=VoiceEventName.BUFFERED_OFFLINE,
                        title="Deep Research — Offline",
                        body=reply,
                    )
                )
                self._speak_reply(reply)
            else:
                self.earcons.play("error")
                self.osd.post_card(
                    OSDContractCard(
                        state=VoiceEventName.ERROR,
                        title="Deep Research — Error",
                        body=reply,
                    )
                )
                self._speak_reply(reply)
            return

        if intent.kind == IntentKind.STATUS_QUERY:
            answer = intent.status_answer or outcome.detail or "Status ready"
            spoken = (
                localize_status_pl(answer)
                if str(intent.language or "pl").lower().startswith("pl")
                else answer
            )
            self.earcons.play("success")
            self.osd.post_card(
                OSDContractCard(
                    state=VoiceEventName.DISPATCHED,
                    title="BoteX Swarm Status",
                    body=spoken,
                )
            )
            self._speak_reply(spoken)
            return

        if intent.kind == IntentKind.CONVERSATION:
            reply = intent.reply_text or outcome.detail or ""
            if outcome.status == "action_proposed" and intent.draft is not None:
                draft = intent.draft
                self._pending_draft = {
                    "draft": draft,
                    "goal": draft.goal,
                    "repo": draft.repo_hint,
                    "target": draft.target_harness,
                    "mode": draft.mode_request,
                    "cost_hint": outcome.cost_hint,
                }
                meta: Dict[str, Any] = {}
                if outcome.cost_hint:
                    meta["cost_hint"] = outcome.cost_hint
                self.earcons.play("success")
                self.osd.post_card(
                    OSDContractCard(
                        state=VoiceEventName.CONTRACT,
                        title="Propozycja zlecenia",
                        body=reply or draft.goal,
                        repo_hint=draft.repo_hint,
                        target_label=draft.target_harness,
                        mode_label=draft.mode_request,
                        show_actions=True,
                        order_id=draft.order_id,
                        metadata=meta,
                    )
                )
                self._speak_reply(
                    reply or f"Przygotowałem propozycję zlecenia dla {draft.target_harness}."
                )
            elif outcome.status == "mcp_proposal" and outcome.order_id:
                self._pending_draft = {
                    "mcp_approval_id": outcome.order_id,
                    "goal": reply or outcome.detail,
                }
                self.earcons.play("success")
                self.osd.post_card(
                    OSDContractCard(
                        state=VoiceEventName.CONTRACT,
                        title="Potwierdzenie narzędzia MCP",
                        body=reply or outcome.detail or outcome.order_id,
                        target_label="mcp",
                        mode_label="confirm",
                        show_actions=True,
                        order_id=outcome.order_id,
                    )
                )
                self._speak_reply("Wymagane potwierdzenie narzędzia MCP.")
            elif outcome.status == "answered":
                self.earcons.play("success")
                threshold = sticky_char_threshold_from_env()
                self.osd.post_card(
                    OSDContractCard(
                        state=VoiceEventName.DISPATCHED,
                        title="BoteX Assistant",
                        body=reply,
                        target_label=outcome.detail or "cloud",
                        mode_label="voice",
                        streaming=False,
                        dismissible=True,
                        sticky=len(reply.strip()) >= threshold,
                    )
                )
                self._speak_reply(reply)
            elif outcome.status == "offline":
                self.earcons.play("offline")
                self.osd.post_card(
                    OSDContractCard(
                        state=VoiceEventName.BUFFERED_OFFLINE,
                        title="BoteX — Offline",
                        body=reply or "Jestem offline, tryb rozmowy niedostępny.",
                    )
                )
                self._speak_reply(reply or "Jestem offline, tryb rozmowy niedostępny.")
            else:
                msg = reply or outcome.detail or outcome.status
                self.earcons.play("error")
                self.osd.post_card(
                    OSDContractCard(
                        state=VoiceEventName.ERROR,
                        title="BoteX Assistant — Błąd",
                        body=msg,
                        streaming=False,
                        dismissible=True,
                    )
                )
                self._speak_reply(msg)
            return

        draft = intent.draft
        repo = draft.repo_hint if draft else ""
        target = draft.target_harness if draft else "botex"
        mode = draft.mode_request if draft else ""

        if draft is not None:
            self._pending_draft = {
                "goal": draft.goal,
                "repo": repo,
                "target": target,
                "mode": mode,
            }

        if outcome.status == "dispatched":
            self.osd.post_card(
                OSDContractCard(
                    state=VoiceEventName.DISPATCHED,
                    title="Dispatched",
                    body=outcome.detail or f"Order {outcome.order_id} started",
                    repo_hint=repo,
                    target_label=target,
                    mode_label=mode,
                    order_id=outcome.order_id,
                )
            )
            if self.tts is not None:
                self.tts.speak(f"Zlecenie {mode or 'readonly'} wysłane do {target}.")
        elif outcome.status == "queued":
            self.osd.post_card(
                OSDContractCard(
                    state=VoiceEventName.QUEUED,
                    title="Submitted (Cloud QUEUED)",
                    body="Awaiting dispatch approval in PWA/swarm",
                    repo_hint=repo,
                    target_label=target,
                    mode_label=mode,
                    order_id=outcome.order_id,
                )
            )
            if self.tts is not None:
                self.tts.speak("Zlecenie zapisane w kolejce chmury do zatwierdzenia.")
        elif outcome.status == "buffered_offline":
            self.osd.post_card(
                OSDContractCard(
                    state=VoiceEventName.BUFFERED_OFFLINE,
                    title="Saved Locally (Cloud Offline)",
                    body="Will register to Cloud QUEUED on reconnect",
                    repo_hint=repo,
                    target_label=target,
                    mode_label=mode,
                    order_id=outcome.order_id,
                )
            )
            if self.tts is not None:
                self.tts.speak("Zapisano lokalnie. Wyślę po powrocie połączenia z chmurą.")
        else:
            msg = intent.rejection_reason or outcome.detail or outcome.status
            self.osd.post_card(
                OSDContractCard(
                    state=VoiceEventName.ERROR,
                    title="BoteX Ears — Blocked",
                    body=msg,
                    repo_hint=repo,
                    target_label=target,
                    mode_label=mode,
                )
            )
            if self.tts is not None:
                self.tts.speak(f"Zlecenie odrzucone: {msg}")

    def open_swarm_watch_link(self, deep_link_hash: str) -> bool:
        """Open a validated ``http(s)`` PWA deep-link in the system browser."""
        import webbrowser

        from botex.voice.swarm_watch import build_safe_pwa_url

        url = build_safe_pwa_url(self._pwa_base_url, deep_link_hash)
        if not url:
            return False
        opener = self._open_url_fn or webbrowser.open
        opener(url)
        return True

    def _on_rate_reply(self, value: str) -> bool:
        """Record an explicit HUD reply rating (``up``/``down``) off the UI thread."""
        norm = {"up": "up", "down": "down"}.get(str(value or "").strip().lower())
        if norm is None:
            return False
        turn_id = str(getattr(self, "_last_turn_id", "") or "").strip()
        rated_ids = getattr(self, "_rated_turn_ids", None)
        if rated_ids is None:
            rated_ids = []
            self._rated_turn_ids = rated_ids
        if not turn_id or turn_id in rated_ids:
            return False
        rated_ids.append(turn_id)
        if len(rated_ids) > 64:
            del rated_ids[:-64]
        last_intent = getattr(self, "last_intent", None)
        kind_val = getattr(getattr(last_intent, "kind", None), "value", None) or "CONVERSATION"
        threading.Thread(
            target=self._emit_voice_telemetry,
            kwargs={
                "intent_kind": str(kind_val),
                "feedback": norm,
                "turn_id": turn_id,
            },
            daemon=True,
        ).start()
        return True

    def _emit_voice_telemetry(
        self,
        *,
        intent_kind: Any = "CONVERSATION",
        barge_in: bool = False,
        feedback: str = "accept",
        turn_id: str = "",
    ) -> None:
        """Best-effort loopback POST ``/assistant/telemetry`` (numeric/enum only, zero transcripts)."""
        import urllib.request

        home = getattr(self, "swarm_home", None)
        if home is None:
            return
        info = discover_edge_daemon(home)
        if info is None:
            return
        kind_str = getattr(intent_kind, "value", intent_kind)
        resolved_turn_id = str(turn_id or getattr(self, "_last_turn_id", "") or "").strip()
        payload = {
            "intent_kind": str(kind_str or "CONVERSATION").upper(),
            "stt_ms": getattr(self, "_last_stt_ms", None),
            "tts_ms": getattr(self, "_last_tts_ms", None),
            "barge_in": bool(barge_in),
            "feedback": str(feedback or ""),
            "turn_id": resolved_turn_id,
        }
        try:
            data = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(
                f"http://127.0.0.1:{info.port}/assistant/telemetry",
                data=data,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {info.token}",
                },
            )
            with urllib.request.urlopen(req, timeout=1.5):
                pass
        except Exception:
            pass

    def _sync_swarm_watch_policy_to_daemon(self, patch: Dict[str, Any]) -> None:
        """Best-effort loopback PUT ``/assistant/watch-policy`` (zero Cloud creds)."""
        import urllib.request

        info = discover_edge_daemon(self.swarm_home)
        if info is None:
            return
        try:
            data = json.dumps(patch).encode("utf-8")
            req = urllib.request.Request(
                f"http://127.0.0.1:{info.port}/assistant/watch-policy",
                data=data,
                method="PUT",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {info.token}",
                },
            )
            with urllib.request.urlopen(req, timeout=3.0):
                pass
        except Exception:
            pass

    def set_swarm_watch_dnd(self, enabled: bool) -> None:
        from botex.voice.swarm_watch import SwarmWatchPolicy

        cur = self.swarm_watch.policy.to_dict()
        cur["dnd"] = bool(enabled)
        self.swarm_watch.update_policy(SwarmWatchPolicy.from_dict(cur))
        self.tray.set_dnd(bool(enabled))
        self._sync_swarm_watch_policy_to_daemon({"dnd": bool(enabled)})

    def set_swarm_watch_privacy(self, enabled: bool) -> None:
        from botex.voice.swarm_watch import SwarmWatchPolicy

        cur = self.swarm_watch.policy.to_dict()
        cur["bystander_privacy"] = bool(enabled)
        self.swarm_watch.update_policy(SwarmWatchPolicy.from_dict(cur))
        self.tray.set_bystander_privacy(bool(enabled))
        self._sync_swarm_watch_policy_to_daemon({"bystander_privacy": bool(enabled)})

    def handle_swarm_watch_frame(
        self,
        frame: Dict[str, Any],
        *,
        now_ts: Optional[float] = None,
        now_minutes: Optional[int] = None,
    ) -> Any:
        """Process a ``swarm_watch_event`` or ``swarm_watch_policy`` frame from Edge loopback."""
        from botex.voice.swarm_watch import SwarmWatchEvent, SwarmWatchPolicy

        if not isinstance(frame, dict):
            return None
        ftype = str(frame.get("type") or "").strip()
        if ftype == "swarm_watch_policy":
            pol_raw = frame.get("policy")
            if isinstance(pol_raw, dict):
                pol = SwarmWatchPolicy.from_dict(pol_raw)
                self.swarm_watch.update_policy(pol)
                self.tray.set_dnd(pol.dnd)
                self.tray.set_bystander_privacy(pol.bystander_privacy)
            return None
        if ftype != "swarm_watch_event":
            return None
        event = SwarmWatchEvent.from_dict(frame)
        if event is None:
            return None
        decision = self.swarm_watch.evaluate(event, now_ts=now_ts, now_minutes=now_minutes)
        if not decision.deliver:
            return decision
        if event.kind == "order_blocked":
            osd_state = VoiceEventName.ERROR
        elif event.kind == "approval_required":
            osd_state = VoiceEventName.CONTRACT
        else:
            osd_state = VoiceEventName.DISPATCHED
        self.osd.post_card(
            OSDContractCard(
                state=osd_state,
                title=decision.osd_title,
                body=decision.osd_body,
                order_id=event.order_id,
                metadata={
                    "swarm_watch": True,
                    "kind": event.kind,
                    "deep_link_hash": decision.deep_link_hash,
                    "bundled_count": decision.bundled_count,
                },
            )
        )
        if decision.delivery_mode in ("chime_osd", "spoken") and self.mode != ActivationMode.MUTED:
            try:
                self.earcons.play("done" if event.kind == "order_done" else "error")
            except Exception:
                pass
        if (
            decision.delivery_mode == "spoken"
            and decision.tts_text
            and self.tts is not None
            and self.mode != ActivationMode.MUTED
        ):
            self.tts.speak(decision.tts_text)
        return decision

    def trigger_morning_digest(
        self,
        *,
        sentinel_brief_path: Optional[Path] = None,
        recall_brief_text: Optional[str] = None,
        pending_hitl_count: Optional[int] = None,
        locale: str = "pl-PL",
    ) -> MorningDigestResult:
        brief_path = (
            Path(sentinel_brief_path)
            if sentinel_brief_path is not None
            else self.swarm_home / "bot_briefs" / "ops-sentinel.md"
        )
        briefing_text = recall_brief_text
        if briefing_text is None:
            try:
                from botex.edge.voice_context import load_workspace_briefing

                briefing_text = load_workspace_briefing(Path.cwd())
            except Exception:
                briefing_text = ""
        hitl_count = pending_hitl_count if pending_hitl_count is not None else 0
        digest = compile_morning_digest(
            sentinel_brief_path=brief_path,
            recall_brief_text=briefing_text or "",
            pending_hitl_count=hitl_count,
            locale=locale,
        )
        self.earcons.play("success")
        self.osd.post_card(
            OSDContractCard(
                state=VoiceEventName.DISPATCHED,
                title=digest.title,
                body=digest.markdown_body,
                mode_label="local",
                sticky=True,
                dismissible=True,
            )
        )
        self._speak_reply(digest.spoken_summary)
        return digest

    def _check_scheduled_morning_digest(self, now_local: Optional[datetime] = None) -> bool:
        if not self._morning_digest_hhmm:
            return False
        current = now_local if now_local is not None else datetime.now()
        if not should_fire_scheduled_digest(
            now_local=current,
            target_hhmm=self._morning_digest_hhmm,
            last_fired_date=self._morning_digest_last_date,
            watch_policy=self.swarm_watch.policy,
        ):
            return False
        self._morning_digest_last_date = current.date()
        self.trigger_morning_digest()
        return True

    def _morning_digest_loop(self) -> None:
        while not self._stopped.is_set():
            try:
                self._check_scheduled_morning_digest()
            except Exception:
                log.debug("scheduled morning_digest tick failed", exc_info=True)
            self._stopped.wait(60.0)

    def _swarm_watch_sse_loop(self) -> None:
        """Background SSE subscriber to Edge Daemon ``GET /assistant/events`` with backoff."""
        import urllib.request

        backoff_s = 1.0
        while not self._stopped.is_set():
            info = discover_edge_daemon(self.swarm_home)
            if info is None:
                self._stopped.wait(backoff_s)
                backoff_s = min(30.0, backoff_s * 2.0)
                continue
            req = urllib.request.Request(
                f"http://127.0.0.1:{info.port}/assistant/events",
                method="GET",
                headers={
                    "Accept": "text/event-stream",
                    "X-Botex-Loopback-Token": info.token,
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=30.0) as resp:
                    backoff_s = 1.0
                    for raw_line in resp:
                        if self._stopped.is_set():
                            break
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if not line.startswith("data:"):
                            continue
                        payload_str = line[5:].strip()
                        if not payload_str:
                            continue
                        try:
                            frame = json.loads(payload_str)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(frame, dict):
                            self.handle_swarm_watch_frame(frame)
            except Exception:
                if not self._stopped.is_set():
                    self._stopped.wait(backoff_s)
                    backoff_s = min(30.0, backoff_s * 2.0)

    def run(self) -> None:
        require_voice_environment(require_win32=True)
        self._stopped.clear()
        self.refresh_daemon_status()
        self.trigger.register_handlers(on_trigger=self.handle_trigger_event)
        self.tray.start()
        self._watch_thread = threading.Thread(
            target=self._swarm_watch_sse_loop,
            name="botex-ears-swarm-watch",
            daemon=True,
        )
        self._watch_thread.start()
        if self._morning_digest_hhmm:
            self._digest_thread = threading.Thread(
                target=self._morning_digest_loop,
                name="botex-ears-morning-digest",
                daemon=True,
            )
            self._digest_thread.start()
        try:
            self.trigger.start()
        except HotkeyRegistrationError as exc:
            log.warning("hotkey registration failed: %s", exc)
            self.osd.post_card(
                OSDContractCard(
                    state=VoiceEventName.ERROR,
                    title="BoteX Ears — Hotkey Conflict",
                    body=str(exc),
                )
            )
        try:
            self.osd.run_mainloop()
        finally:
            self.stop()

    def stop(self) -> None:
        if self._stopped.is_set():
            return
        self._stopped.set()
        try:
            self.trigger.stop()
        except Exception:
            pass
        if self.wake_word_trigger is not None:
            try:
                self.wake_word_trigger.stop()
            except Exception:
                pass
        if self.quick_settings is not None:
            try:
                self.quick_settings.stop()
            except Exception:
                pass
        try:
            self.tray.stop()
        except Exception:
            pass
        if self.tts_queue is not None:
            try:
                self.tts_queue.shutdown()
            except Exception:
                pass
        elif self.tts is not None:
            try:
                self.tts.shutdown()
            except Exception:
                pass
        self.osd.post_shutdown()


def _voice_tts_settings() -> Dict[str, Any]:
    try:
        voice_cfg = load_config().get("voice", {}) or {}
    except Exception:
        voice_cfg = {}
    return {
        "configured_backend": str(voice_cfg.get("tts_backend") or "auto"),
        "tts_voice": str(voice_cfg.get("tts_voice") or DEFAULT_PIPER_VOICE),
        "piper_model_path": voice_cfg.get("piper_model_path") or None,
    }


def _voice_stt_settings() -> Dict[str, Any]:
    try:
        voice_cfg = load_config().get("voice", {}) or {}
    except Exception:
        voice_cfg = {}
    return {"stt_languages": normalize_stt_languages(voice_cfg.get("stt_languages"))}


def _voice_audio_settings() -> Dict[str, Any]:
    try:
        voice_cfg = load_config().get("voice", {}) or {}
    except Exception:
        voice_cfg = {}
    return {
        "audio_input_device": clean_device_text(voice_cfg.get("audio_input_device") or ""),
        "audio_output_device": clean_device_text(voice_cfg.get("audio_output_device") or ""),
        "stt_languages": normalize_stt_languages(voice_cfg.get("stt_languages")),
    }


def _audio_devices_doctor_report() -> Dict[str, Any]:
    settings = _voice_audio_settings()
    in_sel = settings["audio_input_device"]
    out_sel = settings["audio_output_device"]
    try:
        input_devices = query_audio_devices("input")
    except Exception:
        input_devices = []
    try:
        output_devices = query_audio_devices("output")
    except Exception:
        output_devices = []
    try:
        resolved_in = resolve_audio_device(in_sel, "input")
    except Exception:
        resolved_in = None
    try:
        resolved_out = resolve_audio_device(out_sel, "output")
    except Exception:
        resolved_out = None
    return {
        "ok": True,
        "input_count": len(input_devices),
        "output_count": len(output_devices),
        "input_configured": not is_default_selection(in_sel),
        "output_configured": not is_default_selection(out_sel),
        "input_resolved_index": resolved_in,
        "output_resolved_index": resolved_out,
        "stt_languages": list(settings["stt_languages"]) or ["auto"],
    }


def _stt_doctor_report() -> Dict[str, Any]:
    languages = _voice_stt_settings()["stt_languages"]
    return {"ok": True, "languages": list(languages) or ["auto"]}


def _duplex_doctor_report() -> Dict[str, Any]:
    from botex.voice.duplex import DuplexPolicy
    from botex.voice.triggers import OpenWakeWordAdapter

    policy = DuplexPolicy.from_env()
    oww_installed = OpenWakeWordAdapter.is_package_installed()
    return {
        "ok": True,
        "streaming_tts": policy.streaming_tts,
        "echo_gate_active": not (policy.headphone_mode or policy.aec_verified),
        "headphone_mode": policy.headphone_mode,
        "aec_verified": policy.aec_verified,
        "multi_turn_enabled": policy.multi_turn_enabled,
        "multi_turn_window_s": policy.multi_turn_window_s,
        "wake_word_enabled": policy.wake_word_enabled,
        "wake_word_phrase": policy.wake_word_phrase,
        "openwakeword_installed": oww_installed,
    }


def _voice_osd_backend() -> str:
    return normalize_osd_backend(os.environ.get("BOTEX_EARS_OSD", "auto"))


def _tts_doctor_report() -> Dict[str, Any]:
    settings = _voice_tts_settings()
    configured_backend = settings["configured_backend"]
    if probe_piper_environment is not None:
        probe = probe_piper_environment(
            model_path=settings["piper_model_path"],
            voice=settings["tts_voice"],
        )
    else:
        probe = {
            "piper_installed": False,
            "model_path": "",
            "model_exists": False,
            "voice": settings["tts_voice"],
            "available": False,
            "reason": "tts_piper module unavailable",
            "privacy": "local_only",
        }
    active_backend = (
        "piper" if configured_backend != "sapi5" and probe.get("available") else "sapi5"
    )
    report = {
        "configured_backend": configured_backend,
        "active_backend": active_backend,
        "voice": settings["tts_voice"],
        "privacy": "local_only",
    }
    report.update(probe)
    return report


def run_doctor(
    *,
    swarm_home: Optional[Path] = None,
    require_win32: bool = True,
    router: Optional[VoiceIntentRouter] = None,
) -> Dict[str, Any]:
    """Run non-destructive environment & loopback probes (never leaks `loopback_token`)."""
    home = Path(swarm_home) if swarm_home is not None else default_swarm_home()
    env_probe = check_voice_environment(require_win32=require_win32)
    daemon_info = discover_edge_daemon(home)
    active_router = router or VoiceIntentRouter(swarm_home=home)
    daemon_probe = active_router.probe_daemon()
    resources = check_host_resources()
    powershell_path = shutil.which("powershell.exe") or shutil.which("powershell") or ""
    bot_slugs = _read_local_bot_slugs(home)
    webview_probe = probe_webview2_environment()

    probes = {
        "platform": {"ok": bool(env_probe["platform_ok"]), "value": env_probe["platform"]},
        "voice_extras": {
            "ok": not bool(env_probe["missing_modules"]),
            "missing": list(env_probe["missing_modules"]),
            "hint": env_probe["install_hint"],
        },
        "edge_daemon_file": {
            "ok": daemon_info is not None,
            "port": daemon_info.port if daemon_info is not None else None,
        },
        "edge_daemon_loopback": {
            "ok": daemon_probe.status == "ok",
            "status": daemon_probe.status,
            "detail": daemon_probe.detail,
        },
        "sapi5_powershell": {"ok": bool(powershell_path), "available": bool(powershell_path)},
        "resources": {
            "ok": not resources.saturated,
            "saturated": resources.saturated,
            "detail": resources.detail,
        },
        "bot_briefs_cached": {"ok": True, "count": len(bot_slugs)},
        "tts": {"ok": True, **_tts_doctor_report()},
        "stt": _stt_doctor_report(),
        "audio_devices": _audio_devices_doctor_report(),
        "osd_webview": {
            "ok": True,
            "available": bool(webview_probe["available"]),
            "pywebview_installed": bool(webview_probe["pywebview_installed"]),
            "webview2_runtime": bool(webview_probe["webview2_runtime"]),
            "active_backend": "webview" if webview_probe["available"] else "tk",
            "detail": webview_probe["detail"],
        },
        "duplex": _duplex_doctor_report(),
    }
    all_ok = (
        probes["platform"]["ok"]
        and probes["voice_extras"]["ok"]
        and probes["edge_daemon_loopback"]["ok"]
        and probes["sapi5_powershell"]["ok"]
    )
    return {"ok": all_ok, "probes": probes}


def _set_windows_app_id(app_id: str = "BoteX.Ears") -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(str(app_id))
    except Exception:
        pass


def cli_ears(argv: list[str]) -> int:
    """CLI entrypoint for `botex ears [--doctor] [--eval [--eval-days N] [--json]] [--model tiny|base|small] [--stt-languages pl,en|auto] [--no-tts] [--osd auto|webview|tk]`."""
    if "--eval" in argv:
        from botex.server.config import analytics_file
        from botex.voice.lane_eval import evaluate_voice_traces, format_report, load_voice_rows

        eval_days = 7
        for i, arg in enumerate(argv):
            if arg == "--eval-days" and i + 1 < len(argv):
                try:
                    eval_days = max(0, int(argv[i + 1]))
                except ValueError:
                    eval_days = 7
                break
            if arg.startswith("--eval-days="):
                try:
                    eval_days = max(0, int(arg.split("=", 1)[1]))
                except ValueError:
                    eval_days = 7
                break
        ledger_path = analytics_file().with_suffix(".jsonl")
        rows = load_voice_rows(ledger_path, since_days=eval_days)
        result = evaluate_voice_traces(rows)
        if "--json" in argv:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            print(format_report(result))
        return 0

    if "--doctor" in argv:
        report = run_doctor(require_win32=(sys.platform == "win32"))
        for name, info in report["probes"].items():
            mark = "PASS" if info.get("ok") else "FAIL"
            print(f"[{mark}] {name}: {info}")
        return 0 if report["ok"] else 1

    _set_windows_app_id("BoteX.Ears")
    log_path = None
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        log_path = configure_voice_logging()
    model_size = "small"
    if "--model" in argv:
        idx = argv.index("--model")
        if idx + 1 < len(argv):
            model_size = argv[idx + 1]
    use_tts = "--no-tts" not in argv
    use_earcons = "--no-earcons" not in argv
    stt_languages = _voice_stt_settings()["stt_languages"]
    if "--stt-languages" in argv:
        idx = argv.index("--stt-languages")
        if idx + 1 < len(argv):
            stt_languages = normalize_stt_languages(argv[idx + 1])
    osd_backend = None
    if "--osd" in argv:
        idx = argv.index("--osd")
        if idx + 1 < len(argv):
            osd_backend = normalize_osd_backend(argv[idx + 1])

    require_voice_environment(require_win32=True)
    tts_settings = _voice_tts_settings()
    audio_settings = _voice_audio_settings()
    resolved_output = None
    if not is_default_selection(audio_settings["audio_output_device"]):
        try:
            resolved_output = resolve_audio_device(audio_settings["audio_output_device"], "output")
        except Exception:
            resolved_output = None
    tts = (
        _build_default_tts(
            backend=tts_settings["configured_backend"],
            voice=tts_settings["tts_voice"],
            model_path=tts_settings["piper_model_path"],
            output_device=resolved_output,
        )
        if use_tts
        else None
    )
    stt = WhisperSTT(config=STTConfig(model_size=model_size, allowed_languages=stt_languages))
    log.info(
        "botex ears starting: model=%s stt_languages=%s log_path=%s",
        model_size,
        ",".join(stt_languages) or "auto",
        log_path or "unavailable",
    )
    app = BotexEarsApp(
        stt=stt,
        tts=tts,
        tts_backend=tts_settings["configured_backend"],
        tts_voice=tts_settings["tts_voice"],
        piper_model_path=tts_settings["piper_model_path"],
        audio_input_device=audio_settings["audio_input_device"],
        audio_output_device=audio_settings["audio_output_device"],
        osd_backend=osd_backend,
        earcons=EarconPlayer(
            enabled=use_earcons and earcons_enabled_from_env(),
            output_device=resolved_output,
        ),
    )
    app.run()
    return 0


__all__ = [
    "BotexEarsApp",
    "cli_ears",
    "configure_voice_logging",
    "get_foreground_window_title",
    "run_doctor",
]
