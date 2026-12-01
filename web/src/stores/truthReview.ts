import { defineStore } from 'pinia'
import { ref, computed } from 'vue'
import { api } from '../api/client'
import type { TruthProposal, TruthGateState, TruthVersionStats } from '../api/types'

export const useTruthReviewStore = defineStore('truthReview', () => {
  const proposals = ref<TruthProposal[]>([])
  const gate = ref<TruthGateState | null>(null)
  const versions = ref<TruthVersionStats[]>([])
  const statsError = ref<boolean>(false)
  const isLoading = ref<boolean>(false)
  const submittingIds = ref<Set<string>>(new Set())
  const isSeeding = ref<boolean>(false)
  const errorMessage = ref<string | null>(null)
  const seedMessage = ref<string | null>(null)

  const count = computed(() => proposals.value.length)

  async function fetchProposals() {
    isLoading.value = true
    errorMessage.value = null
    try {
      const res = await api.listTruthProposals({ status: 'pending', scope: 'all' })
      proposals.value = res.proposals || []
    } catch (err: any) {
      errorMessage.value = err?.message || 'Failed to fetch truth proposals'
    } finally {
      isLoading.value = false
    }
  }

  async function fetchStats() {
    try {
      const res = await api.getTruthProposalStats({ scope: 'all' })
      gate.value = res.gate || null
      versions.value = res.versions || []
      statsError.value = false
    } catch {
      // Stats are supplementary - the queue itself stays usable without them,
      // but the gate panel must not silently show stale autonomy state.
      statsError.value = true
    }
  }

  async function refresh() {
    await Promise.all([fetchProposals(), fetchStats()])
  }

  async function decide(proposalId: string, decision: 'accept' | 'reject'): Promise<boolean> {
    if (submittingIds.value.has(proposalId)) return false
    submittingIds.value.add(proposalId)
    errorMessage.value = null
    try {
      await api.decideTruthProposal(proposalId, decision)
      proposals.value = proposals.value.filter((p) => p.id !== proposalId)
      // Decision counts shift the gate evidence base.
      fetchStats()
      return true
    } catch (err: any) {
      errorMessage.value = err?.message || 'Failed to submit decision'
      return false
    } finally {
      submittingIds.value.delete(proposalId)
    }
  }

  async function seedLegacy(): Promise<boolean> {
    isSeeding.value = true
    seedMessage.value = null
    errorMessage.value = null
    try {
      const res = await api.seedLegacyTruthProposals({ scope: 'all' })
      seedMessage.value = `${res.seeded}`
      await refresh()
      return true
    } catch (err: any) {
      errorMessage.value = err?.message || 'Failed to scan existing sections'
      return false
    } finally {
      isSeeding.value = false
    }
  }

  function init() {
    submittingIds.value.clear()
    fetchProposals()
    fetchStats()
  }

  return {
    proposals,
    gate,
    versions,
    statsError,
    count,
    isLoading,
    submittingIds,
    isSeeding,
    errorMessage,
    seedMessage,
    fetchProposals,
    fetchStats,
    refresh,
    decide,
    seedLegacy,
    init
  }
})
