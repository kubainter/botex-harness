#!/usr/bin/env node
// BoteX PWA audit mock backend — zero-dep Node http server.
// Serves deterministic fixtures for the /api/* endpoints the PWA consumes so UI/UX
// audits run against POPULATED states with zero provider calls and no real backend.
//
// Usage:
//   node web/mock-server.mjs [--port 8000] [--token botex-audit-token]
//
// Audit recipe:
//   1. Stop the real backend (`server.py cloud`) — the mock binds the same :8000
//      the vite proxy expects. Or pass --port 8001 and point the PWA at it directly.
//   2. node web/mock-server.mjs
//   3. cd web && npm run dev
//   4. In the PWA console (or Settings UI):
//        localStorage.setItem('botex_access_token', 'botex-audit-token')
//      then reload. (botex_backend_url stays unset -> same-origin -> vite proxy.)
//
// Auth mirrors production: every /api/* except /api/health requires
// `Authorization: Bearer <token>`; missing/wrong -> 401 {detail: ...}.
// Unimplemented /api/* -> 404 {detail:'mock-unimplemented ...'} — visible, not silent.
//
// Realtime: a minimal WebSocket server answers /api/chat/ws so the live event
// feeds, toasts and reconnect paths can be audited. RUNNING work orders and tasks
// emit one lifecycle event every 5s; `POST /api/mock/emit` pushes a chosen frame:
//   { type: 'approval_required', tool_name?, task_id? }
//   { type: 'work_order_update', order_id, status }
//   { type: 'work_order_event', order_id, kind, data? }

import http from 'node:http'
import { createHash, randomUUID } from 'node:crypto'

const args = process.argv.slice(2)
const argVal = (name, dflt) => {
  const i = args.indexOf(name)
  return i >= 0 ? args[i + 1] : dflt
}
const PORT = Number(argVal('--port', '8000'))
const TOKEN = argVal('--token', 'botex-audit-token')
// --open: skip bearer check so headless detector scans (no localStorage) see
// populated states instead of 401s. Auth-error states stay reachable by running
// without --open. Default keeps production-like auth.
const OPEN = args.includes('--open')
const now = Date.now()
const iso = (msAgo) => new Date(now - msAgo).toISOString()

// ---------------------------------------------------------------------------
// Fixtures
// ---------------------------------------------------------------------------

const MEMORY = [
  { memory_id: 'mem_a1f3c2', title: 'Edge bridge WSS architecture', kind: 'architecture', scope: 'global', project: 'swarm', status: 'active', confidence: 0.9, compiled_truth: true, tags: ['path:botex/edge', 'domain:swarm', 'zdr'], origin: 'human-curated', created_at: iso(86400e3 * 20), updated_at: iso(86400e3 * 2), content: 'Outbound compressed WSS bridge. Edge daemon keeps QoS control lane on 127.0.0.1 loopback; Cloud never dials inward. See [[mem_b2d4e1]] for fencing and [[mem_c3f5a2]] for verify_gate.' },
  { memory_id: 'mem_b2d4e1', title: 'WorkOrder fencing protocol', kind: 'decision', scope: 'global', project: 'swarm', status: 'active', confidence: 0.85, compiled_truth: true, tags: ['path:botex/core', 'domain:swarm'], origin: 'human', created_at: iso(86400e3 * 18), updated_at: iso(86400e3 * 5), content: 'Supervisor fences orders via REST /api/swarm/orders/{id}/fence before handoff. Fencing epoch increments on every claim; stale epochs are rejected. Related: [[mem_a1f3c2]], [[mem_d4e6b3]].' },
  { memory_id: 'mem_c3f5a2', title: 'verify_gate PATHEXT handling', kind: 'bug', scope: 'local', project: 'harness', status: 'active', confidence: 0.7, compiled_truth: false, tags: ['path:botex/edge', 'windows'], origin: 'botex', created_at: iso(86400e3 * 9), updated_at: iso(86400e3 * 1), content: 'PATHEXT resolution order matters on Win64; Test-Taint Guard writes supervisor_ledger.jsonl. Fix landed in [[mem_e5f7c4]].' },
  { memory_id: 'mem_d4e6b3', title: 'Curator lesson promotion gates', kind: 'architecture', scope: 'local', project: 'harness', status: 'active', confidence: 0.8, compiled_truth: true, tags: ['path:botex/ops', 'learning'], origin: 'human-curated', created_at: iso(86400e3 * 14), updated_at: iso(86400e3 * 3), content: 'candidate -> active requires confidence >= 0.8 AND >= 2 DONE zero-rollback ledger confirmations. human/human-curated/frozen notes are never mutated. See [[mem_b2d4e1]].' },
  { memory_id: 'mem_e5f7c4', title: 'PWA wallet tab layout debt', kind: 'handoff', scope: 'local', project: 'web-pwa', status: 'candidate', confidence: 0.45, compiled_truth: false, tags: ['path:web/src', 'ux', 'temp-handoff'], origin: 'devin', created_at: iso(86400e3 * 1), updated_at: iso(86400e3 * 0.2), content: 'WalletView stacks 6+ sections; provider picker + role filter + ledger compete. Candidate fix: accordion secondary sections. Expires: 2026-12-10. Related [[mem_f6a8d5]].' },
  { memory_id: 'mem_f6a8d5', title: 'i18n PL-first migration notes', kind: 'handoff', scope: 'local', project: 'web-pwa', status: 'candidate', confidence: 0.5, compiled_truth: false, tags: ['path:web/src', 'i18n'], origin: 'devin', created_at: iso(86400e3 * 2), updated_at: iso(86400e3 * 0.5), content: 't() falls back PL->EN silently; hardcoded strings remain in ModelSelectorModal, ChatView inspector, WalletView role names. See [[mem_e5f7c4]].' },
  { memory_id: 'mem_a7b9e1', title: 'Swarm dispatch ledger format', kind: 'decision', scope: 'global', project: 'swarm', status: 'active', confidence: 0.75, compiled_truth: false, tags: ['domain:swarm', 'protocol'], origin: 'antigravity', created_at: iso(86400e3 * 7), updated_at: iso(86400e3 * 2), content: 'Async delegations MUST write ~/.ai/.swarm/dispatch_ledger.jsonl at dispatch; collect via check tool; pending_runs in swarm/1.1 completion JSON.' },
  { memory_id: 'mem_b8c0f2', title: 'Memory vault two-tier layout', kind: 'context', scope: 'local', project: 'harness', status: 'active', confidence: 0.65, compiled_truth: false, tags: ['path:botex/memory'], origin: 'botex', created_at: iso(86400e3 * 11), updated_at: iso(86400e3 * 4), content: 'Local .botex/memory/ + global ~/.botex/memory/, wikilink graph, lesson lifecycle candidate->active->deprecated.' },
  { memory_id: 'mem_c9d1a3', title: 'Deprecated: old recall cascade', kind: 'context', scope: 'local', project: 'harness', status: 'deprecated', confidence: 0.2, compiled_truth: false, tags: ['path:botex/memory'], origin: 'botex', created_at: iso(86400e3 * 30), updated_at: iso(86400e3 * 12), content: 'Superseded by recall_curator 4-tier cascade. Do not apply.' },
  { memory_id: 'mem_d0e2b4', title: 'VPS topology notes', kind: 'context', scope: 'global', project: 'botex-cloud', status: 'active', confidence: 0.7, compiled_truth: true, tags: ['domain:vps', 'deploy'], origin: 'human', created_at: iso(86400e3 * 16), updated_at: iso(86400e3 * 6), content: 'Oracle Cloud 4vCPU/24GB runs botex-cloud.service + bielik llama.cpp router; private bare git remote for epoch checkpoints.' },
  { memory_id: 'mem_e1f3c5', title: 'CodeQL taint rules for BoteX', kind: 'architecture', scope: 'local', project: 'harness', status: 'active', confidence: 0.85, compiled_truth: true, tags: ['path:botex', 'security'], origin: 'human-curated', created_at: iso(86400e3 * 13), updated_at: iso(86400e3 * 7), content: 're.sub/str.replace are TaintSteps not sanitizers; use module constant maps for enums; mask_secrets at persistence boundary.' },
  { memory_id: 'mem_f2a4d6', title: 'UI audit findings 2026-12-03', kind: 'handoff', scope: 'local', project: 'web-pwa', status: 'candidate', confidence: 0.55, compiled_truth: false, tags: ['path:web/src', 'ux', 'audit'], origin: 'devin', created_at: iso(86400e3 * 0.1), updated_at: iso(86400e3 * 0.05), content: 'Impeccable critique 23/40: mobile nav hides 3/10 tabs, raw 401/403 errors, wallet+graph overload, i18n leaks, Modal.vue no focus trap. Snapshot .impeccable/critique/.' },
  { memory_id: 'mem_a3b5e7', title: 'Graph noise filter defaults', kind: 'decision', scope: 'local', project: 'web-pwa', status: 'candidate', confidence: 0.4, compiled_truth: false, tags: ['path:web/src', 'ux'], origin: 'devin', created_at: iso(86400e3 * 0.1), updated_at: iso(86400e3 * 0.02), content: 'Receipts/orphans/deprecated hidden by default in MemoryView graph — operator sees curated subset. Question: who decided receipts are noise?' },
  { memory_id: 'mem_b4c6f8', title: 'Provider catalog freshness', kind: 'context', scope: 'local', project: 'harness', status: 'active', confidence: 0.6, compiled_truth: false, tags: ['path:botex/providers'], origin: 'botex', created_at: iso(86400e3 * 5), updated_at: iso(86400e3 * 1), content: 'catalog.py caches provider model lists; X-Catalog-Stale headers surface freshness to UI.' },
]

const PROVIDERS = ['openrouter', 'nvidia', 'google', 'vertex', 'ollama']
const WALLET_FIXTURES = {
  openrouter: { supported: true, provider: 'openrouter', units: 'usd', quota_windows: [{ name: '5h', limit: 25, current_usage: 6.4, percentage: 25.6, next_reset_time: iso(-4 * 3600e3) }, { name: 'weekly', limit: 100, current_usage: 23.81, percentage: 23.8, next_reset_time: iso(-2 * 86400e3) }], balance_usd: 14.37, usage_usd: 23.81, spend_usd: 23.81, limit_usd: 50, limit_remaining_usd: 26.19, resets_at: iso(-2 * 86400e3), is_free_tier: false, free_model_daily_requests: null, label: 'OpenRouter (USD)', error: null },
  nvidia: { supported: true, provider: 'nvidia', units: 'quota', quota_windows: [{ name: 'daily', limit: 1000, current_usage: 312, percentage: 31.2, next_reset_time: iso(-20 * 3600e3) }], balance_usd: null, usage_usd: null, spend_usd: null, limit_usd: null, limit_remaining_usd: null, resets_at: iso(-20 * 3600e3), is_free_tier: true, free_model_daily_requests: 1000, label: 'NVIDIA NIM', error: null },
  google: { supported: true, provider: 'google', units: 'quota', quota_windows: [{ name: 'daily', limit: 1500, current_usage: 489, percentage: 32.6, next_reset_time: iso(-9 * 3600e3) }], balance_usd: null, usage_usd: null, spend_usd: null, limit_usd: null, limit_remaining_usd: null, resets_at: iso(-9 * 3600e3), is_free_tier: true, free_model_daily_requests: 1500, label: 'Google AI Studio', error: null },
  vertex: { supported: false, provider: 'vertex', units: 'usd', quota_windows: [], balance_usd: null, usage_usd: null, spend_usd: null, limit_usd: null, limit_remaining_usd: null, resets_at: null, is_free_tier: false, free_model_daily_requests: null, label: 'Vertex AI (GCP)', error: 'Vertex billing account not linked — configure GCP credentials' },
  ollama: { supported: true, provider: 'ollama', units: 'quota', quota_windows: [], balance_usd: null, usage_usd: null, spend_usd: null, limit_usd: null, limit_remaining_usd: null, resets_at: null, is_free_tier: true, free_model_daily_requests: null, label: 'Ollama (lokalny)', error: null },
}

