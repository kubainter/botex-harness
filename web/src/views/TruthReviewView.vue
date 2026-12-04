<template>
  <div class="h-full overflow-y-auto bg-botex-950 p-4 sm:p-6 space-y-6">
    <!-- View Header -->
    <div class="flex flex-wrap items-center justify-between gap-4 border-b border-botex-800 pb-4">
      <div>
        <div class="flex items-center space-x-3">
          <h2 class="text-xl font-bold text-slate-100 flex items-center space-x-2">
            <SparklesIcon class="w-5 h-5 text-violet-400" aria-hidden="true" />
            <span>{{ t('truth.title') }}</span>
          </h2>
          <Badge v-if="proposals.length > 0" variant="warning">
            {{ proposals.length }}
          </Badge>
        </div>
        <p class="text-xs text-slate-300 mt-1 text-pretty">
          {{ t('truth.subtitle') }}
        </p>
      </div>

      <div class="flex items-center gap-2">
        <button
          type="button"
          :disabled="store.isSeeding"
          class="min-h-[44px] lg:min-h-[36px] px-3 py-1.5 rounded-lg bg-botex-900 hover:bg-botex-800 border border-botex-700 text-xs font-medium text-slate-200 transition flex items-center space-x-1.5 disabled:opacity-50"
          :title="t('truth.scan.hint')"
          @click="store.seedLegacy()"
        >
          <ScanSearchIcon class="w-3.5 h-3.5" :class="{ 'animate-pulse': store.isSeeding }" aria-hidden="true" />
          <span>{{ t('truth.scan') }}</span>
        </button>
        <button
          type="button"
          class="min-h-[44px] lg:min-h-[36px] px-3 py-1.5 rounded-lg bg-botex-900 hover:bg-botex-800 border border-botex-700 text-xs font-medium text-slate-200 transition flex items-center space-x-1.5"
          @click="store.refresh()"
        >
          <RefreshCwIcon class="w-3.5 h-3.5" :class="{ 'animate-spin': store.isLoading }" aria-hidden="true" />
          <span>{{ t('refresh') }}</span>
        </button>
      </div>
    </div>

    <!-- Metric literacy: one anchored disclosure instead of scattered popovers -->
    <details class="rounded-xl border border-botex-800 bg-botex-900/50 text-xs">
      <summary class="px-4 py-2.5 cursor-pointer select-none font-medium text-slate-300 hover:text-slate-100 focus:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-violet-500/60 rounded-xl">
        {{ t('truth.howto.title') }}
      </summary>
      <dl class="px-4 pb-3 pt-1 space-y-2 text-slate-300">
        <div>
          <dt class="font-semibold text-slate-200">{{ t('truth.howto.confidenceTerm') }}</dt>
          <dd class="text-slate-400">{{ t('truth.howto.confidenceDesc') }}</dd>
        </div>
        <div>
          <dt class="font-semibold text-slate-200">{{ t('truth.howto.clusterTerm') }}</dt>
          <dd class="text-slate-400">{{ t('truth.howto.clusterDesc') }}</dd>
        </div>
        <div>
          <dt class="font-semibold text-slate-200">{{ t('truth.howto.gateTerm') }}</dt>
          <dd class="text-slate-400">{{ t('truth.howto.gateDesc') }}</dd>
        </div>
        <div>
          <dt class="font-semibold text-slate-200">{{ t('truth.howto.rateTerm') }}</dt>
          <dd class="text-slate-400">{{ t('truth.howto.rateDesc') }}</dd>
        </div>
      </dl>
    </details>

    <!-- Autonomy gate status -->
    <div
      v-if="gate"
      :class="[
        'rounded-xl border p-4 flex flex-wrap items-center gap-4',
        gate.mode === 'auto'
          ? 'bg-emerald-950/30 border-emerald-800/50'
          : 'bg-botex-900/60 border-botex-800'
      ]"
    >
      <div
        :class="[
          'p-2 rounded-lg shrink-0',
          gate.mode === 'auto' ? 'bg-emerald-950/60 border border-emerald-700/50' : 'bg-botex-950 border border-botex-700'
        ]"
        aria-hidden="true"
      >
        <ZapIcon v-if="gate.mode === 'auto'" class="w-4 h-4 text-emerald-300" />
        <EyeIcon v-else class="w-4 h-4 text-slate-300" />
      </div>
      <div class="flex-1 min-w-[200px]">
        <p class="text-sm font-semibold" :class="gate.mode === 'auto' ? 'text-emerald-200' : 'text-slate-100'">
          {{ gate.mode === 'auto' ? t('truth.gate.auto') : t('truth.gate.review') }}
        </p>
        <p class="text-xs text-slate-300 mt-0.5">
          {{ gate.mode === 'auto' ? t('truth.gate.autoDesc') : t('truth.gate.reviewDesc') }}
        </p>
      </div>
      <div class="flex items-center gap-4 shrink-0">
        <div class="text-center" :title="t('truth.gate.progressHint') + ': ' + gate.decided + '/' + gate.min_reviews">
          <p class="text-lg font-bold tabular-nums" :class="gateComplete ? 'text-emerald-300' : 'text-slate-100'">
            {{ gateProgressLabel }}
            <CheckCircle2Icon v-if="gateComplete" class="inline-block w-4 h-4 -mt-1" aria-hidden="true" />
          </p>
          <div class="w-16 h-1 mx-auto mt-1 rounded-full bg-botex-800 overflow-hidden" aria-hidden="true">
            <div
              class="h-full rounded-full transition-all"
              :class="gateComplete ? 'bg-emerald-400' : 'bg-cyan-400'"
              :style="{ width: `${gateProgressPct}%` }"
            />
          </div>
          <p class="text-xs uppercase tracking-wide text-slate-400 mt-1">{{ t('truth.gate.reviews') }}</p>
        </div>
        <div class="text-center">
          <p class="text-lg font-bold tabular-nums" :class="acceptRateColor">{{ acceptRateLabel }}</p>
          <p class="text-xs uppercase tracking-wide text-slate-400">{{ t('truth.gate.acceptRate') }}</p>
        </div>
      </div>
    </div>

    <!-- Stats degraded notice -->
    <div
      v-if="store.statsError"
      role="status"
      class="p-3 rounded-xl bg-amber-950/40 border border-amber-700/50 text-xs text-amber-200"
    >
      {{ t('truth.gate.statsError') }}
    </div>

    <!-- Seed result notice -->
    <div
      v-if="store.seedMessage !== null"
      role="status"
      class="p-3 rounded-xl bg-cyan-950/40 border border-cyan-700/50 text-xs text-cyan-200"
    >
      {{ t('truth.scan.result') }}: {{ store.seedMessage }}
    </div>

    <!-- Error notice -->
    <div
      v-if="store.errorMessage"
      role="alert"
      class="p-3 rounded-xl bg-rose-950/50 border border-rose-700/60 text-xs text-rose-200 flex items-center justify-between gap-3"
    >
      <span class="font-mono break-words">{{ apiErrorMessage(store.errorMessage, t) }}</span>
      <button type="button" class="shrink-0 underline hover:text-white min-h-[44px] px-2" @click="store.refresh()">{{ t('refresh') }}</button>
    </div>

    <!-- Decision feedback -->
    <div
      v-if="decisionFeedback"
      role="status"
      class="p-3 rounded-xl bg-emerald-950/40 border border-emerald-700/50 text-xs text-emerald-200 animate-fadeIn"
    >
      {{ decisionFeedback }}
    </div>

    <!-- Empty state -->
    <div
      v-if="proposals.length === 0 && !store.isLoading"
      class="rounded-xl border border-botex-800 bg-botex-900/50 p-10 text-center flex flex-col items-center justify-center space-y-3"
    >
      <div class="w-11 h-11 rounded-lg bg-emerald-950/60 border border-emerald-700/50 flex items-center justify-center text-emerald-300" aria-hidden="true">
        <CheckCircle2Icon class="w-5 h-5" />
      </div>
      <h3 class="text-base font-semibold text-slate-100">{{ t('truth.empty') }}</h3>
      <p class="text-xs text-slate-300 max-w-sm leading-relaxed">
        {{ t('truth.emptyDesc') }}
      </p>
    </div>

    <!-- Loading state -->
    <div v-else-if="store.isLoading && proposals.length === 0" class="text-center py-10 text-xs text-slate-400">
      {{ t('truth.loading') }}
    </div>

    <!-- Proposals List -->
    <div v-else class="space-y-4">
      <p class="hidden sm:block text-xs text-slate-400 font-mono">{{ t('truth.kbdHint') }}</p>
      <TruthProposalCard
        v-for="(proposal, idx) in proposals"
        :key="proposal.id"
        :ref="(el) => setCardRef(el, idx)"
        :proposal="proposal"
        :focused="keyboardMode && idx === focusedIndex"
        :tabindex="idx === focusedIndex ? 0 : -1"
        :is-submitting="store.submittingIds.has(proposal.id)"
        :memory-loader="loadMemory"
        @decide="onDecide"
        @inspect="inspectMemory"
        @focusin="onCardFocusIn(idx)"
      />
    </div>

    <!-- Source note preview -->
    <Modal
      :is-open="inspectId !== null"
      :title="inspectEntry?.title || inspectId || ''"
      :subtitle="inspectId ? `${t('truth.memory.note')}: ${inspectId}` : undefined"
      max-width="2xl"
      @close="inspectId = null"
    >
      <div v-if="inspectLoading" class="py-8 text-center text-xs text-slate-400">
        {{ t('truth.memory.loading') }}
      </div>
      <div v-else-if="inspectError" role="alert" class="p-3 rounded-lg bg-rose-950/50 border border-rose-700/60 text-xs text-rose-200">
        {{ t('truth.memory.error') }}
      </div>
      <div v-else-if="inspectEntry" class="space-y-3">
        <dl class="flex flex-wrap gap-x-5 gap-y-1.5 text-xs text-slate-400">
          <div class="flex items-center gap-1.5">
            <dt class="uppercase tracking-wide">{{ t('truth.memory.kind') }}</dt>
            <dd class="text-slate-200">{{ memoryMetaLabel('kind', inspectEntry.kind) }}</dd>
          </div>
          <div v-if="inspectEntry.status" class="flex items-center gap-1.5">
            <dt class="uppercase tracking-wide">{{ t('truth.memory.status') }}</dt>
            <dd class="text-slate-200">{{ memoryMetaLabel('status', inspectEntry.status) }}</dd>
          </div>
          <div v-if="inspectEntry.confidence !== null && inspectEntry.confidence !== undefined" class="flex items-center gap-1.5">
            <dt class="uppercase tracking-wide">{{ t('truth.memory.confidence') }}</dt>
            <dd class="text-slate-200 tabular-nums">{{ inspectEntry.confidence.toFixed(2) }}</dd>
          </div>
          <div v-if="inspectEntry.origin" class="flex items-center gap-1.5">
            <dt class="uppercase tracking-wide">{{ t('truth.memory.origin') }}</dt>
            <dd class="text-slate-200">{{ memoryMetaLabel('origin', inspectEntry.origin) }}</dd>
          </div>
        </dl>
        <div class="border-t border-botex-800 pt-3 text-xs text-slate-200 leading-relaxed whitespace-pre-wrap max-h-[50vh] overflow-y-auto">{{ inspectEntry.content }}</div>
      </div>
    </Modal>
  </div>
