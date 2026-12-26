import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { createApp, nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { api } from '../api/client'
import { useSwarmStore } from '../stores/swarm'
import { useTasksStore } from '../stores/tasks'
import { useChatStore } from '../stores/chat'
import { useWalletStore } from '../stores/wallet'
import { useAnalyticsStore } from '../stores/analytics'
import TasksView from '../views/TasksView.vue'
import WalletView from '../views/WalletView.vue'
import type { BlackboxRapSheetResponse, RecipeInfo, WorkOrderInfo } from '../api/types'

vi.mock('../api/ws', async () => {
  const { createFakeWsManager } = await import('./support/fakeWs')
  return { wsManager: createFakeWsManager() }
})

function makeOrder(overrides: Partial<WorkOrderInfo> = {}): WorkOrderInfo {
  return {
    order_id: 'wo-stale-1',
    bot_slug: '',
    status: 'QUEUED',
    epoch: 0,
    created_at: '2026-12-25T10:00:00Z',
    updated_at: '2026-12-25T10:00:00Z',
    ...overrides
  }
}

beforeEach(() => {
  setActivePinia(createPinia())
  vi.stubGlobal(
    'fetch',
    vi.fn(() => Promise.reject(new Error('Unexpected network call in unit test')))
  )
})

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('api & swarm store · Operator Cockpit Actions (Plan 037)', () => {
  it('getBlackboxRapSheet encodes actor_agent, workspace_dir, limit, window_days and returns typed response', async () => {
    const payload: BlackboxRapSheetResponse = {
      ok: true,
      actor_agent: 'worker-coder',
      workspace_id: 'ws_harness',
      window_days: 90,
      total_incidents: 1,
      counts_by_code: { SEC_01: 1 },
      counts_by_severity: { high: 1 },
      incidents: [
        {
          incident_id: 'inc_1',
          timestamp: '2026-12-25T10:00:00+00:00',
          actor_agent: 'worker-coder',
          reported_by: 'operator',
          source: 'operator',
          workspace_id: 'ws_harness',
          skill_recipe: 'reviewer',
          violation_code: 'SEC_01',
          severity: 'high',
          evidence_snippet: 'Blocked secret access',
          enforcement_action: 'warn'
        }
      ]
    }
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => {
      return new Response(JSON.stringify(payload), {
        status: 200,
        headers: { 'Content-Type': 'application/json' }
      })
    })
    vi.stubGlobal('fetch', fetchMock)

    const res = await api.getBlackboxRapSheet({
      actor_agent: 'worker-coder',
      workspace_dir: 'edge://host/ws_harness',
      limit: 25,
      window_days: 90
    })

    expect(fetchMock).toHaveBeenCalledTimes(1)
    const [url] = fetchMock.mock.calls[0]
    expect(String(url)).toContain(
      '/api/blackbox/rap-sheet?actor_agent=worker-coder&workspace_dir=edge%3A%2F%2Fhost%2Fws_harness&limit=25&window_days=90'
    )
    expect(res.ok).toBe(true)
    expect(res.total_incidents).toBe(1)
    expect(res.incidents[0].violation_code).toBe('SEC_01')
  })

  it('reconcileWorkOrders sends exact dry_run payloads and only cancels local orders when dry_run is false', async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      const reqBody = JSON.parse(String(init?.body || '{}'))
      const dryRun = Boolean(reqBody.dry_run)
      return new Response(
        JSON.stringify({
          ok: true,
          scanned: 2,
          candidates: ['wo-stale-1'],
          cancelled: dryRun ? [] : ['wo-stale-1'],
          errors: [],
          dry_run: dryRun,
          include_all: false
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } }
      )
    })
    vi.stubGlobal('fetch', fetchMock)

    const store = useSwarmStore()
    store.orders = [makeOrder({ order_id: 'wo-stale-1', status: 'QUEUED' }), makeOrder({ order_id: 'wo-active-2', status: 'RUNNING' })]

    const preview = await store.reconcileWorkOrders()
    expect(preview.ok).toBe(true)
    expect(preview.result?.candidates).toEqual(['wo-stale-1'])
    expect(store.orders[0].status).toBe('QUEUED')
    expect(fetchMock.mock.calls[0][1]?.body).toBe(JSON.stringify({ dry_run: true }))

    const applied = await store.reconcileWorkOrders({ dry_run: false })
    expect(applied.ok).toBe(true)
    expect(applied.result?.cancelled).toEqual(['wo-stale-1'])
    expect(store.orders[0].status).toBe('CANCELLED')
    expect(store.orders[1].status).toBe('RUNNING')
    expect(fetchMock.mock.calls[1][1]?.body).toBe(JSON.stringify({ dry_run: false }))
    expect(store.reconcilingOrders).toBe(false)
  })

  it('triageWorkOrder encodes order_id, posts to /triage, and merges returned order', async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => {
      return new Response(
        JSON.stringify({
          ok: true,
          order_id: 'wo/special 1',
          bot_slug: 'ops-sentinel',
          matches: [{ bot_slug: 'ops-sentinel', score: 0.95 }],
          decision: 'assign_hold',
          reason: 'Matched specialist bot',
          resolved_harness: 'botex',
          order: makeOrder({ order_id: 'wo/special 1', bot_slug: 'ops-sentinel', status: 'QUEUED' })
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } }
      )
    })
    vi.stubGlobal('fetch', fetchMock)

    const store = useSwarmStore()
    store.orders = [makeOrder({ order_id: 'wo/special 1', bot_slug: '' })]

    const res = await store.triageWorkOrder('wo/special 1')
    expect(res.ok).toBe(true)
    expect(res.triage?.bot_slug).toBe('ops-sentinel')
    expect(store.orders[0].bot_slug).toBe('ops-sentinel')
    expect(store.triagingOrderId).toBeNull()

    const [url, init] = fetchMock.mock.calls[0]
    expect(String(url)).toContain('/api/swarm/orders/wo%2Fspecial%201/triage')
    expect(init?.method).toBe('POST')
  })

  it('listRecipes parses flat RecipeInfo[] array from GET /api/recipes', async () => {
    const recipes: RecipeInfo[] = [
      { name: 'planner', preferred_tier: 'reasoning', weights: { accuracy: 0.5 } },
      { name: 'reviewer', preferred_tier: 'balanced', weights: { accuracy: 0.6 } }
    ]
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => {
      return new Response(JSON.stringify(recipes), {
        status: 200,
        headers: { 'Content-Type': 'application/json' }
      })
    })
    vi.stubGlobal('fetch', fetchMock)

    const res = await api.listRecipes()
    expect(res).toEqual(recipes)
    expect(String(fetchMock.mock.calls[0][0])).toContain('/api/recipes')
  })
})

