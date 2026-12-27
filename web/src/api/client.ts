import { ref } from 'vue'
import type {
  HealthStatus,
  WalletInfo,
  KeyStatusInfo,
  RateLimitsMap,
  TaskCreateRequest,
  TaskSummary,
  TaskDetail,
  TaskEventsResponse,
  PendingAction,
  ApprovalDecisionRequest,
  MemoryProjectItem,
  MemoryProjectMergeRequest,
  MemoryProjectMergeResponse,
  MemoryListResponse,
  MemorySaveRequest,
  ChatChunk,
  CatalogModel,
  ChatSessionSummary,
  ChatSessionDetail,
  ChatCompactionResult,
  MemoryGraphResponse,
  BacklinksResponse,
  MemoryCanvasResponse,
  AnalyticsResponse,
  SkillCatalogItem,
  SkillDetail,
  SkillInstallRequest,
  CuratorStatus,
  CuratorRunRequest,
  LearningStatusResponse,
  PluginsCatalogResponse,
  PluginResolveRequest,
  PluginResolveResponse,
  VisionInspectRequest,
  VisionInspectResponse,
  BotInfo,
  BotBrief,
  BotBriefUpdateRequest,
  BotCreateRequest,
  BotLease,
  HostWorkspace,
  HostHarnessInfo,
  WorkOrderInfo,
  WorkOrderDispatchPayload,
  WorkOrderCreateRequest,
  WorkOrderActionRequest,
  WorkOrderFenceRequest,
  WorkOrderDetailResponse,
  BacklogStatus,
  BacklogItem,
  BacklogCreatePayload,
  BacklogPatchPayload,
  BacklogListResponse,
  BlackboxRapSheetResponse,
  RecipeInfo,
  WorkOrderTriageResponse,
  WorkOrderReconcileRequest,
  WorkOrderReconcileResponse,
  SwarmWatchPolicyPatch,
  SwarmWatchPolicyResponse,
  SwarmChannelInfo,
  ChannelMessageInfo,
  ChannelCreatePayload,
  ChannelMessagePayload,
  ChannelRelatedResponse,
  ChannelFinalizeResponse,
  ArenaSessionResponse,
  TruthProposalsListResponse,
  TruthProposalStatsResponse,
  TruthProposalDecideResponse
} from './types'


const STORAGE_KEY_URL = 'botex_backend_url'
const STORAGE_KEY_TOKEN = 'botex_access_token'

export function getStoredBackendUrl(): string {
  const stored = localStorage.getItem(STORAGE_KEY_URL)
  if (stored) return stored.replace(/\/+$/, '')
  // Default to window origin if served from browser, unless running on vite dev port 5173
  if (typeof window !== 'undefined' && window.location && window.location.protocol.startsWith('http')) {
    if (window.location.port !== '5173') {
      return window.location.origin
    }
  }
  return 'http://127.0.0.1:8000'
}

export function setStoredBackendUrl(url: string): void {
  const clean = url.trim().replace(/\/+$/, '')
  localStorage.setItem(STORAGE_KEY_URL, clean)
}

export function getStoredAccessToken(): string {
  if (typeof localStorage !== 'undefined') {
    const persisted = (localStorage.getItem(STORAGE_KEY_TOKEN) || '').trim()
    if (persisted) return persisted
  }
  if (typeof sessionStorage !== 'undefined') {
    const sessionTok = (sessionStorage.getItem(STORAGE_KEY_TOKEN) || '').trim()
    if (sessionTok) {
      if (typeof localStorage !== 'undefined') {
        localStorage.setItem(STORAGE_KEY_TOKEN, sessionTok)
      }
      return sessionTok
    }
  }
  return ''
}

export function setStoredAccessToken(token: string): void {
  const clean = token.trim()
  if (typeof localStorage !== 'undefined') {
    if (clean) {
      localStorage.setItem(STORAGE_KEY_TOKEN, clean)
    } else {
      localStorage.removeItem(STORAGE_KEY_TOKEN)
    }
  }
  if (typeof sessionStorage !== 'undefined') {
    sessionStorage.removeItem(STORAGE_KEY_TOKEN)
  }
}

// Reactive auth-failure signal: set when any API call returns 401/403 so the
// shell can warn instead of silently rendering empty states. Cleared on the
// next successful request.
export const authError = ref<string | null>(null)

export class ApiError extends Error {
  status: number
  detail: string
  payload?: unknown
  constructor(status: number, detail: string, payload?: unknown) {
    super(`API Error ${status}: ${detail}`)
    this.name = 'ApiError'
    this.status = status
    this.detail = detail
    this.payload = payload
  }
}

