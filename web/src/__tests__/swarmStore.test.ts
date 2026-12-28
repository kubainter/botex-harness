import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { api, ApiError } from '../api/client'
import { wsManager } from '../api/ws'
import { useSwarmStore } from '../stores/swarm'
import type { ChannelMessageInfo, SwarmChannelInfo, WorkOrderEvent, WorkOrderInfo, WorkspaceFreeze } from '../api/types'
import type { FakeWsManager } from './support/fakeWs'

// The fake is loaded inside the factory: vi.mock is hoisted above every import.
vi.mock('../api/ws', async () => {
  const { createFakeWsManager } = await import('./support/fakeWs')
  return { wsManager: createFakeWsManager() }
})

const ws = wsManager as unknown as FakeWsManager

function order(overrides: Partial<WorkOrderInfo> = {}): WorkOrderInfo {
  return {
    order_id: 'wo_1',
    bot_slug: 'worker',
    status: 'RUNNING',
    epoch: 1,
    host_id: 'host-a',
    created_at: '2026-12-10T08:00:00Z',
    updated_at: '2026-12-10T08:00:00Z',
    ...overrides
  }
}

function ev(seq: number, kind = 'started', overrides: Partial<WorkOrderEvent> = {}): WorkOrderEvent {
  return { order_id: 'wo_1', seq, kind, ts: `2026-12-10T08:00:${String(seq % 60).padStart(2, '0')}Z`, ...overrides }
}

function msg(message_id: string, created_at: string): ChannelMessageInfo {
  return {
    message_id,
    channel_id: 'c1',
    sender_slug: 'worker',
    sender_origin: 'botex',
    content: `message ${message_id}`,
    untrusted: true,
    metadata: {},
    created_at
  }
}

function chan(channel_id: string, created_at: string, updated_at?: string): SwarmChannelInfo {
  return {
    channel_id,
    name: channel_id,
    topic: 'test',
    participants: ['worker'],
    acl_mode: 'participants',
    created_by: 'test',
    created_at,
    updated_at: updated_at ?? created_at
  }
}

beforeEach(() => {
  setActivePinia(createPinia())
  // No test may reach the network: every API call is answered by an explicit spy.
  vi.stubGlobal('fetch', vi.fn(() => Promise.reject(new Error('Unexpected network call in unit test'))))
})

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('useSwarmStore · work order updates', () => {
  it('patches a known order from a status-only frame', () => {
    const store = useSwarmStore()
    store.orders = [order()]
    store.applyRealtimeEvent({ type: 'work_order_update', order_id: 'wo_1', status: 'PAUSED', epoch: 2, pid: 4242 })
    expect(store.orders[0]).toMatchObject({
      order_id: 'wo_1',
      bot_slug: 'worker',
      host_id: 'host-a',
      status: 'PAUSED',
      epoch: 2,
      pid: 4242
    })
  })

  it('adds an unknown order and fills host fields from the envelope', () => {
    const store = useSwarmStore()
    store.applyRealtimeEvent({
      type: 'work_order_update',
      order_id: 'wo_new',
      host_id: 'host-b',
      workspace_id: 'ws-2',
      order: order({ order_id: 'wo_new', host_id: undefined })
    })
    expect(store.orders).toHaveLength(1)
    expect(store.orders[0]).toMatchObject({ order_id: 'wo_new', host_id: 'host-b', workspace_id: 'ws-2' })
  })

  it('keeps host fields that a later envelope omits', () => {
    const store = useSwarmStore()
    store.orders = [order()]
    store.applyRealtimeEvent({ type: 'work_order_update', order_id: 'wo_1', status: 'RUNNING' })
    expect(store.orders[0].host_id).toBe('host-a')
  })

  it('clears verification_pending once the order reaches a terminal status', () => {
    const store = useSwarmStore()
    store.orders = [order({ verification_pending: true })]
    store.applyRealtimeEvent({ type: 'work_order_update', order_id: 'wo_1', status: 'DONE' })
    expect(store.orders[0].verification_pending).toBe(false)
  })

  it('keeps verification_pending for non-terminal updates', () => {
    const store = useSwarmStore()
    store.orders = [order({ verification_pending: true })]
    store.applyRealtimeEvent({ type: 'work_order_update', order_id: 'wo_1', status: 'RUNNING' })
    expect(store.orders[0].verification_pending).toBe(true)
  })

  it('ignores frames without an order id', () => {
    const store = useSwarmStore()
    store.orders = [order()]
    store.applyRealtimeEvent({ type: 'work_order_update', status: 'DONE' })
    expect(store.orders[0].status).toBe('RUNNING')
  })
})

