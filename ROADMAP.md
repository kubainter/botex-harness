---
id: ROADMAP
---

<!--
SPDX-License-Identifier: Apache-2.0
Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
-->
# BoteX Roadmap

Deferred topics triaged by **usefulness × feasibility** — collected here so
design rationale isn't lost. Each entry notes *why it waits* (or why it's
next), not just *what*.

## Near term — high value, feasible

Ordered by payoff for actual observed failures.

### 1. Async task pattern (`start_task` / `get_task_status`) — implemented
`start_task` now detaches execution and returns a task ID; `get_task_status`
polls the bounded in-process registry. The engine loop itself was unchanged;
the MCP server owns concurrency (max 3 by default) and result TTL cleanup.

Every `run_subagent` call blocks until the run ends. MCP supports concurrent
`tools/call`, but a single call still occupies the client for the whole
duration — and some clients cap tool calls at 60–120s (a Devin client
tolerated 543s, others may not). Slow reasoning models make this worse: an
uncapped R1 turn was observed thinking for 400s+ inside one call, and a
client-side timeout discards an already-paid-for result.

A start/poll pattern (`start_task` → task_id → `get_task_status`) lets
clients detach, poll, and run several chunks in parallel. The implementation
uses an in-process task registry + `asyncio`, with a concurrency cap and TTL
cleanup. The engine loop already returns a structured result dict.
Mitigations in place today: `max_duration_s` (2200s), `request_timeout_s`
(3600s per single call).

### 2. Per-tier fallback chains — implemented
Today `tier -> model_slug`; AGY's design review suggested
`tier -> [slug, slug, ...]` with failover on pre-flight rejection or a
tools-unsupported error. Easier than when it was deferred: the engine now
emits machine-readable failure statuses that are natural fallback triggers
(`TOKEN_LIMIT`, `REQUEST_TIMEOUT`, `DONE_WITHOUT_WRITE`, `UNSUPPORTED`,
`PRICE_EXCEEDED`). Observed motivation: `deepseek-r1` burns budget on
thinking where `deepseek-v3`/Claude/Gemini complete — a fallback would make
that a config choice instead of a manual call.

Fallback is limited to one configured next model per attempt and only when
no file was touched. A task that partially writes never hands that workspace
to another model; it returns the failure for explicit operator handling.

### 3. Dynamic Snapshot Pruning — implemented
`.snapshots` grows unbounded; `clean_snapshots` is manual. Auto-prune on
successful run end (keep last N task snapshots / max age / max MB — the
knobs already exist in `clean_snapshots`). The configured
age/size quotas are best-effort; pruning skips protected in-flight `task_id`s
and pruning errors never fail the task.

### 4. Edit/destructive E2E + snapshot rollback verification
Unit tests cover the pieces (including rollback of newly created files), but
all real-model E2E so far ran `readonly`. Before wider use: run
`edit`/`destructive` against a real model and confirm `rollback_task` restores
files after `STAGNANT_ROLLBACK`, verification failure, and fatal errors —
snapshots are the only safety net where git is unavailable.

### 5. `cancel_task` MCP tool
`start_task` creates an `asyncio.Task` and `_background_task` already handles
`CancelledError`, but no tool exposes cancellation — a consumer watching a
runaway loop can only kill the server. Add `cancel_task(task_id)` calling
`task_obj.cancel()`; the `CANCELLED` status path already exists.

### 6. Mid-run progress in `get_task_status`
Consumers see only `QUEUED`/`RUNNING` until completion — no turn count, no
last action, no token burn so far. Write per-turn state into
`_TASKS[task_id]` from the engine loop (current turn, elapsed, last tool
call, cumulative tokens) and expose it in the status response. Cheaper than
MCP `notifications/progress` and works for every client that can poll.

### 7. `search_files` agent tool
The loop has no grep: finding a symbol's usages costs `list_dir` + multiple
`read_file` calls — burned turns and tokens, worst on `readonly` analysis
tasks where search is the primary operation. Add a bounded
`search_files(pattern, path)` tool (regex, result cap, respects
`resolve_safe_path` and .gitignore) next to outline-first reading.

### 8. Consumer-facing `undo_task` + `get_task_diff`
Snapshots exist and internal rollback is verified, but after `DONE` a
consumer cannot revert or inspect what changed — only `files_touched` and
line counts. `undo_task(task_id)` wraps `rollback_task` + `verify_rollback`
(surviving snapshots, within TTL); `get_task_diff(task_id)` renders
pre/post diffs from the snapshot store. Together they make delegation
trustable: every run is inspectable and reversible.

### 9. Turn budget for review passes (`readonly` starves at 15 steps) — implemented
Observed: `readonly` review runs (`reviewer`/`security-reviewer` recipe →
`fast` profile) on `deepseek-v4-flash` and `deepseek-v3.2` burned all 15
turns doing single small `read_file_lines` calls in a loop over ~5 files
of 1500+ lines each, ending `MAX_TURNS_REACHED` with nothing produced —
paid tokens, zero review. `engine.max_turns` was one global value; a
review pass legitimately needs more read steps than an edit pass needs
write steps, and the deadline nudge cannot salvage a model that has only
read fragments.