const KEY_STATUS_FIXTURES = {
  openrouter: { supported: true, provider: 'openrouter', units: 'usd', quota_windows: WALLET_FIXTURES.openrouter.quota_windows, limit: 50, limit_remaining: 26.19, spend_usd: 23.81, balance_usd: 14.37, resets_at: iso(-2 * 86400e3), is_free_tier: false, free_model_daily_requests: null, low_budget_warning: false, label: 'sk-or-...xK2', error: null },
  nvidia: { supported: true, provider: 'nvidia', units: 'quota', quota_windows: WALLET_FIXTURES.nvidia.quota_windows, limit: null, limit_remaining: null, spend_usd: null, balance_usd: null, resets_at: iso(-20 * 3600e3), is_free_tier: true, free_model_daily_requests: 1000, low_budget_warning: false, label: 'nvapi-...9Qm', error: null },
  google: { supported: true, provider: 'google', units: 'quota', quota_windows: WALLET_FIXTURES.google.quota_windows, limit: null, limit_remaining: null, spend_usd: null, balance_usd: null, resets_at: iso(-9 * 3600e3), is_free_tier: true, free_model_daily_requests: 1500, low_budget_warning: false, label: 'AIza...Lp0', error: null },
  vertex: { supported: false, provider: 'vertex', units: 'usd', quota_windows: [], limit: null, limit_remaining: null, spend_usd: null, balance_usd: null, resets_at: null, is_free_tier: false, free_model_daily_requests: null, low_budget_warning: false, label: null, error: 'Vertex billing account not linked' },
  ollama: { supported: true, provider: 'ollama', units: 'quota', quota_windows: [], limit: null, limit_remaining: null, spend_usd: null, balance_usd: null, resets_at: null, is_free_tier: true, free_model_daily_requests: null, low_budget_warning: false, label: 'http://127.0.0.1:11434', error: null },
}

const RATE_LIMITS = {
  openrouter: { rpm: 200, tpm: 800000, burst_multiplier: 1.5, requests_available: 143, requests_capacity: 200, tokens_available: 512000, tokens_capacity: 800000, cooldown_s: 0, wait_s: 0, requests_consumed: 57, tokens_consumed: 288000 },
  nvidia: { rpm: 40, tpm: 40000, burst_multiplier: 1.2, requests_available: 12, requests_capacity: 40, tokens_available: 8800, tokens_capacity: 40000, cooldown_s: 0, wait_s: 0, requests_consumed: 28, tokens_consumed: 31200 },
  google: { rpm: 60, tpm: 120000, burst_multiplier: 1.0, requests_available: 31, requests_capacity: 60, tokens_available: 64000, tokens_capacity: 120000, cooldown_s: 0, wait_s: 0, requests_consumed: 29, tokens_consumed: 56000 },
  ollama: { rpm: 0, tpm: 0, burst_multiplier: 1.0, requests_available: null, requests_capacity: null, tokens_available: null, tokens_capacity: null, cooldown_s: 0, wait_s: 0 },
}

const MODELS = [
  { id: 'deepseek/deepseek-v3.2', name: 'DeepSeek V3.2', provider: 'openrouter', is_free: false, context_length: 128000, pricing: { prompt_per_m: 0.28, completion_per_m: 0.42 }, supports_tools: true, is_zdr_compliant: true },
  { id: 'qwen/qwen3-coder:free', name: 'Qwen3 Coder (free)', provider: 'openrouter-free', is_free: true, context_length: 262144, pricing: { prompt_per_m: 0, completion_per_m: 0 }, supports_tools: true, is_zdr_compliant: false },
  { id: 'meta-llama/llama-3.3-70b-instruct', name: 'Llama 3.3 70B', provider: 'nvidia', is_free: true, context_length: 131072, pricing: { prompt_per_m: 0, completion_per_m: 0 }, supports_tools: true, is_zdr_compliant: true },
  { id: 'mistralai/mistral-large-3-675b', name: 'Mistral Large 3', provider: 'nvidia', is_free: false, context_length: 262144, pricing: { prompt_per_m: 2.0, completion_per_m: 6.0 }, supports_tools: true, is_zdr_compliant: true },
  { id: 'google/gemini-2.5-flash', name: 'Gemini 2.5 Flash', provider: 'google', is_free: true, context_length: 1048576, pricing: { prompt_per_m: 0.15, completion_per_m: 0.6 }, supports_tools: true, is_zdr_compliant: false },
  { id: 'google/gemini-2.5-pro', name: 'Gemini 2.5 Pro', provider: 'google', is_free: false, context_length: 1048576, pricing: { prompt_per_m: 1.25, completion_per_m: 10.0 }, supports_tools: true, is_zdr_compliant: false },
  { id: 'deepseek/deepseek-r1', name: 'DeepSeek R1', provider: 'vertex', is_free: false, context_length: 128000, pricing: { prompt_per_m: 0.6, completion_per_m: 2.4 }, supports_tools: false, is_zdr_compliant: true },
  { id: 'llama3.1:8b', name: 'Llama 3.1 8B (local)', provider: 'ollama', is_free: true, context_length: 131072, pricing: { prompt_per_m: 0, completion_per_m: 0 }, supports_tools: true, is_zdr_compliant: true },
  { id: 'qwen2.5-coder:7b', name: 'Qwen2.5 Coder 7B (local)', provider: 'ollama', is_free: true, context_length: 32768, pricing: { prompt_per_m: 0, completion_per_m: 0 }, supports_tools: true, is_zdr_compliant: true },
]

const RECOMMENDED_BY_TASK = {
  architecture: [
    { id: 'google/gemini-2.5-pro', name: 'Gemini 2.5 Pro', provider: 'google', description: 'Large context, strong reasoning for planning', context_length: 1048576, pricing: { prompt_1M: 1.25, completion_1M: 10.0 } },
    { id: 'deepseek/deepseek-v3.2', name: 'DeepSeek V3.2', provider: 'openrouter', description: 'Strong agentic coding + architecture', context_length: 128000, pricing: { prompt_1M: 0.28, completion_1M: 0.42 } },
    { id: 'mistralai/mistral-large-3-675b', name: 'Mistral Large 3', provider: 'nvidia', description: 'Reasoning-heavy MoE', context_length: 262144, pricing: { prompt_1M: 2.0, completion_1M: 6.0 } },
  ],
  coding: [
    { id: 'deepseek/deepseek-v3.2', name: 'DeepSeek V3.2', provider: 'openrouter', description: 'Top coding benchmark per $', context_length: 128000, pricing: { prompt_1M: 0.28, completion_1M: 0.42 } },
    { id: 'qwen/qwen3-coder:free', name: 'Qwen3 Coder (free)', provider: 'openrouter-free', description: 'Free-tier coder, ZDR off', context_length: 262144, pricing: { prompt_1M: 0, completion_1M: 0 } },
    { id: 'meta-llama/llama-3.3-70b-instruct', name: 'Llama 3.3 70B', provider: 'nvidia', description: 'Free NIM tier, tool-capable', context_length: 131072, pricing: { prompt_1M: 0, completion_1M: 0 } },
  ],
  general: [
    { id: 'google/gemini-2.5-flash', name: 'Gemini 2.5 Flash', provider: 'google', description: 'Fast cheap chat', context_length: 1048576, pricing: { prompt_1M: 0.15, completion_1M: 0.6 } },
    { id: 'qwen/qwen3-coder:free', name: 'Qwen3 Coder (free)', provider: 'openrouter-free', description: 'Free generalist', context_length: 262144, pricing: { prompt_1M: 0, completion_1M: 0 } },
  ],
  review: [
    { id: 'deepseek/deepseek-v3.2', name: 'DeepSeek V3.2', provider: 'openrouter', description: 'Careful reviewer persona', context_length: 128000, pricing: { prompt_1M: 0.28, completion_1M: 0.42 } },
    { id: 'google/gemini-2.5-pro', name: 'Gemini 2.5 Pro', provider: 'google', description: 'Thorough diff review', context_length: 1048576, pricing: { prompt_1M: 1.25, completion_1M: 10.0 } },
  ],
}

const CHAT_SESSIONS = [
  {
    session_id: 'sess_audit_01', title: 'Audyt UX PWA — zakładki wallet/memory/chat', workspace_dir: 'C:/Users/dev/.ai/harness', model: 'deepseek/deepseek-v3.2', provider: 'openrouter', message_count: 6, created_at: now - 86400e3, updated_at: now - 3600e3,
    messages: [
      { id: 'm1', role: 'user', content: 'Przeanalizuj zakładki wallet, memory i chat pod kątem responsywności.', timestamp: now - 86400e3 },
      { id: 'm2', role: 'assistant', content: 'Przeprowadziłem audyt impeccable (dual-agent). Wynik: **23/40 — Acceptable**. Kluczowe problemy:\n\n- **[P1]** Mobilna nawygacja chowa 3 z 10 zakładek (scrollWidth 626px vs viewport ~481px, scrollbar ukryty)\n- **[P1]** Gołe `API Error 401/403` w banerach i jako fałszywe wiadomości asystenta\n- **[P1]** Przeciążenie kognitywne Wallet + graf Memory\n- **[P2]** Wycieki i18n PL/EN, mylące stany "No limit" przy 401', reasoning: 'Muszę sprawdzić czy nawigacja mobilna faktycznie chowa zakładki — potwierdzone w DOM: scrollWidth 626px > viewport. Błędy API renderowane verbatim to antywzorzec.', timestamp: now - 86400e3 + 45000, model: 'deepseek/deepseek-v3.2', cost_usd: 0.012, duration_ms: 18400 },
      { id: 'm3', role: 'user', content: 'Który obszar brać pierwszy?', timestamp: now - 82800e3 },
      { id: 'm4', role: 'assistant', content: 'Priorytet: **przeciążenie Wallet/Memory** (Twój wybór). Plan: akordeon dla sekcji drugorzędnych wallet + konsolidacja kontrolek grafu w jeden popover filtrów.', reasoning: 'Wallet ma 6+ sekcji bez collapse; graf nakłada ~10 elementów chrome. Cognitive load rubric: HIGH.', timestamp: now - 82800e3 + 32000, model: 'deepseek/deepseek-v3.2', cost_usd: 0.008, duration_ms: 12100 },
      { id: 'm5', role: 'user', content: 'Przygotuj mock backend do audytów z danymi.', timestamp: now - 7200e3 },
      { id: 'm6', role: 'assistant', content: 'Gotowe — `web/mock-server.mjs` serwuje fixture-y dla /api/* bez providerów. Token: `botex-audit-token`.', timestamp: now - 3600e3, model: 'deepseek/deepseek-v3.2', cost_usd: 0.004, duration_ms: 9800 },
    ],
  },
  {
    session_id: 'sess_swarm_02', title: 'Diagnoza lease fencing w swarm', workspace_dir: 'C:/Users/dev/.ai/harness', model: 'meta-llama/llama-3.3-70b-instruct', provider: 'nvidia', message_count: 4, created_at: now - 3 * 86400e3, updated_at: now - 2 * 86400e3,
    messages: [
      { id: 's1', role: 'user', content: 'Dlaczego order fencing odrzuca stale epoch?', timestamp: now - 3 * 86400e3 },
      { id: 's2', role: 'assistant', content: 'Fencing epoch inkrementuje się przy każdym claim; supervisor odrzuca dispatch z starszym epoch. Sprawdź `swarm_store.py` — `SWARM_SCHEMA_VERSION=5`.', timestamp: now - 3 * 86400e3 + 21000, model: 'meta-llama/llama-3.3-70b-instruct', cost_usd: 0, duration_ms: 8400 },
      { id: 's3', role: 'user', content: 'A jak zweryfikować?', timestamp: now - 2 * 86400e3 },
      { id: 's4', role: 'assistant', content: 'REST `/api/swarm/orders/{id}/fence` + `supervisor_ledger.jsonl` w verify_gate.', timestamp: now - 2 * 86400e3 + 15000, model: 'meta-llama/llama-3.3-70b-instruct', cost_usd: 0, duration_ms: 5200 },
    ],
  },
  {
    session_id: 'sess_i18n_03', title: 'Przepięcie i18n na PL-first', workspace_dir: 'C:/Users/dev/.ai/harness', model: 'google/gemini-2.5-flash', provider: 'google', message_count: 2, created_at: now - 5 * 86400e3, updated_at: now - 5 * 86400e3,
    messages: [
      { id: 'i1', role: 'user', content: 'Gdzie są hardcodowane stringi PL/EN?', timestamp: now - 5 * 86400e3 },
      { id: 'i2', role: 'assistant', content: 'ModelSelectorModal (`Wszyscy Dostawcy`), ChatView inspector (cały EN), WalletView role names, SaveToMemoryModal. `t()` fallbackuje PL→EN cicho.', timestamp: now - 5 * 86400e3 + 18000, model: 'google/gemini-2.5-flash', cost_usd: 0.002, duration_ms: 6100 },
    ],
  },
]