describe('useSwarmStore · work order events', () => {
  it('buffers events for orders that are not in the list', () => {
    const store = useSwarmStore()
    store.applyRealtimeEvent({ type: 'work_order_event', order_id: 'wo_hidden', seq: 1, kind: 'started' })
    expect(store.getOrderEvents('wo_hidden')).toHaveLength(1)
    expect(store.orders).toHaveLength(0)
  })

  it('updates the last-event fields without changing the status', () => {
    const store = useSwarmStore()
    store.orders = [order()]
    store.applyRealtimeEvent({
      type: 'work_order_event',
      order_id: 'wo_1',
      seq: 3,
      kind: 'started',
      ts: '2026-12-10T08:01:00Z'
    })
    expect(store.orders[0]).toMatchObject({
      status: 'RUNNING',
      last_event_kind: 'started',
      last_event_ts: '2026-12-10T08:01:00Z',
      last_event_seq: 3
    })
  })

  it('marks a completion event as pending verification on a running order', () => {
    const store = useSwarmStore()
    store.orders = [order()]
    store.applyRealtimeEvent({ type: 'work_order_event', order_id: 'wo_1', seq: 4, kind: 'exited' })
    expect(store.orders[0]).toMatchObject({ status: 'RUNNING', verification_pending: true })
  })

  it('leaves a terminal order alone when a completion event arrives', () => {
    const store = useSwarmStore()
    store.orders = [order({ status: 'DONE' })]
    store.applyRealtimeEvent({
      type: 'work_order_event',
      order_id: 'wo_1',
      seq: 5,
      kind: 'exited',
      verification_pending: true
    })
    expect(store.orders[0].verification_pending).toBeUndefined()
  })

  it('keeps the newest 200 events and counts what fell off', () => {
    const store = useSwarmStore()
    for (let seq = 1; seq <= 205; seq++) store.appendOrderEvent(ev(seq))
    const events = store.getOrderEvents('wo_1')
    expect(events).toHaveLength(200)
    expect(events[0].seq).toBe(6)
    expect(events[199].seq).toBe(205)
    expect(store.getOrderEventMeta('wo_1')).toEqual({ minSeq: 6, maxSeq: 205, dropped: 5 })
  })

  it('lets live frames win when a backfill arrives late', async () => {
    const store = useSwarmStore()
    store.applyRealtimeEvent({
      type: 'work_order_event',
      order_id: 'wo_1',
      seq: 2,
      kind: 'started',
      verification_pending: true
    })
    vi.spyOn(api, 'getWorkOrder').mockResolvedValue({
      ok: true,
      order: order(),
      events: [ev(1), ev(2, 'started', { verification_pending: undefined }), ev(3)]
    })
    await store.fetchOrderDetail('wo_1')
    const events = store.getOrderEvents('wo_1')
    expect(events.map((e) => e.seq)).toEqual([1, 2, 3])
    expect(events[1].verification_pending).toBe(true)
  })

  it('replaces the stored copy when a live replay lands on a known seq', () => {
    const store = useSwarmStore()
    store.mergeOrderEvents('wo_1', [ev(1), ev(2, 'exited')])
    store.applyRealtimeEvent({
      type: 'work_order_event',
      order_id: 'wo_1',
      seq: 2,
      kind: 'exited',
      verification_pending: true
    })
    const events = store.getOrderEvents('wo_1')
    expect(events.map((e) => e.seq)).toEqual([1, 2])
    expect(events[1].verification_pending).toBe(true)
  })

  it('treats a malformed seq as unsequenced', () => {
    const store = useSwarmStore()
    store.appendOrderEvent(ev(1))
    store.appendOrderEvent(ev(0, 'reconciled', { seq: Number.NaN }))
    const events = store.getOrderEvents('wo_1')
    expect(events.map((e) => e.seq)).toEqual([1, null])
    expect(store.getOrderEventMeta('wo_1').maxSeq).toBe(1)
  })

  it('ignores events without an order id', () => {
    const store = useSwarmStore()
    store.applyRealtimeEvent({ type: 'work_order_event', seq: 1, kind: 'started' })
    expect(store.orderEventsById.size).toBe(0)
  })

  it('bounds how many order buffers a session keeps', () => {
    const store = useSwarmStore()
    for (let i = 1; i <= 105; i++) store.appendOrderEvent(ev(i, 'started', { order_id: `wo_${i}` }))
    expect(store.orderEventsById.size).toBe(100)
    expect(store.getOrderEvents('wo_1')).toEqual([])
    expect(store.getOrderEvents('wo_105')).toHaveLength(1)
  })
})

