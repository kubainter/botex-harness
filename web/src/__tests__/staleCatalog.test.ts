import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { api, ApiError } from '../api/client'
import { useChatStore } from '../stores/chat'

vi.mock('../api/ws', async () => {
  const { createFakeWsManager } = await import('./support/fakeWs')
  return { wsManager: createFakeWsManager() }
})

beforeEach(() => {
  setActivePinia(createPinia())
  localStorage.clear()
  vi.stubGlobal('fetch', vi.fn(() => Promise.reject(new Error('Unexpected network call in unit test'))))
})

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('useChatStore · stale catalog and 400 auto-refresh', () => {
  it('sets catalogStale=true from meta.stale and clears it on fresh refresh', async () => {
    const store = useChatStore()
    const spy = vi.spyOn(api, 'getModels').mockImplementation(async (_p, force, meta) => {
      if (meta) {
        meta.stale = !force
      }
      return [
        {
          id: 'gemini-2.5-flash',
          name: 'Gemini 2.5 Flash',
          provider: 'google',
          context_length: 1048576,
          pricing: { prompt_per_m: 0, completion_per_m: 0 },
          is_free: true,
          supports_tools: true,
          is_zdr_compliant: false
        }
      ]
    })

    await store.fetchCatalogModels(false)
    expect(store.catalogStale).toBe(true)

    await store.fetchCatalogModels(true)
    expect(store.catalogStale).toBe(false)
    expect(spy).toHaveBeenCalledTimes(2)
  })

  it('triggers a single fetchCatalogModels(true) on 400 model-not-found SSE error', async () => {
    const store = useChatStore()
    const getModelsSpy = vi.spyOn(api, 'getModels').mockResolvedValue([])
    vi.spyOn(api, 'streamChatSSE').mockRejectedValue(new ApiError(400, 'model_not_found: bad-slug'))

    await store.sendMessage('hello')
    expect(getModelsSpy).toHaveBeenCalledTimes(1)
    expect(getModelsSpy).toHaveBeenCalledWith(undefined, true, expect.any(Object))
    expect(store.errorMessage).toContain('model_not_found')
  })

  it('does not refresh catalog on unrelated 400 errors', async () => {
    const store = useChatStore()
    const getModelsSpy = vi.spyOn(api, 'getModels').mockResolvedValue([])
    vi.spyOn(api, 'streamChatSSE').mockRejectedValue(new ApiError(400, 'empty prompt'))

    await store.sendMessage('hello')
    expect(getModelsSpy).not.toHaveBeenCalled()
  })

  it('guards repeated model_not_found chunks to a single refresh per send', async () => {
    const store = useChatStore()
    const getModelsSpy = vi.spyOn(api, 'getModels').mockResolvedValue([])
    vi.spyOn(api, 'streamChatSSE').mockImplementation(async (_payload, onChunk) => {
      onChunk({ type: 'error', error: 'Model not found', code: 'model_not_found' })
      onChunk({ type: 'error', error: 'Model not found', code: 'model_not_found' })
    })

    await store.sendMessage('hello stream')

    expect(getModelsSpy).toHaveBeenCalledTimes(1)
    expect(getModelsSpy).toHaveBeenCalledWith(undefined, true, expect.any(Object))
  })
})