async function request<T>(
  endpoint: string,
  options: RequestInit & { onResponse?: (res: Response) => void } = {}
): Promise<T> {
  const baseUrl = getStoredBackendUrl()
  const token = getStoredAccessToken()
  const url = `${baseUrl}${endpoint.startsWith('/') ? endpoint : '/' + endpoint}`

  const headers = new Headers(options.headers || {})
  if (!headers.has('Content-Type') && !(options.body instanceof FormData)) {
    headers.set('Content-Type', 'application/json')
  }
  if (token && !headers.has('Authorization')) {
    headers.set('Authorization', `Bearer ${token}`)
  }

  const { onResponse, ...fetchOptions } = options
  const response = await fetch(url, {
    ...fetchOptions,
    headers
  })
  onResponse?.(response)

  if (!response.ok) {
    let errorDetail = response.statusText
    let payload: unknown = undefined
    try {
      const rawText = await response.text()
      if (rawText) {
        try {
          const errJson = JSON.parse(rawText)
          if (errJson && typeof errJson === 'object') {
            payload = errJson
            const rec = errJson as Record<string, unknown>
            if (typeof rec.detail === 'string') {
              errorDetail = rec.detail
            } else if (rec.detail && typeof rec.detail === 'object') {
              const detailObj = rec.detail as Record<string, unknown>
              errorDetail =
                (typeof detailObj.error === 'string' && detailObj.error) ||
                (typeof detailObj.message === 'string' && detailObj.message) ||
                JSON.stringify(rec.detail)
              payload = rec.detail
            } else if (typeof rec.message === 'string') {
              errorDetail = rec.message
            } else {
              errorDetail = JSON.stringify(errJson)
            }
          } else {
            errorDetail = rawText
          }
        } catch {
          errorDetail = rawText
        }
      }
    } catch {
      // use statusText
    }
    if (response.status === 401 || response.status === 403) {
      authError.value = `HTTP ${response.status}`
    }
    throw new ApiError(response.status, errorDetail, payload)
  }

  authError.value = null
  if (response.status === 204) {
    return {} as T
  }

  return response.json() as Promise<T>
}