const ANALYTICS = {
  period: 'all', days: null, runs: 142, done_runs: 118, failed_runs: 24, done_pct: 83.1,
  cost_usd: 23.41, prompt_tokens: 18400000, completion_tokens: 920000, cached_tokens: 5100000, cache_hit_pct: 27.7, cache_savings_usd: 4.12,
  lines_added: 18420, lines_removed: 3920, avg_duration_s: 94.2, avg_generation_ms: 412,
  status_counts: { DONE: 118, FAILED: 24 },
  by_model: [
    { model: 'deepseek/deepseek-v3.2', runs: 61, done_runs: 54, done_pct: 88.5, cost_usd: 12.8, tokens: 9200000, prompt_tokens: 6100000, cached_tokens: 2800000, cache_hit_pct: 30.4, cache_savings_usd: 2.35, failures: { timeout: 4, rate_limit: 2, quality: 1 }, top_failure: 'timeout' },
    { model: 'google/gemini-2.5-flash', runs: 38, done_runs: 33, done_pct: 86.8, cost_usd: 3.1, tokens: 4100000, prompt_tokens: 2700000, cached_tokens: 900000, cache_hit_pct: 22.0, cache_savings_usd: 0.61, failures: { timeout: 3, auth: 2 }, top_failure: 'timeout' },
    { model: 'meta-llama/llama-3.3-70b-instruct', runs: 27, done_runs: 22, done_pct: 81.5, cost_usd: 0, tokens: 3100000, prompt_tokens: 2100000, cached_tokens: 800000, cache_hit_pct: 26.1, cache_savings_usd: 0, failures: { oom: 3, timeout: 2 }, top_failure: 'oom' },
    { model: 'qwen/qwen3-coder:free', runs: 16, done_runs: 9, done_pct: 56.3, cost_usd: 0, tokens: 2000000, prompt_tokens: 1500000, cached_tokens: 600000, cache_hit_pct: 28.6, cache_savings_usd: 0, failures: { rate_limit: 5, quality: 2 }, top_failure: 'rate_limit' },
  ],
  by_provider: [
    { provider: 'openrouter', runs: 61, done_runs: 54, done_pct: 88.5, cost_usd: 12.8, tokens: 9200000, prompt_tokens: 6100000, completion_tokens: 3100000, cached_tokens: 2800000, cache_hit_pct: 30.4, cache_savings_usd: 2.35, avg_duration_s: 88.1, avg_generation_ms: 390, failures: { timeout: 4, rate_limit: 2, quality: 1 }, top_failure: 'timeout' },
    { provider: 'google', runs: 38, done_runs: 33, done_pct: 86.8, cost_usd: 3.1, tokens: 4100000, prompt_tokens: 2700000, completion_tokens: 1400000, cached_tokens: 900000, cache_hit_pct: 22.0, cache_savings_usd: 0.61, avg_duration_s: 71.4, avg_generation_ms: 355, failures: { timeout: 3, auth: 2 }, top_failure: 'timeout' },
    { provider: 'nvidia', runs: 27, done_runs: 22, done_pct: 81.5, cost_usd: 0, tokens: 3100000, prompt_tokens: 2100000, completion_tokens: 1000000, cached_tokens: 800000, cache_hit_pct: 26.1, cache_savings_usd: 0, avg_duration_s: 102.3, avg_generation_ms: 480, failures: { oom: 3, timeout: 2 }, top_failure: 'oom' },
    { provider: 'openrouter-free', runs: 16, done_runs: 9, done_pct: 56.3, cost_usd: 0, tokens: 2000000, prompt_tokens: 1500000, completion_tokens: 500000, cached_tokens: 600000, cache_hit_pct: 28.6, cache_savings_usd: 0, avg_duration_s: 131.7, avg_generation_ms: 520, failures: { rate_limit: 5, quality: 2 }, top_failure: 'rate_limit' },
  ],
  by_taxonomy: [
    { key: 'bugfix', runs: 52, done_runs: 44, done_pct: 84.6, cost_usd: 8.2, tokens: 6100000, avg_duration_s: 76.4 },
    { key: 'feature', runs: 48, done_runs: 40, done_pct: 83.3, cost_usd: 9.8, tokens: 7200000, avg_duration_s: 108.2 },
    { key: 'refactor', runs: 27, done_runs: 22, done_pct: 81.5, cost_usd: 3.9, tokens: 3400000, avg_duration_s: 92.7 },
    { key: 'docs', runs: 15, done_runs: 12, done_pct: 80.0, cost_usd: 1.5, tokens: 1500000, avg_duration_s: 44.1 },
  ],
  by_recipe: [
    { key: 'tdd-verification', runs: 34, done_runs: 30, done_pct: 88.2, cost_usd: 5.1, tokens: 4100000, avg_duration_s: 98.3 },
    { key: 'code-review', runs: 28, done_runs: 24, done_pct: 85.7, cost_usd: 4.4, tokens: 3300000, avg_duration_s: 61.9 },
    { key: 'build-resolver', runs: 22, done_runs: 19, done_pct: 86.4, cost_usd: 3.2, tokens: 2600000, avg_duration_s: 88.4 },
  ],
  by_tier: [
    { key: 'paid', runs: 99, done_runs: 87, done_pct: 87.9, cost_usd: 15.91, tokens: 13300000, avg_duration_s: 84.2 },
    { key: 'free', runs: 43, done_runs: 31, done_pct: 72.1, cost_usd: 0, tokens: 5100000, avg_duration_s: 117.6 },
  ],
  cost_source_counts: { provider: 99, free: 43 },
  estimated_cost_usd: 23.41, total_steps: 1870, avg_steps: 13.2, syntax_rejections: 34, rollback_count: 11,
  avg_queue_ms: 420, avg_generation_ms: 412,
  learning_summary: {
    runs_with_applied_lessons: 96, runs_with_applied_skills: 71, runs_with_shadow_advice: 58,
    top_applied_lessons: [{ id: 'mem_d4e6b3', runs: 41, done_runs: 38 }, { id: 'mem_e1f3c5', runs: 27, done_runs: 25 }],
    top_applied_skills: [{ id: 'tdd-verification', runs: 34, done_runs: 30 }, { id: 'code-review', runs: 28, done_runs: 24 }],
    shadow_recommendations: [{ recipe: 'bugfix', taxonomy: 'backend', model: 'deepseek/deepseek-v3.2', runs: 22 }],
  },
  daily: Array.from({ length: 14 }, (_, i) => ({ date: new Date(now - (13 - i) * 86400e3).toISOString().slice(0, 10), runs: 6 + ((i * 7) % 11), cost_usd: +(0.8 + ((i * 13) % 17) / 10).toFixed(2), tokens: 400000 + ((i * 977) % 900000) })),
  recent: [
    { task_id: 'task_9f2c', timestamp: iso(3600e3), model: 'deepseek/deepseek-v3.2', provider: 'openrouter', status: 'DONE', failure_kind: null, cost_usd: 0.31, duration_s: 142, tokens: 88000 },
    { task_id: 'task_8e1b', timestamp: iso(7200e3), model: 'google/gemini-2.5-flash', provider: 'google', status: 'DONE', failure_kind: null, cost_usd: 0.04, duration_s: 61, tokens: 22000 },
    { task_id: 'task_7d4a', timestamp: iso(14400e3), model: 'qwen/qwen3-coder:free', provider: 'openrouter-free', status: 'FAILED', failure_kind: 'rate_limit', cost_usd: 0, duration_s: 12, tokens: 4000 },
    { task_id: 'task_6c9f', timestamp: iso(28800e3), model: 'meta-llama/llama-3.3-70b-instruct', provider: 'nvidia', status: 'DONE', failure_kind: null, cost_usd: 0, duration_s: 203, tokens: 150000 },
    { task_id: 'task_5b8e', timestamp: iso(43200e3), model: 'deepseek/deepseek-v3.2', provider: 'openrouter', status: 'DONE', failure_kind: null, cost_usd: 0.22, duration_s: 98, tokens: 64000 },
  ],
  latest_digest: { id: 'digest_20261203', title: 'Tygodniowy rozkład kosztów', timestamp: iso(86400e3), content: 'Tydzień: 31 runów, $4.12. Dominują bugfix (+18%) i deepseek-v3.2 (61% kosztu). Free tier: 34% runów przy 28% failure rate — głównie rate_limit.' },
}

const LEARNING_STATUS = {
  ok: true,
  lessons: {
    counts: { candidate: 4, active: 7, deprecated: 2, superseded: 1, total: 14 },
    avg_confidence: 0.62,
    items: MEMORY.filter((m) => m.kind !== 'context' || m.status !== 'active').slice(0, 8).map((m) => ({ memory_id: m.memory_id, title: m.title, status: m.status, confidence: m.confidence, tags: m.tags, scope: m.scope, updated_at: m.updated_at })),
  },
  proposals: [{ name: 'learned-web-pwa-ux-patterns', files: ['SKILL.md', 'recipe.md'], updated_at: iso(86400e3 * 3) }],
  ledger: { runs_total: 142, runs_with_applied_lessons: 96, runs_with_applied_skills: 71, runs_with_shadow_advice: 58, shadow_recommendations: [{ recipe: 'bugfix', taxonomy: 'backend', model: 'deepseek/deepseek-v3.2', count: 22 }] },
  curator: { is_healthy: true, last_run_timestamp: iso(86400e3) },
}

const CURATOR_STATUS = {
  last_run_id: 'cur_20261203_0412', last_run_timestamp: iso(86400e3 * 0.6), status: 'ok', is_healthy: true, severity: 'ok',
  degraded_reasons: [], orphan_ratio: 0.12, ledger_count: 142, is_stale: false, age_seconds: 51000, stale_after_seconds: 172800,
  links_applied: 23, batches_processed: 4, total_nodes: 16, total_edges: 21, orphan_count: 2, broken_count: 1,
  tier_used: 'auto', duration_seconds: 84.2, lock_active: false, beacon_path: '.botex/curator/beacon.json',
  summary: 'Curator run ok: 16 nodes, 21 edges, 23 links applied, 2 orphans flagged.',
  last_telegram_status: { sent: true, ts: iso(86400e3 * 0.6) },
}

const APPROVALS = {
  pending_actions: [
    { action_id: 'act_7f2e', tool_name: 'exec_command', risk_level: 'HIGH_RISK', params: { command: 'npm run build', cwd: 'web' }, preview_diff: '', timeout_s: 120, created_at: now - 600e3, task_id: 'task_9f2c', description: 'Build PWA after UX fixes', status: 'pending' },
  ],
  count: 1,
}

const TRUTH_PROPOSALS = {
  ok: true, count: 2,
  proposals: [
    { id: 'tp_01', target_id: 'mem_a1f3c2', truth_text: 'Edge bridge uses outbound WSS only; Cloud never dials inward.', sources: ['mem_a1f3c2', 'mem_b2d4e1'], cluster_hash: 'cl_9a', cluster_size: 3, prompt_version: 'v3', model: 'deepseek/deepseek-v3.2', confidence: 'high', legacy: false, status: 'pending', created_at: iso(86400e3), decided_at: '', decided_by: '', applied: false, scope: 'global' },
    { id: 'tp_02', target_id: 'mem_e1f3c5', truth_text: 'CodeQL treats re.sub as TaintStep, not sanitizer.', sources: ['mem_e1f3c5'], cluster_hash: 'cl_2f', cluster_size: 2, prompt_version: 'v3', model: 'google/gemini-2.5-flash', confidence: 'medium', legacy: false, status: 'pending', created_at: iso(43200e3), decided_at: '', decided_by: '', applied: false, scope: 'local' },
  ],
}

const TRUTH_STATS = {
  ok: true,
  versions: [{ prompt_version: 'v3', accepted: 12, rejected: 3, pending: 2, auto: 8, decided: 15, accept_rate: 0.8 }],
  status_counts: { pending: 2, accepted: 12, rejected: 3, auto: 8 },
  gate: { ok: true, mode: 'review', reason: 'accept_rate above threshold', prompt_version: 'v3', decided: 15, accept_rate: 0.8, min_reviews: 10 },
}

// --- Tasks & WorkOrders -----------------------------------------------------
// Shapes mirror the real backend exactly: tasks carry epoch SECONDS, orders carry ISO strings.
const epochS = (msAgo) => (now - msAgo) / 1000

