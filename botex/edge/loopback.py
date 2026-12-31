# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Loopback IPC: offline outbox ring, pending-order spool, HTTP auth/IO helpers,
OS PID create-time probes, and edge-daemon probe/attach helpers.

Extracted from ``botex/edge/runner.py`` (Plan 142). Monkeypatchable runner
names (``_pending_loopback_spool``, ``_mask_recursive``,
``_WORK_ORDER_EVENT_TYPE``) are late-bound through ``_runner``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from botex.edge import runner as _runner
from botex.edge.host_os_driver import (
    SingleInstanceLock,
    SingleInstanceLockError,
    cancel_process_tree,
    default_swarm_home,
)

_LOG = logging.getLogger("botex.edge")

_OUTBOX_MAX_LINES = 10_000
_PID_CTIME_TOLERANCE_S = 0.01
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

# F6: secret-bearing env vars never reach spawned harness children; the
# SWARM_* namespace is reserved for supervisor-only state.
_SCRUB_ENV_EXACT = frozenset(
    {
        "BOTEX_EDGE_TOKEN",
        "BOTEX_ACCESS_TOKEN",
        "BOTEX_CREDENTIALS_DIR",
    }
)
_SCRUB_ENV_PREFIXES = ("SWARM_",)


class EdgeOutboxBuffer:
    """Bounded JSONL ring of offline ``work_order_event`` frames (10k lines)."""

    MAX_LINES = _OUTBOX_MAX_LINES

    def __init__(self, path: Optional[Path], max_lines: int = _OUTBOX_MAX_LINES) -> None:
        self.path = Path(path) if path is not None else None
        self.max_lines = max(1, int(max_lines))
        self._line_count: Optional[int] = None
        # Hysteresis: tiny caps (e.g. tests) compact as soon as they overflow;
        # production-sized caps absorb a 20% margin before rewriting the file.
        self._compact_threshold = (
            self.max_lines + 1
            if self.max_lines < 50
            else max(self.max_lines + 1, int(self.max_lines * 1.2))
        )

    def pending(self) -> List[Dict[str, Any]]:
        if self.path is None or not self.path.is_file():
            return []
        out: List[Dict[str, Any]] = []
        try:
            lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        for line in lines[-self.max_lines :]:
            line = line.strip()
            if not line:
                continue
            try:
                frame = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(frame, dict):
                out.append(frame)
        return out

    def append(self, frame: Dict[str, Any]) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(frame, ensure_ascii=False)
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            if self._line_count is None:
                self._line_count = self._count_lines()
            self._line_count += 1
            if self._line_count > self._compact_threshold:
                self._enforce_bound()
        except OSError as exc:
            self._line_count = None
            _LOG.debug("edge_outbox append failed (%s)", type(exc).__name__)

    def _count_lines(self) -> int:
        """Physical line count on disk; ``0`` when the file is absent."""
        if self.path is None or not self.path.is_file():
            return 0
        with open(self.path, "rb") as fh:
            return sum(1 for _ in fh)

    def _enforce_bound(self) -> None:
        try:
            if self.path is None:
                return
            with open(self.path, "rb") as fh:
                data = fh.readlines()
            self._line_count = len(data)
            if len(data) <= self.max_lines:
                return
            keep = data[-self.max_lines :]
            fd, tmp_name = tempfile.mkstemp(
                dir=str(self.path.parent), prefix=".edge_outbox.", suffix=".tmp"
            )
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.writelines(keep)
                if os.name != "nt":
                    try:
                        os.chmod(tmp_path, 0o600)
                    except OSError:
                        pass
                os.replace(tmp_path, self.path)
                self._line_count = len(keep)
            finally:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
        except OSError:
            self._line_count = None
        except Exception:
            # Non-OSError failure mid-compaction: force a recount rather than
            # leaving a stale pre-compaction count behind.
            self._line_count = None
            raise

    def rewrite(self, frames: List[Dict[str, Any]]) -> None:
        if self.path is None:
            return
        lines = [json.dumps(f, ensure_ascii=False) for f in frames if isinstance(f, dict)]
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                dir=str(self.path.parent), prefix=".edge_outbox.", suffix=".tmp"
            )
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    for line in lines[-self.max_lines :]:
                        fh.write(line + "\n")
                if os.name != "nt":
                    try:
                        os.chmod(tmp_path, 0o600)
                    except OSError:
                        pass
                os.replace(tmp_path, self.path)
                self._line_count = min(len(lines), self.max_lines)
            finally:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
        except OSError as exc:
            self._line_count = None
            _LOG.debug("edge_outbox rewrite failed (%s)", type(exc).__name__)

    def clear(self) -> None:
        self.rewrite([])

    def drop_event(self, order_id: str, seq: int) -> int:
        """Drop ``work_order_event`` frames matching ``(order_id, seq)``; returns count."""
        if self.path is None or not self.path.is_file():
            return 0
        frames = self.pending()
        kept: List[Dict[str, Any]] = []
        dropped = 0
        for frame in frames:
            same_key = (
                frame.get("type") == _runner._WORK_ORDER_EVENT_TYPE
                and str(frame.get("order_id") or "") == str(order_id)
                and str(frame.get("seq") or "") == str(seq)
            )
            if same_key:
                dropped += 1
            else:
                kept.append(frame)
        if dropped:
            self.rewrite(kept)
        return dropped

    def last_seqs(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for frame in self.pending():
            if frame.get("type") != _runner._WORK_ORDER_EVENT_TYPE:
                continue
            oid = str(frame.get("order_id") or "")
            try:
                seq = int(frame.get("seq") or 0)
            except (TypeError, ValueError):
                continue
            if oid:
                out[oid] = max(out.get(oid, 0), seq)
        return out


_PENDING_LOOPBACK_SPOOL_MAX_ENTRIES = 200
_PENDING_LOOPBACK_SPOOL_TTL_S = 24 * 3600


def _pending_loopback_spool(swarm_home: Path) -> EdgeOutboxBuffer:
    return EdgeOutboxBuffer(
        swarm_home / "pending_loopback_orders.jsonl",
        max_lines=_PENDING_LOOPBACK_SPOOL_MAX_ENTRIES,
    )


def _pending_loopback_expired(entry: Dict[str, Any], now_ts: float) -> bool:
    try:
        buffered_at = float(entry.get("buffered_at") or 0.0)
    except (TypeError, ValueError):
        return True
    return buffered_at <= 0.0 or (now_ts - buffered_at) >= _PENDING_LOOPBACK_SPOOL_TTL_S


def _read_pending_loopback_orders(swarm_home: Path) -> List[Dict[str, Any]]:
    buf = _runner._pending_loopback_spool(swarm_home)
    now_ts = time.time()
    entries: List[Dict[str, Any]] = []
    changed = False
    for entry in buf.pending():
        valid = (
            entry.get("type") == "pending_loopback_order"
            and isinstance(entry.get("payload"), dict)
            and str(entry.get("order_id") or "").strip()
            and str(entry.get("workspace_id") or "").strip()
            and not _pending_loopback_expired(entry, now_ts)
        )
        if valid:
            entries.append(entry)
        else:
            changed = True
    if len(entries) > _PENDING_LOOPBACK_SPOOL_MAX_ENTRIES:
        entries = entries[-_PENDING_LOOPBACK_SPOOL_MAX_ENTRIES:]
        changed = True
    if changed:
        buf.rewrite(entries)
    return entries


def _spool_pending_loopback_order(swarm_home: Path, payload: Dict[str, Any]) -> Dict[str, Any]:
    masked_payload = _runner._mask_recursive(dict(payload))
    order_id = str(masked_payload.get("order_id") or "").strip()
    workspace_id = str(masked_payload.get("workspace_id") or "").strip()
    entry = {
        "type": "pending_loopback_order",
        "order_id": order_id,
        "workspace_id": workspace_id,
        "buffered_at": time.time(),
        "payload": masked_payload,
    }
    entries = [
        existing
        for existing in _read_pending_loopback_orders(swarm_home)
        if str(existing.get("order_id") or "") != order_id
    ]
    entries.append(entry)
    _runner._pending_loopback_spool(swarm_home).rewrite(
        entries[-_PENDING_LOOPBACK_SPOOL_MAX_ENTRIES:]
    )
    return entry


# ---------------------------------------------------------------------------
# F5: OS process create-time (PID-reuse protection)
# ---------------------------------------------------------------------------


def _procfs_pid_create_time(pid: int) -> Optional[float]:
    """Linux ``/proc`` create time: boot epoch + ``starttime``/``SC_CLK_TCK``."""
    try:
        stat_text = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8", errors="replace")
        rparen = stat_text.rfind(")")
        if rparen < 0:
            return None
        fields = stat_text[rparen + 2 :].split()
        start_ticks = int(fields[19])  # stat field 22 (starttime), 0-based after comm
        hz = float(os.sysconf("SC_CLK_TCK"))
        boot_epoch = 0.0
        with open("/proc/stat", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.startswith("btime "):
                    boot_epoch = float(line.split()[1])
                    break
        if boot_epoch <= 0 or hz <= 0:
            return None
        return boot_epoch + (start_ticks / hz)
    except Exception:
        return None


def _win_pid_create_time(pid: int) -> Optional[float]:
    """Win32 ``GetProcessTimes`` create time converted to epoch seconds."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return None
        try:

            class _FileTime(ctypes.Structure):
                _fields_ = [
                    ("dwLowDateTime", wintypes.DWORD),
                    ("dwHighDateTime", wintypes.DWORD),
                ]

            times = (_FileTime * 4)()
            ok = k32.GetProcessTimes(
                handle,
                ctypes.byref(times[0]),
                ctypes.byref(times[1]),
                ctypes.byref(times[2]),
                ctypes.byref(times[3]),
            )
            if not ok:
                return None
            filetime = (int(times[0].dwHighDateTime) << 32) | int(times[0].dwLowDateTime)
            return (filetime - 116444736000000000) / 10_000_000.0
        finally:
            k32.CloseHandle(handle)
    except Exception:
        return None


def _pid_create_time(pid: Any) -> Optional[float]:
    """Best-effort OS create time for ``pid``; ``None`` when unknown or gone."""
    if isinstance(pid, bool):
        return None
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return None
    if pid_int <= 0:
        return None
    try:
        import psutil  # optional dependency — precise cross-platform source

        return float(psutil.Process(pid_int).create_time())
    except Exception:
        pass
    if sys.platform == "win32":
        return _win_pid_create_time(pid_int)
    return _procfs_pid_create_time(pid_int)


def _scrubbed_child_env(base_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Child env minus edge credentials and the whole ``SWARM_*`` namespace (F6)."""
    env = dict(base_env if base_env is not None else os.environ)
    for key in list(env):
        if key in _SCRUB_ENV_EXACT or any(key.startswith(prefix) for prefix in _SCRUB_ENV_PREFIXES):
            del env[key]
    return env


async def _write_loopback_http_response(
    writer: asyncio.StreamWriter,
    status_code: int,
    payload: Dict[str, Any],
) -> None:
    reasons = {
        200: "OK",
        400: "Bad Request",
        401: "Unauthorized",
        403: "Forbidden",
        404: "Not Found",
        413: "Payload Too Large",
        502: "Bad Gateway",
        503: "Service Unavailable",
        504: "Gateway Timeout",
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    reason = reasons.get(status_code, "OK")
    header = (
        f"HTTP/1.1 {status_code} {reason}\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("ascii")
    writer.write(header + body)
    await writer.drain()


def _loopback_host_allowed(host_hdr: str, port: int) -> bool:
    """F3: only the exact bound loopback Host values pass (DNS-rebinding guard)."""
    if not host_hdr:
        return False
    normalized = host_hdr.strip().lower()
    return normalized in {f"127.0.0.1:{int(port)}", f"localhost:{int(port)}"}


async def _read_and_auth_loopback_request(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    *,
    bound_port: int,
    expected_token: str,
    write_http: Any,
    handle_json_line: Any,
) -> Optional[tuple[str, str, Dict[str, List[str]], Dict[str, str], Dict[str, Any]]]:
    """Validate peer, headers, Host, Origin, token, and body for loopback IPC."""
    peer = writer.get_extra_info("peername")
    peer_ip = str(peer[0]) if isinstance(peer, tuple) and peer else ""
    if peer_ip not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        await write_http(writer, 403, {"ok": False, "error": "forbidden_non_loopback"})
        return None

    max_line_bytes = 8192
    max_headers = 64
    first_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
    if not first_line:
        return None
    if len(first_line) > max_line_bytes:
        await write_http(writer, 413, {"ok": False, "error": "request_line_too_long"})
        return None
    line_str = first_line.decode("utf-8", errors="replace").strip()

    # Support raw JSON-line IPC as well as minimal HTTP/1.1 requests.
    if line_str.startswith("{"):
        await handle_json_line(line_str, writer)
        return None

    parts = line_str.split()
    method = parts[0].upper() if parts else "GET"
    path = parts[1] if len(parts) > 1 else "/status"
    headers: Dict[str, str] = {}
    header_count = 0
    while True:
        hline = await asyncio.wait_for(reader.readline(), timeout=5.0)
        if len(hline) > max_line_bytes:
            await write_http(writer, 413, {"ok": False, "error": "header_line_too_long"})
            return None
        if not hline or hline in (b"\r\n", b"\n"):
            break
        header_count += 1
        if header_count > max_headers:
            await write_http(writer, 413, {"ok": False, "error": "too_many_headers"})
            return None
        hstr = hline.decode("utf-8", errors="replace").strip()
        if ":" in hstr:
            hk, hv = hstr.split(":", 1)
            headers[hk.strip().lower()] = hv.strip()

    # F3: DNS-rebinding guard — Host must be exactly the bound loopback.
    if not _loopback_host_allowed(headers.get("host", ""), int(bound_port or 0)):
        await write_http(writer, 403, {"ok": False, "error": "forbidden_host_header"})
        return None

    origin = headers.get("origin", "").strip()
    if origin:
        parsed_orig = urllib.parse.urlparse(origin)
        if parsed_orig.hostname not in ("127.0.0.1", "localhost"):
            await write_http(writer, 403, {"ok": False, "error": "forbidden_origin"})
            return None

    provided_tok = headers.get("x-loopback-token", "").strip()
    if not provided_tok:
        auth_hdr = headers.get("authorization", "").strip()
        if auth_hdr.lower().startswith("bearer "):
            provided_tok = auth_hdr[7:].strip()

    # F7: constant-time token check on ALL loopback routes.
    if not expected_token or not secrets.compare_digest(provided_tok, expected_token):
        await write_http(writer, 401, {"ok": False, "error": "unauthorized_loopback_token"})
        return None

    try:
        content_len = int(headers.get("content-length") or 0)
    except (ValueError, TypeError):
        await write_http(writer, 400, {"ok": False, "error": "invalid_content_length"})
        return None
    if content_len < 0 or content_len > 65536:
        await write_http(writer, 413, {"ok": False, "error": "body_too_large"})
        return None

    body_obj: Dict[str, Any] = {}
    if content_len > 0:
        raw_body = await asyncio.wait_for(reader.readexactly(content_len), timeout=5.0)
        try:
            parsed_body = json.loads(raw_body.decode("utf-8", errors="replace"))
            if isinstance(parsed_body, dict):
                body_obj = parsed_body
        except json.JSONDecodeError:
            pass

    path_only, _, query_str = path.partition("?")
    query = urllib.parse.parse_qs(query_str)
    return method, path_only, query, headers, body_obj


# ---------------------------------------------------------------------------
# Edge daemon loopback probe / attach helpers
# ---------------------------------------------------------------------------


async def async_probe_edge_daemon_loopback(
    port: int,
    loopback_token: str,
    *,
    origin: str = "",
    timeout_s: float = 1.5,
) -> Dict[str, Any]:
    """Async probe of ``127.0.0.1:<port>/status`` using ``asyncio.open_connection``."""
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", int(port)),
            timeout=timeout_s,
        )
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__}
    try:
        hdrs = [
            "GET /status HTTP/1.1",
            f"Host: 127.0.0.1:{int(port)}",
            f"X-Loopback-Token: {loopback_token}",
        ]
        if origin:
            hdrs.append(f"Origin: {origin}")
        hdrs.append("Connection: close\r\n\r\n")
        writer.write("\r\n".join(hdrs).encode("utf-8"))
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(65536), timeout=timeout_s)
        text = raw.decode("utf-8", errors="replace")
        head, _, body = text.partition("\r\n\r\n")
        status_line = head.splitlines()[0] if head else ""
        parts = status_line.split()
        status_code = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 500
        try:
            parsed = json.loads(body) if body else {}
        except json.JSONDecodeError:
            parsed = {}
        if status_code != 200:
            return {
                "ok": False,
                "status_code": status_code,
                "error": f"HTTP {status_code}",
                **(parsed if isinstance(parsed, dict) else {}),
            }
        if isinstance(parsed, dict):
            parsed.setdefault("status_code", 200)
            return parsed
        return {"ok": False, "status_code": status_code, "error": "invalid_response"}
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__}
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass


