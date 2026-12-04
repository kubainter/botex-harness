<template>
  <article
    class="rounded-xl border bg-botex-900 p-4 shadow-lg transition-all focus:outline-none"
    :class="focused ? 'border-cyan-500/70 ring-2 ring-cyan-500/40' : 'border-botex-700 hover:border-slate-600'"
    :aria-labelledby="`${proposal.id}-title`"
  >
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
            <button
              type="button"
              :id="`${proposal.id}-title`"
              class="text-sm font-semibold text-cyan-300 font-mono truncate hover:text-cyan-200 underline decoration-cyan-700/60 underline-offset-2 focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-500/60 rounded"
              :title="t('truth.inspectSource')"
              :aria-label="t('truth.inspectTarget').replace('{id}', proposal.target_id)"
              @click="emit('inspect', proposal.target_id)"
            >
              {{ proposal.target_id }}
            </button>
            <Badge v-if="proposal.applied" variant="info">{{ t('truth.badge.live') }}</Badge>
            <Badge v-if="proposal.legacy" variant="warning">{{ t('truth.badge.legacy') }}</Badge>
            <Badge v-if="confidenceKey" :variant="confidenceVariant">{{ t(`truth.confidence.${confidenceKey}`) }}</Badge>
          </div>
          <p class="text-xs mt-0.5" :class="createdLabelDegraded ? 'text-amber-300' : 'text-slate-300'">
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
      <div v-else class="border-t border-botex-800 pt-2.5 max-h-72 overflow-y-auto">
        <p class="text-xs uppercase tracking-wide text-slate-400 mb-1.5">
          {{ proposal.applied ? t('truth.prose.live') : t('truth.prose.new') }}
        </p>
        <div class="text-xs text-slate-200 leading-relaxed whitespace-pre-wrap max-w-[90ch]">{{ proposal.truth_text }}</div>
      </div>

      <!-- Inline current-vs-proposed comparison: the operator must not have to
           remember the proposal while evidence sits in a modal covering it. -->
      <div v-if="!proposal.section_diff" class="border-t border-botex-800 pt-2.5 mt-2.5">
        <button
          type="button"
          class="flex items-center gap-1.5 text-xs uppercase tracking-wide text-slate-400 hover:text-slate-200 transition min-h-[32px] focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-500/60 rounded"
          :aria-expanded="showCurrentContent"
          @click="toggleCurrentContent"
        >
          <ChevronDownIcon
            class="w-3.5 h-3.5 transition-transform"
            :class="{ '-rotate-90': !showCurrentContent }"
            aria-hidden="true"
          />
          <span>{{ t('truth.currentContent') }}</span>
        </button>
        <div v-if="showCurrentContent" class="mt-1.5 rounded-lg bg-botex-950 border border-botex-800 p-2.5 max-h-48 overflow-y-auto">
          <p v-if="currentContentLoading" class="text-xs text-slate-400">{{ t('truth.memory.loading') }}</p>
          <p v-else-if="currentContentError" class="text-xs text-amber-300">{{ t('truth.currentContent.error') }}</p>
          <p v-else-if="currentContentText === ''" class="text-xs text-slate-400 italic">{{ t('truth.currentContent.empty') }}</p>
          <div v-else class="text-xs text-slate-300 leading-relaxed whitespace-pre-wrap max-w-[90ch]">{{ currentContentText }}</div>
        </div>
      </div>
    </div>

    <!-- Sources -->
    <div v-if="proposal.sources.length" class="mb-4 flex flex-wrap items-center gap-1.5">
      <span class="text-xs uppercase tracking-wide text-slate-400 mr-1">{{ t('truth.sources') }}</span>
      <button
        v-for="src in proposal.sources"
        :key="src"
        type="button"
        class="min-h-[44px] lg:min-h-[32px] px-2 py-1 rounded bg-botex-950 border border-botex-800 text-xs font-mono text-cyan-300 hover:border-cyan-700 hover:text-cyan-200 transition focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-500/60"
        :title="t('truth.inspectSource')"
        :aria-label="t('truth.inspectSourceOf').replace('{id}', src)"
        @click="emit('inspect', src)"
      >{{ src }}</button>
    </div>

    <!-- Decision Controls -->
    <div class="space-y-3 pt-2 border-t border-botex-800">
      <div v-if="showRejectConfirm" class="animate-fadeIn">
        <p class="text-xs text-amber-200 bg-amber-950/40 border border-amber-800/50 rounded-lg px-3 py-2">
          {{ proposal.applied ? t('truth.reject.warnApplied') : t('truth.reject.warnPending') }}
        </p>
      </div>
      <div v-if="showAcceptConfirm" class="animate-fadeIn">
        <p class="text-xs text-amber-200 bg-amber-950/40 border border-amber-800/50 rounded-lg px-3 py-2">
          {{ t('truth.accept.warnPending') }}
        </p>
      </div>

      <div class="flex flex-wrap items-center justify-end gap-2">
        <!-- Reject button (two-step) -->
        <button
          v-if="!showRejectConfirm"
          ref="rejectStartBtn"
          type="button"
          :disabled="isSubmitting"
          class="min-h-[44px] lg:min-h-[36px] px-3.5 py-1.5 rounded-lg bg-rose-950/60 hover:bg-rose-900/70 text-rose-200 border border-rose-700/60 text-xs font-medium transition active:scale-95 flex items-center space-x-1 disabled:opacity-50"
          @click="onRejectStart"
        >
          <XCircleIcon class="w-3.5 h-3.5" aria-hidden="true" />
          <span>{{ proposal.applied ? t('truth.reject.remove') : t('truth.reject.label') }}</span>
        </button>
        <template v-else>
          <!-- Armed confirm sits at the LEFT end of the row (mr-auto), physically
               separated from the slot the original button occupied: an accidental
               double-click on the same pixels cannot arm+commit in one gesture. -->
          <button
            ref="rejectConfirmBtn"
            type="button"
            :disabled="isSubmitting"
            :aria-disabled="confirmCooldown || undefined"
            class="mr-auto min-h-[44px] lg:min-h-[36px] px-3.5 py-1.5 rounded-lg bg-rose-600 hover:bg-rose-500 text-white text-xs font-medium transition active:scale-95 flex items-center space-x-1 disabled:opacity-50"
            :class="{ 'opacity-60 cursor-not-allowed': confirmCooldown }"
            @click="onReject"
          >
            <XCircleIcon class="w-3.5 h-3.5" aria-hidden="true" />
            <span>{{ t('truth.reject.confirm') }}</span>
          </button>
          <button
            type="button"
            :disabled="isSubmitting"
            class="min-h-[44px] lg:min-h-[36px] px-3 py-1.5 rounded-lg bg-botex-900 hover:bg-botex-800 border border-botex-700 text-xs font-medium text-slate-200 transition active:scale-95 disabled:opacity-50"
            @click="disarmReject"
          >
            {{ t('truth.cancel') }}
          </button>
        </template>

        <!-- Accept: one-click when already applied (non-mutating "keep");
             two-step when pending, because accepting writes into the vault
             note and decisions are final server-side. -->
        <template v-if="proposal.applied || !showAcceptConfirm">
          <button
            ref="acceptStartBtn"
            type="button"
            :disabled="isSubmitting"
            class="min-h-[44px] lg:min-h-[36px] px-4 py-1.5 rounded-lg bg-emerald-700 hover:bg-emerald-600 text-white text-xs font-semibold transition active:scale-95 flex items-center space-x-1.5 disabled:opacity-50"
            @click="onAccept"
          >
            <CheckCircleIcon class="w-3.5 h-3.5" aria-hidden="true" />
            <span>{{ proposal.applied ? t('truth.accept.keep') : t('truth.accept.apply') }}</span>
          </button>
        </template>
        <template v-else>
          <!-- Same spatial separation as the reject confirm: left end of the row. -->
          <button
            ref="acceptConfirmBtn"
            type="button"
            :disabled="isSubmitting"
            :aria-disabled="confirmCooldown || undefined"
            class="mr-auto min-h-[44px] lg:min-h-[36px] px-4 py-1.5 rounded-lg bg-emerald-700 hover:bg-emerald-600 text-white text-xs font-semibold transition active:scale-95 flex items-center space-x-1.5 disabled:opacity-50"
            :class="{ 'opacity-60 cursor-not-allowed': confirmCooldown }"
            @click="onAcceptConfirm"
          >
            <CheckCircleIcon class="w-3.5 h-3.5" aria-hidden="true" />
            <span>{{ t('truth.accept.confirm') }}</span>
          </button>
          <button
            type="button"
            :disabled="isSubmitting"
            class="min-h-[44px] lg:min-h-[36px] px-3 py-1.5 rounded-lg bg-botex-900 hover:bg-botex-800 border border-botex-700 text-xs font-medium text-slate-200 transition active:scale-95 disabled:opacity-50"
            @click="disarmAccept"
          >
            {{ t('truth.cancel') }}
          </button>
        </template>
      </div>
    </div>
  </article>
