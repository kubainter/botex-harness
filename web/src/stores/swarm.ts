import { defineStore } from 'pinia'
import { ref, computed } from 'vue'
import { api, ApiError } from '../api/client'
import { wsManager } from '../api/ws'
import type { ConnectionStatus } from '../api/ws'
import type {
  BotInfo,
  BotBrief,
  BotCreateRequest,
  BotLease,
  ConnectedDeviceInfo,
  HostWorkspace,
  HostHarnessInfo,
  WorkOrderInfo,
  WorkOrderDetail,
  WorkOrderEvent,
  WorkOrderDispatchPayload,
  WorkOrderCreateRequest,
  WorkOrderTriageResponse,
  WorkOrderReconcileRequest,
  WorkOrderReconcileResponse,
  BacklogStatus,
  BacklogItem,
  BacklogCreatePayload,
  BacklogPatchPayload,
  ArenaSessionInfo,
  ArenaTurnInfo,
  SwarmChannelInfo,
  ChannelCreatePayload,
  ChannelMessagePayload,
  ChannelMessageInfo,
  SwarmRealtimeEvent,
  EdgeTokenInfo,
  EdgeTokenIssueRequest,
  EdgeTokenUpgradeRequest,
  WorkspaceFreeze
} from '../api/types'

const CHANNEL_MESSAGE_PAGE_SIZE = 50

export type BriefSaveResult =
  | { ok: true; brief: BotBrief }
  | { ok: false; conflict: boolean; code?: string; currentEtag?: string; message: string }

export type ActionResult = { ok: boolean; message?: string }

export type OrderEventMeta = { minSeq: number | null; maxSeq: number | null; dropped: number }

const MAX_ORDER_EVENTS = 200
// Long sessions see many orders; only the most recently active buffers stay.
const MAX_TRACKED_ORDER_BUFFERS = 100

function compareOrderEvents(a: WorkOrderEvent, b: WorkOrderEvent): number {
  const sa = a.seq ?? Number.MAX_SAFE_INTEGER
  const sb = b.seq ?? Number.MAX_SAFE_INTEGER
  return sa - sb
}

/** Coerce a frame into the buffer shape: `seq` is always a finite number or null. */
function normalizeOrderEvent(raw: WorkOrderEvent): WorkOrderEvent {
  const seq = typeof raw.seq === 'number' && Number.isFinite(raw.seq) ? raw.seq : null
  return seq === raw.seq ? raw : { ...raw, seq }
}

function errorMessage(e: unknown): string {
  if (e instanceof ApiError) return e.detail || e.message
  if (e instanceof Error) return e.message
  return String(e)
}