def probe_edge_daemon_loopback(
    port: int,
    loopback_token: str,
    *,
    origin: str = "",
    timeout_s: float = 1.5,
) -> Dict[str, Any]:
    """Probe a running local ``127.0.0.1:<port>`` edge daemon via token-authenticated status."""
    return asyncio.run(
        async_probe_edge_daemon_loopback(
            port,
            loopback_token,
            origin=origin,
            timeout_s=timeout_s,
        )
    )


def _probe_loopback_state_file(st_path: Path) -> Optional[Dict[str, Any]]:
    if not st_path.is_file():
        return None
    try:
        state = json.loads(st_path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            return None
        existing_port = int(state.get("port") or 0)
        existing_tok = str(state.get("loopback_token") or "")
        if existing_port > 0 and existing_tok:
            probe = probe_edge_daemon_loopback(existing_port, existing_tok)
            if probe.get("ok"):
                return {
                    "ok": True,
                    "mode": "attached",
                    "pid": probe.get("pid") or state.get("pid"),
                    "port": existing_port,
                    "device_id": probe.get("device_id") or state.get("device_id"),
                    "workspace_id": probe.get("workspace_id") or state.get("workspace_id"),
                }
    except Exception:
        pass
    return None


def attach_or_spawn_edge_daemon(
    *,
    state_file: Optional[Path] = None,
    lock_path: Optional[Path] = None,
    loopback_port: int = 0,
    spawn_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    health_timeout_s: float = 5.0,
) -> Dict[str, Any]:
    """Attach to an existing local ``--edge-daemon`` if healthy, or acquire lock to spawn."""
    swarm_home = default_swarm_home()
    st_path = Path(state_file) if state_file is not None else (swarm_home / "edge_daemon.json")
    lk_path = Path(lock_path) if lock_path is not None else (swarm_home / "edge_daemon.lock")

    attached = _probe_loopback_state_file(st_path)
    if attached is not None:
        return attached

    lock = SingleInstanceLock(lk_path)
    try:
        acquired = bool(lock.acquire())
    except SingleInstanceLockError:
        acquired = False
    if not acquired:
        for _attempt in range(3):
            time.sleep(0.15)
            attached = _probe_loopback_state_file(st_path)
            if attached is not None:
                return attached
        return {
            "ok": False,
            "mode": "lock_contention",
            "error": "lock_held_by_active_daemon",
            "lock_path": str(lk_path),
        }

    if spawn_fn is not None:
        # Release the singleton lock before invoking the external daemon spawner so the
        # child daemon can acquire it itself during startup without false contention.
        lock.release()
        try:
            res = spawn_fn()
        except Exception:
            raise
        deadline = time.monotonic() + max(0.1, float(health_timeout_s))
        while time.monotonic() < deadline:
            probed = _probe_loopback_state_file(st_path)
            if probed is not None:
                extra = {
                    k: v
                    for k, v in (res.items() if isinstance(res, dict) else ())
                    if k not in ("ok", "mode", "lock")
                }
                return {
                    **extra,
                    "ok": True,
                    "mode": "spawned",
                    "loopback_port": int(probed.get("port") or loopback_port),
                }
            time.sleep(0.1)
        try:
            spawned_pid = int(res.get("pid") or 0) if isinstance(res, dict) else 0
        except (TypeError, ValueError):
            spawned_pid = 0
        if spawned_pid > 0:
            try:
                cancel_process_tree(spawned_pid)
            except Exception:
                pass
        return {
            "ok": False,
            "mode": "spawn_failed_health",
            "error": "spawn_failed_health",
            "lock_path": str(lk_path),
        }

    return {
        "ok": True,
        "mode": "spawned",
        "lock": lock,
        "state_file": str(st_path),
        "lock_path": str(lk_path),
        "loopback_port": int(loopback_port),
    }
