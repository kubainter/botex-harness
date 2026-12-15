"""Voice Conversation Lane (Plan 070): Edge Daemon ``POST /assistant/chat``.

Hermetic — no Cloud, no websockets. A fake Cloud socket drives the real
``EdgeRunner._serve`` receive loop behind the daemon's real loopback IPC.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

import pytest

import botex.edge.runner as runner
from botex.edge.runner import EdgeHostDaemon, EdgeRunner, EdgeWorkspaceAgent
from botex.edge.workspaces import save_workspaces_registry

_WS_PRIMARY = "ws_aaaabbbb0001"
_WS_SECONDARY = "ws_ccccddee0002"
_TOKEN = "lb-tok-voice-123"
_AUTH = {"X-Loopback-Token": _TOKEN}
_SECRET_TEXT = "Mój klucz to sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ0123 i AKIAIOSFODNN7EXAMPLE, co to?"


class _FakeInventoryService:
    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    def get_cached_snapshot(self) -> List[Dict[str, Any]]:
        return []


class _FakeCloudWS:
    """Cloud-side WSS stand-in: records outbound frames, yields inbound ones.

    An enqueued ``None`` ends iteration the way a closed socket would.
    """

    def __init__(self, agent: Any) -> None:
        self.agent = agent
        self.sent: List[Dict[str, Any]] = []
        self.inbound: asyncio.Queue[Optional[Dict[str, Any]]] = asyncio.Queue()
        self.task: Optional[asyncio.Task[None]] = None
        self.answered: List[str] = []

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    async def close(self) -> None:
        self.inbound.put_nowait(None)

    def __aiter__(self) -> _FakeCloudWS:
        return self

    async def __anext__(self) -> str:
        frame = await self.inbound.get()
        if frame is None:
            raise StopAsyncIteration
        return json.dumps(frame)

    @property
    def requests(self) -> List[Dict[str, Any]]:
        return [frame for frame in self.sent if frame.get("type") == "assistant_chat_req"]

    async def next_request(self) -> Dict[str, Any]:
        """Wait for the first chat request not yet answered and return it."""
        await _until(lambda: len(self.requests) > len(self.answered))
        request = self.requests[len(self.answered)]
        self.answered.append(request["request_id"])
        return request

    def push(self, frame_type: str, request_id: str, **fields: Any) -> None:
        self.inbound.put_nowait({"type": frame_type, "request_id": request_id, **fields})


async def _until(predicate: Any, timeout_s: float = 3.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached before timeout")
        await asyncio.sleep(0.01)


async def _go_online(agent: Any) -> _FakeCloudWS:
    """Attach a fake Cloud socket and drive the real receive loop to ``hello_ack``."""
    fake = _FakeCloudWS(agent)
    agent._ws = fake
    fake.task = asyncio.create_task(agent._serve(fake))
    await _until(lambda: fake.sent)
    assert fake.sent[0]["type"] == "hello"
    fake.inbound.put_nowait({"type": "hello_ack"})
    await _until(lambda: agent._session_established)
    return fake


async def _drop(fake: _FakeCloudWS) -> None:
    """Cloud closes the socket: ``_serve`` ends and its ``finally`` trips."""
    if not fake.task.done():
        fake.inbound.put_nowait(None)
    await asyncio.wait_for(fake.task, timeout=3.0)
    fake.agent._ws = None


async def _request(
    port: int,
    body: Any = None,
    *,
    headers: Optional[Dict[str, str]] = None,
    raw_body: Optional[bytes] = None,
) -> Tuple[int, bytes, Dict[str, Any]]:
    """Raw ``POST /assistant/chat`` against the loopback port -> (status, line, JSON)."""
    payload = raw_body if raw_body is not None else json.dumps(body).encode("utf-8")
    sent = {"Host": f"127.0.0.1:{port}", "Content-Length": str(len(payload)), **(headers or {})}
    head = "".join(f"{key}: {value}\r\n" for key, value in sent.items())
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(f"POST /assistant/chat HTTP/1.1\r\n{head}\r\n".encode("ascii") + payload)
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(65536), timeout=10.0)
    finally:
        writer.close()
        await writer.wait_closed()
    status_line, _, rest = raw.partition(b"\r\n")
    _head, _, body_bytes = rest.partition(b"\r\n\r\n")
    return int(status_line.split()[1]), status_line, json.loads(body_bytes)


def _ws_entry(ws_id: str, root: Path) -> Dict[str, Any]:
    return {
        "workspace_id": ws_id,
        "root": str(root),
        "label": ws_id,
        "state": "enrolled",
        "added_at": "2026-12-07T00:00:00+00:00",
        "source": "manual",
        "local_admin": False,
        "caps_overrides": {},
    }


class _Harness:
    def __init__(self, daemon: EdgeHostDaemon, port: int, swarm_home: Path) -> None:
        self.daemon = daemon
        self.port = port
        self.swarm_home = swarm_home
        self.clouds: Dict[str, _FakeCloudWS] = {}
        self.stopped = False

    def agent(self, ws_id: str = _WS_PRIMARY) -> EdgeWorkspaceAgent:
        return self.daemon._ws_agent_index[ws_id]


@asynccontextmanager
async def _harness(
    tmp_path: Path, *workspace_ids: str, online: bool = True
) -> AsyncIterator[_Harness]:
    """Started host daemon; with ``online`` every enrolled agent gets a live session."""
    ids = workspace_ids or (_WS_PRIMARY,)
    entries = []
    for ws_id in ids:
        root = tmp_path / ws_id
        root.mkdir()
        entries.append(_ws_entry(ws_id, root))
    swarm_home = tmp_path / "swarm"
    swarm_home.mkdir()
    ws_file = tmp_path / "host_workspaces.json"
    save_workspaces_registry(
        {"version": 1, "device_id": "host_voice01", "workspaces": entries}, path=ws_file
    )
    daemon = EdgeHostDaemon(
        "ws://127.0.0.1:9/api/edge/ws",
        workspaces_file=ws_file,
        swarm_home=swarm_home,
        state_file=swarm_home / "edge_daemon.json",
        lock_path=swarm_home / "edge_daemon.lock",
        loopback_token=_TOKEN,
        inventory_service=_FakeInventoryService(),
        resolve_token_fn=lambda *a, **k: ("tok", "test"),
    )
    res = await daemon.start()
    assert (res["ok"], res["mode"]) == (True, "spawned")
    h = _Harness(daemon, int(res["loopback_port"]), swarm_home)
    try:
        if online:
            for ws_id in ids:
                h.clouds[ws_id] = await _go_online(h.agent(ws_id))
        yield h
    finally:
        for cloud in h.clouds.values():
            await _drop(cloud)
        if not h.stopped:
            await daemon.stop(drain_timeout_s=1.0)


@pytest.mark.parametrize(
    "headers, status, error",
    [
        ({}, 401, "unauthorized_loopback_token"),
        ({"X-Loopback-Token": "not-the-token"}, 401, "unauthorized_loopback_token"),
        ({"Authorization": "Bearer not-the-token"}, 401, "unauthorized_loopback_token"),
        ({"Origin": "https://evil.example.com"}, 403, "forbidden_origin"),
        (
            {"Origin": "https://evil.example.com", "X-Loopback-Token": _TOKEN},
            403,
            "forbidden_origin",
        ),
        (
            {"Host": "evil.example.com:80", "X-Loopback-Token": _TOKEN},
            403,
            "forbidden_host_header",
        ),
    ],
)
def test_assistant_chat_is_behind_the_loopback_guards(
    tmp_path: Path, headers: Dict[str, str], status: int, error: str
) -> None:
    async def _run() -> None:
        async with _harness(tmp_path) as h:
            got_status, _, body = await _request(h.port, {"text": "Cześć"}, headers=headers)
            assert (got_status, body) == (status, {"ok": False, "error": error})
            assert h.clouds[_WS_PRIMARY].requests == []
            assert h.daemon._pending_assistant_chats == {}

    asyncio.run(_run())


@pytest.mark.parametrize(
    "headers",
    [
        {"X-Loopback-Token": _TOKEN},
        {"Authorization": f"Bearer {_TOKEN}"},
        {"Authorization": f"Bearer {_TOKEN}", "Origin": "http://localhost:4317"},
    ],
)
def test_assistant_chat_accepts_loopback_token_or_bearer(
    tmp_path: Path, headers: Dict[str, str]
) -> None:
    async def _run() -> None:
        async with _harness(tmp_path) as h:
            cloud = h.clouds[_WS_PRIMARY]
            turn = asyncio.create_task(_request(h.port, {"text": "Cześć"}, headers=headers))
            request = await cloud.next_request()
            cloud.push("assistant_chat_done", request["request_id"], reply="Cześć!")
            status, _, body = await turn
            assert (status, body["ok"], body["reply"]) == (200, True, "Cześć!")

    asyncio.run(_run())


@pytest.mark.parametrize(
    "body, raw_body",
    [
        ({}, None),
        ({"text": ""}, None),
        ({"text": " \t\n"}, None),
        ({"text": None}, None),
        ({"text": 123}, None),
        ({"text": ["cześć"]}, None),
        (None, b"{not json"),
    ],
)
def test_assistant_chat_rejects_empty_text(
    tmp_path: Path, body: Any, raw_body: Optional[bytes]
) -> None:
    async def _run() -> None:
        async with _harness(tmp_path) as h:
            status, _, got = await _request(h.port, body, headers=_AUTH, raw_body=raw_body)
            assert (status, got) == (400, {"ok": False, "error": "empty_text"})
            assert h.clouds[_WS_PRIMARY].requests == []

    asyncio.run(_run())


def test_assistant_chat_offline_is_503_and_never_spools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No usable tunnel -> immediate offline answer, nothing queued for replay."""
    spool_calls: List[Any] = []
    real_spool = runner._pending_loopback_spool

    def _spy_spool(swarm_home: Path) -> Any:
        spool_calls.append(swarm_home)
        return real_spool(swarm_home)

    monkeypatch.setattr(runner, "_pending_loopback_spool", _spy_spool)
    monkeypatch.setattr(
        runner, "_spool_pending_loopback_order", lambda *a, **k: spool_calls.append((a, k))
    )

    async def _run() -> None:
        async with _harness(tmp_path, online=False) as h:
            agent = h.agent()
            offline = dict(runner._ASSISTANT_OFFLINE_REPLY)
            for body in ({"text": "Co u ciebie?"}, {"text": "?", "workspace_id": "ws_nope"}):
                status, line, got = await _request(h.port, body, headers=_AUTH)
                assert (status, line, got) == (503, b"HTTP/1.1 503 Service Unavailable", offline)

            # Socket attached but the hello/hello_ack handshake has not finished.
            unshaken = _FakeCloudWS(agent)
            agent._ws = unshaken
            unshaken.task = asyncio.create_task(agent._serve(unshaken))
            await _until(lambda: unshaken.sent)
            try:
                status, _, got = await _request(h.port, {"text": "Cześć"}, headers=_AUTH)
                assert (status, got) == (503, offline)
                assert unshaken.requests == []
            finally:
                await _drop(unshaken)

            assert agent._ws is None
            assert h.daemon._pending_assistant_chats == {}

        assert spool_calls == []
        assert not (h.swarm_home / "pending_loopback_orders.jsonl").exists()
        assert [p.name for p in h.swarm_home.iterdir() if "pending" in p.name] == []
        outbox = h.swarm_home / "edge_outbox.jsonl"
        assert not outbox.exists() or "assistant" not in outbox.read_text(encoding="utf-8")

    asyncio.run(_run())


