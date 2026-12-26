import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { api, ApiError } from '../api/client'
import { useSwarmStore } from '../stores/swarm'
import type { BacklogItem } from '../api/types'

vi.mock('../api/ws', async () => {
  const { createFakeWsManager } = await import('./support/fakeWs')
  return { wsManager: createFakeWsManager() }
})

function makeItem(overrides: Partial<BacklogItem> = {}): BacklogItem {
  return {
    item_id: 'bl-voice-1',
    host_origin: 'ears@workstation',
    workspace_id: 'ws_alpha',
    repo_hint: 'harness',
    transcript_masked: 'Check flaky test before deploy',
    parsed_work_order_json: JSON.stringify({
      goal: 'Investigate flaky test',
      workspace_id: 'ws_alpha',
      mode_request: 'readonly'
    }),
    status: 'pending',
    created_at: '2026-12-26T09:00:00Z',
    expires_at: '2027-01-02T09:00:00Z',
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

describe('useSwarmStore · Personal Backlog', () => {
  it('fetchBacklog populates backlogItems and records backlogError on failure', async () => {
    const store = useSwarmStore()
    vi.spyOn(api, 'listBacklog').mockResolvedValueOnce({
      ok: true,
      items: [makeItem()],
      count: 1
    })

    await store.fetchBacklog('pending')
    expect(store.loadingBacklog).toBe(false)
    expect(store.backlogError).toBeNull()
    expect(store.backlogItems).toHaveLength(1)
    expect(store.backlogItems[0].item_id).toBe('bl-voice-1')

    vi.spyOn(api, 'listBacklog').mockRejectedValueOnce(new ApiError(500, 'backend_down'))
    await store.fetchBacklog()
    expect(store.loadingBacklog).toBe(false)
    expect(store.backlogError).toBe('backend_down')
  })

  it('promoteBacklogToOrder creates a WorkOrder and marks status dispatched (never promoted)', async () => {
    const store = useSwarmStore()
    const item = makeItem()
    store.backlogItems = [item]

    const createSpy = vi.spyOn(api, 'createWorkOrder').mockResolvedValue({
      ok: true,
      order_id: 'wo-promoted-1',
      status: 'QUEUED',
      epoch: 0
    })
    const updateSpy = vi.spyOn(api, 'updateBacklogItem').mockResolvedValue({
      ok: true,
      ...item,
      status: 'dispatched'
    })

    const res = await store.promoteBacklogToOrder(item, {
      payload: { goal: 'Custom goal', workspace_id: 'ws_beta', mode_request: 'edit' }
    })

    expect(res).toEqual({ ok: true, order_id: 'wo-promoted-1' })
    expect(createSpy).toHaveBeenCalledTimes(1)
    expect(updateSpy).toHaveBeenCalledWith('bl-voice-1', { status: 'dispatched' })
    expect(store.backlogItems[0].status).toBe('dispatched')
    expect(store.orders.some((o) => o.order_id === 'wo-promoted-1')).toBe(true)
    expect(store.mutatingBacklogId).toBeNull()
  })

  it('does NOT call updateBacklogItem if createWorkOrder fails', async () => {
    const store = useSwarmStore()
    const item = makeItem()
    store.backlogItems = [item]

    vi.spyOn(api, 'createWorkOrder').mockRejectedValue(new ApiError(400, 'invalid_order'))
    const updateSpy = vi.spyOn(api, 'updateBacklogItem')

    const res = await store.promoteBacklogToOrder(item)

    expect(res.ok).toBe(false)
    expect(updateSpy).not.toHaveBeenCalled()
    expect(store.backlogItems[0].status).toBe('pending')
    expect(store.backlogError).toBe('invalid_order')
    expect(store.mutatingBacklogId).toBeNull()
  })

  it('still records created WorkOrder and returns ok if follow-up status PATCH fails', async () => {
    const store = useSwarmStore()
    const item = makeItem()
    store.backlogItems = [item]

    vi.spyOn(api, 'createWorkOrder').mockResolvedValue({
      ok: true,
      order_id: 'wo-partial-1',
      status: 'QUEUED',
      epoch: 0
    })
    vi.spyOn(api, 'updateBacklogItem').mockRejectedValue(new ApiError(404, 'item_not_found'))

    const res = await store.promoteBacklogToOrder(item)

    expect(res).toEqual({ ok: true, order_id: 'wo-partial-1' })
    expect(store.orders.some((o) => o.order_id === 'wo-partial-1')).toBe(true)
    expect(store.backlogError).toBe('item_not_found')
    expect(store.mutatingBacklogId).toBeNull()
  })

  it('deleteBacklogItem removes item from backlogItems and clears mutatingBacklogId', async () => {
    const store = useSwarmStore()
    store.backlogItems = [makeItem({ item_id: 'bl-1' }), makeItem({ item_id: 'bl-2' })]

    let seenBusy: string | null = null
    vi.spyOn(api, 'deleteBacklogItem').mockImplementation(async (id) => {
      seenBusy = store.mutatingBacklogId
      return { ok: true, item_id: id, deleted: true }
    })

    const res = await store.deleteBacklogItem('bl-1')
    expect(res.ok).toBe(true)
    expect(seenBusy).toBe('bl-1')
    expect(store.mutatingBacklogId).toBeNull()
    expect(store.backlogItems.map((x) => x.item_id)).toEqual(['bl-2'])
  })
})

describe('api · backlog endpoints URL & query encoding', () => {
  it('encodes paths and query params for listBacklog, updateBacklogItem, and deleteBacklogItem', async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => {
      return new Response(
        JSON.stringify({ ok: true, items: [], count: 0, item_id: 'bl/special 1', deleted: true }),
        { status: 200, headers: { 'Content-Type': 'application/json' } }
      )
    })
    vi.stubGlobal('fetch', fetchMock)

    await api.listBacklog({ status: 'pending', workspace_id: 'ws 1', limit: 25 })
    await api.updateBacklogItem('bl/special 1', { status: 'deferred' })
    await api.deleteBacklogItem('bl/special 1')

    expect(fetchMock).toHaveBeenCalledTimes(3)
    const [listUrl] = fetchMock.mock.calls[0]
    expect(String(listUrl)).toContain('/api/backlog?status=pending&workspace_id=ws+1&limit=25')

    const [patchUrl, patchInit] = fetchMock.mock.calls[1]
    expect(String(patchUrl)).toContain('/api/backlog/bl%2Fspecial%201')
    expect(patchInit?.method).toBe('PATCH')
    expect(patchInit?.body).toBe(JSON.stringify({ status: 'deferred' }))

    const [delUrl, delInit] = fetchMock.mock.calls[2]
    expect(String(delUrl)).toContain('/api/backlog/bl%2Fspecial%201')
    expect(delInit?.method).toBe('DELETE')
  })
})