function flushPromises(): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, 0))
}

describe('mounted component behavior · TasksView & WalletView (Plans 036/037)', () => {
  it('TasksView supports ArrowRight/ArrowLeft tab navigation and surfaces partial-failure reconcile notices with font-mono candidate IDs', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)

    const tasksStore = useTasksStore()
    const chatStore = useChatStore()
    const swarmStore = useSwarmStore()
    vi.spyOn(tasksStore, 'fetchTasks').mockResolvedValue(undefined)
    vi.spyOn(tasksStore, 'startPolling').mockImplementation(() => {})
    vi.spyOn(tasksStore, 'stopPolling').mockImplementation(() => {})
    vi.spyOn(chatStore, 'fetchCatalogModels').mockResolvedValue(undefined)
    vi.spyOn(swarmStore, 'fetchOrders').mockResolvedValue(undefined)
    vi.spyOn(swarmStore, 'fetchHosts').mockResolvedValue(undefined)
    vi.spyOn(swarmStore, 'fetchBacklog').mockResolvedValue(undefined)
    vi.spyOn(api, 'listConnectedDevices').mockResolvedValue({ ok: true, devices: [] })

    const reconcileSpy = vi.spyOn(api, 'reconcileWorkOrders')
      .mockResolvedValueOnce({
        ok: true,
        scanned: 2,
        candidates: ['wo-stale-a', 'wo-stale-b'],
        cancelled: [],
        errors: [],
        dry_run: true,
        include_all: false
      })
      .mockResolvedValueOnce({
        ok: false,
        scanned: 2,
        candidates: ['wo-stale-a', 'wo-stale-b'],
        cancelled: ['wo-stale-a'],
        errors: [{ order_id: 'wo-stale-b', error: 'conflict' }],
        dry_run: false,
        include_all: false
      })

    const host = document.createElement('div')
    document.body.appendChild(host)
    const app = createApp(TasksView)
    app.use(pinia)
    app.mount(host)
    await nextTick()

    try {
      // 1. WAI-ARIA ArrowRight / ArrowLeft across tasks -> orders -> backlog
      const tablist = host.querySelector('[role="tablist"]') as HTMLElement
      const tabs = Array.from(host.querySelectorAll('[role="tab"]')) as HTMLButtonElement[]
      expect(tabs).toHaveLength(3)
      expect(tabs[0].getAttribute('aria-selected')).toBe('true')

      tablist.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }))
      await nextTick()
      expect(tabs[1].getAttribute('aria-selected')).toBe('true')

      tablist.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }))
      await nextTick()
      expect(tabs[2].getAttribute('aria-selected')).toBe('true')

      tablist.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowLeft', bubbles: true }))
      await nextTick()
      expect(tabs[1].getAttribute('aria-selected')).toBe('true')

      // 2. Reconcile Step A (dry_run: true) opens ConfirmDialog with font-mono candidate IDs
      const reconcileBtn = Array.from(host.querySelectorAll('button')).find((b) =>
        /reconcile stale|wyczyść zaległe/i.test(b.textContent || '')
      ) as HTMLButtonElement
      expect(reconcileBtn).toBeTruthy()
      reconcileBtn.click()
      await flushPromises()
      await nextTick()

      const dialog = document.body.querySelector('[role="alertdialog"]') as HTMLElement
      expect(dialog).toBeTruthy()
      const monoList = dialog.querySelector('ul.font-mono') as HTMLElement
      expect(monoList).toBeTruthy()
      expect(monoList.textContent).toContain('wo-stale-a')
      expect(monoList.textContent).toContain('wo-stale-b')

      // 3. Reconcile Step B (dry_run: false) with partial failure (ok: false, errors.length === 1)
      //    MUST still render the done_with_errors status notice instead of returning early silently.
      const confirmBtn = Array.from(dialog.querySelectorAll('button')).find((b) =>
        /cancel stale orders|anuluj zaległe/i.test(b.textContent || '')
      ) as HTMLButtonElement
      expect(confirmBtn).toBeTruthy()
      confirmBtn.click()
      await flushPromises()
      await nextTick()

      expect(reconcileSpy).toHaveBeenCalledTimes(2)
      const statusBanner = host.querySelector('[role="status"]') as HTMLElement
      expect(statusBanner).toBeTruthy()
      expect(statusBanner.textContent).toMatch(/1.*1/)
    } finally {
      app.unmount()
      host.remove()
    }
  })

  it('WalletView lazy-loads BlackBox Rap Sheet on <details> toggle and ignores out-of-order window responses', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)

    const walletStore = useWalletStore()
    const analyticsStore = useAnalyticsStore()
    vi.spyOn(walletStore, 'fetchWallet').mockResolvedValue(undefined)
    vi.spyOn(walletStore, 'fetchRecommended').mockResolvedValue(undefined)
    vi.spyOn(analyticsStore, 'fetchPeriodStats').mockResolvedValue(null)

    let resolve30!: (v: BlackboxRapSheetResponse) => void
    let resolve7!: (v: BlackboxRapSheetResponse) => void
    let resolve90!: (v: BlackboxRapSheetResponse) => void
    const rapSpy = vi.spyOn(api, 'getBlackboxRapSheet').mockImplementation((params) => {
      if (params?.window_days === 30) return new Promise((r) => { resolve30 = r })
      if (params?.window_days === 7) return new Promise((r) => { resolve7 = r })
      return new Promise((r) => { resolve90 = r })
    })

    const host = document.createElement('div')
    document.body.appendChild(host)
    const app = createApp(WalletView)
    app.use(pinia)
    app.mount(host)
    await nextTick()

    try {
      // Collapsed by default: zero calls before toggle
      expect(rapSpy).not.toHaveBeenCalled()

      const detailsList = Array.from(host.querySelectorAll('details'))
      const rapDetails = detailsList[detailsList.length - 1] as HTMLDetailsElement
      expect(rapDetails.open).toBe(false)

      // Expand -> triggers first fetch (30d)
      rapDetails.open = true
      rapDetails.dispatchEvent(new Event('toggle'))
      await nextTick()
      expect(rapSpy).toHaveBeenCalledWith({ limit: 25, window_days: 30 })

      resolve30({
        ok: true,
        actor_agent: '',
        workspace_id: '',
        window_days: 30,
        total_incidents: 2,
        counts_by_code: { SEC_01: 2 },
        counts_by_severity: { high: 2 },
        incidents: []
      })
      await flushPromises()
      await nextTick()

      // Rapidly switch 7d -> 90d; resolve 90d FIRST, then stale 7d AFTER
      const btn7 = Array.from(rapDetails.querySelectorAll('button')).find((b) =>
        b.textContent?.trim() === '7d'
      ) as HTMLButtonElement
      const btn90 = Array.from(rapDetails.querySelectorAll('button')).find((b) =>
        b.textContent?.trim() === '90d'
      ) as HTMLButtonElement
      btn7.click()
      await nextTick()
      btn90.click()
      await nextTick()

      resolve90({
        ok: true,
        actor_agent: '',
        workspace_id: '',
        window_days: 90,
        total_incidents: 9,
        counts_by_code: { LOOP_01: 9 },
        counts_by_severity: { medium: 9 },
        incidents: []
      })
      await flushPromises()
      await nextTick()

      resolve7({
        ok: true,
        actor_agent: '',
        workspace_id: '',
        window_days: 7,
        total_incidents: 1,
        counts_by_code: { SEC_01: 1 },
        counts_by_severity: { high: 1 },
        incidents: []
      })
      await flushPromises()
      await nextTick()

      // Stale 7d response must NOT overwrite the newer 90d total_incidents (9)
      expect(rapDetails.textContent).toContain('LOOP_01')
      expect(rapDetails.textContent).not.toContain('SEC_01')
    } finally {
      app.unmount()
      host.remove()
    }
  })

  it('TasksView keeps mobile detail inspector open after promoting a backlog item and clicking Open WorkOrder', async () => {
    const origMatchMedia = window.matchMedia
    window.matchMedia = vi.fn().mockImplementation((q: string) => ({
      matches: false, // simulate <1024px mobile viewport
      media: q,
      onchange: null,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
      dispatchEvent: vi.fn()
    })) as unknown as typeof window.matchMedia

    const pinia = createPinia()
    setActivePinia(pinia)

    const tasksStore = useTasksStore()
    const chatStore = useChatStore()
    const swarmStore = useSwarmStore()
    vi.spyOn(tasksStore, 'fetchTasks').mockResolvedValue(undefined)
    vi.spyOn(tasksStore, 'startPolling').mockImplementation(() => {})
    vi.spyOn(tasksStore, 'stopPolling').mockImplementation(() => {})
    vi.spyOn(chatStore, 'fetchCatalogModels').mockResolvedValue(undefined)
    vi.spyOn(swarmStore, 'fetchOrders').mockResolvedValue(undefined)
    vi.spyOn(swarmStore, 'fetchHosts').mockResolvedValue(undefined)
    vi.spyOn(swarmStore, 'fetchBacklog').mockResolvedValue(undefined)
    vi.spyOn(swarmStore, 'fetchOrderDetail').mockResolvedValue(null)
    vi.spyOn(api, 'listConnectedDevices').mockResolvedValue({ ok: true, devices: [] })
    vi.spyOn(api, 'createWorkOrder').mockResolvedValue({
      ok: true,
      order_id: 'wo-promoted-mobile',
      status: 'QUEUED',
      epoch: 0
    })
    vi.spyOn(api, 'updateBacklogItem').mockResolvedValue({
      ok: true,
      item_id: 'bl-mob-1',
      transcript_masked: 'Check mobile drill-down',
      status: 'dispatched'
    })

    swarmStore.backlogItems = [
      {
        item_id: 'bl-mob-1',
        host_origin: 'ears@workstation',
        workspace_id: 'ws_alpha',
        transcript_masked: 'Check mobile drill-down',
        status: 'pending'
      }
    ]

    const host = document.createElement('div')
    document.body.appendChild(host)
    const app = createApp(TasksView)
    app.use(pinia)
    app.mount(host)
    await nextTick()

    try {
      // Switch to Backlog tab and open the backlog item on mobile
      const tabs = Array.from(host.querySelectorAll('[role="tab"]')) as HTMLButtonElement[]
      tabs[2].click()
      await nextTick()

      const itemBtn = Array.from(host.querySelectorAll('li button')).find((b) =>
        (b.textContent || '').includes('Check mobile drill-down')
      ) as HTMLButtonElement
      expect(itemBtn).toBeTruthy()
      itemBtn.click()
      await nextTick()

      // Click Promote -> confirm in modal
      const promoteBtn = Array.from(host.querySelectorAll('button')).find((b) =>
        /promote to workorder|promuj do zlecenia/i.test(b.textContent || '')
      ) as HTMLButtonElement
      expect(promoteBtn).toBeTruthy()
      promoteBtn.click()
      await nextTick()

      const confirmPromoteBtn = Array.from(document.body.querySelectorAll('button')).find((b) =>
        /create workorder|utwórz zlecenie/i.test(b.textContent || '')
      ) as HTMLButtonElement
      expect(confirmPromoteBtn).toBeTruthy()
      confirmPromoteBtn.click()
      await flushPromises()
      await nextTick()

      // Click "Open order" banner button -> switches tab to orders AND keeps mobile inspector visible
      const openOrderBtn = Array.from(host.querySelectorAll('button')).find((b) =>
        /open order|otwórz zlecenie/i.test(b.textContent || '')
      ) as HTMLButtonElement
      expect(openOrderBtn).toBeTruthy()
      openOrderBtn.click()
      await flushPromises()
      await nextTick()

      expect(tabs[1].getAttribute('aria-selected')).toBe('true')
      expect(swarmStore.selectedOrderId).toBe('wo-promoted-mobile')
      // Inspector section must NOT be hidden on mobile (must have 'flex', not 'hidden')
      const sections = Array.from(host.querySelectorAll('section'))
      const inspectorSection = sections[sections.length - 1]
      expect(inspectorSection.className).toContain('flex')
      expect(inspectorSection.className).not.toContain('hidden lg:flex')
    } finally {
      app.unmount()
      host.remove()
      window.matchMedia = origMatchMedia
    }
  })
})
