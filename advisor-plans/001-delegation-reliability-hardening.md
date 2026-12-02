# Plan 001: Make delegated tasks survive provider failures, restarts, and workspace mismatches

> **Executor instructions**: This is a CONSOLIDATED pre-council plan with 6
> workstreams (WS1–WS6). The agent council may split it into per-workstream
> executor plans; if executing directly, treat each WS as an independent unit
> with its own verification gates. Run the drift check first. If any STOP
> condition hits, stop and report — do not improvise.
>
> **Drift check (run first)**: `git diff --stat 5a6c1be..HEAD -- botex/core/engine.py botex/providers/ botex/server/server_cloud.py botex/server/config.py`
> If these files changed since 2026-12-02, re-verify every "Current state"
> excerpt against live code before proceeding.

## Status

- **Priority**: P0 (WS1, WS3) / P1 (WS2, WS4) / P2 (WS5, WS6)
- **Effort**: M per workstream (WS5 is L)
- **Risk**: MED — touches routing, which is on the hot path of every delegation
- **Depends on**: none
- **Category**: bug / reliability
- **Planned at**: commit `5a6c1be`, 2026-12-02

## Why this matters

A 20-day offline triage of the production VPS (577 ledgered attempts,
48 820 journal lines, 40 persisted tasks) shows delegation reliability is
throttled by six structural defects — not by model quality. Evidence base
(numbers verified against `.agent_analytics.jsonl` and journald, details in
the triage report referenced in `advisor-plans/README.md`):

| failure class | attempts | note |
|---|---|---|
| turns_exhausted | 54 | free-tier models don't close large review briefs |
| rate_limit 429 | 41 | TPM/ITPM/daily free-tier quotas |
| capability_missing (UNSUPPORTED) | 40 | mostly wrong-workspace delegations |
| no_progress loop | 37 | some with UNVERIFIED rollback |
| content-filter 403 on openrouter `:free` nemotrons | ~22 | repeatable killer of review recipes |
| groq 413 request-too-large | 14 | prompt 8.2–8.5k tok vs 7–8k TPM limit |
| provider 503/404/400/408 | ~26 | demand spikes, catalog drift |

Attempt-level DONE is 44.5% (257/577). Task-level outcomes are better because
implicit routing failovers across providers — but at 10–20 min wall time per
task, and **only when the model is not pinned**: of 10 persisted tasks with an
explicitly pinned model, all 10 ran exactly one attempt (zero failover) and
5/10 ended `ok=false`. Additionally the service restarted **85 times in 20
days** (up to 14×/day), each restart killing synchronous MCP/SSE delegations
invisibly — they leave no ledger rows at all.

## Current state (verified excerpts)

- `botex/core/engine.py` — execution loop and failover. Line 1270:
  `"""Run one task, using configured model failover only before any write."""`
  and lines 1274–1284 show model resolution precedence: explicit `model` /
  `profile` wins; task-size routing fills only a fully empty resolution.
  When a caller pins a model, the candidate chain collapses to a single
  entry — hence no failover. Line 1496: attempt-scoped resources are
  "released on every failover (attempt tier)".
- `botex/providers/denylist.py` — `DenylistFilter` (line 184), `DenialRecord`
  (line 54), pattern matching `matches_pattern` (line 79), `is_denied` (407).
  It is a static config/pattern denylist — there is no TTL-based automatic
  denial keyed on observed runtime failures like content-filter 403.
- `botex/server/server_cloud.py` — `_send_with_no_buffer` defined twice
  (lines 1595 and 2025); both intercept `http.response.start`
  (lines 1596, 2031) to strip buffering headers for SSE. During uvicorn
  shutdown with open SSE streams, a second `http.response.start` is emitted,
  producing 53× `RuntimeError: Expected ASGI message 'http.response.body',
  but got 'http.response.start'` over the window — all correlated with
  service shutdown, evidence that streams are not drained before stop.
- `botex/server/config.py` — layered config with workspace containment; when
  a delegated workspace path doesn't exist on the cloud host (e.g. a Windows
  path like `G:\...` delegated to the VPS), the task runs in the cloud
  fallback workspace instead of failing fast. Models then correctly report
  UNSUPPORTED — after burning multiple failover attempts (worst observed: 8).