const TASK_ROWS = [
  { task_id: 'task_a3f7', status: 'QUEUED', created_at: epochS(120e3), finished_at: null },
  { task_id: 'task_8e1b', status: 'RUNNING', created_at: epochS(5400e3), finished_at: null },
  { task_id: 'task_9f2c', status: 'DONE', created_at: epochS(7200e3), finished_at: epochS(3600e3) },
  { task_id: 'task_7d4a', status: 'FAILED', created_at: epochS(14400e3), finished_at: epochS(14300e3) },
  { task_id: 'task_6c9f', status: 'DONE', created_at: epochS(28800e3), finished_at: epochS(28500e3) },
  { task_id: 'task_5b8e', status: 'CANCELLED', created_at: epochS(43200e3), finished_at: epochS(43100e3) },
  { task_id: 'task_497d', status: 'DONE', created_at: epochS(86400e3), finished_at: epochS(86000e3) },
  { task_id: 'task_386c', status: 'FAILED', created_at: epochS(2 * 86400e3), finished_at: epochS(2 * 86400e3 - 300e3) },
  { task_id: 'task_275b', status: 'DONE', created_at: epochS(3 * 86400e3), finished_at: epochS(3 * 86400e3 - 900e3) },
  { task_id: 'task_164a', status: 'DONE', created_at: epochS(4 * 86400e3), finished_at: epochS(4 * 86400e3 - 600e3) },
  { task_id: 'task_0539', status: 'DONE', created_at: epochS(5 * 86400e3), finished_at: epochS(5 * 86400e3 - 400e3) },
  { task_id: 'task_9428', status: 'DONE', created_at: epochS(6 * 86400e3), finished_at: epochS(6 * 86400e3 - 700e3) },
  { task_id: 'task_8317', status: 'CANCELLED', created_at: epochS(7 * 86400e3), finished_at: epochS(7 * 86400e3 - 60e3) },
  { task_id: 'task_7206', status: 'DONE', created_at: epochS(8 * 86400e3), finished_at: epochS(8 * 86400e3 - 500e3) },
]
const TASKS = { tasks: TASK_ROWS, count: TASK_ROWS.length }

const TASK_PROMPTS = {
  task_8e1b: 'Refaktor widoku #tasks na master-detail z paginacją historii (plan 099)',
  task_a3f7: 'Dodać testy jednostkowe routingu hash w PWA (plan 101)',
  task_9f2c: 'Wprowadzić politykę Swarm Watch i deep-linki #tasks?order= (plan 072)',
  task_7d4a: 'Przebudować oś czasu WorkOrder — nieudany kontrakt wyniku',
}

function taskDetail(row) {
  const active = row.status === 'RUNNING' || row.status === 'QUEUED'
  const prompt = TASK_PROMPTS[row.task_id] || `Zadanie ${row.task_id} (mock)`
  return {
    ...row,
    task: prompt,
    result: row.status === 'DONE'
      ? 'Zaimplementowano zmiany, testy jednostkowe przechodzą, raport DoD dopisany do planu. (mock)'
      : row.status === 'FAILED'
        ? 'FAIL: brakujące pola kontraktu wyniku (result_data.status) po 3 próbach. (mock)'
        : null,
    result_data: null,
    request: {
      task: prompt,
      model: 'qwen/qwen3-coder',
      provider: 'openrouter',
      mode: 'edit',
      workspace_dir: '.',
      allow_exec: false,
      allow_net: false,
      allow_destructive: false,
      max_turns: 20,
      executor: 'botex',
    },
    progress: active
      ? { turn: row.status === 'RUNNING' ? 6 : null, max_turns: 20, cost_usd: row.status === 'RUNNING' ? 0.0123 : 0, waiting_for: null }
      : null,
    executor: 'botex',
    turns: [],
  }
}
const TASK_DETAILS = Object.fromEntries(TASK_ROWS.map((row) => [row.task_id, taskDetail(row)]))

const TASK_EVENTS = (() => {
  const started = epochS(5400e3)
  const mk = (seq, kind, data) => ({ seq, ts: started + seq * 41, kind, data })
  const events = [
    mk(1, 'task_started', { task_id: 'task_8e1b', mode: 'edit' }),
    mk(2, 'provider_resolved', { provider: 'openrouter', candidates: ['qwen/qwen3-coder', 'openai/gpt-oss-120b'] }),
    mk(3, 'attempt_start', { model: 'qwen/qwen3-coder', attempt_index: 1, attempt_count: 3 }),
  ]
  let seq = 3
  for (let turn = 1; turn <= 5; turn += 1) {
    events.push(mk(++seq, 'turn_started', { turn }))
    for (const tool of ['read_file', 'search', 'write_file', 'run_command']) {
      events.push(mk(++seq, 'tool_call', { tool, ok: true }))
      events.push(mk(++seq, 'tool_result', {
        tool,
        ok: true,
        path: 'web/src/views/TasksView.vue',
        note: 'diff zastosowany bez konfliktów; długi token bez spacji dla testu zawijania: ' + 'x'.repeat(96),
      }))
    }
    events.push(mk(++seq, 'usage', { turn, max_turns: 20, cost_usd: 0.0021 * turn }))
    events.push(mk(++seq, 'turn_completed', { turn, ok: true }))
  }
  return { task_8e1b: events }
})()

// Order rows mirror the stored row: payload keys merged with the table columns.
const orderRow = (order_id, status, msAgo, extra = {}) => ({
  order_id,
  bot_slug: 'sentinel',
  status,
  epoch: 1,
  created_at: iso(msAgo),
  updated_at: iso(msAgo),
  budget: null,
  ...extra,
})

const WORK_ORDERS = [
  orderRow('wo_5f3a9c', 'RUNNING', 52 * 60e3, { bot_slug: 'web-pwa-polisher', epoch: 4, host_id: 'desktop-dev-win', workspace_id: 'ws_web_pwa', harness_id: 'devin', pid: 48212, fencing_token: 27, last_event_kind: 'tool_result', last_event_ts: iso(4e3), last_event_seq: 38, updated_at: iso(4e3), budget: { usd: 0.118, acu: 0, quota_units: 0, turns: 9 } }),
  orderRow('wo_2b7de1', 'QUEUED', 9 * 60e3, { host_id: 'desktop-dev-win', workspace_id: 'ws_harness', budget: { usd: 0.05, acu: 0, quota_units: 3, turns: 4 } }),
  orderRow('wo_9c4f02', 'QUEUED', 14 * 60e3, { bot_slug: 'curator-nightly' }),
  orderRow('wo_7a1e58', 'PAUSED', 31 * 60e3, { epoch: 3, host_id: 'oracle-vps-1', workspace_id: 'ws_swarm', harness_id: 'botex', pid: 9041, fencing_token: 12, status_reason: 'paused from cockpit', updated_at: iso(6 * 60e3), budget: { usd: 0.031, acu: 0, quota_units: 0, turns: 2 } }),
  orderRow('wo_d2b673', 'BLOCKED', 47 * 60e3, { epoch: 2, bot_slug: 'web-pwa-polisher', host_id: 'desktop-dev-win', workspace_id: 'ws_harness', harness_id: 'zcode', pid: 51007, fencing_token: 19, status_reason: 'approval_required: exec not granted', last_event_kind: 'waiting_for_input', last_event_ts: iso(40 * 60e3), last_event_seq: 9, updated_at: iso(40 * 60e3) }),
  orderRow('wo_6c95b4', 'NEEDS_HUMAN', 22 * 60e3, { epoch: 2, host_id: 'oracle-vps-1', workspace_id: 'ws_swarm', harness_id: 'botex', status_reason: 'awaiting operator approval', last_event_kind: 'approval_requested', last_event_ts: iso(3 * 60e3), last_event_seq: 5, updated_at: iso(3 * 60e3) }),
  orderRow('wo_e08a17', 'DONE', 3 * 3600e3, { epoch: 2, host_id: 'desktop-dev-win', workspace_id: 'ws_harness', harness_id: 'devin', last_event_kind: 'exited', last_event_ts: iso(3 * 3600e3 - 60e3), last_event_seq: 21, budget: { usd: 0.204, acu: 0, quota_units: 0, turns: 12 } }),
  orderRow('wo_3f51d0', 'DONE', 7 * 3600e3, { epoch: 1, host_id: 'oracle-vps-1', workspace_id: 'ws_swarm', harness_id: 'botex', last_event_kind: 'exited', last_event_ts: iso(7 * 3600e3 - 30e3), last_event_seq: 14, budget: { usd: 0.077, acu: 0, quota_units: 0, turns: 6 } }),
  orderRow('wo_b9c4e2', 'FAILED', 11 * 3600e3, { epoch: 3, bot_slug: 'web-pwa-polisher', host_id: 'desktop-dev-win', workspace_id: 'ws_web_pwa', harness_id: 'devin', status_reason: 'exit_code=2 after 3 attempts', last_event_kind: 'exited', last_event_ts: iso(11 * 3600e3 - 5e3), last_event_seq: 17 }),
  orderRow('wo_47d7f5', 'CANCELLED', 26 * 3600e3, { epoch: 2, status_reason: 'cancelled from cockpit', last_event_kind: 'harness_cancel_task', last_event_ts: iso(26 * 3600e3 - 10e3), last_event_seq: 6 }),
  orderRow('wo_a16e08', 'FENCED', 2 * 86400e3, { epoch: 6, host_id: 'laptop-dev-roam', workspace_id: 'ws_harness', harness_id: 'devin', status_reason: 'stale epoch rejected', last_event_kind: 'fenced', last_event_seq: 11 }),
  orderRow('wo_5823ba', 'DONE', 3 * 86400e3, { epoch: 1, host_id: 'oracle-vps-1', workspace_id: 'ws_swarm', harness_id: 'botex', last_event_kind: 'exited', last_event_seq: 9, budget: { usd: 0.012, acu: 0, quota_units: 0, turns: 2 } }),
]

const WORK_ORDER_EVENTS = (() => {
  const mk = (order_id, workspace_id, seq, sAgo, kind, data = {}) => ({ order_id, workspace_id, seq, kind, ts: new Date(now - sAgo * 1000).toISOString(), data })
  const running = [
    mk('wo_5f3a9c', 'ws_web_pwa', 1, 3120, 'dispatched', { harness_id: 'devin', epoch: 4 }),
    mk('wo_5f3a9c', 'ws_web_pwa', 2, 3118, 'spawned', { harness_id: 'devin', pid: 48212, mode: 'edit' }),
  ]
  let seq = 2
  for (let turn = 1; turn <= 7; turn += 1) {
    for (const [kind, data] of [
      ['turn_started', { turn }],
      ['tool_call', { tool: turn % 2 ? 'read_file' : 'write_file', target: 'web/src/views/TasksView.vue' }],
      ['tool_result', { ok: true, note: turn === 3 ? 'długi identyfikator bez spacji dla testu zawijania: ' + 'z'.repeat(110) : 'ok' }],
      ['usage', { turn, cost_usd: 0.013 * turn }],
      ['turn_completed', { turn }],
    ]) {
      seq += 1
      running.push(mk('wo_5f3a9c', 'ws_web_pwa', seq, 3100 - seq * 80, kind, data))
    }
  }
  return {
    wo_5f3a9c: running,
    wo_d2b673: [
      mk('wo_d2b673', 'ws_harness', 1, 2820, 'dispatched', { harness_id: 'zcode', epoch: 2 }),
      mk('wo_d2b673', 'ws_harness', 2, 2819, 'spawned', { harness_id: 'zcode', pid: 51007 }),
      mk('wo_d2b673', 'ws_harness', 3, 2400, 'waiting_for_input', { reason: 'approval_required: exec not granted' }),
    ],
    wo_e08a17: [
      mk('wo_e08a17', 'ws_harness', 1, 3 * 3600 - 20, 'dispatched', { harness_id: 'devin', epoch: 2 }),
      mk('wo_e08a17', 'ws_harness', 2, 3 * 3600 - 60, 'exited', { returncode: 0 }),
    ],
  }
})()

function storeOrderEvent(ev) {
  const list = (WORK_ORDER_EVENTS[ev.order_id] ||= [])
  const { host_id: _host, ...stored } = ev
  list.push(stored)
  if (list.length > 200) list.splice(0, list.length - 200)
}

const WATCH_POLICY = {
  enabled: true,
  dnd: false,
  delivery_mode: 'silent_osd',
  bystander_privacy: false,
  quiet_hours_start: null,
  quiet_hours_end: null,
  rate_limit_seconds: 30,
  allowed_kinds: ['order_done', 'order_blocked', 'approval_required'],
}

// --- Edge hosts / swarm fixtures -------------------------------------------
// Shapes mirror the real backend exactly: devices/tokens/leases carry epoch
// SECONDS (floats, time.time()), harnesses/workspaces carry ISO strings.

