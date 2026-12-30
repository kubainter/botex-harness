# Edge remote `verify_command` — design spec (spike, Plan 035)

Status: **Implemented (PR #272 Edge host + PR 2 Cloud wiring).** Operator decisions recorded in Section 5.

## 1. Gap today

| Layer | Behavior |
|---|---|
| `botex/core/capability_preflight.py` | `verify_command` with an `edge://` workspace fails closed (`edge_verify_unsupported`); `recipe="tdd"` fails with `capability_missing: exec` unless Edge advertises `allow_exec` + `run_command`. |
| `botex/core/engine.py` | After edits, runs `verify_command` (up to 3 attempts in `verify_passed` loop). `_rollback_attempt_async` invokes Cloud-local `snapshot_manager.rollback_task`, which **cannot restore files on an Edge host** (snapshots live on the Edge). Only `edge_stat_and_hash` exists to detect dirt and trigger `_freeze_workspace_after_unverified_rollback`. |
| `botex/server/server_cloud.py` | `_EdgeSession` builds `RemoteWssToolExecutor` with a fixed 120 s `asyncio.wait_for` timeout and holds a session reference resolved before task start (does not re-resolve after reconnect). Concurrency is capped globally (`3` tasks) with no per-`(device_id, workspace_id)` mutation/verify lease. |
| `botex/edge/runner.py` & `workspaces.py` | Executes inbound `EDGE_TOOL_NAMES` frames (`allow_exec`, `allow_destructive`, `harness_spawn`). No `edge_verify` or `edge_rollback` tool exists. Daemon overrides copy only those 3 flags (`server.py` CLI mirrors them). Idempotency cache is `(task_id, call_id)` with 600 s TTL. |
| `botex/edge/verify_gate.py` | `build_clean_verify_env`, `scan_test_taint`, `_split_verify_command`, `run_external_verify` (WorkOrder path). `run_external_verify` uses synchronous `subprocess.run(..., capture_output=True)` with unbounded memory and no Job Object, cancellation, or progress hooks. |

Net: an Edge worker cannot self-verify or remotely roll back failed edits.

## 2. Security and trust boundary

1. **RCE equivalence (explicit threat model).** On mutating tasks, `allow_edge_verify=true` is **RCE-equivalent**: a worker that edits repository code/tests can execute arbitrary code when the test runner imports it (see `botex/tools/exec_tools.py:8-11`). OS Job Objects / process groups bound process lifetime only — not filesystem, network, registry, or user-privilege isolation. Therefore `allow_edge_verify` requires the same explicit operator trust as `allow_exec` (true isolation requires an ephemeral low-privilege/no-network sandbox, deferred to a later phase).
2. **Separate host opt-in.** New host capability `allow_edge_verify` (default `false`) in host workspace config (`~/.botex/host_workspaces.json` and daemon/CLI overrides), independent of `allow_exec`, plus explicit `edge_verify` + `edge_rollback` entries in advertised `allowed_tools`.
3. **Dual enforcement & executable pinning** (Cloud cannot widen; host has final authority):
   - Cloud: validates `verify_command` with a shared token-aware parser before dispatch (note: `command_policy_error` currently rejects `python -m`; examples use direct allowlisted binaries like `pytest` / `ruff`; any future `python -m` allowance requires an explicit approved-module allowlist).
   - Edge: parses argv with the **same shared parser** (no shell, no `;`/`&&`/pipes/redirections), matches against a host-side **verify allowlist** using exact **token-sequence prefixes** (never raw string prefix or basename-only matching), and resolves/pins the executable to an **absolute host-controlled path outside the workspace** (blocking `./pytest` or Windows workspace shims). `cwd` is pinned to the workspace root via `resolve_safe_path`.
4. **Unconditional process-tree containment.** Windows: Job Object (`WindowsJobGuard`) with kill-on-close; POSIX: new process group + `killpg`. The entire process tree MUST be reaped on **every exit path** (`passed`, `failed`, `timeout`, `cancelled`, or WSS disconnect) — never only on timeout — so passing tests cannot leave background daemons behind.
5. **Test taint (host-authoritative diff, fail-closed).** `scan_test_taint` runs on the Edge before spawning the verifier using **host-controlled diff evidence** (task snapshot preimage vs working tree, or validated git base ref) — never trusting Cloud-supplied `changed_paths` alone and failing closed (`status="blocked"`, `error_code="verify_taint_unavailable"`) if no authoritative diff exists (e.g., non-git dir without snapshot preimage).
   - Protected paths (fail-closed `BLOCKED`, `error_code="verify_taint"`): full `verify_gate.py` list (`.github/`, `skills/`, `pyproject.toml`, `pytest.ini`, `package.json`, `botex.config.json`, `Makefile`, `tox.ini`, `ruff.toml`, `requirements*.txt`, `requirements.lock`, `vitest.config.*`).
   - Existing-test weakening (assertion deletions, `pytest.skip`/`xfail` insertions): stays **fail-closed `BLOCKED` / HITL** (preserving `verify_gate.py:302-310` and `tests/test_verify_gate.py:97-111`). Adding new test files without weakening existing assertions is permitted.
6. **Env & path hygiene (defense in depth, not RCE mitigation).** Run verify with isolated temporary `HOME`/config dirs and a minimal host-controlled `PATH` (tighter than current `build_clean_verify_env`). Before sending `stdout_tail`/`stderr_tail` to Cloud, apply `mask_secrets` and redact workspace-root / user-home absolute path prefixes so host paths do not leak in tracebacks.
7. **Per-workspace serialization.** Cloud and Edge MUST enforce a single-flight mutation+verify lease (`lease_token` / fencing token) per `(device_id, workspace_id)` so concurrent tasks cannot interleave edits, falsify verification, or overwrite each other during rollback.

## 3. WSS wire contract (v1)

Two scoped Edge tools: `edge_verify` and `edge_rollback` (distinct from `run_command`).

### 3.1 `edge_verify` request (tool frame args)
```json
{
  "tool": "edge_verify",
  "args": {
    "schema_version": 1,
    "task_id": "<task_id>",
    "lease_token": "<fencing_token>",
    "verify_id": "<uuidv4>",
    "command": "pytest tests/test_x.py -q",
    "timeout_s": 120,
    "max_output_bytes": 65536
  }
}
```
Input bounds (rejected with `status="blocked"`, `error_code="invalid_args"`): `command` `1..1024` chars, `timeout_s` `1..900` (clamped to `min(requested, host verify_timeout_ceiling_s, remaining_task_budget_s)`), `max_output_bytes` `1024..262144` (clamped to host cap), `verify_id` valid UUIDv4, `lease_token` must match the active workspace lease.

### 3.2 `verify_progress` keepalive frame (Edge -> Cloud, control-lane QoS)
```json
{
  "type": "verify_progress",
  "schema_version": 1,
  "task_id": "<task_id>",
  "verify_id": "<uuidv4>",
  "state": "running",
  "elapsed_ms": 30000,
  "seq": 1
}
```
Emitted every `15–30 s` (well below WSS heartbeat timeout) on the Edge control-lane QoS channel. Refreshes transport liveness and extends the per-call progress-aware deadline in `dispatch_tool_call` up to the hard per-call ceiling (`<= 900 s`).

### 3.3 `edge_verify` response
```json
{
  "schema_version": 1,
  "ok": true,
  "verify_id": "<uuidv4>",
  "status": "passed|failed|timeout|blocked|cancelled|error",
  "exit_code": 0,
  "process_reaped": true,
  "duration_ms": 1234,
  "stdout_tail": "...",
  "stderr_tail": "...",
  "truncated": false,
  "taint": {"blocked": [], "warnings": []},
  "error_code": null
}
```
Semantics:
- `ok` is strictly `status == "passed"`.
- `exit_code` is `int` for `passed`/`failed`, and `null` for `timeout`/`blocked`/`cancelled`/`error`.
- `process_reaped` confirms the process tree exited/was killed before the response was sent.
- Output is streamed via `_OutputRing` (bounded memory, never `subprocess.run(capture_output=True)`), then secret-masked and path-redacted.
- Canonical capability-gate `error_code`s (returned as `status="blocked"` before argument validation): `tool_not_allowed` — the tool name is absent from host `allowed_tools`; `capability_disabled` — host `allow_edge_verify` is `false`.

### 3.4 `edge_rollback` request / response
Scoped strictly by `task_id` + `lease_token`; restores only paths snapshotted for that task on the Edge host, returning `{"ok": bool, "restored_paths": [...], "error_code": null | "..."}`. Refuses to run while any `edge_verify` for that lease is still `running`.

Capability-gate denials use the same canonical `error_code`s as §3.3 — `tool_not_allowed` (tool absent from host `allowed_tools`) and `capability_disabled` (host `allow_edge_verify` is `false`) — returned as `{"ok": false, "restored_paths": [], "error_code": "..."}` before argument validation.

### 3.5 `verify_id` state machine & idempotency
Host tracks `(workspace_id, task_id, verify_id)` across states: `running | passed | failed | timeout | blocked | cancelled | unknown`.
- **Single-flight:** a duplicate `edge_verify` with an active `running` `verify_id` MUST NOT spawn a second process; it attaches/waits on the in-flight run (or returns `status="running"` for poll).
- **Terminal cache TTL:** `>= verify_timeout_ceiling_s + reconnect_grace_s` (e.g., `>= 1200 s` at a `900 s` ceiling), replacing the 600 s generic idempotency TTL for verify entries.
- **Disconnect / teardown:** Edge cancels and reaps the child process tree cleanly if the task is cancelled; if the WSS drops mid-run, the run either completes into the terminal cache or is cancelled and reaped on lease expiry.

## 4. Preflight truth table, engine loop & rollback semantics

### 4.1 Preflight truth table (`edge://` workspace)
`edge_verify_ready` requires **both** `capabilities.allow_edge_verify == True` **and** `"edge_verify"` + `"edge_rollback"` in `capabilities.allowed_tools`.

| Task requirement | `edge_verify_ready` | Edge `allow_exec` + `run_command` | Preflight outcome |
|---|---|---|---|
| `verify_command` set (`requires_exec=false`, non-`tdd`) | `false` | any | Fail closed: `edge_verify_unsupported` |
| `verify_command` set (`requires_exec=false`, non-`tdd`) | `true` | any | **Allow** (via `edge_verify` only; Cloud `exec.enabled` still checked for policy) |
| `recipe="tdd"` (`requires_exec=false`) | `true` | `false` | **Allow** via `edge_verify` only (no `run_command`) — Decision 2 |
| `recipe="tdd"` (`requires_exec=false`) | `false` | `false` | Fail closed: `capability_missing: exec` |
| `requires_exec=true` (any recipe) | any | `false` | Fail closed: `edge_exec_missing` (`requires_exec` means general `run_command`, not merely verify) |

### 4.2 Engine loop, budgets & rollback
- **Session facade:** Cloud engine invokes `edge_verify` / `edge_rollback` through a session-resolving facade (looking up the live `_EdgeSession` per call) so a reconnect does not pin the engine to a closed `RemoteWssToolExecutor`.
- **Budgets:** Define an **aggregate per-task verify budget** (not `3 × 900 s`). Each `edge_verify` call's `timeout_s` is clamped at dispatch to `min(requested, host_ceiling_s, remaining_task_wall_clock_s - rollback_reserve_s)`. If remaining headroom is insufficient, fail closed before dispatch.
- **Outcomes:**
  - `passed` → completion allowed.
  - `failed` / `timeout` → require `process_reaped == true`, invoke `edge_rollback(task_id, lease_token)`, verify clean state with `edge_stat_and_hash`, count in `verify_failures`.
  - `blocked` → fail task immediately with `error_code`; single `edge_rollback` + `edge_stat_and_hash`, no retry loop.
- **WSS disconnect mid-verify:** On reconnect, engine queries/re-sends once with the same `verify_id` (attaching to `running` or reading the cached terminal result — never spawning a duplicate). If still unreachable or `process_reaped` cannot be confirmed, skip blind rollback and **freeze the workspace** (`workspace_freezes`) per `AGENTS.md` §1 invariant. If `edge_rollback` runs and `edge_stat_and_hash` mismatches, freeze the workspace. Never leave dirty files unfrozen.

## 5. Operator decisions (2026-12-26)

1. **Default allowlist: empty.** Every host lists its verify commands explicitly; no per-stack presets ship by default.
2. **`recipe="tdd"`: auto-enable only after host opt-in** (`allow_edge_verify=true` + advertised tools). Without opt-in it keeps failing with `capability_missing: exec`.
3. **Timeout ceiling: default 120 s, host-configurable ceiling up to 900 s hard cap** (operator judged 300 s too low for Edge suites). Subject to per-call/progress-aware transport deadlines, `verify_progress` keepalive, and aggregate engine wall-clock clamping (Section 4.2).

## 6. Implementation split (0% file overlap)

**PR 1 — Edge host side** (must merge first; zero Cloud behavior change)
- `botex/edge/runner.py`: first-class async `edge_verify` handler (bounded `_OutputRing`, unconditional process-tree reaping, `verify_progress` control-lane frames, `verify_id` state machine & extended TTL), `edge_rollback` handler, `allow_edge_verify` + verify allowlist + `verify_timeout_ceiling_s` in `EdgeCapabilities`, advertise tools.
- `botex/edge/verify_gate.py`: pure reusable helpers only (shared argv parser, executable pinning, host-diff `scan_test_taint`, isolated env/path redaction) — do **not** thinly wrap synchronous `run_external_verify`.
- `botex/edge/workspaces.py` & `server.py`: persist/propagate `allow_edge_verify`, `verify_allowlist`, `verify_timeout_ceiling_s` in workspace overrides and Edge CLI flags.
- Tests: `tests/test_edge_verify_handler.py` (allowlist token-prefix & binary pinning, taint fail-closed, unconditional process reaping, `verify_id` single-flight & TTL, `edge_rollback`, output bounds/masking/redaction).

**PR 2 — Cloud side** (zero file overlap with PR 1; stays fail-closed against old Edges)
- `botex/core/capability_preflight.py`: implement the Section 4.1 truth table (`edge_verify_ready`, `tdd` opt-in, `requires_exec` separation).
- `botex/core/tool_executor.py` & `botex/server/server_cloud.py`: per-call / progress-aware `dispatch_tool_call` deadline, `verify_progress` frame handling, live `_EdgeSession` re-resolution facade, per-`(device_id, workspace_id)` single-flight mutation+verify lease.
- `botex/core/engine.py`: remote `edge_verify` + `edge_rollback` + `edge_stat_and_hash` wiring, aggregate verify budget clamping, reconnect attach/poll, fail-closed `workspace_freezes`.
- Tests: extend `tests/test_capability_preflight.py`, add `tests/test_engine_edge_verify.py` (lease serialization, disconnect attach, remote rollback, freeze on unconfirmed reap/hash mismatch).

Convert PR 1 and PR 2 into concrete numbered implementation plans before dispatching workers.
