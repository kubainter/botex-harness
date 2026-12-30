export interface HealthStatus {
  status: 'healthy' | 'degraded' | 'offline' | string
  version: string
  uptime_s: number
  timestamp?: string
}

export interface QuotaWindow {
  limit: number
  current_usage: number
  percentage: number
  next_reset_time?: number | string | null
  unit?: number | string
  number?: number
  name?: string
}

export interface WalletInfo {
  supported: boolean
  provider: string
  units?: 'usd' | 'quota' | string
  quota_windows?: QuotaWindow[]
  balance_usd: number | null
  usage_usd: number | null
  spend_usd?: number | null
  limit_usd: number | null
  limit_remaining_usd: number | null
  resets_at?: string | null
  is_free_tier: boolean
  free_model_daily_requests?: number | null
  label: string | null
  error: string | null
}

export interface KeyStatusInfo {
  supported: boolean
  provider: string
  units?: 'usd' | 'quota' | string
  quota_windows?: QuotaWindow[]
  limit: number | null
  limit_remaining: number | null
  spend_usd: number | null
  balance_usd: number | null
  resets_at: string | null
  is_free_tier: boolean
  free_model_daily_requests: number | null
  low_budget_warning: boolean
  label: string | null
  error: string | null
}

export interface ProviderRateLimitInfo {
  rpm: number
  tpm: number
  burst_multiplier: number
  requests_available: number | null
  requests_capacity: number | null
  tokens_available: number | null
  tokens_capacity: number | null
  cooldown_s: number
  wait_s: number
  requests_consumed?: number
  tokens_consumed?: number
  tokens_reserved?: number
  cooldown_hits?: number
  last_429_at?: number | null
  throttle_wait_ms?: number
}

export type RateLimitsMap = Record<string, ProviderRateLimitInfo>

export interface TaskCreateRequest {
  task: string
  files?: string[]
  workspace_dir?: string
  model?: string
  profile?: string
  provider?: string
  mode?: string
  max_turns?: number
  max_tokens?: number
  max_duration_s?: number
  budget_limit_usd?: number
  allow_destructive?: boolean
  allow_exec?: boolean
  allow_net?: boolean
  net_allowed_hosts?: string[]
  net_allowed_urls?: string[]
  output_path?: string
  verify_command?: string
  recipe?: string
  allow_non_zdr?: boolean
  approval_policy?: string
  executor?: 'botex'
  agent_type?: string
}

export interface TaskSummary {
  task_id: string
  status: 'QUEUED' | 'RUNNING' | 'DONE' | 'FAILED' | 'CANCELLED' | string
  created_at: number
  finished_at: number | null
}

export interface TaskTurn {
  turn: number
  prompt: string
  summary: string
  ok: boolean
  run_id?: string | null
  session_id?: string | null
  resumed?: boolean | null
  resume_mode?: string | null
  ts?: number
}

export interface VerifySummary {
  status?: 'passed' | 'failed' | 'timeout' | 'blocked' | 'cancelled' | 'error' | string
  exit_code?: number | null
  duration_ms?: number | null
  process_reaped?: boolean | null
  taint_blocked?: boolean
  truncated?: boolean
  error_code?: string | null
  rollback_ok?: boolean | null
  rollback_error_code?: string | null
  restored_paths?: string[]
}

export interface TaskResultData extends Record<string, any> {
  verify_summary?: VerifySummary | null
}

export interface TaskDetail extends TaskSummary {
  result: string | null
  result_data: TaskResultData | null
  task?: string | null
  request?: TaskCreateRequest | null
  progress?: TaskProgress | null
  executor?: 'botex' | string | null
  session_id?: string | null
  turns?: TaskTurn[]
}

// ---------------------------------------------------------------------------
// Live task-event observability
// ---------------------------------------------------------------------------

export const TASK_EVENT_KINDS = [
  'task_started',
  'turn_started',
  'turn_completed',
  'tool_call',
  'tool_result',
  'approval_requested',
  'approval_decided',
  'retry_scheduled',
  'waiting_for_input',
  'progress',
  'error',
  'warning',
  'task_finished'
] as const

export type TaskEventKind = (typeof TASK_EVENT_KINDS)[number]

export interface TaskEvent {
  seq: number
  ts: number
  kind: string
  data: Record<string, unknown>
}