def test_assistant_chat_online_roundtrip_masks_text_and_streams(tmp_path: Path) -> None:
    async def _run() -> None:
        async with _harness(tmp_path) as h:
            cloud = h.clouds[_WS_PRIMARY]
            pending = h.daemon._pending_assistant_chats
            turn = asyncio.create_task(
                _request(h.port, {"text": _SECRET_TEXT, "session_id": "sess-abc-1"}, headers=_AUTH)
            )
            request = await cloud.next_request()
            assert request == {
                "type": "assistant_chat_req",
                "request_id": request["request_id"],
                "workspace_id": _WS_PRIMARY,
                "scope": f"assistant:{_WS_PRIMARY}",
                "text": "Mój klucz to [REDACTED] i [REDACTED], co to?",
                "session_id": "sess-abc-1",
                "locale": "pl-PL",
                "profile": "voice_readonly",
            }
            assert uuid.UUID(request["request_id"]).version == 4
            assert request["request_id"] in pending

            cloud.push("assistant_chat_delta", request["request_id"], delta="Dzień ")
            cloud.push("assistant_chat_delta", request["request_id"], delta="dobry.")
            cloud.push("assistant_chat_delta", request["request_id"], delta=7)
            await _until(lambda: len(pending[request["request_id"]]["deltas"]) == 2)
            cloud.push(
                "assistant_chat_done",
                request["request_id"],
                reply="Dzień dobry.",
                session_id="sess-abc-1",
                model="bielik-v3.2",
            )
            status, line, body = await turn
            latency = body.pop("latency_ms")
            assert (status, line) == (200, b"HTTP/1.1 200 OK")
            assert body == {
                "ok": True,
                "reply": "Dzień dobry.",
                "session_id": "sess-abc-1",
                "degraded": False,
                "cost_usd": 0.0,
                "model": "bielik-v3.2",
                "ephemeral": True,
            }
            assert isinstance(latency, int) and latency >= 0
            assert request["request_id"] not in pending

            # A ``done`` without ``reply`` yields the accumulated deltas instead.
            turn = asyncio.create_task(_request(h.port, {"text": "Dalej"}, headers=_AUTH))
            request = await cloud.next_request()
            cloud.push("assistant_chat_delta", request["request_id"], delta="Odpowiedź ")
            cloud.push("assistant_chat_delta", request["request_id"], delta="z delty.")
            cloud.push(
                "assistant_chat_done",
                request["request_id"],
                session_id="sess-abc-2",
                degraded=True,
                cost_usd=0.0012,
                ephemeral=False,
                model="nvidia/llama-3.1-8b",
            )
            status, _, body = await turn
            body.pop("latency_ms")
            assert (status, body) == (
                200,
                {
                    "ok": True,
                    "reply": "Odpowiedź z delty.",
                    "session_id": "sess-abc-2",
                    "degraded": True,
                    "cost_usd": 0.0012,
                    "model": "nvidia/llama-3.1-8b",
                    "ephemeral": False,
                },
            )
            assert pending == {}

    asyncio.run(_run())