</template>

<script setup lang="ts">
import { apiErrorMessage } from '../api/errors'
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { storeToRefs } from 'pinia'
import { useTruthReviewStore } from '../stores/truthReview'
import { api } from '../api/client'
import type { MemoryEntry } from '../api/types'
import { useI18n } from '../i18n'
import TruthProposalCard from '../components/truth/TruthProposalCard.vue'
import Badge from '../components/common/Badge.vue'
import Modal from '../components/common/Modal.vue'
import {
  Sparkles as SparklesIcon,
  RefreshCw as RefreshCwIcon,
  CheckCircle2 as CheckCircle2Icon,
  ScanSearch as ScanSearchIcon,
  Zap as ZapIcon,
  Eye as EyeIcon
} from 'lucide-vue-next'

const store = useTruthReviewStore()
const { proposals, gate } = storeToRefs(store)
const { t } = useI18n()

onMounted(() => {
  store.refresh()
})

const acceptRateLabel = computed(() => {
  if (!gate.value || gate.value.accept_rate === null || gate.value.accept_rate === undefined) return '—'
  return `${Math.round(gate.value.accept_rate * 100)}%`
})

const acceptRateColor = computed(() => {
  const rate = gate.value?.accept_rate
  if (rate === null || rate === undefined) return 'text-slate-400'
  if (rate >= 0.8) return 'text-emerald-300'
  if (rate >= 0.5) return 'text-amber-300'
  return 'text-rose-300'
})