export interface TaskEventsResponse {
  events: TaskEvent[]
  min_seq: number
  dropped: number
}

export type TaskWaitingFor = 'approval' | 'retry' | 'input' | 'model'

export interface TaskProgress {
  turn: number | null
  max_turns: number | null
  cost_usd: number | null
  waiting_for: TaskWaitingFor | null
}

export interface PendingAction {
  action_id: string
  tool_name: string
  /** Canonical server values are lowercase; legacy/mock values are normalized client-side. */
  risk_level?: 'high' | 'medium' | 'low' | string
  params: Record<string, any>
  /** Canonical backend-generated human-readable preview. */
  preview?: string
  /** Deprecated compatibility fallback; production backends emit preview. */
  preview_diff?: string
  timeout_s?: number | null
  created_at?: number
  task_id?: string
  description?: string
  status?: string
}

export interface ApprovalDecisionRequest {
  approved: boolean
  reason?: string
  remember?: boolean
}

export type MemoryKind = 'context' | 'decision' | 'handoff' | 'bug' | 'architecture' | string
export type MemoryScope = 'local' | 'global' | 'swarm' | 'all'

export interface MemoryProjectItem {
  project: string
  count: number
}

export interface MemoryProjectMergeRequest {
  source_project: string
  target_project: string
  scope?: string
}

export interface MemoryProjectMergeResponse {
  ok: boolean
  source_project: string
  target_project: string
  updated_count: number
  error?: string
}

export interface MemoryEntry {
  memory_id: string
  title: string
  content: string
  preview?: string
  kind: MemoryKind
  tags: string[]
  origin?: string
  created_at?: string | number
  updated_at?: string | number
  scope?: string
  project?: string
  path?: string
  status?: string
  confidence?: number | null
  compiled_truth?: boolean
  links?: string[]
  timestamp?: string
}

export interface MemoryListResponse {
  ok: boolean
  results?: MemoryEntry[]
  memories?: MemoryEntry[]
  entry?: MemoryEntry
  total?: number
  count?: number
  has_more?: boolean
  offset?: number
  limit?: number | null
  error?: string
}

export interface MemorySaveRequest {
  title: string
  content: string
  kind: MemoryKind
  tags: string[]
  memory_id?: string
  origin?: string
  scope: 'local' | 'global'
  project?: string
  workspace_dir?: string
}

export interface ChatMessage {
  id: string
  role: 'user' | 'assistant' | 'system'
  content: string
  reasoning?: string
  is_thinking?: boolean
  timestamp: number
  streaming?: boolean
  model?: string
  provider?: string
  cost_usd?: number
  duration_ms?: number
  kind?: 'tool'
  tool_name?: string
  tool_status?: 'running' | 'completed' | 'error'
  tool_output?: string
  // Set when the backend stream guard blocked a system-prompt disclosure and
  // replaced the bubble content with the refusal.
  leakBlocked?: boolean
}

export interface ChatChunk {
  type: 'chunk' | 'content_chunk' | 'reasoning_chunk' | 'message' | 'tool_call' | 'tool_call_start' | 'tool_result' | 'approval_required' | 'error' | 'done' | 'leak_detected' | 'ping' | 'pong' | 'auth_ok' | string
  delta?: string
  chunk?: string
  accumulated?: string
  content?: string
  message?: string
  name?: string
  arguments?: Record<string, any>
  result?: string
  action?: PendingAction
  error?: string
  error_class?: string
  code?: string
  finish_reason?: string
  usage?: Record<string, any>
  timestamp?: number
  session_id?: string
  incident_id?: string
  tokens_before?: number
  tokens_after?: number
  compacted_through_index?: number
  provider?: string
  fallback?: boolean
  reason?: string
}

export interface RecommendedModel {
  id: string
  name: string
  provider: string
  role: 'planner' | 'coder' | 'chat' | 'reviewer'
  description: string
  context_length: number
  input_cost_per_m: number
  output_cost_per_m: number
}

export interface CatalogModelPricing {
  prompt_per_m: number
  completion_per_m: number
}

export interface CatalogModel {
  id: string
  name: string
  provider: 'openrouter-free' | 'openrouter' | 'nvidia' | 'google' | 'vertex' | 'ollama' | string
  is_free: boolean
  context_length: number
  pricing: CatalogModelPricing
  supports_tools: boolean
  is_zdr_compliant: boolean
}