- `botex/providers/rate_limiter.py` + plan-049 rate-limit telemetry exist —
  but there is no pre-flight check comparing estimated prompt tokens against
  a model's known TPM/ITPM ceiling before spending an attempt.
- Repo conventions (AGENTS.md): pytest with `BOTEX_DISABLE_DOTENV=1
  PYTHONPATH=. python -m pytest tests/…`; ruff `check` + `format --check` on
  repo root; security fixes < 50 lines; single change path
  `local → PR → main → deploy`, never patch the VPS directly; no per-line
  comments, comments only for non-obvious why.

## Commands you will need

| Purpose | Command | Expected |
|---|---|---|
| Tests (targeted) | `BOTEX_DISABLE_DOTENV=1 PYTHONPATH=. python -m pytest tests/<file> -x -q` | all pass |
| Full suite | same with `tests/` | all pass |
| Lint | `ruff check .` | exit 0 |
| Format | `ruff format --check .` | exit 0 |
| Repo map | `python scripts/gen_repo_map.py --check` | exit 0 |

## Scope

**In scope**: `botex/core/engine.py`, `botex/providers/denylist.py`,
`botex/providers/rate_limiter.py`, `botex/providers/providers.py`,
`botex/server/server_cloud.py`, `botex/server/config.py`,
`botex/server/task_store.py`, plus `tests/` additions.

**Out of scope**: provider pricing/quota accounts themselves; the Vue
frontend; `.botex/` runtime state; memory-vault content repairs; any change
to the MCP tool schema contract in `server.py` (FastMCP `= []` defaults are
load-bearing, see AGENTS.md); the pending SigmaViewport UI workstream.

## Workstreams

### WS1 (P0): Failover for pinned models on provider-class failures

**Problem**: pinning `provider+model` collapses the candidate chain to one
entry. When that model dies of a *provider-class* failure — `provider_policy_denied`
(content filter), `provider_unavailable`, `provider_rate_limited` — the task
dies with it. Observed: 5/10 pinned tasks dead in window, 2 of them killed by
content-filter 403 on `:free` nemotrons.

**Design constraint**: pinning must remain meaningful — the user asked for a
specific model. Only fail over when the failure is *model-independent*
(provider policy/availability), never on quality failures (turns, stagnation),
and never silently substitute for cost-bearing models without an explicit
config flag.

**Sketch**:
1. In `botex/core/engine.py` where the candidate chain is built from an
   explicit `model`/`profile` (lines 1274–1284 region), append fallback
   candidates behind a new config gate `engine.pinned_failover`
   (default: `"provider_errors"`; values: `"off" | "provider_errors" | "all"`).
2. In the failover decision logic, treat `provider_policy_denied` and
   `provider_unavailable` as failover-eligible even for pinned chains;
   keep `turns_exhausted`/`no_progress`/quality failures terminal.
3. Ledger attribution: pinned-failover attempts must record
   `pinned_fallback: true` so analytics can measure the rescue rate.

**Verify**: new unit test — pinned chain + injected 403 policy denial on
first candidate → second candidate attempted; injected `turns_exhausted` →
no failover. `pytest tests/test_engine*.py -k failover` passes.

### WS2 (P1): Pre-flight token budget + quota-aware candidate skip

**Problem**: groq candidates die on 413 because the prompt (8.2–8.5k tok)
exceeds the model TPM/ITPM ceiling (7–8k) — all three groq candidates burn
in sequence. Gemini free-tier daily quota (20 req/day) returns "retry in
18h5m" — retrying it minutes later in the same chain is pure waste.

**Sketch**:
1. Extend `rate_limiter.py` with the plan-049 telemetry: persist observed
   per-(provider, model) ceilings (TPM/ITPM from 413/429 error text — it is
   already in provider messages: "Limit 8000, Requested 8493") and daily-quota
   exhaustion with reset timestamp parsed from "Please retry in XhYm".
2. Before attempting a candidate, estimate prompt tokens (existing token
   counting or a len/4 heuristic) and skip candidates whose known ceiling is
   already exceeded — log the skip as a distinct ledger event, not an attempt.
3. Skip quota-exhausted models until their parsed reset time.