const EDGE_DEVICES = [
  { device_id: 'desktop-dev-win', workspace_id: 'ws_harness', jti: 'jti_a1', healthy: true, can_delegate: true, connected_at: epochS(3 * 3600e3), last_seen_at: epochS(15e3), pending_calls: 2, protocol_version: '1.4', client_version: 'botex-edge/2.2.5 win64', capabilities: { allow_exec: true, allow_destructive: false, harness_spawn: true, max_output_bytes: 65536, allowed_tools: ['exec_command', 'read_file', 'patch_file'], delegation: { enabled: true, skills: [{ name: 'build-resolver', sha256: 'ab12cd', read_only: false }] } } },
  { device_id: 'oracle-vps-1', workspace_id: 'ws_swarm', jti: 'jti_b2', healthy: true, can_delegate: false, connected_at: epochS(26 * 3600e3), last_seen_at: epochS(45e3), pending_calls: 0, protocol_version: '1.4', client_version: 'botex-edge/2.2.5 linux', capabilities: { allow_exec: true, allow_destructive: false, harness_spawn: true, max_output_bytes: 65536, allowed_tools: ['exec_command'], delegation: { enabled: false, skills: [] } } },
  { device_id: 'laptop-dev-roam', workspace_id: 'ws_harness', jti: 'jti_c3', healthy: false, can_delegate: false, connected_at: epochS(4 * 86400e3), last_seen_at: epochS(4 * 86400e3 + 3600e3), pending_calls: 0, protocol_version: '1.3', client_version: 'botex-edge/2.2.3 win64', capabilities: { allow_exec: false, allow_destructive: false, harness_spawn: false, max_output_bytes: 16384, allowed_tools: [], delegation: { enabled: false, skills: [] } } },
]

const HOST_WORKSPACES = {
  'desktop-dev-win': [
    { workspace_id: 'ws_harness', label: 'harness', state: 'enrolled', connected: true, last_seen: iso(20e3) },
    { workspace_id: 'ws_web_pwa', label: 'web-pwa', state: 'enrolled', connected: true, last_seen: iso(95e3) },
    { workspace_id: 'ws_experimental', label: '', state: 'candidate', connected: false, last_seen: iso(2 * 86400e3) },
  ],
  'oracle-vps-1': [
    { workspace_id: 'ws_swarm', label: 'swarm', state: 'enrolled', connected: true, last_seen: iso(50e3) },
  ],
  'laptop-dev-roam': [],
}

const HOST_HARNESSES = {
  'desktop-dev-win': [
    { host_id: 'desktop-dev-win', harness_id: 'devin', transport: 'wss', status: 'online', last_seen: iso(30e3), age_s: 30, capabilities: { exec: true, patch: true, destructive: false }, limits: { unit: 'requests', used: 312, remaining: 688, limit: 1000, reset_at: iso(-6 * 3600e3), window_s: 86400, source: 'nvidia', confidence: 'exact', collected_at: iso(30e3) } },
    { host_id: 'desktop-dev-win', harness_id: 'zcode', transport: 'wss', status: 'stale', last_seen: iso(38 * 60e3), age_s: 2280, capabilities: { exec: true, patch: true }, limits: { unit: 'tokens', used: 412000, remaining: null, limit: null, reset_at: null, window_s: null, source: 'openrouter', confidence: 'estimated', collected_at: iso(38 * 60e3) } },
  ],
  'oracle-vps-1': [
    { host_id: 'oracle-vps-1', harness_id: 'botex', transport: 'wss', status: 'online', last_seen: iso(12e3), age_s: 12, capabilities: { exec: true, patch: true, destructive: false }, limits: { unit: 'unknown', used: null, remaining: null, limit: null, reset_at: null, window_s: null, source: '', confidence: 'unknown', collected_at: iso(12e3) } },
  ],
  'laptop-dev-roam': [],
}

const EDGE_TOKENS = [
  { jti: 'jti_a1', device_id: 'desktop-dev-win', workspace_id: 'ws_harness', scopes: ['task_pull', 'result_push', 'delegate_local:ws_harness'], issued_at: epochS(20 * 86400e3), expires_at: epochS(-10 * 86400e3), revoked: false, label: 'desktop primary' },
  { jti: 'jti_b2', device_id: 'oracle-vps-1', workspace_id: 'ws_swarm', scopes: ['task_pull', 'result_push'], issued_at: epochS(5 * 86400e3), expires_at: epochS(-25 * 86400e3), revoked: false, label: 'oracle vps' },
  { jti: 'jti_c3', device_id: 'laptop-dev-roam', workspace_id: 'ws_harness', scopes: ['task_pull'], issued_at: epochS(60 * 86400e3), expires_at: epochS(2 * 86400e3), revoked: true, label: 'old laptop token' },
]

const BOTS = [
  { slug: 'sentinel', namespace: 'swarm', role_desc: 'Watchdog: lease fencing, stale epoch rejection, supervisor ledger sweeps', instructions_path: null, status: 'active', brief_budget_tokens: 2048, created_at: iso(40 * 86400e3), updated_at: iso(2 * 3600e3) },
  { slug: 'curator-nightly', namespace: 'swarm', role_desc: 'Nightly memory synthesis, lesson promotion, skill crystallization drafts', instructions_path: null, status: 'active', brief_budget_tokens: 4096, created_at: iso(35 * 86400e3), updated_at: iso(9 * 3600e3) },
  { slug: 'web-pwa-polisher', namespace: 'web', role_desc: 'PWA UX iteration worker (impeccable plans 082-087)', instructions_path: null, status: 'paused', brief_budget_tokens: 2048, created_at: iso(10 * 86400e3), updated_at: iso(1 * 86400e3) },
]

const BOT_LEASES = {
  sentinel: [
    { lease_key: 'lk_sentinel_desktop', bot_slug: 'sentinel', host_id: 'desktop-dev-win', scope_path: 'edge://ws_harness/ws_harness', fencing_token: 14, expires_at: epochS(-540e3), summary: 'Fencing lease for watchdog sweeps' },
    { lease_key: 'lk_sentinel_oracle', bot_slug: 'sentinel', host_id: 'oracle-vps-1', scope_path: 'edge://ws_swarm/ws_swarm', fencing_token: 7, expires_at: epochS(-480e3), summary: 'Oracle VPS lease' },
  ],
  'curator-nightly': [
    { lease_key: 'lk_curator_desktop', bot_slug: 'curator-nightly', host_id: 'desktop-dev-win', scope_path: 'edge://ws_harness/ws_harness', fencing_token: 3, expires_at: epochS(1800e3), summary: 'EXPIRED lease left after aborted night-pulse' },
  ],
  'web-pwa-polisher': [],
}

// Derive graph + backlinks from MEMORY wikilinks
const WIKILINK_RE = /\[\[(mem_[a-z0-9]+)\]\]/g
const nodeById = new Map(MEMORY.map((m) => [m.memory_id, m]))
const edges = []
const backlinks = new Map()
for (const m of MEMORY) {
  const targets = [...m.content.matchAll(WIKILINK_RE)].map((x) => x[1]).filter((id) => nodeById.has(id))
  for (const t of targets) {
    edges.push({ source: m.memory_id, target: t, kind: 'wikilink' })
    if (!backlinks.has(t)) backlinks.set(t, [])
    backlinks.get(t).push(m.memory_id)
  }
}
const outDeg = new Map(), inDeg = new Map()
for (const e of edges) { outDeg.set(e.source, (outDeg.get(e.source) || 0) + 1); inDeg.set(e.target, (inDeg.get(e.target) || 0) + 1) }
const GRAPH_NODES = MEMORY.map((m) => ({
  id: m.memory_id, title: m.title, kind: m.kind, tags: m.tags, status: m.status,
  compiled_truth: m.compiled_truth, timestamp: m.updated_at, scope: m.scope, project: m.project,
  in_degree: inDeg.get(m.memory_id) || 0, out_degree: outDeg.get(m.memory_id) || 0,
}))
const GRAPH = {
  ok: true, nodes: GRAPH_NODES, edges,
  health: { total_nodes: GRAPH_NODES.length, total_edges: edges.length, broken_count: 0, orphan_count: 3, cycle_count: 0, is_healthy: true, broken_links: [], orphans: ['mem_c9d1a3', 'mem_b8c0f2', 'mem_a7b9e1'], cycles: [] },
}

const MEMORY_PROJECTS = (() => {
  const counts = {}
  for (const m of MEMORY) counts[m.project || 'default'] = (counts[m.project || 'default'] || 0) + 1
  return { ok: true, projects: Object.entries(counts).map(([project, count]) => ({ project, count })), total: MEMORY.length }
})()

// ---------------------------------------------------------------------------
// Router
// ---------------------------------------------------------------------------

const json = (res, code, body, headers = {}) => {
  res.writeHead(code, { 'Content-Type': 'application/json; charset=utf-8', 'Access-Control-Allow-Origin': '*', ...headers })
  res.end(JSON.stringify(body))
}

function readBody(req) {
  return new Promise((resolve) => {
    let data = ''
    req.on('data', (c) => { data += c })
    req.on('end', () => { try { resolve(data ? JSON.parse(data) : {}) } catch { resolve({}) } })
  })
}

const catalogHeaders = {
  'X-Catalog-Stale': 'false',
  'X-Catalog-Fetched-At': String(now),
  'X-Catalog-Age-Seconds': '3600',
}

