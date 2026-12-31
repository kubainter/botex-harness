# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Workspace freeze, pre-mutation manifest verification, edge_verify, and rollback helpers."""

import asyncio
import hashlib
import os
import re
import stat
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from .tool_executor import ToolExecutor
except (ImportError, ValueError):
    from tool_executor import ToolExecutor


def _workspace_freeze_key(workspace_dir: str, tool_executor: Optional[Any] = None) -> str:
    if tool_executor is not None:
        sess = getattr(tool_executor, "_session", None)
        dev = str(
            getattr(tool_executor, "device_id", "") or getattr(sess, "device_id", "") or ""
        ).strip()
        ws = str(
            getattr(tool_executor, "workspace_id", "") or getattr(sess, "workspace_id", "") or ""
        ).strip()
        if dev and ws:
            return f"edge:{dev}/{ws}"
        if ws:
            return f"edge:{ws}"
        if dev:
            return f"edge:{dev}"
        raw = str(workspace_dir or "").strip()
        if raw.startswith("edge://"):
            body = raw[len("edge://") :].strip("/")
            if body:
                return f"edge:{body}"
        if raw.startswith("edge:"):
            return raw
        return f"edge:{raw or 'unknown'}"
    return os.path.realpath(os.path.abspath(workspace_dir or os.getcwd()))


def _active_workspace_freeze(
    workspace_dir: str, tool_executor: Optional[Any] = None
) -> Optional[dict]:
    from botex.core import engine as _eng

    try:
        from botex.core import swarm_store

        return swarm_store.get_workspace_freeze(
            _eng._workspace_freeze_key(workspace_dir, tool_executor=tool_executor)
        )
    except Exception:
        return None


def _workspace_frozen_result(freeze_rec: dict) -> Dict[str, Any]:
    freeze_id = str(freeze_rec.get("freeze_id") or "unknown")
    reason = str(freeze_rec.get("reason") or "unverified rollback")
    unconfirmed_files = list(freeze_rec.get("unconfirmed_files") or [])
    msg = (
        f"Workspace is frozen ({freeze_id}): {reason}. "
        "Operator must unfreeze before dispatching new tasks."
    )
    return {
        "ok": False,
        "status": "WORKSPACE_FROZEN",
        "failure_kind": "workspace_frozen",
        "error_code": "workspace_frozen",
        "freeze_id": freeze_id,
        "unconfirmed_files": unconfirmed_files,
        "message": msg,
        "error": msg,
    }


def _freeze_workspace_after_unverified_rollback(
    task_id: str,
    workspace_dir: str,
    *,
    unconfirmed: Optional[List[str]] = None,
    tool_executor: Optional[Any] = None,
    exec_dirty: bool = False,
    pre_mutation_manifest: Optional[Dict[str, Dict[str, Any]]] = None,
    origin: str = "",
) -> Optional[dict]:
    """Durably freeze the workspace and alert the operator once per key."""
    from botex.core import engine as _eng

    if not workspace_dir and tool_executor is None:
        return None
    try:
        from botex.core import swarm_store

        key = _eng._workspace_freeze_key(workspace_dir, tool_executor=tool_executor)
        already_frozen = False
        try:
            already_frozen = swarm_store.get_workspace_freeze(key) is not None
        except Exception:
            already_frozen = False
        rec = swarm_store.freeze_workspace(
            key,
            task_id,
            reason="unverified_rollback",
            workspace_ref=key if tool_executor is not None else workspace_dir,
            unconfirmed=list(unconfirmed or []),
            exec_dirty=exec_dirty,
            pre_mutation_manifest=pre_mutation_manifest,
            origin=origin or _eng.get_mcp_client_origin(default="botex"),
        )
    except Exception:
        return None
    if not rec:
        return None
    is_newly_created = rec.get("created") if "created" in rec else (not already_frozen)
    if is_newly_created:
        try:
            from botex.ops.curator.telegram import send_telegram_notification

            send_telegram_notification(
                "BoteX froze workspace `{}` after task `{}` ended with an "
                "unverified rollback - partial mutation possible. Inspect, then "
                "unfreeze: `botex unfreeze-workspace {}`".format(
                    key, task_id, rec.get("freeze_id") or key
                )
            )
        except Exception:
            pass
    return rec