**Verify**: unit tests with recorded error strings from the triage report
(groq 413, gemini 429-with-retry-in) → candidates skipped without an HTTP
call; ledger row marks `skipped: budget` / `skipped: quota-reset`.

### WS3 (P0): TTL denylist entries for content-filter 403 per (model, recipe-class)

**Problem**: openrouter `:free` nemotrons reproducibly die with
`403 content filter redaction would produce invalid tool call arguments` on
review/audit recipes (long code context + tool calls). Every failover chain
re-tests the same 3 nemotrons in sequence — pure waste, ~22 attempts in window.

**Sketch**:
1. Extend `DenylistFilter`/`DenialRecord` with runtime entries:
   `(provider, model_pattern, failure_class, ttl)` written on first observed
   `provider_policy_denied` for that model; TTL ~24h; persisted alongside
   existing denylist state.
2. Key the denial by recipe capability class (review/audit briefs) if
   attributable — a model may be fine for short tasks. Minimal viable version:
   deny the model for tasks whose prompt estimate exceeds a threshold, since
   the filter triggers on long tool-arg redaction.
3. Surface active runtime denials in `check_health` output.

**Verify**: test — injected 403 on candidate A → candidates matching the same
(model, class) are skipped for TTL; after TTL expiry they are eligible again.

### WS4 (P1): Unverified rollback = hard fail + operator alert

**Problem**: 37 no-progress rollbacks in window; several logged
"Rollback could NOT be verified — the workspace may still contain partial
changes" and execution continued/ended without escalation. Silent partial
mutation of a user workspace is the worst failure mode BoteX has.

**Sketch**:
1. In the rollback verification path (engine rollback / snapshot-hash
   compare), when verification fails: mark the task `INCOMPLETE` with
   `failure_kind: rollback_unverified`, freeze further mutation attempts in
   that workspace for the task, and emit an operator-visible alert
   (existing notification channel — Telegram is already wired per
   `docs/TELEGRAM_NOTIFICATIONS.md`).
2. Include the list of suspected partial files in `result_data` so the
   operator can inspect.

**Verify**: test with a rollback path forced unverifiable → terminal status,
no further write attempts, alert payload recorded.

### WS5 (P2): Restart resilience + graceful drain

**Problem**: 85 restarts/20d. Every restart kills synchronous MCP/SSE
delegations invisibly (no ledger rows — they never reach the engine) and
emits the ASGI double-`response.start` RuntimeError ×53.

**Sketch** (split into 5a/5b if too big for one PR):
1. **5a — drain**: on SIGTERM, stop accepting new task submissions (return a
   explicit `server_draining` error so callers can retry), keep serving
   in-flight streams up to the systemd `TimeoutStopSec`, then close. Fix
   `_send_with_no_buffer` (server_cloud.py:1595, :2025) so a stream closed
   mid-shutdown cannot emit a second `http.response.start` — guard with a
   `started` flag per request, matching how the second definition already
   branches `is_sse`.
2. **5b — visibility**: persist enough of in-flight synchronous runs in
   `task_store` to write a `server_restarted` ledger row per interrupted run
   on next boot (the mechanism already exists for persistent tasks — extend
   to MCP-borne synchronous runs). This converts invisible kills into
   measurable rows.
3. Deployment hygiene (separate, ops-level): batch deploy restarts;
   consider `systemd` watchdog-free restart scheduling in low-traffic windows.

**Verify**: integration test or manual staging evidence: start a streaming
task, SIGTERM the server → client receives explicit drain error OR stream
completes; journal shows zero RuntimeError; after boot, interrupted runs
appear in ledger with `server_restarted`.

### WS6 (P2): Fail-fast on unmappable workspace paths + deployment confirmation sweep

**Problem**: delegations targeting Windows-only paths (`G:\...`, GOG Galaxy
trees) ran in the cloud fallback workspace `/opt/botex`; models correctly
reported UNSUPPORTED after burning up to 8 failover attempts.

**Sketch**:
1. In `botex/server/config.py` workspace containment resolution: when the
   requested workspace path is syntactically a foreign-OS absolute path
   (drive-letter on Linux host, or vice versa) OR does not exist and no Edge
   Bridge mapping covers it, reject the task at submission with
   `workspace_unmappable` — before any provider attempt.
