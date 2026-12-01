<template>
  <div class="rounded-xl border border-botex-700 bg-botex-900 p-4 shadow-lg transition-all hover:border-slate-600">
    <!-- Header -->
    <div class="flex flex-wrap items-center justify-between gap-2 mb-3">
      <div class="flex items-center space-x-2.5 min-w-0">
        <div
          :class="[
            'p-2 rounded-lg shrink-0',
            proposal.applied
              ? 'bg-cyan-950/60 border border-cyan-800/60'
              : 'bg-violet-950/60 border border-violet-800/60'
          ]"
          aria-hidden="true"
        >
          <SparklesIcon class="w-4 h-4" :class="proposal.applied ? 'text-cyan-300' : 'text-violet-300'" />
        </div>
        <div class="min-w-0">
          <div class="flex flex-wrap items-center gap-2">
            <span class="text-sm font-semibold text-slate-100 font-mono truncate">{{ proposal.target_id }}</span>
            <Badge v-if="proposal.applied" variant="info">{{ t('truth.badge.live') }}</Badge>
            <Badge v-if="proposal.legacy" variant="warning">{{ t('truth.badge.legacy') }}</Badge>
            <Badge v-if="confidenceBadge" variant="success">{{ confidenceBadge }}</Badge>
          </div>
          <p class="text-xs text-slate-300 mt-0.5">
            {{ createdLabel }}
            <span v-if="proposal.cluster_size" class="ml-2">{{ t('truth.meta.cluster') }}: {{ proposal.cluster_size }}</span>
            <span v-if="proposal.prompt_version" class="ml-2 font-mono text-slate-400">{{ proposal.prompt_version }}</span>
          </p>
        </div>
      </div>
    </div>

    <!-- Proposed synthesis: diff vs current section when recompiling, plain prose otherwise -->
    <div class="mb-3">
      <DiffViewer
        v-if="proposal.section_diff"
        :diff="proposal.section_diff"
        :title="t('truth.diff.title')"
      />
      <div v-else class="rounded-lg bg-botex-950 border border-botex-800 p-3 max-h-72 overflow-y-auto">
        <p class="text-[10px] uppercase tracking-wide text-slate-400 mb-1.5">
          {{ proposal.applied ? t('truth.prose.live') : t('truth.prose.new') }}
        </p>
        <div class="text-xs text-slate-200 leading-relaxed whitespace-pre-wrap">{{ proposal.truth_text }}</div>
      </div>
    </div>

    <!-- Sources -->
    <div v-if="proposal.sources.length" class="mb-4 flex flex-wrap items-center gap-1.5">
      <span class="text-[10px] uppercase tracking-wide text-slate-400 mr-1">{{ t('truth.sources') }}</span>
      <span
        v-for="src in proposal.sources"
        :key="src"
        class="px-1.5 py-0.5 rounded bg-botex-950 border border-botex-800 text-[11px] font-mono text-cyan-300"
      >{{ src }}</span>
    </div>

    <!-- Decision Controls -->
    <div class="space-y-3 pt-2 border-t border-botex-800">
      <div v-if="showRejectConfirm" class="animate-fadeIn">
        <p class="text-xs text-amber-200 bg-amber-950/40 border border-amber-800/50 rounded-lg px-3 py-2">
          {{ proposal.applied ? t('truth.reject.warnApplied') : t('truth.reject.warnPending') }}
        </p>
      </div>

      <div class="flex flex-wrap items-center justify-end gap-2">
        <!-- Reject button (two-step) -->
        <button
          v-if="!showRejectConfirm"
          type="button"
          :disabled="isSubmitting"
          class="min-h-[44px] lg:min-h-[36px] px-3.5 py-1.5 rounded-lg bg-rose-950/60 hover:bg-rose-900/70 text-rose-200 border border-rose-700/60 text-xs font-medium transition active:scale-95 flex items-center space-x-1 disabled:opacity-50"
          @click="showRejectConfirm = true"
        >
          <XCircleIcon class="w-3.5 h-3.5" aria-hidden="true" />
          <span>{{ proposal.applied ? t('truth.reject.remove') : t('truth.reject.label') }}</span>
        </button>
        <template v-else>
          <button
            type="button"
            :disabled="isSubmitting"
            class="min-h-[44px] lg:min-h-[36px] px-3 py-1.5 rounded-lg bg-botex-900 hover:bg-botex-800 border border-botex-700 text-xs font-medium text-slate-200 transition active:scale-95 disabled:opacity-50"
            @click="showRejectConfirm = false"
          >
            {{ t('truth.cancel') }}
          </button>
          <button
            type="button"
            :disabled="isSubmitting"
            class="min-h-[44px] lg:min-h-[36px] px-3.5 py-1.5 rounded-lg bg-rose-600 hover:bg-rose-500 text-white text-xs font-medium transition active:scale-95 flex items-center space-x-1 disabled:opacity-50"
            @click="onReject"
          >
            <XCircleIcon class="w-3.5 h-3.5" aria-hidden="true" />
            <span>{{ t('truth.reject.confirm') }}</span>
          </button>
        </template>

        <!-- Accept button -->
        <button
          type="button"
          :disabled="isSubmitting"
          class="min-h-[44px] lg:min-h-[36px] px-4 py-1.5 rounded-lg bg-emerald-600 hover:bg-emerald-500 text-white text-xs font-semibold transition active:scale-95 flex items-center space-x-1.5 disabled:opacity-50"
          @click="onAccept"
        >
          <CheckCircleIcon class="w-3.5 h-3.5" aria-hidden="true" />
          <span>{{ proposal.applied ? t('truth.accept.keep') : t('truth.accept.apply') }}</span>
        </button>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import type { TruthProposal } from '../../api/types'
import { useI18n } from '../../i18n'
import Badge from '../common/Badge.vue'
import DiffViewer from '../common/DiffViewer.vue'
import {
  Sparkles as SparklesIcon,
  CheckCircle as CheckCircleIcon,
  XCircle as XCircleIcon
} from 'lucide-vue-next'

const props = defineProps<{
  proposal: TruthProposal
  isSubmitting?: boolean
}>()

const emit = defineEmits<{
  (e: 'decide', proposalId: string, decision: 'accept' | 'reject'): void
}>()

const { t, locale } = useI18n()

const showRejectConfirm = ref(false)

const confidenceBadge = computed(() => {
  const c = (props.proposal.confidence || '').trim().toUpperCase()
  return c || ''
})

const createdLabel = computed(() => {
  const raw = props.proposal.created_at
  if (!raw) return ''
  const d = new Date(raw)
  if (Number.isNaN(d.getTime())) return raw
  return d.toLocaleString(locale.value === 'pl' ? 'pl-PL' : 'en-US', {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit'
  })
})

function onAccept() {
  emit('decide', props.proposal.id, 'accept')
}

function onReject() {
  showRejectConfirm.value = false
  emit('decide', props.proposal.id, 'reject')
}
</script>
