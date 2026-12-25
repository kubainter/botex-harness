import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { api, ApiError } from '../api/client'
import { useSwarmStore } from '../stores/swarm'
import type { SwarmChannelInfo } from '../api/types'

vi.mock('../api/ws', async () => {
  const { createFakeWsManager } = await import('./support/fakeWs')
  return { wsManager: createFakeWsManager() }
})

function makeChannel(overrides: Partial<SwarmChannelInfo> = {}): SwarmChannelInfo {
  return {
    channel_id: 'arena-deploy',
    name: 'Deploy Arena',
    topic: 'Oracle VPS rollout',
    participants: ['ops-sentinel'],
    acl_mode: 'participants',
    created_by: 'operator',
    created_at: '2026-12-25T10:00:00Z',
    updated_at: '2026-12-25T11:00:00Z',
    status: 'open',
    ...overrides
  }
}

beforeEach(() => {
  setActivePinia(createPinia())
  vi.stubGlobal('fetch', vi.fn(() => Promise.reject(new Error('Unexpected network call in unit test'))))
})

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('useSwarmStore · finalizeChannel', () => {
  it('closes the local channel, attaches memory_id, and clears finalizingChannelId', async () => {
    const store = useSwarmStore()
    store.channels = [makeChannel()]

    let seenBusyDuringCall: string | null = null
    vi.spyOn(api, 'finalizeChannel').mockImplementation(async (id) => {
      seenBusyDuringCall = store.finalizingChannelId
      return {
        ok: true,
        channel_id: id,
        memory_id: 'mem_fin_001',
        status: 'closed',
        already: false
      }
    })

    const res = await store.finalizeChannel('arena-deploy')
    expect(seenBusyDuringCall).toBe('arena-deploy')
    expect(store.finalizingChannelId).toBeNull()
    expect(res).toEqual({ ok: true, memoryId: 'mem_fin_001', already: false })
    expect(store.channels[0].status).toBe('closed')
    expect(store.channels[0].memory_id).toBe('mem_fin_001')
    expect(store.channelError).toBeNull()
  })

  it('handles idempotent already=true responses cleanly', async () => {
    const store = useSwarmStore()
    store.channels = [makeChannel({ status: 'closed', memory_id: 'mem_existing' })]

    vi.spyOn(api, 'finalizeChannel').mockResolvedValue({
      ok: true,
      channel_id: 'arena-deploy',
      memory_id: 'mem_existing',
      status: 'closed',
      already: true
    })

    const res = await store.finalizeChannel('arena-deploy')
    expect(res).toEqual({ ok: true, memoryId: 'mem_existing', already: true })
    expect(store.finalizingChannelId).toBeNull()
    expect(store.channelError).toBeNull()
  })

  it('clears finalizingChannelId and records channelError on 503 failure', async () => {
    const store = useSwarmStore()
    store.channels = [makeChannel()]

    vi.spyOn(api, 'finalizeChannel').mockRejectedValue(new ApiError(503, 'SAVE_FAILED'))

    const res = await store.finalizeChannel('arena-deploy')
    expect(res.ok).toBe(false)
    expect(res.message).toContain('SAVE_FAILED')
    expect(store.finalizingChannelId).toBeNull()
    expect(store.channelError).toContain('SAVE_FAILED')
    expect(store.channels[0].status).toBe('open')
  })

  it('handles non-throwing ok=false finalize responses and updates channel via channel_update WS', async () => {
    const store = useSwarmStore()
    store.channels = [makeChannel()]

    vi.spyOn(api, 'finalizeChannel').mockResolvedValue({
      ok: false,
      channel_id: 'arena-deploy',
      error: 'SYNTHESIS_FAILED'
    })

    const res = await store.finalizeChannel('arena-deploy')
    expect(res).toEqual({ ok: false, message: 'SYNTHESIS_FAILED' })
    expect(store.finalizingChannelId).toBeNull()
    expect(store.channels[0].status).toBe('open')

    store.applyRealtimeEvent({
      type: 'channel_update',
      channel_id: 'arena-deploy',
      status: 'closed',
      memory_id: 'mem_ws_001'
    })
    expect(store.channels[0].status).toBe('closed')
    expect(store.channels[0].memory_id).toBe('mem_ws_001')
  })
})

describe('api · channel lifecycle endpoints', () => {
  it('getRelatedChannels encodes topic query param and returns typed payload', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          ok: true,
          topic: 'a/b & c',
          channels: [makeChannel()],
          vault: [{ memory_id: 'mem_123', title: 'Rollout note', kind: 'decision', snippet: 'Rollout summary' }],
          count: 2
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } }
      )
    )
    vi.stubGlobal('fetch', fetchMock)

    const res = await api.getRelatedChannels('a/b & c')
    expect(fetchMock).toHaveBeenCalledWith(
      expect.stringMatching(/\/api\/swarm\/channels\/related\?topic=a%2Fb%20%26%20c$/),
      expect.any(Object)
    )
    expect(res.count).toBe(2)
    expect(res.channels).toHaveLength(1)
    expect(res.vault[0].memory_id).toBe('mem_123')
  })

  it('finalizeChannel POSTs to /api/swarm/channels/<encoded>/finalize', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          ok: true,
          channel_id: 'room/alpha',
          memory_id: 'mem_999',
          status: 'closed',
          already: false
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } }
      )
    )
    vi.stubGlobal('fetch', fetchMock)

    const res = await api.finalizeChannel('room/alpha')
    expect(fetchMock).toHaveBeenCalledWith(
      expect.stringMatching(/\/api\/swarm\/channels\/room%2Falpha\/finalize$/),
      expect.objectContaining({ method: 'POST' })
    )
    expect(res.ok).toBe(true)
    expect(res.memory_id).toBe('mem_999')
  })
})