</template>

<script setup lang="ts">
import { computed, nextTick, onUnmounted, ref } from 'vue'
import type { MemoryEntry, TruthProposal } from '../../api/types'
import { useI18n } from '../../i18n'
import Badge from '../common/Badge.vue'
import DiffViewer from '../common/DiffViewer.vue'
import {
  Sparkles as SparklesIcon,
  CheckCircle as CheckCircleIcon,
  XCircle as XCircleIcon,
  ChevronDown as ChevronDownIcon
} from 'lucide-vue-next'

const props = defineProps<{
  proposal: TruthProposal
  isSubmitting?: boolean
  focused?: boolean
  memoryLoader?: (memoryId: string) => Promise<MemoryEntry | null>
}>()

const emit = defineEmits<{
  (e: 'decide', proposalId: string, decision: 'accept' | 'reject'): void
  (e: 'inspect', memoryId: string): void
}>()

const { t, locale } = useI18n()

const showRejectConfirm = ref(false)
const showAcceptConfirm = ref(false)

const confidenceKey = computed(() => {
  const c = (props.proposal.confidence || '').trim().toLowerCase()
  if (c === 'high' || c === 'medium' || c === 'low') return c
  return ''
})

const confidenceVariant = computed<'success' | 'warning' | 'danger'>(() => {
  switch (confidenceKey.value) {
    case 'high':
      return 'success'
    case 'medium':
      return 'warning'
    default:
      return 'danger'
  }
})

