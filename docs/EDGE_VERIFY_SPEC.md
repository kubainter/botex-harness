# Edge remote `verify_command` — design spec (spike, Plan 035)

Status: **Operator decisions recorded (see Section 5); pending review and merge.** No runtime code changes accompany this document.

## 1. Gap today

| Layer | Behavior |
|---|---|
| `botex/core/capability_preflight.py` | `verify_command` with an `edge://` workspace fails closed (`edge_verify_unsupported`); `recipe="tdd"` fails with `capability_missing: exec`. |
| `botex/core/engine.py` | After edits, runs `verify_command` (verification loop around `verify_passed`); on failure rolls back the snapshot (`_rollback_attempt_async`) and, if rollback cannot be confirmed clean, freezes the workspace (`_freeze_workspace_after_unverified_rollback`). |
| `botex/edge/runner.py` | Executes inbound tool frames. `run_command` requires host `allow_exec`, is bounded by the host allowlist, `exec_deny_args`, `exec_timeout_s` (default 120) and `max_output_bytes` (default 65536). Cloud may only **narrow** via `_exec_policy`. There is no `edge_verify` handler. |
| `botex/edge/verify_gate.py` | `build_clean_verify_env`, `scan_test_taint`, `_split_verify_command`, `run_external_verify` — for WorkOrders, not wired to Edge tool frames. |

Net: an Edge worker cannot self-verify, so the orchestrator verifies by hand. Generic `allow_exec` is too broad a lever to reuse for this.

## 2. Security and trust boundary

1. **Separate host opt-in.** New host capability `allow_edge_verify` (default `false`) in the host workspace config, independent of `allow_exec`. A host may allow verify without allowing arbitrary `run_command`.
2. **Dual enforcement** (Cloud cannot widen, host has the final word):
   - Cloud: `command_policy_error()` on the `verify_command` before dispatch; preflight requires the edge to advertise `allow_edge_verify`.
   - Edge: command must match a host-side **verify allowlist** (argv-prefix match after `_split_verify_command`, no shell, no `;`/`&&`/pipes). Env is built by `build_clean_verify_env()` (secrets scrubbed). cwd is pinned to the workspace root via `resolve_safe_path`.
3. **Process containment.** Windows: Job Object (`WindowsJobGuard`) with kill-on-close; POSIX: new process group, `killpg` on timeout. Timeout is clamped to `min(requested, host verify_timeout_ceiling_s)`; default 120 s, host-configurable up to 900 s (Section 5, decision 3).
4. **Test taint.** `scan_test_taint` runs on the Edge side against the edit diff before the verify command is spawned. Proposed: **fail closed (`BLOCKED`, `error_code=verify_taint`)** for protected paths (`.github/`, `skills/`, `pyproject.toml`, `pytest.ini`, `package.json`, `botex.config.json`); assertion deletions/test edits only **WARN** (reported in the result, do not block). Rationale: protected paths change what the verifier executes; test edits are normal in TDD.
5. **No new trust in Cloud output.** Cloud-supplied strings are data; the Edge ignores any Cloud-supplied env, cwd, or shell flags.

## 3. WSS wire contract

New scoped tool `edge_verify` (not `run_command`), so the host policy and audit trail are distinct.

Request (tool frame args):
```json
{"tool": "edge_verify",
 "args": {"command": "python -m pytest tests/test_x.py -q",
          "timeout_s": 120, "max_output_bytes": 65536,
          "changed_paths": ["botex/foo.py"], "verify_id": "<uuid>"}}
```

Response:
```json
{"ok": true, "verify_id": "<uuid>",
 "status": "passed|failed|timeout|blocked|error",
 "exit_code": 0, "duration_ms": 1234,
 "stdout_tail": "...", "stderr_tail": "...", "truncated": false,
 "taint": {"blocked": [], "warnings": []},
 "error_code": null}
```

Rules:
- Output captured through `_OutputRing` (bounded), then `mask_secrets` before leaving the host. Size is `min(requested, host max_output_bytes)`.
- Timeout defaults to 120 s; the host may raise its ceiling (`verify_timeout_ceiling_s`) up to a hard cap of 900 s. While a verify runs longer than 30 s the Edge sends a `verify_progress` keepalive frame so WSS idle timeouts do not read as a disconnect. On expiry the process tree is killed and `status="timeout"` is returned.
- `verify_id` makes the call idempotent-by-id for reconnect handling (Section 4).
- `status="blocked"` is returned for: `allow_edge_verify=false`, allowlist miss, taint block. These are not retried.
- Missing `edge_verify` in the edge's advertised capabilities → preflight keeps `edge_verify_unsupported` (backward compatible with old Edges).

## 4. Engine and rollback semantics

- `engine.py` calls `edge_verify` through the existing tool executor when the workspace is `edge://` and `verify_command` is set, using the same `verify_passed` loop as local verify.
- `passed` → completion allowed. `failed`/`timeout` → same path as local failure: snapshot rollback, counted in `verify_failures`.
- `blocked` → task fails with the `error_code`; **no rollback loop retry**, edits are rolled back once.
- **WSS disconnect mid-verify**: result is unknown, so treated as failed. Engine retries `edge_verify` once with the same `verify_id` after reconnect (the Edge returns the cached result if the run finished, otherwise runs again). If still unreachable, roll back; if rollback cannot be confirmed clean (`edge_stat_and_hash` manifest), **freeze the workspace** per AGENTS.md invariant. Never leave dirty files unfrozen.
- **`recipe="tdd"`**: if the host has `allow_edge_verify`, `tdd` satisfies its `exec` requirement via `edge_verify` only (no general `run_command`). Without the opt-in it keeps failing with `capability_missing: exec`. (Decision 2: approved, opt-in only.)

## 5. Operator decisions (2026-12-26)

1. **Default allowlist: empty.** Every host lists its verify commands explicitly; no per-stack presets ship by default.
2. **`recipe="tdd"`: auto-enable only after host opt-in** (`allow_edge_verify=true`). Without opt-in it keeps failing with `capability_missing: exec`.
3. **Timeout: default 120 s, host-configurable ceiling, hard cap 900 s.** The operator judged 300 s too low for work over Edge. The 900 s cap is a proposal from the spec author and needs operator confirmation at implementation time. Long runs require the `verify_progress` keepalive (Section 3) and the engine-level wall-clock budget must exceed the verify timeout.

## 6. Implementation split (0% file overlap)

**PR 1 — Edge side** (`botex/edge/`, edge tests)
- `botex/edge/runner.py`: `edge_verify` handler, `allow_edge_verify` + verify allowlist in `EdgeCapabilities`, advertise capability.
- `botex/edge/verify_gate.py`: thin reuse helper (taint + env + split) for the handler if needed.
- Tests: new `tests/test_edge_verify_handler.py` (policy, taint, timeout, truncation, masking, idempotent `verify_id`).

**PR 2 — Cloud side** (`botex/core/`, cloud tests)
- `botex/core/capability_preflight.py`: replace the unconditional `edge_verify_unsupported` with a capability check; `tdd` handling.
- `botex/core/engine.py` (+ tool executor routing): remote verify call, disconnect handling, rollback/freeze.
- Tests: extend `tests/test_capability_preflight.py`, new `tests/test_engine_edge_verify.py` (rollback, freeze, disconnect).

PR 1 must merge first; PR 2 stays fail-closed against Edges that do not advertise the capability. After the operator answers Section 5, convert each PR into a concrete plan (039+) before dispatching workers.
