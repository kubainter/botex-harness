"""Native Windows 11 SAPI5 TTS via a persistent PowerShell host subprocess (`botex-ears`).

Zero extra pip dependencies: uses built-in Windows `System.Speech.Synthesis.SpeechSynthesizer`
inside a single persistent `powershell.exe -NoProfile -STA` child process speaking line-based
commands (`SPEAK <b64>` / `CANCEL` / `QUIT`). Killing/restarting the child gives clean cancel.
"""

from __future__ import annotations

import atexit
import base64
import queue
import subprocess
import sys
import threading
from typing import Any, Callable, Optional

_PS_TTS_SCRIPT = r"""
Add-Type -AssemblyName System.Speech
$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
$pl = $synth.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Culture.Name -like 'pl*' } | Select-Object -First 1
if ($pl) {
    $synth.SelectVoice($pl.VoiceInfo.Name)
    [Console]::Out.WriteLine("VOICE_SELECTED:pl")
} else {
    [Console]::Out.WriteLine("VOICE_SELECTED:default")
}
[Console]::Out.Flush()
while (($line = [Console]::In.ReadLine()) -ne $null) {
    if ($line -eq "QUIT") { break }
    if ($line -eq "CANCEL") {
        $synth.SpeakAsyncCancelAll()
        continue
    }
    if ($line.StartsWith("SPEAK ")) {
        $b64 = $line.Substring(6)
        try {
            $bytes = [Convert]::FromBase64String($b64)
            $text = [System.Text.Encoding]::UTF8.GetString($bytes)
            $synth.SpeakAsyncCancelAll()
            [void]$synth.SpeakAsync($text)
        } catch {}
    }
}
$synth.Dispose()
"""

_MAX_TTS_CHARS = 400


def _sanitize_tts_text(text: str) -> str:
    cleaned = " ".join(str(text or "").split()).strip()
    if len(cleaned) > _MAX_TTS_CHARS:
        cleaned = cleaned[:_MAX_TTS_CHARS].rstrip() + "..."
    return cleaned


def _default_spawn_powershell() -> subprocess.Popen[str]:
    if sys.platform != "win32":
        raise RuntimeError("Win32 SAPI5 TTS requires Windows")
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.Popen(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-STA",
            "-Command",
            _PS_TTS_SCRIPT,
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        bufsize=1,
        creationflags=creationflags,
    )


class Win32SapiTTS:
    """Async queued SAPI5 TTS speaker implementing `TTSProtocol`."""

    def __init__(
        self,
        *,
        spawn_fn: Optional[Callable[[], Any]] = None,
        enabled: bool = True,
    ) -> None:
        self._spawn_fn = spawn_fn or _default_spawn_powershell
        self._enabled = bool(enabled)
        self._lock = threading.Lock()
        self._proc: Any = None
        self._voice_notice: str = ""
        self._queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self._stop_event = threading.Event()
        self._worker = threading.Thread(
            target=self._run_worker,
            name="botex-ears-tts-worker",
            daemon=True,
        )
        self._worker.start()
        atexit.register(self.shutdown)

    @property
    def voice_notice(self) -> str:
        return self._voice_notice

    def _ensure_process(self) -> Any:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return self._proc
            proc = self._spawn_fn()
            self._proc = proc
            if getattr(proc, "stdout", None) is not None:
                try:
                    header = proc.stdout.readline().strip()
                    if header == "VOICE_SELECTED:default":
                        self._voice_notice = "Polish SAPI5 voice not installed; using default voice"
                    elif header == "VOICE_SELECTED:pl":
                        self._voice_notice = ""
                except Exception:
                    pass
            return proc

    def _send_line(self, line: str) -> None:
        proc = self._ensure_process()
        stdin = getattr(proc, "stdin", None)
        if stdin is None:
            return
        try:
            stdin.write(line + "\n")
            stdin.flush()
        except Exception:
            self._kill_process()

    def _kill_process(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is None:
            return
        try:
            stdin = getattr(proc, "stdin", None)
            if stdin is not None:
                try:
                    stdin.write("QUIT\n")
                    stdin.flush()
                    stdin.close()
                except Exception:
                    pass
            proc.terminate()
            proc.wait(timeout=1.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _run_worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                cmd, payload = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                if cmd == "SHUTDOWN":
                    self._kill_process()
                    return
                if not self._enabled:
                    continue
                if cmd == "CANCEL":
                    self._send_line("CANCEL")
                elif cmd == "SPEAK":
                    b64 = base64.b64encode(payload.encode("utf-8")).decode("ascii")
                    self._send_line(f"SPEAK {b64}")
            finally:
                self._queue.task_done()

    def speak(self, text: str) -> None:
        cleaned = _sanitize_tts_text(text)
        if not cleaned or not self._enabled or self._stop_event.is_set():
            return
        self._queue.put(("SPEAK", cleaned))

    def cancel(self) -> None:
        """Cancel active utterance and drop any pending queued speech."""
        while True:
            try:
                self._queue.get_nowait()
                self._queue.task_done()
            except queue.Empty:
                break
        if self._enabled and not self._stop_event.is_set():
            self._queue.put(("CANCEL", ""))

    def shutdown(self) -> None:
        if self._stop_event.is_set():
            return
        self._stop_event.set()
        self._queue.put(("SHUTDOWN", ""))
        self._worker.join(timeout=2.0)
        self._kill_process()


__all__ = [
    "Win32SapiTTS",
]