def _manifest_rel_path(raw_path: Any, root_path: Path) -> str:
    from botex.core import engine as _eng

    raw = str(raw_path or "").replace("\\", "/").strip()
    if not raw:
        return ""
    try:
        normalized = _eng._normalize_track_path(raw, root_path)
        if normalized:
            return normalized
    except Exception:
        pass
    while raw.startswith("./"):
        raw = raw[2:]
    if raw.startswith("/") or re.match(r"^[A-Za-z]:/", raw) or ".." in raw.split("/"):
        return ""
    return raw[:512]


def _is_link_or_reparse_mode(st: os.stat_result) -> bool:
    return bool(
        stat.S_ISLNK(st.st_mode)
        or (
            getattr(st, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        )
    )


def _local_stat_and_hash(root_path: Path, rel_path: str) -> Dict[str, Any]:
    root_real = os.path.realpath(str(root_path))
    parts = [part for part in str(rel_path or "").split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return {"exists": False, "is_regular": False, "reparse_or_link": True, "sha256": None}
    current = root_real
    try:
        for idx, part in enumerate(parts):
            current = os.path.join(current, part)
            st = os.lstat(current)
            if _is_link_or_reparse_mode(st):
                return {
                    "exists": True,
                    "is_regular": False,
                    "reparse_or_link": True,
                    "sha256": None,
                }
            if idx < len(parts) - 1 and not stat.S_ISDIR(st.st_mode):
                return {
                    "exists": True,
                    "is_regular": False,
                    "reparse_or_link": False,
                    "sha256": None,
                }
    except FileNotFoundError:
        return {"exists": False, "is_regular": False, "reparse_or_link": False, "sha256": None}
    except OSError:
        return {"exists": True, "is_regular": False, "reparse_or_link": True, "sha256": None}
    if not stat.S_ISREG(st.st_mode):
        return {"exists": True, "is_regular": False, "reparse_or_link": False, "sha256": None}
    digest = hashlib.sha256()
    try:
        with open(current, "rb") as fh:
            for chunk in iter(lambda: fh.read(64 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return {"exists": True, "is_regular": True, "reparse_or_link": False, "sha256": None}
    return {
        "exists": True,
        "is_regular": True,
        "reparse_or_link": False,
        "sha256": digest.hexdigest(),
    }


def _manifest_entry_from_probe(probe: Dict[str, Any]) -> Dict[str, Any]:
    if probe.get("error") or probe.get("reparse_or_link") or not probe.get("is_regular"):
        return {"existed": bool(probe.get("exists")), "sha256": None}
    sha = str(probe.get("sha256") or "").strip().lower()
    return {
        "existed": bool(probe.get("exists")),
        "sha256": sha if len(sha) == 64 else None,
    }


async def _capture_pre_mutation_paths(
    *,
    active_executor: ToolExecutor,
    root_path: Path,
    task_id: str,
    rollback_security_state: Dict[str, Any],
    paths: List[Any],
    remote_edge: bool,
) -> None:
    from botex.core import engine as _eng

    manifest = rollback_security_state.setdefault("pre_mutation_manifest", {})
    if not isinstance(manifest, dict):
        rollback_security_state["pre_mutation_manifest"] = {}
        manifest = rollback_security_state["pre_mutation_manifest"]
    missing: List[str] = []
    rels: List[str] = []
    for raw in paths:
        rel = _eng._manifest_rel_path(raw, root_path)
        if rel and rel not in manifest and rel not in rels:
            rels.append(rel)
            missing.append(rel)
    if not missing:
        return
    if remote_edge:
        try:
            probe_res = await active_executor.execute(
                "edge_stat_and_hash",
                {"paths": missing},
                root_path,
                task_id=task_id,
                call_id=f"preimage-{task_id}-{uuid.uuid4().hex[:8]}",
            )
        except Exception:
            probe_res = {"ok": False}
        results = probe_res.get("results") if isinstance(probe_res, dict) else {}
        if not isinstance(results, dict):
            results = {}
        for rel in missing:
            probe = results.get(rel)
            if not isinstance(probe, dict):
                manifest[rel] = {"existed": True, "sha256": None}
            else:
                manifest[rel] = _eng._manifest_entry_from_probe(probe)
        return
    for rel in missing:
        probe = await asyncio.to_thread(_eng._local_stat_and_hash, root_path, rel)
        manifest[rel] = _eng._manifest_entry_from_probe(probe)


def _manifest_mismatches(
    expected_manifest: Dict[str, Any], probe_results: Dict[str, Any]
) -> List[str]:
    mismatched: List[str] = []
    for rel, raw_expected in expected_manifest.items():
        expected = raw_expected if isinstance(raw_expected, dict) else {}
        probe = probe_results.get(rel)
        if not isinstance(probe, dict):
            mismatched.append(rel)
            continue
        if not bool(expected.get("existed")):
            if bool(probe.get("exists")):
                mismatched.append(rel)
            continue
        expected_sha = str(expected.get("sha256") or "").strip().lower()
        if (
            not bool(probe.get("exists"))
            or not bool(probe.get("is_regular"))
            or bool(probe.get("reparse_or_link"))
            or not expected_sha
            or str(probe.get("sha256") or "").strip().lower() != expected_sha
        ):
            mismatched.append(rel)
    return sorted(mismatched)


async def _verify_rollback_cleanliness(
    task_id: str,
    workspace_dir: str,
    *,
    tool_executor: Optional[Any],
    pre_mutation_manifest: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Any:
    from botex.core import engine as _eng

    if tool_executor is None:
        return _eng.snapshot_manager.verify_rollback(task_id, expect_entries=True)
    manifest = pre_mutation_manifest if isinstance(pre_mutation_manifest, dict) else {}
    if not manifest:
        legacy_unconfirmed = _eng.snapshot_manager.verify_rollback(task_id, expect_entries=True)
        if legacy_unconfirmed:
            return legacy_unconfirmed
        return ["<missing pre-mutation manifest>"]
    try:
        probe_res = await tool_executor.execute(
            "edge_stat_and_hash",
            {"paths": list(manifest.keys())},
            Path(workspace_dir or "."),
            task_id=task_id,
            call_id=f"rollback-verify-{task_id}-{uuid.uuid4().hex[:8]}",
        )
    except Exception:
        return sorted(str(k) for k in manifest.keys())
    if not isinstance(probe_res, dict) or not probe_res.get("ok"):
        return sorted(str(k) for k in manifest.keys())
    results = probe_res.get("results")
    if not isinstance(results, dict):
        return sorted(str(k) for k in manifest.keys())
    return _eng._manifest_mismatches(manifest, results)


_VALID_EDGE_VERIFY_STATUSES = frozenset(
    {"passed", "failed", "timeout", "blocked", "cancelled", "error"}
)
_VALID_EDGE_VERIFY_STATUS_MAP = {status: status for status in _VALID_EDGE_VERIFY_STATUSES}


def _safe_edge_verify_status(value: Any, ok: Any) -> str:
    if isinstance(value, str):
        mapped = _VALID_EDGE_VERIFY_STATUS_MAP.get(value.strip().lower())
        if mapped is not None:
            return mapped
    return "passed" if ok is True else "failed"


def _safe_rollback_relative_paths(value: Any, *, limit: int = 20) -> List[str]:
    if not isinstance(value, (list, tuple, set)):
        return []
    out: List[str] = []
    for item in value:
        raw = str(item or "").strip().replace("\\", "/")
        if not raw or raw.startswith(("/", "~")) or re.match(r"^[A-Za-z]:/", raw) is not None:
            continue
        parts = [part for part in raw.split("/") if part not in ("", ".")]
        if not parts or any(part == ".." for part in parts):
            continue
        clean = "/".join(parts)
        if clean not in out:
            out.append(clean)
        if len(out) >= limit:
            break
    return out


def _bounded_verify_error_code(value: Any) -> Optional[str]:
    if not isinstance(value, str) or not value.strip():
        return None
    clean = value.strip()
    if len(clean) > 120:
        return "error_code_too_long"
    if re.fullmatch(r"[A-Za-z0-9_.:-]+", clean) is None:
        return "invalid_error_code"
    return clean


def _compact_edge_verify_summary(verification: Any) -> Dict[str, Any]:
    if not isinstance(verification, dict):
        return {}
    raw_exit = verification.get("exit_code")
    exit_code = raw_exit if isinstance(raw_exit, int) and not isinstance(raw_exit, bool) else None
    raw_duration = verification.get("duration_ms")
    duration_ms = None
    if isinstance(raw_duration, (int, float)) and not isinstance(raw_duration, bool):
        try:
            duration_ms = max(0, int(raw_duration))
        except (OverflowError, ValueError):
            duration_ms = None
    raw_reaped = verification.get("process_reaped")
    taint = verification.get("taint") if isinstance(verification.get("taint"), dict) else {}
    blocked = taint.get("blocked") if isinstance(taint.get("blocked"), (list, tuple, set)) else []
    return {
        "status": _safe_edge_verify_status(verification.get("status"), verification.get("ok")),
        "exit_code": exit_code,
        "duration_ms": duration_ms,
        "process_reaped": raw_reaped if isinstance(raw_reaped, bool) else None,
        "taint_blocked": bool(blocked),
        "truncated": verification.get("truncated") is True,
        "error_code": _bounded_verify_error_code(verification.get("error_code")),
    }


def _compact_edge_rollback_summary(rollback: Any) -> Dict[str, Any]:
    if not isinstance(rollback, dict):
        return {
            "rollback_ok": False,
            "restored_paths": [],
            "rollback_error_code": "edge_rollback_failed",
        }
    return {
        "rollback_ok": rollback.get("ok") is True,
        "restored_paths": _safe_rollback_relative_paths(rollback.get("restored_paths")),
        "rollback_error_code": _bounded_verify_error_code(rollback.get("error_code")),
    }


def _edge_verify_summary_result_field(security_state: Dict[str, Any]) -> Dict[str, Any]:
    verify = security_state.get("last_edge_verify_summary")
    if not isinstance(verify, dict) or not verify:
        return {}
    merged = dict(verify)
    rollback = security_state.get("last_edge_rollback_summary")
    if isinstance(rollback, dict):
        merged["rollback_ok"] = rollback.get("rollback_ok") is True
        merged["restored_paths"] = _safe_rollback_relative_paths(rollback.get("restored_paths"))
        merged["rollback_error_code"] = _bounded_verify_error_code(
            rollback.get("rollback_error_code")
        )
    return {"verify_summary": merged}


def _validate_edge_verify_response(res: Any) -> Optional[str]:
    """Validate the v1 ``edge_verify`` response contract; return error string or None."""
    if not isinstance(res, dict):
        return "response is not a dict"
    if res.get("schema_version") != 1 or isinstance(res.get("schema_version"), bool):
        return "invalid schema_version"
    st = res.get("status")
    if not isinstance(st, str) or st not in _VALID_EDGE_VERIFY_STATUSES:
        return "invalid status"
    ok_val = res.get("ok")
    if not isinstance(ok_val, bool) or ok_val != (st == "passed"):
        return "ok/status mismatch"
    reaped = res.get("process_reaped")
    if not isinstance(reaped, bool):
        return "missing process_reaped bool"
    ec = res.get("exit_code")
    if st in ("passed", "failed"):
        if isinstance(ec, bool) or not isinstance(ec, int):
            return "invalid exit_code for passed/failed"
    elif ec is not None:
        return "non-null exit_code for non-exited status"
    return None


def _edge_advertises_rollback(tool_executor: Optional[Any]) -> bool:
    from botex.core import engine as _eng

    if not _eng.is_remote_edge_executor(tool_executor):
        return False
    caps = _eng.edge_executor_capability_ceiling(tool_executor) or {}
    tools = caps.get("allowed_tools")
    if not isinstance(tools, (list, tuple, set, frozenset)):
        return False
    return bool(caps.get("allow_edge_verify") is True and "edge_rollback" in tools)


async def _run_edge_verify_with_reconnect(
    tool_executor: Any,
    *,
    task_id: str,
    verify_command: str,
    workspace_root: Path,
    lease_token: str,
    timeout_s: int,
    max_output_bytes: int,
    security_state: Dict[str, Any],
    reconnect_retry_delay_s: float = 1.5,
) -> Dict[str, Any]:
    """Dispatch ``edge_verify`` with one idempotent reconnect attach retry."""
    from botex.core import engine as _eng

    verify_id = str(uuid.uuid4())
    payload = {
        "schema_version": 1,
        "task_id": task_id,
        "lease_token": lease_token,
        "verify_id": verify_id,
        "command": verify_command,
        "timeout_s": max(1, min(900, int(timeout_s))),
        "max_output_bytes": max(1024, min(262_144, int(max_output_bytes))),
    }

    def _is_transport_disconnect(resp: Any) -> bool:
        if not isinstance(resp, dict):
            return True
        if resp.get("schema_version") == 1 and "status" in resp:
            return False
        err = str(resp.get("error") or "").lower()
        return any(
            needle in err
            for needle in ("edge connection closed", "edge dispatch error", "superseded")
        )

    t0 = time.monotonic()
    res = await tool_executor.execute("edge_verify", payload, workspace_root, task_id=task_id)
    if _is_transport_disconnect(res):
        if reconnect_retry_delay_s > 0:
            await asyncio.sleep(reconnect_retry_delay_s)
        res = await tool_executor.execute("edge_verify", payload, workspace_root, task_id=task_id)
    elapsed = max(0.0, time.monotonic() - t0)
    security_state["edge_verify_spent_s"] = (
        float(security_state.get("edge_verify_spent_s") or 0.0) + elapsed
    )

    validation_err = _eng._validate_edge_verify_response(res)
    if validation_err is not None:
        security_state["edge_verify_unreaped_sticky"] = True
        security_state["last_edge_verify_reaped"] = False
        err_msg = (
            str(res.get("error") or validation_err) if isinstance(res, dict) else validation_err
        )
        return {
            "ok": False,
            "status": "error",
            "exit_code": None,
            "stdout": "",
            "stderr": err_msg,
            "error_code": "edge_verify_disconnected",
            "process_reaped": False,
            "verify_id": verify_id,
        }

    reaped = bool(res.get("process_reaped", False))
    if not reaped:
        security_state["edge_verify_unreaped_sticky"] = True
        security_state["last_edge_verify_reaped"] = False
    elif not security_state.get("edge_verify_unreaped_sticky"):
        security_state["last_edge_verify_reaped"] = True

    return {
        **res,
        "stdout": str(res.get("stdout_tail") or ""),
        "stderr": str(res.get("stderr_tail") or ""),
    }


async def _rollback_attempt_async(
    task_id: str,
    files_touched,
    workspace_dir: str = "",
    *,
    tool_executor: Optional[Any] = None,
    unconfirmed_out: Optional[List[str]] = None,
    rollback_security_state: Optional[Dict[str, Any]] = None,
) -> Optional[bool]:
    """Roll back this attempt's mutations and verify the result.

    Returns True when the workspace is verifiably clean, False when
    unconfirmed paths remain, and None when the registry recorded no
    mutations at all. Coverage is the snapshot registry — the authoritative
    mutation source — not just the caller-visible files_touched set. An
    unverified result durably freezes the workspace (WS4)."""
    from botex.core import engine as _eng

    is_edge = _eng.is_remote_edge_executor(tool_executor)
    security_state = rollback_security_state if isinstance(rollback_security_state, dict) else {}
    unreaped_sticky = is_edge and (
        bool(security_state.get("edge_verify_unreaped_sticky"))
        or security_state.get("last_edge_verify_reaped") is False
    )
    expect = bool(files_touched) or bool(_eng.snapshot_manager.mutated_paths(task_id))
    if not expect and not unreaped_sticky:
        return None
    edge_rb_unconfirmed: List[str] = []

    if is_edge:
        if unreaped_sticky:
            edge_rb_unconfirmed.append("<edge verify process not confirmed reaped>")
        elif _eng._edge_advertises_rollback(tool_executor):
            lease_tok = str(security_state.get("edge_lease_token") or "") or uuid.uuid4().hex
            try:
                rb_res = await tool_executor.execute(
                    "edge_rollback",
                    {"task_id": task_id, "lease_token": lease_tok},
                    Path(workspace_dir or "."),
                    task_id=task_id,
                )
            except Exception as exc:
                rb_res = {
                    "ok": False,
                    "error_code": f"edge_rollback_exception:{type(exc).__name__}",
                }
            security_state["last_edge_rollback_summary"] = _eng._compact_edge_rollback_summary(
                rb_res
            )
            if not isinstance(rb_res, dict) or not rb_res.get("ok"):
                err_code = (
                    str(rb_res.get("error_code") or rb_res.get("error") or "edge_rollback_failed")
                    if isinstance(rb_res, dict)
                    else "edge_rollback_failed"
                )
                edge_rb_unconfirmed.append(f"<edge_rollback:{err_code}>")
    else:
        try:
            _eng.snapshot_manager.rollback_task(task_id)
        except Exception:
            pass

    if edge_rb_unconfirmed:
        raw_unconfirmed: Any = edge_rb_unconfirmed
    else:
        raw_unconfirmed = await _eng._verify_rollback_cleanliness(
            task_id,
            workspace_dir,
            tool_executor=tool_executor,
            pre_mutation_manifest=security_state.get("pre_mutation_manifest"),
        )
    if isinstance(raw_unconfirmed, (list, tuple, set)):
        unconfirmed = [str(p) for p in raw_unconfirmed if str(p or "").strip()]
    elif raw_unconfirmed:
        unconfirmed = ["<unverified rollback>"]
    else:
        unconfirmed = []
    if unconfirmed_out is not None:
        unconfirmed_out.extend(unconfirmed)
    clean = not bool(raw_unconfirmed)
    if not clean:
        _eng._freeze_workspace_after_unverified_rollback(
            task_id,
            workspace_dir,
            unconfirmed=unconfirmed,
            tool_executor=tool_executor,
            exec_dirty=bool(security_state.get("exec_dirty")),
            pre_mutation_manifest=security_state.get("pre_mutation_manifest")
            if isinstance(security_state.get("pre_mutation_manifest"), dict)
            else {},
            origin=str(security_state.get("origin") or ""),
        )
    return clean


def _rollback_attempt(
    task_id: str,
    files_touched,
    workspace_dir: str = "",
    *,
    tool_executor: Optional[Any] = None,
    unconfirmed_out: Optional[List[str]] = None,
    rollback_security_state: Optional[Dict[str, Any]] = None,
) -> Optional[bool]:
    """Synchronous compatibility wrapper for direct local tests/tools."""
    from botex.core import engine as _eng

    return asyncio.run(
        _eng._rollback_attempt_async(
            task_id,
            files_touched,
            workspace_dir,
            tool_executor=tool_executor,
            unconfirmed_out=unconfirmed_out,
            rollback_security_state=rollback_security_state,
        )
    )