def test_assistant_chat_defaults_and_sanitizes_optional_fields(tmp_path: Path) -> None:
    async def _run() -> None:
        async with _harness(tmp_path, _WS_PRIMARY, _WS_SECONDARY) as h:
            cloud = h.clouds[_WS_PRIMARY]
            turn = asyncio.create_task(_request(h.port, {"text": "  Cześć  "}, headers=_AUTH))
            request = await cloud.next_request()
            assert (request["workspace_id"], request["scope"]) == (
                _WS_PRIMARY,
                f"assistant:{_WS_PRIMARY}",
            )
            assert (request["session_id"], request["locale"]) == ("", "pl-PL")
            assert request["text"] == "Cześć"
            cloud.push(
                "assistant_chat_done", request["request_id"], reply="Cześć!", session_id=12345
            )
            status, _, body = await turn
            body.pop("latency_ms")
            assert (status, body) == (
                200,
                {
                    "ok": True,
                    "reply": "Cześć!",
                    "session_id": "",
                    "degraded": False,
                    "cost_usd": 0.0,
                    "model": "",
                    "ephemeral": True,
                },
            )

            turn = asyncio.create_task(
                _request(
                    h.port,
                    {
                        "text": "Hello",
                        "session_id": "../etc/passwd",
                        "locale": "pl-PL\r\nX-Injected: 1",
                    },
                    headers=_AUTH,
                )
            )
            request = await cloud.next_request()
            assert (request["session_id"], request["locale"]) == ("", "pl-PL")
            cloud.push("assistant_chat_done", request["request_id"], reply="Hi", cost_usd=True)
            status, _, body = await turn
            assert (status, body["reply"], body["cost_usd"]) == (200, "Hi", 0.0)

    asyncio.run(_run())