2. Sweep item (no code): confirm the VPS deployment includes `dfb3f45`,
   `9374eac`, `779320d`, `97516f3`, `f9ad616` — compare `git log` of the
   deployed checkout once, during the next regular deploy window.

**Verify**: test submitting `G:\foo` workspace to a Linux-host server →
immediate structured error, zero provider calls in ledger.

## Test plan

- New tests per workstream in the existing files: model after
  `tests/test_engine*.py` (failover), `tests/test_prompt_cache.py` style for
  provider-side unit tests, server tests for drain behavior.
- Each test must use injected/recorded provider errors (the exact error
  strings are inlined in the triage report — copy from there, mask nothing,
  they contain no secrets).
- Verification: `BOTEX_DISABLE_DOTENV=1 PYTHONPATH=. python -m pytest tests/ -x -q`
  all pass; `ruff check .` and `ruff format --check .` exit 0;
  `python scripts/gen_repo_map.py --check` exit 0.

## Done criteria

- [ ] WS1: pinned-chain failover test passes; `pinned_fallback` attribution visible in ledger rows
- [ ] WS2: no attempt is spent on a candidate whose known TPM ceiling is exceeded or whose quota reset is in the future (unit-test evidence)
- [ ] WS3: content-filter 403 auto-denies the model for TTL; repeated chains skip all 3 nemotrons after first denial
- [ ] WS4: unverified rollback is terminal + alert, never silent continuation
- [ ] WS5: zero `http.response.start` RuntimeErrors across a restart with open streams; interrupted sync runs ledgered as `server_restarted`
- [ ] WS6: foreign/unmappable workspace rejected pre-flight
- [ ] No files outside in-scope list modified (`git status`)
- [ ] `advisor-plans/README.md` status row updated
- [ ] All changes landed via PR → main → deploy (AGENTS.md hard rule)

## STOP conditions

- The failover construction code no longer matches the line 1270–1284 excerpt (drift).
- Implementing WS3 requires changing the MCP tool schema or `server.py` FastMCP signatures — that is out of scope; report instead.
- WS5 drain design conflicts with the StreamableHTTP session manager lifecycle (mcp SDK) in a way that requires vendoring/patching the SDK — report, don't patch dependencies.
- Rate-limit telemetry from plan 049 turns out not to be persisted anywhere readable — report; do not build a parallel telemetry store.
- Any step fails verification twice after a reasonable fix attempt.

## Maintenance notes

- Routing touches everything: any future change to candidate resolution
  (`resolve_mode_name`, dynamic candidate tails from plan 059, shadow routing)
  interacts with WS1–WS3 — re-run failover tests when merging those areas.
- Reviewers should scrutinize: (a) that pinned failover can never silently
  substitute a PAID model for a pinned free one; (b) that denylist TTL entries
  cannot be written by anything except observed provider responses
  (provenance hardening parallels the memory-vault origin rules);
  (c) drain logic must not extend systemd stop time beyond the service's
  configured timeout or deploys will stall.
- Explicitly deferred: raising free-tier dependency (paid tiers), model
  quality improvements for turns_exhausted (54) — that is a routing-policy
  question for the council, not a bug fix; the no_choices class (closed,
  see README).


---

## Council amendments (2026-12-02 — Devin + ZCode GLM-5.3-Flash adversarial review, run zcode-20261202-102759-63b113)

The council's adversarial reviewer attacked this plan. Verdicts and REQUIRED
changes, binding for any executor (they override the WS sketches above where
they conflict; BoteX feasibility check still pending at time of writing):

### Revised execution order — split into 4 executor plans, not one

1. **WS6 + deployment-confirmation sweep** (one PR, tiny) — PROMOTED to
   P0-front. Rationale: fake UNSUPPORTED results are fake *results*, not fake
   failures — they poison downstream agent decisions, worse than a crash.
   Executor trap: edge-mapped workspaces whose edge runner is merely offline
   must yield a distinct `edge_offline` error, NOT `workspace_unmappable`
   (fail-stop spirit of AGENTS.md §7.3). Test must cover `edge://` paths too.
2. **WS4** (one PR, small, no routing touch) — PROMOTED to P0-front on
   severity, not frequency. Amendment: freeze should apply per-workspace
   ACROSS tasks until operator clears, not only within the failed task — a
   partial mutation taints every subsequent task in that workspace. Executor
   trap: use the EXISTING wired Telegram notification path — do not invent a
   new webhook/channel; the implementer must name the exact existing function
   in the PR description.