Implemented as a mix of all three weighed options: (a)
`engine.mode_max_turns` per-mode override (`readonly` defaults to 30),
resolved as explicit caller arg > mode map > `engine.max_turns`; (b)
caller guidance in `skills/botex/SKILL.md`; (c) prompt-side fix — the
system prompt, `read_file_lines` description and both reviewer recipes
now push whole-file reads ("one wide call over many narrow slices"), and
the task prompt carries `STEP BUDGET`. Additionally, `turns_exhausted`
now triggers at most one fallback per chain — the second candidate gets
the same budget and typically starves the same way, so repeat retries
just re-burned the read budget (the observed double-burn).

### 10. Skill Vault, Remote AI Skill Installer & Workspace Root Normalization (Stage 4.7) — partially implemented
Already shipped: recipes split & metadata, `/api/recipes` + `/api/models/recommended` endpoints, meta-lessons engine (`botex/core/meta_harness.py`), and the Obsidian/wikilink memory graph (`botex/memory/obsidian.py`, `botex/memory/embeddings.py`, graph MCP tools). Shipped since (Stage 4.8): the Skill Vault itself (`botex/skills/skills.py` — repo `skills/<slug>/` or `BOTEX_SKILLS_DIR`, not `~/.botex/`), the deterministic fetch/sanitize half of the remote installer, `GET/POST/DELETE /api/skills`, chat-mode `list_skills`/`install_skill` tools, and engine L0 triage auto-injection (`applied_skills`). Still open: the model-delegated ingestion phase of the installer, the Skills PWA tab, `list_skills`/`read_skill` MCP tools (chat-mode only today), an explicit `skills=` task parameter, and workspace root normalization.

When BoteX runs as a remote gateway over VPN/VPS, worker models execute in an isolated system prompt and cannot see caller-side skills unless the caller pastes the full skill instructions into `task`. At the same time, built-in `recipes` (`botex/skills/recipes/`) define engine execution personas (`planner`, `reviewer`, `tdd`) and should stay separate from domain/style skills (`humanizer`, `miodkuj`, `impeccable`, or third-party GitHub skills).

Stage 4.7 introduces a dedicated **Skill Vault** (`~/.botex/skills/<slug>/` with `SKILL.md` and `manifest.json`) managed directly from a new **Skills** tab in the PWA without SSH access:
- **Two-phase remote installation (zero-RCE):** Python deterministically fetches only Markdown files (`SKILL.md`, `README.md`) via SSRF-safe `botex/tools/net_tools.py` (rejecting scripts and binaries), then delegates metadata extraction (`repo_url`, `version`, `summary`, `commands`, `tags`), Markdown normalization, and a Prompt Injection security check to a user-selected free model (`openrouter :free` or `nvidia`).
- **Centralized Skill Hub:** Installed skills can be attached to BoteX tasks (`skills=[...]`) alongside a `recipe`, and are also exposed via MCP (`list_skills`, `read_skill`) so any agent connecting over VPN shares one skill library.
- **Workspace root normalization:** Keep the PWA bound to the server's configured workspace (no raw host path picker over HTTP) while normalizing self-referential workspace root paths (e.g. `list_dir("harness")` inside `.../harness` -> `"."`).

### 11. Warning-shot nudge for failed mutations (symmetry with read-only nudge)
Observed on NVIDIA `nemotron-3-ultra-550b`: reasoning models whose edit
grammar does not match the engine's patch format retried an identical
mutation call three times and were killed by `STAGNANT_ROLLBACK` — correct
anti-burn behavior, but the read-only loop gets a coaching nudge at 3
repeats (`"You are repeating identical read-only calls..."`) while
`failed_mutations_streak`/`stagnant_turns` go straight to rollback with no
warning. Add a symmetric pre-kill nudge at `failed_mutations_streak == 2`
(or `stagnant_turns == 2`) injecting the last mutation's concrete error and
a "simplify approach, N attempts left" message — gives good models a
course-correction turn before the atomic rollback. ~15 lines in
`botex/core/engine.py` next to the existing read-only nudge. Optionally make the
threshold configurable per mode (`edit` could tolerate 4-5).

### 12. Task-event emitter TTL eviction

### 13. Recall modernization (OR+coverage retrieval, hedged cascade, swarm scope) — implemented
`recall_memory` silently returned zero hits whenever one query token was
missing from the vault: `_sanitize_fts_query` joined tokens with implicit
AND (`botex/memory/memory.py`), the substring fallback required all tokens, and
spreading activation only fired on FTS hits. Local Qwen (bielik:latest) was
also not installed, so the curator cascade burned its first tier on a 404.

