import { describe, it, expect, vi, beforeEach } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { api } from '../api/client'
import { useChatStore } from '../stores/chat'

vi.mock('../api/ws', async () => {
  const { createFakeWsManager } = await import('./support/fakeWs')
  return { wsManager: createFakeWsManager() }
})

describe('chat compaction store flow', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
    vi.restoreAllMocks()
  })

  it('calls compactChatSession and updates compactionState', async () => {
    const store = useChatStore()
    const spy = vi.spyOn(api, 'compactChatSession').mockResolvedValue({
      ok: true,
      compacted: true,
      session_id: store.sessionId,
      tokens_before: 4200,
      tokens_after: 380,
      compacted_through_index: 6,
      provider: 'extractive',
      fallback: true,
      compaction: {
        summary: '[user] earlier',
        compacted_through_index: 6,
        compacted_at: 123456,
        provider: 'extractive',
        tokens_before: 4200,
        tokens_after: 380,
        consecutive_failures: 0,
        fallback: true
      }
    })

    const res = await store.compactCurrentSession()
    expect(spy).toHaveBeenCalledTimes(1)
    expect(res.compacted).toBe(true)
    expect(store.compactionState?.tokens_before).toBe(4200)
    expect(store.compactionState?.tokens_after).toBe(380)
    expect(store.isCompacting).toBe(false)
    expect(store.compactionNotice).toBe('compacted')
  })

  it('sets session_busy notice on 409 conflict without throwing', async () => {
    const store = useChatStore()
    vi.spyOn(api, 'compactChatSession').mockRejectedValue(new Error('HTTP 409 Conflict'))

    const res = await store.compactCurrentSession()
    expect(res.compacted).toBe(false)
    expect(res.reason).toBe('session_busy')
    expect(store.compactionNotice).toBe('session_busy')
    expect(store.isCompacting).toBe(false)
  })

  it('resets compaction state on newSession', () => {
    const store = useChatStore()
    vi.spyOn(api, 'listChatSessions').mockResolvedValue({ sessions: [], count: 0 })
    store.compactionState = {
      summary: 's',
      compacted_through_index: 4,
      compacted_at: 1,
      provider: 'extractive',
      tokens_before: 1000,
      tokens_after: 100,
      consecutive_failures: 0,
      fallback: true
    }
    store.newSession()
    expect(store.compactionState).toBeNull()
    expect(store.isCompacting).toBe(false)
    expect(store.compactionNotice).toBeNull()
  })

  it('clears compactionNotice via dismissCompactionNotice', () => {
    const store = useChatStore()
    store.compactionNotice = 'session_busy'
    store.dismissCompactionNotice()
    expect(store.compactionNotice).toBeNull()
  })
})