3. **WS1** — only after this amendment: the pinned fallback chain source is
   now SPECIFIED. Fallback candidates for a pinned chain = sibling models of
   the SAME provider only, filtered to equal-or-lower cost class (`:free`
   pinned → `:free` fallbacks only; NEVER the implicit-routing tail, NEVER a
   paid substitution). If no eligible sibling exists → terminal failure, no
   failover. Note the interaction: once WS2/WS3-min land, the content-filter
   scenario largely disappears — size WS1 by `provider_unavailable` evidence,
   not by the 403 deaths.
4. **WS2 absorbing WS3-min** — WS3 as originally scoped is REJECTED as
   overkill (new runtime-TTL denial-record subsystem for the smallest
   failure class; provenance obligations outweigh the win). Instead:
   content-filter 403 becomes a skip-reason in WS2's pre-flight keyed on
   `(provider, model_pattern, prompt_estimate > threshold)` + STATIC
   `DenylistFilter` pattern entries for the repeat offenders
   (`nvidia/nemotron-*:free` on openrouter) — runtime TTL only if static
   proves insufficient. WS2 executor traps: (a) token estimate MUST include
   tool schemas + recipe boilerplate — they are the bulk of the 8k prompts;
   verify against a realistic recipe-sized prompt, not a synthetic string;
   (b) unparseable quota-reset text → skip until next daily boundary, never
   "attempt anyway"; (c) never derive a ceiling ABOVE the real one —
   parse-failure → conservative default; (d) if ALL candidates are skipped,
   terminal status must be explicit `all_candidates_skipped`, never a silent
   zero-attempt success.
5. **WS5a reduced + ops hygiene first** — the premise was attacked: 85
   restarts/20d is primarily a deployment/ops problem, not a resilience
   problem. Order within: (i) investigate restart ROOT CAUSE first
   (journalctl — OOM? crash-loop? deploy cadence?) and batch deploy restarts;
   (ii) WS5a guaranteed deliverable is ONLY the `started`-flag ASGI fix +
   consolidation of the duplicated `_send_with_no_buffer` (server_cloud.py
   1595 vs 2025 — latent divergence bug on its own), <50 lines;
   drain-before-stop is stretch. Explicit: `TimeoutStopSec` is UNTOUCHABLE;
   do not vendor/patch the mcp SDK. (iii) re-measure restart count after 2
   weeks of hygiene before considering WS5b.
6. **DEFERRED**: WS5b (contingent on post-hygiene restart counts), WS3
   runtime TTL, turns_exhausted policy (54 — the largest live class — needs
   its own council decision: candidates are budget-aware brief truncation
   or mid-task checkpoint/replan for review recipes; NOT a rider on this
   plan).

### Cross-cutting additions required in all executor plans

- **Failure-injection fixture module**: single shared test fixture with the
  recorded provider error strings (groq 413 "Limit 8000, Requested 8493",
  gemini 429 "retry in 18h5m…", openrouter 403 content-filter) — WS1–WS3
  tests must reuse it, not hand-roll regexes.
- **Ledger schema versioning**: `pinned_fallback`, `skipped: budget`,
  `skipped: quota-reset`, `all_candidates_skipped` are new row kinds —
  executor must check `SWARM_SCHEMA_VERSION=5` migration implications
  (`botex/core/swarm_store.py`) before writing them.
- Council recommendation on packaging: split into 4 PRs exactly as ordered
  above — WS1 touches the engine hot path and must not share a reviewer's
  blast radius with WS6/WS4.


---

## External audit amendments (2026-12-02 — independent architectural audit, GO verdict with 6 binding clarifications)

An external audit reviewed this plan post-council. Verdict: **GO with 6
clarifications that MUST land in the executor prompts before dispatch.**
These override/extend the council amendments where they conflict.

### Binding rules per PR

**PR 1 — WS6 (workspace fail-fast):**
- `workspace is None` / `""` is VALID (default cloud workspace) — fail fast
  with `workspace_unmappable` ONLY for explicitly provided non-empty
  unmappable paths.