def test_assistant_chat_cloud_error_is_502(tmp_path: Path) -> None:
    async def _run() -> None:
        async with _harness(tmp_path) as h:
            cloud = h.clouds[_WS_PRIMARY]
            cases = (
                (
                    {"error": "rate_limited", "detail": "upstream rejected token=abcdefgh123456"},
                    {
                        "ok": False,
                        "error": "rate_limited",
                        "detail": "upstream rejected [REDACTED]",
                    },
                ),
                ({"error": "bad code!"}, {"ok": False, "error": "assistant_error", "detail": ""}),
                ({}, {"ok": False, "error": "assistant_error", "detail": ""}),
            )
            for fields, expected in cases:
                turn = asyncio.create_task(_request(h.port, {"text": "Pytanie"}, headers=_AUTH))
                request = await cloud.next_request()
                cloud.push("assistant_chat_error", request["request_id"], **fields)
                status, line, body = await turn
                assert (status, line) == (502, b"HTTP/1.1 502 Bad Gateway")
                assert body == expected
                assert h.daemon._pending_assistant_chats == {}

    asyncio.run(_run())


def test_assistant_chat_timeout_is_504_and_drops_late_reply(tmp_path: Path) -> None:
    async def _run() -> None:
        async with _harness(tmp_path) as h:
            h.daemon._assistant_chat_timeout_s = 0.25
            cloud = h.clouds[_WS_PRIMARY]
            started = time.monotonic()
            status, line, body = await _request(h.port, {"text": "Pytanie"}, headers=_AUTH)
            elapsed = time.monotonic() - started
            assert (status, line, body) == (
                504,
                b"HTTP/1.1 504 Gateway Timeout",
                {"ok": False, "error": "assistant_timeout"},
            )
            assert 0.2 <= elapsed < 5.0
            assert h.daemon._pending_assistant_chats == {}

            # The orphaned reply is ignored and the receive loop stays healthy.
            (orphan,) = cloud.requests
            cloud.answered.append(orphan["request_id"])
            cloud.push("assistant_chat_done", orphan["request_id"], reply="late")
            turn = asyncio.create_task(_request(h.port, {"text": "Jeszcze raz"}, headers=_AUTH))
            request = await cloud.next_request()
            assert request["request_id"] != orphan["request_id"]
            cloud.push("assistant_chat_done", request["request_id"], reply="OK")
            status, _, body = await turn
            assert (status, body["reply"]) == (200, "OK")
            assert not cloud.task.done()

    asyncio.run(_run())