export interface ChatSessionSummary {
  session_id: string
  title: string
  workspace_dir: string
  model: string
  provider: string
  message_count: number
  created_at: number
  updated_at: number
}

export interface ChatCompactionState {
  summary: string
  compacted_through_index: number
  compacted_at: number
  provider: string
  tokens_before: number
  tokens_after: number
  consecutive_failures: number
  fallback: boolean
}

export interface ChatCompactionResult {
  ok: boolean
  compacted: boolean
  session_id?: string
  tokens_before?: number
  tokens_after?: number
  compacted_through_index?: number
  provider?: string
  fallback?: boolean
  reason?: string
  compaction?: ChatCompactionState
}

export interface ChatSessionDetail extends ChatSessionSummary {
  messages: ChatMessage[]
  compaction?: ChatCompactionState | null
}

export interface GraphNode {
  id: string
  title: string
  kind: string
  tags: string[]
  status: string
  compiled_truth: boolean
  timestamp: string
  scope: string
  project?: string
  in_degree: number
  out_degree: number
}

export interface GraphEdge {
  source: string
  target: string
  kind: string
}

export interface GraphHealth {
  total_nodes: number
  total_edges: number
  broken_count: number
  orphan_count: number
  cycle_count: number
  is_healthy: boolean
  broken_links?: Array<{ source: string; target: string }>
  orphans?: any[]
  cycles?: string[][]
}

export interface MemoryGraphResponse {
  ok: boolean
  nodes: GraphNode[]
  edges: GraphEdge[]
  health: GraphHealth
  skipped_dirs?: string[]
}

export interface BacklinkItem {
  id: string
  title: string
  kind: string
  tags: string[]
  status: string
  compiled_truth: boolean
  timestamp: string
  scope: string
}

export interface BacklinksResponse {
  ok: boolean
  target_id: string
  count: number
  backlinks: BacklinkItem[]
}

export interface MemoryCanvasNode {
  id: string
  type: string
  x: number
  y: number
  width: number
  height: number
  text?: string
  color?: string
}

export interface MemoryCanvasEdge {
  id: string
  fromNode: string
  fromSide?: string
  toNode: string
  toSide?: string
  label?: string
  color?: string
}

export interface MemoryCanvasDoc {
  nodes: MemoryCanvasNode[]
  edges: MemoryCanvasEdge[]
}

export interface MemoryCanvasResponse {
  ok: boolean
  canvas?: MemoryCanvasDoc
  center?: string
  hard_neighbors?: number
  suggested_neighbors?: number
  error?: string
}

// ---------------------------------------------------------------------------
// Analytics (run telemetry aggregated by backend from .agent_analytics.json)
// ---------------------------------------------------------------------------

export interface AnalyticsModelStat {
  model: string
  runs: number
  done_runs: number
  done_pct: number
  cost_usd: number
  tokens: number
  prompt_tokens?: number
  cached_tokens: number
  cache_hit_pct?: number
  cache_savings_usd: number
  failures: Record<string, number>
  top_failure: string | null
}

export interface AnalyticsDailyPoint {
  date: string
  runs: number
  cost_usd: number
  tokens: number
}

export interface AnalyticsRecentRun {
  task_id: string | null
  timestamp: string | null
  model: string | null
  provider: string | null
  status: string | null
  failure_kind: string | null
  cost_usd: number
  duration_s: number | null
  tokens: number
}

export interface AnalyticsDigest {
  id: string
  title: string
  timestamp: string
  content: string
}

export interface AnalyticsProviderStat {
  provider: string
  runs: number
  done_runs: number
  done_pct: number
  cost_usd: number
  tokens: number
  prompt_tokens?: number
  completion_tokens?: number
  cached_tokens: number
  cache_hit_pct?: number
  cache_savings_usd: number
  avg_duration_s?: number | null
  avg_generation_ms?: number | null
  failures: Record<string, number>
  top_failure: string | null
}

export interface AnalyticsGroupStat {
  key: string
  runs: number
  done_runs: number
  done_pct: number
  cost_usd: number
  tokens: number
  avg_duration_s: number | null
}