const gateComplete = computed(
  () => !!gate.value && gate.value.min_reviews > 0 && gate.value.decided >= gate.value.min_reviews
)

const gateProgressPct = computed(() => {
  if (!gate.value || gate.value.min_reviews <= 0) return 0
  return Math.min(100, Math.round((gate.value.decided / gate.value.min_reviews) * 100))
})

const gateProgressLabel = computed(() => {
  if (!gate.value) return ''
  const shown = Math.min(gate.value.decided, gate.value.min_reviews)
  return `${shown}/${gate.value.min_reviews}`
})

// --- Keyboard triage (j/k/a/r) ----------------------------------------------
interface CardHandle {
  triggerAccept: () => void
  triggerReject: () => void
  $el?: HTMLElement
}

const focusedIndex = ref(0)
// Ring and roving focus activate only after explicit keyboard intent: the first
// card must not look "selected" to a pointer user who never asked for triage mode.
const keyboardMode = ref(false)
const cardRefs: (CardHandle | null)[] = []

function setCardRef(el: unknown, idx: number) {
  cardRefs[idx] = (el as CardHandle | null) ?? null
}

// Tabbing into a card syncs the roving index so j/k continues from where focus is.
function onCardFocusIn(idx: number) {
  if (idx !== focusedIndex.value) focusedIndex.value = idx
}