def test_assistant_chat_midflight_disconnect_is_immediate_503(tmp_path: Path) -> None:
    """Cloud drops the socket mid-turn: the caller gets offline now, not at the timeout."""

    async def _run() -> None:
        async with _harness(tmp_path) as h:
            h.daemon._assistant_chat_timeout_s = 30.0
            cloud = h.clouds[_WS_PRIMARY]
            started = time.monotonic()
            turn = asyncio.create_task(_request(h.port, {"text": "Pytanie"}, headers=_AUTH))
            request = await cloud.next_request()
            assert request["request_id"] in h.daemon._pending_assistant_chats
            await _drop(cloud)
            status, _, body = await asyncio.wait_for(turn, timeout=5.0)
            assert (status, body) == (503, dict(runner._ASSISTANT_OFFLINE_REPLY))
            assert time.monotonic() - started < 10.0
            assert h.daemon._pending_assistant_chats == {}

    asyncio.run(_run())


def test_assistant_chat_send_failure_or_drain_is_offline(tmp_path: Path) -> None:
    async def _run() -> None:
        async with _harness(tmp_path) as h:
            cloud = h.clouds[_WS_PRIMARY]
            offline = dict(runner._ASSISTANT_OFFLINE_REPLY)

            async def _dead_send(raw: str) -> None:
                raise ConnectionError("socket closed")

            cloud.send = _dead_send
            status, _, body = await _request(h.port, {"text": "Pytanie"}, headers=_AUTH)
            assert (status, body) == (503, offline)

            h.daemon._draining = True
            try:
                status, _, body = await _request(h.port, {"text": "Pytanie"}, headers=_AUTH)
                assert (status, body) == (503, offline)
            finally:
                h.daemon._draining = False
            assert h.daemon._pending_assistant_chats == {}

    asyncio.run(_run())


def test_assistant_chat_daemon_stop_resolves_inflight_turn_offline(tmp_path: Path) -> None:
    async def _run() -> None:
        async with _harness(tmp_path) as h:
            cloud = h.clouds[_WS_PRIMARY]
            turn = asyncio.create_task(_request(h.port, {"text": "Pytanie"}, headers=_AUTH))
            await cloud.next_request()
            await asyncio.wait_for(h.daemon.stop(drain_timeout_s=1.0), timeout=5.0)
            h.stopped = True
            status, _, body = await asyncio.wait_for(turn, timeout=5.0)
            assert (status, body) == (503, dict(runner._ASSISTANT_OFFLINE_REPLY))

    asyncio.run(_run())