export interface AnalyticsResponse {
  period: 'week' | 'month' | 'all' | string
  days: number | null
  runs: number
  done_runs: number
  failed_runs: number
  done_pct: number
  cost_usd: number
  prompt_tokens: number
  completion_tokens: number
  cached_tokens: number
  cache_hit_pct: number
  cache_savings_usd: number
  lines_added: number
  lines_removed: number
  avg_duration_s: number | null
  avg_generation_ms: number | null
  status_counts: Record<string, number>
  by_model: AnalyticsModelStat[]
  by_provider?: AnalyticsProviderStat[]
  by_taxonomy?: AnalyticsGroupStat[]
  by_recipe?: AnalyticsGroupStat[]
  by_tier?: AnalyticsGroupStat[]
  cost_source_counts?: Record<string, number>
  estimated_cost_usd?: number
  total_steps?: number
  avg_steps?: number
  syntax_rejections?: number
  rollback_count?: number
  avg_queue_ms?: number | null
  learning_summary?: {
    runs_with_applied_lessons: number
    runs_with_applied_skills: number
    runs_with_shadow_advice: number
    top_applied_lessons: { id: string; runs: number; done_runs: number }[]
    top_applied_skills: { id: string; runs: number; done_runs: number }[]
    shadow_recommendations: { recipe: string; taxonomy: string; model: string; runs: number }[]
  }
  daily: AnalyticsDailyPoint[]
  recent: AnalyticsRecentRun[]
  latest_digest: AnalyticsDigest | null
}

export interface LearningLessonItem {
  memory_id: string
  title: string
  status: string
  confidence: number | null
  tags: string[]
  scope: string
  updated_at: string
}

export interface LearningProposalItem {
  name: string
  files: string[]
  updated_at: string
}

export interface LearningStatusResponse {
  ok: boolean
  lessons: {
    counts: {
      candidate: number
      active: number
      deprecated: number
      superseded: number
      total: number
    }
    avg_confidence: number | null
    items: LearningLessonItem[]
  }
  proposals: LearningProposalItem[]
  ledger: {
    runs_total: number
    runs_with_applied_lessons: number
    runs_with_applied_skills: number
    runs_with_shadow_advice: number
    shadow_recommendations: { recipe: string; taxonomy: string; model: string; count: number }[]
  }
  curator: {
    is_healthy: boolean | null
    last_run_timestamp: string | null
  }
}

// ---------------------------------------------------------------------------
// Server-Side Skills Catalog (Skill Vault)
// ---------------------------------------------------------------------------

export interface SkillCatalogItem {
  name: string
  display_name?: string
  description: string
  version: string
  origin_repo: string
  commit_sha?: string
  installed_at?: string
  taxonomy: string[]
  size_bytes: number
  path: string
  preview?: string
  audit_verdict?: 'PASS' | 'REJECT' | 'UNVERIFIED_NO_SCANNER' | 'SCANNER_ERROR' | string
  audit_risk_score?: number
  audit_scanner?: string
  audit_scanned_at?: string
  audit_scanner_version?: string
}

export interface SkillDetail extends SkillCatalogItem {
  content: string
}

export interface SkillInstallRequest {
  name?: string
  content?: string
  source_url?: string
  origin_repo?: string
  version?: string
  commit_sha?: string
  description?: string
  taxonomy?: string[]
}

// ---------------------------------------------------------------------------
// Knowledge Graph Curator Types
// ---------------------------------------------------------------------------

export interface CuratorStatus {
  last_run_id?: string | null
  last_run_timestamp?: string | null
  status: string
  is_healthy: boolean
  severity?: 'ok' | 'warn' | 'degraded'
  degraded_reasons?: string[]
  orphan_ratio?: number
  ledger_count?: number
  is_stale?: boolean
  age_seconds?: number
  stale_after_seconds?: number
  links_applied?: number
  batches_processed?: number
  total_nodes: number
  total_edges: number
  orphan_count: number
  broken_count: number
  tier_used: string
  duration_seconds: number
  lock_active: boolean
  beacon_path?: string | null
  summary?: string
  last_telegram_status?: Record<string, any>
}

export interface CuratorRunRequest {
  workspace_dir?: string
  scope?: string
  force?: boolean
  model_override?: string
  notify_telegram?: boolean
}

// ---------------------------------------------------------------------------
// Compiled-Truth Review Queue
// ---------------------------------------------------------------------------

