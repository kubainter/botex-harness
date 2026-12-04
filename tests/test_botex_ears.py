"""End-to-end mocked pipeline tests for `botex-ears` (Plan 039 Stage 3)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from botex.voice.app import BotexEarsApp, cli_ears, run_doctor
from botex.voice.intent_router import LocalDeferredQueue, ResourceCheck, VoiceIntentRouter
from botex.voice.osd_tk import TransientOSD
from botex.voice.tray_win32 import Win32TrayController
from botex.voice.types import (
    ActivationMode,
    STTResult,
    TriggerEvent,
    TriggerKind,
    VoiceEventName,
)


class _FakeRecorder:
    def __init__(self, samples: list[float]) -> None:
        self._samples = samples
        self.is_recording = False

    def start(self) -> None:
        self.is_recording = True

    def stop(self) -> list[float]:
        self.is_recording = False
        return list(self._samples)


class _FakeSTT:
    def __init__(self, result: STTResult) -> None:
        self._result = result

    def transcribe(self, samples: Any) -> STTResult:
        del samples
        return self._result


class _FakeTTS:
    def __init__(self) -> None:
        self.spoken: list[str] = []
        self.cancelled = 0
        self.shut_down = False

    def speak(self, text: str) -> None:
        self.spoken.append(text)

    def cancel(self) -> None:
        self.cancelled += 1

    def shutdown(self) -> None:
        self.shut_down = True


class _FakeTransport:
    def __init__(self, post_status: int = 200, post_body: Optional[Dict[str, Any]] = None) -> None:
        self.post_status = post_status
        self.post_body = post_body or {"ok": True, "order_id": "voice-abc123", "status": "QUEUED"}
        self.calls: List[Tuple[str, str, Optional[Dict[str, Any]]]] = []

    def __call__(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]],
        headers: Dict[str, str],
    ) -> Tuple[int, Dict[str, Any]]:
        del headers
        self.calls.append((method, path, body))
        if method == "GET" and path.startswith("/workspaces"):
            return 200, {"ok": True, "workspaces": [{"workspace_id": "ws-1", "local_admin": False}]}
        if method == "GET" and path == "/status":
            return 200, {"ok": True, "status": "connected"}
        if method == "GET" and path == "/harnesses":
            return 200, {"harnesses": ["botex", "zcode"]}
        if method == "POST" and path == "/orders":
            resp = dict(self.post_body)
            if body and "order_id" in body:
                resp["order_id"] = body["order_id"]
            return self.post_status, resp
        return 404, {"error": "not_found"}


def _seed_daemon(tmp_path: Path, token: str = "secret-loopback-tok-999") -> Path:
    swarm_home = tmp_path / ".swarm"
    swarm_home.mkdir(parents=True, exist_ok=True)
    (swarm_home / "edge_daemon.json").write_text(
        json.dumps({"port": 56902, "loopback_token": token}),
        encoding="utf-8",
    )
    return swarm_home


def test_e2e_ptt_edit_hold_queued_and_offline_buffered(tmp_path: Path) -> None:
    swarm_home = _seed_daemon(tmp_path)

    for http_status, body, expected_state in [
        (200, {"ok": True, "status": "QUEUED", "held": True}, VoiceEventName.QUEUED),
        (
            202,
            {"ok": True, "status": "buffered_offline", "held": True},
            VoiceEventName.BUFFERED_OFFLINE,
        ),
    ]:
        transport = _FakeTransport(post_status=http_status, post_body=body)
        router = VoiceIntentRouter(
            swarm_home=swarm_home,
            transport=transport,
            resource_probe=lambda: ResourceCheck(saturated=False, detail="ok"),
            deferred_queue=LocalDeferredQueue(swarm_home / "voice_deferred_queue.jsonl"),
        )
        tts = _FakeTTS()
        osd = TransientOSD()
        app = BotexEarsApp(
            recorder=_FakeRecorder([0.1, 0.2]),
            stt=_FakeSTT(
                STTResult(
                    text="edytuj plik readme i popraw opis",
                    language="pl",
                    duration_s=1.2,
                    confidence=0.92,
                )
            ),
            router=router,
            osd=osd,
            tts=tts,
            tray=Win32TrayController(),
            foreground_title_fn=lambda: "harness - VS Code",
            workspace_id="ws-1",
            workspace_is_git=True,
            swarm_home=swarm_home,
        )

        app.handle_trigger_event(TriggerEvent(kind=TriggerKind.PTT_PRESS, timestamp_s=1.0))
        outcome = app.handle_trigger_event(
            TriggerEvent(kind=TriggerKind.PTT_RELEASE, timestamp_s=1.8, hold_duration_s=0.8)
        )
        assert outcome is not None
        assert outcome.status == body["status"].lower()

        states: list[VoiceEventName] = []
        osd.drain_once(renderer=lambda c, _s=states: _s.append(c.state))
        assert states == [
            VoiceEventName.LISTENING,
            VoiceEventName.PROCESSING,
            expected_state,
        ]
        assert len(tts.spoken) == 1
        assert tts.cancelled == 1


def test_e2e_muted_mode_ignores_ptt(tmp_path: Path) -> None:
    swarm_home = _seed_daemon(tmp_path)
    tts = _FakeTTS()
    osd = TransientOSD()
    app = BotexEarsApp(
        recorder=_FakeRecorder([0.1]),
        stt=_FakeSTT(STTResult(text="status", language="pl", duration_s=0.5, confidence=0.9)),
        router=VoiceIntentRouter(swarm_home=swarm_home, transport=_FakeTransport()),
        osd=osd,
        tts=tts,
        tray=Win32TrayController(),
        swarm_home=swarm_home,
    )
    app.set_mode(ActivationMode.MUTED)
    assert (
        app.handle_trigger_event(TriggerEvent(kind=TriggerKind.PTT_PRESS, timestamp_s=1.0)) is None
    )
    assert (
        app.handle_trigger_event(TriggerEvent(kind=TriggerKind.PTT_RELEASE, timestamp_s=2.0))
        is None
    )
    assert tts.spoken == []


def test_run_doctor_never_leaks_loopback_token(tmp_path: Path, capsys) -> None:
    secret_tok = "ultra-secret-loopback-token-xyz"
    swarm_home = _seed_daemon(tmp_path, token=secret_tok)
    router = VoiceIntentRouter(
        swarm_home=swarm_home,
        transport=_FakeTransport(),
        resource_probe=lambda: ResourceCheck(saturated=False, detail="ok"),
    )
    report = run_doctor(swarm_home=swarm_home, require_win32=False, router=router)
    serialized = json.dumps(report)
    assert secret_tok not in serialized
    assert report["probes"]["edge_daemon_file"]["ok"] is True
    assert report["probes"]["edge_daemon_loopback"]["ok"] is True

    rc = cli_ears(["--doctor"])
    assert rc in (0, 1)
    out = capsys.readouterr().out
    assert secret_tok not in out
    assert "platform" in out
