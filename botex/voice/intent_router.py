"""Stage 2A of Plan 039 (`botex-ears` v2.2): voice intent router.

Thin closed-grammar decoder between STT and the edge daemon loopback. Safety
posture (Plan 039 invariants, non-negotiable):

* Voice never holds cloud credentials: every daemon call targets the hardened
  ``127.0.0.1`` loopback with the ``X-Loopback-Token`` from ``edge_daemon.json``,
  which is never logged, echoed into errors, or persisted elsewhere.
* Submission != execution: ``edit`` intents only ever submit held
  (``hold: true``) orders that land in Cloud as QUEUED (HTTP 200) or in the
  daemon's offline spool (HTTP 202 ``buffered_offline``). The router never
  spawns a harness itself and has no ``confirmation_id`` concept — the
  PWA/swarm dispatch act is the confirmation.
* Strict mode allowlist ``{readonly, plan, edit}`` regardless of workspace
  ``local_admin``; mutating/unknown modes and ``botex:<provider>`` sub-specs
  are rejected at parse time and again at dispatch time.
* Anything persisted (local deferred queue) is ``mask_secrets``-masked and
  TTL-bounded. Unpushed local repos are never redirected to Cloud.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from botex.voice.duplex import is_barge_in_phrase
from botex.voice.types import (
    ALLOWED_VOICE_MODE_MAP,
    Intent,
    IntentKind,
    STTResult,
    WorkOrderDraft,
)

try:
    from botex.edge.adapters import SUPPORTED_HARNESSES
    from botex.edge.host_os_driver import default_swarm_home
    from botex.tools.security import mask_secrets
except (ImportError, ValueError):  # pragma: no cover - flat edge-deploy layout
    from adapters import SUPPORTED_HARNESSES  # type: ignore
    from host_os_driver import default_swarm_home  # type: ignore
    from security import mask_secrets  # type: ignore

VOICE_ORDER_ID_PREFIX = "voice-"
VOICE_ORDER_ID_RE = re.compile(r"^voice-[0-9a-f]{12}$")
MAX_CONCURRENT_VOICE_SPAWNS = 1
DEFERRED_QUEUE_FILENAME = "voice_deferred_queue.jsonl"
DEFERRED_QUEUE_MAX_ENTRIES = 100
DEFERRED_QUEUE_TTL_S = 24 * 3600
LEGACY_DAEMON_HINT = (
    "legacy single-workspace daemon (no /orders route): "
    "enroll a workspace / run `botex edge --edge-daemon`"
)
LOOPBACK_TIMEOUT_S = 3.0
ASSISTANT_CHAT_TIMEOUT_S = 30.0
CONVERSATION_SESSION_TTL_S = 600.0
OFFLINE_CONVERSATION_REPLY_PL = "Jestem offline, tryb rozmowy niedostępny."

_GOAL_MAX_CHARS = 400
_REPO_HINT_MAX_CHARS = 64
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_PATH_CHARS_RE = re.compile(r'[\\/:*?"<>|]+')
_WS_RE = re.compile(r"\s+")
_PROVIDER_SUBSPEC_RE = re.compile(r"\b(?:botex|zcode|devin)\s*:\s*[a-z0-9_\-]+", re.IGNORECASE)
_BRIEF_SLUG_RE = re.compile(r"^slug:\s*(.+)\s*$", re.MULTILINE)

_STATUS_QUERY_PHRASES: Tuple[str, ...] = (
    "status",
    "co robią",
    "co robi",
    "co robia",
    "co się dzieje",
    "co sie dzieje",
    "jakie boty",
    "jakie workspace",
    "pokaż status",
    "pokaz status",
    "status botów",
    "status botow",
    "jaki status",
    "show status",
    "list bots",
    "what's running",
    "what is running",
)
_BACKLOG_PHRASES: Tuple[str, ...] = (
    "backlog",
    "do backloga",
    "na później",
    "na pozniej",
    "później",
    "pozniej",
    "odłóż",
    "odloz",
    "odroczone",
    "zapisz na później",
    "zapisz na pozniej",
)
_MODE_WORDS: Dict[str, str] = {
    "readonly": "readonly",
    "odczyt": "readonly",
    "tylko odczyt": "readonly",
    "plan": "plan",
    "zaplanuj": "plan",
    "planuj": "plan",
    "edit": "edit",
    "edytuj": "edit",
    "napraw": "edit",
    "fix": "edit",
    "zmień": "edit",
    "zmien": "edit",
    "usuń": "edit",
    "usun": "edit",
    "delete": "edit",
    "dodaj": "edit",
    "add": "edit",
    "destructive": "destructive",
    "full": "full",
    "yolo": "yolo",
    "fs_write": "fs_write",
    "fs write": "fs_write",
}
_HARNESS_WORDS: Dict[str, str] = {"botex": "botex", "zcode": "zcode", "devin": "devin"}

# Declarative allowlist of instant 0-ms local assistant control commands (Priler/jarvis inspired).
LOCAL_VOICE_COMMANDS: Dict[str, str] = {
    "stop": "cancel_tts",
    "cisza": "cancel_tts",
    "przestań": "cancel_tts",
    "przestan": "cancel_tts",
    "cicho": "cancel_tts",
    "nowa rozmowa": "reset_conversation",
    "resetuj rozmowę": "reset_conversation",
    "resetuj rozmowe": "reset_conversation",
    "wyczyść rozmowę": "reset_conversation",
    "wyczysc rozmowe": "reset_conversation",
    "poranny briefing": "morning_digest",
    "poranne podsumowanie": "morning_digest",
    "morning digest": "morning_digest",
    "morning briefing": "morning_digest",
}

ResourceProbe = Callable[[], "ResourceCheck"]
LoopbackTransport = Callable[
    [str, str, Optional[Dict[str, Any]], Dict[str, str]], Tuple[int, Dict[str, Any]]
]


@dataclass(frozen=True)
class LoopbackDaemonInfo:
    port: int
    token: str = field(repr=False)  # loopback credential never renders
    device_id: str = ""
    workspace_ids: Tuple[str, ...] = ()


@dataclass(frozen=True)
class DaemonProbe:
    status: str  # "ok" | "daemon_offline" | "legacy_daemon" | "daemon_error"
    detail: str = ""
    workspaces: Tuple[Dict[str, Any], ...] = ()
    info: Optional[LoopbackDaemonInfo] = field(default=None, repr=False)


@dataclass(frozen=True)
class DispatchOutcome:
    status: str  # dispatched|queued|buffered_offline|deferred_local|daemon_offline|legacy_daemon|answered|action_proposed|rejected|error
    order_id: str = ""
    detail: str = ""
    http_status: int = 0
    duplicate: bool = False
    queued_locally: bool = False
    proposed_draft: Optional[WorkOrderDraft] = None
    cost_hint: str = ""


@dataclass(frozen=True)
class ResourceCheck:
    saturated: bool = False
    detail: str = ""


def _has_injection_pattern(text: str) -> bool:
    try:
        from botex.skills.skills import has_injection_pattern
    except (ImportError, ValueError):
        try:
            from skills import has_injection_pattern  # type: ignore
        except (ImportError, ValueError):
            return True  # fail closed: no screen available, no dispatch
    return bool(has_injection_pattern(text))


def _new_voice_order_id() -> str:
    return f"{VOICE_ORDER_ID_PREFIX}{secrets.token_hex(6)}"


def _sanitize_repo_hint(title: str) -> str:
    cleaned = _PATH_CHARS_RE.sub(" ", _CONTROL_CHARS_RE.sub("", str(title or "")))
    cleaned = _WS_RE.sub(" ", cleaned).strip()[:_REPO_HINT_MAX_CHARS].strip()
    return mask_secrets(cleaned)


def discover_edge_daemon(swarm_home: Optional[Path] = None) -> Optional[LoopbackDaemonInfo]:
    """Locate the running edge daemon via its state file (never log the token).

    The repo contract writes the loopback port under ``"port"``; the
    ``"loopback_port"`` spelling appears only in the daemon's HTTP ``/status``
    body and is accepted here defensively for forward compatibility.
    """
    home = Path(swarm_home) if swarm_home is not None else default_swarm_home()
    try:
        state = json.loads((home / "edge_daemon.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(state, Mapping):
        return None
    try:
        port = int(state.get("port", state.get("loopback_port")) or 0)
    except (TypeError, ValueError):
        return None
    token = str(state.get("loopback_token") or "")
    if port <= 0 or not token:
        return None
    raw_ws = state.get("workspaces")
    workspace_ids = tuple(str(w) for w in raw_ws if str(w)) if isinstance(raw_ws, list) else ()
    return LoopbackDaemonInfo(
        port=port,
        token=token,
        device_id=str(state.get("device_id") or ""),
        workspace_ids=workspace_ids,
    )


def _urllib_transport(port: int, token: str, timeout_s: float) -> LoopbackTransport:
    def _call(
        method: str,
        path: str,
        body: Optional[Dict[str, Any]],
        headers: Dict[str, str],
    ) -> Tuple[int, Dict[str, Any]]:
        url = f"http://127.0.0.1:{port}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("X-Loopback-Token", token)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        for key, value in headers.items():
            req.add_header(key, value)
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                status = int(resp.status)
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            raw = exc.read()
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            parsed = {}
        return status, parsed if isinstance(parsed, dict) else {}

    return _call


class LocalDeferredQueue:
    """Bounded, masked, TTL-swept JSONL spool for voice intents that cannot
    reach the daemon right now (daemon offline, RAM/CPU guard, spawn budget).

    Entries never contain the loopback token or raw unmasked transcripts:
    free-text fields are re-masked on append. Replay/sync to Cloud is out of
    v1 scope by design (Plan 039 follow-up) — the file stays operator-readable.
    """

    def __init__(
        self,
        path: Path,
        *,
        max_entries: int = DEFERRED_QUEUE_MAX_ENTRIES,
        ttl_s: float = DEFERRED_QUEUE_TTL_S,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.path = Path(path)
        self.max_entries = max(1, int(max_entries))
        self.ttl_s = float(ttl_s)
        self._now = now

    def _load(self) -> List[Dict[str, Any]]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out: List[Dict[str, Any]] = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict):
                out.append(entry)
        return out

    def _save(self, entries: List[Dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries),
            encoding="utf-8",
            newline="\n",
        )
        os.replace(tmp, self.path)

    def _sweep(self, entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        now = self._now()
        kept = [e for e in entries if float(e.get("expires_at") or 0.0) > now]
        if len(kept) != len(entries):
            self._save(kept)
        return kept

    def append(self, entry: Mapping[str, Any]) -> Dict[str, Any]:
        now = self._now()
        record = dict(entry)
        for key in ("goal", "repo_hint", "detail", "reason"):
            if record.get(key):
                record[key] = mask_secrets(str(record[key]))
        record["created_at"] = now
        record["expires_at"] = now + self.ttl_s
        entries = self._sweep(self._load())
        entries.append(record)
        if len(entries) > self.max_entries:
            entries = entries[-self.max_entries :]
        self._save(entries)
        return record

    def entries(self) -> List[Dict[str, Any]]:
        return self._sweep(self._load())

    def replace_entries(self, entries: Sequence[Mapping[str, Any]]) -> None:
        self._save([dict(e) for e in entries])


def _win32_resource_probe() -> ResourceCheck:
    """Advisory RAM/CPU saturation check (warn-and-defer, never a hard gate).

    Lightweight Win32 primitives per Plan 039: ``GlobalMemoryStatusEx`` for
    memory pressure and two ``GetSystemTimes`` samples for CPU. Probe failures
    and non-Windows platforms report healthy — the guard must never block
    dispatch on its own instrumentation.
    """
    if sys.platform != "win32":
        return ResourceCheck(saturated=False, detail="resource_probe_unavailable")
    try:
        import ctypes

        class _MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        statex = _MEMORYSTATUSEX()
        statex.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(statex)):
            return ResourceCheck(saturated=False, detail="probe_failed")
        if statex.dwMemoryLoad >= 95:
            return ResourceCheck(saturated=True, detail=f"ram_saturated:{statex.dwMemoryLoad}%")
        if statex.ullAvailPhys < 512 * 1024 * 1024:
            return ResourceCheck(saturated=True, detail="ram_saturated:under_512mb_free")

        def _sample() -> Tuple[int, int, int]:
            idle, kern, user = (
                ctypes.c_ulonglong(),
                ctypes.c_ulonglong(),
                ctypes.c_ulonglong(),
            )
            if not ctypes.windll.kernel32.GetSystemTimes(
                ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user)
            ):
                raise OSError("GetSystemTimes failed")
            return int(idle.value), int(kern.value), int(user.value)

        idle1, kern1, user1 = _sample()
        time.sleep(0.2)
        idle2, kern2, user2 = _sample()
        total = (kern2 - kern1) + (user2 - user1)
        idle = idle2 - idle1
        if total > 0 and (total - idle) / total >= 0.90:
            return ResourceCheck(saturated=True, detail="cpu_saturated")
        return ResourceCheck(saturated=False)
    except Exception:
        return ResourceCheck(saturated=False, detail="probe_failed")


def check_host_resources() -> ResourceCheck:
    """Plan 039 RAM/CPU guard entry point (injectable via the router ctor)."""
    return _win32_resource_probe()


def _rejected(masked_transcript: str, reason: str) -> Intent:
    return Intent(
        kind=IntentKind.REJECTED,
        raw_transcript_masked=masked_transcript,
        rejection_reason=reason,
    )


_MEMORY_PROPOSAL_PREFIX_RE = re.compile(
    r"^\s*(?:zapami[eę]taj(?:\s*,?\s*[żz]e)?|remember(?:\s+that)?)\s+(.+)$",
    re.IGNORECASE,
)
_DEEP_RESEARCH_PREFIX_RE = re.compile(
    r"^\s*(?:zr[oó]b\s+research|przeanalizuj\s+temat|deep\s+research)\s*(?:na\s+temat|o|:)?\s+(.+)$",
    re.IGNORECASE,
)


def parse_voice_intent(
    stt: STTResult | str,
    *,
    foreground_window_title: str = "",
    workspace_id: str = "",
    workspace_is_git: bool | None = None,
) -> Intent:
    """Closed-grammar PL/EN decoder: transcript -> Intent (never a spawn).

    PTT acceptance is a presence gate, not a security gate — every transcript
    is screened for prompt-injection patterns and masked before it can become
    a goal. Control vocabulary (status/backlog/mode/harness) is a fixed
    allowlist; anything outside it falls through to the goal text unharmed.
    """
    if isinstance(stt, STTResult):
        if not stt.accepted:
            return _rejected(mask_secrets(stt.text or ""), stt.rejected_reason or "stt_rejected")
        text = stt.text
        language = stt.language or "pl"
    else:
        text = str(stt)
        language = "pl"
    text = (text or "").strip()
    if not text:
        return _rejected("", "empty_transcript")
    masked = mask_secrets(text)
    if _has_injection_pattern(text):
        return _rejected(masked, "injection_detected")
    lowered = " " + _WS_RE.sub(" ", masked.lower()) + " "
    stripped_lower = lowered.strip(" .,!?")
    if stripped_lower in LOCAL_VOICE_COMMANDS:
        return Intent(
            kind=IntentKind.LOCAL_ACTION,
            raw_transcript_masked=masked,
            language=language,
            local_action=LOCAL_VOICE_COMMANDS[stripped_lower],
        )
    if is_barge_in_phrase(masked):
        return Intent(
            kind=IntentKind.LOCAL_ACTION,
            raw_transcript_masked=masked,
            language=language,
            local_action="cancel",
        )

    mem_match = _MEMORY_PROPOSAL_PREFIX_RE.match(masked)
    if mem_match:
        proposal_text = mem_match.group(1).strip(" .,!?")
        if proposal_text:
            return Intent(
                kind=IntentKind.MEMORY_PROPOSAL,
                raw_transcript_masked=masked,
                language=language,
                reply_text=proposal_text,
            )

    research_match = _DEEP_RESEARCH_PREFIX_RE.match(masked)
    if research_match:
        topic = mask_secrets(research_match.group(1).strip(" .,!?"))[:_GOAL_MAX_CHARS]
        if topic:
            return Intent(
                kind=IntentKind.WORK_ORDER,
                raw_transcript_masked=masked,
                language=language,
                local_action="deep_research",
                reply_text=topic,
                draft=WorkOrderDraft(
                    order_id=_new_voice_order_id(),
                    target_harness="botex",
                    mode_request="readonly",
                    goal=topic,
                    workspace_id=workspace_id,
                    repo_hint=workspace_id,
                ),
            )

    if any(phrase in lowered for phrase in _STATUS_QUERY_PHRASES):
        return Intent(
            kind=IntentKind.STATUS_QUERY,
            raw_transcript_masked=masked,
            language=language,
        )
    backlog = any(phrase in lowered for phrase in _BACKLOG_PHRASES)

    if _PROVIDER_SUBSPEC_RE.search(lowered):
        return _rejected(masked, "provider_subspec_forbidden")
    if "antigravity" in lowered:
        return _rejected(masked, "antigravity_not_supported")

    harness = "botex"
    explicit_external_harness = False
    for word, name in _HARNESS_WORDS.items():
        if f" {word} " in lowered:
            harness = name
            if name != "botex":
                explicit_external_harness = True
            break

    candidates = {mapped for phrase, mapped in _MODE_WORDS.items() if f" {phrase} " in lowered}
    invalid = candidates - set(ALLOWED_VOICE_MODE_MAP)
    if invalid:
        return _rejected(masked, f"mode_not_allowed:{sorted(invalid)[0]}")

    # Free-form utterances without work-order control keywords route to the
    # read-only Voice Conversation Lane (Plan 070) instead of spawning an order.
    if not backlog and not candidates and not explicit_external_harness:
        return Intent(
            kind=IntentKind.CONVERSATION,
            raw_transcript_masked=masked,
            language=language,
        )

    if not candidates:
        mode = "readonly"
    elif "edit" in candidates:
        mode = "edit"
    elif "plan" in candidates:
        mode = "plan"
    else:
        mode = "readonly"

    # Strip only the unambiguous control phrases; mode/harness words stay in
    # the goal so stripping cannot mangle the instruction itself.
    goal_text = f" {_WS_RE.sub(' ', masked)} "
    for phrase in sorted(set(_STATUS_QUERY_PHRASES) | set(_BACKLOG_PHRASES), key=len, reverse=True):
        goal_text = re.sub(rf"\b{re.escape(phrase)}\b", " ", goal_text, flags=re.IGNORECASE)
    goal = _WS_RE.sub(" ", goal_text).strip() or masked
    goal = goal[:_GOAL_MAX_CHARS]

    warnings: List[str] = []
    if mode == "edit" and workspace_is_git is False:
        # Daemon hard-rejects edit on non-git roots (non_git_edit_unsupported);
        # warn before submission so the OSD contract card can show it.
        warnings.append("non_git_edit_unsupported")

    draft = WorkOrderDraft(
        order_id=_new_voice_order_id(),
        goal=goal,
        mode_request=mode,
        target_harness=harness,
        workspace_id=str(workspace_id or "").strip(),
        repo_hint=_sanitize_repo_hint(foreground_window_title),
        hold=backlog or mode == "edit",
        warnings=tuple(warnings),
    )
    kind = IntentKind.BACKLOG if backlog else IntentKind.WORK_ORDER
    return Intent(kind=kind, raw_transcript_masked=masked, language=language, draft=draft)


def _pick_workspace_id(workspaces: Tuple[Dict[str, Any], ...]) -> str:
    fallback = ""
    for ws in workspaces:
        if not isinstance(ws, dict):
            continue
        ws_id = str(ws.get("workspace_id") or "").strip()
        if not ws_id:
            continue
        if str(ws.get("state") or "") == "enrolled":
            return ws_id
        if not fallback:
            fallback = ws_id
    return fallback


class VoiceIntentRouter:
    """Binds parsed intents to the loopback daemon with fail-stop degradation:
    daemon offline or host saturation defers to the masked local queue, a
    legacy daemon fails closed, and nothing ever dispatches from the router
    process itself."""

    def __init__(
        self,
        *,
        swarm_home: Optional[Path] = None,
        transport: Optional[LoopbackTransport] = None,
        resource_probe: Optional[ResourceProbe] = None,
        now: Callable[[], float] = time.time,
        deferred_queue: Optional[LocalDeferredQueue] = None,
        max_concurrent_voice_spawns: int = MAX_CONCURRENT_VOICE_SPAWNS,
        loopback_timeout_s: float = LOOPBACK_TIMEOUT_S,
        assistant_timeout_s: float = ASSISTANT_CHAT_TIMEOUT_S,
        conversation_session_ttl_s: float = CONVERSATION_SESSION_TTL_S,
    ) -> None:
        self._swarm_home = Path(swarm_home) if swarm_home is not None else default_swarm_home()
        self._injected_transport = transport
        self._resource_probe = resource_probe
        self._now = now
        self._loopback_timeout_s = float(loopback_timeout_s)
        self._assistant_timeout_s = float(assistant_timeout_s)
        self._conversation_session_ttl_s = max(1.0, float(conversation_session_ttl_s))
        self._conversation_lock = threading.Lock()
        self._conversation_session_id = ""
        self._conversation_last_ts = 0.0
        self._max_concurrent_voice_spawns = max(1, int(max_concurrent_voice_spawns))
        self._spawn_lock = threading.Lock()
        self._in_flight_spawns: set[str] = set()
        self._deferred_queue = deferred_queue or LocalDeferredQueue(
            self._swarm_home / DEFERRED_QUEUE_FILENAME, now=now
        )

    def _transport(self, info: LoopbackDaemonInfo) -> LoopbackTransport:
        if self._injected_transport is not None:
            return self._injected_transport
        return _urllib_transport(info.port, info.token, self._loopback_timeout_s)

    def _assistant_transport(self, info: LoopbackDaemonInfo) -> LoopbackTransport:
        if self._injected_transport is not None:
            return self._injected_transport
        return _urllib_transport(info.port, info.token, self._assistant_timeout_s)

    def probe_daemon(self) -> DaemonProbe:
        info = discover_edge_daemon(self._swarm_home)
        if info is None:
            return DaemonProbe(status="daemon_offline", detail="edge_daemon.json_missing")
        try:
            status, body = self._transport(info)("GET", "/workspaces", None, {})
        except Exception:
            return DaemonProbe(status="daemon_offline", detail="loopback_unreachable", info=info)
        if status == 404:
            # Single-workspace legacy loopback serves only /status and /control;
            # it cannot take /orders at all — fail closed with the fix hint.
            return DaemonProbe(status="legacy_daemon", detail=LEGACY_DAEMON_HINT, info=info)
        if status != 200 or not bool(body.get("ok")):
            return DaemonProbe(
                status="daemon_error",
                detail=mask_secrets(str(body.get("error") or f"http_{status}")),
                info=info,
            )
        workspaces = tuple(w for w in (body.get("workspaces") or []) if isinstance(w, dict))
        return DaemonProbe(status="ok", workspaces=workspaces, info=info)

    def _default_workspace_id(self) -> str:
        probe = self.probe_daemon()
        if probe.status != "ok":
            return ""
        return _pick_workspace_id(probe.workspaces)

    def _defer_local(
        self,
        draft: WorkOrderDraft,
        order_id: str,
        mode: str,
        harness: str,
        hold: bool,
        reason: str,
        outcome_status: str,
    ) -> DispatchOutcome:
        self._deferred_queue.append(
            {
                "kind": "voice_deferred",
                "order_id": order_id,
                "workspace_id": draft.workspace_id,
                "goal": draft.goal,
                "mode_request": mode,
                "target_harness": harness,
                "repo_hint": draft.repo_hint,
                "hold": hold,
                "reason": reason,
            }
        )
        return DispatchOutcome(
            outcome_status, order_id=order_id, detail=reason, queued_locally=True
        )

    @staticmethod
    def _map_response(
        hold: bool, order_id: str, status: int, resp: Dict[str, Any]
    ) -> DispatchOutcome:
        ok = bool(resp.get("ok"))
        if hold:
            resp_status = str(resp.get("status") or "").strip().lower()
            if ok and status == 200 and resp_status == "queued":
                return DispatchOutcome("queued", order_id=order_id, http_status=200)
            if ok and status == 202 and resp_status == "buffered_offline":
                return DispatchOutcome("buffered_offline", order_id=order_id, http_status=202)
            # A daemon that ignores `hold` would locally dispatch the order;
            # without an explicit held-submit ack we never claim submission.
            detail = mask_secrets(str(resp.get("error") or resp.get("status") or f"http_{status}"))
            return DispatchOutcome("error", order_id=order_id, http_status=status, detail=detail)
        if ok and status == 200:
            return DispatchOutcome(
                "dispatched",
                order_id=order_id,
                http_status=200,
                duplicate=bool(resp.get("duplicate")),
            )
        detail = mask_secrets(str(resp.get("error") or f"http_{status}"))
        return DispatchOutcome("error", order_id=order_id, http_status=status, detail=detail)

    def dispatch_draft(self, draft: WorkOrderDraft) -> DispatchOutcome:
        mode = str(draft.mode_request or "").strip().lower()
        # Strict allowlist regardless of workspace local_admin (Plan 039 §4).
        if mode not in ALLOWED_VOICE_MODE_MAP:
            return DispatchOutcome("rejected", detail=f"mode_not_allowed:{mode or 'missing'}")
        harness = str(draft.target_harness or "botex").strip().lower()
        if ":" in harness:
            return DispatchOutcome("rejected", detail="provider_subspec_forbidden")
        if harness not in SUPPORTED_HARNESSES:
            reason = (
                "antigravity_not_supported"
                if harness.startswith("antigravity")
                else "unsupported_harness"
            )
            return DispatchOutcome("rejected", detail=reason)
        order_id = (
            draft.order_id
            if VOICE_ORDER_ID_RE.match(draft.order_id or "")
            else _new_voice_order_id()
        )
        # Submission != execution: edit is always held, even on a hand-built draft.
        hold = bool(draft.hold) or mode == "edit"

        check = (self._resource_probe or _win32_resource_probe)()
        if check.saturated:
            return self._defer_local(
                draft,
                order_id,
                mode,
                harness,
                hold,
                f"resource_saturated:{check.detail}",
                "deferred_local",
            )

        probe = self.probe_daemon()
        if probe.status == "daemon_offline":
            return self._defer_local(
                draft,
                order_id,
                mode,
                harness,
                hold,
                f"daemon_offline:{probe.detail}",
                "daemon_offline",
            )
        if probe.status != "ok" or probe.info is None:
            # Legacy daemon / broken auth: fail closed — replaying cannot fix
            # either condition, so nothing is queued.
            return DispatchOutcome(probe.status, order_id=order_id, detail=probe.detail)

        workspace_id = str(draft.workspace_id or "").strip()
        if not workspace_id:
            workspace_id = _pick_workspace_id(probe.workspaces)
        if not workspace_id:
            return DispatchOutcome("error", order_id=order_id, detail="missing_workspace_id")

        body: Dict[str, Any] = {
            "order_id": order_id,
            "workspace_id": workspace_id,
            "goal": draft.goal,
            "mode_request": mode,
            "target_harness": harness,
            "repo_hint": draft.repo_hint,
            "hold": hold,
        }
        if draft.bot_slug:
            body["bot_slug"] = draft.bot_slug
        headers = {
            "X-Loopback-Token": probe.info.token,
            "Idempotency-Key": draft.idempotency_key or order_id,
        }

        spawn_registered = False
        if not hold:
            with self._spawn_lock:
                if len(self._in_flight_spawns) >= self._max_concurrent_voice_spawns:
                    return self._defer_local(
                        draft, order_id, mode, harness, hold, "voice_spawn_busy", "deferred_local"
                    )
                self._in_flight_spawns.add(order_id)
                spawn_registered = True
        try:
            try:
                status, resp = self._transport(probe.info)("POST", "/orders", body, headers)
            except Exception:
                return self._defer_local(
                    draft,
                    order_id,
                    mode,
                    harness,
                    hold,
                    "daemon_offline:loopback_unreachable",
                    "daemon_offline",
                )
            return self._map_response(hold, order_id, status, resp)
        finally:
            if spawn_registered:
                with self._spawn_lock:
                    self._in_flight_spawns.discard(order_id)

    def _local_status_bits(self) -> str:
        briefs_dir = Path(
            os.environ.get("BOTEX_SWARM_BRIEFS_DIR") or self._swarm_home / "bot_briefs"
        )
        try:
            brief_files = sorted(briefs_dir.glob("*.md"))
        except OSError:
            brief_files = []
        slugs: List[str] = []
        for path in brief_files[:5]:
            slug = path.stem
            try:
                match = _BRIEF_SLUG_RE.search(path.read_text(encoding="utf-8", errors="replace"))
                if match:
                    slug = match.group(1).strip()
            except OSError:
                pass
            slugs.append(slug)
        active_orders = 0
        try:
            data = json.loads((self._swarm_home / "active_orders.json").read_text(encoding="utf-8"))
            orders = data.get("orders", data) if isinstance(data, dict) else {}
            if isinstance(orders, dict):
                active_orders = sum(
                    1
                    for v in orders.values()
                    if isinstance(v, dict) and not v.get("terminal_status")
                )
        except (OSError, ValueError):
            pass
        bits: List[str] = []
        if slugs:
            bits.append(f"Bots briefed: {len(brief_files)} ({', '.join(slugs)}).")
        else:
            bits.append("No local bot briefs.")
        bits.append(f"Active local orders: {active_orders}.")
        return " ".join(bits)

    def submit_memory_proposal(
        self,
        proposal_text: str,
        *,
        workspace_id: str = "",
    ) -> DispatchOutcome:
        """Forward an explicit voice memory proposal to Edge loopback HITL queue."""
        masked = mask_secrets((proposal_text or "").strip())
        if not masked:
            return DispatchOutcome("rejected", detail="empty_proposal")
        info = discover_edge_daemon(self._swarm_home)
        if info is None:
            return DispatchOutcome("offline", detail="edge_daemon_offline", http_status=503)
        payload: Dict[str, Any] = {
            "text": masked,
            "origin": "voice_proposal",
        }
        if workspace_id:
            payload["workspace_id"] = workspace_id
        try:
            status, body = self._assistant_transport(info)(
                "POST", "/assistant/memory-proposal", payload, {}
            )
        except Exception:
            return DispatchOutcome("offline", detail="loopback_unreachable", http_status=503)
        if 200 <= status < 300 and body.get("ok"):
            return DispatchOutcome("proposed", detail="pending_hitl", http_status=status)
        return DispatchOutcome(
            "error",
            detail=str(body.get("error") or "proposal_failed"),
            http_status=status,
        )

    def submit_deep_research(
        self,
        topic: str,
        *,
        workspace_id: str = "",
    ) -> Tuple[str, DispatchOutcome]:
        """Dispatch a proposal-gated deep_research run over Edge loopback."""
        masked = mask_secrets((topic or "").strip())
        if not masked:
            return "", DispatchOutcome("rejected", detail="empty_topic")
        info = discover_edge_daemon(self._swarm_home)
        if info is None:
            return (
                "Demon Edge jest offline — nie można uruchomić deep research.",
                DispatchOutcome("offline", detail="edge_daemon_offline", http_status=503),
            )
        payload: Dict[str, Any] = {"topic": masked}
        if workspace_id:
            payload["workspace_id"] = workspace_id
        try:
            status, body = self._assistant_transport(info)(
                "POST", "/assistant/deep-research", payload, {}
            )
        except Exception:
            return (
                "Demon Edge jest nieosiągalny.",
                DispatchOutcome("offline", detail="loopback_unreachable", http_status=503),
            )
        if 200 <= status < 300 and body.get("ok"):
            osd_summary = mask_secrets(str(body.get("osd_summary") or ""))[:400]
            detail = str(body.get("artifact_ref") or "deep_research")
            return osd_summary, DispatchOutcome("answered", detail=detail, http_status=status)
        return (
            "Nie udało się ukończyć deep research.",
            DispatchOutcome(
                "error",
                detail=str(body.get("error") or "deep_research_failed"),
                http_status=status,
            ),
        )

    def confirm_mcp_tool(
        self,
        approval_id: str,
        *,
        cancel: bool = False,
    ) -> DispatchOutcome:
        """Confirm or cancel a pending mutating MCP tool proposal via Edge loopback."""
        clean_id = (approval_id or "").strip()
        if not clean_id:
            return DispatchOutcome("rejected", detail="missing_approval_id")
        info = discover_edge_daemon(self._swarm_home)
        if info is None:
            return DispatchOutcome("offline", detail="edge_daemon_offline", http_status=503)
        payload: Dict[str, Any] = {"approval_id": clean_id}
        if cancel:
            payload["action"] = "cancel"
        try:
            status, body = self._assistant_transport(info)(
                "POST", "/assistant/mcp-confirm", payload, {}
            )
        except Exception:
            return DispatchOutcome("offline", detail="loopback_unreachable", http_status=503)
        if 200 <= status < 300 and body.get("ok"):
            return DispatchOutcome(
                "cancelled" if cancel else "executed",
                detail=mask_secrets(str(body.get("result_text") or body.get("status") or "")),
                order_id=clean_id,
                http_status=status,
            )
        return DispatchOutcome(
            "rejected" if status == 409 else "error",
            detail=str(body.get("error") or body.get("status") or "mcp_confirm_failed"),
            order_id=clean_id,
            http_status=status,
        )

    def answer_status_query(self) -> str:
        """Compose a status answer from loopback reads and local files only.

        Cloud-wide/bot-personal-backlog reads stay out of v1 scope (Plan 039):
        no cloud credential exists on this path at any point.
        """
        parts: List[str] = []
        info = discover_edge_daemon(self._swarm_home)
        if info is None:
            parts.append("Daemon offline (edge_daemon.json missing).")
        else:
            try:
                transport = self._transport(info)
                status, body = transport("GET", "/status", None, {})
                if status == 200 and bool(body.get("ok")):
                    parts.append(
                        f"Daemon running, pid {body.get('pid')}, device {body.get('device_id')}."
                    )
                    if bool(body.get("draining")):
                        parts.append("Daemon is draining.")
                else:
                    parts.append("Daemon reachable but not healthy.")
                ws_status, ws_body = transport("GET", "/workspaces", None, {})
                if ws_status == 200 and bool(ws_body.get("ok")):
                    labels = [
                        str(w.get("label") or w.get("workspace_id") or "?")
                        for w in (ws_body.get("workspaces") or [])
                        if isinstance(w, dict)
                    ]
                    parts.append(f"Workspaces: {', '.join(labels) or 'none'}.")
                h_status, h_body = transport("GET", "/harnesses", None, {})
                if h_status == 200 and bool(h_body.get("ok")):
                    names = [
                        str(h.get("harness_id") or "?")
                        for h in (h_body.get("harnesses") or [])
                        if isinstance(h, dict)
                    ]
                    parts.append(f"Harnesses: {', '.join(names) or 'none'}.")
            except Exception:
                parts.append("Daemon offline (loopback unreachable).")
        parts.append(self._local_status_bits())
        return mask_secrets(" ".join(parts))

    def send_assistant_chat(
        self,
        text: str,
        *,
        workspace_id: str = "",
        locale: str = "pl-PL",
        turn_id: str = "",
    ) -> Tuple[str, DispatchOutcome]:
        """Forward a conversational utterance to local Edge Daemon POST /assistant/chat.

        Never holds cloud credentials and never spools offline turns to
        LocalDeferredQueue — offline returns immediately with Polish feedback.
        """
        masked_text = mask_secrets((text or "").strip())
        if not masked_text:
            return "", DispatchOutcome("rejected", detail="empty_transcript")

        info = discover_edge_daemon(self._swarm_home)
        if info is None:
            return (
                OFFLINE_CONVERSATION_REPLY_PL,
                DispatchOutcome("offline", detail="edge_daemon_offline", http_status=503),
            )

        now_ts = self._now()
        with self._conversation_lock:
            if (
                self._conversation_session_id
                and (now_ts - self._conversation_last_ts) > self._conversation_session_ttl_s
            ):
                self._conversation_session_id = ""
            active_session_id = self._conversation_session_id

        ws_id = str(workspace_id or "").strip() or (
            info.workspace_ids[0] if info.workspace_ids else ""
        )
        payload: Dict[str, Any] = {
            "text": masked_text,
            "locale": str(locale or "pl-PL"),
        }
        if active_session_id:
            payload["session_id"] = active_session_id
        if ws_id:
            payload["workspace_id"] = ws_id
        if turn_id:
            payload["turn_id"] = str(turn_id).strip()

        try:
            status, body = self._assistant_transport(info)("POST", "/assistant/chat", payload, {})
        except Exception:
            return (
                OFFLINE_CONVERSATION_REPLY_PL,
                DispatchOutcome("offline", detail="loopback_unreachable", http_status=503),
            )

        if status == 503 or bool(body.get("offline")) or body.get("error") == "offline":
            return (
                OFFLINE_CONVERSATION_REPLY_PL,
                DispatchOutcome("offline", detail="offline", http_status=status or 503),
            )
        if status == 404:
            return (
                "Lokalny demon Edge nie obsługuje jeszcze trybu rozmowy.",
                DispatchOutcome("legacy_daemon", detail=LEGACY_DAEMON_HINT, http_status=404),
            )
        if status == 504:
            return (
                "Chmura nie odpowiedziała na czas. Spróbuj ponownie.",
                DispatchOutcome("error", detail="assistant_timeout", http_status=504),
            )
        if status == 200 and bool(body.get("ok")):
            reply = mask_secrets(str(body.get("reply") or "").strip())
            returned_sid = str(body.get("session_id") or "").strip()
            with self._conversation_lock:
                if returned_sid:
                    self._conversation_session_id = returned_sid
                self._conversation_last_ts = self._now()
            model_name = mask_secrets(str(body.get("model") or ""))
            raw_card = body.get("action_card")
            if isinstance(raw_card, dict) and str(raw_card.get("goal") or "").strip():
                card_goal = mask_secrets(str(raw_card.get("goal") or "").strip())[:400]
                card_mode = (
                    "edit"
                    if str(raw_card.get("mode") or "").strip().lower() == "edit"
                    else "readonly"
                )
                card_harness = str(raw_card.get("target_harness") or "botex").strip().lower()
                if card_harness not in {"botex", "devin", "zcode", "claude", "codex"}:
                    card_harness = "botex"
                card_ws = str(raw_card.get("workspace_id") or ws_id or "").strip()
                card_repo = _sanitize_repo_hint(str(raw_card.get("repo_hint") or ""))
                card_cost = mask_secrets(str(raw_card.get("cost_hint") or "").strip())[:40]
                oid = _new_voice_order_id()
                proposed = WorkOrderDraft(
                    order_id=oid,
                    goal=card_goal,
                    mode_request=card_mode,
                    target_harness=card_harness,
                    workspace_id=card_ws,
                    repo_hint=card_repo,
                    hold=True,
                    idempotency_key=f"voice-card:{oid}",
                )
                return (
                    reply or f"Przygotowałem propozycję zlecenia: {card_goal}",
                    DispatchOutcome(
                        "action_proposed",
                        order_id=oid,
                        detail=model_name,
                        http_status=200,
                        proposed_draft=proposed,
                        cost_hint=card_cost,
                    ),
                )
            return (
                reply or "Gotowe.",
                DispatchOutcome("answered", detail=model_name, http_status=200),
            )

        err = mask_secrets(str(body.get("error") or body.get("detail") or f"http_{status}"))
        return (
            f"Nie udało się uzyskać odpowiedzi: {err}",
            DispatchOutcome("error", detail=err, http_status=status),
        )

    @staticmethod
    def _parse_assistant_sse_lines(
        lines: Sequence[bytes | str] | Any,
        on_delta: Optional[Callable[[str], None]] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        """Parse loopback SSE lines (`event: delta|done|error`) into a final payload."""
        event_name = ""
        data_lines: List[str] = []
        deltas: List[str] = []
        final_body: Optional[Dict[str, Any]] = None
        final_status = 200

        def _flush_event() -> None:
            nonlocal event_name, data_lines, final_body, final_status
            if not data_lines:
                event_name = ""
                return
            raw_data = "\n".join(data_lines)
            data_lines = []
            ev = event_name or "message"
            event_name = ""
            try:
                parsed = json.loads(raw_data)
            except json.JSONDecodeError:
                return
            if not isinstance(parsed, dict):
                return
            if ev == "delta":
                piece = mask_secrets(str(parsed.get("delta") or ""))
                if piece:
                    deltas.append(piece)
                    if on_delta is not None:
                        try:
                            on_delta(piece)
                        except Exception:
                            pass
            elif ev == "done":
                final_body = parsed
                final_status = 200
            elif ev == "error":
                final_body = parsed
                final_status = (
                    503
                    if parsed.get("offline") is True or parsed.get("error") == "offline"
                    else 504
                    if parsed.get("error") == "assistant_timeout"
                    else 502
                )

        for raw_line in lines:
            line = (
                raw_line.decode("utf-8", errors="replace")
                if isinstance(raw_line, (bytes, bytearray))
                else str(raw_line)
            )
            line = line.rstrip("\r\n")
            if not line:
                _flush_event()
                continue
            if line.startswith(":"):
                continue
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        _flush_event()

        if final_body is not None:
            if final_body.get("ok") and not str(final_body.get("reply") or "").strip() and deltas:
                final_body = dict(final_body)
                final_body["reply"] = "".join(deltas)
            return final_status, final_body
        if deltas:
            return 200, {"ok": True, "reply": "".join(deltas)}
        return 502, {"ok": False, "error": "empty_stream"}

    def _finalize_assistant_response(
        self,
        status: int,
        body: Dict[str, Any],
        *,
        ws_id: str,
    ) -> Tuple[str, DispatchOutcome]:
        if status == 503 or bool(body.get("offline")) or body.get("error") == "offline":
            return (
                OFFLINE_CONVERSATION_REPLY_PL,
                DispatchOutcome("offline", detail="offline", http_status=status or 503),
            )
        if status == 404:
            return (
                "Lokalny demon Edge nie obsługuje jeszcze trybu rozmowy.",
                DispatchOutcome("legacy_daemon", detail=LEGACY_DAEMON_HINT, http_status=404),
            )
        if status == 504:
            return (
                "Chmura nie odpowiedziała na czas. Spróbuj ponownie.",
                DispatchOutcome("error", detail="assistant_timeout", http_status=504),
            )
        if status == 200 and bool(body.get("ok")):
            reply = mask_secrets(str(body.get("reply") or "").strip())
            returned_sid = str(body.get("session_id") or "").strip()
            with self._conversation_lock:
                if returned_sid:
                    self._conversation_session_id = returned_sid
                self._conversation_last_ts = self._now()
            model_name = mask_secrets(str(body.get("model") or ""))
            raw_card = body.get("action_card")
            if isinstance(raw_card, dict) and str(raw_card.get("goal") or "").strip():
                card_goal = mask_secrets(str(raw_card.get("goal") or "").strip())[:400]
                card_mode = (
                    "edit"
                    if str(raw_card.get("mode") or "").strip().lower() == "edit"
                    else "readonly"
                )
                card_harness = str(raw_card.get("target_harness") or "botex").strip().lower()
                if card_harness not in {"botex", "devin", "zcode", "claude", "codex"}:
                    card_harness = "botex"
                card_ws = str(raw_card.get("workspace_id") or ws_id or "").strip()
                card_repo = _sanitize_repo_hint(str(raw_card.get("repo_hint") or ""))
                card_cost = mask_secrets(str(raw_card.get("cost_hint") or "").strip())[:40]
                oid = _new_voice_order_id()
                proposed = WorkOrderDraft(
                    order_id=oid,
                    goal=card_goal,
                    mode_request=card_mode,
                    target_harness=card_harness,
                    workspace_id=card_ws,
                    repo_hint=card_repo,
                    hold=True,
                    idempotency_key=f"voice-card:{oid}",
                )
                return (
                    reply or f"Przygotowałem propozycję zlecenia: {card_goal}",
                    DispatchOutcome(
                        "action_proposed",
                        order_id=oid,
                        detail=model_name,
                        http_status=200,
                        proposed_draft=proposed,
                        cost_hint=card_cost,
                    ),
                )
            return (
                reply or "Gotowe.",
                DispatchOutcome("answered", detail=model_name, http_status=200),
            )
        err = mask_secrets(str(body.get("error") or body.get("detail") or f"http_{status}"))
        return (
            f"Nie udało się uzyskać odpowiedzi: {err}",
            DispatchOutcome("error", detail=err, http_status=status),
        )

    def send_assistant_chat_stream(
        self,
        text: str,
        *,
        on_delta: Optional[Callable[[str], None]] = None,
        workspace_id: str = "",
        locale: str = "pl-PL",
        turn_id: str = "",
    ) -> Tuple[str, DispatchOutcome]:
        """Stream conversational reply from local Edge Daemon POST /assistant/chat.

        Emits masked text deltas via ``on_delta`` as they arrive over loopback
        SSE and gracefully falls back to single-shot JSON when using an
        injected transport or an older daemon.
        """
        if self._injected_transport is not None:
            reply, outcome = self.send_assistant_chat(
                text, workspace_id=workspace_id, locale=locale, turn_id=turn_id
            )
            if outcome.status == "answered" and reply and on_delta is not None:
                try:
                    on_delta(reply)
                except Exception:
                    pass
            return reply, outcome

        masked_text = mask_secrets((text or "").strip())
        if not masked_text:
            return "", DispatchOutcome("rejected", detail="empty_transcript")

        info = discover_edge_daemon(self._swarm_home)
        if info is None:
            return (
                OFFLINE_CONVERSATION_REPLY_PL,
                DispatchOutcome("offline", detail="edge_daemon_offline", http_status=503),
            )

        now_ts = self._now()
        with self._conversation_lock:
            if (
                self._conversation_session_id
                and (now_ts - self._conversation_last_ts) > self._conversation_session_ttl_s
            ):
                self._conversation_session_id = ""
            active_session_id = self._conversation_session_id

        ws_id = str(workspace_id or "").strip() or (
            info.workspace_ids[0] if info.workspace_ids else ""
        )
        payload: Dict[str, Any] = {
            "text": masked_text,
            "locale": str(locale or "pl-PL"),
            "stream": True,
        }
        if active_session_id:
            payload["session_id"] = active_session_id
        if ws_id:
            payload["workspace_id"] = ws_id
        if turn_id:
            payload["turn_id"] = str(turn_id).strip()

        url = f"http://127.0.0.1:{info.port}/assistant/chat"
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "X-Loopback-Token": info.token,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self._assistant_timeout_s) as resp:
                status = int(resp.status)
                ctype = str(resp.headers.get("Content-Type") or "").lower()
                if "text/event-stream" in ctype:
                    st, body = self._parse_assistant_sse_lines(resp, on_delta=on_delta)
                    return self._finalize_assistant_response(st, body, ws_id=ws_id)
                raw = resp.read().decode("utf-8", errors="replace")
                body = json.loads(raw) if raw.strip() else {}
                reply, outcome = self._finalize_assistant_response(
                    status, body if isinstance(body, dict) else {}, ws_id=ws_id
                )
                if outcome.status == "answered" and reply and on_delta is not None:
                    try:
                        on_delta(reply)
                    except Exception:
                        pass
                return reply, outcome
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read().decode("utf-8", errors="replace")
                body = json.loads(raw) if raw.strip() else {}
            except Exception:
                body = {}
            return self._finalize_assistant_response(
                int(exc.code), body if isinstance(body, dict) else {}, ws_id=ws_id
            )
        except Exception:
            return (
                OFFLINE_CONVERSATION_REPLY_PL,
                DispatchOutcome("offline", detail="loopback_unreachable", http_status=503),
            )

    def confirm_draft(self, draft: WorkOrderDraft) -> DispatchOutcome:
        """Promote a confirmed Action Card draft into a real QUEUED WorkOrder via /orders.

        Always enforces ``hold=True`` so confirmed voice cards land in Cloud as ``QUEUED``
        (or in the Edge Daemon offline spool as ``buffered_offline``). If the local Edge
        Daemon itself is unreachable, persists the confirmed draft to ``LocalDeferredQueue``
        for automatic replay once the daemon comes back online.
        """
        held_draft = replace(draft, hold=True)
        outcome = self.dispatch_draft(held_draft)
        if outcome.status in ("daemon_offline", "error") and outcome.http_status in (0, 503):
            self._deferred_queue.append(
                {
                    "kind": "voice_confirmed_deferred",
                    "order_id": held_draft.order_id,
                    "goal": held_draft.goal,
                    "mode_request": held_draft.mode_request,
                    "target_harness": held_draft.target_harness,
                    "workspace_id": held_draft.workspace_id,
                    "repo_hint": held_draft.repo_hint,
                    "idempotency_key": held_draft.idempotency_key,
                }
            )
            return DispatchOutcome(
                "deferred_local",
                order_id=held_draft.order_id,
                detail="saved_to_local_deferred_queue",
                queued_locally=True,
            )
        return outcome

    def replay_deferred_queue(self) -> int:
        """Replay confirmed drafts from LocalDeferredQueue into the live Edge Daemon /orders spool."""
        pending = self._deferred_queue.entries()
        if not pending:
            return 0
        probe = self.probe_daemon()
        if probe.status != "ok":
            return 0
        remaining: List[Dict[str, Any]] = []
        replayed = 0
        for item in pending:
            if item.get("kind") != "voice_confirmed_deferred":
                remaining.append(item)
                continue
            oid = str(item.get("order_id") or "") or _new_voice_order_id()
            draft = WorkOrderDraft(
                order_id=oid,
                goal=str(item.get("goal") or ""),
                mode_request=str(item.get("mode_request") or "readonly"),
                target_harness=str(item.get("target_harness") or "botex"),
                workspace_id=str(item.get("workspace_id") or "") or self._default_workspace_id(),
                repo_hint=str(item.get("repo_hint") or ""),
                hold=True,
                idempotency_key=str(item.get("idempotency_key") or f"voice-card:{oid}"),
            )
            res = self.dispatch_draft(draft)
            if res.status in ("queued", "dispatched", "buffered_offline"):
                replayed += 1
            else:
                remaining.append(item)
        if replayed > 0:
            self._deferred_queue.replace_entries(remaining)
        return replayed

    def reset_conversation_session(self) -> None:
        with self._conversation_lock:
            self._conversation_session_id = ""
            self._conversation_last_ts = 0.0

    def process(
        self,
        stt: STTResult | str,
        *,
        foreground_window_title: str = "",
        workspace_id: str = "",
        workspace_is_git: bool | None = None,
        turn_id: str = "",
    ) -> Tuple[Intent, DispatchOutcome]:
        ws_id = str(workspace_id or "").strip() or self._default_workspace_id()
        intent = parse_voice_intent(
            stt,
            foreground_window_title=foreground_window_title,
            workspace_id=ws_id,
            workspace_is_git=workspace_is_git,
        )
        if intent.kind == IntentKind.REJECTED:
            return intent, DispatchOutcome("rejected", detail=intent.rejection_reason)
        if intent.kind == IntentKind.LOCAL_ACTION:
            if intent.local_action == "reset_conversation":
                self.reset_conversation_session()
                return (
                    replace(intent, reply_text="Rozpoczynam nową rozmowę."),
                    DispatchOutcome("answered", detail="reset_conversation"),
                )
            if intent.local_action == "morning_digest":
                return (
                    replace(intent, reply_text=""),
                    DispatchOutcome("answered", detail="morning_digest"),
                )
            return (
                replace(intent, reply_text="Zatrzymano."),
                DispatchOutcome("answered", detail=intent.local_action),
            )
        if intent.kind == IntentKind.MEMORY_PROPOSAL:
            outcome = self.submit_memory_proposal(
                intent.reply_text or intent.raw_transcript_masked,
                workspace_id=ws_id,
            )
            if outcome.status == "proposed":
                return (
                    replace(
                        intent,
                        reply_text="Zapisałem propozycję do zatwierdzenia w panelu HITL.",
                    ),
                    outcome,
                )
            return (
                replace(
                    intent,
                    reply_text="Nie udało się zapisać propozycji — demon Edge jest offline.",
                ),
                outcome,
            )
        if intent.kind == IntentKind.STATUS_QUERY:
            answer = self.answer_status_query()
            return replace(intent, status_answer=answer), DispatchOutcome("answered")
        if intent.kind == IntentKind.CONVERSATION:
            locale = (
                "pl-PL"
                if str(intent.language or "pl").lower().startswith("pl")
                else intent.language
            )
            reply, outcome = self.send_assistant_chat(
                intent.raw_transcript_masked,
                workspace_id=ws_id,
                locale=locale,
                turn_id=turn_id,
            )
            if outcome.proposed_draft is not None:
                return replace(intent, reply_text=reply, draft=outcome.proposed_draft), outcome
            return replace(intent, reply_text=reply), outcome
        draft = intent.draft
        if intent.local_action == "deep_research":
            reply, outcome = self.submit_deep_research(
                intent.reply_text or intent.raw_transcript_masked,
                workspace_id=ws_id,
            )
            return replace(intent, reply_text=reply), outcome
        if draft is None:  # defensive: WORK_ORDER/BACKLOG always carry a draft
            return intent, DispatchOutcome("error", detail="missing_draft")
        outcome = self.dispatch_draft(draft)
        if outcome.order_id and outcome.order_id != draft.order_id:
            intent = replace(intent, draft=replace(draft, order_id=outcome.order_id))
        return intent, outcome


def localize_status_pl(status_text: str) -> str:
    """Convert English status readout into natural Polish for local Piper TTS."""
    out = str(status_text or "")
    replacements = (
        ("Daemon offline (edge_daemon.json missing).", "Demon Edge jest offline."),
        ("Daemon offline (loopback unreachable).", "Demon Edge jest nieosiągalny."),
        ("Daemon reachable but not healthy.", "Demon Edge odpowiada, ale zgłasza problem."),
        ("Daemon is draining.", "Demon jest w trakcie zamykania."),
        ("No local bot briefs.", "Brak lokalnych briefów botów."),
        ("Daemon running,", "Demon Edge działa,"),
        ("Workspaces:", "Przestrzenie robocze:"),
        ("Harnesses:", "Agenty:"),
        ("Bots briefed:", "Liczba botów z briefem:"),
        ("Active local orders:", "Aktywne lokalne zlecenia:"),
    )
    for src, dst in replacements:
        out = out.replace(src, dst)
    return out


__all__ = [
    "ASSISTANT_CHAT_TIMEOUT_S",
    "CONVERSATION_SESSION_TTL_S",
    "DEFERRED_QUEUE_FILENAME",
    "DEFERRED_QUEUE_MAX_ENTRIES",
    "DEFERRED_QUEUE_TTL_S",
    "DaemonProbe",
    "DispatchOutcome",
    "LEGACY_DAEMON_HINT",
    "LOCAL_VOICE_COMMANDS",
    "LocalDeferredQueue",
    "LoopbackDaemonInfo",
    "LoopbackTransport",
    "MAX_CONCURRENT_VOICE_SPAWNS",
    "OFFLINE_CONVERSATION_REPLY_PL",
    "ResourceCheck",
    "ResourceProbe",
    "VOICE_ORDER_ID_PREFIX",
    "VOICE_ORDER_ID_RE",
    "VoiceIntentRouter",
    "check_host_resources",
    "discover_edge_daemon",
    "localize_status_pl",
    "parse_voice_intent",
    "_win32_resource_probe",
]