export interface TruthProposal {
  id: string
  target_id: string
  truth_text: string
  sources: string[]
  cluster_hash: string
  cluster_size: number
  prompt_version: string
  model: string
  confidence: string
  legacy: boolean
  status: 'pending' | 'accepted' | 'rejected' | 'auto'
  created_at: string
  decided_at: string
  decided_by: string
  applied: boolean
  scope: string
  current_section_text?: string
  section_diff?: string
}

export interface TruthProposalsListResponse {
  ok: boolean
  proposals: TruthProposal[]
  count: number
}

export interface TruthVersionStats {
  prompt_version: string
  accepted: number
  rejected: number
  pending: number
  auto: number
  decided: number
  accept_rate: number | null
}

export interface TruthGateState {
  ok: boolean
  mode: 'auto' | 'review'
  reason: string
  prompt_version: string
  decided: number
  accept_rate: number | null
  min_reviews: number
}

export interface TruthProposalStatsResponse {
  ok: boolean
  versions: TruthVersionStats[]
  status_counts: Record<string, number>
  gate?: TruthGateState
}

export interface TruthProposalDecideResponse {
  ok: boolean
  id: string
  status: string
  applied: boolean
  target_id: string
  error?: string
}

// ---------------------------------------------------------------------------
// Creator Mode Dynamic Plugins & Vision Triage Types
// ---------------------------------------------------------------------------

export interface PluginDefinition {
  name: string
  description: string
  parameters_schema: Record<string, any>
  example_usage: {
    input?: any
    output?: any
    [key: string]: any
  }
  reusability: 'ephemeral' | 'reusable' | string
  requires_net: boolean
  scope: 'ephemeral' | 'staging' | 'local' | 'global' | string
  script_path: string
  sha256: string
}

export interface PluginsCatalogResponse {
  ok: boolean
  plugins: {
    local: PluginDefinition[]
    global: PluginDefinition[]
    staging: PluginDefinition[]
  }
  index_markdown: {
    local: string
    global: string
  }
}

export interface PluginResolveRequest {
  name: string
  action: 'local' | 'global' | 'discard'
  workspace_dir?: string
}

export interface PluginResolveResponse {
  ok: boolean
  name?: string
  action?: 'local' | 'global' | 'discard'
  path?: string
  index?: string
}

export interface VisionInspectRequest {
  image_base64: string
  prompt_hint?: string
  reference_hash?: number | null
  task_id?: string | null
  workspace_dir?: string
}

export interface VisionInspectResponse {
  ok: boolean
  status: 'NO_VISUAL_DIFF' | 'DEFECT_DETECTED' | 'CLEAN' | string
  skipped_llm: boolean
  dhash: number
  hamming_distance: number
  provider?: string | null
  model?: string | null
  finding: string
  observation_json: string
}

export interface ConnectedDeviceSkill {
  name: string
  sha256: string
  read_only?: boolean
  description?: string
  params_schema?: Record<string, unknown>
}

export interface ConnectedDeviceInfo {
  device_id: string
  workspace_id: string
  jti: string
  healthy: boolean
  can_delegate: boolean
  connected_at: number
  last_seen_at: number
  pending_calls: number
  protocol_version?: string
  client_version?: string
  capabilities?: {
    allow_exec?: boolean
    allow_destructive?: boolean
    harness_spawn?: boolean
    max_output_bytes?: number
    allowed_tools?: string[]
    delegation?: {
      enabled?: boolean
      skills?: ConnectedDeviceSkill[]
    }
  }
}

export interface DeviceDelegateRequest {
  device_id?: string
  workspace_id?: string
  skill: string
  sha256?: string
  params?: Record<string, unknown>
  task?: string
  require_approval?: boolean
}

export interface DeviceDelegateResponse {
  ok: boolean
  task_id: string
  status: string
  device_id: string
  workspace_id: string
  skill: string
  sha256: string
  approval_required: boolean
}

export interface WorkspaceFreeze {
  freeze_id: string
  workspace_key: string
  workspace_ref: string
  task_id: string
  reason: string
  unconfirmed_files: string[]
  exec_dirty: boolean
  escalated_hitl_only: boolean
  probe_failures: number
  created_at: string
}

export interface WorkspaceFreezeListResponse {
  ok?: boolean
  freezes: WorkspaceFreeze[]
  count: number
}

export interface WorkspaceUnfreezeResponse {
  ok: boolean
  cleared_by?: string
  unfrozen?: WorkspaceFreeze
  detail?: string
}

