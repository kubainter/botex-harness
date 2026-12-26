# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Unit tests for PR 2 Cloud ``edge_verify`` / ``edge_rollback`` wiring (Plan 035)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Dict, List

import pytest

from botex.core.engine import _rollback_attempt_async, _run_edge_verify_with_reconnect
from botex.core.tool_executor import is_remote_edge_executor
from botex.server import server_cloud


class _FakeEdgeExecutor:
    is_remote_edge = True

    def __init__(self, responses: Dict[str, List[Dict[str, Any]]]) -> None:
        self._responses = {k: list(v) for k, v in responses.items()}
        self.calls: List[tuple[str, Dict[str, Any], str]] = []
        self._session = type(
            "Sess",
            (),
            {
                "device_id": "dev_x",
                "workspace_id": "ws_x",
                "capabilities": {
                    "allow_edge_verify": True,
                    "verify_timeout_ceiling_s": 300,
                    "allowed_tools": ["edge_verify", "edge_rollback", "edge_stat_and_hash"],
                },
            },
        )()

    async def execute(
        self,
        tool_name: str,
        args: Dict[str, Any],
        workspace_root: Path,
        task_id: str = "default",
        call_id: str = "",
    ) -> Dict[str, Any]:
        del workspace_root, call_id
        self.calls.append((tool_name, dict(args), task_id))
        q = self._responses.get(tool_name) or []
        if not q:
            return {"ok": False, "error": f"unexpected call {tool_name}"}
        return q.pop(0)


def test_run_edge_verify_reconnect_reuses_same_verify_id(tmp_path: Path) -> None:
    async def _run() -> None:
        ex = _FakeEdgeExecutor(
            {
                "edge_verify": [
                    {"ok": False, "error": "Edge connection closed"},
                    {
                        "schema_version": 1,
                        "ok": True,
                        "status": "passed",
                        "exit_code": 0,
                        "process_reaped": True,
                        "stdout_tail": "2 passed",
                        "stderr_tail": "",
                    },
                ]
            }
        )
        assert is_remote_edge_executor(ex)
        sec: Dict[str, Any] = {}
        res = await _run_edge_verify_with_reconnect(
            ex,
            task_id="t1",
            verify_command="pytest -q",
            workspace_root=tmp_path,
            lease_token="lease-abc",
            timeout_s=120,
            max_output_bytes=8192,
            security_state=sec,
            reconnect_retry_delay_s=0.0,
        )
        assert res["ok"] is True
        assert res["stdout"] == "2 passed"
        assert sec["last_edge_verify_reaped"] is True
        assert len(ex.calls) == 2
        assert ex.calls[0][1]["verify_id"] == ex.calls[1][1]["verify_id"]
        assert ex.calls[0][1]["lease_token"] == "lease-abc"

    asyncio.run(_run())


def test_edge_rollback_invoked_and_freezes_when_reap_unconfirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        frozen_calls: List[Dict[str, Any]] = []
        monkeypatch.setattr(
            "botex.core.engine._freeze_workspace_after_unverified_rollback",
            lambda *a, **kw: frozen_calls.append(kw),
        )

        # Case 1: last_edge_verify_reaped=False => skip blind rollback and freeze EVEN WITH ZERO files_touched
        ex_unreaped = _FakeEdgeExecutor({"edge_rollback": [{"ok": True, "restored_paths": []}]})
        clean1 = await _rollback_attempt_async(
            "t_unreaped",
            [],
            str(tmp_path),
            tool_executor=ex_unreaped,
            rollback_security_state={"edge_verify_unreaped_sticky": True, "edge_lease_token": "l1"},
        )
        assert clean1 is False
        assert ex_unreaped.calls == []
        assert len(frozen_calls) == 1

        # Case 2: edge_rollback succeeds and edge_stat_and_hash confirms pre-mutation manifest
        ex_ok = _FakeEdgeExecutor(
            {
                "edge_rollback": [{"ok": True, "restored_paths": ["app.py"], "error_code": None}],
                "edge_stat_and_hash": [
                    {
                        "ok": True,
                        "results": {
                            "app.py": {
                                "exists": True,
                                "is_regular": True,
                                "reparse_or_link": False,
                                "sha256": "deadbeef",
                            }
                        },
                    }
                ],
            }
        )
        clean2 = await _rollback_attempt_async(
            "t_ok",
            ["app.py"],
            str(tmp_path),
            tool_executor=ex_ok,
            rollback_security_state={
                "last_edge_verify_reaped": True,
                "edge_lease_token": "l2",
                "pre_mutation_manifest": {"app.py": {"existed": True, "sha256": "deadbeef"}},
            },
        )
        assert clean2 is True
        assert [c[0] for c in ex_ok.calls] == ["edge_rollback", "edge_stat_and_hash"]

        # Case 3: edge_rollback fails => freezes workspace without running hash probe
        ex_fail = _FakeEdgeExecutor(
            {
                "edge_rollback": [
                    {"ok": False, "restored_paths": [], "error_code": "rollback_unverified"}
                ]
            }
        )
        clean3 = await _rollback_attempt_async(
            "t_fail",
            ["app.py"],
            str(tmp_path),
            tool_executor=ex_fail,
            rollback_security_state={"last_edge_verify_reaped": True, "edge_lease_token": "l3"},
        )
        assert clean3 is False
        assert len(frozen_calls) == 2

    asyncio.run(_run())