def test_assistant_chat_routing_and_disconnect_are_per_workspace(tmp_path: Path) -> None:
    async def _run() -> None:
        async with _harness(tmp_path, _WS_PRIMARY, _WS_SECONDARY) as h:
            primary, secondary = h.clouds[_WS_PRIMARY], h.clouds[_WS_SECONDARY]
            pending = h.daemon._pending_assistant_chats
            turn_a = asyncio.create_task(_request(h.port, {"text": "Do pierwszego"}, headers=_AUTH))
            turn_b = asyncio.create_task(
                _request(
                    h.port,
                    {"text": "Do drugiego", "workspace_id": _WS_SECONDARY},
                    headers=_AUTH,
                )
            )
            request_a = await primary.next_request()
            request_b = await secondary.next_request()
            assert (request_a["scope"], request_b["scope"]) == (
                f"assistant:{_WS_PRIMARY}",
                f"assistant:{_WS_SECONDARY}",
            )

            await _drop(secondary)
            status, _, body = await asyncio.wait_for(turn_b, timeout=5.0)
            assert (status, body) == (503, dict(runner._ASSISTANT_OFFLINE_REPLY))
            assert not turn_a.done()
            assert request_a["request_id"] in pending

            primary.push("assistant_chat_done", request_a["request_id"], reply="Pierwszy odpowiada")
            status, _, body = await turn_a
            assert (status, body["reply"]) == (200, "Pierwszy odpowiada")
            assert pending == {}

            status, _, body = await _request(
                h.port, {"text": "Do drugiego", "workspace_id": _WS_SECONDARY}, headers=_AUTH
            )
            assert (status, body) == (503, dict(runner._ASSISTANT_OFFLINE_REPLY))
            assert len(secondary.requests) == 1

    asyncio.run(_run())


def test_runner_without_sink_ignores_assistant_frames(tmp_path: Path) -> None:
    """Single-workspace runners stay inert: no daemon sink, no registry to resolve."""

    async def _run() -> None:
        agent = EdgeRunner(
            "ws://127.0.0.1:9/api/edge/ws",
            token="tok",
            workspace_root=tmp_path,
            discover_harnesses_fn=lambda: [],
        )
        assert agent._assistant_frame_sink is None
        fake = _FakeCloudWS(agent)
        agent._ws = fake
        fake.task = asyncio.create_task(agent._serve(fake))
        await _until(lambda: fake.sent)
        fake.push("assistant_chat_delta", "req-x", delta="ignored")
        fake.push("assistant_chat_done", "req-x", reply="ignored")
        fake.push("assistant_chat_error", "req-x", error="ignored")
        await _drop(fake)
        assert [frame["type"] for frame in fake.sent] == ["hello"]

    asyncio.run(_run())


def _audit_records(swarm_home: Path) -> List[Dict[str, Any]]:
    path = swarm_home / "voice_chat_turns.jsonl"
    if not path.exists():
        return []
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def test_assistant_chat_writes_local_turn_audit(tmp_path: Path) -> None:
    async def _run() -> None:
        async with _harness(tmp_path) as h:
            cloud = h.clouds[_WS_PRIMARY]
            turn = asyncio.create_task(
                _request(h.port, {"text": "Audit me please", "session_id": "sa1"}, headers=_AUTH)
            )
            request = await cloud.next_request()
            first_request_id = request["request_id"]
            cloud.push(
                "assistant_chat_done",
                request["request_id"],
                reply="ok",
                session_id="sa1",
                model="bielik-v3.2",
                provider="ollama",
                cost_usd=0.0,
            )
            status, _, _body = await turn
            assert status == 200

            turn = asyncio.create_task(_request(h.port, {"text": "Again"}, headers=_AUTH))
            request = await cloud.next_request()
            cloud.push(
                "assistant_chat_error",
                request["request_id"],
                error="voice_chat_failed",
                detail="upstream exploded",
            )
            status, _, _body = await turn
            assert status == 502

            records = _audit_records(h.swarm_home)
            assert len(records) == 2

            done_rec = records[0]
            assert done_rec["lane"] == "voice_readonly_edge"
            assert done_rec["status"] == "done"
            assert done_rec["provider"] == "ollama"
            assert done_rec["model"] == "bielik-v3.2"
            assert done_rec["workspace_id"] == _WS_PRIMARY
            assert done_rec["request_id"] == first_request_id
            assert "Audit me please" in done_rec["text"]
            assert done_rec["cost_usd"] == 0.0
            assert isinstance(done_rec["duration_ms"], int)

            err_rec = records[1]
            assert err_rec["status"] == "error"
            assert err_rec["error"] == "voice_chat_failed"
            assert "upstream exploded" in err_rec["detail"]

    asyncio.run(_run())


def test_assistant_chat_offline_writes_audit(tmp_path: Path) -> None:
    async def _run() -> None:
        async with _harness(tmp_path, online=False) as h:
            status, _, _body = await _request(h.port, {"text": "offline?"}, headers=_AUTH)
            assert status == 503

            records = _audit_records(h.swarm_home)
            assert len(records) == 1
            assert records[0]["status"] == "offline"
            assert records[0]["error"] == "offline"
            assert records[0]["lane"] == "voice_readonly_edge"
            assert "offline?" in records[0]["text"]

    asyncio.run(_run())