describe('useSwarmStore · loading', () => {
  it('keeps a selected order visible when it falls off the listed page', async () => {
    const store = useSwarmStore()
    store.orders = [order({ order_id: 'wo_sel' }), order({ order_id: 'wo_a' })]
    store.selectOrder('wo_sel')
    vi.spyOn(api, 'listWorkOrders').mockResolvedValue({ ok: true, orders: [order({ order_id: 'wo_b' })], count: 1 })
    await store.fetchOrders()
    expect(store.orders.map((o) => o.order_id)).toEqual(['wo_sel', 'wo_b'])
    expect(store.loadingOrders).toBe(false)
  })

  it('replaces the list when the selection is part of it or nothing is selected', async () => {
    const store = useSwarmStore()
    store.orders = [order({ order_id: 'wo_stale' })]
    vi.spyOn(api, 'listWorkOrders').mockResolvedValue({
      ok: true,
      orders: [order({ order_id: 'wo_a' }), order({ order_id: 'wo_b' })],
      count: 2
    })
    await store.fetchOrders()
    expect(store.orders.map((o) => o.order_id)).toEqual(['wo_a', 'wo_b'])
  })

  it('merges a fetched detail into the list and returns it', async () => {
    const store = useSwarmStore()
    vi.spyOn(api, 'getWorkOrder').mockResolvedValue({
      ok: true,
      order: order({ status: 'BLOCKED' }),
      events: [ev(1)]
    })
    const detail = await store.fetchOrderDetail('wo_1')
    expect(detail?.status).toBe('BLOCKED')
    expect(store.orders.map((o) => o.order_id)).toEqual(['wo_1'])
    expect(store.getOrderEvents('wo_1')).toHaveLength(1)
    expect(store.loadingOrderDetail).toBe(false)
  })

  it('reports a failed detail load without touching the list', async () => {
    const store = useSwarmStore()
    vi.spyOn(api, 'getWorkOrder').mockRejectedValue(new ApiError(404, 'Order not found'))
    expect(await store.fetchOrderDetail('wo_missing')).toBeNull()
    expect(store.orders).toHaveLength(0)
    expect(store.error).toBe('Order not found')
    expect(store.loadingOrderDetail).toBe(false)
  })
})

describe('useSwarmStore · channel messages', () => {
  it('dedupes realtime messages and keeps them in creation order', () => {
    const store = useSwarmStore()
    store.messagesByChannel = { c1: [msg('m2', '2026-12-10T08:00:02Z')] }
    store.applyRealtimeEvent({
      type: 'channel_message',
      channel_id: 'c1',
      message: msg('m3', '2026-12-10T08:00:03Z')
    })
    store.applyRealtimeEvent({
      type: 'channel_message',
      channel_id: 'c1',
      message: msg('m1', '2026-12-10T08:00:01Z')
    })
    store.applyRealtimeEvent({
      type: 'channel_message',
      channel_id: 'c1',
      message: msg('m3', '2026-12-10T08:00:03Z')
    })
    expect(store.messagesByChannel.c1.map((m) => m.message_id)).toEqual(['m1', 'm2', 'm3'])
  })

  it('ignores messages for channels that were never opened', () => {
    const store = useSwarmStore()
    store.applyRealtimeEvent({
      type: 'channel_message',
      channel_id: 'c9',
      message: msg('m1', '2026-12-10T08:00:01Z')
    })
    expect(store.messagesByChannel.c9).toBeUndefined()
  })
})

describe('useSwarmStore · channel list ordering', () => {
  it('sorts channels by latest activity first, falling back to creation time', () => {
    const store = useSwarmStore()
    store.channels = [
      chan('c-old', '2026-12-01T08:00:00Z'),
      chan('c-new', '2026-12-10T08:00:00Z'),
      chan('c-mid-active', '2026-12-05T08:00:00Z', '2026-12-12T08:00:00Z')
    ]
    expect(store.sortedChannels.map((c) => c.channel_id)).toEqual(['c-mid-active', 'c-new', 'c-old'])
  })

  it('reorders when a realtime message bumps channel activity', () => {
    const store = useSwarmStore()
    store.channels = [chan('c1', '2026-12-10T08:00:00Z'), chan('c2', '2026-12-11T08:00:00Z')]
    expect(store.sortedChannels[0].channel_id).toBe('c2')
    store.messagesByChannel = { c1: [] }
    store.applyRealtimeEvent({
      type: 'channel_message',
      channel_id: 'c1',
      message: msg('m1', '2026-12-12T08:00:00Z')
    })
    expect(store.sortedChannels[0].channel_id).toBe('c1')
  })
})

