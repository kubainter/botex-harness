# Plan 002: Memory Vault upgrades — vetted subset of the external vault-curate / swarmvault audit

> **Executor instructions**: This is a CONSOLIDATED pre-council plan with 3
> workstreams (WS1–WS3). The agent council may split it into per-workstream
> executor plans; if executing directly, treat each WS as an independent unit
> with its own verification gates. Run the drift check first. If any STOP
> condition hits, stop and report — do not improvise.
>
> **Drift check (run first)**: `git diff --stat 032ec2a..HEAD -- botex/memory/memory.py botex/server/server_cloud.py botex/ops/curator/curator_service.py web/src/components/memory/ web/src/api/ web/src/stores/memory.ts`
> If these files changed since 2026-12-02, re-verify every "Current state"
> excerpt against live code before proceeding.

## Status

- **Priority**: P2 (WS2) / P3 (WS1, WS3)
- **Effort**: S (WS1) / S–M (WS2) / M (WS3)
- **Risk**: LOW–MED — WS3 touches the nightly curator pipeline; all changes are additive fields, no behavior change to linking/truth application
- **Depends on**: none hard. WS3 sub-steps are internally ordered (3a → 3b → 3c). WS1/WS2 are independent of WS3 and of each other.
- **Category**: direction / dx
- **Planned at**: commit `032ec2a`, 2026-12-02

## Why this matters — and what was deliberately rejected

