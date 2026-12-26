import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { api } from '../api/client'
import { useSwarmStore } from '../stores/swarm'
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

    const preview = await store.reconcileWorkOrders({ dry_run: true })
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
