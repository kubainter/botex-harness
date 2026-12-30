<template>
  <div class="rounded-xl border border-botex-700 bg-botex-900 p-4 shadow-lg transition-all hover:border-slate-600">
    <!-- Header -->
    <div class="flex flex-wrap items-center justify-between gap-2 mb-3">
      <div class="flex min-w-0 items-center space-x-2.5">
        <div :class="['p-2 rounded-lg shrink-0', riskIconBg]" aria-hidden="true">
          <ShieldAlertIcon v-if="isHighRisk" class="w-4 h-4 text-rose-300" />
          <AlertTriangleIcon v-else-if="isMutation" class="w-4 h-4 text-amber-300" />
          <ShieldCheckIcon v-else class="w-4 h-4 text-emerald-300" />
        </div>
        <div class="min-w-0">
          <div class="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
            <span class="text-sm font-semibold text-slate-100 font-mono break-words">{{ action.tool_name }}</span>
            <Badge :variant="riskBadgeVariant">{{ riskLabel }}</Badge>
          </div>
          <p class="text-xs text-slate-300 mt-0.5 break-words">
            ID: <span class="font-mono text-slate-200 break-words">{{ action.action_id }}</span>
            <span v-if="action.task_id" class="ml-2">{{ t('approval.task') }} <span class="font-mono text-slate-200 break-words">{{ action.task_id }}</span></span>
          </p>
        </div>
      </div>

      <!-- Expand / Quick View Button -->
      <button
        v-if="!compact"
        type="button"
        class="min-h-[44px] lg:min-h-[36px] inline-flex items-center text-xs text-cyan-300 hover:text-cyan-200 underline underline-offset-2"
        @click="$emit('inspect', action)"
      >
        {{ t('approvalInspect') }}
      </button>
    </div>

    <!-- Params / Description -->
    <div v-if="action.description" class="mb-3 text-xs text-slate-200 bg-botex-950 p-2.5 rounded-lg border border-botex-800">
      {{ action.description }}
    </div>

    <!-- Patch diff or bounded canonical preview -->
    <div class="mb-4">
      <DiffViewer
        v-if="patchPreview"
        :diff="patchPreview"
        :title="`Patch Preview (${action.params?.path || action.params?.file_path || 'file'})`"
      />
      <div v-else-if="plainPreview" class="rounded-lg bg-botex-950 border border-botex-800 p-3 font-mono text-xs text-slate-200 overflow-y-auto max-h-36">
        <pre class="m-0 whitespace-pre-wrap break-words">{{ plainPreview }}</pre>
      </div>
      <div v-else-if="action.params?.command" class="rounded-lg bg-botex-950 border border-botex-800 p-3 font-mono text-xs text-cyan-300 min-w-0 max-w-full">
        <span class="text-slate-400 mr-2">$</span><span class="min-w-0 max-w-full whitespace-pre-wrap break-words">{{ action.params.command }}</span>
      </div>
      <div v-else class="rounded-lg bg-botex-950 border border-botex-800 p-2 text-xs font-mono text-slate-300 overflow-x-auto max-h-36">
        <pre class="m-0 whitespace-pre-wrap break-words">{{ JSON.stringify(action.params, null, 2) }}</pre>
      </div>
    </div>

    <!-- Decision Controls -->
    <div class="space-y-3 pt-2 border-t border-botex-800">
      <!-- Optional Rejection Reason -->
      <div v-if="showRejectInput" class="animate-fadeIn">
        <label :for="`reject-reason-${action.action_id}`" class="block text-xs font-medium text-slate-200 mb-1">
          {{ locale === 'pl' ? 'Powód odrzucenia (wskazówka dla modelu):' : 'Rejection reason (model feedback):' }}
        </label>
        <input
          :id="`reject-reason-${action.action_id}`"
          v-model="rejectionReason"
          type="text"
          :placeholder="locale === 'pl' ? 'np. Nie zmieniaj testów, popraw logikę biznesową' : 'e.g. Do not modify tests, fix the logic instead'"
          class="w-full bg-botex-950 border border-rose-500/50 rounded-lg px-3 py-2 text-base sm:text-xs text-slate-100 placeholder-slate-400 focus:outline-none focus:ring-1 focus:ring-rose-500"
        />
      </div>

      <div class="flex flex-wrap items-center justify-between gap-3">
        <!-- Remember session checkbox -->
        <label class="inline-flex items-center space-x-2 text-xs text-slate-300 select-none cursor-pointer min-h-[44px]">
          <input
            v-model="rememberSession"
            type="checkbox"
            class="w-5 h-5 shrink-0 rounded bg-botex-950 border-botex-700 text-brand-blue focus:ring-0 focus:ring-offset-0"
          />
          <span>{{ t('rememberSession') }}</span>
        </label>

        <!-- Action buttons -->
        <div class="flex items-center space-x-2">
          <!-- Reject button -->
          <button
            v-if="!showRejectInput"
            type="button"
            :disabled="isDeciding"
            class="min-h-[44px] lg:min-h-[36px] px-3.5 py-1.5 rounded-lg bg-rose-950/60 hover:bg-rose-900/70 text-rose-200 border border-rose-700/60 text-xs font-medium transition active:scale-95 flex items-center space-x-1"
            @click="showRejectInput = true"
          >
            <XCircleIcon class="w-3.5 h-3.5" aria-hidden="true" />
            <span>{{ t('rejectAction') }}</span>
          </button>
          <button
            v-else
            type="button"
            :disabled="isDeciding"
            class="min-h-[44px] lg:min-h-[36px] px-3.5 py-1.5 rounded-lg bg-rose-600 hover:bg-rose-500 text-white text-xs font-medium transition active:scale-95 flex items-center space-x-1"
            @click="handleDecision(false)"
          >
            <XCircleIcon class="w-3.5 h-3.5" aria-hidden="true" />
            <span>{{ t('confirmReject') }}</span>
          </button>

          <!-- Approve button -->
          <button
            type="button"
            :disabled="isDeciding"
            class="min-h-[44px] lg:min-h-[36px] px-4 py-1.5 rounded-lg bg-emerald-700 hover:bg-emerald-600 text-white text-xs font-semibold transition active:scale-95 flex items-center space-x-1.5"
            @click="handleDecision(true)"
          >
            <CheckCircleIcon class="w-3.5 h-3.5" aria-hidden="true" />
            <span>{{ t('approveAction') }}</span>
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import type { PendingAction } from '../../api/types'
import { useI18n } from '../../i18n'
import Badge from '../common/Badge.vue'
import DiffViewer from '../common/DiffViewer.vue'
import { patchPreviewForAction, plainPreviewForAction } from '../../utils/approvalPreview'
import { normalizeApprovalRisk } from '../../utils/approvalRisk'
import {
  ShieldAlert as ShieldAlertIcon,
  AlertTriangle as AlertTriangleIcon,
  ShieldCheck as ShieldCheckIcon,
  CheckCircle as CheckCircleIcon,
  XCircle as XCircleIcon
} from 'lucide-vue-next'

