---
id: README
---

# BoteX: Execution Harness for AI Coding Agents

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Python 3.13+](https://img.shields.io/badge/python-3.13+-blue.svg)](pyproject.toml)
[![CI](https://github.com/kubainter/botex-harness/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/kubainter/botex-harness/actions/workflows/ci.yml)
[![BoteX MCP server – quality and maintenance score on Glama](https://glama.ai/mcp/servers/kubainter/botex-harness/badges/card.svg)](https://glama.ai/mcp/servers/kubainter/botex-harness)

Giving an LLM direct, unrestricted access to your repository usually ends the same way: it hallucinates line numbers, corrupts indentation, writes broken syntax, eats your token budget reading thousands of irrelevant lines, or gets stuck in an infinite fix-break loop.

**BoteX** is a guardrail harness designed specifically for autonomous code-editing agents. It sits between an MCP client (such as Devin, Antigravity, Claude Desktop, or Cursor) and your codebase, enforcing deterministic safeguards before any code ever touches your disk.

---

## Why BoteX?

Instead of trusting the model to behave, BoteX wraps every action in safety gates:

* **Outline-first inspection**: Agents inspect symbol skeletons (`get_outline`) before asking for specific line ranges. This prevents dumping massive files into context and slashes token waste.
* **Prompt Injection & Untrusted Data Isolation (OWASP LLM01: Prompt Injection)**: External content retrieved by tools (file contents, web pages, memory notes) is automatically wrapped in XML-like untrusted data boundary tags (`<untrusted_file_content>`, `<untrusted_web_content>`, `<untrusted_memory_content>`). System prompt rules instruct the LLM to treat bounded content strictly as data, significantly reducing prompt injection risks.
* **Sensitive Information Disclosure & Secret Guardrails (OWASP LLM02: Sensitive Information Disclosure)**: Prevents accidental leaks by blocking access to environment files (`.env*`), SSH keys, credentials, and local configurations (`botex.config.local.json`). Automatically redacts API keys, Bearer tokens, private keys, and provider secrets in tool outputs and logs.
* **Read-before-write gate**: Models cannot patch a file they haven't inspected in the current session. No blind edits, no guessing.
* **Pre-write syntax validation**: Code modifications are validated in memory (e.g. `ast.parse` for Python) *before* saving. If the patch breaks syntax, it gets rejected on the spot.
* **Multi-tier fuzzy patching**: Patches are whitespace- and newline-resilient (CRLF/LF agnostic with indentation detection), so minor formatting mismatches don't break execution.
* **Unbounded Consumption Protection (OWASP LLM06: Unbounded Consumption)**: Prevents "Denial of Wallet" and infinite loop resource exhaustion. BoteX evaluates USD spend dynamically mid-loop to enforce the budget cap instantly, and aborts with an automatic rollback if the agent falls into a mutation streak or stagnation loop.
* **Misinformation Protection (OWASP LLM07: Misinformation)**: Generated code undergoes rigorous in-memory AST and syntax validation (including `ruff` for Python and `bash -n` for shell scripts) to reject hallucinated or invalid code before touching disk. Post-write `verify_command` acts as a mandatory final test gate.
* **Improper Output Handling (OWASP LLM10: Improper Output Handling)**: Strict Read-Before-Write gates ensure no blind writes occur, and every touched file is backed by a pre-mutation snapshot. If an agent hits an error, the automatic snapshot rollback reverts the workspace cleanly.
* **Hard budget & pricing caps**: Pre-flight checks verify model pricing against live provider catalogs. If a task exceeds its budget or a model is overpriced, BoteX aborts before spending a cent.
* **Strict privacy & Zero Data Retention (ZDR)**: Enforces `provider.data_collection: deny` on OpenRouter calls, blocks `.env`/secrets, masks API keys in logs, and prevents path traversal attacks. Free (`:free`) models that cannot guarantee ZDR are rejected locally. Opt out explicitly per run (`allow_non_zdr`) or via the `openrouter-free` provider preset.
* **Proactive Rate Limiting & Cooldown Tracking**: Token-bucket rate limiter tracks RPM and TPM limits per provider with burst buffers and debt queues. When providers return rate-limit headers or 429 status codes, BoteX enters a cooldown window instead of repeatedly burning retries.
* **In-Flight State Checkpointing & Provider Fallbacks**: Failed model runs take a snapshot of planned steps, observations, and read files before rolling back workspace changes. The next model or fallback provider receives this context directly, avoiding redundant exploration.
* **Memory Vault with hedged recall cascade**: Persistent two-tier memory (plus an optional read-only swarm scope) with a `[[wikilink]]` graph. `recall_memory` answers a natural-language query in one call: a local Bielik model synthesizes first, and NVIDIA/Gemini/`:free` fallbacks hedge in only after a configurable idle window. Every response reports `recall_status`, per-tier attempts, and the workspace searched.
* **Enhanced Permission Controls (OWASP LLM03: Excessive Agency)**: BoteX protects against Excessive Agency via a centralized Agency Middleware. Tools are strictly defined with Risk Levels (LOW, MEDIUM, HIGH) and required scopes. High-risk destructive actions automatically require explicit interactive operator approval (or pre-authorized task scopes in headless mode), limiting the potential damage of prompt injections or hallucinations.

---

## Quickstart

### 1. Installation

Requires Python 3.13+:

```bash
pip install -r requirements.txt
```

*(Optional: install globally via `pip install .` to get the `botex` CLI command).*

### 2. Add your API key

BoteX handles provider keys internally, so calling MCP clients don't need to pass credentials on every request. Create a `.env` file next to `server.py`:

```env
OPENROUTER_API_KEY=sk-or-v1-...
# GEMINI_API_KEY=AIza...        # only for provider "google" (GOOGLE_API_KEY works as fallback)
# GROQ_API_KEY=gsk_...          # only for provider "groq"
# CLOUDFLARE_API_TOKEN=...      # only for provider "cloudflare" (Workers AI)
# CLOUDFLARE_ACCOUNT_ID=...     # account id for the cloudflare provider (or providers.cloudflare.account_id)
```

*Key lookup order: `OPENROUTER_API_KEY` env var → local `.env` → custom `paths.env_file` → `botex.config.local.json` (gitignored). For provider `google`, the key resolves via `GEMINI_API_KEY` → `GOOGLE_API_KEY` → `secrets.google_api_key` in config; `cloudflare` resolves via `CLOUDFLARE_API_TOKEN` → `CF_API_TOKEN` → `secrets.cloudflare_api_key`.*

### 3. Connect to your MCP client

You can run BoteX as a local stdio process or as a remote service over SSE.

#### Option A: Local Process (stdio)
Register BoteX using the included zero-install launchers (`bin/botex.cmd` on Windows, `bin/botex.sh` on Linux/macOS) or directly with Python:

```json
{
  "mcpServers": {
    "botex": {
      "command": "C:/path/to/harness/bin/botex.cmd"
    }
  }
}
```

#### Option B: Remote MCP (Cloud or VPS)
Start the gateway with `botex cloud` and connect via StreamableHTTP (`/mcp/http`) or legacy SSE (`/mcp/sse`):

```json
{
  "mcpServers": {
    "botex-cloud": {
      "url": "http://127.0.0.1:8000/mcp/http",
      "headers": {
        "Authorization": "Bearer <your_token>"
      }
    }
  }
}
```

---

## How It Works

Every delegated task goes through an explicit contract-driven lifecycle:

```
Delegated Task
     │
     ▼
[Pre-flight check] ──► Validate budget, model capabilities & price cap
     │
     ▼
[Tool Loop]        ──► Symbol outline ─► Target read ─► In-memory patch ─► Syntax check
     │
     ├─► Success   ──► Verify contract (file exists, syntax valid, verify_command passed) ─► DONE
     │
     └─► Failure   ──► Rollback snapshots ─► Try next candidate (model_fallbacks) or abort
```

A task returns `ok: true` **only when its completion is verified on disk**, not just because an LLM said "I'm done". For background tasks (`start_task` / `get_task_status`), `status` reports the execution lifecycle (`QUEUED`, `RUNNING`, `DONE`, `FAILED`, `CANCELLED`); lifecycle `DONE` means the run finished, not success. Success requires `result_data.ok == true` and `result_data.status == "DONE"`.

---

## MCP Tools Reference

BoteX exposes a focused set of MCP tools:

### Task Execution
* **`run_subagent(task, ...)`**: Runs a full coding task synchronously and blocks until finished. Returns both human-readable text and detailed structured metadata.
* **`start_task(task, ...)`**: Launches a task asynchronously in the background and returns a `task_id`.
* **`get_task_status(task_id)`**: Polls progress, logs, and results for a background task.
* **`list_tasks(origin, limit, uncollected_only)`**: Lists background tasks for orphan and startup recovery, optionally only finished tasks whose result was never collected.

### Context Inclusion Layer (Swarm Relay)

BoteX provides an in-process, deterministic Context Inclusion Layer (`botex/core/context_inclusion.py`) for multi-agent swarm collaboration (Antigravity, Devin, ZCode, BoteX):

- **`OutputNormalizer`**: Zero-LLM deterministic parser that extracts statuses, summaries, mutated files, memory keys, and blocking reasons from heterogeneous agent outputs (Devin JSON, ZCode Markdown, BoteX receipts, plain text), converting all Windows paths to POSIX repo-relative paths (`/`).
- **`DeterministicSignalGate`**:
  - `collapse_passed_tests`: Collapses consecutive passed tests into concise milestone summaries.
  - `pinpoint_failure_trace`: Isolates exception headers and innermost stack frames, pruning verbose tracebacks.
  - `prune_diff_to_ast_manifest`: Prunes multi-thousand line diffs into a compact manifest of modified AST symbols.
  - `deduplicate_observations`: Eliminates repetitive observation turns using Jaccard word-similarity thresholding (>0.80).
- **`ContextKnapsack`**: Enforces strict byte budgets (default 4096B) for inter-agent context forwarding. Overflow is safely offloaded to `.botex/scratchpad/<scratch_id>.log` with secret masking and traversal guards.

## Two-Tier Memory Vault
* **`save_memory(title, content, workspace_dir, kind, tags, memory_id, scope, confidence, project, origin)`**: Saves persistent notes, decisions, handoffs, beliefs, heuristics, or lessons (`confidence` from 0.0 to 1.0). Scope can be `"local"` (`<workspace_dir>/.botex/memory/`) or `"global"` (`~/.botex/memory/`). Use `project="swarm"` with `scope="global"` on BoteX Cloud for shared multi-host swarm knowledge; `origin` (`<agent>@<host>`) is recorded explicitly or inherited from `X-Agent-Id`/`X-Host` SSE headers. Ephemeral local handoffs (`tags=["temp-handoff"]`, `expires: YYYY-MM-DD`) are pruned automatically by the Curator.
* **`read_memory(memory_id, workspace_dir, scope)`** / **`search_memory(workspace_dir, query, tag, kind, scope, since, until, min_confidence, status, project)`**: Retrieves saved memory across local, global, or swarm storage (`scope="all"` searches all configured roots). Supports temporal range filters (`since`, `until` in ISO 8601), confidence thresholds (`min_confidence`), lifecycle filtering (`status`, default `"active"`; pass `"all"` for a full scan), project partitioning (`project`), and spreading activation across linked notes combined with FTS5 via Reciprocal Rank Fusion (RRF).
* **`patch_memory_section(memory_id, section, new_content, workspace_dir, scope, append)`**: Replaces or appends one Markdown section in a memory note without touching frontmatter, other sections, or the Timeline trail.
* **`delete_memory(memory_id, workspace_dir, scope)`**: Deletes a specific memory note from local or global storage.
* **`get_backlinks(memory_id, workspace_dir, scope)`**: Lists memories that link to the given note through `[[wikilinks]]`.
* **`find_graph_health(workspace_dir, scope)`**: Audits the vault's wikilink graph — reports broken links, orphan notes, and cycles.
* **`init_obsidian_vault(workspace_dir, scope, override_existing, export_index)`**: Writes `.obsidian/` config (per-kind graph colors) and optionally regenerates `_GRAPH_INDEX.md`.
* **`recall_memory(query, workspace_dir, topic, scope)`**: One-shot natural language memory recall. Expands search hits via 1-hop graph traversal (wikilinks + backlinks) and synthesizes facts with cited sources via a server-side curator cascade (`local-ollama` -> `nvidia` -> `gemini` -> `openrouter-free` -> `deterministic`), cutting context bloat by up to 98%.
* **`reflect_memory(workspace_dir, topic, scope, min_confidence, limit)`**: Clusters and synthesizes related memories, beliefs, and heuristics into higher-order architectural takeaways and patterns without external database engines.
* **`read_scratchpad(memory_id, workspace_dir)`**: Reads an execution or terminal log offloaded to `.botex/scratchpad/<memory_id>.log`.

### Diagnostics & Utility
* **`get_outline(path, workspace_dir)`**: Returns a high-level symbol outline of a file without reading all lines.
* **`get_stats(period)`**: Generates token usage and cost reports from the local analytics ledger.
* **`clean_snapshots(max_age_days, max_total_mb)`**: Prunes old workspace backup snapshots.
* **`recommend_models(task_type, limit, include_free, provider, profile, tier)`**: Queries `/api/v1/models` with authenticated headers, classifies models into `high` / `standard` / `budget` tiers, filters for tool-calling support (`require_tools=true`) and interactive endpoints (excluding `:batch`), and ranks models by task aptitude and token cost. `include_free=true` admits `:free` variants.
* **`fetch_url(url, max_bytes)`**: Safe, caller-side URL fetching with strict host and size filters.

Readiness is not an MCP tool: run `botex health` for a local harness, or read the `ops-sentinel` brief on BoteX Cloud.

### Tethered Bots & Stewardship
* **`swarm_list_bots()`**: Lists registered Tethered Bots, active host leases, and brief metadata.
* **`bot_consult(bot_id, query)`**: Single-hop consult of a Tethered Bot — returns its brief and its active vault recall.
* **`ops_log_digest(window_minutes, service, min_status, path_prefix, contains, max_samples)`**: Returns a read-only, secret-masked live systemd journal digest (HTTP 4xx/5xx route counts, `/gate` auth counters, and recent tracebacks) without SSH.
* **`bot_report_activity(bot_id, scope_path, summary, fencing_token)`**: Acquires or refreshes a fenced activity lease for a bot on a scope.
* **`request_workspace_unfreeze(freeze_id, justification)`**: Asks the `ops-sentinel` to verify a frozen Edge workspace against its pre-mutation manifest and clear the freeze once the on-disk state matches.
* **`botex_report_violation(offender, violation_code, ...)`**: Records a verified peer rule violation in the isolated BlackBox ledger (never through `save_memory`).
* **`botex_get_rap_sheet(actor_agent, workspace_dir, window_days, limit)`**: Reads an agent's or workspace's BlackBox incident history before a review or delegation.

---

## Task Delegation & Parameters

`run_subagent` and `start_task` expose the exact same caller parameters, including `approval_policy`. Example payload:

```json
{
  "task": "Add email validation to auth/validators.py and cover it with unit tests",
  "files": ["auth/validators.py"],
  "workspace_dir": "./my-project",
  "profile": "coding"
}
```

### Key Parameters

| Parameter | Default | Description |
|---|---|---|
| `task` | *(required)* | Clear description of what needs to be implemented or fixed. |
| `files` | `[]` | List of primary target files to nudge the agent toward (target hints, not a security allowlist; `workspace_dir` is the hard boundary). |
| `workspace_dir` | `""` | Root directory the agent is restricted to. Empty = `engine.default_workspace` from config, else the server's current directory. For Remote SSE (`botex cloud`), `workspace_dir` is on the BoteX host. |
| `provider` | `""` | API provider from `botex.config.json` (`openrouter`, `nvidia`, `google`, `openrouter-free`, `ollama`, `groq`, `cloudflare`; empty = configured default or `BOTEX_PROVIDER`). |
| `model` | `""` | Explicit provider model ID; overrides `profile`. |
| `profile` | `""` | Model profile from `botex.config.json` (`default`, `coding`, `auto-beta`, `review`, `fast`). Empty = picked per mode via `engine.mode_profiles`. |
| `api_key` | `""` | Provider API key per-request (keep empty in examples; do not pass secrets in task or memory). |
| `mode` | `"edit"` | Capability preset: `readonly`, `edit`, `destructive`, `full`. `readonly` is hard read-only (no local write, delete/move, or exec; flags cannot widen it). |
| `recipe` | `""` | Specialized workflow persona (`planner`, `code-explorer`, `reviewer`, `security-reviewer`, `security-taint-hardener`, `build-resolver`, `tdd`, `architecture-adr`, `ui-craftsman`). |
| `max_turns` | `0` | Max tool-loop iterations (`0` uses `engine.max_turns`, 45 in the shipped config, overridable per mode via `engine.mode_max_turns`). |
| `max_tokens` | `0` | Per-turn completion cap (`0` = config value; reasoning models need ~8000+). |
| `max_duration_s` | `0` | Total wall-clock limit in seconds (`0` = config value). |
| `budget_limit_usd`| `-1` | Hard spend limit for this task (`-1` uses global config, `0` = unlimited). |
| `allow_destructive`| `false` | Explicit opt-in for `delete_file` and `move_file`. |
| `allow_exec` | `false` | Explicit opt-in for `run_command` (requires `exec.enabled: true` in config). |
| `allow_net` | `false` | Explicit opt-in for web access via `read_url`. |
| `net_allowed_hosts` | `[]` | Per-run host authorization for `read_url` (interacts with `net.policy`). |
| `net_allowed_urls` | `[]` | Per-run URL authorization; a trailing `/` authorizes that subtree. |
| `allow_non_zdr` | `false` | Per-run consent to relax the ZDR gate; required for `:free` models (provider may log/train on prompts). The result carries `zdr_enforced: false`. |
| `output_path` | `""` | File-output contract: enforce that this exact file must be written and non-empty for `DONE` status. Requires mutating mode (`edit`, `destructive`, `full`); MUST NOT be used with `readonly` (readonly reports in `summary`). |
| `approval_policy` | `"high_risk"` | Human-in-the-Loop policy: `none`, `high_risk`, `mutations`, `all_risky`. Shared by `run_subagent` and `start_task`. |
| `verify_command` | `""` | Verification command (e.g. `pytest tests/test_auth.py`) that must pass before completion. Requires `exec.enabled: true` and exec authorization. |

---

## Recipes & System Prompts

BoteX builds the API **System Prompt** dynamically for each run. It fuses a hardcoded operational core (tool rules, syntax validation checks, output formats) with an optional **Recipe** (a markdown file).
This means that providing a `--recipe <name>` (or the `"recipe": "<name>"` JSON parameter) acts as an injection mechanism for your custom System Prompts, giving the agent specialized personas or specific constraints.

Recipes live in the `botex/skills/recipes/` directory.

### Examples of custom System Prompts for Modding and Analysis

If you are using BoteX as an MCP Server to analyze game mods or reverse-engineer engine behavior, you can create custom recipes like `botex/skills/recipes/ue4.md` or `botex/skills/recipes/lua_audit.md`.

* **Unreal Engine 4 Modding (`--recipe ue4`)**
  ```text
  You are an expert C++ and UE4 Blueprint reverse engineer. Your primary goal is to identify memory leaks in object instantiation and unsafe cast operations. Always prioritize stability over performance optimizations. Adhere strictly to Epic Games naming conventions.
  ```

* **Security Audit (`--recipe lua_audit`)**
  ```text
  You are a strict security auditor analyzing game mods. Review this Lua codebase for potential sandbox escapes, arbitrary file read/write vulnerabilities, and networking exploits. Do not attempt to fix logic bugs; focus only on security vulnerabilities.
  ```

* **Code Refactoring & Optimization (`--recipe optimize`)**
  ```text
  You are an optimization expert. The target codebase runs in a heavily restricted environment. Identify inefficient loops, excessive global variable usage, and unnecessary memory allocations. Suggest changes using only standard libraries.
  ```

When provided, BoteX automatically appends your recipe to the system instructions before starting the LLM loop.

---

## Safety & Capability Modes

Permissions follow the principle of least privilege. Modes are presets over core capabilities:

| Mode | Allowed Operations | Typical Use Case |
|---|---|---|
| `readonly` | Outline inspection, ranged file reads, memory search. | Architecture reviews, exploratory passes. |
| `edit` *(default)* | Read tools + `apply_patch` + `create_file`. | Standard feature work and bug fixing. |
| `destructive` | Edit tools + `delete_file` + `move_file`. | Refactoring, renaming, file reorganizations. |
| `full` | Destructive tools + gated `run_command` execution. | Full autonomous loop (edit → test → fix). |

> [!NOTE]
> `readonly` and `chat` are hard read-only modes: no local writes, deletions, moves, or command execution. Capability flags cannot widen `readonly` to write or exec; `allow_net` adds only read-only network access (`read_url`). Chat is a separate CLI/REST interface (`botex chat`, `/api/chat`), not the normal task delegation API.
> Network access (`allow_net`) is **never** enabled by default in any preset. It must be explicitly enabled per request or configured via `net.allowed_hosts`.

### Command Execution (`run_command`) Safety

BoteX is **not a full OS sandbox**. When `allow_exec` is granted, processes run under the operator's account. However, BoteX guards execution with multiple layers:
1. **Disabled by default**: Requires `exec.enabled: true` in configuration.
2. **Binary allowlist**: Only pre-approved executables (`pytest`, `python`, `ruff`, `git`, etc.) can be called.
3. **Deny rules**: Blocks dangerous arguments (`python -c`, `git push`, `rm`, shell piping, network downloads).
4. **Isolated environment**: Executes directly (`shell=False`), workspace set as cwd, secret environment variables stripped, and execution timeouts strictly enforced.

### Human-in-the-Loop (HITL) Approvals

BoteX integrates an interactive approval manager for high-risk operations. Configure the policy in `botex.config.json` under `approval.policy`:
* `NONE`: Auto-approves operations permitted by the capability mode.
* `HIGH_RISK` *(default)*: Blocks destructive actions (`delete_file`, `move_file`) and shell execution (`run_command`) until an operator approves.
* `MUTATIONS`: Requires operator approval for any file modifications (`create_file`, `apply_patch`).
* `ALL_RISKY`: Intercepts all mutating tools and system execution commands.

In REPL mode, BoteX prompts for interactive confirmation. In Cloud Gateway mode, actions enter a pending approval queue and can be approved or rejected via REST API (`POST /api/approvals/{id}/decide`).

---

## Model Fallbacks & OpenRouter Live Routing

If a model refuses a task, burns its token limit without output, or hits provider rate limits, BoteX falls back to alternative models defined in `botex.config.json`:

```json
"model_fallbacks": {
  "default": ["z-ai/glm-4.6", "qwen/qwen3-coder", "deepseek/deepseek-v3.2"],
  "auto-beta": ["z-ai/glm-4.6", "qwen/qwen3-coder", "deepseek/deepseek-v3.2"],
  "coding": ["z-ai/glm-4.6", "qwen/qwen3-coder", "deepseek/deepseek-v3.2"],
  "review": ["moonshotai/kimi-k2", "deepseek/deepseek-v3.2", "qwen/qwen3-coder"],
  "fast": ["qwen/qwen3-coder", "deepseek/deepseek-v3.2", "z-ai/glm-4.6"]
}
```

BoteX uses two complementary failover layers:

1. **In-Payload OpenRouter Failovers (`extra_body.models`)**: Before sending the first turn to OpenRouter, BoteX runs each fallback candidate through all five safety gates (`Denylist`, `Decisions`, `ZDR`, `Price`, `Tools`) and passes up to three validated slugs in `extra_body["models"]`. If the primary endpoint is overloaded on the initial request, OpenRouter switches to the next validated model on the wire without an extra client round-trip. Meta-routers (`openrouter/auto`, `openrouter/pareto-code`, `openrouter/free`) are excluded from `models: [...]`, and once a run modifies any file (`files_touched`) or executes a command (`exec_ran`), BoteX strips `models` from subsequent turns so a different model never takes over a mutated workspace mid-task.
2. **Engine-Level Rollback & Retry**: If an attempt fails mid-run, **BoteX verifies that all partial file changes from the failed attempt were rolled back** before starting the next candidate model. A fallback model never inherits a dirty workspace.

Before a candidate can fail at all, a shared retry layer (`botex/providers/retry.py`, configured per provider via `providers.<name>.retry`) waits out *unbilled* transient rejections: HTTP 429 and connection errors (Google additionally retries 503 "overloaded"), honoring server wait hints (`Retry-After` header, `retryDelay`/`quotaResetDelay` body fields). Timeouts and other 5xx are never retried — the request may already have executed, so a retry could double-bill it — and daily-quota errors skip the wait entirely so the run falls back immediately. While the layer is enabled, SDK-internal retries are disabled (`max_retries=0`) so exactly one layer owns the backoff policy; setting `"retry": false` on a provider hands control back to the SDK. Config keys: `enabled` (default `true`), `max_waits` (2), `max_wait_s` (60.0), `base_delay_s` (1.0), `jitter_s` (1.5). A persistent 429 surfaces as `failure_kind: "provider_rate_limited"`, which is eligible for the `model_fallbacks` chain.

For OpenRouter runs, BoteX also sets `extra_body.provider` (`data_collection: "deny"` when ZDR is active, `require_parameters: true` when tools or `response_format` are present, `allow_fallbacks: true`, and `sort: "throughput"`), automatically stripping `reasoning` parameters for non-reasoning model slugs so `require_parameters: true` never triggers HTTP 404 rejections. On `DONE`, BoteX queries `GET /api/v1/generation?id=...` in parallel (with a short 404 retry) to record official billing (`total_cost`), queue latency (`queue_time_ms`), inference time (`generation_time_ms`), and prompt cache read/write tokens in `.agent_analytics.jsonl` and `.botex/memory/` task receipts.

---

## Self-Improvement Loop

BoteX feeds run telemetry back through deterministic checks. Across all layers, learning stays local and evidence-gated: promotion into live behavior requires verified confirmation counts or a human-reviewed PR.

### Telemetry & Attribution

`analytics.log_run` (`botex/providers/analytics.py`) appends every run to the append-only ledger `.agent_analytics.jsonl` (a legacy `.agent_analytics.json` is folded in once; monthly rollups rotate to `analytics-archive/`). Beyond cost/token/duration fields, each entry carries masked attribution fields when non-empty:

* `origin`, `recipe`, `routed_tier`, `taxonomy`: provenance and task class. `taxonomy` is assigned by `classify_task_taxonomy` (`botex/core/meta_harness.py`) into `bugfix`, `refactor`, `test`, `infra`, `analysis`, `feature`, or `general`; `routed_tier`/`routed_profile` appear when the opt-in `engine.task_size_routing` block assigns a tier profile.
* `applied_skills`, `applied_lessons`: the Skill Vault entries and meta-lesson ids actually injected into the run (max 8 each).
* `syntax_rejections`, `rollback_count`: contrastive quality counters.
* `shadow_recommended_model`: the Layer C advisory pick, when one exists.

Attribution strings are CR/LF-flattened, `mask_secrets`-masked, and capped at 64 characters, keeping a consistent ledger schema across runs.

### Contrastive Episodic Learning

When a task recovers after a failure, BoteX writes structured traces:

* **Contrastive handoffs**: `InFlightTaskState` (`botex/core/state.py`) keeps two bounded ring buffers (`syntax_rejections`, last 5 `{file, error}` pairs, and `rollback_reasons`, last 5), masked and capped at 200 chars per field. On model/provider fallback they ride the checkpoint into the next candidate's prompt ("Rejected Edits (do NOT repeat these)" plus rollback context), so a different model does not repeat the same mistakes.
* **Lesson extraction**: when a task recovers after a model failure, `extract_meta_lesson` (`botex/core/meta_harness.py`) persists a `kind="lesson"` note as `status="candidate"` with `confidence=0.4`, written resolution-first and tagged `path:<dir>` for the touched directories. The `is_infra_failure` gate keeps provider-side noise (rate limits, timeouts, quota/auth/budget/config errors, HTTP 429 text) out of the vault, so infrastructure failures never become lessons and never penalize confidence.
* **Bounded recall**: `get_relevant_meta_lessons` surfaces only `status="active"` lessons at `confidence >= 0.6`; lessons bound to matching `path:<dir>` prefixes rank ahead of generic taxonomy matches. `pack_lessons_within_budget` caps the injected block at 800 bytes via `ContextKnapsack`; overflow lessons are dropped rather than replaced by a pointer.
* **Deterministic feedback**: `update_lesson_confidence` (`botex/memory/memory.py`) nudges injected lesson ids with no LLM call: `+0.1` on `DONE` with zero rollbacks, `-0.15` on quality failures (any rollback, `VERIFICATION_FAILED`, `STAGNANT_ROLLBACK`, or `INCOMPLETE`), and never on infra failures or `ABORTED`. Confidence is clamped to [0, 1]; crossing below `0.2` marks the note `deprecated` with a Timeline audit line.
* **Curator promotion**: `CuratorService.promote_candidate_lessons` (step 6d of `botex/ops/curator/curator_service.py`) flips `candidate` -> `active` only when `confidence >= 0.8` **and** at least 2 distinct `DONE`, zero-rollback ledger runs cite the lesson in `applied_lessons`. `origin="human"`, `human-curated`, and `frozen` notes are never mutated. The opt-in `promote_to_global=True` additionally copies verified lessons into `scope="global"`, `project="swarm"`, skipping notes that contain secret patterns or duplicate existing swarm content.
* **API origin hardening**: `POST /api/memory` ignores the client-supplied `origin` field. Provenance comes from sanitized `X-Agent-Id`/`X-Host` headers (NFKC-folded, `[a-zA-Z0-9_.-]` allowlist, 32 chars per part); claims of reserved agents (`human`, `human-curated`, `operator`, `curator`) are rejected server-side.

### Layer B: PR-Only Skill Crystallization

`CuratorService.crystallize_skill_proposals` (step 6e) clusters recurring `active` lessons (`min_cluster_size >= 5` sharing a `path:` or domain tag, or untagged lessons with at least 2 co-occurring significant tokens) and drafts `learned-<taxonomy>-<topic>` `SKILL.md` + `recipe.md` proposals via `write_skill_proposal_draft` (`botex/skills/skills.py`).

Drafts land solely under `<workspace>/.botex/proposals/skills/` and `.botex/proposals/recipes/` after passing size (128 KB), secret (`mask_secrets`), prompt-injection (`has_injection_pattern`), and SkillSpector (`audit_skill_content`, `skills.audit.risk_threshold` = 30) gates. Frontmatter is stamped `proposal_only: true`, `author: botex-curator`, and records the audit verdict. Live `skills/` and `botex/skills/recipes/` are never touched; a human-reviewed PR is required to promote a draft.

### Layer C: Shadow Meta-Routing (Advisory Only)

`recommend_shadow_model` / `get_shadow_routing_advice` (`botex/providers/analytics.py`) score models per `(recipe, taxonomy)` bucket from the ledger once >= 10 matching samples exist: a smoothed success rate, a quality penalty from rollbacks and syntax rejections (capped at 0.25), and a small cost bonus where `_SHADOW_COST_FLOOR_USD` ($0.0001) keeps `:free` model costs finite. The engine evaluates the advice off the event loop (`asyncio.to_thread`), emits a `shadow_routing` event (`EventKind.SHADOW_ROUTING`) carrying `recommended_model`/`actual_model`/`diverged`/`sample_count`, and records `shadow_recommended_model` in the ledger. Guarantees: `shadow_only` / `actual_override: false`, `hard_banned_models` stays empty, and active routing is never overridden. Divergence data provides empirical evidence before changing live routing defaults.

---

## Free Models (Non-ZDR Opt-in)

ZDR is on by default and `:free` slugs are rejected pre-flight with `ZDR_VIOLATION`. Operators without a paid subscription (or anyone who accepts that free endpoints may log/train on prompts) can opt in two ways; both leave an audit trail (`zdr_enforced: false` in the result and a stderr warning):

```bash
# Persistent: switch to the bundled free-tier provider preset
# (all profiles resolve to tool-capable :free models)
botex config provider openrouter-free          # or BOTEX_PROVIDER=openrouter-free

# or relax ZDR on the current provider (keeps paid models, widens routing)
botex config zdr off                            # 'on' restores enforcement

# Per-run only, no config change:
botex run "task" --provider openrouter-free
botex run "task" --model qwen/qwen3.8-27b:free --allow-non-zdr
```

```json
{"task": "...", "provider": "openrouter-free"}
{"task": "...", "model": "qwen/qwen3.8-27b:free", "allow_non_zdr": true}
```

> [!NOTE]
> `:free` variants also require the OpenRouter **account-level** free-model opt-in (privacy settings); without it requests surface as `provider_policy_denied`. Free models carry per-day rate limits. The `model_fallbacks` chains in the preset stay entirely on `:free` slugs.

---

## Configuration

Settings are resolved hierarchically (lowest to highest priority):
1. `botex.config.json`: committed defaults (provider profiles, engine limits, security lists).
2. `botex.config.local.json`: machine-local overrides (**gitignored**; place custom keys or limits here).
3. `BOTEX_*` environment variables.

Config files are re-read automatically when they change (file `mtime` check on every access), so edits to `botex.config.local.json` - manual or via `botex config ...` - take effect on the next call, including in a running MCP server; no restart is needed. Environment variables are read from the server process environment, so changing them requires a restart.

Example `botex.config.local.json`:

```json
{
  "engine": {
    "budget_limit_usd": 1.0,
    "max_turns": 20,
    "default_workspace": "C:/projects/my-project"
  },
  "pricing": {
    "max_input_per_mtok": 3.0,
    "max_output_per_mtok": 6.0
  }
}
```

---

## Standalone CLI & REPL

BoteX can be run directly from your terminal without any MCP client:

### Interactive REPL

```bash
botex repl -w ./my-project --profile coding
```
*Prompts for `[y/N]` confirmation whenever the agent wants to delete or move files.*

The startup banner shows the resolved absolute workspace and where it came from (`explicit`, `default_workspace` or `cwd`), and warns when it is the BoteX repository itself. Inside the REPL, `workspace` (or `cd`) prints the current workspace, and `workspace <DIR>` / `cd <DIR>` switches the target project for the rest of the session (relative paths are resolved against the current workspace; the directory must exist).

Set a persistent default so that running `botex` without `-w` never targets the harness itself:

```bash
botex config workspace C:/projects/my-project   # writes engine.default_workspace
botex config workspace none                      # clear it (falls back to cwd)
```

Workspace resolution: explicit `-w` / `workspace_dir` > `engine.default_workspace` > current directory. `BOTEX_DEFAULT_WORKSPACE` overrides the config value.

### Headless One-Shot Tasks

```bash
# Run a specific task
botex run "Add --verbose flag to cli.py" -w ./my-project --profile coding

# Fix a bug with a tight turn budget
botex run "Fix the failing auth test" --files tests/test_auth.py --max-turns 15

# Refactoring with destructive permissions
botex run "Clean up legacy modules" -w ./my-project --allow-destructive
```

### Conversational Chat Mode

Multi-turn discussion with token streaming, read-only tools, and automatic context pruning:

```bash
# Start interactive chat in the terminal
botex chat --model openrouter/auto

# With a custom system prompt and temperature
botex chat --system "Focus on security analysis" --temp 0.2
```
*In-chat commands: `/clear` (reset session), `/history` (review transcript), `/help`, `/exit`.*

### Cloud Gateway & Remote MCP (FastAPI)

Run BoteX as a background cloud daemon with SSE transport, WebSocket chat, and REST endpoints:

```bash
# Start cloud server on default port 8000
botex cloud --host 0.0.0.0 --port 8000
```
*Zero-Friction Local mode runs unauthenticated when no access token is configured. Set `BOTEX_ACCESS_TOKEN` in `.env` to enforce Bearer token verification on all protected endpoints; set `BOTEX_AGENT_TOKEN` separately to hand out agent-scoped credentials that cannot reach operator endpoints. The PWA shell is served through the `/gate` page, which exchanges the operator token for a signed `botex_gate` cookie.*

REST surface (all under `/api/`): `health`, `auth/gate`, `wallet`, `key/status`, `analytics` (+`POST analytics/digest`), `models`, `models/recommended`, `recipes`, `skills` (+`/{name}`), `tasks` (+`/{id}`, `/{id}/cancel`, `/{id}/events` SSE), `approvals` (+`/{id}/decide`), `memory` (+`/graph`, `/backlinks`, `/canvas`, `/projects`), `curator/status`, `curator/run`, `learning/status`, `backlog` (+`/{item_id}`), `truth-proposals` (+`/stats`, `/{id}/decide`), `rate_limits`, `chat` (+`/abort`, `/sessions`, `/sessions/{id}`, `/sessions/{id}/save_to_memory`), `bots` (+`/{slug}`, `/{slug}/brief`, `/{slug}/brief/refresh`, `/{slug}/pause`, `/{slug}/resume`), `swarm` (`/orders` +`/reconcile`, `/{id}`, `/{id}/dispatch`, `/{id}/triage`, `/{id}/fence`, `/{id}/pause`, `/{id}/resume`, `/{id}/cancel`; `/channels` +`/{id}/messages`; `/leases/renew`; `/watch/policy`), `edge` (`/tokens` +`/upgrade`, `/{jti}`, `/devices`, `/hosts/{id}/harnesses`, `/hosts/{id}/workspaces`, `/freezes` +`/{id}/unfreeze`, `/delegate`), `plugins` (+`POST /resolve`), `vision/inspect`, plus WebSocket `/api/chat/ws` and `/api/edge/ws`. `/api/health` answers without authentication only for direct loopback probes (no proxy forwarding headers); behind a reverse proxy it requires an operator session. All other `/api/*` routes require Bearer authentication.

### Maintenance & Observability

```bash
botex health               # Verify API keys, provider connectivity, and model pricing
botex wallet               # Check OpenRouter balance, key limits, and daily query caps
botex config               # Inspect or modify local configuration defaults
botex --stats              # View weekly token consumption and spend per model
botex --stats --month      # Monthly cost report
botex --history <task_id>  # Inspect exact prompts, tool calls, and diffs for a run
botex --snapshots          # Check disk usage of backup snapshots
botex --clean-snapshots    # Prune old snapshot backups
botex models [--refresh]   # List configured provider models (refresh catalog)
botex memory <sub>         # Memory vault CLI (save, search, list, ...)
botex serve                # Force MCP stdio server mode explicitly
```

---

## Project Structure

```
server.py              MCP server entry point & CLI dispatcher
bin/                   Zero-install launchers (`botex.cmd`, `botex.sh`, `botex-edge.*`)
pyproject.toml         Package configuration (exposes the `botex` and `botex-mcp-bridge` commands)
requirements.txt       Runtime dependencies (loose ">=" floor for dev/CI installs)
requirements.lock      Pinned, hashed deploy lockfile — regenerate via
                       `uv pip compile --generate-hashes pyproject.toml --universal --python-version 3.13 -o requirements.lock`
botex.config.json      Committed defaults (providers, engine limits, exec/net policy)
AGENTS.md              Operational rulebook for AI agents working on this repo
ROADMAP.md             Deferred features & technical rationale
botex/                 Domain subpackages (legacy flat imports like `botex.engine`
                       still resolve via the alias graft in `botex/__init__.py`;
                       see docs/IMPORT_MAP.md)
  core/
    engine.py            Autonomous execution loop, 5-gate in-payload failovers,
                         in-flight checkpointing, provider fallbacks & rollback triggers
    state.py             InFlightTaskState checkpoints + contrastive ring buffers
    contracts.py         Task completion verification & status taxonomy
    events.py            Engine event emitter taxonomy (EventKind)
    capabilities.py      Permission presets & agency middleware
    approval.py          Human-in-the-loop approval manager
    context_guard.py     Context compaction & verification output pruning
    context_inclusion.py Deterministic swarm context relay (ContextKnapsack)
    meta_harness.py      Task taxonomy, episodic lesson extraction/recall,
                         infra-failure gate, lesson budget packing
    tool_executor.py     One executor contract for local runs and Edge bridges
    swarm_store.py       Versioned SQLite store: bots, leases, channels, work orders,
                         workspace freezes
    bot_router.py        Deterministic bot work-order triage & harness selection
    work_orders.py       WorkOrder supervisor, policy & cost ledger
    device_tokens.py     Hashed per-device Edge tokens & revocation
    blackbox.py          Isolated peer-review penal ledger
    tracing.py           OTel-style span helpers
  edge/                 Outbound WSS Edge Bridge: runner.py (tunnel, daemon, file
                        hash probe), host_os_driver.py, verify_gate.py, adapters.py,
                        credentials.py, delegation.py, workspaces.py
  providers/
    providers.py         Provider registry & adapters + request normalizer
    analytics.py         Cost/token ledger, run attribution, shadow meta-routing
    benchmarks.py        recommend_models & task-tier estimation
    catalog.py           Dynamic model catalog with TTL caching
    denylist.py          Hierarchical model denylist (exact/glob/regex)
    pricing.py           Live model price guardrail
    rate_limiter.py      Token-bucket RPM/TPM limiter & cooldowns
    retry.py             Shared transient-failure backoff & circuit breaker
    wallet.py            Credit balance & key budget status
    http_pool.py         Pooled httpx clients
    prompt_cache.py      Prompt-cache policy gating
    dynamic_candidates.py  Opt-in catalog-backed candidate model tails
    incident_probe.py    Redacted provider incident records
  tools/
    file_tools.py        Outline-first reads, create/move/delete
    patch_engine.py      Fuzzy patching, in-memory syntax checks & snapshots
    exec_tools.py        run_command policy & argument filtering
    net_tools.py         SSRF-safe read_url / fetch_url
    security.py          Path traversal defense, secret masking & .gitignore
    vision.py            Vision input triage
  memory/
    memory.py            Two-tier Memory Vault, wikilink graph, lifecycle
                         statuses & confidence, scratchpad offload
    curator.py           Facade re-exporting botex.ops.curator service API
    embeddings.py        Local embedding helpers for memory/graph features
    obsidian.py          Obsidian PKM vault export & _GRAPH_INDEX.md
    truth_proposals.py   HITL review queue for Curator compiled-truth synthesis
    worker_bridge.py     Read-only vault bridge for BoteX workers
  ops/
    curator/             Nightly Knowledge-Graph curator (CuratorService):
                         lesson promotion, PR-only skill crystallization into
                         .botex/proposals/, recall cascade, Telegram dispatch
    ops_sentinel.py      Read-only Tethered Bot for Cloud & provider health
    maintenance.py       Maintenance jobs (WAL checkpoints, index sync)
    migrate_projects.py  Vault migration tooling
  skills/
    skills.py            Server-side Skill Vault, safe install/update, L0 triage
                         & PR-only write_skill_proposal_draft
    skillspector_gate.py SkillSpector pre-flight audit gate
    recipes.py           Recipe loader & system-prompt injection
    recipes/             Bundled persona prompts (planner, reviewer, tdd,
                         code-explorer, build-resolver, security-reviewer,
                         security-taint-hardener, architecture-adr, ui-craftsman,
                         plans-status-synthesis)
    bundled/             Packaged copy of the caller skill (kept identical by tests)
  server/
    server_cloud.py      FastAPI Cloud Gateway, Remote MCP SSE/HTTP, REST API,
                         operator/agent auth & memory-origin hardening
    pwa_gate.py          Signed-cookie gate for the PWA static bundle
    task_store.py        Persistent task registry restore
    chat.py              Conversational chat sessions & read-only sandbox
    config.py            Layered config loader & workspace containment
    plugins.py           ZeroTrust subprocess plugin runner
    i18n.py / ui.py      CLI localization & ANSI styling
  mcp_bridge/           MCP client bridge: pooled SSE sessions + /mcp/http read path
  voice/                Windows 11 voice assistant (`botex ears`)
web/                   Vue 3 + Vite + Pinia + Tailwind CSS PWA frontend (+ Vitest suite)
skills/                Caller-side SKILL.md packs (botex, architecture-planner, ...)
tests/                 Test suite (140+ files; see docs/REPO_MAP.md for the
                       module→test map)
deploy/oracle-vps/     systemd units & one-click installer for Oracle A1.Flex ARM64
docs/
  TUTORIAL.md          Architecture deep dive and technical walkthrough
  REPO_MAP.md          Auto-generated module, symbol and test map (CI-verified)
  IMPORT_MAP.md        Canonical vs legacy import paths (v2.1.0 modularization)
  EDGE_BRIDGE.md       Edge Bridge & daemon operations
  MCP_BRIDGE.md        MCP client bridge (`botex mcp-bridge`)
  TELEGRAM_NOTIFICATIONS.md  Curator alert setup guide
```

---

## Testing

Run the full local test suite (no API key required):

```bash
python -m pytest tests/
```

All unit, approval, chat, memory, and cloud gateway tests run hermetically in offline mode.

---

## License & Trademark

BoteX is licensed under the **Apache License 2.0**. See [LICENSE](LICENSE) for details. Derivative works must retain attribution notices as specified in [NOTICE](NOTICE).

**The BoteX name and logo are trademarks of Jakub Grzesiak** ([jg-webtech.pl](https://jg-webtech.pl)). You are free to fork and modify the code under Apache-2.0, but forks or derived distributions should not use the name "BoteX" or suggest official endorsement without prior written consent.