watch(proposals, (list) => {
  if (focusedIndex.value >= list.length) focusedIndex.value = Math.max(0, list.length - 1)
})

function moveFocus(delta: number) {
  const len = proposals.value.length
  if (!len) return
  keyboardMode.value = true
  focusedIndex.value = (focusedIndex.value + delta + len) % len
  const el = cardRefs[focusedIndex.value]?.$el
  el?.focus()
  el?.scrollIntoView({ block: 'nearest', behavior: 'smooth' })
}

function isTypingTarget(target: EventTarget | null): boolean {
  const el = target as HTMLElement | null
  if (!el || !el.tagName) return false
  return el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.tagName === 'SELECT' || el.isContentEditable
}

function onTriageKeydown(e: KeyboardEvent) {
  if (e.ctrlKey || e.altKey || e.metaKey) return
  if (isTypingTarget(e.target)) return
  if (inspectId.value !== null) return
  if (document.querySelector('[role="dialog"]')) return
  if (!proposals.value.length) return
  const card = cardRefs[focusedIndex.value]
  switch (e.key) {
    case 'j':
    case 'ArrowDown':
      moveFocus(1)
      e.preventDefault()
      break
    case 'k':
    case 'ArrowUp':
      moveFocus(-1)
      e.preventDefault()
      break
    case 'a':
      keyboardMode.value = true
      card?.triggerAccept()
      e.preventDefault()
      break
    case 'r':
      keyboardMode.value = true
      card?.triggerReject()
      e.preventDefault()
      break
  }
}

onMounted(() => window.addEventListener('keydown', onTriageKeydown))
onUnmounted(() => window.removeEventListener('keydown', onTriageKeydown))

const decisionFeedback = ref('')
let feedbackTimer: ReturnType<typeof setTimeout> | null = null

async function onDecide(proposalId: string, decision: 'accept' | 'reject') {
  const ok = await store.decide(proposalId, decision)
  if (!ok) return
  decisionFeedback.value = t(decision === 'accept' ? 'truth.feedback.accepted' : 'truth.feedback.rejected')
  if (feedbackTimer) clearTimeout(feedbackTimer)
  feedbackTimer = setTimeout(() => {
    decisionFeedback.value = ''
    feedbackTimer = null
  }, 6000)
}

onUnmounted(() => {
  if (feedbackTimer) clearTimeout(feedbackTimer)
})

// Memory metadata enums arrive as raw backend values; translate known ones
// and deliberately fall back to raw for unknown values rather than hiding state.
function memoryMetaLabel(group: 'kind' | 'status' | 'origin', value: string): string {
  const key = `truth.memory.value.${group}.${value}`
  const translated = t(key)
  return translated === key ? value : translated
}

// --- Source note inspection -------------------------------------------------
const inspectId = ref<string | null>(null)
const inspectEntry = ref<MemoryEntry | null>(null)
const inspectLoading = ref(false)
const inspectError = ref(false)
const memoryCache = new Map<string, MemoryEntry>()

// Shared loader behind the per-view cache: used by the inspection modal and by
// proposal cards rendering inline current-vs-proposed comparisons.
async function loadMemory(memoryId: string): Promise<MemoryEntry | null> {
  const cached = memoryCache.get(memoryId)
  if (cached) return cached
  try {
    const res = await api.getMemory({ memory_id: memoryId, scope: 'all' })
    if (res.ok && res.entry) {
      memoryCache.set(memoryId, res.entry)
      return res.entry
    }
  } catch {
    // fall through to null
  }
  return null
}

async function inspectMemory(memoryId: string) {
  inspectId.value = memoryId
  inspectError.value = false
  const cached = memoryCache.get(memoryId)
  if (cached) {
    inspectEntry.value = cached
    inspectLoading.value = false
    return
  }
  inspectEntry.value = null
  inspectLoading.value = true
  const entry = await loadMemory(memoryId)
  if (entry) {
    if (inspectId.value === memoryId) inspectEntry.value = entry
  } else {
    inspectError.value = true
  }
  inspectLoading.value = false
}
</script>