const props = withDefaults(
  defineProps<{
    action: PendingAction
    compact?: boolean
  }>(),
  {
    compact: false
  }
)

const emit = defineEmits<{
  (e: 'decide', actionId: string, approved: boolean, reason: string, remember: boolean): void
  (e: 'inspect', action: PendingAction): void
}>()

const { locale, t } = useI18n()

const rememberSession = ref(false)
const showRejectInput = ref(false)
const rejectionReason = ref('')
const isDeciding = ref(false)

const patchPreview = computed(() => patchPreviewForAction(props.action))
const plainPreview = computed(() => plainPreviewForAction(props.action))
const riskInfo = computed(() => normalizeApprovalRisk(props.action.risk_level))
const isHighRisk = computed(() => riskInfo.value.level === 'high')
const isMutation = computed(() => riskInfo.value.level === 'medium')
const riskLabel = computed(() => {
  const key = isHighRisk.value
    ? 'approvalRiskHigh'
    : isMutation.value
      ? 'approvalRiskMedium'
      : 'approvalRiskLow'
  const base = t(key)
  return riskInfo.value.inferred ? `${base} · ${t('approvalRiskInferred')}` : base
})

const riskIconBg = computed(() => {
  if (isHighRisk.value) return 'bg-rose-950/60 border border-rose-800/60'
  if (isMutation.value) return 'bg-amber-950/60 border border-amber-800/60'
  return 'bg-emerald-950/60 border border-emerald-800/60'
})

const riskBadgeVariant = computed(() => {
  if (isHighRisk.value) return 'danger'
  if (isMutation.value) return 'warning'
  return 'success'
})

function handleDecision(approved: boolean) {
  isDeciding.value = true
  emit('decide', props.action.action_id, approved, rejectionReason.value, rememberSession.value)
}
</script>
