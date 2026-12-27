# SPDX-License-Identifier: Apache-2.0
"""Opt-in, ACL-checked Swarm Channel bridge for internal BoteX workers."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Optional

from botex.core import swarm_store
from botex.tools.security import mask_secrets, wrap_untrusted_content

MAX_WORKER_CHANNEL_POSTS = 3
MAX_CHANNEL_READ_LIMIT = 50
MAX_CHANNEL_PAYLOAD_BYTES = 16_384

_UNTRUSTED_CHANNEL_RE = re.compile(
    r"^<untrusted_channel_message[^>]*>\s*\n?(.*?)\s*\n?</untrusted_channel_message>\s*$",
    re.DOTALL | re.IGNORECASE,
)


def _strip_channel_wrap(text: str) -> str:
    m = _UNTRUSTED_CHANNEL_RE.match(text)
    return m.group(1) if m else text


def _validate_channel_scope(
    channel_id: str,
    expected_channel_id: Optional[str],
) -> tuple[str, Optional[Dict[str, Any]]]:
    """Fail closed unless the task explicitly opted into this exact channel_id."""
    expected = swarm_store.sanitize_identifier(str(expected_channel_id or ""))
    if not expected:
        return "", {
            "ok": False,
            "error": "CHANNEL_NOT_OPTED_IN",
            "detail": "Worker task did not opt into a Swarm Channel.",
        }
    requested = swarm_store.sanitize_identifier(str(channel_id or "")) or expected
    if requested != expected:
        return "", {
            "ok": False,
            "error": "CHANNEL_SCOPE_DENIED",
            "detail": f"Worker may only access assigned channel '{expected}'.",
        }
    return expected, None


def worker_channel_messages(
    channel_id: str = "",
    *,
    expected_channel_id: Optional[str] = None,
    limit: int = 20,
    after: Optional[str] = None,
    after_seq: Optional[int] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Read messages from the worker's single assigned Swarm Channel.

    ``after_seq`` is a monotonic rowid cursor — unlike the ``after`` ISO
    timestamp it never skips messages sharing one ``created_at`` value.
    """
    scoped_id, err = _validate_channel_scope(channel_id, expected_channel_id)
    if err is not None:
        return err

    channel = swarm_store.get_channel(scoped_id, db_path=db_path)
    if channel is None:
        return {"ok": False, "error": "CHANNEL_NOT_FOUND", "channel_id": scoped_id}

    lim = max(1, min(int(limit or 20), MAX_CHANNEL_READ_LIMIT))
    seq_cursor = None
    if after_seq is not None and not isinstance(after_seq, bool):
        seq_cursor = int(after_seq)
    raw_msgs = swarm_store.list_channel_messages(
        scoped_id,
        limit=lim,
        after=after or None,
        after_seq=seq_cursor,
        db_path=db_path,
    )

    out_msgs: list[Dict[str, Any]] = []
    used_bytes = 0
    truncated = False
    for msg in raw_msgs:
        sender = str(msg.get("sender_slug") or "unknown")
        origin = str(msg.get("sender_origin") or "")
        inner = _strip_channel_wrap(str(msg.get("content") or ""))
        masked = mask_secrets(inner)
        wrapped = wrap_untrusted_content(
            masked,
            tag="untrusted_channel_message",
            sender=sender,
            channel=scoped_id,
            origin=origin,
        )
        entry: Dict[str, Any] = {
            "message_id": str(msg.get("message_id") or ""),
            "seq": int(msg.get("seq") or 0),
            "sender_slug": sender,
            "sender_origin": origin,
            "content": wrapped,
            "created_at": str(msg.get("created_at") or ""),
        }
        entry_bytes = len(json.dumps(entry, ensure_ascii=False).encode("utf-8"))
        if used_bytes + entry_bytes > MAX_CHANNEL_PAYLOAD_BYTES:
            truncated = True
            break
        used_bytes += entry_bytes
        out_msgs.append(entry)

    return {
        "ok": True,
        "channel_id": scoped_id,
        "count": len(out_msgs),
        "messages": out_msgs,
        "truncated": truncated,
    }


def worker_channel_post(
    channel_id: str = "",
    content: str = "",
    *,
    expected_channel_id: Optional[str] = None,
    sender_slug: str = "",
    sender_origin: str = "botex-worker",
    post_count: int = 0,
    max_posts: int = MAX_WORKER_CHANNEL_POSTS,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Post a secret-masked, untrusted message to the assigned Swarm Channel."""
    scoped_id, err = _validate_channel_scope(channel_id, expected_channel_id)
    if err is not None:
        return err

    cap = max(0, int(max_posts))
    if int(post_count) >= cap:
        return {
            "ok": False,
            "error": "CHANNEL_POST_CAP_EXCEEDED",
            "detail": f"Per-task channel post limit ({cap}) reached.",
        }

    clean_sender = swarm_store.sanitize_identifier(str(sender_slug or ""))
    if not clean_sender:
        return {
            "ok": False,
            "error": "INVALID_SENDER",
            "detail": "Worker sender_slug is required for ACL-checked channel posts.",
        }

    masked_content = mask_secrets(str(content or ""))
    res = swarm_store.post_channel_message(
        scoped_id,
        clean_sender,
        masked_content,
        sender_origin=str(sender_origin or "botex-worker"),
        untrusted=True,
        bypass_acl=False,
        db_path=db_path,
    )
    if not res.get("ok"):
        return {
            "ok": False,
            "error": str(res.get("error") or "CHANNEL_POST_FAILED"),
            "channel_id": scoped_id,
        }
    return {
        "ok": True,
        "message_id": res.get("message_id"),
        "channel_id": scoped_id,
        "sender_slug": clean_sender,
        "created_at": res.get("created_at"),
    }
