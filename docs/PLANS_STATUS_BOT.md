# Plans Status Synthesis Bot (On-Demand Runbook)

## Purpose

Maintains a single concise synthesis of `plans/` and `advisor-plans/` so agents do not burn context reading 100+ plan files. Executed on demand as a read-only `WorkOrder` from the PWA (no cron required for intermittent hosts).

## Skill & Recipe Location

- Public skill: `skills/plans-status-synthesis/SKILL.md` (loaded from `get_skills_dir()`, which resolves to `<repo>/skills` on both workstation and VPS).
- Execution recipe: `botex/skills/recipes/plans-status-synthesis.md`.

## WorkOrder Prompt

Always keep the `@plans-status-synthesis` mention so skill triage deterministically selects it (+100 exact-mention score):

```text
@plans-status-synthesis Produce an updated plans status synthesis for this workspace. Read-only on plans/ and advisor-plans/; return the <=40-line synthesis starting with "As of <UTC date>, repo HEAD <short sha>:" as the WorkOrder result.
```

## How to Run

1. Open **PWA -> Tasks** and create a new `WorkOrder`:
   - **Workspace:** this repository (`ai-harness`)
   - **Harness:** `botex`
   - **Capability / Mode:** `readonly` (strictly read-only; zero file mutations)
   - **Budget:** small
   - **Prompt:** paste the exact prompt above
2. Click **Dispatch**. If the host is offline, enable auto-redispatch (`QUEUED` -> auto-dispatch on reconnect, shipped in Plan 067) or press **Dispatch** once the host reconnects.
3. Optional vault persistence: because `save_memory` is an orchestrator MCP tool (not a `readonly` worker tool), an orchestrator or operator may save the returned synthesis via `save_memory(scope="global", project="swarm", title="plans-status-synthesis", tags=["plans-status"])`, overwriting the previous note.

## How Agents Consume It

- From Memory Vault (when persisted):
  `recall_memory(query="plans status synthesis", scope="global", project="swarm", workspace_dir="")`
- Or directly from the latest completed `WorkOrder` result in the PWA / `WorkOrder` API.

## Freshness Rule

Every synthesis starts with `As of <UTC date>, repo HEAD <short sha>:`. If the note is older than **7 days** or `HEAD` has moved materially since `<short sha>`, ask the operator to dispatch a fresh run rather than trusting stale status.