// ---------------------------------------------------------------------------
// Swarm Cockpit (teammates, edge hosts, work orders)
// ---------------------------------------------------------------------------

export interface BotInfo {
  slug: string
  namespace: string
  role_desc: string
  instructions_path?: string | null
  status: 'active' | 'paused' | 'dormant' | 'disabled' | string
  brief_budget_tokens: number
  created_at: string
  updated_at: string
}

export interface BotBrief {
  ok?: boolean
  slug: string
  namespace?: string
  role_desc?: string
  content: string
  etag: string
  fencing_epoch: number
  pinned: boolean
  author: string
  updated_at: string
}

export interface BotBriefUpdateRequest {
  content: string
  pinned?: boolean
}

export interface BotCreateRequest {
  slug: string
  namespace: string
  role_desc?: string
  instructions_path?: string
  status?: string
  brief_budget_tokens?: number
}

export interface EdgeTokenInfo {
  jti: string
  device_id: string
  workspace_id: string
  scopes: string[]
  issued_at: number
  expires_at: number
  revoked: boolean
  label: string
}

export interface EdgeTokenIssueRequest {
  device_id: string
  workspace_id: string
  scopes?: string[]
  ttl_s?: number
  label?: string
}

export interface EdgeTokenIssueResponse {
  ok: boolean
  token: string
  record: EdgeTokenInfo
}

export interface EdgeTokenUpgradeRequest {
  device_id: string
  workspace_id: string
  replace_jti?: string
  scopes?: string[]
  ttl_s?: number
  label?: string
}

export interface EdgeTokenUpgradeResponse extends EdgeTokenIssueResponse {
  revoked_jtis: string[]
  disconnected_sessions: number
}

export interface EdgeTokenRevokeResponse {
  ok: boolean
  jti: string
  disconnected_sessions?: number
}

export interface BotLease {
  lease_key: string
  bot_slug: string
  host_id: string
  scope_path: string
  fencing_token: number | string
  expires_at: number
  summary: string
}

// Forward-compatible usage window for a harness row: every field is optional
// so partial provider snapshots stay representable until fully populated.
export interface HarnessLimits {
  unit?: 'requests' | 'tokens' | 'credits' | 'models_loaded' | 'unknown' | string
  used?: number | null
  remaining?: number | null
  limit?: number | null
  reset_at?: string | null
  window_s?: number | null
  source?: string
  confidence?: 'exact' | 'estimated' | 'unknown' | string
  collected_at?: string
}

export interface HostWorkspace {
  workspace_id: string
  label: string
  state: 'enrolled' | 'candidate' | 'disabled' | string
  connected: boolean
  last_seen: string
}

export interface HostHarnessInfo {
  host_id: string
  harness_id: string
  transport: string
  status: 'online' | 'offline' | 'degraded' | 'stale' | string
  last_seen: string
  age_s?: number | null
  capabilities: Record<string, unknown>
  limits?: HarnessLimits
}

export interface WorkOrderInfo {
  order_id: string
  bot_slug: string
  status: 'QUEUED' | 'RUNNING' | 'STUCK' | 'TRIAGED' | 'HANDOFF' | 'VERIFYING' | 'PAUSED' | 'DONE' | 'FAILED' | 'BLOCKED' | 'NEEDS_HUMAN' | 'FENCED' | 'CANCELLED' | string
  epoch: number
  host_id?: string
  workspace_id?: string
  harness_id?: string
  pid?: number | null
  fencing_token?: number | string
  status_reason?: string
  verification_pending?: boolean
  last_event_kind?: string
  last_event_ts?: string
  last_event_seq?: number | null
  created_at: string
  updated_at: string
  budget?: { usd: number; acu: number; quota_units: number; turns: number } | null
  [key: string]: unknown
}

export interface WorkOrderDispatchPayload {
  host_id: string
  workspace_id: string
  harness_id: string
}

export interface WorkOrderCreateRequest {
  order_id: string
  bot_slug?: string
  host_id?: string
  fencing_token?: string
  status?: string
  payload?: Record<string, unknown>
}

export interface WorkOrderActionRequest {
  reason?: string
  host_id?: string
  fencing_token?: string
  fencing_epoch?: number
}

export interface WorkOrderFenceRequest {
  expected_epoch: number
  reason?: string
  status?: string
}