export const useSwarmStore = defineStore('swarm', () => {
  // --- Teammates (bots) -----------------------------------------------------
  const bots = ref<BotInfo[]>([])
  const activeLeasesCount = ref<number>(0)
  const selectedBotSlug = ref<string | null>(null)
  const selectedBrief = ref<BotBrief | null>(null)
  const selectedLeases = ref<BotLease[]>([])
  const briefMissing = ref<boolean>(false)
  const loadingBots = ref<boolean>(false)
  const loadingBrief = ref<boolean>(false)
  const savingBrief = ref<boolean>(false)
  const refreshingBrief = ref<boolean>(false)
  const togglingBotSlug = ref<string | null>(null)

  // --- Edge hosts -----------------------------------------------------------
  const devices = ref<ConnectedDeviceInfo[]>([])
  const workspacesByHost = ref<Record<string, HostWorkspace[]>>({})
  const harnessesByHost = ref<Record<string, HostHarnessInfo[]>>({})
  const leasesByHost = ref<Record<string, BotLease[]>>({})
  const loadingHosts = ref<boolean>(false)
  const loadingLeases = ref<boolean>(false)
  const workspaceFreezes = ref<WorkspaceFreeze[]>([])
  const loadingWorkspaceFreezes = ref<boolean>(false)
  const unfreezingId = ref<string | null>(null)
  const loadingWorkspacesHost = ref<Set<string>>(new Set())
  const workspaceErrors = ref<Record<string, string>>({})
  const loadingHarnessHost = ref<Set<string>>(new Set())
  const harnessErrors = ref<Record<string, string>>({})

  async function fetchWorkspaceFreezes(): Promise<void> {
    loadingWorkspaceFreezes.value = true
    try {
      const res = await api.listWorkspaceFreezes()
      workspaceFreezes.value = res.freezes ?? []
    } catch (e) {
      error.value = errorMessage(e)
    } finally {
      loadingWorkspaceFreezes.value = false
    }
  }

  async function unfreezeWorkspace(freezeId: string, reason?: string): Promise<ActionResult> {
    unfreezingId.value = freezeId
    error.value = null
    try {
      await api.unfreezeWorkspace(freezeId, reason)
      workspaceFreezes.value = workspaceFreezes.value.filter((f) => f.freeze_id !== freezeId)
      return { ok: true }
    } catch (e) {
      const message = errorMessage(e)
      error.value = message
      return { ok: false, message }
    } finally {
      unfreezingId.value = null
    }
  }

  // --- Personal Backlog -----------------------------------------------------
  const backlogItems = ref<BacklogItem[]>([])
  const loadingBacklog = ref<boolean>(false)
  const backlogError = ref<string | null>(null)
  const mutatingBacklogId = ref<string | null>(null)

  function parseBacklogWorkOrder(item: BacklogItem): Record<string, unknown> {
    if (item.parsed_work_order && typeof item.parsed_work_order === 'object') {
      return { ...item.parsed_work_order }
    }
    const raw = item.parsed_work_order_json
    if (raw && typeof raw === 'object') return { ...raw }
    if (typeof raw === 'string' && raw.trim()) {
      try {
        const parsed = JSON.parse(raw)
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
          return parsed as Record<string, unknown>
        }
      } catch {
        return {}
      }
    }
    return {}
  }

  async function fetchBacklog(status?: BacklogStatus | ''): Promise<void> {
    loadingBacklog.value = true
    backlogError.value = null
    try {
      const res = await api.listBacklog(status ? { status } : undefined)
      backlogItems.value = res.items ?? []
    } catch (e) {
      backlogError.value = errorMessage(e)
    } finally {
      loadingBacklog.value = false
    }
  }

  async function createBacklogItem(
    payload: BacklogCreatePayload
  ): Promise<{ ok: boolean; item?: BacklogItem; message?: string }> {
    mutatingBacklogId.value = '__create__'
    backlogError.value = null
    try {
      const created = await api.createBacklogItem(payload)
      const item: BacklogItem = {
        item_id: created.item_id,
        host_origin: created.host_origin,
        workspace_id: created.workspace_id,
        repo_hint: created.repo_hint,
        transcript_masked: created.transcript_masked,
        parsed_work_order_json: created.parsed_work_order_json,
        parsed_work_order: created.parsed_work_order,
        status: created.status,
        created_at: created.created_at,
        expires_at: created.expires_at
      }
      backlogItems.value = [item, ...backlogItems.value.filter((x) => x.item_id !== item.item_id)]
      return { ok: true, item }
    } catch (e) {
      const message = errorMessage(e)
      backlogError.value = message
      return { ok: false, message }
    } finally {
      mutatingBacklogId.value = null
    }
  }

  async function updateBacklogItem(
    itemId: string,
    patch: BacklogPatchPayload
  ): Promise<{ ok: boolean; item?: BacklogItem; message?: string }> {
    mutatingBacklogId.value = itemId
    backlogError.value = null
    try {
      const updated = await api.updateBacklogItem(itemId, patch)
      const idx = backlogItems.value.findIndex((x) => x.item_id === itemId)
      if (idx >= 0) {
        backlogItems.value[idx] = { ...backlogItems.value[idx], ...updated }
      }
      return { ok: true, item: idx >= 0 ? backlogItems.value[idx] : updated }
    } catch (e) {
      const message = errorMessage(e)
      backlogError.value = message
      return { ok: false, message }
    } finally {
      mutatingBacklogId.value = null
    }
  }

  async function deleteBacklogItem(itemId: string): Promise<ActionResult> {
    mutatingBacklogId.value = itemId
    backlogError.value = null
    try {
      await api.deleteBacklogItem(itemId)
      backlogItems.value = backlogItems.value.filter((x) => x.item_id !== itemId)
      return { ok: true }
    } catch (e) {
      const message = errorMessage(e)
      backlogError.value = message
      return { ok: false, message }
    } finally {
      mutatingBacklogId.value = null
    }
  }

  async function promoteBacklogToOrder(
    item: BacklogItem,
    overrides?: Partial<WorkOrderCreateRequest>
  ): Promise<{ ok: boolean; order_id?: string; message?: string }> {
    mutatingBacklogId.value = item.item_id
    backlogError.value = null
    try {
      const parsed = parseBacklogWorkOrder(item)
      const safeStem = item.item_id.replace(/[^a-zA-Z0-9_-]/g, '-').slice(0, 40) || 'item'
      const orderId =
        (overrides?.order_id && overrides.order_id.trim()) ||
        `wo-${safeStem}-${Date.now().toString(36)}`
      const defaultGoal =
        (typeof parsed.goal === 'string' && parsed.goal.trim()) ||
        item.transcript_masked ||
        item.item_id
      const defaultWorkspace =
        (typeof parsed.workspace_id === 'string' && parsed.workspace_id.trim()) ||
        item.workspace_id ||
        ''
      const defaultMode =
        (typeof parsed.mode_request === 'string' && parsed.mode_request.trim()) || 'readonly'
      const mergedPayload: Record<string, unknown> = {
        ...parsed,
        goal: defaultGoal,
        workspace_id: defaultWorkspace,
        repo_hint: item.repo_hint || '',
        mode_request: defaultMode,
        backlog_item_id: item.item_id,
        ...(overrides?.payload ?? {})
      }
      const createReq: WorkOrderCreateRequest = {
        order_id: orderId,
        bot_slug: overrides?.bot_slug ?? (typeof parsed.bot_slug === 'string' ? parsed.bot_slug : ''),
        host_id: overrides?.host_id ?? (typeof parsed.host_id === 'string' ? parsed.host_id : ''),
        status: overrides?.status || 'QUEUED',
        payload: mergedPayload
      }
      const created = await api.createWorkOrder(createReq)
      if (!created?.ok) {
        const message = 'WorkOrder creation returned not ok'
        backlogError.value = message
        return { ok: false, message }
      }
      const nowIso = new Date().toISOString()
      const newOrder: WorkOrderInfo = {
        order_id: created.order_id || orderId,
        bot_slug: createReq.bot_slug || '',
        status: created.status || 'QUEUED',
        epoch: created.epoch ?? 0,
        host_id: createReq.host_id || undefined,
        workspace_id: String(mergedPayload.workspace_id || '') || undefined,
        created_at: nowIso,
        updated_at: nowIso,
        ...mergedPayload
      }
      orders.value = [newOrder, ...orders.value.filter((o) => o.order_id !== newOrder.order_id)]
      try {
        const patched = await api.updateBacklogItem(item.item_id, { status: 'dispatched' })
        const idx = backlogItems.value.findIndex((x) => x.item_id === item.item_id)
        if (idx >= 0) {
          backlogItems.value[idx] = { ...backlogItems.value[idx], ...patched, status: 'dispatched' }
        }
      } catch (patchErr) {
        backlogError.value = errorMessage(patchErr)
      }
      return { ok: true, order_id: newOrder.order_id }
    } catch (e) {
      const message = errorMessage(e)
      backlogError.value = message
      return { ok: false, message }
    } finally {
      mutatingBacklogId.value = null
    }
  }

  // --- Edge access tokens ---------------------------------------------------
  const edgeTokens = ref<EdgeTokenInfo[]>([])
  const loadingTokens = ref<boolean>(false)
  const tokenError = ref<string | null>(null)
  const tokenBusy = ref<boolean>(false)

  // --- Work orders ----------------------------------------------------------
  const orders = ref<WorkOrderInfo[]>([])
  const loadingOrders = ref<boolean>(false)
  const mutatingOrderId = ref<string | null>(null)
  let lastOrdersParams: { status?: string; bot_slug?: string; limit?: number } | undefined

  // --- Channels (data-only coordination bus) --------------------------------
  const channels = ref<SwarmChannelInfo[]>([])
  const selectedChannelId = ref<string | null>(null)
  const messagesByChannel = ref<Record<string, ChannelMessageInfo[]>>({})
  const hasMoreOlderByChannel = ref<Record<string, boolean>>({})
  const loadingChannels = ref<boolean>(false)
  const loadingMessages = ref<boolean>(false)
  const postingMessage = ref<boolean>(false)
  const finalizingChannelId = ref<string | null>(null)
  const arenaByChannel = ref<Record<string, ArenaSessionInfo | null>>({})
  const arenaFailureByChannel = ref<Record<string, ArenaTurnInfo | null>>({})
  const arenaBusyChannelId = ref<string | null>(null)
  const channelError = ref<string | null>(null)
  const realtimeStatus = ref<ConnectionStatus>('DISCONNECTED')
  let realtimeCleanup: (() => void) | null = null

  const error = ref<string | null>(null)
  const briefError = ref<string | null>(null)
  const botError = ref<string | null>(null)

  const selectedBot = computed<BotInfo | null>(
    () => bots.value.find((b) => b.slug === selectedBotSlug.value) ?? null
  )
  const selectedChannel = computed<SwarmChannelInfo | null>(
    () => channels.value.find((c) => c.channel_id === selectedChannelId.value) ?? null
  )

  // Presentation ordering: most recently active channel first (updated_at is
  // bumped server-side and client-side on new messages; falls back to created_at).
  const sortedChannels = computed<SwarmChannelInfo[]>(() =>
    [...channels.value].sort((a, b) => {
      const act = (b.updated_at || b.created_at).localeCompare(a.updated_at || a.created_at)
      return act || b.created_at.localeCompare(a.created_at) || a.channel_id.localeCompare(b.channel_id)
    })
  )
  const selectedChannelMessages = computed<ChannelMessageInfo[]>(
    () => messagesByChannel.value[selectedChannelId.value ?? ''] ?? []
  )
  const selectedChannelArena = computed<ArenaSessionInfo | null>(
    () => arenaByChannel.value[selectedChannelId.value ?? ''] ?? null
  )
  const selectedChannelArenaFailure = computed<ArenaTurnInfo | null>(
    () => arenaFailureByChannel.value[selectedChannelId.value ?? ''] ?? null
  )

  function upsertBotRow(row: BotInfo): void {
    const idx = bots.value.findIndex((b) => b.slug === row.slug)
    if (idx >= 0) bots.value[idx] = { ...bots.value[idx], ...row }
    else bots.value.push(row)
    bots.value.sort((a, b) => a.slug.localeCompare(b.slug))
  }

  function clearSelection(): void {
    selectedBotSlug.value = null
    selectedBrief.value = null
    selectedLeases.value = []
    briefMissing.value = false
    briefError.value = null
  }

  async function fetchBots(params?: { namespace?: string; status?: string }): Promise<void> {
    loadingBots.value = true
    error.value = null
    try {
      const res = await api.listBots(params)
      bots.value = res.bots ?? []
      activeLeasesCount.value = res.active_leases_count ?? 0
      if (selectedBotSlug.value && !bots.value.some((b) => b.slug === selectedBotSlug.value)) {
        clearSelection()
      }
    } catch (e) {
      error.value = errorMessage(e)
    } finally {
      loadingBots.value = false
    }
  }

  async function selectBot(slug: string | null, opts?: { force?: boolean }): Promise<void> {
    if (!opts?.force && slug === selectedBotSlug.value && (selectedBrief.value || briefMissing.value)) return
    selectedBotSlug.value = slug
    selectedBrief.value = null
    selectedLeases.value = []
    briefMissing.value = false
    briefError.value = null
    if (!slug) return

    loadingBrief.value = true
    try {
      const [detailRes, briefRes] = await Promise.allSettled([api.getBot(slug), api.getBotBrief(slug)])
      if (selectedBotSlug.value !== slug) return
      if (detailRes.status === 'fulfilled') {
        upsertBotRow(detailRes.value.bot)
        selectedLeases.value = detailRes.value.leases ?? []
      }
      if (briefRes.status === 'fulfilled') {
        selectedBrief.value = briefRes.value
      } else {
        const e = briefRes.reason
        if (e instanceof ApiError && e.status === 404) briefMissing.value = true
        else briefError.value = errorMessage(e)
      }
    } finally {
      if (selectedBotSlug.value === slug) loadingBrief.value = false
    }
  }

  async function saveBrief(content: string, pinned: boolean, opts?: { force?: boolean }): Promise<BriefSaveResult> {
    const slug = selectedBotSlug.value
    if (!slug) return { ok: false, conflict: false, message: 'No teammate selected.' }
    savingBrief.value = true
    try {
      const brief = await api.updateBotBrief(slug, { content, pinned }, opts?.force ? undefined : selectedBrief.value?.etag)
      if (selectedBotSlug.value === slug) {
        selectedBrief.value = brief
        briefMissing.value = false
      }
      return { ok: true, brief }
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        const payload = e.payload as { error?: string; current_etag?: string } | undefined
        return {
          ok: false,
          conflict: true,
          code: payload?.error,
          currentEtag: payload?.current_etag,
          message: e.detail || 'The brief changed on the server while you were editing.'
        }
      }
      if (e instanceof ApiError && e.status === 422) {
        const payload = e.payload as { error?: string; tokens?: number; budget?: number } | undefined
        let message = e.detail || 'The server rejected the brief content.'
        if (payload?.error === 'BRIEF_TOO_LARGE' && typeof payload.tokens === 'number' && typeof payload.budget === 'number') {
          message = `Brief too large: ~${payload.tokens} tokens vs budget ${payload.budget}.`
        }
        return { ok: false, conflict: false, code: payload?.error, message }
      }
      return { ok: false, conflict: false, message: errorMessage(e) }
    } finally {
      savingBrief.value = false
    }
  }

  async function refreshBrief(force: boolean = false): Promise<ActionResult> {
    const slug = selectedBotSlug.value
    if (!slug) return { ok: false, message: 'No teammate selected.' }
    refreshingBrief.value = true
    try {
      const brief = await api.refreshBotBrief(slug, force)
      if (selectedBotSlug.value === slug) {
        selectedBrief.value = brief
        briefMissing.value = false
      }
      return { ok: true }
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        const payload = e.payload as { status?: string } | undefined
        if (payload?.status === 'already_running') {
          return { ok: false, message: 'A synthesis is already running for this teammate — check back shortly.' }
        }
      }
      return { ok: false, message: errorMessage(e) }
    } finally {
      refreshingBrief.value = false
    }
  }

  async function toggleBotPause(bot: BotInfo): Promise<ActionResult> {
    togglingBotSlug.value = bot.slug
    error.value = null
    try {
      const { ok: _ok, ...row } =
        bot.status === 'active' ? await api.pauseBot(bot.slug) : await api.resumeBot(bot.slug)
      upsertBotRow(row)
      return { ok: true }
    } catch (e) {
      return { ok: false, message: errorMessage(e) }
    } finally {
      togglingBotSlug.value = null
    }
  }

  async function registerBot(body: BotCreateRequest): Promise<ActionResult> {
    botError.value = null
    try {
      const res = await api.registerBot(body)
      const { ok: _ok, ...row } = res
      upsertBotRow(row)
      return { ok: true }
    } catch (e) {
      botError.value = errorMessage(e)
      return { ok: false, message: botError.value }
    }
  }

  // --- Edge hosts -----------------------------------------------------------

  async function fetchHosts(): Promise<void> {
    loadingHosts.value = true
    error.value = null
    try {
      const res = await api.listConnectedDevices()
      // Backend emits epoch seconds; normalize to milliseconds once at the
      // store boundary so every consumer shares the Date.now() unit.
      devices.value = (res.devices ?? []).map((d) => ({
        ...d,
        connected_at:
          typeof d.connected_at === 'number' && Number.isFinite(d.connected_at) ? d.connected_at * 1000 : 0,
        last_seen_at:
          typeof d.last_seen_at === 'number' && Number.isFinite(d.last_seen_at) ? d.last_seen_at * 1000 : 0
      }))
    } catch (e) {
      error.value = errorMessage(e)
    } finally {
      loadingHosts.value = false
    }
  }

  const WORKSPACE_STATES: Record<string, 'enrolled' | 'candidate' | 'disabled'> = {
    enrolled: 'enrolled',
    candidate: 'candidate',
    disabled: 'disabled'
  }

  function sanitizeWorkspaceRows(
    hostId: string,
    rows: Array<Partial<HostWorkspace> | Record<string, unknown>>,
    prev: HostWorkspace[],
    fallbackLastSeen?: string
  ): HostWorkspace[] {
    const out: HostWorkspace[] = []
    const seen = new Set<string>()
    for (const item of rows) {
      const raw = (item ?? {}) as Partial<HostWorkspace>
      const wsId = typeof raw.workspace_id === 'string' ? raw.workspace_id.trim() : ''
      if (!wsId || seen.has(wsId)) continue
      seen.add(wsId)
      const old = prev.find((p) => p.workspace_id === wsId)
      const rawState = typeof raw.state === 'string' ? raw.state.trim().toLowerCase() : ''
      const state = WORKSPACE_STATES[rawState] ?? old?.state ?? 'enrolled'
      const connected =
        typeof raw.connected === 'boolean'
          ? raw.connected
          : old !== undefined
            ? old.connected
            : devices.value.some((d) => d.device_id === hostId && d.workspace_id === wsId && d.healthy !== false)
      const label = typeof raw.label === 'string' ? raw.label.trim() : old?.label ?? ''
      const lastSeen =
        typeof raw.last_seen === 'string' && raw.last_seen.trim()
          ? raw.last_seen.trim()
          : typeof fallbackLastSeen === 'string' && fallbackLastSeen.trim()
            ? fallbackLastSeen.trim()
            : old?.last_seen ?? ''
      out.push({
        workspace_id: wsId,
        label,
        state,
        connected,
        last_seen: lastSeen
      })
    }
    return out
  }

  async function fetchHostWorkspaces(hostId: string): Promise<void> {
    loadingWorkspacesHost.value.add(hostId)
    const { [hostId]: _prev, ...restErrors } = workspaceErrors.value
    workspaceErrors.value = restErrors
    try {
      const res = await api.listHostWorkspaces(hostId)
      const prev = workspacesByHost.value[hostId] ?? []
      workspacesByHost.value = {
        ...workspacesByHost.value,
        [hostId]: sanitizeWorkspaceRows(hostId, res.workspaces ?? [], prev)
      }
    } catch (e) {
      workspacesByHost.value = { ...workspacesByHost.value, [hostId]: [] }
      workspaceErrors.value = { ...workspaceErrors.value, [hostId]: errorMessage(e) }
    } finally {
      loadingWorkspacesHost.value.delete(hostId)
    }
  }

  async function fetchHostHarnesses(hostId: string, staleAfterS: number = 120): Promise<void> {
    loadingHarnessHost.value.add(hostId)
    const { [hostId]: _prev, ...restErrors } = harnessErrors.value
    harnessErrors.value = restErrors
    try {
      const res = await api.listHostHarnesses(hostId, staleAfterS)
      harnessesByHost.value = { ...harnessesByHost.value, [hostId]: res.harnesses ?? [] }
    } catch (e) {
      harnessesByHost.value = { ...harnessesByHost.value, [hostId]: [] }
      harnessErrors.value = { ...harnessErrors.value, [hostId]: errorMessage(e) }
    } finally {
      loadingHarnessHost.value.delete(hostId)
    }
  }

  // Aggregates per-bot leases into a host-keyed summary. Non-fatal: hosts
  // render fine without it when the roster lookup fails.
  async function fetchLeases(): Promise<void> {
    loadingLeases.value = true
    try {
      if (!bots.value.length) await fetchBots()
      const lists = await Promise.all(
        bots.value.slice(0, 50).map(async (b) => {
          try {
            const detail = await api.getBot(b.slug)
            return detail.leases ?? []
          } catch {
            return [] as BotLease[]
          }
        })
      )
      const byHost: Record<string, BotLease[]> = {}
      for (const leases of lists) {
        for (const lease of leases) {
          ;(byHost[lease.host_id] ||= []).push(lease)
        }
      }
      leasesByHost.value = byHost
      const total = Object.values(byHost).reduce((n, ls) => n + ls.length, 0)
      if (total > 0 || activeLeasesCount.value === 0) activeLeasesCount.value = total
    } catch {
      // keep previous state on transient failure
    } finally {
      loadingLeases.value = false
    }
  }

  // Issue/upgrade responses carry the raw credential exactly once; the store
  // keeps only the public record — the raw value lives in the view until the
  // user acknowledges the one-time display.
  async function fetchEdgeTokens(): Promise<void> {
    loadingTokens.value = true
    tokenError.value = null
    try {
      const res = await api.listEdgeTokens()
      edgeTokens.value = res.tokens ?? []
    } catch (e) {
      tokenError.value = errorMessage(e)
    } finally {
      loadingTokens.value = false
    }
  }

  async function issueEdgeToken(
    body: EdgeTokenIssueRequest
  ): Promise<{ raw: string; record: EdgeTokenInfo } | null> {
    tokenBusy.value = true
    tokenError.value = null
    try {
      const res = await api.createEdgeToken(body)
      edgeTokens.value = [res.record, ...edgeTokens.value]
      return { raw: res.token, record: res.record }
    } catch (e) {
      tokenError.value = errorMessage(e)
      return null
    } finally {
      tokenBusy.value = false
    }
  }

  async function upgradeEdgeToken(
    body: EdgeTokenUpgradeRequest
  ): Promise<{ raw: string; record: EdgeTokenInfo } | null> {
    tokenBusy.value = true
    tokenError.value = null
    try {
      const res = await api.upgradeEdgeToken(body)
      const revoked = new Set(res.revoked_jtis)
      edgeTokens.value = [res.record, ...edgeTokens.value.filter((t) => !revoked.has(t.jti))]
      return { raw: res.token, record: res.record }
    } catch (e) {
      tokenError.value = errorMessage(e)
      return null
    } finally {
      tokenBusy.value = false
    }
  }

  async function revokeEdgeToken(jti: string): Promise<boolean> {
    tokenBusy.value = true
    tokenError.value = null
    try {
      await api.revokeEdgeToken(jti)
      edgeTokens.value = edgeTokens.value.map((t) => (t.jti === jti ? { ...t, revoked: true } : t))
      return true
    } catch (e) {
      tokenError.value = errorMessage(e)
      return false
    } finally {
      tokenBusy.value = false
    }
  }

  // --- Work orders ----------------------------------------------------------

  function applyOrderPatch(orderId: string, patch: Partial<WorkOrderInfo>): void {
    const idx = orders.value.findIndex((o) => o.order_id === orderId)
    if (idx >= 0) orders.value[idx] = { ...orders.value[idx], ...patch }
  }

  async function fetchOrders(params?: { status?: string; bot_slug?: string; limit?: number }): Promise<void> {
    loadingOrders.value = true
    error.value = null
    lastOrdersParams = params
    try {
      const res = await api.listWorkOrders(params)
      const next = res.orders ?? []
      // A deep-linked order can fall outside the listed page; keep it visible while selected.
      const selectedId = selectedOrderId.value
      const selected = selectedId ? orders.value.find((o) => o.order_id === selectedId) : undefined
      orders.value = selected && !next.some((o) => o.order_id === selectedId) ? [selected, ...next] : next
    } catch (e) {
      error.value = errorMessage(e)
    } finally {
      loadingOrders.value = false
    }
  }

  async function mutateOrder(
    orderId: string,
    fn: () => Promise<{ ok: boolean; order?: WorkOrderInfo; control_dispatch?: unknown }>
  ): Promise<ActionResult> {
    mutatingOrderId.value = orderId
    error.value = null
    try {
      const res = await fn()
      if (res.order) applyOrderPatch(orderId, res.order)
      else await fetchOrders(lastOrdersParams)
      return { ok: true }
    } catch (e) {
      return { ok: false, message: errorMessage(e) }
    } finally {
      mutatingOrderId.value = null
    }
  }

  async function pauseOrder(orderId: string, body?: { reason?: string; host_id?: string; fencing_token?: string; fencing_epoch?: number }): Promise<ActionResult> {
    return mutateOrder(orderId, () => api.pauseWorkOrder(orderId, body))
  }

  async function resumeOrder(orderId: string, body?: { reason?: string; host_id?: string; fencing_token?: string; fencing_epoch?: number }): Promise<ActionResult> {
    return mutateOrder(orderId, () => api.resumeWorkOrder(orderId, body))
  }

  async function cancelOrder(orderId: string, body?: { reason?: string; host_id?: string; fencing_token?: string; fencing_epoch?: number }): Promise<ActionResult> {
    return mutateOrder(orderId, () => api.cancelWorkOrder(orderId, body))
  }

  async function fenceOrder(orderId: string, body: { expected_epoch: number; reason?: string; status?: string }): Promise<ActionResult> {
    return mutateOrder(orderId, () => api.fenceWorkOrder(orderId, body))
  }

  const triagingOrderId = ref<string | null>(null)
  const reconcilingOrders = ref<boolean>(false)

  async function triageWorkOrder(
    orderId: string
  ): Promise<{ ok: boolean; triage?: WorkOrderTriageResponse; message?: string }> {
    triagingOrderId.value = orderId
    error.value = null
    try {
      const res = await api.triageWorkOrder(orderId)
      if (res.order) {
        applyOrderPatch(orderId, res.order)
      } else if (res.bot_slug) {
        applyOrderPatch(orderId, { bot_slug: res.bot_slug })
      }
      return { ok: Boolean(res.ok), triage: res }
    } catch (e) {
      const message = errorMessage(e)
      error.value = message
      return { ok: false, message }
    } finally {
      triagingOrderId.value = null
    }
  }

  async function reconcileWorkOrders(
    opts?: WorkOrderReconcileRequest
  ): Promise<{ ok: boolean; result?: WorkOrderReconcileResponse; message?: string }> {
    reconcilingOrders.value = true
    error.value = null
    try {
      const res = await api.reconcileWorkOrders(opts ?? { dry_run: true })
      if (!res.dry_run && Array.isArray(res.cancelled) && res.cancelled.length > 0) {
        const cancelledSet = new Set(res.cancelled)
        orders.value = orders.value.map((o) =>
          cancelledSet.has(o.order_id) ? { ...o, status: 'CANCELLED' } : o
        )
      }
      return { ok: Boolean(res.ok), result: res }
    } catch (e) {
      const message = errorMessage(e)
      error.value = message
      return { ok: false, message }
    } finally {
      reconcilingOrders.value = false
    }
  }

  async function dispatchOrder(orderId: string, payload: WorkOrderDispatchPayload): Promise<ActionResult> {
    mutatingOrderId.value = orderId
    error.value = null
    try {
      const res = await api.dispatchWorkOrder(orderId, payload)
      if (res.order) {
        applyOrderPatch(orderId, {
          ...res.order,
          host_id: res.order.host_id ?? payload.host_id,
          workspace_id: res.order.workspace_id ?? payload.workspace_id,
          harness_id: res.order.harness_id ?? payload.harness_id,
          verification_pending: false
        })
      }
      await fetchOrders(lastOrdersParams)
      const refreshed = orders.value.find((o) => o.order_id === orderId)
      if (refreshed) {
        applyOrderPatch(orderId, {
          ...(res.order ?? {}),
          host_id: refreshed.host_id ?? res.order?.host_id ?? payload.host_id,
          workspace_id: refreshed.workspace_id ?? res.order?.workspace_id ?? payload.workspace_id,
          harness_id: refreshed.harness_id ?? res.order?.harness_id ?? payload.harness_id
        })
      }
      void fetchLeases()
      return { ok: true }
    } catch (e) {
      return { ok: false, message: errorMessage(e) }
    } finally {
      mutatingOrderId.value = null
    }
  }

  // --- WorkOrder detail & live event ring buffer ----------------------------

  const selectedOrderId = ref<string | null>(null)
  const loadingOrderDetail = ref<boolean>(false)
  const orderEventsById = ref<Map<string, WorkOrderEvent[]>>(new Map())
  const orderEventMetaById = ref<Map<string, OrderEventMeta>>(new Map())

  function selectOrder(orderId: string | null): void {
    selectedOrderId.value = orderId
  }

  function getOrderEvents(orderId: string): WorkOrderEvent[] {
    return orderEventsById.value.get(orderId) || []
  }

  function getOrderEventMeta(orderId: string): OrderEventMeta {
    return orderEventMetaById.value.get(orderId) || { minSeq: null, maxSeq: null, dropped: 0 }
  }

  function setOrderEvents(orderId: string, next: WorkOrderEvent[], droppedDelta = 0): void {
    let dropped = getOrderEventMeta(orderId).dropped + droppedDelta
    // Cap the ring buffer, dropping the oldest entries.
    if (next.length > MAX_ORDER_EVENTS) {
      dropped += next.length - MAX_ORDER_EVENTS
      next = next.slice(-MAX_ORDER_EVENTS)
    }
    const first = next.find((ev) => ev.seq !== null)
    const last = [...next].reverse().find((ev) => ev.seq !== null)
    // Re-insert so the Map order tracks recency, then evict the least recently
    // active buffers — never the one the inspector is showing.
    orderEventsById.value.delete(orderId)
    orderEventsById.value.set(orderId, next)
    orderEventMetaById.value.set(orderId, {
      minSeq: first?.seq ?? null,
      maxSeq: last?.seq ?? null,
      dropped
    })
    while (orderEventsById.value.size > MAX_TRACKED_ORDER_BUFFERS) {
      const oldest = orderEventsById.value.keys().next().value
      if (oldest === undefined || oldest === selectedOrderId.value) break
      orderEventsById.value.delete(oldest)
      orderEventMetaById.value.delete(oldest)
    }
  }

  /**
   * Merge a batch (REST backfill or replay) into the buffer. `prefer` names the side
   * that wins on the same seq: live frames over a late backfill, and the reverse when
   * a live replay lands on an already-known seq.
   */
  function mergeOrderEvents(
    orderId: string,
    incoming: WorkOrderEvent[],
    prefer: 'incoming' | 'existing' = 'existing'
  ): void {
    if (!orderId || incoming.length === 0) return
    const bySeq = new Map<number, WorkOrderEvent>()
    const unsequenced: WorkOrderEvent[] = []
    // The losing side is written first so the winner overwrites it on the same seq.
    const existing = getOrderEvents(orderId)
    const [loser, winner] = prefer === 'incoming' ? [existing, incoming] : [incoming, existing]
    for (const raw of [...loser, ...winner]) {
      const ev = normalizeOrderEvent(raw)
      if (ev.seq !== null) bySeq.set(ev.seq, ev)
      else unsequenced.push(ev)
    }
    setOrderEvents(orderId, [...bySeq.values()].sort(compareOrderEvents).concat(unsequenced))
  }

  /** Append one realtime lifecycle event; a replay replaces the stored copy of its seq. */
  function appendOrderEvent(raw: WorkOrderEvent): void {
    const event = normalizeOrderEvent(raw)
    const orderId = event.order_id
    if (!orderId) return
    const meta = getOrderEventMeta(orderId)
    if (event.seq !== null && meta.maxSeq !== null && event.seq <= meta.maxSeq) {
      mergeOrderEvents(orderId, [event], 'incoming')
      return
    }
    setOrderEvents(orderId, [...getOrderEvents(orderId), event])
  }

  /** Load one order by id (deep-link target) and merge it into the list. */
  async function fetchOrderDetail(orderId: string): Promise<WorkOrderDetail | null> {
    loadingOrderDetail.value = true
    error.value = null
    try {
      const res = await api.getWorkOrder(orderId)
      const detail = res.order
      const idx = orders.value.findIndex((o) => o.order_id === detail.order_id)
      if (idx >= 0) orders.value[idx] = { ...orders.value[idx], ...detail }
      else orders.value.unshift(detail)
      if (res.events?.length) mergeOrderEvents(detail.order_id, res.events)
      return detail
    } catch (e) {
      error.value = errorMessage(e)
      return null
    } finally {
      loadingOrderDetail.value = false
    }
  }

  // --- Channels (data-only coordination bus) --------------------------------

  function upsertChannelRow(row: SwarmChannelInfo): void {
    const idx = channels.value.findIndex((c) => c.channel_id === row.channel_id)
    if (idx >= 0) channels.value[idx] = { ...channels.value[idx], ...row }
    else channels.value.push(row)
  }

  function dedupeMessagesSorted(list: ChannelMessageInfo[]): ChannelMessageInfo[] {
    const seen = new Set<string>()
    const out: ChannelMessageInfo[] = []
    for (const m of list) {
      if (seen.has(m.message_id)) continue
      seen.add(m.message_id)
      out.push(m)
    }
    return out.sort((a, b) => a.created_at.localeCompare(b.created_at) || a.message_id.localeCompare(b.message_id))
  }

  function appendChannelMessage(channelId: string, message: ChannelMessageInfo): void {
    const existing = messagesByChannel.value[channelId]
    if (!existing) return // channel never opened: history loads on select
    if (existing.some((m) => m.message_id === message.message_id)) return
    messagesByChannel.value = {
      ...messagesByChannel.value,
      [channelId]: dedupeMessagesSorted([...existing, message])
    }
  }

  function bumpChannelUpdated(channelId: string, ts?: string): void {
    const idx = channels.value.findIndex((c) => c.channel_id === channelId)
    if (idx < 0) return
    const next = ts ?? new Date().toISOString()
    if (channels.value[idx].updated_at >= next) return
    channels.value[idx] = { ...channels.value[idx], updated_at: next }
  }

  async function fetchChannels(params?: { participant?: string; limit?: number }): Promise<void> {
    loadingChannels.value = true
    channelError.value = null
    try {
      const res = await api.listChannels(params)
      channels.value = res.channels ?? []
      if (selectedChannelId.value && !channels.value.some((c) => c.channel_id === selectedChannelId.value)) {
        selectedChannelId.value = null
      }
    } catch (e) {
      channelError.value = errorMessage(e)
    } finally {
      loadingChannels.value = false
    }
  }

  async function createChannel(body: ChannelCreatePayload): Promise<ActionResult> {
    channelError.value = null
    try {
      const res = await api.createChannel(body)
      upsertChannelRow(res.channel)
      return { ok: true }
    } catch (e) {
      return { ok: false, message: errorMessage(e) }
    }
  }

  async function selectChannel(channelId: string | null): Promise<void> {
    selectedChannelId.value = channelId
    if (!channelId) return
    const tasks: Promise<void>[] = []
    if (!messagesByChannel.value[channelId]) {
      tasks.push(fetchChannelMessages(channelId))
    }
    tasks.push(fetchChannelArena(channelId))
    await Promise.all(tasks)
  }

  async function fetchChannelArena(channelId: string): Promise<void> {
    try {
      const res = await api.getChannelArena(channelId)
      if (res?.ok && res.arena) {
        arenaByChannel.value = { ...arenaByChannel.value, [channelId]: res.arena }
        const failed = (res.turns ?? []).filter(
          (turn) => turn.status === 'failed' && (turn.error_code || turn.error_detail)
        )
        arenaFailureByChannel.value = {
          ...arenaFailureByChannel.value,
          [channelId]: failed.length ? failed[failed.length - 1] : null,
        }
      }
    } catch (e) {
      const status = (e as { status?: number } | null)?.status
      if (status === 404) {
        arenaByChannel.value = { ...arenaByChannel.value, [channelId]: null }
      }
    }
  }

  // Arena action errors carry a structured payload ({error, detail}) from the
  // typed arena endpoints — surface the operator-facing detail, not raw JSON.
  function arenaActionError(e: unknown): string {
    const payload = (e as { payload?: unknown } | null)?.payload
    if (payload && typeof payload === 'object') {
      const detail = (payload as Record<string, unknown>).detail
      if (typeof detail === 'string' && detail) return detail
      const code = (payload as Record<string, unknown>).error
      if (typeof code === 'string' && code) return code
    }
    return errorMessage(e)
  }

  async function cancelChannelArena(channelId: string): Promise<ActionResult> {
    arenaBusyChannelId.value = channelId
    try {
      const res = await api.cancelChannelArena(channelId)
      if (res?.ok && res.arena) {
        arenaByChannel.value = { ...arenaByChannel.value, [channelId]: res.arena }
        return { ok: true }
      }
      return { ok: false, message: res?.error || '' }
    } catch (e) {
      return { ok: false, message: arenaActionError(e) }
    } finally {
      if (arenaBusyChannelId.value === channelId) arenaBusyChannelId.value = null
    }
  }

  async function extendChannelArena(channelId: string, deltaRounds = 1): Promise<ActionResult> {
    arenaBusyChannelId.value = channelId
    try {
      const res = await api.extendChannelArena(channelId, deltaRounds)
      if (res?.ok && res.arena) {
        arenaByChannel.value = { ...arenaByChannel.value, [channelId]: res.arena }
        return { ok: true }
      }
      return { ok: false, message: res?.error || '' }
    } catch (e) {
      return { ok: false, message: arenaActionError(e) }
    } finally {
      if (arenaBusyChannelId.value === channelId) arenaBusyChannelId.value = null
    }
  }

  async function fetchChannelMessages(
    channelId: string,
    opts?: { before?: string; appendOlder?: boolean }
  ): Promise<void> {
    loadingMessages.value = true
    channelError.value = null
    try {
      const res = await api.listChannelMessages(channelId, {
        limit: CHANNEL_MESSAGE_PAGE_SIZE,
        before: opts?.before
      })
      const incoming = res.messages ?? []
      if (opts?.appendOlder) {
        const existing = messagesByChannel.value[channelId] ?? []
        messagesByChannel.value = {
          ...messagesByChannel.value,
          [channelId]: dedupeMessagesSorted([...incoming, ...existing])
        }
      } else {
        messagesByChannel.value = { ...messagesByChannel.value, [channelId]: incoming }
      }
      // A short page means the channel history is fully loaded.
      hasMoreOlderByChannel.value = {
        ...hasMoreOlderByChannel.value,
        [channelId]: incoming.length >= CHANNEL_MESSAGE_PAGE_SIZE
      }
    } catch (e) {
      channelError.value = errorMessage(e)
    } finally {
      loadingMessages.value = false
    }
  }

  async function postChannelMessage(channelId: string, body: ChannelMessagePayload): Promise<ActionResult> {
    postingMessage.value = true
    channelError.value = null
    try {
      const res = await api.postChannelMessage(channelId, body)
      appendChannelMessage(channelId, res.message)
      bumpChannelUpdated(channelId, res.message.created_at)
      return { ok: true }
    } catch (e) {
      return { ok: false, message: errorMessage(e) }
    } finally {
      postingMessage.value = false
    }
  }

  async function finalizeChannel(
    channelId: string
  ): Promise<ActionResult & { memoryId?: string; already?: boolean }> {
    finalizingChannelId.value = channelId
    channelError.value = null
    try {
      const res = await api.finalizeChannel(channelId)
      if (!res.ok) {
        const message = res.error || ''
        if (message) channelError.value = message
        return { ok: false, message }
      }
      const idx = channels.value.findIndex((c) => c.channel_id === channelId)
      if (idx >= 0) {
        const existing = channels.value[idx]
        channels.value[idx] = {
          ...existing,
          status: res.status ?? 'closed',
          memory_id: res.memory_id ?? existing.memory_id
        }
      }
      return { ok: true, memoryId: res.memory_id, already: res.already }
    } catch (e) {
      const message = errorMessage(e)
      channelError.value = message
      return { ok: false, message }
    } finally {
      finalizingChannelId.value = null
    }
  }

  // --- Realtime push reconciliation -----------------------------------------

  // Mirror of the supervisor WorkOrder FSM's terminal statuses: once terminal,
  // no transition is accepted and pending verification clears.
  const TERMINAL_ORDER_STATUSES = new Set(['DONE', 'FAILED', 'CANCELLED', 'BLOCKED', 'NEEDS_HUMAN', 'FENCED'])
  const COMPLETION_EVENT_KINDS = new Set(['exited', 'completed', 'done'])

  function applyRealtimeEvent(event: SwarmRealtimeEvent): void {
    switch (event.type) {
      case 'bot_status': {
        if (event.bot) {
          upsertBotRow(event.bot) // also refreshes selectedBot via computed
        } else if (event.slug && event.status !== undefined) {
          const idx = bots.value.findIndex((b) => b.slug === event.slug)
          if (idx >= 0) bots.value[idx] = { ...bots.value[idx], status: event.status }
        }
        break
      }
      case 'host_harness_update': {
        if (!event.host_id) break
        const prev = harnessesByHost.value[event.host_id] ?? []
        const next = (event.harnesses ?? []).map((h) => {
          const old = prev.find((p) => p.harness_id === h.harness_id)
          // Pushes may omit limits; keep the last snapshot instead of dropping it.
          return h.limits === undefined && old?.limits ? { ...h, limits: old.limits } : h
        })
        harnessesByHost.value = { ...harnessesByHost.value, [event.host_id]: next }
        break
      }
      case 'work_order_update': {
        if (!event.order_id) break
        const nextStatus = event.order?.status ?? event.status
        const clearPending =
          typeof nextStatus === 'string' && TERMINAL_ORDER_STATUSES.has(nextStatus)
            ? { verification_pending: false }
            : {}
        if (event.order) {
          const idx = orders.value.findIndex((o) => o.order_id === event.order_id)
          const merged: WorkOrderInfo = {
            ...(idx >= 0 ? orders.value[idx] : ({} as WorkOrderInfo)),
            ...event.order,
            ...(event.host_id !== undefined ? { host_id: event.host_id } : {}),
            ...(event.workspace_id !== undefined ? { workspace_id: event.workspace_id } : {}),
            ...(event.harness_id !== undefined ? { harness_id: event.harness_id } : {}),
            ...(event.pid !== undefined ? { pid: event.pid } : {}),
            ...clearPending
          }
          if (idx >= 0) orders.value[idx] = merged
          else orders.value.push(merged)
        } else {
          applyOrderPatch(event.order_id, {
            ...(event.status !== undefined ? { status: event.status } : {}),
            ...(event.epoch !== undefined ? { epoch: event.epoch } : {}),
            ...(event.host_id !== undefined ? { host_id: event.host_id } : {}),
            ...(event.workspace_id !== undefined ? { workspace_id: event.workspace_id } : {}),
            ...(event.harness_id !== undefined ? { harness_id: event.harness_id } : {}),
            ...(event.pid !== undefined ? { pid: event.pid } : {}),
            ...clearPending
          })
        }
        break
      }
      case 'work_order_event': {
        if (!event.order_id) break
        // Buffer first: events for orders outside the loaded list must still reach the inspector.
        appendOrderEvent({
          order_id: event.order_id,
          seq: typeof event.seq === 'number' ? event.seq : null,
          kind: event.kind ?? '',
          ts: event.ts ?? null,
          host_id: event.host_id,
          workspace_id: event.workspace_id,
          data: event.data,
          verification_pending: event.verification_pending
        })
        const idx = orders.value.findIndex((o) => o.order_id === event.order_id)
        if (idx < 0) break
        const current = orders.value[idx]
        // Invariant: edge events never transition an order to DONE; only verified updates do.
        const isTerminal = TERMINAL_ORDER_STATUSES.has(current.status)
        const kindNorm = typeof event.kind === 'string' ? event.kind.trim().toLowerCase() : ''
        const markPending =
          !isTerminal && (event.verification_pending === true || COMPLETION_EVENT_KINDS.has(kindNorm))
        orders.value[idx] = {
          ...current,
          status: current.status,
          ...(typeof event.host_id === 'string' && event.host_id && !current.host_id
            ? { host_id: event.host_id }
            : {}),
          ...(typeof event.workspace_id === 'string' && event.workspace_id
            ? { workspace_id: event.workspace_id }
            : {}),
          ...(typeof event.kind === 'string' && event.kind ? { last_event_kind: event.kind } : {}),
          ...(typeof event.ts === 'string' && event.ts ? { last_event_ts: event.ts } : {}),
          ...(typeof event.seq === 'number' ? { last_event_seq: event.seq } : {}),
          ...(markPending ? { verification_pending: true } : {})
        }
        break
      }
      case 'channel_message': {
        if (event.channel_id && event.message) {
          appendChannelMessage(event.channel_id, event.message)
          bumpChannelUpdated(event.channel_id, event.message.created_at)
        }
        break
      }
      case 'channel_update': {
        const cid = event.channel_id ?? event.channel?.channel_id
        if (!cid) break
        const idx = channels.value.findIndex((c) => c.channel_id === cid)
        if (idx >= 0) {
          const existing = channels.value[idx]
          const ch = event.channel
          channels.value[idx] = {
            ...existing,
            ...(ch?.name !== undefined ? { name: ch.name } : {}),
            ...(ch?.topic !== undefined ? { topic: ch.topic } : {}),
            ...(ch?.updated_at !== undefined ? { updated_at: ch.updated_at } : {}),
            ...(ch?.status !== undefined ? { status: ch.status } : {}),
            ...(ch?.memory_id !== undefined ? { memory_id: ch.memory_id } : {}),
            ...(ch?.summary !== undefined ? { summary: ch.summary } : {}),
            ...(ch?.conclusion !== undefined ? { conclusion: ch.conclusion } : {}),
            ...(ch?.closed_at !== undefined ? { closed_at: ch.closed_at } : {}),
            ...(event.status !== undefined ? { status: event.status } : {}),
            ...(event.memory_id !== undefined ? { memory_id: event.memory_id } : {}),
            ...(event.summary !== undefined ? { summary: event.summary } : {}),
            ...(event.conclusion !== undefined ? { conclusion: event.conclusion } : {}),
            ...(event.closed_at !== undefined ? { closed_at: event.closed_at } : {})
          }
        }
        break
      }
      case 'arena_update': {
        const cid = event.channel_id ?? event.arena?.channel_id
        if (cid && event.arena) {
          arenaByChannel.value = { ...arenaByChannel.value, [cid]: event.arena }
          // Failure transitions carry no turn ledger in the push payload —
          // refetch so the failure detail (v14 error surfacing) populates.
          if (event.arena.status === 'failed') {
            void fetchChannelArena(cid)
          }
        }
        break
      }
      case 'host_workspaces_update':
      case 'host_workspace_update': {
        if (!event.host_id) break
        const prev = workspacesByHost.value[event.host_id] ?? []
        workspacesByHost.value = {
          ...workspacesByHost.value,
          [event.host_id]: sanitizeWorkspaceRows(
            event.host_id,
            event.workspaces ?? [],
            prev,
            event.last_seen
          )
        }
        break
      }
    }
  }

  const handleSwarmEvent = applyRealtimeEvent

  function reconcileAfterReconnect(): void {
    // The socket may have missed pushes while down; refresh only loaded collections.
    if (bots.value.length) void fetchBots()
    for (const hostId of Object.keys(workspacesByHost.value)) {
      void fetchHostWorkspaces(hostId)
    }
    for (const hostId of Object.keys(harnessesByHost.value)) {
      void fetchHostHarnesses(hostId)
    }
    if (orders.value.length) void fetchOrders(lastOrdersParams)
    // Frames missed while the socket was down leave gaps in the inspector's
    // ring buffer; the detail endpoint is the only way to backfill them.
    if (selectedOrderId.value) void fetchOrderDetail(selectedOrderId.value)
    if (channels.value.length) void fetchChannels()
    if (selectedChannelId.value) {
      void fetchChannelMessages(selectedChannelId.value)
      void fetchChannelArena(selectedChannelId.value)
    }
  }

  function initRealtime(): () => void {
    if (realtimeCleanup) return realtimeCleanup

    let wasConnected = false
    const offEvents = wsManager.onSwarmEvent(applyRealtimeEvent)
    const offFallback = wsManager.onChunk((chunk) => {
      const rawType = (chunk as { type?: string } | null)?.type
      if (
        rawType === 'host_workspaces_update' ||
        rawType === 'work_order_event' ||
        rawType === 'channel_update'
      ) {
        applyRealtimeEvent(chunk as unknown as SwarmRealtimeEvent)
      }
    })
    const offStatus = wsManager.onStatusChange((status) => {
      realtimeStatus.value = status
      if (status === 'CONNECTED') {
        if (wasConnected) reconcileAfterReconnect()
        wasConnected = true
      }
    })
    realtimeStatus.value = wsManager.getStatus()
    if (wsManager.getStatus() === 'DISCONNECTED') wsManager.connect()

    realtimeCleanup = () => {
      offEvents()
      offFallback()
      offStatus()
      realtimeCleanup = null
    }
    return realtimeCleanup
  }

  return {
    // teammates
    bots,
    activeLeasesCount,
    selectedBot,
    selectedBotSlug,
    selectedBrief,
    selectedLeases,
    briefMissing,
    loadingBots,
    loadingBrief,
    savingBrief,
    refreshingBrief,
    togglingBotSlug,
    briefError,
    botError,
    // hosts
    devices,
    workspacesByHost,
    harnessesByHost,
    leasesByHost,
    loadingHosts,
    loadingLeases,
    workspaceFreezes,
    loadingWorkspaceFreezes,
    unfreezingId,
    loadingWorkspacesHost,
    workspaceErrors,
    loadingHarnessHost,
    harnessErrors,
    // orders
    orders,
    loadingOrders,
    mutatingOrderId,
    triagingOrderId,
    reconcilingOrders,
    selectedOrderId,
    loadingOrderDetail,
    orderEventsById,
    orderEventMetaById,
    selectOrder,
    fetchOrderDetail,
    getOrderEvents,
    getOrderEventMeta,
    appendOrderEvent,
    mergeOrderEvents,
    // channels & realtime
    channels,
    sortedChannels,
    selectedChannelId,
    selectedChannel,
    selectedChannelMessages,
    messagesByChannel,
    hasMoreOlderByChannel,
    loadingChannels,
    loadingMessages,
    postingMessage,
    finalizingChannelId,
    arenaByChannel,
    arenaBusyChannelId,
    arenaFailureByChannel,
    selectedChannelArenaFailure,
    selectedChannelArena,
    channelError,
    realtimeStatus,
    fetchChannels,
    createChannel,
    selectChannel,
    fetchChannelMessages,
    fetchChannelArena,
    cancelChannelArena,
    extendChannelArena,
    postChannelMessage,
    finalizeChannel,
    applyRealtimeEvent,
    handleSwarmEvent,
    initRealtime,
    // shared
    error,
    fetchBots,
    selectBot,
    saveBrief,
    refreshBrief,
    toggleBotPause,
    registerBot,
    // backlog
    backlogItems,
    loadingBacklog,
    backlogError,
    mutatingBacklogId,
    fetchBacklog,
    createBacklogItem,
    updateBacklogItem,
    deleteBacklogItem,
    promoteBacklogToOrder,
    // edge access tokens
    edgeTokens,
    loadingTokens,
    tokenError,
    tokenBusy,
    fetchEdgeTokens,
    issueEdgeToken,
    upgradeEdgeToken,
    revokeEdgeToken,
    fetchWorkspaceFreezes,
    unfreezeWorkspace,
    fetchHosts,
    fetchHostWorkspaces,
    fetchHostHarnesses,
    fetchLeases,
    fetchOrders,
    dispatchOrder,
    pauseOrder,
    resumeOrder,
    cancelOrder,
    fenceOrder,
    triageWorkOrder,
    reconcileWorkOrders
  }
})