Shipped (arena-recall-20261107, GLM + Devin with Gemini/NIM review):
per-token OR matching with a coverage admission gate (≥2 distinct tokens,
stop-word list), `paths.swarm_memory_dir` as a third read-only search root
(scope `swarm`), a `memory.recall` config section with qwen2.5:3b as the
committed local default (7b opt-in), a hedged cascade (tier-2 fires only
after `hedge_s` of tier-1 silence, so a healthy local model spends zero
quota), an answer cache keyed on query+node ids+mtimes, and
`recall_status`/`tier_attempts`/`workspace_searched` on every response.

Deliberately deferred: semantic (embedding) retrieval — `reciprocal_rank_fusion`
already has a `vec_ranks` slot, but FTS OR plus coverage ranking solves the
observed failure class cheaper. See "Later" below.

### 14. VPS containment for memory routes (`cloud.allowed_workspaces`) — next
Config keys exist (`cloud.allowed_workspaces`, `rate_limits.recall_rpm`),
but `botex/server/server_cloud.py` does not consume them yet: memory routes still resolve
`workspace_dir` without realpath containment for non-loopback callers, and
recall has no dedicated limiter. Auth itself is fail-closed
(Bearer `compare_digest`), so this blocks the VPS
exposure phase only — local stdio sessions are unaffected. Required before
`botex cloud` faces WAN.
`botex/core/events.py` keeps one emitter (≤1000-event ring) per task in
`_REGISTRY` forever — mirroring the already-unbounded `_TASKS` history in
`botex/server/server_cloud.py`. Fine at hundreds of tasks, but a long-lived gateway
accumulates ~200 KB per task worst-case. Add TTL/LRU eviction (e.g. drop
emitters N hours after terminal state, or when the `_TASKS` entry is
evicted) once `_TASKS` gains a bound of its own.

## Later — needs design or an external dependency

### Memory reranker/basal retrieval tier — frozen
Frozen on 2026-12-01 after the zero-code Polish Memory Vault poligon (cloud vault
`mem_4dacc457`, design `mem_1bf8df90`; trigger-gated re-entry plan
`plans/077-memory-reranker-basal-tier-freeze.md`). On the Oracle 4-vCPU ARM VPS, FTS5 already
reached recall@5=1.0 and recall@1=0.95 on the 20-query labeled corpus; both
`bge-reranker-v2-m3` and `basal-2.0-mini` reached 1.0/1.0, so neither met the
pre-agreed +15-point quality gate. basal was accurate but cost ~43s/query even at
the reduced 10-candidate/250-character shape; the reranker cost ~3.3s/query.
Revisit only when Memory Vault retrieval requirements evolve, ideally with a
harder paraphrase-heavy benchmark and a dense Polish embedding candidate stage.
Until then, exact ID/title/graph lookup plus FTS5 remains the intended retrieval
path.

### Image generation from CPU-only VPS (API + remote GPU worker)
`llama-server` / Ollama serve text and vision-input models only, and running
local diffusion on a 3-OCPU ARM VPS without a GPU is impractical (minutes per
image and RAM contention with the active LLM). Still, the PWA and tool layer
on the VPS can expose an image-generation feature cleanly by keeping the VPS
as an orchestrator with two pluggable backends:
1. **External Image API (daily driver):** BoteX sends prompts to a hosted image
   provider (Gemini Imagen, Fal, Replicate, OpenRouter) and returns the image
   in ~3–10s with zero VPS RAM/CPU load.
2. **Remote GPU worker (tunnel / Tailscale):** BoteX delegates generation over
   a private tunnel to a local PC running ComfyUI or `stable-diffusion.cpp` on
   GPU (e.g. uncensored Flux / SDXL / Qwen-Image pipelines), falling back to
   API or an explicit unavailable error when the home GPU host is offline.

### Plan / dry-run mode (`mode="plan"`)
Agent performs full recon and returns proposed changes (patch list / plan)
without writing; the consumer shows the user, then dispatches `mode="edit"`
to execute. This is the standard approve-then-apply workflow in mature
harnesses; the pieces exist (readonly caps, contract checks) but the engine
needs a "proposal" contract kind that collects intended edits instead of
applying them.

### Steering / `resume_task`
Tasks are fire-and-forget: after `MAX_TURNS_REACHED` there is no
"continue" or "do it differently". `resume_task(task_id, instruction)` with
a retained `messages` history would fix long-run workflows, but requires
persisting conversation state between calls (with secret masking) —
overlaps the cross-task context question. A lighter alternative is
`session_id` chaining that carries only summaries/diffs (masked) between
tasks instead of the full message history.

### Multi-command verification
`verify_command` accepts one command; real projects want
`pytest && ruff && mypy`. Extend to `verify_commands: list[str]` with a
per-command report, each gated by the same exec policy.