// ---------------------------------------------------------------------------
// WorkOrder detail & live lifecycle events
// ---------------------------------------------------------------------------

/** Stored WorkOrder row as returned by the detail endpoint (same shape as a list item). */
export type WorkOrderDetail = WorkOrderInfo

/** One lifecycle event of an Edge WorkOrder (realtime `work_order_event` push). */
export interface WorkOrderEvent {
  order_id: string
  seq: number | null
  kind: string
  ts: string | null
  host_id?: string
  workspace_id?: string
  data?: Record<string, unknown>
  verification_pending?: boolean
}

export interface WorkOrderDetailResponse {
  ok: boolean
  order: WorkOrderDetail
  // Newest stored lifecycle events (bounded); absent on backends without backfill.
  events?: WorkOrderEvent[]
}

// ---------------------------------------------------------------------------
// Personal Backlog (voice-captured & quick-added items promoted to WorkOrders)
// ---------------------------------------------------------------------------

export type BacklogStatus = 'pending' | 'deferred' | 'dispatched' | 'dismissed'

export interface BacklogItem {
  item_id: string
  host_origin?: string
  workspace_id?: string
  repo_hint?: string
  transcript_masked: string
  parsed_work_order_json?: Record<string, unknown> | string | null
  parsed_work_order?: Record<string, unknown> | null
  status: BacklogStatus | string
  created_at?: string
  expires_at?: string | null
}

export interface BacklogCreatePayload {
  item_id?: string
  workspace_id?: string
  repo_hint?: string
  transcript_masked?: string
  transcript?: string
  parsed_work_order?: Record<string, unknown>
  parsed_work_order_json?: string | null
  status?: BacklogStatus
  expires_at?: string | null
}

export interface BacklogPatchPayload {
  workspace_id?: string
  repo_hint?: string
  transcript_masked?: string
  transcript?: string
  parsed_work_order?: Record<string, unknown>
  parsed_work_order_json?: string | null
  status?: BacklogStatus
  expires_at?: string | null
}

export interface BacklogListResponse {
  ok: boolean
  items: BacklogItem[]
  count: number
}

// ---------------------------------------------------------------------------
// BlackBox Rap Sheet, Server Recipes, WorkOrder Triage & Reconcile
// ---------------------------------------------------------------------------

export interface BlackboxIncident {
  incident_id: string
  timestamp: string
  actor_agent: string
  reported_by: string
  source: string
  workspace_id: string
  skill_recipe: string
  violation_code: string
  severity: string
  evidence_snippet: string
  enforcement_action: string
}

export interface BlackboxRapSheetResponse {
  ok: boolean
  actor_agent: string
  workspace_id: string
  window_days: number
  total_incidents: number
  counts_by_code: Record<string, number>
  counts_by_severity: Record<string, number>
  incidents: BlackboxIncident[]
}

export interface RecipeInfo {
  name: string
  preferred_tier: string
  weights: Record<string, number>
}

export interface WorkOrderTriageResponse {
  ok: boolean
  order_id: string
  bot_slug: string
  matches: Array<Record<string, unknown>>
  decision: string
  reason: string
  resolved_harness?: string
  dispatched?: boolean
  dispatch_error?: string
  order?: WorkOrderInfo
}

export interface WorkOrderReconcileRequest {
  older_than_minutes?: number
  include_all?: boolean
  dry_run?: boolean
}

export interface WorkOrderReconcileResponse {
  ok: boolean
  scanned: number
  candidates: string[]
  cancelled: string[]
  errors: Array<{ order_id: string; error: string }>
  dry_run: boolean
  include_all: boolean
}

// ---------------------------------------------------------------------------
// Swarm Watch (shared notification policy across PWA and the desktop HUD)
// ---------------------------------------------------------------------------

export const SWARM_WATCH_KINDS = ['order_done', 'order_blocked', 'approval_required'] as const

export type SwarmWatchKind = (typeof SWARM_WATCH_KINDS)[number]

export interface SwarmWatchPolicy {
  enabled: boolean
  dnd: boolean
  delivery_mode: string
  bystander_privacy: boolean
  quiet_hours_start: string | null
  quiet_hours_end: string | null
  rate_limit_seconds: number
  allowed_kinds: SwarmWatchKind[]
}

export type SwarmWatchPolicyPatch = Partial<Omit<SwarmWatchPolicy, 'allowed_kinds'>> & {
  allowed_kinds?: SwarmWatchKind[]
}

