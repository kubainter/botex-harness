import { defineStore } from 'pinia'
import { ref, computed } from 'vue'
import { api } from '../api/client'
import type { MemoryEntry, MemoryProjectItem, MemorySaveRequest, MemoryScope, GraphNode, GraphEdge, GraphHealth, BacklinkItem, MemoryCanvasDoc, CuratorStatus, CuratorRunRequest } from '../api/types'

export const useMemoryStore = defineStore('memory', () => {
  const entries = ref<MemoryEntry[]>([])
  const projects = ref<MemoryProjectItem[]>([])
  const activeEntry = ref<MemoryEntry | null>(null)
  const activeScope = ref<MemoryScope>('all')
  const filterProject = ref<string>('')
  const searchQuery = ref<string>('')
  const filterKind = ref<string>('')
  const filterTag = ref<string>('')
  const isLoading = ref<boolean>(false)
  const isSaving = ref<boolean>(false)
  const errorMessage = ref<string | null>(null)

  // Curator State
  const curatorStatus = ref<CuratorStatus | null>(null)
  const isCuratorRunning = ref<boolean>(false)

  // Graph and Backlinks State
  const viewMode = ref<'cards' | 'graph'>('cards')
  const graphNodes = ref<GraphNode[]>([])
  const graphEdges = ref<GraphEdge[]>([])
  const graphHealth = ref<GraphHealth | null>(null)
  const isGraphLoading = ref<boolean>(false)
  // Typed sentinel, never raw server text: this state is exported and the UI
  // renders only i18n copy (backend internals must not reach client-visible state).
  const graphError = ref<'GRAPH_UNAVAILABLE' | null>(null)
  // Raised when the server had to skip vaults (additive `skipped_dirs`), so the
  // operator knows the graph may be incomplete. Sentinel only, same reason.
  const graphNotice = ref<'GRAPH_PARTIAL' | null>(null)
  // Generation counter so a slow failing fetch cannot overwrite a newer
  // scope's successful result (stale-response race).
  let graphFetchGen = 0
  const activeBacklinks = ref<BacklinkItem[]>([])


  async function fetchProjects(scope?: string) {
    try {
      const res = await api.getMemoryProjects({ scope: scope || activeScope.value })
      if (res.ok) {
        projects.value = res.projects || []
      }
    } catch (err) {
      console.warn('Failed to fetch memory projects:', err)
    }
  }

  // Identity of the cards query the store would send right now vs. the query
  // that last produced `entries`. Views compare the two (cardsStale) instead of
  // tracking individual "something changed" events, which miss live-typed input.
  const cardsQueryKey = computed(() =>
    JSON.stringify([
      activeScope.value,
      searchQuery.value,
      filterTag.value,
      filterKind.value,
      filterProject.value || '',
    ])
  )
  const fetchedCardsKey = ref<string | null>(null)
  const cardsStale = computed(() => fetchedCardsKey.value !== cardsQueryKey.value)
  let cardsFetchGen = 0

  async function fetchMemory() {
    isLoading.value = true
    errorMessage.value = null
    const gen = ++cardsFetchGen
    const reqKey = cardsQueryKey.value
    try {
      const res = await api.getMemory({
        query: searchQuery.value,
        tag: filterTag.value,
        kind: filterKind.value,
        scope: activeScope.value,
        project: filterProject.value || undefined
      })
      if (gen !== cardsFetchGen) return
      const rawList = res.memories || res.results || []
      entries.value = rawList.map((m: any) => ({
        ...m,
        memory_id: m.memory_id || m.id || '',
        content: m.content || m.preview || '',
        project: m.project || '',
      }))
      fetchedCardsKey.value = reqKey
    } catch (err: any) {
      if (gen !== cardsFetchGen) return
      errorMessage.value = err?.message || 'Failed to search Memory Vault'
      entries.value = []
      fetchedCardsKey.value = null
    } finally {
      if (gen === cardsFetchGen) {
        isLoading.value = false
      }
    }
  }

  async function loadEntry(memoryId: string, scope: string = 'local'): Promise<MemoryEntry | null> {
    isLoading.value = true
    try {
      const res = (await api.getMemory({
        memory_id: memoryId,
        scope
      })) as any
      if (res && (res.entry || res.id || res.metadata)) {
        let cleanContent = res.content || res.entry?.content || ''
        cleanContent = cleanContent
          .replace(/<untrusted_memory_content[^>]*>\n?/, '')
          .replace(/\n?<\/untrusted_memory_content>/, '')

        const entry: MemoryEntry = res.entry || {
          memory_id: res.id || memoryId,
          title: res.metadata?.title || res.id || memoryId,
          content: cleanContent,
          kind: res.metadata?.kind || 'context',
          tags: res.metadata?.tags || [],
          links: res.metadata?.links || [],
          status: res.metadata?.status || 'active',
          compiled_truth: Boolean(res.metadata?.compiled_truth),
          timestamp: res.metadata?.timestamp || '',
          project: res.metadata?.project || '',
          scope: res.scope || scope
        }
        entry.content = cleanContent
        activeEntry.value = entry
        return entry
      }
      return null
    } catch (err: any) {
      errorMessage.value = err?.message || 'Failed to read memory entry'
      return null
    } finally {
      isLoading.value = false
    }
  }

  async function saveEntry(req: MemorySaveRequest): Promise<boolean> {
    isSaving.value = true
    errorMessage.value = null
    try {
      const res = await api.saveMemory(req)
      if (res.ok) {
        await Promise.all([fetchMemory(), fetchProjects()])
        return true
      }
      errorMessage.value = res.error || 'Failed to save entry'
      return false
    } catch (err: any) {
      errorMessage.value = err?.message || 'Failed to save memory entry'
      return false
    } finally {
      isSaving.value = false
    }
  }

  async function deleteEntry(memoryId: string, scope: string = 'local'): Promise<boolean> {
    errorMessage.value = null
    try {
      const res = await api.deleteMemory(memoryId, scope)
      if (res.ok) {
        entries.value = entries.value.filter((e) => e.memory_id !== memoryId)
        graphNodes.value = graphNodes.value.filter((n) => n.id !== memoryId)
        if (activeEntry.value?.memory_id === memoryId) {
          activeEntry.value = null
        }
        await fetchProjects()
        return true
      }
      errorMessage.value = res.error || 'Failed to delete entry'
      return false
    } catch (err: any) {
      errorMessage.value = err?.message || 'Failed to delete memory entry'
      return false
    }
  }

  async function fetchGraph(scope?: string) {
    isGraphLoading.value = true
    const gen = ++graphFetchGen
    try {
      const res = await api.getMemoryGraph({ scope: scope || activeScope.value })
      if (gen !== graphFetchGen) return
      if (res.ok) {
        graphNodes.value = res.nodes || []
        graphEdges.value = res.edges || []
        graphHealth.value = res.health || null
        graphError.value = null
        graphNotice.value = res.skipped_dirs?.length ? 'GRAPH_PARTIAL' : null
      } else {
        graphError.value = 'GRAPH_UNAVAILABLE'
        graphNotice.value = null
      }
    } catch (err: any) {
      if (gen !== graphFetchGen) return
      console.warn('Failed to fetch memory graph:', err)
      graphError.value = 'GRAPH_UNAVAILABLE'
      graphNotice.value = null
    } finally {
      if (gen === graphFetchGen) {
        isGraphLoading.value = false
      }
    }
  }

  async function fetchBacklinks(memoryId: string, scope?: string): Promise<BacklinkItem[]> {
    try {
      const res = await api.getMemoryBacklinks(memoryId, { scope: scope || activeScope.value })
      if (res.ok) {
        activeBacklinks.value = res.backlinks || []
        return res.backlinks || []
      }
      return []
    } catch (err) {
      console.warn('Failed to fetch backlinks:', err)
      return []
    }
  }

  // Download-only canvas export: returns the doc or null. Null collapses
  // transport failure, ok:false and missing canvas into one typed outcome —
  // the caller renders i18n copy only, never server text.
  async function fetchMemoryCanvas(memoryId: string, scope?: string): Promise<MemoryCanvasDoc | null> {
    try {
      const res = await api.getMemoryCanvas(memoryId, { scope: scope || activeScope.value })
      if (res.ok && res.canvas) {
        return res.canvas
      }
      return null
    } catch (err) {
      console.warn('Failed to fetch memory canvas:', err)
      return null
    }
  }

  async function fetchCuratorStatus() {
    try {
      const res = await api.getCuratorStatus()
      if (res) {
        curatorStatus.value = res
      }
    } catch (err) {
      console.warn('Failed to fetch curator status:', err)
    }
  }

  async function triggerCuratorRun(options: CuratorRunRequest = {}) {
    isCuratorRunning.value = true
    try {
      const res = await api.runCurator({
        force: true,
        scope: activeScope.value,
        ...options
      })
      if (res) {
        await fetchCuratorStatus()
        await fetchMemory()
        if (viewMode.value === 'graph') {
          await fetchGraph()
        }
      }
      return res
    } catch (err: any) {
      errorMessage.value = err?.message || 'Curator run failed'
      throw err
    } finally {
      isCuratorRunning.value = false
    }
  }

  return {
    curatorStatus,
    isCuratorRunning,
    fetchCuratorStatus,
    triggerCuratorRun,
    viewMode,
    graphNodes,
    graphEdges,
    graphHealth,
    isGraphLoading,
    graphError,
    graphNotice,
    activeBacklinks,
    fetchGraph,
    fetchBacklinks,
    fetchMemoryCanvas,
    entries,
    projects,
    activeEntry,
    activeScope,
    filterProject,
    searchQuery,
    filterKind,
    filterTag,
    isLoading,
    isSaving,
    errorMessage,
    cardsStale,
    fetchProjects,
    fetchMemory,
    loadEntry,
    saveEntry,
    deleteEntry
  }
})