### Cost from the provider catalog, not the static table — implemented for OpenRouter
OpenRouter runs reconcile USD spend directly from `GET /api/v1/generation?id=...` (`total_cost`, `queue_time_ms`, `generation_time_ms`, `cached_tokens`, `cache_write_tokens`) with fallback to inline `usage.cost` and `analytics.MODEL_PRICING_ESTIMATES` for offline or non-OpenRouter providers.

### Shadow meta-routing graduation — advisory only by design
`recommend_shadow_model` scores per-`(recipe, taxonomy)` candidates purely as
telemetry (`shadow_only`, `actual_override: false`, `hard_banned_models: []`).
Promoting it into live candidate ordering needs two things first: enough
`diverged` samples per bucket to argue the ranking beats the configured
`model_fallbacks` order, and a config gate (e.g. `engine.shadow_routing.apply`)
plus per-bucket sample floors so a noisy bucket cannot silently re-route
production runs. Until then it stays a measurement layer, not a router.

### Symlink-safe writes (TOCTOU)
`resolve_safe_path` validates before use, but a race remains between path
resolution and the write — a hostile workspace could swap a symlink in that
window. File-descriptor-based validation or `O_NOFOLLOW`-style opens would
close it; only matters for untrusted workspaces.

### Full `.gitignore` semantics
The matcher approximates gitignore (anchored patterns, negations) but lacks
`**` globs and directory-only rules; sufficient for `list_dir`, not for any
future ignore-driven write filtering. See also the nested-`.gitignore` gap.

### Decisions API transport (`call_decisions`)
`typesafe/jev-*` and other decisions-only models are already rejected
locally before any API call (`UNSUPPORTED`/`capability_missing`) — the
guard exists, the *feature* does not. Adding real support is mechanically
simple but a separate API contract, so it is a deliberate next step, not an
edit.

Why deferred: current refusal detection and contract checks are
deterministic and free, and a new endpoint means a new transport plus a new
failure point. Revisit when `.agent_analytics.jsonl` shows
`model_refusal`/`no_progress` as a dominant failure driver, or when a
caller wants cheap typed judging.

Implementation plan, when resumed:

1. **Transport** — `botex/providers/decisions.py`: plain `httpx` POST to
   `{base_url}/../alpha/decisions` (OpenRouter path is
   `POST /api/alpha/decisions`), not the `AsyncOpenAI` path. Provider-scoped:
   reuse key resolution and `mask_secrets`; no `extra_body` ZDR injection
   unless the endpoint accepts it (verify per provider).
2. **Caller surface** — MCP tool `ask_decision(question, options, model?)`
   plus internal engine hook for typed checks (e.g. refusal classification,
   contract judging). `model` must match `decisions_models` — the guard
   inverts: this tool *requires* a decisions-only slug.
3. **Config** — extend `providers.<name>.decisions_models` with an optional
   `decisions_url` override (default derived from `base_url`) so the
   endpoint shape is not hardcoded to OpenRouter.
4. **Safety/cost** — same rules as the chat path: `request_timeout_s`,
   `max_error_chars` truncation, secret masking on state/questions,
   `pricing` gate if the endpoint reports per-call cost, analytics record
   with a `decision` task kind.
5. **Tests** — `test_botex.py`: mock transport (accepted option set,
   malformed response, timeout, secret masking on input), guard inversion
   (chat slug rejected, decisions slug accepted), cost/record fields.
   `test_live_e2e.py`: one opt-in scenario only.
6. **Docs** — README tools list + parameter table, TUTORIAL §6, and the
   `decisions_models` docstring in `botex/server/config.py` (it currently describes only
   the rejection path).

### Smart Context Scaling (task-size-aware model routing) — partially implemented
`recommend_models` exists and picks cost-effective models by task type, and
`estimate_task_tier(prompt, files, outline_lines)` now lives in
`botex/providers/benchmarks.py` (`high` / `standard` / `budget` from prompt, file
count, and outline size) — wired in behind the opt-in
`engine.task_size_routing` block, which fills only a fully empty
model/profile resolution and records `routed_tier`/`routed_profile` in the
result and ledger. Next step: evaluate whether the Layer C shadow-routing
divergence data justifies widening where the estimator may route.
`engine.mode_profiles` already routes `readonly` -> `fast`; this
generalizes the idea to size.

### `net` tool (`read_url` / `fetch_url` / `search_web`) — implemented
`read_url` is a restricted, read-only tool. It requires explicit
`allow_net=true` and follows `net.policy`: `allowlist` keeps destinations in
the configured scope, `caller` accepts per-run `net_allowed_hosts` /
`net_allowed_urls` grants, `public` permits public hosts for non-sensitive
workspaces, and `off` disables the tool. All modes keep private/loopback/
reserved DNS blocking, IP-pinned connections, default-port enforcement,
redirect revalidation, request/size limits, text-only responses, and secret
masking. `fetch_url` is a separate caller-side MCP tool for research on URLs
chosen by the orchestrator; it is not exposed to BoteX's internal model loop.
`search_web` remains deferred until there is a concrete need.