- Windows path detection must cover all three variants: `X:\` backslash,
  `X:/` forward-slash, and UNC `\\host\share` — not just `^[A-Za-z]:\\`.
- Offline-but-mapped `edge://` → distinct `edge_offline`, never
  `workspace_unmappable` (council rule, restated).

**PR 2 — WS4 (rollback hard-fail + freeze):**
- Workspace freeze state MUST be durable across restarts (table/flag in
  `swarm_store.db` or marker file in `.botex/`) — memory-only freeze is
  voided by the next restart (85/20d!) and silently re-admits agents to a
  corrupted workspace.
- An explicit operator UNFREEZE path must exist without touching `server.py`
  MCP schemas (admin endpoint in `server_cloud.py` or CLI) — and the exact
  unfreeze instruction must be embedded in the Telegram alert payload itself.
- Distinguish primary workspace vs isolated `git worktree` (plan 064 /
  PR #117 isolation): freeze the worktree (and forbid its reuse/deletion),
  don't needlessly freeze the healthy parent repo.

**PR 3 — WS2 + WS3-min (pre-flight budget):**
- `len/4` UNDER-estimates for dense code, JSON tool schemas and Polish text
  (real ratio ~2.6–3.3 chars/token). Use `len(serialized_request) / 3.0` or
  `ceil(len/4 * 1.25)` on the FULL serialized request (system prompt + tool
  schemas + messages + task).
- Distinguish sliding-window 429 ("try again in 12.4s" → short cooldown /
  skip in this chain only) from daily-quota 429 ("retry in 18h5m" → ban until
  daily reset). A momentary spike must not ban a model for the rest of the day.
- Verify plan-049 telemetry persistence BEFORE starting: if rate-limit state
  is RAM-only, every deploy resets the gemini ban — that is the plan's STOP
  condition; report instead of building on it.

**PR 4 — WS1 (pinned failover):**
- Cost class must come from explicit provider catalog metadata
  (`cost_tier`/`is_free`), fail-closed when unknown — NOT from the `:free`
  suffix (Groq/Cloudflare/local models don't use it).
- Expectation setting: same-provider siblings share provider-wide failures
  (account 429, provider 503) — WS1 rescues per-MODEL failures (403/404/400/
  model-specific 503), not provider outages.
- Mandatory negative test honoring the line-1270 invariant `failover only
  before any write`: pinned model writes a file in turn 2, gets 403/503 in
  turn 3 → NO failover (terminal error; a partially-mutated state is never
  handed to another model).

**Micro-PR 2.5 — WS5a (ASGI, independent of WS1, <50 lines):**
- Suppressing only the duplicate `http.response.start` is half the fix: on
  shutdown `ServerErrorMiddleware` also sends an error `http.response.body`
  ("Internal Server Error") which would be injected mid-SSE-stream. When
  `started=True` and a duplicate start arrives, set
  `suppress_duplicate_response=True` and swallow the associated body too
  (log a clean shutdown note instead).
- Diff server_cloud.py:1595 vs :2025 BEFORE consolidating — confirm whether
  the first definition deliberately serves a non-SSE path.

**Cross-cutting precision (schema):**
- New ledger kinds (`pinned_fallback`, `skipped: budget`,
  `skipped: quota-reset`, `all_candidates_skipped`) in append-only
  `.agent_analytics.jsonl` do NOT require `SWARM_SCHEMA_VERSION` bump — only
  verify reporting scripts tolerate new keys. SQLite columns in
  `swarm_store.db` (esp. `CHECK(status IN (...))`) DO require migration.

### Final deployment order (supersedes council order)

1. Today, no code: `journalctl` root-cause of the 85 restarts (OOM vs
   crash-loop vs deploy cadence) + confirm the 5 fix commits are on the VPS.
2. PR 1: WS6. 3. PR 2: WS4. 4. Micro-PR 2.5: WS5a (split from WS1 — no
   routing touch). 5. PR 3: WS2+WS3-min (shared error fixture). 6. PR 4:
   WS1 (hot path, lands after WS2).


---

## Etap 0 findings (2026-12-02, verified on VPS via ssh botex-vps)

- **Restarts are deploy-driven, not crashes**: zero OOM kills, zero
  "main process exited"/core dumps in 20d; `Restart=on-failure` never fires.
  Every stop is a clean `systemd[1]: Stopping…` — bursts minutes apart on
  high-cadence days (e.g. 11-29 12:44/14:17/14:21/14:32/14:43) match merge→
  deploy iterations. 85 restarts/20d = deploy-per-merge pipeline without
  batching. CONFIRMS council verdict: ops problem first, WS5b deferred.
- **All 5 fix commits confirmed on VPS** (dfb3f45, 9374eac, 779320d,
  97516f3, f9ad616 — all YES, HEAD 032ec2a PR #156). no_choices closure is
  final; README residuals closed.
- MemoryMax=6G configured; no memory pressure events observed.

## Implementation log (2026-12-02)

Branch `advisor/ws6-ws4` pushed to origin; PR opened via web (no `gh` CLI
on host). Commits:

- `826b12d` **WS6 DONE** — `workspace_unmappable_reason()` /
  `workspace_unmappable_result()` in `botex/server/config.py`; fail-fast
  gates in `engine.py`, `server.py`, `server_cloud.py` before any provider
  call. Empty workspace stays legal; covers `X:\`, `X:/`, UNC; `edge://`
  offline surfaces as distinct `edge_offline`. Tests in
  `tests/test_config.py` / server-path tests.
- `c2e6c62` **WS4 part 1 DONE** — `swarm_store.py` schema v6 +
  `workspace_freezes` table; `freeze_workspace` (idempotent per key,
  secret-masked, bounded payloads), `get_workspace_freeze`,
  `list_workspace_freezes`, `unfreeze_workspace`. 58 store tests green.
- `3180458` **WS4 part 2 DONE** — `_rollback_attempt` (all 7 call sites)
  freezes the workspace durably and sends a Telegram alert containing the
  exact unfreeze command on unverified rollback; `run_botex_task` rejects
  frozen workspaces with `WORKSPACE_FROZEN` before any provider call;
  operator path `botex unfreeze-workspace <id|--list>` in `server.py`
  (no MCP schema changes). 5 new tests in
  `tests/test_workspace_freeze_gate.py`; 75 tests green incl.
  rollback-adjacent suites; ruff check/format clean; `REPO_MAP.md`
  regenerated.
- `bd801b9` docs — hardened AGENTS.md §7.3 (cloud-vs-local workspace
  routing hard-rule + anti-pattern, from incident `mem_bd2dfdb3`).

Design decisions taken during implementation:
- Freeze hook lives in `_rollback_attempt` so every rollback path
  (failover, API_ERROR, quality) is covered by one choke point.
- Submission gate sits in `run_botex_task` after `resolve_workspace` —
  single choke point for MCP/REST/CLI entries.
- Freeze key = `realpath(abspath(workspace))`.
- `_active_workspace_freeze` is fail-open: a store outage must not halt
  the whole harness (asymmetric vs. freeze, which protects user data).

Executor history: ZCode GLM-5.4 (`zcode-20261202-122440-d61175`) wrote
WS6 + WS4 store layer, then was killed twice (console-window close =
process-group kill; Z.AI quota exhaustion). Recovery: rollout transcript
`~/.zcode/cli/rollout/model-io-sess_7bbfc0c8-*.jsonl` verified nothing was
lost; premature `conftest.py` isolation (broke
`test_config_helpers_defaults_and_env_override`) was reverted; WS4
integration (engine hook, gate, alert, CLI) was completed by Devin
in-session. ZCode spawn now uses `CREATE_NO_WINDOW` on Windows
(`zcode_mcp/server.py`) — effective after next daemon restart.

Verification: `pytest tests/test_workspace_freeze_gate.py
tests/test_swarm_store.py` 63 passed; rollback-adjacent suites
(test_botex, test_challenger_m4_3, test_spiral_guard) 75 passed total;
`ruff check` + `ruff format --check` clean on touched files.

WS4 hardening round 2 (uncommitted work recovered from killed
zcode/agy runs, verified and landed by Devin):

- `bae8177` **WS4 part 3 DONE** — unverified rollback is now a hard
  stop: `INCOMPLETE` / `failure_kind=rollback_unverified`, no
  failover on a tainted workspace; freeze keys are edge-aware
  (`edge:<dev>/<ws>` via `tool_executor`); `freeze_workspace`
  reports `created` so Telegram alerts fire once per key;
  `unconfirmed_files` propagate from `verify_rollback` (returns
  `List[str]`) into `result_data`; REST `POST /api/tasks` rejects
  frozen workspaces with 423 `WORKSPACE_FROZEN`.
- `8aefc1a` drive-by — `botex_get_rap_sheet` accepts `""`/`"*"`
  workspace for all-workspaces queries.

Verification round 2: 255 tests passed across
`test_workspace_freeze_gate`, `test_swarm_store`,
`test_blackbox_penal`, `test_botex`, `test_challenger_m4_3`,
`test_spiral_guard`, `test_server_cloud`; `ruff check`,
`ruff format --check`, `gen_repo_map.py --check` all clean.

Remaining per plan: Etap 3 micro-PR WS5a (<50 lines, independent);
Etap 4 PR3 WS2+WS3-min; Etap 5 PR4 WS1 (hot path, last). Deferred:
turns_exhausted council, WS5b pending 2-week restart-hygiene data, WS3
runtime-TTL pending WS3-min stop-condition. Deploy to VPS after merge
(restart `botex-cloud.service` in low-traffic window).

WS5a + WS2/WS3-min landed on `advisor/ws5a-ws2-ws1` (stacked on
`advisor/ws6-ws4`, targets its own PR):

- `b212551` **WS5a DONE** — shared `_send_with_no_buffer` ASGI helper +
  `started`-flag guard in `server_cloud.py` (`_MCPHttpHolder` and
  `_MCPSseErrorGuard` mounts); double `http.response.start` during
  shutdown is suppressed instead of crashing the request task.
- WS2/WS3-min **DONE** — observed per-(provider, model) guards in
  `ProviderRateLimiter` persisted in `rate_limits_state.json`
  (`model_guards` section, 7-day TTL): learned TPM ceilings parsed from
  413/429 `Limit N, Requested M` bodies, daily-quota `quota_reset_at`
  ("quota" wording or retry delay >= 15 min), sliding `cooldown_until`,
  and content-filter `cf_min_tokens` thresholds keyed per model plus a
  provider-family prefix so sibling `:free` variants skip together.
  Engine pre-flight (`len(serialized request)/3.0` over messages+tools)
  returns `candidate_skipped` without a provider call; provider
  exceptions feed `observe_error`. Skips are fallbackable, infra-class
  (no lessons/quality counts), terminal `all_candidates_skipped` when
  every candidate skips, and a trailing skip defers to the last real
  result. Shared fixtures in `tests/provider_error_fixtures.py`.

Verification: 14 new tests (`test_rate_limiter_guards`,
`test_candidate_skip`) + 200 regression tests green; ruff
check/format + repo-map clean.

WS1 handoff notes (not started — needs fresh context):

- Entry point: `run_botex_task` candidate chain built by
  `_resolve_chain` -> `resolve_task_model_candidates` (engine.py ~1521).
  Explicit pinned `model` collapses to a static list via
  `resolve_execution_candidates` (config.py ~1304, zero-I/O path).
- Required shape: `engine.pinned_failover` gate; fallback limited to
  same-provider sibling models; cost class from `catalog.py`
  (`is_free` flag ~line 850 / `is_free_slug` ~665 /
  `get_free_tier_failover_candidates` ~1088) — fail-closed when the
  catalog cannot classify; provider-class failures only; `pinned_fallback`
  row kind in `log_run` (watch `SWARM_SCHEMA_VERSION=5` consumers);
  mandatory negative test "no failover after any write" (engine.py
  ~1270 `has_mutations` invariant already blocks post-write fallback —
  the test must prove the pinned path respects it too).
- Do NOT blanket-denylist `nemotron*:free` — ledger shows DONE results
  incl. reviewer recipes; runtime guards (WS2/WS3-min, now landed) own
  the size/quota/content-filter dimension.
- Nemotron `:free` 403 content-filter evidence: openrouter-free rejects
  large tool-call payloads; guards now skip by (provider, family,
  est_tokens) — WS1 sibling failover must not resurrect a candidate the
  guard just skipped (preflight_skip runs per attempt, so skipped
  siblings cost nothing but still occupy chain slots).