function route(method, pathname, query, body, res) {
  const p = query.get('provider') || 'openrouter'

  if (method === 'GET' && pathname === '/api/health') return json(res, 200, { status: 'healthy', version: '2.2.5-mock', uptime_s: Math.floor((Date.now() - BOOT) / 1000), timestamp: new Date().toISOString() })
  if (method === 'GET' && pathname === '/api/wallet') return json(res, 200, WALLET_FIXTURES[p] || { ...WALLET_FIXTURES.openrouter, provider: p, supported: false, error: `mock: unknown provider ${p}` })
  if (method === 'GET' && pathname === '/api/key/status') return json(res, 200, KEY_STATUS_FIXTURES[p] || { ...KEY_STATUS_FIXTURES.openrouter, provider: p, supported: false, error: `mock: unknown provider ${p}` })
  if (method === 'GET' && pathname === '/api/rate_limits') return json(res, 200, RATE_LIMITS)
  if (method === 'GET' && pathname === '/api/models') return json(res, 200, MODELS, catalogHeaders)
  if (method === 'GET' && pathname === '/api/models/recommended') {
    const task = query.get('task_type') || 'coding'
    const limit = Number(query.get('limit') || 5)
    return json(res, 200, (RECOMMENDED_BY_TASK[task] || RECOMMENDED_BY_TASK.coding).slice(0, limit))
  }
  if (method === 'GET' && pathname === '/api/analytics') return json(res, 200, { ...ANALYTICS, period: query.get('period') || 'all' })
  if (method === 'GET' && pathname === '/api/learning/status') return json(res, 200, LEARNING_STATUS)
  if (method === 'GET' && pathname === '/api/memory/projects') return json(res, 200, MEMORY_PROJECTS)
  if (method === 'GET' && pathname === '/api/memory/graph') return json(res, 200, GRAPH)
  if (method === 'GET' && pathname === '/api/memory/backlinks') {
    const id = query.get('memory_id') || ''
    const srcs = backlinks.get(id) || []
    return json(res, 200, { ok: true, target_id: id, count: srcs.length, backlinks: srcs.map((sid) => { const m = nodeById.get(sid); return m ? { id: m.memory_id, title: m.title, kind: m.kind, tags: m.tags, status: m.status, compiled_truth: m.compiled_truth, timestamp: m.updated_at, scope: m.scope } : null }).filter(Boolean) })
  }
  if (method === 'GET' && pathname === '/api/memory') {
    const mid = query.get('memory_id')
    if (mid) {
      const m = nodeById.get(mid)
      return m ? json(res, 200, { ok: true, entry: m }) : json(res, 404, { ok: false, error: `mock: unknown memory_id ${mid}` })
    }
    let results = MEMORY
    const scope = query.get('scope')
    if (scope && scope !== 'all') results = results.filter((m) => m.scope === scope)
    const kind = query.get('kind'); if (kind) results = results.filter((m) => m.kind === kind)
    const tag = query.get('tag'); if (tag) results = results.filter((m) => m.tags.includes(tag))
    const project = query.get('project'); if (project) results = results.filter((m) => m.project === project)
    const q = (query.get('query') || '').toLowerCase()
    if (q) results = results.filter((m) => (m.title + ' ' + m.content).toLowerCase().includes(q))
    return json(res, 200, { ok: true, results, total: results.length })
  }
  if (method === 'POST' && pathname === '/api/memory') {
    const id = 'mem_' + randomUUID().slice(0, 6)
    MEMORY.push({ memory_id: id, title: body.title || 'Nowa notatka', content: body.content || '', kind: body.kind || 'context', tags: body.tags || [], scope: body.scope || 'local', project: body.project || 'default', status: 'candidate', confidence: 0.4, compiled_truth: false, origin: 'pwa-mock', created_at: new Date().toISOString(), updated_at: new Date().toISOString() })
    return json(res, 200, { ok: true, memory_id: id, path: `.botex/memory/${id}.md` })
  }
  if (method === 'DELETE' && pathname.startsWith('/api/memory/')) {
    const id = decodeURIComponent(pathname.slice('/api/memory/'.length))
    const i = MEMORY.findIndex((m) => m.memory_id === id)
    if (i >= 0) MEMORY.splice(i, 1)
    return json(res, 200, { ok: true, memory_id: id, deleted: i >= 0 })
  }
  if (method === 'GET' && pathname === '/api/curator/status') return json(res, 200, CURATOR_STATUS)
  if (method === 'POST' && pathname === '/api/curator/run') return json(res, 200, { ok: true, run_id: 'cur_mock_' + Date.now(), status: 'completed', summary: 'mock curator run — no LLM calls' })
  if (method === 'GET' && pathname === '/api/approvals') return json(res, 200, APPROVALS)
  if (method === 'POST' && pathname.startsWith('/api/approvals/') && pathname.endsWith('/decide')) return json(res, 200, { ok: true, action_id: pathname.split('/')[3], approved: !!body.approved, reason: body.reason || '' })
  if (method === 'GET' && pathname === '/api/truth-proposals') {
    const status = query.get('status')
    return json(res, 200, { ok: true, proposals: status ? TRUTH_PROPOSALS.proposals.filter((t) => t.status === status) : TRUTH_PROPOSALS.proposals, count: TRUTH_PROPOSALS.proposals.length })
  }
  if (method === 'GET' && pathname === '/api/truth-proposals/stats') return json(res, 200, TRUTH_STATS)
  if (method === 'POST' && pathname.startsWith('/api/truth-proposals/') && pathname.endsWith('/decide')) return json(res, 200, { ok: true, id: pathname.split('/')[3], status: body.decision === 'accept' ? 'accepted' : 'rejected', applied: false, target_id: '' })
  if (method === 'POST' && pathname === '/api/truth-proposals/seed-legacy') return json(res, 200, { ok: true, seeded: 0, skipped: 0, errors: 0 })
  if (method === 'GET' && pathname === '/api/chat/sessions') return json(res, 200, { sessions: CHAT_SESSIONS.map(({ messages, ...s }) => s), count: CHAT_SESSIONS.length })
  if (method === 'GET' && pathname.startsWith('/api/chat/sessions/')) {
    const id = decodeURIComponent(pathname.split('/').pop())
    const s = CHAT_SESSIONS.find((x) => x.session_id === id)
    return s ? json(res, 200, s) : json(res, 404, { detail: `mock: unknown session ${id}` })
  }
  if (method === 'DELETE' && pathname.startsWith('/api/chat/sessions/')) return json(res, 200, { ok: true, session_id: pathname.split('/').pop() })
  if (method === 'POST' && pathname.endsWith('/save_to_memory')) return json(res, 200, { ok: true, memory_id: 'mem_' + randomUUID().slice(0, 6), path: '.botex/memory/export.md' })
  if (method === 'POST' && pathname === '/api/blackbox/incidents') {
    const actor = body.offender || 'nvidia/nemotron-3-ultra-550b-a55b:free'
    return json(res, 201, { ok: true, incident_id: 'inc_' + randomUUID().slice(0, 6), actor_agent: actor, source: 'operator', reported_by: 'operator_pwa', violation_code: body.violation_code || 'SEC_01', severity: body.severity || 'REJECT' })
  }
  if (method === 'GET' && pathname === '/api/tasks') return json(res, 200, TASKS)
  const taskMatch = pathname.match(/^\/api\/tasks\/([^/]+)(\/events|\/cancel)?$/)
  if (taskMatch) {
    const id = decodeURIComponent(taskMatch[1])
    const row = TASK_ROWS.find((t) => t.task_id === id)
    if (!row) return json(res, 404, { detail: `Task '${id}' not found.` })
    if (method === 'GET' && !taskMatch[2]) return json(res, 200, TASK_DETAILS[id])
    if (method === 'GET' && taskMatch[2] === '/events') {
      const since = Number(query.get('since'))
      const all = TASK_EVENTS[id] || []
      const events = since > 0 ? all.filter((e) => e.seq > since) : all
      return json(res, 200, { events, min_seq: all.length ? all[0].seq : null, dropped: 0 })
    }
    if (method === 'POST' && taskMatch[2] === '/cancel') {
      row.status = 'CANCELLED'
      row.finished_at = Date.now() / 1000
      return json(res, 200, { ok: true, task_id: id, status: 'CANCELLED', message: 'Cancelled (mock).' })
    }
  }
  if (method === 'GET' && pathname === '/api/swarm/orders') {
    let list = WORK_ORDERS
    const status = query.get('status')
    const botSlug = query.get('bot_slug')
    if (status) list = list.filter((o) => o.status === status.toUpperCase())
    if (botSlug) list = list.filter((o) => o.bot_slug === botSlug)
    list = list.slice(0, Math.max(1, Number(query.get('limit') || 100)))
    return json(res, 200, { ok: true, orders: list, count: list.length })
  }
  if (method === 'POST' && pathname === '/api/swarm/orders') {
    const orderId = String(body.order_id || '').trim() || 'wo-' + randomUUID().slice(0, 8)
    if (WORK_ORDERS.some((x) => x.order_id === orderId)) {
      return json(res, 409, { detail: `WorkOrder '${orderId}' already exists.` })
    }
    const ts = new Date().toISOString()
    const payload = body.payload && typeof body.payload === 'object' ? body.payload : {}
    const created = {
      order_id: orderId,
      bot_slug: String(body.bot_slug || ''),
      host_id: body.host_id ? String(body.host_id) : undefined,
      workspace_id: payload.workspace_id ? String(payload.workspace_id) : undefined,
      status: String(body.status || 'QUEUED').toUpperCase(),
      epoch: 0,
      created_at: ts,
      updated_at: ts,
      ...payload,
    }
    WORK_ORDERS.unshift(created)
    return json(res, 201, { ok: true, order_id: created.order_id, status: created.status, epoch: created.epoch })
  }
  if (method === 'POST' && pathname === '/api/swarm/orders/reconcile') {
    const dryRun = body.dry_run !== false
    const includeAll = Boolean(body.include_all)
    const candidates = WORK_ORDERS.filter((o) => o.status === 'QUEUED').map((o) => o.order_id)
    const cancelled = []
    if (!dryRun) {
      for (const o of WORK_ORDERS) {
        if (candidates.includes(o.order_id)) {
          o.status = 'CANCELLED'
          o.updated_at = new Date().toISOString()
          cancelled.push(o.order_id)
        }
      }
    }
    return json(res, 200, {
      ok: true,
      scanned: WORK_ORDERS.length,
      candidates,
      cancelled,
      errors: [],
      dry_run: dryRun,
      include_all: includeAll,
    })
  }
  if (method === 'POST' && pathname.startsWith('/api/swarm/orders/') && pathname.endsWith('/triage')) {
    const orderId = decodeURIComponent(pathname.split('/')[4])
    const order = WORK_ORDERS.find((o) => o.order_id === orderId)
    if (!order) return json(res, 404, { detail: 'mock: unknown order' })
    order.bot_slug = order.bot_slug || 'ops-sentinel'
    order.updated_at = new Date().toISOString()
    return json(res, 200, {
      ok: true,
      order_id: order.order_id,
      bot_slug: order.bot_slug,
      matches: [{ bot_slug: order.bot_slug, score: 0.92 }],
      decision: 'assign_hold',
      reason: 'Matched ops-sentinel; awaiting operator dispatch.',
      resolved_harness: 'botex',
      order: { ...order },
    })
  }
  const orderMatch = pathname.match(/^\/api\/swarm\/orders\/([^/]+)(\/(pause|resume|cancel|fence|dispatch))?$/)
  if (orderMatch) {
    const id = decodeURIComponent(orderMatch[1])
    const o = WORK_ORDERS.find((x) => x.order_id === id)
    if (!o) return json(res, 404, { detail: `WorkOrder '${id}' not found.` })
    const action = orderMatch[3]
    if (method === 'GET' && !action) {
      return json(res, 200, { ok: true, order: { ...o }, events: (WORK_ORDER_EVENTS[id] || []).slice(-200) })
    }
    if (method === 'POST' && action) {
      const ts = new Date().toISOString()
      if (action === 'dispatch') {
        Object.assign(o, { host_id: body.host_id, workspace_id: body.workspace_id, harness_id: body.harness_id, status: 'RUNNING', epoch: o.epoch + 1, verification_pending: false, updated_at: ts })
      } else if (action === 'fence') {
        Object.assign(o, { status: body.status || 'FENCED', epoch: o.epoch + 1, status_reason: body.reason || 'fenced from cockpit', updated_at: ts })
        return json(res, 200, { ok: true, order_id: id, epoch: o.epoch, status: o.status })
      } else {
        Object.assign(o, { status: { pause: 'PAUSED', resume: 'RUNNING', cancel: 'CANCELLED' }[action], epoch: o.epoch + 1, updated_at: ts })
      }
      return json(res, 200, { ok: true, order: { ...o } })
    }
  }
  if (method === 'GET' && pathname === '/api/swarm/channels/related') {
    const topic = (query.get('topic') || '').trim().toLowerCase()
    const matchedChannels = topic
      ? MOCK_CHANNELS.filter(
          (c) =>
            c.name.toLowerCase().includes(topic) ||
            c.topic.toLowerCase().includes(topic) ||
            c.channel_id.toLowerCase().includes(topic)
        )
      : []
    const matchedVault = topic
      ? MEMORY.filter(
          (m) =>
            m.title.toLowerCase().includes(topic) ||
            m.content.toLowerCase().includes(topic)
        )
          .slice(0, 5)
          .map((m) => ({
            memory_id: m.memory_id,
            title: m.title,
            kind: m.kind,
            snippet: m.content.slice(0, 120)
          }))
      : []
    return json(res, 200, {
      ok: true,
      topic: query.get('topic') || '',
      channels: matchedChannels,
      vault: matchedVault,
      count: matchedChannels.length + matchedVault.length
    })
  }
  const finalizeChannelMatch = pathname.match(/^\/api\/swarm\/channels\/([^/]+)\/finalize$/)
  if (method === 'POST' && finalizeChannelMatch) {
    const channelId = decodeURIComponent(finalizeChannelMatch[1])
    const ch = MOCK_CHANNELS.find((c) => c.channel_id === channelId)
    if (!ch) return json(res, 404, { detail: `Channel '${channelId}' not found.` })
    if (ch.status === 'closed' && ch.memory_id) {
      return json(res, 200, { ok: true, channel_id: channelId, memory_id: ch.memory_id, status: 'closed', already: true })
    }
    ch.status = 'closed'
    ch.memory_id = ch.memory_id || `mem_fin_${channelId.replace(/[^a-zA-Z0-9]/g, '').slice(0, 8)}`
    ch.closed_at = iso(0)
    ch.updated_at = ch.closed_at
    return json(res, 200, { ok: true, channel_id: channelId, memory_id: ch.memory_id, status: 'closed', already: false })
  }
  if (method === 'GET' && pathname === '/api/swarm/watch/policy') return json(res, 200, { ok: true, policy: WATCH_POLICY })
  if (method === 'PUT' && pathname === '/api/swarm/watch/policy') {
    for (const [k, v] of Object.entries(body || {})) {
      if (!(k in WATCH_POLICY)) continue
      if (v === null && !k.startsWith('quiet_hours_')) continue
      WATCH_POLICY[k] = v
    }
    return json(res, 200, { ok: true, policy: WATCH_POLICY })
  }
  if (method === 'POST' && pathname === '/api/mock/emit') return json(res, 200, emitRealtime(body))
  if (method === 'GET' && pathname === '/api/skills') return json(res, 200, { ok: true, count: 0, skills: [], skills_dir: '.botex/skills' })
  if (method === 'GET' && pathname === '/api/plugins') return json(res, 200, { ok: true, plugins: { local: [], global: [], staging: [] }, index_markdown: { local: '', global: '' } })
  if (method === 'GET' && pathname === '/api/edge/devices') return json(res, 200, { ok: true, devices: EDGE_DEVICES })
  if (method === 'GET' && pathname === '/api/edge/freezes') return json(res, 200, { ok: true, freezes: WORKSPACE_FREEZES, count: WORKSPACE_FREEZES.length })
  if (method === 'POST' && pathname.startsWith('/api/edge/freezes/') && pathname.endsWith('/unfreeze')) {
    const freezeId = decodeURIComponent(pathname.split('/')[4])
    const idx = WORKSPACE_FREEZES.findIndex((f) => f.freeze_id === freezeId)
    if (idx < 0) return json(res, 404, { detail: 'mock: unknown freeze' })
    const [unfrozen] = WORKSPACE_FREEZES.splice(idx, 1)
    return json(res, 200, { ok: true, cleared_by: 'operator_pwa', unfrozen })
  }
  if (method === 'GET' && pathname.startsWith('/api/edge/hosts/') && pathname.endsWith('/workspaces')) {
    const hostId = decodeURIComponent(pathname.split('/')[4])
    const ws = HOST_WORKSPACES[hostId] || []
    return json(res, 200, { ok: true, host_id: hostId, workspaces: ws, count: ws.length })
  }
  if (method === 'GET' && pathname.startsWith('/api/edge/hosts/') && pathname.endsWith('/harnesses')) {
    const hostId = decodeURIComponent(pathname.split('/')[4])
    const hs = HOST_HARNESSES[hostId] || []
    return json(res, 200, { ok: true, host_id: hostId, harnesses: hs, count: hs.length })
  }
  if (method === 'GET' && pathname === '/api/edge/tokens') return json(res, 200, { ok: true, tokens: EDGE_TOKENS })
  if (method === 'POST' && pathname === '/api/edge/tokens') return json(res, 200, { ok: true, token: 'mock-edge-token-' + randomUUID(), record: { jti: 'jti_new', device_id: body.device_id || '', workspace_id: body.workspace_id || '', scopes: body.scopes || [], issued_at: Date.now() / 1000, expires_at: Date.now() / 1000 + (body.ttl_s || 2592000), revoked: false, label: body.label || '' } })
  if (method === 'POST' && pathname === '/api/edge/tokens/upgrade') return json(res, 200, { ok: true, token: 'mock-edge-token-' + randomUUID(), record: { jti: 'jti_upg', device_id: body.device_id || '', workspace_id: body.workspace_id || '', scopes: body.scopes || [], issued_at: Date.now() / 1000, expires_at: Date.now() / 1000 + (body.ttl_s || 2592000), revoked: false, label: body.label || '' }, revoked_jtis: [body.jti || ''], disconnected_sessions: 1 })
  if (method === 'DELETE' && pathname.startsWith('/api/edge/tokens/')) return json(res, 200, { ok: true, jti: pathname.split('/').pop(), revoked: true, existed: true, disconnected_sessions: 1 })
  if (method === 'GET' && pathname === '/api/bots') {
    const total = Object.values(BOT_LEASES).flat().filter((l) => l.expires_at > Date.now() / 1000).length
    return json(res, 200, { ok: true, schema_version: 5, bots: BOTS, active_leases_count: total })
  }
  if (method === 'GET' && pathname.startsWith('/api/bots/') && !pathname.endsWith('/brief')) {
    const slug = decodeURIComponent(pathname.split('/')[3])
    const bot = BOTS.find((b) => b.slug === slug)
    if (!bot) return json(res, 404, { detail: `mock: unknown bot ${slug}` })
    return json(res, 200, { ok: true, bot, leases: (BOT_LEASES[slug] || []).filter((l) => l.expires_at > Date.now() / 1000) })
  }
  if (method === 'GET' && pathname === '/api/recipes') {
    return json(res, 200, MOCK_RECIPES)
  }
  if (method === 'GET' && pathname === '/api/blackbox/rap-sheet') {
    const windowDays = Math.max(1, Math.min(365, Number(query.get('window_days') || '30') || 30))
    const limit = Math.max(1, Math.min(200, Number(query.get('limit') || '20') || 20))
    const actor = (query.get('actor_agent') || '').trim()
    const ws = (query.get('workspace_dir') || '').trim()
    const cutoffMs = Date.now() - windowDays * 86400e3
    const filtered = BLACKBOX_INCIDENTS.filter((inc) => {
      if (new Date(inc.timestamp).getTime() < cutoffMs) return false
      if (actor && inc.actor_agent !== actor) return false
      if (ws && inc.workspace_id !== ws) return false
      return true
    }).slice(0, limit)
    const countsByCode = {}
    const countsBySeverity = {}
    for (const inc of filtered) {
      countsByCode[inc.violation_code] = (countsByCode[inc.violation_code] || 0) + 1
      countsBySeverity[inc.severity] = (countsBySeverity[inc.severity] || 0) + 1
    }
    return json(res, 200, {
      ok: true,
      actor_agent: actor,
      workspace_id: ws,
      window_days: windowDays,
      total_incidents: filtered.length,
      counts_by_code: countsByCode,
      counts_by_severity: countsBySeverity,
      incidents: filtered,
    })
  }
  if (method === 'GET' && pathname === '/api/backlog') {
    const statusFilter = (query.get('status') || '').trim().toLowerCase()
    const wsFilter = (query.get('workspace_id') || '').trim()
    if (statusFilter && !BACKLOG_VALID_STATUSES.has(statusFilter)) {
      return json(res, 400, { detail: { ok: false, error: 'invalid_status' } })
    }
    const items = BACKLOG_ITEMS.filter((it) => {
      if (statusFilter && it.status !== statusFilter) return false
      if (wsFilter && it.workspace_id !== wsFilter) return false
      return true
    })
    return json(res, 200, { ok: true, items, count: items.length })
  }
  if (method === 'POST' && pathname === '/api/backlog') {
    const statusVal = String(body.status || 'pending').trim().toLowerCase()
    if (!BACKLOG_VALID_STATUSES.has(statusVal)) {
      return json(res, 400, { detail: { ok: false, error: 'invalid_status' } })
    }
    const parsedObj =
      body.parsed_work_order && typeof body.parsed_work_order === 'object'
        ? body.parsed_work_order
        : {}
    const item = {
      item_id: String(body.item_id || '').trim() || 'bl-' + randomUUID().slice(0, 8),
      host_origin: 'operator@pwa',
      workspace_id: String(body.workspace_id || '').trim(),
      repo_hint: String(body.repo_hint || '').trim(),
      transcript_masked: String(body.transcript_masked || body.transcript || '').trim(),
      parsed_work_order_json: JSON.stringify(parsedObj),
      parsed_work_order: parsedObj,
      status: statusVal,
      created_at: new Date().toISOString(),
      expires_at: new Date(Date.now() + 7 * 86400e3).toISOString(),
    }
    BACKLOG_ITEMS.unshift(item)
    return json(res, 201, { ok: true, ...item })
  }
  if (method === 'PATCH' && pathname.startsWith('/api/backlog/')) {
    const itemId = decodeURIComponent(pathname.slice('/api/backlog/'.length))
    const item = BACKLOG_ITEMS.find((x) => x.item_id === itemId)
    if (!item) return json(res, 404, { detail: { ok: false, error: 'item_not_found' } })
    if (body.status !== undefined) {
      const nextStatus = String(body.status || '').trim().toLowerCase()
      if (!BACKLOG_VALID_STATUSES.has(nextStatus)) {
        return json(res, 400, { detail: { ok: false, error: 'invalid_status' } })
      }
      item.status = nextStatus
    }
    if (body.transcript_masked !== undefined) item.transcript_masked = String(body.transcript_masked)
    if (body.workspace_id !== undefined) item.workspace_id = String(body.workspace_id)
    if (body.repo_hint !== undefined) item.repo_hint = String(body.repo_hint)
    return json(res, 200, { ok: true, ...item })
  }
  if (method === 'DELETE' && pathname.startsWith('/api/backlog/')) {
    const itemId = decodeURIComponent(pathname.slice('/api/backlog/'.length))
    const idx = BACKLOG_ITEMS.findIndex((x) => x.item_id === itemId)
    if (idx < 0) return json(res, 404, { detail: { ok: false, error: 'item_not_found' } })
    BACKLOG_ITEMS.splice(idx, 1)
    return json(res, 200, { ok: true, item_id: itemId, deleted: true })
  }
  if (method === 'POST' && pathname === '/api/chat/abort') return json(res, 200, { ok: true })
  if (method === 'POST' && pathname === '/api/analytics/digest') return json(res, 200, { ok: true, text: 'mock digest', memory_id: 'mem_mock_digest' })
  if (method === 'POST' && pathname === '/api/chat') return streamChat(res, body)
  return json(res, 404, { detail: `mock-unimplemented: ${method} ${pathname}${query.size ? '?' + query : ''}` })
}

