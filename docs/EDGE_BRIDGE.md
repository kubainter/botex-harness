# BoteX Cloud-Edge Bridge (`botex edge`)

Guide for pairing a local workstation with **BoteX Cloud** over an outbound compressed WebSocket tunnel (`/api/edge/ws`), without opening inbound ports on the workstation or syncing provider keys locally.

## 0. Quick Workstation Onboarding (`uv tool` + Cloud MCP + Caller Skill)

Use this flow on any new machine that connects a local IDE/agent to an existing **BoteX Cloud** server (no local `server.py` checkout required):

1. **Install the CLI package (`botex`):**
   ```bash
   uv tool install git+https://github.com/kubainter/botex-harness.git
   ```
   *(Run `botex setup` at any time to print the interactive setup checklist.)*

2. **Export the caller-facing `botex` skill (`SKILL.md` + `references/`):**
   ```bash
   botex skills export --target ai
   ```
   Presets: `ai` (`~/.ai/skills`), `claude` (`~/.claude/skills`), `gemini` (`~/.gemini/skills`), `devin` (`~/.config/devin/skills`), or pass any custom directory path (`--force` to overwrite). MCP clients can also read the skill directly via `botex://skills/botex`.

3. **Configure Cloud MCP in your IDE / agent:**
   - **MCP SSE URL:** `https://<cloud-host>/mcp/sse` (or Streamable HTTP: `https://<cloud-host>/mcp/http`)
   - **HTTP Headers:**
     - `Authorization: Bearer <BOTEX_ACCESS_TOKEN>` *(for headless agent clients use the **agent-scoped** token value — the server's `BOTEX_AGENT_TOKEN`; the operator token stays for the human PWA login. See `deploy/oracle-vps/README.md` §2.6)*
     - `X-Agent-Id: <agent-name>` *(optional session-level fallback, e.g. `antigravity`, `claude`, `cursor`, `devin`, `zcode`)*
     - `X-Host: <device-name>` *(optional, used for Cloud Memory Vault & BlackBox provenance)*
   - **Per-Call Provenance (Shared Bridges / Toolport):** When multiple local agents share one SSE bridge session, pass `origin="<agent>@<host>"` per tool call (`start_task`, `run_subagent`, `save_memory`, `patch_memory_section`, `botex_report_violation`). Reserved identity claims (`human`, `human-curated`, `operator`, `curator`) are rejected and fall back to the session headers.

4. **Issue a one-time Edge device token & enroll it locally (recommended):**
   Call `POST https://<cloud-host>/api/edge/tokens` (see Section 2) and store the returned `btxd_...` token with `botex edge enroll`:
   ```bash
   botex edge enroll --device-id <device-id> --workspace-id <workspace-id>
   ```
   Paste (or pipe) the token when prompted. Credentials live in the isolated cross-platform store `~/.botex/credentials/edge/` (override with `BOTEX_CREDENTIALS_DIR` for multi-instance setups or containers); raw tokens never touch the project `.env`. Pass the server per-run with `--server wss://<cloud-host>/api/edge/ws` or `BOTEX_EDGE_SERVER`.

5. **Start the Edge bridge in the project directory:**
   ```bash
   botex edge -w .
   ```
   *(Add `--allow-exec` / `--allow-destructive` only if Cloud tasks are permitted to run commands or delete/move files.)*

6. **Target the workstation from Cloud MCP tools (`start_task` / `run_subagent`):**
   Pass `workspace_dir="edge://<device-id>/<workspace-id>"`.

## Architecture Overview

- **Cloud Brain (`botex/server/server_cloud.py` + `botex/core/engine.py`)** runs on the VPS (`--workers 1`) behind Caddy TLS (`deploy/oracle-vps/Caddyfile.template`), terminating HTTPS/WSS on `:443` and forwarding to `127.0.0.1:8000`.
- **Edge Runner (`botex edge` in `server.py` + `botex/edge/runner.py`)** opens an outbound `wss://<host>/api/edge/ws` connection (`permessage-deflate`, 30s heartbeat), enforces `ROOT_JAIL` (`resolve_safe_path`), masks secrets before compression, and executes workspace tool calls with `base_sha256` optimistic concurrency control.
- **Per-Device Tokens (`botex/core/device_tokens.py`)** use prefix `btxd_<jti>.<secret>`; only the SHA-256 digest is persisted in `.botex/device_tokens.json` on the Cloud host.

## 1. One-Time VPS Setup (Caddy & Firewall)

CI/CD (`.github/workflows/deploy.yml`) updates `botex-cloud.service` and restarts the gateway on deploy, but does **not** overwrite `/etc/caddy/Caddyfile` or `iptables` on every deploy. Perform these once on the VPS:

1. Apply `deploy/oracle-vps/Caddyfile.template` to `/etc/caddy/Caddyfile` (adds `write 3600s` timeout, `25MB` request body limit, and `flush_interval -1` for `/api/edge/ws` and SSE streams):
   ```bash
   sudo cp /etc/caddy/Caddyfile /etc/caddy/Caddyfile.bak
   sudo cp /opt/botex/deploy/oracle-vps/Caddyfile.template /etc/caddy/Caddyfile
   sudo caddy validate --config /etc/caddy/Caddyfile
   sudo systemctl reload caddy
   ```
2. Close raw port `8000/tcp` from external interfaces and persist firewall rules (`netfilter-persistent save`), keeping `22`, `80`, and `443` open.

## 2. Issuing & Managing Device Tokens

The Cloud token-lifecycle endpoints — `POST /api/edge/tokens`, `GET /api/edge/tokens`, `DELETE /api/edge/tokens/{jti}`, and `POST /api/edge/tokens/upgrade` — require the Cloud **operator** bearer credential in `Authorization: Bearer <BOTEX_ACCESS_TOKEN>`. Otherwise authenticated agent bearer tokens receive `403`; scoped `btxd_...` device tokens are Edge bridge credentials, not operator lifecycle credentials. Tokens may also be issued locally through `DeviceTokenStore.issue_token(...)`:

```json
{
  "device_id": "<device_id>",
  "workspace_id": "<workspace_id>",
  "scopes": [
    "task_pull:<workspace_id>",
    "result_push:<workspace_id>",
    "delegate_local:<workspace_id>"
  ],
  "ttl_s": 2592000,
  "label": "Workstation"
}
```

- **Default scopes** (when `scopes` is omitted): `["task_pull:<ws>", "result_push:<ws>"]`.
- **Default TTL:** 30 days (`2592000` seconds).
- **One-time secret:** The raw `btxd_...` token is returned once at creation. Enroll it in the isolated local credential store via `botex edge enroll` (stored under `~/.botex/credentials/edge/`, `BOTEX_CREDENTIALS_DIR` override) — see Section 3. CI/service accounts can instead pass `--token-file` or set `BOTEX_EDGE_TOKEN` per-process.
- **Inspect / Revoke:**
  - `GET /api/edge/tokens` — list issued tokens (hashes are never returned).
  - `DELETE /api/edge/tokens/{jti}` — revoke by JTI and immediately disconnect matching active WSS sessions.
  - `GET /api/edge/devices` — list currently connected edge devices.

### 2.1 Operator-approved mediated enrollment

An authenticated agent can ask the operator to enroll a new Edge host without self-issuing a token:

1. `POST /api/edge/enroll-requests` with the agent bearer credential:
   ```json
   {
     "device_id": "<device_id>",
     "workspace_id": "<workspace_id>",
     "scopes": ["task_pull:<workspace_id>", "result_push:<workspace_id>"],
     "ttl_s": 2592000,
     "label": "CI runner",
     "reason": "Onboard the new build host"
   }
   ```
   Cloud returns `201` immediately with `enrollment_id`, `action_id`, and `status: "pending"`; the operator decision happens asynchronously in the existing PWA Approvals surface as high-risk `edge_enroll`.
2. The operator approves or rejects in the PWA. Approval is the security gate: this endpoint never bypasses the operator-only token lifecycle in Section 2.
3. The requesting agent polls `GET /api/edge/enroll-requests/{enrollment_id}` with the **same bearer credential**. After approval, the first in-window response includes the raw token exactly once; store it with `botex edge enroll` as in Section 3. Later polls omit it.

Security invariants:

- `/api/edge/tokens*` lifecycle endpoints remain operator-only (Plan 167); enrollment cannot list, revoke, or upgrade tokens.
- Requested scopes are validated before minting: only the supported scope kinds, no wildcard workspace, and every scope bound exactly to the requested `workspace_id`. When omitted, the default pair is `task_pull:<ws>` + `result_push:<ws>`.
- `ttl_s` is clamped to `[300, 2592000]` seconds (maximum 30 days). The approval decision times out after 12h by default (hard cap 72h); the one-time retrieval window is 15min by default (hard cap 1h).
- The raw token exists only in a volatile in-memory retrieval slot. It is never written to disk, logs, memory/vault entries, broadcasts, or approval `params`/`preview`.
- Retrieval is principal-bound by the SHA-256 digest of the exact bearer credential and constant-time comparison. A different agent credential receives `404`; an operator credential can read status for observability but never receives the token slot. In Zero Friction Local mode, bearerless local callers share a fixed sentinel identity, so local mode remains a single trusted-host boundary.
- Window expiry wipes the slot while status stays `approved` with `token_available: false`; recovery is a fresh enrollment request. Rejection or timeout mints nothing.
- Abuse controls return `409` for a duplicate pending `(device_id, workspace_id)` (with the existing `enrollment_id`) and `429` once a principal has five pending requests.

## 3. Running the Local Edge Runner

From the target workspace directory, after enrolling a token (Section 2) with:

```bash
botex edge enroll --device-id <device-id> --workspace-id <workspace-id>
```

The runner resolves credentials in order: `--token`, `--token-file`, explicit process `BOTEX_EDGE_TOKEN`, the isolated store (`~/.botex/credentials/edge/`, `BOTEX_CREDENTIALS_DIR` override), then any legacy `.env` `BOTEX_EDGE_TOKEN` fallback. Manage stored credentials with:

- `botex edge tokens list` — show stored credentials (`device_id`, `workspace_id`, `jti`, `updated_at`; raw tokens are never displayed).
- `botex edge tokens remove --device-id <id> --workspace-id <id>` — delete a stored credential.
- `botex edge tokens upgrade --device-id <id> --workspace-id <id>` — rotate a stored token through the Cloud upgrade endpoint (adds the `delegate_local:<workspace_id>` scope; see Section 7).

To expose several project directories from one machine, register them with `botex edge workspaces add|list|remove|discover` and run `botex edge --edge-daemon` in host daemon mode (Section 7).

CI/service overrides: `BOTEX_EDGE_TOKEN` (env or `.env`) or `--token-file` still work unchanged. Optionally set `BOTEX_EDGE_SERVER`, `BOTEX_EDGE_DEVICE_ID`, `BOTEX_EDGE_WORKSPACE_ID` in your environment:

```sh
./bin/botex-edge.sh
```

Or in PowerShell:

```powershell
.\bin\botex-edge.ps1
```

`botex edge` automatically loads `.env` from `BOTEX_ENV_FILE`, `./.env`, or the repo `.env` (without overriding variables already set in the environment). You can also pass explicit flags:

```powershell
python server.py edge `
  --server wss://<cloud-domain>/api/edge/ws `
  -w . `
  --workspace-id <workspace_id> `
  --device-id <device_id>
```

Optional local capability flags:
- `--allow-exec` — permit `run_command` (still subject to local `exec` policy).
- `--allow-destructive` — permit `delete_file` and `move_file`.

Note: Only **one** `botex edge` process should be active per `(device_id, workspace_id)` pair; a second connection supersedes the previous one (`1000 Superseded`).

To dispatch an MCP task from BoteX Cloud onto the connected workstation, pass `workspace_dir="edge://<device_id>/<workspace_id>"` (or `"<workspace_id>"`) to `start_task` / `run_subagent`.

> Remote `verify_command` on `edge://` workspaces is opt-in per host via `--allow-edge-verify` + `--verify-allowlist` (or `caps_overrides` in `host_workspaces.json`); without opt-in, preflight fails closed with `edge_verify_unsupported`. See [`EDGE_VERIFY_SPEC.md`](EDGE_VERIFY_SPEC.md) for the security model, wire contract, and rollback/freeze guarantees.

## 4. Optional: PWA Skill Delegation (`delegate_local`)

`botex/edge/delegation.py` enables invoking pre-approved local skills from the PWA (`POST /api/edge/delegate`). It is **disabled by default (`enabled: false`)** and fail-closed:

- Requires the `delegate_local:<workspace_id>` scope on the device token.
- Requires explicit opt-in in `<workspace>/.botex/edge_caps.json` (or `~/.botex/edge_caps.json`) under `"delegation": {"enabled": true, "allowed_skills": {...}}` with each skill pinned by its 64-hex `sha256`.
- Shell/execution parameter keys (`command`, `cmd`, `shell`, `script`, `code`, `eval`, `exec`, `argv`, `args`, `powershell`, `pwsh`, `bash`) are rejected recursively, and mutating skills require `ApprovalManager` confirmation.

## 5. Harness Inventory Discovery & Typed Control Lane (Plan 042)

### Harness Inventory (`hello` & `heartbeat`)

`EdgeRunner` reports non-blocking local harness discovery results on `hello` and periodic `heartbeat` frames:

```json
{
  "type": "heartbeat",
  "device_id": "workstation-1",
  "workspace_id": "harness",
  "last_seen": "2026-11-23T14:40:00+00:00",
  "harnesses": [
    {
      "harness_id": "devin",
      "transport": "acp",
      "status": "online",
      "last_seen": "2026-11-23T14:40:00+00:00",
      "capabilities": {"available": true}
    }
  ]
}
```

- Discovery probes only allowlisted CLI binaries on `PATH` and configured local ACP endpoints with strict timeouts; no `.env` files or raw filesystem paths are emitted.
- BoteX Cloud upserts each record into `host_harness_inventory` and evaluates TTL freshness on read (`stale_after_s`, default `120s`): records older than the TTL are surfaced with `status: "stale"` without losing the row.

### Typed WSS & Loopback Control Lane

Downward control frames on `/api/edge/ws` and `--edge-daemon` loopback `POST /control` are strictly allowlisted:
- Loopback control allowlist: `lease_heartbeat`, `fence_ack`, `ping`, `harness_pause`, `harness_resume`, `harness_cancel_task`.
- Downward typed harness frames (`harness_pause`, `harness_resume`, `harness_cancel_task`) MUST carry `order_id` and `fencing_token` (verified via constant-time comparison against the locally registered active order; optional `fencing_epoch` must not be stale).
- `EdgeRunner` executes the corresponding OS process-tree helper (`pause_process_tree`, `resume_process_tree`, `cancel_process_tree`) and responds on the Control Lane with explicit `control_ack` or `control_nack` (`reason`, `ok`, `request_id`, `order_id`). Arbitrary or untyped commands are always rejected.

## 6. Work-Order Fencing & Lifecycle Control

The Cloud REST API and the local supervisor pulse control the work-order lifecycle (no `swarm fence` CLI subcommand exists).

- `botex night-pulse [--once]` — local supervisor cycle: syncs bot briefs and host leases, fences stale local epoch worktrees for `FENCED` orders, and runs the verify gate.
- `POST /api/swarm/orders/{order_id}/fence` — atomically increments the work-order epoch after a `local_epoch`/`expected_epoch` CAS check against the remote epoch; optional `status` (`FENCED`, `HANDOFF`, `STUCK`, `BLOCKED`), `bot_slug`, `host_id`, `scope_path`, `reason`. Conflicting epochs return `409` (`stale_epoch`).
- `POST /api/swarm/orders/{order_id}/pause` | `.../resume` | `.../cancel` — CAS-guarded FSM transitions (`PAUSED` / `RUNNING` / `CANCELLED`) that also dispatch the matching typed control frame (`harness_pause`, `harness_resume`, `harness_cancel_task`) to the assigned Edge host when `host_id` + `fencing_token` resolve.
- `POST /api/bots/{slug}/pause` | `.../resume` — freeze/release a Tethered Bot (`paused` / `active`).

### Order lifecycle truth rules

`work_orders.status = RUNNING` is written only after a confirmed Edge `control_ack` in the same request. Resume is therefore dispatch-first: Cloud sends `harness_resume` with the stored pre-transition fencing epoch, and only an ok `control_ack` permits the FSM transition. `host_offline` and explicit `control_nack` responses leave the order in its prior status and surface an error; an `ack_timeout` is returned as `{"dispatch": "unconfirmed"}` without marking the order `RUNNING`, so the operator can retry safely. Pause and cancel remain status-first intent-recording operations even if the control frame cannot be delivered.

`POST /api/swarm/orders` accepts only `QUEUED` as the initial status (or the omitted default). Edge `register_work_order` rows always start at `QUEUED` and carry `origin: "edge_loopback"`; optional `verify`, `scope`, `bot_slug`, and `base_ref` metadata is validated before persistence.

Stale loopback registrations are reconciled by operator invocation only — no cron or automatic sweep:

```json
POST /api/swarm/orders/reconcile
{
  "older_than_minutes": 60,
  "dry_run": true
}
```

The first call should remain a dry run. The response `candidates` lists old `QUEUED` / `origin="edge_loopback"` orders while `cancelled` stays empty. Re-post with `"dry_run": false` to apply the legal `QUEUED → CANCELLED` transition (`reason="stale_queued_reconcile"`); `"include_all": true` widens the scan to all stale `QUEUED` orders regardless of origin. Non-`QUEUED` orders, including lease-frozen `PAUSED` rows, are never touched.

Successful bot and order mutations broadcast `bot_status` and `work_order_update` events to connected `/api/chat/ws` clients, `hello` and `heartbeat` inventory updates emit `host_harness_update`, and new channel posts emit `channel_message`. Every payload passes secret masking before fan-out.

## 7. Host Daemon Multi-Workspace Mode (Plan 051)

`botex edge --edge-daemon` can serve **multiple workspaces from one host process**. When the host workspace registry holds `enrolled` entries, the CLI starts the multi-workspace `EdgeHostDaemon` instead of the legacy single-workspace runner; with no enrolled entries the legacy `attach_or_spawn_edge_daemon` + single `EdgeRunner` flow runs unchanged (100% backwards compatible).

### Host workspace registry (`host_workspaces.json`)

- Default location `~/.botex/host_workspaces.json`; override with `BOTEX_WORKSPACES_FILE`. The file is written atomically with tightened ACLs on Windows.
- Entries carry an **opaque** `workspace_id` (`ws_` + 12 hex chars) and the registry mints an opaque `host_` + 8 hex `device_id` on first save. Human-readable `label`, `state` (`enrolled` / `candidate` / `disabled`), `source` (`manual` / `discover`), `local_admin`, and per-workspace `caps_overrides` stay host-local.
- **Local `root` paths never leave the host**: the Cloud-facing manifest (`to_wire_manifest`) emits only `{workspace_id, label, state}`.
- **Capacity:** at most **8 enrolled** workspaces per host daemon.
- Adding a workspace validates the realpath (symlink rejection + containment) before registration; `discover` registers only `state=candidate` entries and never auto-enrolls.

### Managing workspaces

```bash
botex edge workspaces add <path> [--label <lbl>] [--workspace-id ws_<hex>] [--candidate] [--local-admin]
botex edge workspaces list [--include-disabled]   # WORKSPACE_ID / LABEL / STATE / SOURCE table
botex edge workspaces remove --workspace-id <ws_id>
botex edge workspaces discover [roots...]          # scan 1-2 levels deep for project markers
```

`add` prints only the opaque `workspace_id`, `label`, and `state`. `discover` accepts one or more roots (default: current directory) and registers marker-bearing project directories (`.git`, `pyproject.toml`, `package.json`, ...) as candidates.

### Token upgrade for daemon workspaces (`delegate_local:<ws>`)

```bash
botex edge tokens upgrade --device-id <id> --workspace-id <ws_id> [--cloud-url https://<host>] [--label <lbl>]
```

- Derives the Cloud HTTPS base URL from `--cloud-url` or `BOTEX_EDGE_SERVER` (`wss://host/api/edge/ws` → `https://host`; `ws://` → `http://`; port preserved, path and userinfo dropped).
- Authenticates with the Cloud **operator** bearer credential from the **`BOTEX_ACCESS_TOKEN` environment variable** (environment only — the command never reads `.env`). Agent bearer credentials cannot use this lifecycle endpoint.
- Sends `POST /api/edge/tokens/upgrade` with `{"device_id", "workspace_id", "replace_jti", "label"}`; `replace_jti` is the JTI extracted from the locally stored token so Cloud can revoke the previous JTI atomically. The upgrade does not bypass scoped device authorization: it mints the existing scoped `btxd_...` device-token type with the `delegate_local:<workspace_id>` scope required by Section 4 skill delegation and revokes the prior JTI.
- Stores the returned token in the isolated credential store and prints only the `old jti -> new jti` summary — raw token material is never displayed or logged.

### Harness `limits` telemetry

`hello` and `heartbeat` frames may carry a `limits` array describing per-harness quota telemetry, normalized by `normalize_limits_payload` (`botex/edge/adapters.py`). Each entry uses the schema:

```json
{
  "unit": "requests",
  "used": 12,
  "remaining": 88,
  "limit": 100,
  "reset_at": "2026-11-24T13:00:00+00:00",
  "window_s": 3600,
  "source": "cli",
  "confidence": 0.9,
  "collected_at": "2026-11-24T12:05:00+00:00"
}
```

Unknown or partially collected limits degrade to `confidence: 0.0` `unknown` entries instead of being dropped, so Cloud dashboards can distinguish "measured" from "not measured".

### Downward work-order frames & hardened loopback IPC

The host daemon extends the typed Control Lane (Section 5) with:

- `dispatch_work_order` (Cloud → host): delivers a supervisor `WorkOrder` to the daemon; like all typed frames it is allowlist-enforced and work-order payloads carry `order_id` + `fencing_token`, verified against the locally registered active order before any local execution (verify gate applies).
- `work_order_event` (host → Cloud): lifecycle status events for dispatched orders, surfaced to `/api/chat/ws` clients as `work_order_update` broadcasts after secret masking.

The daemon's loopback IPC listens on `127.0.0.1` only (never external interfaces), requires a bearer token on every control call (`probe_edge_daemon_loopback` rejects anonymous or wrong-token callers), and keeps the existing strict frame allowlist — arbitrary commands are always rejected.

### Register-only `hold` mode & offline store-and-forward spool (`botex ears`)

Local thin clients such as `botex ears` (Windows 11 voice assistant) never store Cloud credentials and submit mutating intents via `POST /orders` on the daemon loopback with `"hold": true` (or `"dispatch": "queue"`):

- **Cloud online (`200 OK`, `status: "QUEUED"`, `held: true`):** the daemon runs idempotency, workspace realpath validation, and unconditional `paid_ceiling_violations`, registers the order in Cloud as `QUEUED`, and skips local execution (`handle_control_frame` is never called). Mutating modes (`edit`) are permitted on this path strictly because nothing executes locally; Cloud `/dispatch` remains the human-in-loop gate.
- **Cloud WSS offline (`202 Accepted`, `status: "buffered_offline"`, `held: true`):** when Cloud registration is temporarily unreachable (`registration_unavailable`), the daemon persists the secret-masked payload to a bounded atomic JSONL spool (`~/.ai/.swarm/pending_loopback_orders.jsonl`, max 200 entries, 24h TTL) and automatically replays registration to Cloud `QUEUED` on the next `hello_ack` reconnect (re-checking `paid_ceiling_violations` before replay and dropping entries on Cloud `ok` or permanent rejection).


## Tethered Bot Work Routing & Persona Injection (`Plan 068`)

WorkOrders can be routed to specialized bots registered in `bots_registry` (`SWARM_SCHEMA_VERSION = 9`) without adding any new credentials or edge-side state (**Cloud Soul First**):

- **Specializations (`bots_registry.specializations_json`):** validated JSON per bot (`skills`, `domains`, `harness_prefs`, `can_modes`, `auto_dispatch_modes`, `notes` masked via `mask_secrets`).
- **Deterministic triage (`POST /api/swarm/orders/{order_id}/triage` or `auto_triage: true` on `POST /api/swarm/orders`):** `botex/core/bot_router.py` scores active bots deterministically (skills/domains overlap, `role_desc` bonus, `harness_prefs` match, `can_modes` hard filter, and `+0.15` lease bonus when `host_leases` binds the bot to `(host_id, scope)`). No LLM call is ever executed on the create or dispatch path.
- **Auto-harness selection:** when `target_harness` is omitted or `"auto"`, `bot_router` selects the first healthy harness in `bot.harness_prefs ∩ host_harness_inventory(host_id)` with fallback to `"botex"`. Explicit caller-supplied `target_harness` is never overridden.
- **Human-in-loop invariant for mutating modes:** `edit`/`destructive`/`full`/`yolo`/`fs_write` orders **never** auto-dispatch; they remain `QUEUED` (`decision: "assign_hold"`) with `bot_slug` pre-assigned for explicit authenticated `POST /api/swarm/orders/{id}/dispatch`. Auto-dispatch is strictly limited to `readonly`/`plan` when permitted by `bot.auto_dispatch_modes` and lease policy (`bot_router.allow_unleased_auto`, default `false`).
- **Edge persona injection (`botex/edge/adapters.py`):** when an order carries `bot_slug`, `translate_work_order` reads the already-synced local brief `~/.ai/.swarm/bot_briefs/<slug>.md`, applies `has_injection_pattern` + `mask_secrets`, enforces `min(brief_budget_tokens * 4, 2048)` chars, and prepends `[Bot persona — <slug>] ... [/Bot persona]` before the goal line (`spec["persona"]` records observability metadata without echoing content). Missing/corrupt/flagged briefs degrade cleanly without failing the order; orders without `bot_slug` produce byte-identical prompts.

### Auto-redispatch on host reconnect (opt-in, Plan 067)

WorkOrders may set `auto_dispatch_on_reconnect: true` in the payload (default `false` — existing behavior is unchanged). When the host's Edge session re-registers, eligible `QUEUED` orders younger than the TTL (`swarm.redispatch_ttl_hours`, default 24h) are re-dispatched, at most `swarm.redispatch_max_per_reconnect` (default 3) per reconnect. Redispatch is serialized per host, stops on the first NACK/`host_offline`, and reuses the manual dispatch path — same fencing, lease and token-revocation checks.
