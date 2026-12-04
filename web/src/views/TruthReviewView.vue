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
        <p class="text-xs text-slate-300 mt-1">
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
        <div class="text-center">
          <p class="text-lg font-bold text-slate-100 tabular-nums">{{ gate.decided }}<span class="text-slate-400 text-sm font-normal">/{{ gate.min_reviews }}</span></p>
          <p class="text-xs uppercase tracking-wide text-slate-400">{{ t('truth.gate.reviews') }}</p>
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
      <span class="font-mono truncate">{{ apiErrorMessage(store.errorMessage, t) }}</span>
      <button type="button" class="shrink-0 underline hover:text-white min-h-[44px] px-2" @click="store.refresh()">{{ t('refresh') }}</button>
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
    <div v-else class="space-y-4 max-w-4xl">
      <TruthProposalCard
        v-for="proposal in proposals"
        :key="proposal.id"
        :proposal="proposal"
        :is-submitting="store.submittingIds.has(proposal.id)"
        @decide="onDecide"
      />
    </div>
  </div>
</template>

<script setup lang="ts">
import { apiErrorMessage } from '../api/errors'
import { computed, onMounted } from 'vue'
import { storeToRefs } from 'pinia'
import { useTruthReviewStore } from '../stores/truthReview'
import { useI18n } from '../i18n'
import TruthProposalCard from '../components/truth/TruthProposalCard.vue'
import Badge from '../components/common/Badge.vue'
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

async function onDecide(proposalId: string, decision: 'accept' | 'reject') {
  await store.decide(proposalId, decision)
}
</script>