describe('useSwarmStore · host workspaces', () => {
  it('keeps only the known fields and drops rows without an id', () => {
    const store = useSwarmStore()
    store.applyRealtimeEvent({
      type: 'host_workspace_update',
      host_id: 'host-a',
      last_seen: '2026-12-10T08:00:00Z',
      workspaces: [
        {
          workspace_id: ' ws-1 ',
          label: 'Harness',
          state: 'ENROLLED',
          connected: true,
          path: 'ws/harness/main',
          token: 'should-not-survive'
        },
        { label: 'no id' },
        { workspace_id: 'ws-1', label: 'duplicate' }
      ]
    })
    expect(store.workspacesByHost['host-a']).toEqual([
      { workspace_id: 'ws-1', label: 'Harness', state: 'enrolled', connected: true, last_seen: '2026-12-10T08:00:00Z' }
    ])
  })

  it('falls back to the previous row when a push is partial or unknown', () => {
    const store = useSwarmStore()
    store.applyRealtimeEvent({
      type: 'host_workspace_update',
      host_id: 'host-a',
      workspaces: [{ workspace_id: 'ws-1', label: 'A', state: 'disabled', connected: false, last_seen: 't1' }]
    })
    store.applyRealtimeEvent({
      type: 'host_workspaces_update',
      host_id: 'host-a',
      workspaces: [{ workspace_id: 'ws-1', state: 'mystery' }]
    })
    expect(store.workspacesByHost['host-a']).toEqual([
      { workspace_id: 'ws-1', label: 'A', state: 'disabled', connected: false, last_seen: 't1' }
    ])
  })
})

describe('useSwarmStore · workspace freezes', () => {
  function freeze(freeze_id: string): WorkspaceFreeze {
    return {
      freeze_id,
      workspace_key: `edge:host-a/${freeze_id}`,
      workspace_ref: `edge://host-a/${freeze_id}`,
      task_id: 'task_1',
      reason: 'dirty_workspace',
      unconfirmed_files: [],
      exec_dirty: true,
      escalated_hitl_only: false,
      probe_failures: 0,
      created_at: '2026-12-12T08:00:00Z'
    }
  }

  it('loads the active freezes', async () => {
    const store = useSwarmStore()
    vi.spyOn(api, 'listWorkspaceFreezes').mockResolvedValue({ freezes: [freeze('frz_1')], count: 1 })
    await store.fetchWorkspaceFreezes()
    expect(store.workspaceFreezes.map((f) => f.freeze_id)).toEqual(['frz_1'])
    expect(store.loadingWorkspaceFreezes).toBe(false)
  })

  it('drops only the cleared freeze and tracks the in-flight id', async () => {
    const store = useSwarmStore()
    store.workspaceFreezes = [freeze('frz_1'), freeze('frz_2')]
    let release: () => void = () => undefined
    vi.spyOn(api, 'unfreezeWorkspace').mockImplementation(
      () =>
        new Promise((resolve) => {
          release = () => resolve({ ok: true, cleared_by: 'operator_pwa' })
        })
    )
    const pending = store.unfreezeWorkspace('frz_1')
    expect(store.unfreezingId).toBe('frz_1')
    release()
    expect(await pending).toEqual({ ok: true })
    expect(store.workspaceFreezes.map((f) => f.freeze_id)).toEqual(['frz_2'])
    expect(store.unfreezingId).toBeNull()
  })

  it('keeps the freeze and reports the error when clearance is refused', async () => {
    const store = useSwarmStore()
    store.workspaceFreezes = [freeze('frz_1')]
    vi.spyOn(api, 'unfreezeWorkspace').mockRejectedValue(new ApiError(403, 'operator browser session required'))
    expect(await store.unfreezeWorkspace('frz_1')).toEqual({ ok: false, message: 'operator browser session required' })
    expect(store.workspaceFreezes).toHaveLength(1)
    expect(store.error).toBe('operator browser session required')
    expect(store.unfreezingId).toBeNull()
  })
})

describe('useSwarmStore · realtime wiring', () => {
  it('subscribes once and unwires everything on cleanup', () => {
    const store = useSwarmStore()
    const cleanup = store.initRealtime()
    expect(cleanup).toBe(store.initRealtime())
    expect(ws.listenerCount()).toBe(3)
    expect(store.realtimeStatus).toBe('CONNECTED')

    ws.emitSwarm({ type: 'work_order_event', order_id: 'wo_1', seq: 1, kind: 'started' })
    expect(store.getOrderEvents('wo_1')).toHaveLength(1)

    cleanup()
    expect(ws.listenerCount()).toBe(0)
    ws.emitSwarm({ type: 'work_order_event', order_id: 'wo_1', seq: 2, kind: 'started' })
    expect(store.getOrderEvents('wo_1')).toHaveLength(1)
  })

  it('also picks up swarm frames that arrive on the chunk stream', () => {
    const store = useSwarmStore()
    store.initRealtime()
    ws.emitChunk({ type: 'work_order_event', order_id: 'wo_1', seq: 1, kind: 'started' })
    ws.emitChunk({ type: 'unrelated', payload: 'ignored' })
    expect(store.getOrderEvents('wo_1')).toHaveLength(1)
  })
})