def test_remote_executor_reresolves_session_and_workspace_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        class _DummyWS:
            def __init__(self) -> None:
                self.sent: List[Dict[str, Any]] = []

            async def send_json(self, payload: Dict[str, Any]) -> None:
                self.sent.append(payload)

        tok = type("Tok", (), {"jti": "j1", "has_scope": lambda self, s: False})()
        ws1, ws2 = _DummyWS(), _DummyWS()
        s1 = server_cloud._EdgeSession(
            websocket=ws1,
            token_record=tok,
            device_id="dev_reconn",
            workspace_id="ws_reconn",
            capabilities={"allow_edge_verify": True},
        )
        s2 = server_cloud._EdgeSession(
            websocket=ws2,
            token_record=tok,
            device_id="dev_reconn",
            workspace_id="ws_reconn",
            capabilities={"allow_edge_verify": True},
        )
        executor = server_cloud.RemoteWssToolExecutor(s1)
        monkeypatch.setitem(server_cloud._EDGE_SESSIONS, s2.session_key, s2)

        async def _resolve_soon() -> None:
            await asyncio.sleep(0.02)
            assert ws2.sent
            cid = ws2.sent[0]["call_id"]
            s2.note_verify_progress("vid-1")
            s2.resolve_pending(cid, {"ok": True, "status": "passed"})

        t_res = asyncio.create_task(_resolve_soon())
        out = await executor.execute(
            "edge_verify",
            {"verify_id": "vid-1", "timeout_s": 5},
            Path("."),
            task_id="t_reconn",
        )
        await t_res
        assert out["ok"] is True
        assert ws1.sent == [] and len(ws2.sent) == 1

        # Per-workspace lock returns same lock instance for same session_key
        l_a = server_cloud._get_edge_workspace_lock("dev_reconn:ws_reconn")
        l_b = server_cloud._get_edge_workspace_lock("dev_reconn:ws_reconn")
        assert l_a is l_b

    asyncio.run(_run())


def test_malformed_edge_verify_response_marks_unreaped_sticky(tmp_path: Path) -> None:
    async def _run() -> None:
        # Malformed ok=True with status="failed" must be rejected as contract error + unreaped sticky
        ex = _FakeEdgeExecutor(
            {
                "edge_verify": [
                    {
                        "schema_version": 1,
                        "ok": True,
                        "status": "failed",
                        "exit_code": 1,
                        "process_reaped": True,
                    }
                ]
            }
        )
        sec: Dict[str, Any] = {}
        res = await _run_edge_verify_with_reconnect(
            ex,
            task_id="t_bad",
            verify_command="pytest -q",
            workspace_root=tmp_path,
            lease_token="lease-bad",
            timeout_s=60,
            max_output_bytes=8192,
            security_state=sec,
            reconnect_retry_delay_s=0.0,
        )
        assert res["ok"] is False
        assert sec["edge_verify_unreaped_sticky"] is True
        assert sec["last_edge_verify_reaped"] is False

    asyncio.run(_run())