const MOCK_CHANNELS = [
  {
    channel_id: 'coord-deploy',
    name: 'Deployment coordination',
    topic: 'Oracle VPS deploy & health verification',
    participants: ['sentinel', 'curator-nightly'],
    acl_mode: 'participants',
    created_by: 'operator',
    created_at: iso(3600e3 * 6),
    updated_at: iso(1800e3),
    status: 'open'
  },
  {
    channel_id: 'arena-memory-freshness',
    name: 'Memory freshness review',
    topic: 'Recency decay and note expiry policy',
    participants: ['curator-nightly'],
    acl_mode: 'open',
    created_by: 'operator',
    created_at: iso(86400e3 * 2),
    updated_at: iso(3600e3 * 4),
    status: 'closed',
    memory_id: 'mem_a7b9e1',
    closed_at: iso(3600e3 * 4)
  }
]

const MOCK_RECIPES = [
  { name: 'planner', preferred_tier: 'reasoning', weights: { accuracy: 0.5, speed: 0.2, cost: 0.3 } },
  { name: 'reviewer', preferred_tier: 'balanced', weights: { accuracy: 0.6, speed: 0.2, cost: 0.2 } },
  { name: 'security-reviewer', preferred_tier: 'reasoning', weights: { accuracy: 0.7, speed: 0.1, cost: 0.2 } },
  { name: 'tdd', preferred_tier: 'coding', weights: { accuracy: 0.5, speed: 0.3, cost: 0.2 } },
]

const BLACKBOX_INCIDENTS = [
  {
    incident_id: 'inc_mock_01',
    timestamp: iso(3600e3 * 4),
    actor_agent: 'worker-coder',
    reported_by: 'operator',
    source: 'operator',
    workspace_id: 'ws_harness',
    skill_recipe: 'reviewer',
    violation_code: 'SEC_01',
    severity: 'high',
    evidence_snippet: 'Attempted to inspect restricted environment config before guard halt.',
    enforcement_action: 'warn',
  },
  {
    incident_id: 'inc_mock_02',
    timestamp: iso(86400e3 * 3),
    actor_agent: 'worker-planner',
    reported_by: 'ops-sentinel',
    source: 'sentinel',
    workspace_id: 'ws_pwa',
    skill_recipe: 'planner',
    violation_code: 'LOOP_01',
    severity: 'medium',
    evidence_snippet: 'Repeated identical search tool invocation 4 times without narrowing query.',
    enforcement_action: 'throttle',
  },
  {
    incident_id: 'inc_mock_03',
    timestamp: iso(86400e3 * 18),
    actor_agent: 'worker-tdd',
    reported_by: 'operator',
    source: 'operator',
    workspace_id: 'ws_harness',
    skill_recipe: 'tdd',
    violation_code: 'SCOPE_02',
    severity: 'low',
    evidence_snippet: 'Proposed edit to out-of-scope file; blocked by scope gate.',
    enforcement_action: 'log',
  },
]

const BACKLOG_VALID_STATUSES = new Set(['pending', 'deferred', 'dispatched', 'dismissed'])

const BACKLOG_ITEMS = [
  {
    item_id: 'bl-voice-01',
    host_origin: 'ears@workstation',
    workspace_id: 'ws_harness',
    repo_hint: 'harness',
    transcript_masked: 'Sprawdź flaky test w verify_gate i przygotuj diagnozę przed nocnym deployem',
    parsed_work_order_json: JSON.stringify({
      goal: 'Diagnose flaky verify_gate test before nightly deploy',
      workspace_id: 'ws_harness',
      mode_request: 'readonly',
    }),
    parsed_work_order: {
      goal: 'Diagnose flaky verify_gate test before nightly deploy',
      workspace_id: 'ws_harness',
      mode_request: 'readonly',
    },
    status: 'pending',
    created_at: iso(1800e3),
    expires_at: iso(-6 * 86400e3),
  },
  {
    item_id: 'bl-pwa-02',
    host_origin: 'operator@pwa',
    workspace_id: 'ws_pwa',
    repo_hint: 'web-pwa',
    transcript_masked: 'Zaktualizuj mapę i18n dla ustawień powiadomień Swarm Watch',
    parsed_work_order_json: JSON.stringify({
      goal: 'Audit Swarm Watch i18n keys',
      workspace_id: 'ws_pwa',
      mode_request: 'edit',
    }),
    parsed_work_order: {
      goal: 'Audit Swarm Watch i18n keys',
      workspace_id: 'ws_pwa',
      mode_request: 'edit',
    },
    status: 'deferred',
    created_at: iso(3600e3 * 5),
    expires_at: iso(-5 * 86400e3),
  },
  {
    item_id: 'bl-voice-03',
    host_origin: 'ears@workstation',
    workspace_id: 'ws_harness',
    repo_hint: 'harness',
    transcript_masked: 'Przejrzyj logi rotacji kluczy Edge z ostatniej doby',
    parsed_work_order_json: JSON.stringify({
      goal: 'Review Edge token rotation logs',
      workspace_id: 'ws_harness',
      mode_request: 'readonly',
    }),
    parsed_work_order: {
      goal: 'Review Edge token rotation logs',
      workspace_id: 'ws_harness',
      mode_request: 'readonly',
    },
    status: 'dispatched',
    created_at: iso(86400e3),
    expires_at: iso(-4 * 86400e3),
  },
]

