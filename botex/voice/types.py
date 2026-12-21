"""Shared Stage-1 contract types for `botex.voice` (`botex-ears` v2.2).

Pinned in Stage 1B so Stage 2A (`intent_router.py`) and Stage 2B (`tts_win32.py`,
`osd_tk.py`, `tray_win32.py`) code against identical enums, payloads, and protocols.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, Optional, Protocol, Tuple


class ActivationMode(str, Enum):
    PTT = "ptt"
    WAKE_WORD = "wake_word"
    MUTED = "muted"


class TriggerKind(str, Enum):
    PTT_PRESS = "ptt_press"
    PTT_RELEASE = "ptt_release"
    CONFIRM = "confirm"
    CANCEL = "cancel"
    WAKE_WORD = "wake_word"


class VoiceEventName(str, Enum):
    LISTENING = "listening"
    PROCESSING = "processing"
    CONTRACT = "contract"
    DISPATCHED = "dispatched"
    QUEUED = "queued"
    BUFFERED_OFFLINE = "buffered_offline"
    ERROR = "error"
    HIDDEN = "hidden"


class IntentKind(str, Enum):
    STATUS_QUERY = "status_query"
    CONVERSATION = "conversation"
    LOCAL_ACTION = "local_action"
    WORK_ORDER = "work_order"
    BACKLOG = "backlog"
    MEMORY_PROPOSAL = "memory_proposal"
    REJECTED = "rejected"


ALLOWED_VOICE_MODES: Tuple[str, ...] = ("readonly", "plan", "edit")
ALLOWED_VOICE_MODE_MAP: Dict[str, str] = {m: m for m in ALLOWED_VOICE_MODES}


@dataclass(frozen=True)
class TriggerEvent:
    kind: TriggerKind
    timestamp_s: float
    hold_duration_s: float = 0.0
    detail: str = ""


@dataclass(frozen=True)
class STTResult:
    text: str
    language: str
    duration_s: float
    confidence: float
    avg_logprob: float = 0.0
    no_speech_prob: float = 0.0
    compression_ratio: float = 1.0
    rejected_reason: Optional[str] = None
    language_probability: float = 0.0

    @property
    def accepted(self) -> bool:
        return self.rejected_reason is None and bool(self.text.strip())


@dataclass(frozen=True)
class WorkOrderDraft:
    order_id: str
    goal: str
    mode_request: str
    target_harness: str = "botex"
    workspace_id: str = ""
    repo_hint: str = ""
    hold: bool = False
    bot_slug: str = ""
    idempotency_key: str = ""
    warnings: Tuple[str, ...] = ()


@dataclass(frozen=True)
class Intent:
    kind: IntentKind
    raw_transcript_masked: str
    language: str = "pl"
    draft: Optional[WorkOrderDraft] = None
    status_answer: str = ""
    reply_text: str = ""
    local_action: str = ""
    rejection_reason: str = ""


@dataclass(frozen=True)
class OSDContractCard:
    state: VoiceEventName
    title: str
    body: str = ""
    repo_hint: str = ""
    target_label: str = "botex"
    mode_label: str = ""
    countdown_s: int = 0
    show_actions: bool = False
    order_id: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
    sticky: bool = False
    streaming: bool = False
    dismissible: bool = False


class TTSProtocol(Protocol):
    def speak(self, text: str) -> None: ...

    def cancel(self) -> None: ...

    def shutdown(self) -> None: ...


class TriggerSource(Protocol):
    def register_handlers(
        self,
        *,
        on_trigger: Callable[[TriggerEvent], None],
    ) -> None: ...

    def start(self) -> None: ...

    def stop(self) -> None: ...


__all__ = [
    "ALLOWED_VOICE_MODES",
    "ALLOWED_VOICE_MODE_MAP",
    "ActivationMode",
    "Intent",
    "IntentKind",
    "OSDContractCard",
    "STTResult",
    "TTSProtocol",
    "TriggerEvent",
    "TriggerKind",
    "TriggerSource",
    "VoiceEventName",
    "WorkOrderDraft",
]
