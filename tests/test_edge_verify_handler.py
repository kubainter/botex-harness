# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Unit tests for PR 1 Edge host ``edge_verify`` & ``edge_rollback`` (Plan 035)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List

import pytest

from botex.edge.runner import (
    CONTROL_LANE_FRAME_TYPES,
    DEFAULT_ALLOWED_TOOLS,
    EDGE_TOOL_NAMES,
    QOS_PRIORITY_CONTROL,
    EdgeCapabilities,
    EdgeRunner,
    frame_qos_priority,
)
from botex.edge.verify_gate import (
    build_isolated_verify_env,
    collect_host_diff_for_taint,
    match_verify_allowlist,
    parse_verify_command,
    redact_host_paths,
    resolve_pinned_executable,
)
from botex.edge.workspaces import (
    add_workspace,
    sanitize_caps_overrides,
    set_workspace_caps_overrides,
    to_wire_manifest,
)
from botex.tools.file_tools import create_file
from botex.tools.patch_engine import apply_patch


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Tester"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_app.py").write_text(
        "def test_ok():\n    assert 1 == 1\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)


def _make_runner(
    workspace: Path,
    *,
    allow_edge_verify: bool = True,
    verify_allowlist: List[str] | None = None,
    verify_timeout_ceiling_s: int = 120,
) -> EdgeRunner:
    tools = set(DEFAULT_ALLOWED_TOOLS)
    if allow_edge_verify:
        tools.update({"edge_verify", "edge_rollback"})
    caps = EdgeCapabilities(
        allow_edge_verify=allow_edge_verify,
        allowed_tools=frozenset(tools),
        verify_allowlist=list(verify_allowlist or []),
        verify_timeout_ceiling_s=verify_timeout_ceiling_s,
    )
    return EdgeRunner(
        "ws://127.0.0.1:8765/api/edge/ws",
        token="tok_test",
        device_id="dev_test",
        workspace_id="ws_12345678",
        workspace_root=str(workspace),
        caps=caps,
    )


class _DummyWS:
    def __init__(self) -> None:
        self.frames: List[Dict[str, Any]] = []

    async def send(self, payload: str) -> None:
        self.frames.append(json.loads(payload))


def test_parse_and_match_verify_allowlist() -> None:
    assert parse_verify_command("pytest tests/test_x.py -q") == ["pytest", "tests/test_x.py", "-q"]
    for bad in (
        "",
        "none",
        "pytest; rm -rf /",
        "pytest && whoami",
        "pytest & mkdir pwned",
        "pytest ^whoami",
        "pytest %PATH%",
        "pytest | cat",
        "pytest $(id)",
    ):
        with pytest.raises(ValueError):
            parse_verify_command(bad)

    assert match_verify_allowlist(["pytest", "tests/a.py"], []) is None
    assert match_verify_allowlist(["pytest", "tests/a.py"], ["pytest"]) == ["pytest"]
    # Exact token-sequence prefix — never raw string prefix ("pytest-evil" != "pytest")
    assert match_verify_allowlist(["pytest-evil", "tests/a.py"], ["pytest"]) is None
    assert match_verify_allowlist(["ruff", "check", "."], ["ruff check"]) == ["ruff", "check"]
    assert match_verify_allowlist(["ruff", "format", "."], ["ruff check"]) is None


def test_resolve_pinned_executable_rejects_relative_batch_and_cwd_shims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    outside_cwd = tmp_path / "daemon_cwd"
    outside_cwd.mkdir()
    shim = ws / ("pytest.cmd" if sys.platform == "win32" else "pytest")
    shim.write_text("@echo evil\n", encoding="utf-8")

    with pytest.raises(ValueError, match="relative"):
        resolve_pinned_executable("./pytest", ws)
    with pytest.raises(ValueError):
        resolve_pinned_executable(str(shim), ws)
    with pytest.raises(ValueError):
        resolve_pinned_executable(shim.name, ws, path_env=str(ws))

    # Even if an executable sits in the daemon's cwd (outside ws), no-curdir resolver rejects it
    cwd_shim = outside_cwd / ("evilbin.exe" if sys.platform == "win32" else "evilbin")
    cwd_shim.write_text("x", encoding="utf-8")
    monkeypatch.chdir(outside_cwd)
    with pytest.raises(ValueError):
        resolve_pinned_executable("evilbin", ws, path_env=str(tmp_path / "empty_bin"))

    # Windows .cmd/.bat outside workspace must also be rejected
    if sys.platform == "win32":
        batch = outside_cwd / "tool.cmd"
        batch.write_text("@echo hi\n", encoding="utf-8")
        with pytest.raises(ValueError):
            resolve_pinned_executable(str(batch), ws)
        with pytest.raises(ValueError):
            resolve_pinned_executable("tool", ws, path_env=str(outside_cwd))

    resolved = resolve_pinned_executable(str(Path(sys.executable).resolve()), ws)
    assert resolved == Path(sys.executable).resolve()


def test_isolated_env_and_host_path_redaction(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    iso_home = tmp_path / "iso_home"
    iso_home.mkdir()

    env = build_isolated_verify_env(
        ws, iso_home, base_env={"PATH": f".;{ws};/usr/bin", "SECRET_KEY": "abc"}
    )
    assert "SECRET_KEY" not in env
    assert env["HOME"] == str(iso_home.resolve())
    assert env["USERPROFILE"] == str(iso_home.resolve())
    assert env["BOTEX_DISABLE_DOTENV"] == "1"
    assert str(ws.resolve()) not in env["PATH"].split(";" if sys.platform == "win32" else ":")

    sample = f"Traceback in {ws.resolve() / 'app.py'} and {Path.home().resolve() / '.botex'} and {iso_home.resolve() / 'tmp'}"
    redacted = redact_host_paths(sample, ws, extra_roots=[iso_home])
    assert str(ws.resolve()) not in redacted
    assert str(Path.home().resolve()) not in redacted
    assert "<workspace>" in redacted
    assert "<home>" in redacted
    assert "<tmp>" in redacted


def test_capabilities_and_workspace_overrides_opaque(tmp_path: Path) -> None:
    assert "edge_verify" in EDGE_TOOL_NAMES
    assert "edge_rollback" in EDGE_TOOL_NAMES
    assert "edge_verify" not in DEFAULT_ALLOWED_TOOLS
    assert "verify_progress" in CONTROL_LANE_FRAME_TYPES
    assert frame_qos_priority({"type": "verify_progress"}) == QOS_PRIORITY_CONTROL

    caps = EdgeCapabilities.from_dict(
        {
            "allow_edge_verify": True,
            "verify_allowlist": ["pytest", "ruff check"],
            "verify_timeout_ceiling_s": 9999,
        }
    )
    assert caps.allow_edge_verify is True
    assert caps.verify_timeout_ceiling_s == 900
    assert "edge_verify" in caps.allowed_tools
    assert "edge_rollback" in caps.allowed_tools
    wire = caps.to_dict()
    assert wire["allow_edge_verify"] is True
    assert wire["verify_timeout_ceiling_s"] == 900

    ws_file = tmp_path / "host_workspaces.json"
    repo = tmp_path / "proj"
    repo.mkdir()
    entry = add_workspace(str(repo), label="proj", path=ws_file)
    updated = set_workspace_caps_overrides(
        entry["workspace_id"],
        {
            "allow_edge_verify": True,
            "verify_allowlist": ["pytest"],
            "verify_timeout_ceiling_s": 600,
        },
        path=ws_file,
    )
    assert updated["caps_overrides"]["allow_edge_verify"] is True
    assert updated["caps_overrides"]["verify_timeout_ceiling_s"] == 600
    assert (
        sanitize_caps_overrides({"verify_timeout_ceiling_s": True, "allow_edge_verify": "false"})
        == {}
    )

    manifest = to_wire_manifest(path=ws_file)
    assert len(manifest) == 1
    assert set(manifest[0].keys()) == {"workspace_id", "label", "state"}


def test_edge_verify_fail_closed_gates(tmp_path: Path) -> None:
    async def _run() -> None:
        ws = tmp_path / "no_git_ws"
        ws.mkdir()
        py = str(Path(sys.executable).resolve())

        # 1. Opt-in disabled
        r_disabled = _make_runner(ws, allow_edge_verify=False)
        res = await r_disabled._dispatch("edge_verify", {}, "t1", None)
        assert res["ok"] is False

        # 2. Invalid schema_version, invalid verify_id & empty allowlist
        r = _make_runner(ws, allow_edge_verify=True, verify_allowlist=[])
        bad_sv = await r._dispatch("edge_verify", {"verify_id": str(uuid.uuid4())}, "t1", None)
        assert bad_sv["status"] == "blocked" and bad_sv["error_code"] == "invalid_args"

        bad_vid = await r._dispatch(
            "edge_verify", {"schema_version": 1, "verify_id": "not-a-uuid"}, "t1", None
        )
        assert bad_vid["status"] == "blocked" and bad_vid["error_code"] == "invalid_args"

        vid = str(uuid.uuid4())
        miss = await r._dispatch(
            "edge_verify",
            {
                "schema_version": 1,
                "verify_id": vid,
                "lease_token": "lease-1",
                "command": f"{py} -V",
            },
            "t1",
            None,
        )
        assert miss["status"] == "blocked" and miss["error_code"] == "verify_allowlist_miss"

        # 3. No git + no snapshots => fail-closed verify_taint_unavailable
        r2 = _make_runner(ws, allow_edge_verify=True, verify_allowlist=[py])
        no_diff = await r2._dispatch(
            "edge_verify",
            {
                "schema_version": 1,
                "verify_id": str(uuid.uuid4()),
                "lease_token": "lease-1",
                "command": f"{py} -V",
            },
            "t_missing",
            None,
        )
        assert (
            no_diff["status"] == "blocked" and no_diff["error_code"] == "verify_taint_unavailable"
        )

        # 4. Corrupt empty .git directory must STILL fail closed
        (ws / ".git").mkdir()
        corrupt_git = await r2._dispatch(
            "edge_verify",
            {
                "schema_version": 1,
                "verify_id": str(uuid.uuid4()),
                "lease_token": "lease-1",
                "command": f"{py} -V",
            },
            "t_corrupt",
            None,
        )
        assert (
            corrupt_git["status"] == "blocked"
            and corrupt_git["error_code"] == "verify_taint_unavailable"
        )

    asyncio.run(_run())


def test_edge_verify_taint_blocks_protected_and_weakened_tests(tmp_path: Path) -> None:
    async def _run() -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        py = str(Path(sys.executable).resolve())
        runner = _make_runner(repo, allow_edge_verify=True, verify_allowlist=[py])

        # Protected file mutation
        (repo / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
        res_prot = await runner._dispatch(
            "edge_verify",
            {
                "schema_version": 1,
                "verify_id": str(uuid.uuid4()),
                "lease_token": "l1",
                "command": f"{py} -V",
            },
            "t1",
            None,
        )
        assert res_prot["status"] == "blocked"
        assert res_prot["error_code"] == "verify_taint"
        assert res_prot["taint"]["blocked"]
        (repo / "pyproject.toml").unlink()

        # Existing test weakening (deleted assert)
        (repo / "tests" / "test_app.py").write_text("def test_ok():\n    pass\n", encoding="utf-8")
        res_weak = await runner._dispatch(
            "edge_verify",
            {
                "schema_version": 1,
                "verify_id": str(uuid.uuid4()),
                "lease_token": "l1",
                "command": f"{py} -V",
            },
            "t1",
            None,
        )
        assert res_weak["status"] == "blocked"
        assert res_weak["error_code"] == "verify_taint"

    asyncio.run(_run())


def test_edge_verify_pass_progress_redaction_and_idempotency(tmp_path: Path) -> None:
    async def _run() -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / "run_pass.py").write_text(
            "import os, time\n"
            "time.sleep(0.15)\n"
            "print('path=' + os.getcwd())\n"
            "print('sk-1234567890abcdefghijklmnop')\n",
            encoding="utf-8",
        )
        subprocess.run(
            ["git", "add", "run_pass.py"], cwd=str(repo), check=True, capture_output=True
        )
        subprocess.run(
            ["git", "commit", "-m", "add run_pass"], cwd=str(repo), check=True, capture_output=True
        )
        py = str(Path(sys.executable).resolve())
        runner = _make_runner(repo, allow_edge_verify=True, verify_allowlist=[py])
        runner._verify_progress_interval_s = 0.05
        ws_sock = _DummyWS()
        runner._ws = ws_sock

        vid = str(uuid.uuid4())
        args = {
            "schema_version": 1,
            "verify_id": vid,
            "lease_token": "lease-1",
            "command": f"{py} run_pass.py",
            "timeout_s": 10,
            "max_output_bytes": 4096,
        }
        res = await runner._dispatch("edge_verify", args, "t_pass", None)
        assert res["ok"] is True
        assert res["status"] == "passed"
        assert res["exit_code"] == 0
        assert res["process_reaped"] is True
        assert "<workspace>" in res["stdout_tail"]
        assert str(repo.resolve()) not in res["stdout_tail"]
        assert "sk-1234567890abcdefghijklmnop" not in res["stdout_tail"]
        assert any(
            f.get("type") == "verify_progress" and f.get("verify_id") == vid for f in ws_sock.frames
        )

        # Wrong lease_token rejected on terminal replay
        wrong_lease = await runner._dispatch(
            "edge_verify", {**args, "lease_token": "wrong-lease"}, "t_pass", None
        )
        assert wrong_lease["status"] == "blocked" and wrong_lease["error_code"] == "lease_mismatch"

        # Idempotent replay returns cached terminal result without re-running
        ws_sock.frames.clear()
        res_replay = await runner._dispatch("edge_verify", args, "t_pass", None)
        assert res_replay["verify_id"] == vid
        assert res_replay["status"] == "passed"
        assert ws_sock.frames == []

    asyncio.run(_run())


def test_edge_verify_timeout_single_flight_and_rollback(tmp_path: Path) -> None:
    async def _run() -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / "run_slow.py").write_text("import time\ntime.sleep(5)\n", encoding="utf-8")
        subprocess.run(
            ["git", "add", "run_slow.py"], cwd=str(repo), check=True, capture_output=True
        )
        subprocess.run(
            ["git", "commit", "-m", "add run_slow"], cwd=str(repo), check=True, capture_output=True
        )
        py = str(Path(sys.executable).resolve())
        runner = _make_runner(repo, allow_edge_verify=True, verify_allowlist=[py])

        # Single-flight + rollback/mutation refusal while verify is active
        vid_slow = str(uuid.uuid4())
        slow_args = {
            "schema_version": 1,
            "verify_id": vid_slow,
            "lease_token": "lease-2",
            "command": f"{py} run_slow.py",
            "timeout_s": 1,
        }
        t_primary = asyncio.create_task(runner._dispatch("edge_verify", slow_args, "t_slow", None))
        await asyncio.sleep(0.1)

        # Wrong lease_token rejected on attach
        bad_attach = await runner._dispatch(
            "edge_verify", {**slow_args, "lease_token": "bad-lease"}, "t_slow", None
        )
        assert bad_attach["status"] == "blocked" and bad_attach["error_code"] == "lease_mismatch"

        # Mutating tools refused while verify is active
        mut_res = await runner._dispatch(
            "create_file", {"path": "x.py", "content": "1"}, "t_slow", None
        )
        assert mut_res["ok"] is False

        # Duplicate verify_id with matching lease attaches instead of spawning a second process
        t_attach = asyncio.create_task(runner._dispatch("edge_verify", slow_args, "t_slow", None))
        # Different verify_id is rejected as busy
        busy_res = await runner._dispatch(
            "edge_verify",
            {**slow_args, "verify_id": str(uuid.uuid4())},
            "t_slow",
            None,
        )
        assert busy_res["status"] == "blocked" and busy_res["error_code"] == "verify_busy"

        # Rollback refused while verify is running
        rb_busy = await runner._dispatch(
            "edge_rollback", {"task_id": "t_slow", "lease_token": "lease-2"}, "t_slow", None
        )
        assert rb_busy["ok"] is False and rb_busy["error_code"] == "verify_in_progress"

        res1, res2 = await asyncio.gather(t_primary, t_attach)
        assert res1["status"] == "timeout"
        assert res1["ok"] is False
        assert res1["exit_code"] is None
        assert res1["process_reaped"] is True
        assert res2["status"] == "timeout"

        # Unknown task rollback fails closed (rollback_no_snapshots)
        rb_unknown = await runner._dispatch(
            "edge_rollback",
            {"task_id": "no_such_task", "lease_token": "lease-2"},
            "no_such_task",
            None,
        )
        assert rb_unknown["ok"] is False and rb_unknown["error_code"] == "rollback_no_snapshots"

        # Lease mismatch on rollback for t_slow fails closed
        rb_bad_lease = await runner._dispatch(
            "edge_rollback", {"task_id": "t_slow", "lease_token": "wrong"}, "t_slow", None
        )
        assert rb_bad_lease["ok"] is False and rb_bad_lease["error_code"] == "lease_mismatch"

        # Now mutate via patch/create_file with task_id and verify edge_rollback restores cleanly
        tid = f"t_rb_{uuid.uuid4().hex[:8]}"
        apply_patch("app.py", "VALUE = 1", "VALUE = 99", str(repo), tid)
        create_file("extra.py", "X = 1\n", str(repo), tid)
        assert (repo / "app.py").read_text(encoding="utf-8") == "VALUE = 99\n"
        assert (repo / "extra.py").exists()

        # Non-git snapshot diff fallback also works
        ok_diff, diff_txt, files = collect_host_diff_for_taint(repo, task_id=tid)
        assert ok_diff is True and "app.py" in files and "VALUE = 99" in diff_txt

        rb = await runner._dispatch(
            "edge_rollback", {"task_id": tid, "lease_token": "lease-2"}, tid, None
        )
        assert rb["ok"] is True
        assert rb["error_code"] is None
        assert "app.py" in rb["restored_paths"]
        assert "extra.py" in rb["restored_paths"]
        assert (repo / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"
        assert not (repo / "extra.py").exists()

    asyncio.run(_run())
