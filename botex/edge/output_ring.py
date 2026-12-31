# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Bounded output rings, durable edge state stores, orphan worktree hygiene.

Extracted from ``botex/edge/runner.py`` (Plan 142).
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from botex.tools.security import mask_secrets

_LOG = logging.getLogger("botex.edge")

_OUTPUT_TAIL_MAX_LINES = 200
_OUTPUT_TAIL_MAX_BYTES = 16_384
_OUTPUT_RING_MAX_BYTES = 1_048_576


# ---------------------------------------------------------------------------
# Durable edge state (F5 active orders + offline work_order_event outbox)
# ---------------------------------------------------------------------------


def _atomic_write_json_0600(path: Path, payload: Any) -> None:
    """Atomically write ``payload`` as JSON with owner-only permissions (0600)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    if os.name != "nt":
        fd, tmp_name = tempfile.mkstemp(
            dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp"
        )
        tmp_path = Path(tmp_name)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, target)
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
    try:
        from botex.edge.credentials import _tighten_acl_windows

        _tighten_acl_windows(target)
    except Exception:
        pass


class EdgeActiveOrdersStore:
    """Durable ``active_orders.json`` keyed by ``order_id`` (F5).

    Every mutation re-reads the file first so several workspace agents of one
    daemon can share the same store without losing each other's records.
    """

    def __init__(self, path: Optional[Path]) -> None:
        self.path = Path(path) if path is not None else None
        self.idem_path = (
            self.path.with_name(f"{self.path.stem}_idem.json") if self.path is not None else None
        )

    def _read(self) -> Dict[str, Any]:
        if self.path is None or not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return {}
        if not isinstance(data, dict):
            return {}
        orders = data.get("orders", data)
        return orders if isinstance(orders, dict) else {}

    def _write(self, orders: Dict[str, Any]) -> None:
        if self.path is None:
            return
        try:
            _atomic_write_json_0600(self.path, orders)
        except OSError as exc:
            _LOG.debug("active_orders persist failed (%s)", type(exc).__name__)

    def get(self, order_id: str) -> Optional[Dict[str, Any]]:
        rec = self._read().get(str(order_id))
        return dict(rec) if isinstance(rec, dict) else None

    def upsert(self, record: Dict[str, Any]) -> None:
        order_id = str(record.get("order_id") or "").strip()
        if not order_id:
            return
        orders = self._read()
        orders[order_id] = dict(record)
        self._write(orders)

    def update_fields(self, order_id: str, **fields: Any) -> None:
        key = str(order_id or "").strip()
        if not key:
            return
        orders = self._read()
        rec = orders.get(key)
        if not isinstance(rec, dict):
            return
        rec.update(fields)
        orders[key] = rec
        self._write(orders)

    def remove(self, order_id: str) -> None:
        key = str(order_id or "").strip()
        orders = self._read()
        if key in orders:
            del orders[key]
            self._write(orders)

    def list_orders(self) -> Dict[str, Any]:
        return {k: dict(v) for k, v in self._read().items() if isinstance(v, dict)}

    def _read_idem(self) -> Dict[str, Any]:
        if self.idem_path is None or not self.idem_path.is_file():
            return {}
        try:
            data = json.loads(self.idem_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def get_idempotency(self, idem_key: str) -> Optional[Dict[str, Any]]:
        key = str(idem_key or "").strip()
        if not key:
            return None
        rec = self._read_idem().get(key)
        return dict(rec) if isinstance(rec, dict) else None

    def set_idempotency(self, idem_key: str, order_id: str, response: Dict[str, Any]) -> None:
        key = str(idem_key or "").strip()
        if not key or self.idem_path is None:
            return
        records = self._read_idem()
        records[key] = {"order_id": str(order_id or ""), "response": dict(response)}
        if len(records) > 1000:
            oldest = list(records.keys())[: len(records) - 1000]
            for old_k in oldest:
                records.pop(old_k, None)
        try:
            _atomic_write_json_0600(self.idem_path, records)
        except OSError as exc:
            _LOG.debug("active_orders_idem persist failed (%s)", type(exc).__name__)

    def last_seqs(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for oid, rec in self._read().items():
            if not isinstance(rec, dict):
                continue
            try:
                out[str(oid)] = int(rec.get("last_seq") or 0)
            except (TypeError, ValueError):
                continue
        return out


class _OutputRing:
    """Bounded, thread-safe last-N-byte buffer for one captured child stream."""

    __slots__ = ("_buf", "_lock", "_max_bytes")

    def __init__(self, max_bytes: int = _OUTPUT_RING_MAX_BYTES) -> None:
        self._max_bytes = max(1, int(max_bytes))
        self._buf = bytearray()
        self._lock = threading.Lock()

    def append(self, chunk: bytes) -> None:
        with self._lock:
            self._buf.extend(chunk)
            if len(self._buf) > self._max_bytes:
                del self._buf[: len(self._buf) - self._max_bytes]

    def tail_bytes(self, limit: int) -> bytes:
        n = int(limit)
        if n <= 0:
            return b""
        with self._lock:
            if n >= len(self._buf):
                return bytes(self._buf)
            return bytes(self._buf[-n:])


def _drain_stream(stream: Any, ring: _OutputRing) -> None:
    """Blocking drainer: keeps only the last ``ring`` cap bytes; closes on EOF.

    Runs on a daemon thread (never the event loop) — avoids pipe-buffer
    deadlocks while bounding memory. EOF may be delayed by grandchildren
    inheriting the pipe write end; callers join with a timeout.
    """
    if stream is None:
        return
    try:
        while True:
            chunk = stream.read(65_536)
            if not chunk:
                break
            ring.append(chunk)
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _join_drainers(drainers: Any, timeout_s: float = 10.0) -> None:
    for thread in drainers:
        try:
            thread.join(timeout=timeout_s)
        except Exception:
            pass


def _tail_from_rings(
    rings: Any,
    max_lines: int = _OUTPUT_TAIL_MAX_LINES,
    max_bytes: int = _OUTPUT_TAIL_MAX_BYTES,
) -> str:
    """Masked output tail from bounded ``_OutputRing`` capture buffers."""
    chunks: List[str] = []
    for ring in rings:
        if ring is None:
            continue
        raw = ring.tail_bytes(max_bytes)
        if raw:
            chunks.append(raw.decode("utf-8", errors="replace"))
    combined = "\n".join(chunks).strip()
    if not combined:
        return ""
    lines = combined.splitlines()[-max_lines:]
    raw_lines = "\n".join(lines).encode("utf-8", errors="replace")
    if len(raw_lines) > max_bytes:
        raw_lines = raw_lines[-max_bytes:]
    return str(mask_secrets(raw_lines.decode("utf-8", errors="replace")))


def _cleanup_order_worktree(real_root: Path, wt_path: Path) -> None:
    """Best-effort removal of a finished order worktree under ``swarm/wip``."""
    try:
        resolved_wt = wt_path.resolve()
        resolved_root = real_root.resolve()
        if resolved_wt == resolved_root or not resolved_wt.exists():
            return
    except OSError:
        return
    try:
        from botex.edge.host_os_driver import _rmtree_with_retries, _run_git

        if (resolved_root / ".git").exists():
            _run_git(
                resolved_root, ["worktree", "remove", "--force", str(resolved_wt)], check=False
            )
        if resolved_wt.exists():
            _rmtree_with_retries(resolved_wt)
    except Exception:
        pass


def _worktree_is_dirty(wt_path: Path) -> bool:
    """True when a worktree still holds uncommitted work; fails closed on errors.

    Losing unverified agent output is irreversible, so any ``git status``
    failure (missing repo, git unavailable, spawn error) is treated as dirty.
    """
    try:
        resolved = wt_path.resolve()
        if not resolved.exists():
            return False
        from botex.edge.host_os_driver import _run_git

        res = _run_git(resolved, ["status", "--porcelain"], check=False, timeout_s=30.0)
        if res.returncode != 0:
            return True
        return bool(str(res.stdout or "").strip())
    except Exception:
        return True


def _reconcile_orphan_worktrees(
    workspaces: List[Dict[str, Any]],
    active_orders: Dict[str, Any],
) -> int:
    """Prune ``swarm/wip/<order_id>/e<N>`` git worktrees that have no active order record."""
    removed = 0
    try:
        from botex.edge.host_os_driver import _list_git_worktrees, _rmtree_with_retries, _run_git
    except ImportError:
        return 0
    active_ids = {str(oid).strip() for oid in (active_orders or {}) if str(oid).strip()}
    for ws in workspaces:
        root_str = str(ws.get("root") or "").strip()
        if not root_str:
            continue
        real_root = Path(root_str)
        if not (real_root / ".git").exists():
            continue
        try:
            resolved_root = real_root.resolve()
        except OSError:
            continue
        pruned_any = False
        for entry in _list_git_worktrees(resolved_root):
            branch_ref = str(entry.get("branch") or "")
            if not branch_ref.startswith("refs/heads/swarm/wip/"):
                continue
            parts = branch_ref.split("/")
            order_id = parts[4] if len(parts) >= 5 else ""
            if not order_id or order_id in active_ids:
                continue
            wt_raw = str(entry.get("worktree") or "").strip()
            if not wt_raw:
                continue
            wt_path = Path(wt_raw).resolve()
            if wt_path == resolved_root:
                continue
            if _worktree_is_dirty(wt_path):
                # Uncommitted agent work is irrecoverable once the worktree is
                # gone — leave dirty orphans for Supervisor / checkpointing.
                _LOG.warning(
                    "reconcile: keeping dirty orphan worktree %s (uncommitted changes)",
                    wt_path,
                )
                continue
            _run_git(resolved_root, ["worktree", "remove", "--force", str(wt_path)], check=False)
            if wt_path.exists():
                _rmtree_with_retries(wt_path)
            removed += 1
            pruned_any = True
        if pruned_any:
            _run_git(resolved_root, ["worktree", "prune"], check=False)
    return removed