An external audit document compared two reference projects
(`notoriouslab/vault-curate`, an Obsidian PKM plugin, and
`swarmclawai/swarmvault`, an agent knowledge compiler) against BoteX Memory
Vault & Curator and proposed six borrowable mechanisms. This plan is the
**vetted subset**: every recommendation was checked against the live code at
`032ec2a` first. Roughly half the audit describes capabilities BoteX already
shipped (graph readability PRs #149–#156) or problems BoteX does not have
(no similarity-edge fan-out). Implementing the rejected half would duplicate
merged work or add dead machinery.

| Audit recommendation | Verified reality at `032ec2a` | Verdict |
|---|---|---|
| Louvain communities + god-node sizing + "hide orphans" in PWA graph | **Already shipped.** `web/src/components/memory/graph/clusters.ts` runs `graphology-communities-louvain` client-side with canonical-domain mapping; `MemoryGraphView.vue` has `hideOrphans`/`hidePeriphery`/`hideReceipts`/`hideDeprecated` refs, the first three `ref(true)` by default; hub labels, cluster-aware FA2 layout, 1-hop ego focus, compiled-truth diamonds all merged (plans 072–075, PRs #149–#156). | REJECTED — done |
| `similarityEdgeCap` + `similarityIdfFloor` for graph edges | BoteX graph edges are **explicit typed edges only** (`memories_edges`, kinds like `wikilink`) — there is no similarity-edge generator, hence no clique fan-out to cap. | REJECTED — N/A |
| Strip Markdown templates before embedding/reranker comparison | Frontmatter is already stripped before indexing (`_parse_frontmatter` → `body`); the dormant `botex/memory/embeddings.py` is not in the retrieval path; the reranker/basal tier is **FROZEN after VPS poligon NO-GO** (plan 077, `mem_4dacc457`). Curator link recommendations compare title/tags metadata, not bodies. | REJECTED — N/A / frozen dep |
| "3-torowa fuzja RRF" retrieval gap | `search_memory` already fuses FTS5-bm25 candidates with 1-hop wikilink-graph spreading activation via `reciprocal_rank_fusion` (`memory.py:1403-1417`). | REJECTED — already exists |
| Match-positioned excerpt instead of whole-note returns | `search_memory` already returns `preview` (currently `body[:240]`) + `content` per result (`memory.py:1374,1394-1395`). The remaining gap is that `preview` is a fixed head-window, not positioned at the match. | KEPT (WS1, narrowed) |
| Purple-edge staging / review queue for suggested links | Curator auto-applies `recommended_links` nightly (`botex-curator.sh` → `--apply-links --apply-truth`, `DEFAULT_MAX_LINKS_PER_RUN = 50`, gates: same-project or cross-project decision/lesson conf≥0.8, append-only `## Related`). `truth_proposals.py` proves the HITL-queue pattern. But recommendations are **not surfaced** anywhere when produced — `status.json` carries counts only. | KEPT (WS3a, narrowed to surfacing — no new queue/table) |
| Hot/Cold rediscovery vs. current focus | Staleness lifecycle exists (plan 073: `deprecated`/`superseded_by`, `tag_taxonomy.py`); `find_graph_health` already returns `all_nodes` with `mtime`/`tags`/`project`/`status`. No "stale-but-relevant" surfacing exists. | KEPT (WS3c, deterministic digest — no embeddings) |
| `graph diff` after nightly run | `status.json` holds only the latest run; per-run records in `.botex/curator/runs/<run_id>.json` have no delta vs. previous. | KEPT (WS3b, ~30 lines) |
| Obsidian `.canvas` export | Nothing exports canvas; the only `canvas` hits in `web/` are the HTML element. Vault notes are already Obsidian-compatible Markdown + `[[wikilinks]]`. | KEPT (WS2) |
| Widest-path ($\min w(e)$) between distant notes | Graph edges are unweighted explicit links; "semantic path" degenerates to graph distance. No demonstrated need; `get_backlinks` MCP tool exists. A `find_graph_path` BFS tool can be added later in ~40 lines if wanted. | DEFERRED — do not build now |
| `contextTokensNaive` vs `GraphGuided` benchmark | There is no naive-vs-guided retrieval choice in the product — `recall_memory`/briefings ARE the path; `.agent_analytics.jsonl` already records per-run tokens. A benchmark would measure a comparison that doesn't exist. | REJECTED — low value |

**Net effect**: 3 workstreams, ~300–400 lines total including tests. Everything
is additive; nothing changes linking behavior, truth application, retrieval
ranking, or the frozen reranker/basal tier.

## Current state (verified excerpts)

- `botex/server/server_cloud.py`
  - `from botex.memory import (_get_index_db, _resolve_scope_dirs, delete_memory, find_graph_health, get_backlinks, list_memories, list_memory_projects, read_memory, save_memory, search_memory)` — lines 140–151. The `botex/__init__.py` alias graft maps `botex.memory` → `botex.memory.memory`, so private helpers are importable the same way: `_sanitize_fts_query` (`memory.py:748`), `_is_ledger_node` (`memory.py:1967`), `_RECALL_STOP_TOKENS` (`memory.py:107`). No `__init__.py` change needed.
  - `_read_vault_graph(mem_dir, sc)` lines 4788–4827: returns `(nodes: Dict[id→{id,title,kind,tags,status,compiled_truth,timestamp,project,scope,in_degree,out_degree}], edges: List[{source,target,kind}])` from `index.db` (`memories_meta` + `memories_edges`). Read-only, raises on unreadable index.
  - `_fetch_memory_graph_sync(ws, scope)` lines 4846–4898: resolves scope dirs via `_resolve_scope_dirs`, merges per-dir graphs, computes degrees, attaches `find_graph_health` payload.
  - `GET /api/memory/graph` lines 4901–4909: `async def get_memory_graph(scope: str = Query(default="all"), workspace_dir: str = Query(default="."))` → `await asyncio.to_thread(_fetch_memory_graph_sync, ws, scope)` → `botex_server.mask_secrets_recursive(res)`. **Mirror this exact pattern for WS2.**
- `botex/memory/memory.py`
  - `search_memory` lines 1085–1426. Result assembly at 1373–1399: `preview = body[:240] + ("…" if len(body) > 240 else "")` (line 1374), then `results.append({... "preview": preview, "content": body, ...})`. Query tokens are derived per-file inside the admission gate at line 1357: `q_tokens = [tok for tok in re.findall(r"[\w]+", q_lower) if tok]`.
  - FTS5 schema (`memories_fts`): columns `id UNINDEXED, title, content, tags, kind`, `tokenize='unicode61'` — `snippet()` is available if ever needed, but WS1 uses a pure-Python window instead (works for the disk-scan fallback path too).
  - `_sanitize_fts_query(q)` line 748: OR-match prefix tokens, e.g. `"tok"*`.
- `botex/ops/curator/curator_service.py`
  - `_compute_deterministic_recommendations` line 233: tag/topic matcher producing `recommended_links` (max 2 per orphan, same-project precedence).
  - `_apply_recommended_links` lines 553–619: consumes recommendations, gates (ledger-node exclusion via `memory._is_ledger_node`, same-project or cross-project decision/lesson conf≥0.8, existing-edge dedupe via `seen_edges`), appends `- [[target]] — rationale` to `## Related` via `memory.patch_memory_section`. Returns `{"applied": int, "skipped": int, "applied_links": [...]}` — **no per-rec outcome detail today**.
  - Run pipeline: `apply_links` gate at line 2804; link application 2814–2823; `analysis` dict (incl. `recommended_links`) persisted into `run_record` at `.botex/curator/runs/<run_id>.json` (line 2938–2950).
  - `status_payload` written to `.botex/curator/status.json` at lines 2952–2984 — already carries `total_nodes`, `total_edges`, `orphan_count`, `broken_count`, `links_applied`, `taxonomy_stats`, `staleness_stats`. Previous status is read earlier (~line 772) for staleness checks — reuse that read for WS3b.
  - `DEFAULT_MAX_LINKS_PER_RUN = 50` (grep `DEFAULT_MAX_LINKS_PER_RUN`).
  - Nightly invocation: `deploy/oracle-vps/botex-curator.sh` runs `python -m botex.ops.curator.curator_service --scope all --window-end 05:30 --apply-links --apply-truth`; CLI `--apply-links` defaults `True` (argparse ~line 3180s).
  - `get_curator_status(workspace_dir)` line 3061 → `GET /api/curator/status` (`server_cloud.py:4935–4944`) — status.json is already API/PWA-visible; new fields surface automatically.
  - `_has_temp_handoff_tag(node)` line 229 and `memory._is_ledger_node(node)` exist for excluding non-semantic nodes from digests.
- `botex/memory/truth_proposals.py` — the HITL precedent: `truth_proposals` SQLite table (pending/accepted/rejected/auto), dedupe unique index, accept/reject gating auto-apply re-earn. **WS3 deliberately does NOT clone this** — surfacing recommendations in status/run records is enough for v1; a full proposal queue is a separate future plan if suggest-mode proves useful.
- `web/` conventions:
  - API calls go through `web/src/api/client.ts` (`api.getMemory`, `api.getMemoryGraph`-style methods); store `web/src/stores/memory.ts` holds `graphNodes/graphEdges/graphHealth`, `curatorStatus`.
  - **No internal surface in client code** (AGENTS.md §3.3 HARD RULE): UI copy/placeholders stay generic; error state uses typed sentinels (`graphError = 'GRAPH_UNAVAILABLE'`), never raw server strings. New UI strings go through `web/src/i18n.ts` (see existing `memory.graph.*` keys).
  - Build verify: `npm --prefix web run build` (exit 0, zero TS errors) — this is what the last delegated run used.
- Repo conventions (AGENTS.md): pytest via `BOTEX_DISABLE_DOTENV=1 PYTHONPATH=. python -m pytest tests/…`; `ruff check .` + `ruff format --check .` on repo root; `python scripts/gen_repo_map.py --check` is CI-enforced after adding public symbols/cross-module imports/test files (WS1/WS2/WS3 add private helpers + one endpoint — run the generator if check fails); comments only for non-obvious why; single change path `local → PR → main → deploy`.

## Commands you will need

| Purpose | Command | Expected |
|---|---|---|
| Targeted tests | `BOTEX_DISABLE_DOTENV=1 PYTHONPATH=. python -m pytest tests/test_server_cloud.py tests/test_memory_v2.py tests/test_curator.py -x -q` | all pass |
| WS3 curator tests | `BOTEX_DISABLE_DOTENV=1 PYTHONPATH=. python -m pytest tests/test_curator_f7.py tests/test_curator.py -x -q` | all pass |
| Lint | `ruff check .` | exit 0 |
| Format | `ruff format --check .` | exit 0 |
| Repo map | `python scripts/gen_repo_map.py --check` | exit 0 (run `python scripts/gen_repo_map.py` first if it fails) |
| PWA build (WS2 only) | `npm --prefix web run build` | exit 0, zero TS errors |

## Scope

**In scope**:
- `botex/memory/memory.py` (WS1 only — `search_memory` preview window)
- `botex/memory/__init__.py` — NOT needed: the alias graft already exposes `botex.memory.memory` names via `from botex.memory import …` (verified: `_get_index_db`, `_resolve_scope_dirs` are imported this way at server_cloud.py:140-151).
- `botex/server/server_cloud.py` (WS2 — new endpoint beside `/api/memory/graph`)
- `botex/ops/curator/curator_service.py` (WS3 — helpers + status_payload/run_record fields)
- `tests/test_server_cloud.py`, `tests/test_memory_v2.py` or `tests/test_memory_twotier.py` (WS1/WS2 tests)
- `tests/test_curator.py` or `tests/test_curator_f7.py` (WS3 tests)
- `web/src/api/client.ts`, `web/src/api/types.ts`, `web/src/stores/memory.ts`, `web/src/components/memory/MemoryGraphView.vue`, `web/src/i18n.ts` (WS2 PWA button — follow existing patterns exactly)
- `docs/REPO_MAP.md` via `python scripts/gen_repo_map.py` if CI check requires

**Out of scope** (do NOT touch, even though they look related):
- `botex/memory/embeddings.py` — dormant by design; wiring it into retrieval is the frozen plan-077 decision, not this plan.
- Any reranker/basal/`/v1/rerank`/`/v1/systemone` code — FROZEN (plan 077, poligon NO-GO `mem_4dacc457`).
- `botex/memory/truth_proposals.py` schema/behavior — HITL queue stays as-is; WS3 only surfaces data already produced.
- `_apply_recommended_links` gating logic (project/confidence/ledger rules) — WS3a adds outcome reporting, never loosens gates.
- `clusters.ts`, `SigmaViewport.vue` graph rendering — Louvain/filters/hub-labels already shipped; no changes.
- `deploy/oracle-vps/*` — no VPS changes; WS3 fields ride the existing nightly `--apply-links --apply-truth` invocation.
- `.botex/`, `.env*`, analytics ledgers — runtime state, never edited.

## Git workflow

- Branch: `advisor/002-memory-vault-upgrades` (or repo convention `feat/…` — recent graph work used `feat/075-memory-graph-2d-readability`-style names).
- Commit style from `git log`: `feat(memory): …`, `feat(web): …`, `fix(pwa): …` — short imperative titles ≤50 chars, details after blank line.
- One commit per workstream is fine. Do NOT push or open a PR unless the operator instructed it.

## Workstreams

### WS1 (P3, S): Match-centered `preview` in `search_memory`

**Problem**: `preview` is always `body[:240]` — for templated vault notes the
first 240 chars are often boilerplate (`## Summary` headers, frontmatter
residue), so list views and agents can't see *why* a note matched without
reading `content`.

**Change** (`botex/memory/memory.py`, inside `search_memory` result assembly,
currently line ~1374):

- When `q_lower` is non-empty, compute the earliest case-insensitive
  word-boundary position of any query token inside `body`. Window:
  `start = max(0, pos - 80)`, `end = min(len(body), pos + 160)`; preview =
  `("…" if start > 0 else "") + body[start:end].strip() + ("…" if end < len(body) else "")`.
- Query tokens: reuse the same `re.findall(r"[\w]+", q_lower)` tokenization the
  admission gate uses (line ~1357). Skip tokens shorter than 3 chars and the
  stop-token set already defined for the gate (`_RECALL_STOP_TOKENS`) to avoid
  anchoring on "the"/"and".
- Fallback (no token found in body, or empty query): keep today's
  `body[:240] + ("…" if len(body) > 240 else "")` behavior — **byte-identical**
  output for non-query searches.
- Do NOT change `content`, ranking, filters, or the FTS query. Preview stays a
  plain string; no new result fields (keeps MCP JSON schema stable).

**Verify**: `BOTEX_DISABLE_DOTENV=1 PYTHONPATH=. python -m pytest tests/test_memory_v2.py tests/test_memory_twotier.py -x -q` → all pass. Then a quick manual check via python REPL or a new test (see Test plan).

### WS2 (P2, S–M): `GET /api/memory/canvas` — Obsidian JSON Canvas export

**Problem**: The PWA graph shows the whole vault (hundreds of nodes) but there
is no way to take a *working surface* of one note's neighborhood into Obsidian,
where the vault's Markdown + `[[wikilinks]]` already live. vault-curate's core
idea — generate an editable `.canvas` artifact instead of another live graph
pane — ports cleanly because BoteX edges are already explicit links.

**Backend** (`botex/server/server_cloud.py`, directly after
`get_memory_graph` ~line 4909):

- `@app.get("/api/memory/canvas")` with params `memory_id: str = Query(...)`,
  `scope: str = Query(default="all")`, `workspace_dir: str = Query(default=".")`.
- Sync worker `_fetch_memory_canvas_sync(ws, scope, memory_id)` run via
  `asyncio.to_thread`, result through `botex_server.mask_secrets_recursive` —
  identical shape to `_fetch_memory_graph_sync`.
- Steps inside the worker:
  1. `search_dirs = _resolve_scope_dirs(ws, scope)`; for each existing dir call
     `_read_vault_graph(mem_dir, sc)`; merge nodes/edges exactly like
     `_fetch_memory_graph_sync` (skip+log unreadable indexes the same way —
     reuse `_is_unreadable_index_error`).
  2. Center node = `memory_id` in merged nodes; if absent →
     `{"ok": False, "error": "memory_not_found"}` (HTTP 200 with ok:false —
     match how other memory endpoints report misses; check `get_memory_backlinks_endpoint`
     error style and mirror it).
  3. **Hard neighbors**: edges where `source == memory_id` or `target ==
     memory_id`; other endpoint becomes a node. Compute in/out degrees from the
     merged edge list first (same loop as `_fetch_memory_graph_sync`
     lines 4877–4882 — `_read_vault_graph` returns zeroed degrees), then cap at
     12 (highest degree first, then id for determinism).
  4. **Suggested neighbors** (the "purple edges" analog — deterministic, no
     reranker): build an FTS5 query from the center's `title` + up to 5 tags
     via `_sanitize_fts_query` (import it alongside the existing
     `from botex.memory import (…)` block — the graft resolves it);
     run `SELECT id, rank FROM memories_fts WHERE
     memories_fts MATCH ? ORDER BY rank LIMIT 20` per index db; drop hits that
     are the center, already hard neighbors, ledger nodes
     (`_is_ledger_node`, same import), or `status != "active"`; take top 6 as
     suggestions.
  5. **Layout** (deterministic — no randomness, stable diffs): center at
     `(0, 0)`; hard neighbors on ring radius 280, suggested on ring radius 460,
     angles evenly spaced starting at -90°. Node size 280×140 (text) —
     suggested-neighbor nodes 260×120.
  6. **JSON Canvas 1.0 doc**: `{"nodes": [...], "edges": [...]}`.
     - Center + hard neighbors: `"type": "text"`, text =
       `### {title}\n**kind:** {kind} · **status:** {status} · **project:** {project or "—"}`
       (escape nothing — JSON handles it; titles are already masked upstream).
     - Suggested neighbors: same shape + trailing line `*suggested — no [[link]] yet*`,
       node `"color": "6"` (purple in JSON Canvas palette).
     - Stale nodes (`timestamp`/`mtime` older than 180 days — parse defensively,
       missing → not stale): `"color": "5"` (cyan) — the vault-curate "cold" cue.
     - Edges center→hard-neighbor: `{"id","fromNode":"center","fromSide","toNode","toSide","label":"[[link]]"}`;
       center→suggested: same + `"label": "suggested"`, `"color": "6"`.
       `fromSide`/`toSide` ∈ `top|right|bottom|left` — pick by relative angle
       (8-wedge mapping is fine).
  7. Return `{"ok": True, "canvas": doc, "center": memory_id,
     "hard_neighbors": n, "suggested_neighbors": m}`.

**Frontend** (`web/`):

- `web/src/api/types.ts`: add `MemoryCanvasResponse` type (ok, canvas doc shape
  as `Record<string, unknown>` or a minimal typed interface — match how
  `GraphHealth` etc. are declared).
- `web/src/api/client.ts`: add `getMemoryCanvas(memoryId, scope)` next to the
  graph fetch method — copy its URL-building/auth pattern exactly.
- `web/src/stores/memory.ts`: add `fetchMemoryCanvas(memoryId)` action returning
  the doc or null; reuse `graphError`-style sentinel discipline — on failure set
  a typed sentinel, never raw server text.
- `web/src/components/memory/MemoryGraphView.vue`: add an "Export .canvas"
  button in the existing graph toolbar (near the noise-toggle popover), enabled
  when a node is selected/focused (ego-focus already exists — export the
  focused node; if none focused, export is disabled or uses first selected).
  On click: fetch → `Blob` + `URL.createObjectURL` + `<a download="{id}.canvas">`.
  Label via `web/src/i18n.ts` new key `memory.graph.exportCanvas` (English +
  Polish — check existing key style).
- Keep it minimal: no new routes, no canvas viewer — download-only.

**Verify**: `npm --prefix web run build` → exit 0; backend:
`BOTEX_DISABLE_DOTENV=1 PYTHONPATH=. python -m pytest tests/test_server_cloud.py -x -q` → pass.

### WS3 (P2, M): Curator observability — link-candidate surfacing, graph delta, cold-note digest

**Problem**: The nightly curator already *computes* link recommendations,
knows graph health, and tracks staleness — but `status.json` exposes only
counts, recommendations vanish into per-run files, and nothing tells the
operator "what changed" or "which forgotten notes are relevant again".
All three sub-steps are additive fields in the existing run pipeline; **no
change to what the curator applies**.

**Sub-step order matters**: 3a → 3b → 3c (same tail region of `run_curation`).

**3a. Per-link-candidate outcomes** (`curator_service.py`):

- `_apply_recommended_links` (line 553): extend the return dict with
  `"candidates": [{"source_id","target_id","rationale","outcome"}]` where
  outcome ∈ `"applied" | "skipped:<reason>"` — reasons: `invalid`, `self`,
  `missing_node`, `ledger_node`, `project_gate`, `duplicate`, `patch_failed`.
  Track the skip reason at each existing `skipped += 1` site (there are ~7 —
  label them, don't restructure the gates).
- In the run pipeline (~line 2804): always build
  `analysis["link_candidates"]` = recommendations + outcome, regardless of
  `apply_links`. When `apply_links` is False every outcome is `"suggested"`.
- `status_payload` (line ~2952): add `"link_candidates_applied": links_applied`
  (exists as `links_applied`), `"link_candidates_suggested": <count of outcome=="suggested">`,
  and `"link_candidates_preview": <first 10 {source_id,target_id,outcome}>`.
- `CuratorResult`: add `link_candidates_suggested: int = 0` field (dataclass —
  check its definition near the top of the file and update both return sites,
  ~line 2986 and the failure path ~3040).
- Do NOT add a proposals table, PWA queue, or telegram spam — status.json +
  `/api/curator/status` already surface it. If the operator later wants a
  review queue, that's a new plan informed by real suggest-mode usage.

**3b. Graph delta vs previous run** (`curator_service.py`):

- Before `self.status_file.write_text(...)` (line ~2982), load the previous
  `status.json` if present (the staleness read ~line 772 shows the pattern —
  `json.loads(self.status_file.read_text(...))` in try/except).
- `graph_delta = {"delta_nodes": total_nodes - prev.total_nodes,
  "delta_edges": total_edges - prev.total_edges,
  "delta_orphans": len(orphans) - prev.orphan_count,
  "delta_broken": len(broken) - prev.broken_count}` — `None` per-field when no
  previous payload or field missing. First-ever run → all `None`.
- Add `"graph_delta": graph_delta` to `status_payload` and `run_record`.
- Cheap sanity: deltas are ints, not rates — no division, no percentages.

**3c. Cold-note rediscovery digest** (`curator_service.py` + maybe a small
helper in `botex/memory/memory.py`):

- New private helper `_compute_cold_candidates(all_nodes, edges, now_ts,
  cold_after_s=60*86400, recent_s=7*86400, limit=10) -> List[Dict]`:
  - `all_nodes` comes from `health.get("all_nodes")` — already carries
    `mtime`, `tags`, `project`, `status`, `id`, `title`, `kind` (see
    `find_graph_health` memory.py:2221–2234). Edges give degree.
  - **Cold** = `status == "active"`, `mtime` parseable and older than
    `cold_after_s`, not `compiled_truth` (those are curated syntheses), not a
    ledger/temp-handoff node (`memory._is_ledger_node`,
    `_has_temp_handoff_tag`).
  - **Relevant to current focus** = shares ≥1 substantive *topic* tag OR same
    non-empty `project` with any node whose `mtime` is within `recent_s`.
    For "substantive": reuse `botex/ops/curator/tag_taxonomy.py`
    `_substantive_tokens(tags)` → `(path_tags, topic_tags)` — it already
    excludes `_STOPWORD_TAGS` and separates `path:` tags; use **topic_tags**
    for overlap (path tags are per-directory and would over-match).
  - Score = `2*shared_tags + (1 if same_project else 0)`; sort desc, cap 10.
  - Output items: `{id, title, kind, project, age_days, shared_tags,
    same_project_focus: bool, degree}` — `age_days` rounded int.
- Wire into the run: compute after `health`/`all_nodes` are final (post-link
  application refresh ~line 2825–2831 already re-fetches health — reuse that
  refreshed `all_nodes`), store as `analysis["cold_candidates"]`, add
  `"cold_candidate_count": len(...)` to `status_payload` and
  `CuratorResult`.
- Deterministic only — **no LLM call, no embeddings, no auto-linking**. This
  is a digest for humans/agents to act on.
- Guard cost: the computation is O(N·T) over already-loaded dicts; vault is
  ~600 nodes — trivial. Skip entirely when `all_nodes` empty.

**Verify**: `BOTEX_DISABLE_DOTENV=1 PYTHONPATH=. python -m pytest tests/test_curator.py tests/test_curator_f7.py -x -q` → pass. Also run the module smoke: `BOTEX_DISABLE_DOTENV=1 PYTHONPATH=. python -m botex.ops.curator.curator_service --help` → exits 0 (argparse intact).

## Test plan

- **WS1** — add cases to `tests/test_memory_v2.py` (it already exercises
  `search_memory`): (a) query matching a term deep in body → `preview`
  contains that term and starts/ends with `…` appropriately; (b) query with no
  body match → preview identical to old `body[:240]` behavior; (c) empty
  query → unchanged. Pattern after existing search_memory tests in that file.
- **WS2** — add to `tests/test_server_cloud.py` (already tests
  `/api/memory/graph`): (a) canvas endpoint returns `ok:true` + valid
  nodes/edges JSON for a fixture vault; (b) unknown `memory_id` →
  `ok:false`; (c) suggested neighbors exclude existing-edge targets. Check how
  existing tests build the fixture vault (`test_memory_graph_degrade.py` shows
  the index.db fixture pattern).
- **WS3** — add to `tests/test_curator.py` or `test_curator_f7.py`: unit-test
  `_compute_cold_candidates` with synthetic node dicts (cold+relevant,
  cold+irrelevant, recent, deprecated, temp-handoff exclusion, cap=10);
  `_apply_recommended_links` candidate outcomes (apply one, skip duplicate,
  skip ledger node); `graph_delta` None-on-first-run vs computed-on-second.
  All deterministic — no LLM mocking needed if you call helpers directly;
  if testing through `run_curation`, follow the existing curator test
  fixtures/mocks.
- Verification: targeted pytest files above + `ruff check .` +
  `ruff format --check .` + `python scripts/gen_repo_map.py --check`.

## Done criteria

Machine-checkable. ALL must hold:

- [ ] `BOTEX_DISABLE_DOTENV=1 PYTHONPATH=. python -m pytest tests/test_server_cloud.py tests/test_memory_v2.py tests/test_memory_twotier.py tests/test_curator.py tests/test_curator_f7.py -x -q` exits 0
- [ ] `ruff check .` and `ruff format --check .` exit 0 on repo root
- [ ] `python scripts/gen_repo_map.py --check` exits 0 (regenerate if needed)
- [ ] WS2: `npm --prefix web run build` exits 0 with zero TS errors
- [ ] `GET /api/memory/canvas` returns a JSON Canvas doc openable in Obsidian (manual smoke: save response `.canvas` file, open in Obsidian — or validate structure in test)
- [ ] No files outside the in-scope list modified (`git status`)
- [ ] No behavior change to `_apply_recommended_links` gates, `truth_proposals`, retrieval ranking, or embeddings path (diff review)
- [ ] `advisor-plans/README.md` status row updated (unless reviewer maintains the index)

## STOP conditions

Stop and report back (do not improvise) if:

- Any "Current state" excerpt doesn't match live code (drift since `032ec2a`).
- `memories_fts` schema or `_read_vault_graph`/`_resolve_scope_dirs` signatures differ from excerpts.
- `run_curation`'s tail structure (status_payload/run_record write) has been refactored — WS3 anchors may have moved.
- The PWA API client or i18n pattern differs from `web/src/api/client.ts` + `web/src/stores/memory.ts` as described.
- A step's verification fails twice after a reasonable fix attempt.
- The fix appears to require touching an out-of-scope file (e.g. schema change to `memories_edges`, truth_proposals table, or frozen reranker code).
- You discover vault notes are NOT Obsidian-compatible Markdown in the target deployment (WS2's value proposition collapses — still deliver backend endpoint, flag the assumption).

## Maintenance notes

- **WS1**: if `search_memory` later returns FTS5 `snippet()` natively, prefer it — but keep the pure-Python fallback for the disk-scan path. Watch for preview length creep; agents budget tokens on list results.
- **WS2**: the endpoint is read-only and cheap (two indexed SELECTs + one FTS MATCH per request) — no caching needed at ~600 nodes. If vault grows >5k nodes, add the same `skipped_dirs` degrade semantics as the graph endpoint (already specced). Suggested-neighbor scoring deliberately uses FTS5 coverage, NOT embeddings — revisiting that is plan-077 territory (frozen). The `.canvas` colors map to JSON Canvas palette 1–6; purple="6" suggestions / cyan="5" stale matches vault-curate semantics.
- **WS3**: `status.json` is overwritten each run — `graph_delta` depends on reading it *before* write; if the file format version changes, bump a `status_version` field rather than silently miscomputing deltas. `link_candidates` in run_record may contain note titles — already masked by `mask_secrets_recursive` on API read and vault-write paths; do not bypass masking when adding fields. Cold-candidate thresholds (60d/7d/10) are constants — expose via `botex.config.json` only if the operator asks; hardcode with named constants for now.
- **Deferred (do NOT re-audit without new evidence)**: Louvain/hub/orphan-hide backend fields (shipped client-side), similarity-edge caps (no similarity edges exist), widest-path tool (no edge weights; add `find_graph_path` BFS later if requested), token benchmark (no comparison path exists), reranker/basal anything (FROZEN plan 077), full link-proposal queue/table (revisit only if suggest-mode shows real usage).