const createdLabelDegraded = computed(() => {
  const raw = props.proposal.created_at
  return Boolean(raw) && Number.isNaN(new Date(raw).getTime())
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

// --- Inline current-content comparison --------------------------------------
const showCurrentContent = ref(false)
const currentContentLoading = ref(false)
const currentContentError = ref(false)
const currentContentText = ref<string | null>(null)

async function toggleCurrentContent() {
  showCurrentContent.value = !showCurrentContent.value
  if (!showCurrentContent.value || currentContentText.value !== null || currentContentLoading.value) return
  if (!props.memoryLoader) {
    currentContentError.value = true
    return
  }
  currentContentLoading.value = true
  currentContentError.value = false
  const entry = await props.memoryLoader(props.proposal.target_id)
  currentContentLoading.value = false
  if (!entry) {
    // No note at the target yet is a legitimate state for brand-new syntheses;
    // an unreachable/unreadable note is indistinguishable here, so the copy
    // covers both rather than pretending the target is empty.
    currentContentText.value = ''
    return
  }
  currentContentText.value = entry.content || ''
}

// --- Irreversible-decision hardening -----------------------------------------
// Transient disable after arming (so the second half of an accidental
// double-click lands on a disabled or relocated button) plus auto-disarm:
// an armed irreversible action must not linger indefinitely.
const confirmCooldown = ref(false)
let cooldownTimer: ReturnType<typeof setTimeout> | null = null
let disarmTimer: ReturnType<typeof setTimeout> | null = null

function armGuards() {
  confirmCooldown.value = true
  if (cooldownTimer) clearTimeout(cooldownTimer)
  cooldownTimer = setTimeout(() => {
    confirmCooldown.value = false
    cooldownTimer = null
  }, 600)
  if (disarmTimer) clearTimeout(disarmTimer)
  disarmTimer = setTimeout(() => {
    showAcceptConfirm.value = false
    showRejectConfirm.value = false
    disarmTimer = null
  }, 8000)
}

function clearGuards() {
  if (cooldownTimer) {
    clearTimeout(cooldownTimer)
    cooldownTimer = null
  }
  if (disarmTimer) {
    clearTimeout(disarmTimer)
    disarmTimer = null
  }
  confirmCooldown.value = false
}

// Focus must follow the arm/disarm swaps: the armed button unmounts the
// original one, and without intervention focus falls to <body>.
const acceptStartBtn = ref<HTMLButtonElement | null>(null)
const acceptConfirmBtn = ref<HTMLButtonElement | null>(null)
const rejectStartBtn = ref<HTMLButtonElement | null>(null)
const rejectConfirmBtn = ref<HTMLButtonElement | null>(null)

// Reads the ref inside nextTick: the target button only exists after the
// arm/disarm swap renders, so reading .value before that always yields null.
function focusEl(elRef: { value: HTMLButtonElement | null }) {
  nextTick(() => elRef.value?.focus())
}

function disarmAccept() {
  showAcceptConfirm.value = false
  clearGuards()
  focusEl(acceptStartBtn)
}

function disarmReject() {
  showRejectConfirm.value = false
  clearGuards()
  focusEl(rejectStartBtn)
}

onUnmounted(clearGuards)

function onAccept() {
  if (props.proposal.applied) {
    emit('decide', props.proposal.id, 'accept')
    return
  }
  showRejectConfirm.value = false
  showAcceptConfirm.value = true
  armGuards()
  focusEl(acceptConfirmBtn)
}

function onAcceptConfirm() {
  // aria-disabled keeps the button focusable, so the click guard lives here.
  if (confirmCooldown.value) return
  showAcceptConfirm.value = false
  clearGuards()
  emit('decide', props.proposal.id, 'accept')
}

function onRejectStart() {
  showAcceptConfirm.value = false
  showRejectConfirm.value = true
  armGuards()
  focusEl(rejectConfirmBtn)
}

function onReject() {
  if (confirmCooldown.value) return
  showRejectConfirm.value = false
  clearGuards()
  emit('decide', props.proposal.id, 'reject')
}

// Keyboard triage entry points: first press opens the inline confirm,
// second press commits — same two-step semantics as pointer interaction.
defineExpose({
  triggerAccept() {
    if (showAcceptConfirm.value) onAcceptConfirm()
    else onAccept()
  },
  triggerReject() {
    if (showRejectConfirm.value) onReject()
    else onRejectStart()
  }
})
</script>