### Capability probing / prefix heuristics
For providers without `/models` capability metadata, options are a
one-token dummy tool-call probe at provider init, or a static model-prefix
ruleset (LiteLLM-style). Deferred: the probe costs a call, and prefix rules
guess at unverified formats — the explicit `providers.<name>.capabilities`
declaration covers the need today.

2026-11-25: availability drift sync landed as a separate Night-Pulse mechanism.
It refreshes provider `/models` catalogs on a slow schedule and reports configured
IDs absent from live catalogs; it still performs no per-call capability probes
and never auto-writes config.

### NVIDIA pricing adapter
`integrate.api.nvidia.com` `/models` publishes no price fields, so the
pricing guardrail treats every NVIDIA model as "unknown" (`on_unknown`
policy). If NVIDIA introduces paid tiers with a real price format, add an
adapter for *their actual* schema — do not invent one speculatively.

### Nested `.gitignore` support in `list_dir`
Only the workspace-root `.gitignore` is loaded today
(`load_gitignore_patterns` reads `workspace_root/.gitignore`); subdirectory
`.gitignore` files are ignored. Requires per-directory pattern loading —
low value, no reports of misses.

### Richer outlines
`_get_python_outline` scans top-level nodes only (nested functions and
nested classes are omitted). Deliberate for skeleton views — revisit if
consumers report missing structure.

### `mask_secrets` precision
The base64-shaped pattern (`[a-zA-Z0-9/+]{40,}`) can redact legitimate long
string literals in read output. Tightening needs a better secret heuristic
without losing DLP coverage.

### Progressive-disclosure task skills
Pattern from agent-skills ecosystems: lazily loaded "recipe" files for
common BoteX tasks (e.g. `migrate-to-X`, `add-tests`) that callers could
fetch before delegating. Marketing/onboarding layer, not engine code —
`skills/botex/SKILL.md` already covers consumers.

### Real sandboxing for `run_command`
`run_command` is policy-gated (allowlist, deny-args, `shell=False`,
timeout) but explicitly **not** a sandbox — commands run with operator
privileges. True isolation (job objects / containers / restricted tokens)
is a much larger project; the docs must keep saying "not a sandbox" until
then.

### PyPI / packaging release
`pyproject.toml` exists (`botex-harness`, console script `botex`). Remains:
publish the package and document the `botex serve` MCP config for Claude
Code / Cursor / Windsurf / Devin clients.

## ECC import candidates (affaan-m/ECC, MIT)

ECC is a content layer for harnesses (agents/skills/hooks/rules as markdown +
JS), not an execution engine — most of its "wisdom" BoteX already implements
deterministically (verification, rollback, cost caps, fallback chains). What
remains worth importing is content and a few patterns. Anything imported must
be reviewed first — uneven quality, Claude-Code-specific tool names, and the
project itself warns about malicious third-party mirrors.

### Task-recipe prompt library (ECC `agents/` personas)
ECC's `agents/` are vetted subagent personas (planner, code-reviewer,
security-reviewer, per-language build-error-resolvers) usable as
system-prompt templates for `run_subagent`. Extends the deferred
"progressive-disclosure task skills" idea: ship a recipes layer mapping task
types to prompts. MIT-licensed, but prompts reference Claude Code tool names
and need porting to the BoteX toolset.

### Fresh-context review pass (caller-side orchestration)
ECC's plan → implement → review-from-fresh-context loop maps to a caller
recipe: after an edit task returns `DONE`, dispatch a second `run_subagent`
in `readonly` mode as reviewer. No engine changes — document the pattern in
`skills/botex/SKILL.md` alongside the existing decomposition guidance.