export const api = {
  // 1. Health Probe
  async getHealth(): Promise<HealthStatus> {
    return request<HealthStatus>('/api/health')
  },

  async refreshGateSession(tokenOverride?: string): Promise<boolean> {
    const token = (tokenOverride ?? getStoredAccessToken()).trim()
    if (!token) return false
    const baseUrl = getStoredBackendUrl()
    const url = `${baseUrl}/api/auth/gate`
    try {
      const response = await fetch(url, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { Authorization: `Bearer ${token}` }
      })
      if (response.ok) {
        authError.value = null
        return true
      }
      return false
    } catch {
      return false
    }
  },

  // 2. Wallet & Credits
  async getWallet(provider: string = 'openrouter', forceRefresh: boolean = false): Promise<WalletInfo> {
    const params = new URLSearchParams({
      provider,
      force_refresh: String(forceRefresh)
    })
    return request<WalletInfo>(`/api/wallet?${params.toString()}`)
  },

  // 2a. Live Key Quota & Rate Limit Status
  async getKeyStatus(provider: string = 'openrouter', forceRefresh: boolean = false): Promise<KeyStatusInfo> {
    const params = new URLSearchParams({
      provider,
      force_refresh: String(forceRefresh)
    })
    return request<KeyStatusInfo>(`/api/key/status?${params.toString()}`)
  },

  // 2b. Live Provider Rate Limits & Token Buckets
  async getRateLimits(): Promise<RateLimitsMap> {
    return request<RateLimitsMap>('/api/rate_limits')
  },

  // 2b. Consolidated Model Catalog (freshness metadata surfaced via response headers)
  async getModels(
    provider?: string,
    forceRefresh: boolean = false,
    meta?: { stale: boolean; fetchedAt: number; ageSeconds: number }
  ): Promise<CatalogModel[]> {
    const params = new URLSearchParams()
    if (provider) params.set('provider', provider)
    if (forceRefresh) params.set('force_refresh', 'true')
    const qs = params.toString()
    const data = await request<CatalogModel[] | { models: CatalogModel[] }>(
      `/api/models${qs ? '?' + qs : ''}`,
      meta
        ? {
            onResponse: (res) => {
              meta.stale = (res.headers.get('X-Catalog-Stale') || 'false') === 'true'
              meta.fetchedAt = Number(res.headers.get('X-Catalog-Fetched-At') || '0')
              meta.ageSeconds = Number(res.headers.get('X-Catalog-Age-Seconds') || '0')
            }
          }
        : {}
    )
    return Array.isArray(data) ? data : (data.models || [])
  },

  // 2c. Benchmark-driven model recommendations per task type
  async getRecommendedModels(
    taskType: string = 'coding',
    limit: number = 5,
    tier: string = 'auto'
  ): Promise<Record<string, unknown>[]> {
    const params = new URLSearchParams({
      task_type: taskType,
      limit: String(limit),
      tier
    })
    const data = await request<Record<string, unknown>[] | { models: Record<string, unknown>[] }>(
      `/api/models/recommended?${params.toString()}`
    )
    return Array.isArray(data) ? data : (data.models || [])
  },

  // 3. Task Management
  async createTask(req: TaskCreateRequest): Promise<{ task_id: string; status: string }> {
    return request<{ task_id: string; status: string }>('/api/tasks', {
      method: 'POST',
      body: JSON.stringify(req)
    })
  },

  async listTasks(): Promise<{ tasks: TaskSummary[]; count: number }> {
    return request<{ tasks: TaskSummary[]; count: number }>('/api/tasks')
  },

  async getTask(taskId: string): Promise<TaskDetail> {
    return request<TaskDetail>(`/api/tasks/${encodeURIComponent(taskId)}`)
  },

  async cancelTask(taskId: string): Promise<{ ok: boolean; task_id: string; status: string; message?: string }> {
    return request<{ ok: boolean; task_id: string; status: string; message?: string }>(
      `/api/tasks/${encodeURIComponent(taskId)}/cancel`,
      { method: 'POST' }
    )
  },

  // 3a. Live Task Event Stream (buffered tail + incremental `since` cursor)
  async fetchTaskEvents(taskId: string, since?: number): Promise<TaskEventsResponse> {
    const params = new URLSearchParams()
    if (since !== undefined && since !== null) {
      params.set('since', String(since))
    }
    const qs = params.toString()
    return request<TaskEventsResponse>(
      `/api/tasks/${encodeURIComponent(taskId)}/events${qs ? '?' + qs : ''}`
    )
  },

  // 4. Approvals
  async listApprovals(taskId?: string): Promise<{ pending_actions: PendingAction[]; count: number }> {
    const query = taskId ? `?task_id=${encodeURIComponent(taskId)}` : ''
    return request<{ pending_actions: PendingAction[]; count: number }>(`/api/approvals${query}`)
  },

  async decideApproval(actionId: string, decision: ApprovalDecisionRequest): Promise<{ ok: boolean; action_id: string; approved: boolean; reason: string }> {
    return request<{ ok: boolean; action_id: string; approved: boolean; reason: string }>(
      `/api/approvals/${encodeURIComponent(actionId)}/decide`,
      {
        method: 'POST',
        body: JSON.stringify(decision)
      }
    )
  },

  // 5. Memory Vault
  async getMemoryProjects(params?: { scope?: string; workspace_dir?: string; status?: string }): Promise<{ ok: boolean; projects: MemoryProjectItem[]; total: number }> {
    const q = new URLSearchParams()
    if (params?.scope) q.set('scope', params.scope)
    if (params?.workspace_dir) q.set('workspace_dir', params.workspace_dir)
    if (params?.status) q.set('status', params.status)
    return request<{ ok: boolean; projects: MemoryProjectItem[]; total: number }>(`/api/memory/projects?${q.toString()}`)
  },

  async mergeMemoryProject(payload: MemoryProjectMergeRequest): Promise<MemoryProjectMergeResponse> {
    return request<MemoryProjectMergeResponse>('/api/memory/projects/merge', {
      method: 'POST',
      body: JSON.stringify(payload)
    })
  },

  async getMemory(params: {
    query?: string
    tag?: string
    kind?: string
    scope?: string
    project?: string
    workspace_dir?: string
    memory_id?: string
    limit?: number
    offset?: number
    include_content?: boolean
    exclude_receipts?: boolean
    status?: string
  }): Promise<MemoryListResponse> {
    const q = new URLSearchParams()
    if (params.query) q.set('query', params.query)
    if (params.tag) q.set('tag', params.tag)
    if (params.kind) q.set('kind', params.kind)
    if (params.scope) q.set('scope', params.scope)
    if (params.project) q.set('project', params.project)
    if (params.workspace_dir) q.set('workspace_dir', params.workspace_dir)
    if (params.memory_id) q.set('memory_id', params.memory_id)
    if (params.limit !== undefined) q.set('limit', String(params.limit))
    if (params.offset !== undefined) q.set('offset', String(params.offset))
    if (params.include_content !== undefined) q.set('include_content', String(params.include_content))
    if (params.exclude_receipts !== undefined) q.set('exclude_receipts', String(params.exclude_receipts))
    if (params.status) q.set('status', params.status)

    return request<MemoryListResponse>(`/api/memory?${q.toString()}`)
  },

  async saveMemory(body: MemorySaveRequest): Promise<{ ok: boolean; memory_id?: string; path?: string; error?: string }> {
    return request<{ ok: boolean; memory_id?: string; path?: string; error?: string }>('/api/memory', {
      method: 'POST',
      body: JSON.stringify(body)
    })
  },

  async deleteMemory(memoryId: string, scope: string = 'local', workspaceDir?: string): Promise<{ ok: boolean; memory_id?: string; deleted?: boolean; error?: string }> {
    const q = new URLSearchParams({ scope })
    if (workspaceDir) q.set('workspace_dir', workspaceDir)
    return request<{ ok: boolean; memory_id?: string; deleted?: boolean; error?: string }>(
      `/api/memory/${encodeURIComponent(memoryId)}?${q.toString()}`,
      { method: 'DELETE' }
    )
  },

  async getMemoryGraph(params?: { scope?: string; workspace_dir?: string }): Promise<MemoryGraphResponse> {
    const q = new URLSearchParams()
    if (params?.scope) q.set('scope', params.scope)
    if (params?.workspace_dir) q.set('workspace_dir', params.workspace_dir)
    return request<MemoryGraphResponse>(`/api/memory/graph?${q.toString()}`)
  },

  async getMemoryBacklinks(memoryId: string, params?: { scope?: string; workspace_dir?: string }): Promise<BacklinksResponse> {
    const q = new URLSearchParams({ memory_id: memoryId })
    if (params?.scope) q.set('scope', params.scope)
    if (params?.workspace_dir) q.set('workspace_dir', params.workspace_dir)
    return request<BacklinksResponse>(`/api/memory/backlinks?${q.toString()}`)
  },

  async getMemoryCanvas(memoryId: string, params?: { scope?: string; workspace_dir?: string }): Promise<MemoryCanvasResponse> {
    const q = new URLSearchParams({ memory_id: memoryId })
    if (params?.scope) q.set('scope', params.scope)
    if (params?.workspace_dir) q.set('workspace_dir', params.workspace_dir)
    return request<MemoryCanvasResponse>(`/api/memory/canvas?${q.toString()}`)
  },

  async abortChat(sessionId: string, model?: string, provider?: string): Promise<{ ok: boolean }> {
    const q = new URLSearchParams({ session_id: sessionId })
    if (model) q.set('model', model)
    if (provider) q.set('provider', provider)
    return request<{ ok: boolean }>(`/api/chat/abort?${q.toString()}`, { method: 'POST' })
  },

  // 6. SSE Fallback for Chat
  async streamChatSSE(
    payload: {
      message: string
      session_id?: string
      workspace_dir?: string
      model?: string
      provider?: string
      profile?: string
      system_prompt?: string
    },
    onChunk: (chunk: ChatChunk) => void,
    signal?: AbortSignal
  ): Promise<void> {
    const baseUrl = getStoredBackendUrl()
    const token = getStoredAccessToken()
    const url = `${baseUrl}/api/chat`

    const headers: Record<string, string> = {
      'Content-Type': 'application/json',
      'Accept': 'text/event-stream'
    }
    if (token) {
      headers['Authorization'] = `Bearer ${token}`
    }

    const res = await fetch(url, {
      method: 'POST',
      headers,
      body: JSON.stringify(payload),
      signal
    })

    if (!res.ok) {
      let detail = res.statusText
      try {
        const j = await res.json()
        detail = j.detail || detail
      } catch {}
      throw new ApiError(res.status, detail)
    }

    const reader = res.body?.getReader()
    if (!reader) throw new Error('No readable stream received from /api/chat')

    const decoder = new TextDecoder('utf-8')
    let buffer = ''

    while (true) {
      const { done, value } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      const lines = buffer.split('\n')
      buffer = lines.pop() || ''

      for (const line of lines) {
        const trimmed = line.trim()
        if (trimmed.startsWith('data:')) {
          const jsonStr = trimmed.slice(5).trim()
          if (!jsonStr) continue
          try {
            const parsed = JSON.parse(jsonStr) as ChatChunk
            onChunk(parsed)
          } catch (e) {
            console.error('Failed to parse SSE line', jsonStr, e)
          }
        }
      }
    }

    // Flush any remaining line in buffer
    if (buffer.trim()) {
      const trimmed = buffer.trim()
      if (trimmed.startsWith('data:')) {
        const jsonStr = trimmed.slice(5).trim()
        if (jsonStr) {
          try {
            const parsed = JSON.parse(jsonStr) as ChatChunk
            onChunk(parsed)
          } catch (e) {
            console.error('Failed to parse final SSE line', jsonStr, e)
          }
        }
      }
    }
  },

  // 7. Chat Session History & Memory Export
  async listChatSessions(workspaceDir?: string): Promise<{ sessions: ChatSessionSummary[]; count: number }> {
    const q = workspaceDir ? `?workspace_dir=${encodeURIComponent(workspaceDir)}` : ''
    return request<{ sessions: ChatSessionSummary[]; count: number }>(`/api/chat/sessions${q}`)
  },

  async getChatSession(sessionId: string, workspaceDir?: string): Promise<ChatSessionDetail> {
    const q = workspaceDir ? `?workspace_dir=${encodeURIComponent(workspaceDir)}` : ''
    return request<ChatSessionDetail>(`/api/chat/sessions/${encodeURIComponent(sessionId)}${q}`)
  },

  async deleteChatSession(sessionId: string, workspaceDir?: string): Promise<{ ok: boolean; session_id: string }> {
    const q = workspaceDir ? `?workspace_dir=${encodeURIComponent(workspaceDir)}` : ''
    return request<{ ok: boolean; session_id: string }>(
      `/api/chat/sessions/${encodeURIComponent(sessionId)}${q}`,
      { method: 'DELETE' }
    )
  },

  async compactChatSession(sessionId: string, workspaceDir?: string): Promise<ChatCompactionResult> {
    const q = workspaceDir ? `?workspace_dir=${encodeURIComponent(workspaceDir)}` : ''
    return request<ChatCompactionResult>(
      `/api/chat/sessions/${encodeURIComponent(sessionId)}/compact${q}`,
      { method: 'POST' }
    )
  },

  // 8. Run Analytics & Local-LLM Digest
  async getAnalytics(period: 'week' | 'month' | 'all' = 'week', workspaceDir?: string): Promise<AnalyticsResponse> {
    const q = new URLSearchParams({ period })
    if (workspaceDir) q.set('workspace_dir', workspaceDir)
    return request<AnalyticsResponse>(`/api/analytics?${q.toString()}`)
  },

  async triggerAnalyticsDigest(params?: { provider?: string; model?: string; days?: number }): Promise<{ ok: boolean; text?: string; memory_id?: string; error?: string }> {
    const q = new URLSearchParams()
    if (params?.provider) q.set('provider', params.provider)
    if (params?.model) q.set('model', params.model)
    if (params?.days) q.set('days', String(params.days))
    const qs = q.toString()
    return request<{ ok: boolean; text?: string; memory_id?: string; error?: string }>(
      `/api/analytics/digest${qs ? '?' + qs : ''}`,
      { method: 'POST' }
    )
  },

  async saveChatToMemory(
    sessionId: string,
    body: {
      title?: string
      kind?: string
      scope?: string
      workspace_dir?: string
      content?: string
      tags?: string[]
    }
  ): Promise<{ ok: boolean; memory_id?: string; path?: string; error?: string }> {
    return request<{ ok: boolean; memory_id?: string; path?: string; error?: string }>(
      `/api/chat/sessions/${encodeURIComponent(sessionId)}/save_to_memory`,
      {
        method: 'POST',
        body: JSON.stringify(body)
      }
    )
  },

  async reportBlackboxIncident(body: {
    session_id?: string
    workspace_dir?: string
    message_timestamp?: number
    offender?: string
    violation_code: string
    severity: string
    enforcement_action?: string
    evidence_snippet?: string
    skill_recipe?: string
  }): Promise<{ ok: boolean; incident_id?: string; actor_agent?: string; error?: string }> {
    return request<{ ok: boolean; incident_id?: string; actor_agent?: string; error?: string }>(
      '/api/blackbox/incidents',
      { method: 'POST', body: JSON.stringify(body) }
    )
  },

  async getBlackboxRapSheet(params: {
    actor_agent?: string
    workspace_dir?: string
    limit?: number
    window_days?: number
  } = {}): Promise<BlackboxRapSheetResponse> {
    const q = new URLSearchParams()
    if (params.actor_agent) q.set('actor_agent', params.actor_agent)
    if (params.workspace_dir) q.set('workspace_dir', params.workspace_dir)
    if (params.limit !== undefined) q.set('limit', String(params.limit))
    if (params.window_days !== undefined) q.set('window_days', String(params.window_days))
    const qs = q.toString()
    return request<BlackboxRapSheetResponse>(`/api/blackbox/rap-sheet${qs ? '?' + qs : ''}`)
  },

  async listRecipes(): Promise<RecipeInfo[]> {
    return request<RecipeInfo[]>('/api/recipes')
  },

  // 9. Server-Side Skills Catalog (Skill Vault)
  async getSkills(): Promise<{ ok: boolean; count: number; skills: SkillCatalogItem[]; skills_dir?: string }> {
    return request<{ ok: boolean; count: number; skills: SkillCatalogItem[]; skills_dir?: string }>('/api/skills')
  },

  async getSkill(skillName: string): Promise<{ ok: boolean; skill: SkillDetail }> {
    return request<{ ok: boolean; skill: SkillDetail }>(`/api/skills/${encodeURIComponent(skillName)}`)
  },

  async installSkill(body: SkillInstallRequest): Promise<{ ok: boolean; name: string; version: string; origin_repo: string; skill?: SkillCatalogItem }> {
    return request<{ ok: boolean; name: string; version: string; origin_repo: string; skill?: SkillCatalogItem }>('/api/skills', {
      method: 'POST',
      body: JSON.stringify(body)
    })
  },

  async deleteSkill(skillName: string): Promise<{ ok: boolean; name: string; deleted: boolean }> {
    return request<{ ok: boolean; name: string; deleted: boolean }>(
      `/api/skills/${encodeURIComponent(skillName)}`,
      { method: 'DELETE' }
    )
  },

  // 10. Autonomous Knowledge Graph Curator
  async getCuratorStatus(workspaceDir: string = '.'): Promise<CuratorStatus> {
    const q = new URLSearchParams()
    if (workspaceDir && workspaceDir !== '.') q.set('workspace_dir', workspaceDir)
    const qs = q.toString()
    return request<CuratorStatus>(`/api/curator/status${qs ? '?' + qs : ''}`)
  },

  async getLearningStatus(workspaceDir: string = '.'): Promise<LearningStatusResponse> {
    const q = new URLSearchParams()
    if (workspaceDir && workspaceDir !== '.') q.set('workspace_dir', workspaceDir)
    const qs = q.toString()
    return request<LearningStatusResponse>(`/api/learning/status${qs ? '?' + qs : ''}`)
  },

  async runCurator(body: CuratorRunRequest = {}): Promise<any> {
    return request<any>('/api/curator/run', {
      method: 'POST',
      body: JSON.stringify(body)
    })
  },

  // 10a. Compiled-Truth Review Queue
  async listTruthProposals(params?: {
    status?: string
    scope?: string
    workspace_dir?: string
    limit?: number
  }): Promise<TruthProposalsListResponse> {
    const q = new URLSearchParams()
    if (params?.status) q.set('status', params.status)
    if (params?.scope) q.set('scope', params.scope)
    if (params?.workspace_dir) q.set('workspace_dir', params.workspace_dir)
    if (params?.limit) q.set('limit', String(params.limit))
    const qs = q.toString()
    return request<TruthProposalsListResponse>(`/api/truth-proposals${qs ? '?' + qs : ''}`)
  },

  async getTruthProposalStats(params?: {
    scope?: string
    workspace_dir?: string
  }): Promise<TruthProposalStatsResponse> {
    const q = new URLSearchParams()
    if (params?.scope) q.set('scope', params.scope)
    if (params?.workspace_dir) q.set('workspace_dir', params.workspace_dir)
    const qs = q.toString()
    return request<TruthProposalStatsResponse>(`/api/truth-proposals/stats${qs ? '?' + qs : ''}`)
  },

  async decideTruthProposal(
    proposalId: string,
    decision: 'accept' | 'reject',
    workspaceDir?: string
  ): Promise<TruthProposalDecideResponse> {
    return request<TruthProposalDecideResponse>(
      `/api/truth-proposals/${encodeURIComponent(proposalId)}/decide`,
      {
        method: 'POST',
        body: JSON.stringify({ decision, workspace_dir: workspaceDir || '.' })
      }
    )
  },

  async seedLegacyTruthProposals(params?: {
    scope?: string
    workspace_dir?: string
  }): Promise<{ ok: boolean; seeded: number; skipped: number; errors: number }> {
    return request<{ ok: boolean; seeded: number; skipped: number; errors: number }>(
      '/api/truth-proposals/seed-legacy',
      {
        method: 'POST',
        body: JSON.stringify({
          workspace_dir: params?.workspace_dir || '.',
          scope: params?.scope || 'all'
        })
      }
    )
  },

  // 11. Creator Mode Dynamic Plugins & Vision Triage
  async getPlugins(workspaceDir: string = '.'): Promise<PluginsCatalogResponse> {
    const q = new URLSearchParams()
    if (workspaceDir && workspaceDir !== '.') q.set('workspace_dir', workspaceDir)
    const qs = q.toString()
    return request<PluginsCatalogResponse>(`/api/plugins${qs ? '?' + qs : ''}`)
  },

  async resolvePlugin(body: PluginResolveRequest): Promise<PluginResolveResponse> {
    return request<PluginResolveResponse>('/api/plugins/resolve', {
      method: 'POST',
      body: JSON.stringify(body)
    })
  },

  async inspectVision(body: VisionInspectRequest): Promise<VisionInspectResponse> {
    return request<VisionInspectResponse>('/api/vision/inspect', {
      method: 'POST',
      body: JSON.stringify(body)
    })
  },

  // 12. Connected Devices & Controlled Delegation
  async listConnectedDevices(): Promise<{ ok: boolean; devices: import('./types').ConnectedDeviceInfo[] }> {
    return request<{ ok: boolean; devices: import('./types').ConnectedDeviceInfo[] }>('/api/edge/devices')
  },

  async listWorkspaceFreezes(): Promise<import('./types').WorkspaceFreezeListResponse> {
    return request<import('./types').WorkspaceFreezeListResponse>('/api/edge/freezes')
  },

  async unfreezeWorkspace(
    freezeId: string,
    reason?: string
  ): Promise<import('./types').WorkspaceUnfreezeResponse> {
    return request<import('./types').WorkspaceUnfreezeResponse>(
      `/api/edge/freezes/${encodeURIComponent(freezeId)}/unfreeze`,
      {
        method: 'POST',
        body: JSON.stringify(reason ? { reason } : {})
      }
    )
  },

  async delegateToDevice(
    body: import('./types').DeviceDelegateRequest
  ): Promise<import('./types').DeviceDelegateResponse> {
    return request<import('./types').DeviceDelegateResponse>('/api/edge/delegate', {
      method: 'POST',
      body: JSON.stringify(body)
    })
  },

  // 12a. Edge access token lifecycle (issue / list / upgrade / revoke).
  // The raw credential appears only in the issue/upgrade response — never in
  // list results (server persists the SHA-256 hash exclusively).
  async listEdgeTokens(
    includeRevoked: boolean = true
  ): Promise<{ ok: boolean; tokens: import('./types').EdgeTokenInfo[] }> {
    const q = new URLSearchParams({ include_revoked: String(includeRevoked) })
    return request<{ ok: boolean; tokens: import('./types').EdgeTokenInfo[] }>(
      `/api/edge/tokens?${q.toString()}`
    )
  },

  async createEdgeToken(
    body: import('./types').EdgeTokenIssueRequest
  ): Promise<import('./types').EdgeTokenIssueResponse> {
    return request<import('./types').EdgeTokenIssueResponse>('/api/edge/tokens', {
      method: 'POST',
      body: JSON.stringify(body)
    })
  },

  async upgradeEdgeToken(
    body: import('./types').EdgeTokenUpgradeRequest
  ): Promise<import('./types').EdgeTokenUpgradeResponse> {
    return request<import('./types').EdgeTokenUpgradeResponse>('/api/edge/tokens/upgrade', {
      method: 'POST',
      body: JSON.stringify(body)
    })
  },

  async revokeEdgeToken(jti: string): Promise<import('./types').EdgeTokenRevokeResponse> {
    return request<import('./types').EdgeTokenRevokeResponse>(
      `/api/edge/tokens/${encodeURIComponent(jti)}`,
      { method: 'DELETE' }
    )
  },

  // 13. Swarm Cockpit — Teammates (bots), Edge host harnesses, Work orders
  async listBots(params?: { namespace?: string; status?: string }): Promise<{
    ok: boolean
    schema_version?: number
    bots: BotInfo[]
    active_leases_count: number
  }> {
    const q = new URLSearchParams()
    if (params?.namespace) q.set('namespace', params.namespace)
    if (params?.status) q.set('status', params.status)
    const qs = q.toString()
    return request<{ ok: boolean; schema_version?: number; bots: BotInfo[]; active_leases_count: number }>(
      `/api/bots${qs ? '?' + qs : ''}`
    )
  },

  async getBot(slug: string): Promise<{ ok: boolean; bot: BotInfo; leases: BotLease[] }> {
    return request<{ ok: boolean; bot: BotInfo; leases: BotLease[] }>(`/api/bots/${encodeURIComponent(slug)}`)
  },

  // POST /api/bots is an idempotent register-or-update: the response carries the
  // full registry row for the slug.
  async registerBot(body: BotCreateRequest): Promise<BotInfo & { ok: boolean }> {
    return request<BotInfo & { ok: boolean }>('/api/bots', {
      method: 'POST',
      body: JSON.stringify(body)
    })
  },

  async getBotBrief(slug: string): Promise<BotBrief> {
    return request<BotBrief>(`/api/bots/${encodeURIComponent(slug)}/brief`)
  },

  // `ifMatch` carries the last-seen revision tag so a concurrent edit is
  // rejected server-side (409) instead of being silently overwritten.
  async updateBotBrief(slug: string, body: BotBriefUpdateRequest, ifMatch?: string): Promise<BotBrief> {
    const headers: Record<string, string> = {}
    if (ifMatch) headers['If-Match'] = `"${ifMatch}"`
    return request<BotBrief>(`/api/bots/${encodeURIComponent(slug)}/brief`, {
      method: 'PUT',
      body: JSON.stringify(body),
      headers
    })
  },

  async refreshBotBrief(slug: string, force: boolean = false): Promise<BotBrief> {
    const q = new URLSearchParams()
    if (force) q.set('force', 'true')
    const qs = q.toString()
    return request<BotBrief>(`/api/bots/${encodeURIComponent(slug)}/brief/refresh${qs ? '?' + qs : ''}`, {
      method: 'POST'
    })
  },

  async pauseBot(slug: string): Promise<BotInfo & { ok: boolean }> {
    return request<BotInfo & { ok: boolean }>(`/api/bots/${encodeURIComponent(slug)}/pause`, { method: 'POST' })
  },

  async resumeBot(slug: string): Promise<BotInfo & { ok: boolean }> {
    return request<BotInfo & { ok: boolean }>(`/api/bots/${encodeURIComponent(slug)}/resume`, { method: 'POST' })
  },

  async listHostWorkspaces(hostId: string): Promise<{
    ok: boolean
    host_id: string
    workspaces: HostWorkspace[]
  }> {
    return request<{ ok: boolean; host_id: string; workspaces: HostWorkspace[] }>(
      `/api/edge/hosts/${encodeURIComponent(hostId)}/workspaces`
    )
  },

  async listHostHarnesses(hostId: string, staleAfterS: number = 120): Promise<{
    ok: boolean
    host_id: string
    harnesses: HostHarnessInfo[]
    count: number
  }> {
    const params = new URLSearchParams({ stale_after_s: String(staleAfterS) })
    return request<{ ok: boolean; host_id: string; harnesses: HostHarnessInfo[]; count: number }>(
      `/api/edge/hosts/${encodeURIComponent(hostId)}/harnesses?${params.toString()}`
    )
  },

  async listWorkOrders(params?: { status?: string; bot_slug?: string; limit?: number }): Promise<{
    ok: boolean
    orders: WorkOrderInfo[]
    count: number
  }> {
    const q = new URLSearchParams()
    if (params?.status) q.set('status', params.status)
    if (params?.bot_slug) q.set('bot_slug', params.bot_slug)
    if (params?.limit !== undefined) q.set('limit', String(params.limit))
    const qs = q.toString()
    return request<{ ok: boolean; orders: WorkOrderInfo[]; count: number }>(`/api/swarm/orders${qs ? '?' + qs : ''}`)
  },

  async getWorkOrder(orderId: string): Promise<WorkOrderDetailResponse> {
    return request<WorkOrderDetailResponse>(`/api/swarm/orders/${encodeURIComponent(orderId)}`)
  },

  async createWorkOrder(body: WorkOrderCreateRequest): Promise<{ ok: boolean; order_id: string; status: string; epoch: number }> {
    return request<{ ok: boolean; order_id: string; status: string; epoch: number }>('/api/swarm/orders', {
      method: 'POST',
      body: JSON.stringify(body)
    })
  },

  async dispatchWorkOrder(
    orderId: string,
    payload: WorkOrderDispatchPayload
  ): Promise<{ ok: boolean; order?: WorkOrderInfo; dispatch?: unknown; lease?: unknown; control_dispatch?: unknown }> {
    return request<{ ok: boolean; order?: WorkOrderInfo; dispatch?: unknown; lease?: unknown; control_dispatch?: unknown }>(
      `/api/swarm/orders/${encodeURIComponent(orderId)}/dispatch`,
      { method: 'POST', body: JSON.stringify(payload) }
    )
  },

  async pauseWorkOrder(orderId: string, body?: WorkOrderActionRequest): Promise<{ ok: boolean; order?: WorkOrderInfo; control_dispatch?: unknown }> {
    return request<{ ok: boolean; order?: WorkOrderInfo; control_dispatch?: unknown }>(
      `/api/swarm/orders/${encodeURIComponent(orderId)}/pause`,
      body ? { method: 'POST', body: JSON.stringify(body) } : { method: 'POST' }
    )
  },

  async resumeWorkOrder(orderId: string, body?: WorkOrderActionRequest): Promise<{ ok: boolean; order?: WorkOrderInfo; control_dispatch?: unknown }> {
    return request<{ ok: boolean; order?: WorkOrderInfo; control_dispatch?: unknown }>(
      `/api/swarm/orders/${encodeURIComponent(orderId)}/resume`,
      body ? { method: 'POST', body: JSON.stringify(body) } : { method: 'POST' }
    )
  },

  async cancelWorkOrder(orderId: string, body?: WorkOrderActionRequest): Promise<{ ok: boolean; order?: WorkOrderInfo; control_dispatch?: unknown }> {
    return request<{ ok: boolean; order?: WorkOrderInfo; control_dispatch?: unknown }>(
      `/api/swarm/orders/${encodeURIComponent(orderId)}/cancel`,
      body ? { method: 'POST', body: JSON.stringify(body) } : { method: 'POST' }
    )
  },

  async fenceWorkOrder(orderId: string, body: WorkOrderFenceRequest): Promise<{ ok: boolean; [key: string]: unknown }> {
    return request<{ ok: boolean; [key: string]: unknown }>(
      `/api/swarm/orders/${encodeURIComponent(orderId)}/fence`,
      { method: 'POST', body: JSON.stringify(body) }
    )
  },

  async triageWorkOrder(orderId: string): Promise<WorkOrderTriageResponse> {
    return request<WorkOrderTriageResponse>(
      `/api/swarm/orders/${encodeURIComponent(orderId)}/triage`,
      { method: 'POST' }
    )
  },

  async reconcileWorkOrders(
    body?: WorkOrderReconcileRequest
  ): Promise<WorkOrderReconcileResponse> {
    return request<WorkOrderReconcileResponse>('/api/swarm/orders/reconcile', {
      method: 'POST',
      body: JSON.stringify(body ?? { dry_run: true })
    })
  },

  // 13a. Swarm Watch (shared notification policy)
  async getSwarmWatchPolicy(): Promise<SwarmWatchPolicyResponse> {
    return request<SwarmWatchPolicyResponse>('/api/swarm/watch/policy')
  },

  async updateSwarmWatchPolicy(patch: SwarmWatchPolicyPatch): Promise<SwarmWatchPolicyResponse> {
    return request<SwarmWatchPolicyResponse>('/api/swarm/watch/policy', {
      method: 'PUT',
      body: JSON.stringify(patch)
    })
  },

  // 14. Swarm Channels (data-only coordination bus)
  async listChannels(params?: { participant?: string; limit?: number }): Promise<{
    ok: boolean
    channels: SwarmChannelInfo[]
    count: number
  }> {
    const q = new URLSearchParams()
    if (params?.participant) q.set('participant', params.participant)
    if (params?.limit !== undefined) q.set('limit', String(params.limit))
    const qs = q.toString()
    return request<{ ok: boolean; channels: SwarmChannelInfo[]; count: number }>(
      `/api/swarm/channels${qs ? '?' + qs : ''}`
    )
  },

  async createChannel(body: ChannelCreatePayload): Promise<{ ok: boolean; channel: SwarmChannelInfo }> {
    // The server returns the created row flat (channel fields at the top level);
    // normalize so callers always receive it wrapped.
    const data = await request<SwarmChannelInfo & { ok: boolean; channel?: SwarmChannelInfo }>(
      '/api/swarm/channels',
      { method: 'POST', body: JSON.stringify(body) }
    )
    return { ok: data.ok, channel: data.channel ?? data }
  },

  async listChannelMessages(
    channelId: string,
    params?: { limit?: number; before?: string; after?: string }
  ): Promise<{ ok: boolean; channel_id: string; messages: ChannelMessageInfo[]; count: number }> {
    const q = new URLSearchParams()
    if (params?.limit !== undefined) q.set('limit', String(params.limit))
    if (params?.before) q.set('before', params.before)
    if (params?.after) q.set('after', params.after)
    const qs = q.toString()
    return request<{ ok: boolean; channel_id: string; messages: ChannelMessageInfo[]; count: number }>(
      `/api/swarm/channels/${encodeURIComponent(channelId)}/messages${qs ? '?' + qs : ''}`
    )
  },

  async postChannelMessage(
    channelId: string,
    body: ChannelMessagePayload
  ): Promise<{ ok: boolean; message: ChannelMessageInfo }> {
    // Same flat-row normalization as createChannel.
    const data = await request<ChannelMessageInfo & { ok: boolean; message?: ChannelMessageInfo }>(
      `/api/swarm/channels/${encodeURIComponent(channelId)}/messages`,
      { method: 'POST', body: JSON.stringify(body) }
    )
    return { ok: data.ok, message: data.message ?? data }
  },

  async getRelatedChannels(topic: string): Promise<ChannelRelatedResponse> {
    return request<ChannelRelatedResponse>(
      `/api/swarm/channels/related?topic=${encodeURIComponent(topic)}`
    )
  },

  async finalizeChannel(channelId: string): Promise<ChannelFinalizeResponse> {
    return request<ChannelFinalizeResponse>(
      `/api/swarm/channels/${encodeURIComponent(channelId)}/finalize`,
      { method: 'POST' }
    )
  },

  async getChannelArena(channelId: string): Promise<ArenaSessionResponse> {
    return request<ArenaSessionResponse>(
      `/api/swarm/channels/${encodeURIComponent(channelId)}/arena`
    )
  },

  async cancelChannelArena(channelId: string): Promise<ArenaSessionResponse> {
    return request<ArenaSessionResponse>(
      `/api/swarm/channels/${encodeURIComponent(channelId)}/arena/cancel`,
      { method: 'POST' }
    )
  },

  async extendChannelArena(channelId: string, deltaRounds = 1): Promise<ArenaSessionResponse> {
    return request<ArenaSessionResponse>(
      `/api/swarm/channels/${encodeURIComponent(channelId)}/arena/extend`,
      { method: 'POST', body: JSON.stringify({ delta_rounds: deltaRounds }) }
    )
  },

  // 15. Personal Backlog (voice & quick-add items)
  async listBacklog(params?: {
    status?: BacklogStatus | ''
    workspace_id?: string
    limit?: number
  }): Promise<BacklogListResponse> {
    const q = new URLSearchParams()
    if (params?.status) q.set('status', params.status)
    if (params?.workspace_id) q.set('workspace_id', params.workspace_id)
    if (params?.limit !== undefined) q.set('limit', String(params.limit))
    const qs = q.toString()
    return request<BacklogListResponse>(`/api/backlog${qs ? '?' + qs : ''}`)
  },

  async createBacklogItem(body: BacklogCreatePayload): Promise<BacklogItem & { ok: boolean }> {
    return request<BacklogItem & { ok: boolean }>('/api/backlog', {
      method: 'POST',
      body: JSON.stringify(body)
    })
  },

  async updateBacklogItem(
    itemId: string,
    body: BacklogPatchPayload
  ): Promise<BacklogItem & { ok: boolean }> {
    return request<BacklogItem & { ok: boolean }>(
      `/api/backlog/${encodeURIComponent(itemId)}`,
      { method: 'PATCH', body: JSON.stringify(body) }
    )
  },

  async deleteBacklogItem(
    itemId: string
  ): Promise<{ ok: boolean; item_id?: string; deleted?: boolean }> {
    return request<{ ok: boolean; item_id?: string; deleted?: boolean }>(
      `/api/backlog/${encodeURIComponent(itemId)}`,
      { method: 'DELETE' }
    )
  }
}

export const apiClient = api



