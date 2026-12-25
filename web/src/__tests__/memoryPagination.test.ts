import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { api } from '../api/client'
import { useMemoryStore } from '../stores/memory'

function entry(id: string, overrides: Record<string, unknown> = {}): any {
  return {
    memory_id: id,
    title: `Note ${id}`,
    content: '',
    kind: 'context',
    tags: [],
    scope: 'local',
    project: '',
    ...overrides
  }
}

function memoryPage(items: any[], total: number, hasMore: boolean, offset = 0, limit = 40) {
  return {
    ok: true,
    memories: items,
    count: items.length,
    total,
    has_more: hasMore,
    offset,
    limit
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

describe('useMemoryStore · memory pagination', () => {
  it('fetches the first lightweight page and records pagination metadata', async () => {
    const firstPage = memoryPage([
      entry('mem_1', { preview: 'preview one' }),
      entry('mem_2', { preview: 'preview two' })
    ], 80, true)
    const getMemory = vi.spyOn(api, 'getMemory').mockResolvedValue(firstPage)
    const store = useMemoryStore()

    await store.fetchMemory()

    expect(getMemory).toHaveBeenCalledWith(expect.objectContaining({
      limit: 40,
      offset: 0,
      include_content: false,
      exclude_receipts: false,
      status: 'active'
    }))
    expect(store.entries).toHaveLength(2)
    expect(store.entries[0].content).toBe('preview one')
    expect(store.totalCount).toBe(80)
    expect(store.hasMore).toBe(true)
    expect(store.isLoading).toBe(false)
  })

  it('passes exclude_receipts to the server when receipt hiding is enabled', async () => {
    const getMemory = vi.spyOn(api, 'getMemory').mockResolvedValue(memoryPage([], 0, false))
    const store = useMemoryStore()
    store.hideReceipts = true

    await store.fetchMemory()

    expect(getMemory).toHaveBeenCalledWith(expect.objectContaining({
      exclude_receipts: true,
      offset: 0
    }))
  })

  it('appends the next page, deduplicates memory ids, and stops at has_more false', async () => {
    const getMemory = vi.spyOn(api, 'getMemory')
      .mockResolvedValueOnce(memoryPage([entry('mem_1'), entry('mem_2')], 4, true))
      .mockResolvedValueOnce(memoryPage([entry('mem_2'), entry('mem_3'), entry('mem_4')], 4, false, 2))
    const store = useMemoryStore()

    await store.fetchMemory()
    await store.loadMoreMemory()

    expect(getMemory).toHaveBeenNthCalledWith(2, expect.objectContaining({
      limit: 40,
      offset: 2,
      include_content: false
    }))
    expect(store.entries.map((item) => item.memory_id)).toEqual(['mem_1', 'mem_2', 'mem_3', 'mem_4'])
    expect(store.totalCount).toBe(4)
    expect(store.hasMore).toBe(false)
    expect(store.isLoadingMore).toBe(false)

    await store.loadMoreMemory()
    expect(getMemory).toHaveBeenCalledTimes(2)
  })

  it('drops an in-flight load-more response after the card filters change', async () => {
    let resolveSecondPage: (value: ReturnType<typeof memoryPage>) => void = () => {}
    const secondPage = new Promise<ReturnType<typeof memoryPage>>((resolve) => {
      resolveSecondPage = resolve
    })
    vi.spyOn(api, 'getMemory')
      .mockResolvedValueOnce(memoryPage([entry('mem_1'), entry('mem_2')], 4, true))
      .mockImplementationOnce(() => secondPage)
    const store = useMemoryStore()

    await store.fetchMemory()
    const inFlight = store.loadMoreMemory()
    expect(store.isLoadingMore).toBe(true)

    store.filterProject = 'other-project'
    resolveSecondPage(memoryPage([entry('mem_3'), entry('mem_4')], 4, false, 2))
    await inFlight

    expect(store.entries.map((item) => item.memory_id)).toEqual(['mem_1', 'mem_2'])
    expect(store.hasMore).toBe(true)
    expect(store.isLoadingMore).toBe(false)
  })
})

describe('useMemoryStore · project merge', () => {
  it('calls the merge endpoint, retargets the active filter, and refreshes projects and entries', async () => {
    const mergeMemoryProject = vi.spyOn(api, 'mergeMemoryProject').mockResolvedValue({
      ok: true,
      source_project: 'old-project',
      target_project: 'new-project',
      updated_count: 7
    })
    const getMemoryProjects = vi.spyOn(api, 'getMemoryProjects').mockResolvedValue({
      ok: true,
      projects: [{ project: 'new-project', count: 7 }],
      total: 1
    })
    const getMemory = vi.spyOn(api, 'getMemory').mockResolvedValue(memoryPage([], 0, false))
    const store = useMemoryStore()
    store.filterProject = 'old-project'

    const res = await store.mergeProject('old-project', 'new-project', 'all')

    expect(mergeMemoryProject).toHaveBeenCalledWith({
      source_project: 'old-project',
      target_project: 'new-project',
      scope: 'all'
    })
    expect(res.updated_count).toBe(7)
    expect(store.filterProject).toBe('new-project')
    expect(getMemoryProjects).toHaveBeenCalledWith(expect.objectContaining({ status: 'active' }))
    expect(getMemory).toHaveBeenCalledTimes(1)
    expect(getMemory).toHaveBeenCalledWith(expect.objectContaining({ project: 'new-project' }))
  })
})