### Memory vault format (`ecc.memory.v1`)
If cross-task memory is ever added, adopt ECC's portable markdown format
(project scope under `.ecc/memory/`, explicit "unreviewed context, not
executable policy" trust boundary) instead of inventing one. Recall into
prompts is an injection surface — bodies would need secret masking and must
never be treated as instructions. ECC's own vault writes have open
native-Windows defects, so this means adopting the *format*, not their CLI.

### Configurable pre/post-write hooks
Generalize the hardcoded pre-write syntax validation into user-defined hooks
in `botex.config.json` (e.g. run `ruff` after every `*.py` write). Hooks run
outside the model context — deterministic enforcement like ECC's hook layer,
but scoped through the existing exec policy (allowlist, `shell=False`,
timeout) rather than arbitrary shell.

### AgentShield vetting pipeline
`ecc-agentshield` (npm) scans agent files/prompts/MCP configs for injection,
secrets, and permission issues. Use it on any ECC content before import and
periodically on `skills/` and config. Tooling dependency, not engine code.

### Eval metrics for `benchmarks.py`
ECC's eval-harness material (grader types, pass@k) is inspiration for richer
benchmark reporting — e.g. per-model success rates across repeated tasks to
inform `model_fallbacks` ordering from `.agent_analytics.jsonl` data.

## Covered by existing mechanics (retired ideas)

### Self-Healing tests / auto-correction loop — already how the loop works
When `exec` is enabled, `run_command` results (failing pytest, linter
output) return to the model as tool output and it self-corrects within the
same `max_turns` budget — no separate correction loop needed. The remaining
sliver ("force verification before DONE") is now covered by the optional
`verify_command` parameter. It runs through the existing exec allowlist,
allows three attempts, and rolls back on final failure.

### Streaming early-abort on runaway reasoning — superseded
Idea: watch the reasoning stream and cut the response once thinking exceeds
a threshold. Superseded by the provider-side `reasoning.max_tokens` cap in
`extra_body`, which bounds thinking server-side regardless of streaming.

## Probably never (conscious non-goals)

### Internal fan-out / multi-worker orchestration
Splitting one task across parallel workers inside BoteX would mean merged
snapshots, write conflicts, and multiplied cost. Task decomposition
belongs to the *caller* — issue several narrow `run_subagent` calls
concurrently (documented in `skills/botex/SKILL.md`). BoteX stays a
single-workspace worker.

### `AGENTS.md` contributor guide
Decided against publishing modification guidelines for the engine itself;
`skills/botex/SKILL.md` covers consumers, and the config/docs cover the
rest.

## Done recently (for reference)

- **Advisor-plan 002 — Memory Vault upgrades (tag `advisor-plan-002`, PR #204):**
  match-centered `search_memory` previews (word-boundary hit centering; legacy
  `body[:240]` head fallback byte-identical when no term matches),
  `GET /api/memory/canvas` Obsidian JSON Canvas 1.0 export (ring layout,
  hard-linked neighbors + FTS-suggested neighbors degrading to none on MATCH
  failure, self-links excluded) with a memory-graph export button in the PWA,
  and curator observability: per-link candidate outcomes
  (`applied`/`skipped:exists`/`skipped:cap`/`skipped:duplicate`/`failed`),
  read-before-write `graph_delta`, and a cold-candidates digest in run records.
- **Advisor-plan 001 — delegation reliability hardening (tag `advisor-plan-001`,
  PRs #157/#159/#161):** pinned-model failover on provider-class failures
  (`pinned_failover_mode` / `resolve_pinned_fallback_candidates` in
  `botex/server/config.py`, `candidate_source` attribution in the engine),
  pre-flight token budget with quota-aware candidate skip, static +
  pre-flight content-filter 403 denylist (WS3-min), unverified rollback
  promoted to hard fail with operator alert, restart resilience / graceful
  drain (WS5a), and fail-fast on unmappable workspace paths with a
  post-deploy confirmation sweep. Council deferrals (decisions, not gaps):
  WS5b interrupted-run ledgering, full runtime-TTL denylist,
  `turns_exhausted` policy.
- **Self-Improvement Loop (feat/self-improvement-loop, PRs 1-4):**
  - Telemetry & attribution: `log_run` (`botex/providers/analytics.py`) persists
    masked, non-empty-only fields (`origin`, `recipe`, `routed_tier`,
    `taxonomy`, `applied_skills`, `applied_lessons`, `syntax_rejections`,
    `rollback_count`, `shadow_recommended_model`) to `.agent_analytics.jsonl`.
  - Contrastive episodic learning: `InFlightTaskState` ring buffers
    (`syntax_rejections`, `rollback_reasons`, last 5 each) forwarded across
    fallbacks; `is_infra_failure` noise gate; `path:<dir>` lesson binding;
    `pack_lessons_within_budget` (≤800 B via `ContextKnapsack`);
    `update_lesson_confidence` (`+0.1` / `-0.15`, `<0.2` auto-deprecation;
    infra failures and `ABORTED` never penalize).
  - Curator lesson promotion (step 6d): `promote_candidate_lessons` flips
    `candidate` -> `active` at `confidence >= 0.8` with ≥2 distinct `DONE`
    zero-rollback confirmations; human/`human-curated`/`frozen` notes are
    untouchable; opt-in `promote_to_global` into `scope="global"`,
    `project="swarm"` with a secret-leak guard. `POST /api/memory` origin
    hardening: server-side provenance from `X-Agent-Id`/`X-Host` (NFKC fold,
    `_RESERVED_ORIGIN_AGENTS` rejected).
  - Layer B (PR-only skill crystallization, step 6e):
    `crystallize_skill_proposals` clusters ≥5 recurring `active` lessons by
    `path:`/domain tag or ≥2 co-occurring tokens and drafts
    `learned-<tax>-<topic>` `SKILL.md` + `recipe.md` into
    `.botex/proposals/` only (size/secret/injection/SkillSpector gates;
    manual PR review to promote). Layer C (shadow meta-routing):
    `recommend_shadow_model` / `get_shadow_routing_advice` log advisory
    per-`(recipe, taxonomy)` picks (`EventKind.SHADOW_ROUTING`, ≥10 samples,
    `_SHADOW_COST_FLOOR_USD` floor for `:free`, zero hard-bans, never
    overrides routing).
- Stage 4.8 groundwork: canonical handoff envelope
  (`CANONICAL_HANDOFF_SCHEMA_V1` + `format_handoff_response` in
  `botex/core/contracts.py`), `ProviderCircuitBreaker` in `botex/providers/retry.py`,
  `estimate_task_tier` in `botex/providers/benchmarks.py`, OTel-style spans in
  `botex/core/tracing.py`. Landed and unit-tested, but not yet invoked inside
  the engine/provider request path — treat as foundation code, not shipped
  behavior.
- Task event emitters (`botex/core/events.py`): per-task `TaskEventEmitter` ring
  feeding live `GET /api/tasks/{id}/events` SSE streams on the Cloud Gateway
- Knowledge-Graph curator daemon (`botex/ops/curator/` + `botex/memory/curator.py`
  facade): scheduled vault synthesis, `GET /api/curator/status`,
  `POST /api/curator/run`, CLI `python -m botex.ops.curator.curator_service`,
  optional Telegram alerts (`docs/TELEGRAM_NOTIFICATIONS.md`),
  `deploy/oracle-vps/botex-nightly-curator.{service,timer}` units
- Google AI Studio provider (`GoogleAIStudioProvider` in `botex/providers/providers.py`;
  `google`/`aistudio`/`gemini` registry aliases, `GEMINI_API_KEY` >
  `GOOGLE_API_KEY` > `secrets.google_api_key` key resolution, configured
  `pricing_overrides`/`capabilities` standing in for a catalog that publishes
  neither, no credits API, Gemini `thought_signature` echoed via
  `extra_content` so thinking turns stay valid). Empty-choice Google shim
  responses now carry structure-only diagnostics, empty streams classify as
  `provider_error/no_choices`, and single-item list-shaped shim error bodies
  normalize to OpenAI-shaped representation without changing retry semantics
- Live catalog drift visibility: Night Pulse `catalog_sync` refreshes provider
  catalogs through the shared cache without overwriting last-known-good data,
  computes configured-model drift across slots/fallbacks, persists a bounded
  `.botex/catalog_drift.json` report, and exposes a compact `catalog_drift`
  summary in cloud health; cache consumers resolve the canonical configured
  catalog cache path
- Free-tier rate limiting and state carryover: token-bucket rate limiter (`botex/providers/rate_limiter.py`) tracking RPM/TPM with debt queues and cooldown windows; in-flight task checkpointing (`botex/core/state.py`) capturing plan steps, findings, and inspected files across model and provider fallbacks without losing context after clean snapshot rollbacks
- Shared retry layer (`botex/providers/retry.py`): unbilled-failure backoff for
  provider calls — HTTP 429, connection errors, provider-blessed overloads
  (Google 503) — with server delay hints (`Retry-After`, `retryDelay`,
  `quotaResetDelay`, "retry in Xs"), immediate re-raise on daily-quota
  errors, and `max_retries=0` on the SDK client while enabled; 429 now
  classifies `provider_rate_limited` so fallbacks trigger after waits
- **One-Shot Knowledge Recall & Curator Cascade (Stage 4.10 / Memory Distillation)**:
  - `recall_memory` MCP tool: single-turn natural language knowledge recall answering questions directly from the Memory Vault graph.
  - Graph Context Expansion: FTS match seed + 1-hop outgoing wikilinks (`[[...]]`) and incoming backlinks with strict token budget (~5000 tokens) and obsolete note pruning.
  - Multi-tier LLM Curator Cascade (`botex/ops/curator/recall_curator.py`): `local-ollama` (Bielik/Ollama auto-probe) -> `nvidia` (Nemotron 3.5 Lightning, `thinking=False`) -> `gemini` (Gemini Flash) -> `openrouter-free` -> `deterministic_recall` fallback.
  - Anti-hallucination & ground-truth guards: strict citation enforcement, secret masking (`mask_secrets`), and untrusted note boundary encapsulation (`wrap_untrusted_content`), eliminating client-side context bloat by up to 98.8%.
- **Context Inclusion Layer & Hindsight Memory Evolution (Stage 4.9)**:
  - In-process deterministic context relay for swarm agents (`botex/core/context_inclusion.py`): `OutputNormalizer` (agent-agnostic output normalization and POSIX path enforcement), `DeterministicSignalGate` (AST diff pruning, failure traceback isolation, observation deduplication), `ContextKnapsack` (4KB token budget with traversal-hardened scratchpad offload).
  - Memory Evolution (`botex/memory/memory.py`, `server.py`): `belief` and `heuristic` memory kinds, SQLite `confidence` column with frontmatter synchronization, temporal query filters (`since`, `until`), confidence filtering (`min_confidence`), spreading activation along `memories_edges` wikilink graph blended via Reciprocal Rank Fusion (RRF), and the `reflect_memory` MCP tool.
- Memory knowledge graph (Stage 4.7 partial): `[[wikilinks]]` between notes, `get_backlinks`, `patch_memory_section`, `find_graph_health` (broken links / orphans / cycles), `init_obsidian_vault` with per-kind graph colors + `_GRAPH_INDEX.md`, `read_scratchpad` for offloaded execution logs
- Meta-lessons layer: `botex/core/meta_harness.py` (task taxonomy classification, patch probing, meta-lesson extraction & recommendations)
- Analytics & stats: `aggregate_stats()` shared by CLI and `GET /api/analytics?period=`, per-model/daily aggregates with cache-hit metrics, `POST /api/analytics/digest` + optional local-LLM (Bielik) digest loop writing to the Memory Vault, SVG stats panel inside WalletView
- Task retry/clone: persisted `request` in task entries, `GET /api/tasks/{id}` returns saved request, PWA "Ponów" prefill action for terminal tasks
- PWA mobile overhaul: collapsible memory filters (collapsed by default), Polish default locale with reactive `document.lang`, skin persistence (`botex_skin` + `theme-color` meta), 44px touch targets, zero horizontal overflow at 320-1024px
- OpenRouter Live Intelligence & Routing (Stage 4.6): parallel `/api/v1/generation` telemetry reconciliation with 404 retry, `/api/key/status` budget health & PWA low-budget warnings, 5-gate in-payload `extra_body.models` failovers (stripped after first workspace mutation), `require_parameters: true` with non-reasoning slug protection, strict `TASK_COMPLETION_JSON_SCHEMA`, and authenticated tier-aware `recommend_models`
- Per-mode step budgets (`engine.mode_max_turns`, `readonly` = 30) +
  `turns_exhausted` fallback capped at one retry per chain + bulk-read
  guidance in prompt/recipes (`STEP BUDGET` line in task prompt)
- Result contracts: `TaskContract` kinds (`analysis`/`edit`/`file_output`),
  disk-validated `DONE`, `failure_kind` taxonomy, `model_tool_misuse`,
  malformed tool-arg validation with signature echo
- Fallback as policy: `should_fallback` on `failure_kind`, rollback
  confirmation via the snapshot mutation registry, `attempts[]`,
  `max_task_duration_s` chain budget, `move_file` `.created` registration
- Provider-neutral layer: `botex/providers/providers.py` (response normalization,
  per-provider headers/`extra_body`, classified provider errors) — OpenRouter
  attribution/ZDR no longer leaks to NVIDIA
- Structured MCP outputs: `run_subagent` returns `CallToolResult` with
  `structuredContent`; `start_task`/`get_task_status` propagate result dicts
- Decisions-model guard: `typesafe/jev-*` rejected locally
  (`UNSUPPORTED`/`capability_missing`) before any API call
- False-completion hardening: DONE write-guard nudge, `output_path`
  contract with payload salvage, `DONE_WITHOUT_WRITE` status
- Model reliability: ordered per-profile fallback chains, limited to failures
  before the first successful write
- Controlled web access: explicit `allow_net`, `read_url`, `net.policy`
  (`allowlist`/`caller`/`public`/`off`), per-run host/URL grants, caller-side
  `fetch_url`, SSRF checks with pinned IPs, redirect/size/request limits,
  text-only responses, DLP masking
- Async MCP execution: `start_task`/`get_task_status`, concurrency cap, TTL
  cleanup
- Optional `verify_command` gate using the existing exec policy; failed
  verification rolls back changes
- Rollback now removes files newly created by the failed task
- Snapshot auto-pruning on successful runs with age/size quotas and protected
  in-flight task IDs
- Reasoning controls: `reasoning_max_tokens` auto-bump on detected
  reasoning tokens, provider-side `reasoning.max_tokens` thinking cap,
  thinking-aware `TOKEN_LIMIT` (no retry when thinking ate the budget)
- `request_timeout_s` per-request bound + `REQUEST_TIMEOUT` status
- Truncated tool-call arguments detected (`finish_reason=length` mid-call)
  and reported to the model as a resend-with-smaller-payload error
- Deadline nudge near `max_turns` to force pending writes before the limit
- `recommend_models` MCP tool (live OpenRouter cost/quality ranking)
- Capability modes (`readonly`/`edit`/`destructive`/`full`), `run_command` policy gate
- Pricing guardrail (`PRICE_EXCEEDED` before any API call), model catalog cache
- `max_tokens` (default 8000) + `max_duration_s` (default 900s) limits, `TIME_LIMIT` status
- Termination hardening: `UNSUPPORTED`, `INCOMPLETE`, `TOKEN_LIMIT`, `STAGNANT_ROLLBACK`
- i18n EN/PL for human-facing CLI; agent-facing MCP stays English
- file_tools hardening (dir guards, snapshot-in-try, range validation, truncation flag)