export interface SwarmWatchPolicyResponse {
  ok: boolean
  policy: SwarmWatchPolicy
}

// ---------------------------------------------------------------------------
// Swarm Channels (data-only coordination bus) & realtime push events
// ---------------------------------------------------------------------------

export interface SwarmChannelInfo {
  channel_id: string
  name: string
  topic: string
  participants: string[]
  acl_mode: 'participants' | 'open' | string
  created_by: string
  created_at: string
  updated_at: string
  status?: 'open' | 'closed' | string
  summary?: string
  conclusion?: string
  memory_id?: string
  closed_at?: string
}

export interface ChannelMessageInfo {
  message_id: string
  channel_id: string
  sender_slug: string
  sender_origin: string
  content: string
  untrusted: boolean
  metadata: Record<string, unknown>
  created_at: string
}

export interface ChannelCreatePayload {
  channel_id: string
  name: string
  topic?: string
  participants?: string[]
  acl_mode?: 'participants' | 'open' | string
  created_by?: string
}

export interface ChannelMessagePayload {
  sender_slug: string
  content: string
  sender_origin?: string
  metadata?: Record<string, unknown>
  operator_override?: boolean
}

export interface RelatedChannelVaultHit {
  memory_id: string
  id?: string
  title?: string
  kind?: string
  snippet?: string
  project?: string
  summary?: string
}

export interface ChannelRelatedResponse {
  ok: boolean
  topic: string
  channels: SwarmChannelInfo[]
  vault: RelatedChannelVaultHit[]
  count: number
}

export interface ChannelFinalizeResponse {
  ok: boolean
  channel_id: string
  memory_id?: string
  status?: string
  already?: boolean
  fallback?: boolean
  error?: string
}

export type ArenaSessionStatus = 'running' | 'completed' | 'cancelled' | 'failed' | 'budget_exhausted'

export interface ArenaSessionInfo {
  arena_id: string
  channel_id: string
  objective: string
  participants: string[]
  status: ArenaSessionStatus | string
  current_round: number
  max_rounds: number
  max_turns_per_agent: number
  cooldown_s: number
  wake_mode: string
  budget_usd: number
  spent_usd: number
  last_cursor_seq: number
  stop_reason: string
  consecutive_failures: number
  created_by: string
  created_at: string
  updated_at: string
}

export interface ArenaTurnInfo {
  turn_id: string
  arena_id: string
  round_idx: number
  sender_slug: string
  cursor_seq: number
  task_id: string
  status: string
  message_id: string
  cost_usd: number
  error_code?: string
  error_detail?: string
  created_at: string
}

export interface ArenaSessionResponse {
  ok: boolean
  channel_id?: string
  arena: ArenaSessionInfo
  turns?: ArenaTurnInfo[]
  count?: number
  error?: string
}

export type SwarmRealtimeEvent =
  | { type: 'bot_status'; slug?: string; status?: string; bot?: BotInfo }
  | { type: 'host_harness_update'; host_id?: string; harnesses?: HostHarnessInfo[]; last_seen?: string }
  | {
      type: 'work_order_update'
      order_id?: string
      status?: string
      epoch?: number
      host_id?: string
      workspace_id?: string
      harness_id?: string
      pid?: number | null
      order?: WorkOrderInfo
    }
  | { type: 'channel_message'; channel_id?: string; message?: ChannelMessageInfo }
  | { type: 'arena_update'; channel_id?: string; arena?: ArenaSessionInfo }
  | {
      type: 'channel_update'
      channel_id?: string
      status?: string
      memory_id?: string
      summary?: string
      conclusion?: string
      closed_at?: string
      channel?: SwarmChannelInfo
    }
  | {
      type: 'host_workspace_update'
      host_id?: string
      workspaces?: Array<Partial<HostWorkspace> | Record<string, unknown>>
      last_seen?: string
    }
  | {
      type: 'host_workspaces_update'
      host_id?: string
      workspaces?: Array<Partial<HostWorkspace> | Record<string, unknown>>
      last_seen?: string
    }
  | {
      type: 'work_order_event'
      host_id?: string
      order_id?: string
      workspace_id?: string
      seq?: number | null
      kind?: string
      ts?: string | null
      data?: Record<string, unknown>
      verification_pending?: boolean
    }