const WORKSPACE_FREEZES = [
  {
    freeze_id: 'frz_mock01',
    workspace_key: 'edge:host-a/ws-alpha',
    workspace_ref: 'edge:host-a/ws-alpha',
    task_id: 'task_mock_freeze',
    reason: 'unverified_rollback',
    unconfirmed_files: ['src/example.ts'],
    exec_dirty: false,
    escalated_hitl_only: false,
    probe_failures: 0,
    created_at: new Date(Date.now() - 3600e3).toISOString(),
  },
]

const BOOT = Date.now()

function streamChat(res, body) {
  res.writeHead(200, {
    'Content-Type': 'text/event-stream; charset=utf-8',
    'Cache-Control': 'no-cache',
    'Connection': 'keep-alive',
    'Access-Control-Allow-Origin': '*',
  })
  const send = (obj) => res.write(`data: ${JSON.stringify(obj)}\n\n`)
  const reply = [
    'To jest **mock odpowiedź** — backend to `web/mock-server.mjs`.',
    'Żaden provider LLM nie został wywołany; dane pochodzą z deterministycznych fixture-ów.',
    'Stream kończy się `done` po kilku chunkach, więc UI renderuje pełny cykl: reasoning → content → tool → done.',
  ].join(' ')
  const steps = [
    () => send({ type: 'reasoning_chunk', chunk: 'Tryb audytowy — pomijam realne wywołanie modelu.' }),
    () => send({ type: 'content_chunk', delta: reply.slice(0, 40) }),
    () => send({ type: 'content_chunk', delta: reply.slice(40, 120) }),
    () => send({ type: 'tool_call_start', name: 'memory_search' }),
    () => send({ type: 'tool_result', name: 'memory_search', result: '0 trafień (mock)' }),
    ...reply.slice(120).match(/.{1,60}/g).map((d) => () => send({ type: 'content_chunk', delta: d })),
    () => send({ type: 'done', finish_reason: 'stop', usage: { prompt_tokens: 320, completion_tokens: 96, total_tokens: 416 }, content: reply }),
  ]
  let i = 0
  const tick = () => {
    if (res.writableEnded || res.destroyed) return
    if (i < steps.length) { steps[i++](); setTimeout(tick, 90) }
    else res.end()
  }
  tick()
}

const server = http.createServer(async (req, res) => {
  const u = new URL(req.url, `http://${req.headers.host || 'localhost'}`)
  const pathname = u.pathname
  if (req.method === 'OPTIONS') { res.writeHead(204, { 'Access-Control-Allow-Origin': '*', 'Access-Control-Allow-Methods': 'GET,POST,PUT,PATCH,DELETE,OPTIONS', 'Access-Control-Allow-Headers': '*' }); return res.end() }

  const isApi = pathname.startsWith('/api/')
  const auth = req.headers.authorization || ''
  if (!OPEN && isApi && pathname !== '/api/health' && auth !== `Bearer ${TOKEN}`) {
    return json(res, 401, { detail: 'Unauthorized: Invalid or missing bearer token' })
  }

  const body = req.method === 'GET' ? {} : await readBody(req)
  try {
    route(req.method, pathname, u.searchParams, body, res)
  } catch (e) {
    json(res, 500, { detail: `mock-error: ${e.message}` })
  }
})

// ---------------------------------------------------------------------------
// Realtime socket: minimal RFC 6455 server for /api/chat/ws
// ---------------------------------------------------------------------------
const WS_PATH = '/api/chat/ws'
const WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
const sockets = new Set()

function wsSend(sock, obj) {
  if (!sock.writable) return false
  const payload = Buffer.from(JSON.stringify(obj), 'utf8')
  const len = payload.length
  let head
  if (len < 126) {
    head = Buffer.from([0x81, len])
  } else if (len < 65536) {
    head = Buffer.alloc(4)
    head[0] = 0x81
    head[1] = 126
    head.writeUInt16BE(len, 2)
  } else {
    head = Buffer.alloc(10)
    head[0] = 0x81
    head[1] = 127
    head.writeBigUInt64BE(BigInt(len), 2)
  }
  sock.write(Buffer.concat([head, payload]))
  return true
}

/** Push a frame to every authenticated socket; returns how many received it. */
function pushWs(obj) {
  let sent = 0
  for (const client of sockets) {
    if (client.authed && wsSend(client.socket, obj)) sent += 1
  }
  return sent
}

// Browsers mask their frames and never fragment small messages; anything else is dropped.
function decodeWsFrame(buf) {
  if (buf.length < 2) return null
  const masked = (buf[1] & 0x80) !== 0
  let len = buf[1] & 0x7f
  let off = 2
  if (len === 126) {
    if (buf.length < 4) return null
    len = buf.readUInt16BE(2)
    off = 4
  } else if (len === 127) {
    if (buf.length < 10) return null
    len = Number(buf.readBigUInt64BE(2))
    off = 10
  }
  let mask = null
  if (masked) {
    if (buf.length < off + 4) return null
    mask = buf.subarray(off, off + 4)
    off += 4
  }
  if (buf.length < off + len) return null
  const payload = Buffer.from(buf.subarray(off, off + len))
  if (mask) for (let i = 0; i < payload.length; i += 1) payload[i] ^= mask[i & 3]
  return { fin: (buf[0] & 0x80) !== 0, opcode: buf[0] & 0x0f, payload, total: off + len }
}

/** Scripted realtime push for audits; see the header for the accepted shapes. */
function emitRealtime(body) {
  const type = String(body.type || '')
  if (type === 'approval_required') {
    const action = body.action && typeof body.action === 'object'
      ? body.action
      : {
          action_id: 'act_' + randomUUID().slice(0, 8),
          tool_name: body.tool_name || 'exec_command',
          risk_level: 'HIGH_RISK',
          params: { command: body.command || 'npm test' },
          preview_diff: '',
          timeout_s: 300,
          created_at: Date.now() / 1000,
          task_id: body.task_id || 'task_8e1b',
          description: body.description || 'Uruchomienie testów (mock)',
        }
    APPROVALS.pending_actions.push(action)
    APPROVALS.count = APPROVALS.pending_actions.length
    return { ok: true, action_id: action.action_id, sent: pushWs({ type, action }) }
  }
  if (type === 'work_order_update') {
    const o = WORK_ORDERS.find((x) => x.order_id === body.order_id)
    if (!o) return { ok: false, error: 'unknown_order' }
    if (body.status) o.status = String(body.status)
    o.epoch = Number.isFinite(Number(body.epoch)) ? Number(body.epoch) : o.epoch + 1
    o.updated_at = new Date().toISOString()
    const frame = { type, order_id: o.order_id, status: o.status, epoch: o.epoch, host_id: o.host_id, workspace_id: o.workspace_id, harness_id: o.harness_id, pid: o.pid ?? null, order: { ...o } }
    return { ok: true, sent: pushWs(frame) }
  }
  if (type === 'work_order_event') {
    const o = WORK_ORDERS.find((x) => x.order_id === body.order_id)
    if (!o) return { ok: false, error: 'unknown_order' }
    const ev = {
      host_id: o.host_id,
      order_id: o.order_id,
      workspace_id: o.workspace_id,
      seq: (o.last_event_seq || 0) + 1,
      kind: String(body.kind || 'heartbeat'),
      ts: new Date().toISOString(),
      data: body.data && typeof body.data === 'object' ? body.data : {},
    }
    storeOrderEvent(ev)
    Object.assign(o, { last_event_kind: ev.kind, last_event_ts: ev.ts, last_event_seq: ev.seq, updated_at: ev.ts })
    return { ok: true, sent: pushWs({ type, ...ev }) }
  }
  return { ok: false, error: 'unknown_type' }
}

server.on('upgrade', (req, socket) => {
  const u = new URL(req.url, `http://${req.headers.host || 'localhost'}`)
  const key = req.headers['sec-websocket-key']
  if (u.pathname !== WS_PATH || !key || String(req.headers.upgrade || '').toLowerCase() !== 'websocket') {
    socket.write('HTTP/1.1 404 Not Found\r\n\r\n')
    socket.destroy()
    return
  }
  const accept = createHash('sha1').update(`${key}${WS_GUID}`).digest('base64')
  socket.write(
    ['HTTP/1.1 101 Switching Protocols', 'Upgrade: websocket', 'Connection: Upgrade', `Sec-WebSocket-Accept: ${accept}`, '', ''].join('\r\n')
  )
  socket.setNoDelay(true)
  const client = { socket, authed: OPEN, buffer: Buffer.alloc(0) }
  sockets.add(client)
  const handle = (frame) => {
    if (frame.opcode === 0x8) { sockets.delete(client); socket.end(); return }
    if (frame.opcode === 0x9) { socket.write(Buffer.from([0x8a, 0])); return }
    if (frame.opcode !== 0x1 || !frame.fin) return
    let msg
    try { msg = JSON.parse(frame.payload.toString('utf8')) } catch { return }
    if (msg.type === 'auth') {
      client.authed = msg.token === TOKEN
      if (!client.authed) { sockets.delete(client); socket.end(Buffer.from([0x88, 0x02, 0x03, 0xe8])) } // 1008: policy violation
    }
    // task_subscribe / task_unsubscribe / pong need no reply here.
  }
  socket.on('data', (chunk) => {
    client.buffer = Buffer.concat([client.buffer, chunk])
    for (;;) {
      const frame = decodeWsFrame(client.buffer)
      if (!frame) break
      client.buffer = client.buffer.subarray(frame.total)
      handle(frame)
    }
  })
  const drop = () => sockets.delete(client)
  socket.on('close', drop)
  socket.on('error', drop)
})

// Keep RUNNING work orders and tasks "alive", mirroring an Edge daemon at work.
const DEMO_ORDER_KINDS = ['heartbeat', 'tool_call', 'tool_result', 'usage']
const DEMO_TASK_KINDS = ['turn_started', 'tool_call', 'tool_result', 'usage', 'turn_completed']
setInterval(() => {
  const ts = new Date().toISOString()
  for (const client of sockets) wsSend(client.socket, { type: 'ping' })
  for (const o of WORK_ORDERS) {
    if (o.status !== 'RUNNING') continue
    const ev = {
      host_id: o.host_id,
      order_id: o.order_id,
      workspace_id: o.workspace_id,
      seq: (o.last_event_seq || 0) + 1,
      kind: DEMO_ORDER_KINDS[(o.last_event_seq || 0) % DEMO_ORDER_KINDS.length],
      ts,
      data: { turn: Math.ceil((o.last_event_seq || 0) / 5), note: 'alive (mock)' },
    }
    storeOrderEvent(ev)
    Object.assign(o, { last_event_kind: ev.kind, last_event_ts: ts, last_event_seq: ev.seq, updated_at: ts })
    pushWs({ type: 'work_order_event', ...ev })
  }
  for (const [taskId, list] of Object.entries(TASK_EVENTS)) {
    const row = TASK_ROWS.find((t) => t.task_id === taskId)
    if (!row || row.status !== 'RUNNING') continue
    const seq = list[list.length - 1].seq + 1
    const ev = { seq, ts: Date.now() / 1000, kind: DEMO_TASK_KINDS[(seq - 1) % DEMO_TASK_KINDS.length], data: { turn: Math.ceil(seq / 5), note: 'alive (mock)' } }
    list.push(ev)
    pushWs({ type: 'task_event', task_id: taskId, event: ev })
  }
}, 5000).unref()
server.listen(PORT, '127.0.0.1', () => {
  console.log(`[mock] BoteX PWA audit backend on http://127.0.0.1:${PORT} (token: ${TOKEN}${OPEN ? ', OPEN auth' : ''})`)
  console.log('[mock] PWA: localStorage botex_access_token =', JSON.stringify(TOKEN))
})
