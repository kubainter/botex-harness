<template>
  <div class="space-y-4">
    <div
      v-if="isActive"
      role="status"
      class="flex items-center space-x-3 rounded-lg border border-cyan-800/50 bg-cyan-950/40 p-3"
    >
      <Loader2Icon class="h-4 w-4 shrink-0 animate-spin text-cyan-400" aria-hidden="true" />
      <span class="text-xs text-cyan-200">{{ t('task.running_notice') }}</span>
    </div>

    <!-- Phase / turn / cost / state -->
    <div class="grid grid-cols-2 gap-2 text-center sm:grid-cols-4">
      <div class="min-w-0 rounded-lg border border-botex-800 bg-botex-950 p-2">
        <div class="truncate font-mono text-xs uppercase text-slate-400">{{ t('task.phase') }}</div>
        <div class="truncate text-sm font-bold text-slate-100">{{ task.status }}</div>
      </div>
      <div class="min-w-0 rounded-lg border border-botex-800 bg-botex-950 p-2">
        <div class="truncate font-mono text-xs uppercase text-slate-400">{{ t('progressTurn') }}</div>
        <div class="truncate text-sm font-bold tabular-nums text-slate-100">
          {{ task.progress?.turn ?? '—' }}<span v-if="task.progress?.max_turns" class="text-slate-400">/{{ task.progress.max_turns }}</span>
        </div>
      </div>
      <div class="min-w-0 rounded-lg border border-botex-800 bg-botex-950 p-2">
        <div class="truncate font-mono text-xs uppercase text-slate-400">{{ t('progressCost') }}</div>
        <div class="truncate text-sm font-bold tabular-nums text-slate-100">
          ${{ (task.progress?.cost_usd ?? 0).toFixed(4) }}
        </div>
      </div>
      <div
        class="min-w-0 rounded-lg border p-2"
        :class="task.progress?.waiting_for ? 'border-amber-700/50 bg-amber-950/40' : 'border-botex-800 bg-botex-950'"
      >
        <div class="truncate font-mono text-xs uppercase text-slate-400">{{ t('progressState') }}</div>
        <div class="truncate text-xs font-semibold" :class="task.progress?.waiting_for ? 'text-amber-300' : 'text-slate-300'">
          {{ waitingLabel }}
        </div>
      </div>
    </div>

    <!-- Live events feed -->
    <LiveEventLog
      v-if="isActive || events.length"
      :rows="logRows"
      :dropped="eventMeta.dropped"
      :title="t('taskEventsTitle')"
      :empty-label="t('taskEventsEmpty')"
    />

    <!-- Structured Result -->
    <div v-if="task.result" class="space-y-1.5">
      <span class="block font-mono text-xs font-semibold uppercase text-slate-200">
        {{ t('task.result_title') }}
      </span>
      <div class="max-h-48 overflow-y-auto whitespace-pre-wrap break-words rounded-lg border border-botex-800 bg-botex-950 p-3 text-xs text-slate-200">
        {{ task.result }}
      </div>
    </div>

    <!-- Creator Mode & Temporal Snapshots Telemetry -->
    <div
      v-if="synthesizedPlugins.length > 0 || stagedPluginsList.length > 0 || stepSnapshotsList.length > 0"
      class="space-y-2 rounded-lg border border-botex-800 bg-botex-950 p-3 text-xs"
    >
      <div class="font-semibold text-slate-200">{{ t('task.telemetry.title') }}</div>
      <div v-if="synthesizedPlugins.length > 0" class="flex flex-wrap items-center gap-1.5">
        <span class="text-slate-400">{{ t('task.telemetry.plugins') }}</span>
        <code
          v-for="pl in synthesizedPlugins"
          :key="pl"
          class="rounded border border-sky-500/40 bg-sky-950/60 px-2 py-0.5 text-sky-200"
        >
          {{ pl }}
        </code>
      </div>
      <div v-if="stagedPluginsList.length > 0" class="flex flex-wrap items-center gap-1.5">
        <span class="text-amber-300">{{ t('task.telemetry.staged') }}</span>
        <code
          v-for="st in stagedPluginsList"
          :key="st"
          class="rounded border border-amber-500/40 bg-amber-950/60 px-2 py-0.5 text-amber-200"
        >
          {{ st }}
        </code>
      </div>
      <div v-if="stepSnapshotsList.length > 0" class="flex flex-wrap items-center gap-1.5 tabular-nums">
        <span class="text-emerald-300">{{ t('task.telemetry.snapshots') }}</span>
        <code
          v-for="(snap, idx) in stepSnapshotsList"
          :key="idx"
          class="rounded border border-emerald-500/40 bg-emerald-950/60 px-2 py-0.5 text-emerald-200"
        >
          {{ t('task.telemetry.step') }} #{{ snap.step ?? idx + 1 }}
        </code>
      </div>
    </div>

    <!-- Remote verification and rollback summary -->
    <div
      v-if="hasVerifySummary"
      data-testid="verification-summary"
      class="space-y-3 rounded-lg border border-botex-800 bg-botex-950 p-3 text-xs"
    >
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="font-semibold text-slate-200">{{ t('task.verify.title') }}</div>
        <Badge :variant="verifyStatusVariant">{{ verifyStatusLabel }}</Badge>
      </div>

      <div class="grid grid-cols-2 gap-2">
        <div class="min-w-0 rounded-md border border-botex-800/80 bg-botex-900/50 px-2 py-1.5">
          <div class="truncate font-mono text-[11px] uppercase text-slate-500">
            {{ t('task.verify.duration') }}
          </div>
          <div class="truncate font-mono text-xs tabular-nums text-slate-200">
            {{ verifyDurationLabel }}
          </div>
        </div>
        <div class="min-w-0 rounded-md border border-botex-800/80 bg-botex-900/50 px-2 py-1.5">
          <div class="truncate font-mono text-[11px] uppercase text-slate-500">
            {{ t('task.verify.exit_code') }}
          </div>
          <div class="truncate font-mono text-xs tabular-nums text-slate-200">
            {{ verifyExitCodeLabel }}
          </div>
        </div>
      </div>

      <div class="flex flex-wrap gap-1.5">
        <Badge :variant="verifySummary?.process_reaped === true ? 'success' : 'warning'">
          {{
            verifySummary?.process_reaped === true
              ? t('task.verify.cleanup.confirmed')
              : t('task.verify.cleanup.unconfirmed')
          }}
        </Badge>
        <Badge v-if="verifySummary?.taint_blocked" variant="warning">
          {{ t('task.verify.guard_blocked') }}
        </Badge>
        <Badge v-if="verifySummary?.truncated" variant="info">
          {{ t('task.verify.truncated') }}
        </Badge>
      </div>

      <div v-if="hasRollbackSummary" class="space-y-2 border-t border-botex-800 pt-2">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <Badge
            v-if="hasRollbackStatus"
            :variant="verifySummary?.rollback_ok === true ? 'success' : 'danger'"
          >
            {{
              verifySummary?.rollback_ok === true
                ? t('task.verify.rollback.done')
                : t('task.verify.rollback.failed')
            }}
          </Badge>
          <span v-if="restoredPaths.length" class="text-xs tabular-nums text-slate-400">
            {{ restoredCountLabel }}
          </span>
        </div>
        <div v-if="restoredPaths.length" class="flex flex-wrap gap-1.5">
          <code
            v-for="path in visibleRestoredPaths"
            :key="path"
            class="max-w-full break-words rounded border border-botex-700 bg-botex-900/70 px-2 py-0.5 text-[11px] text-slate-300"
          >
            {{ path }}
          </code>
          <span v-if="hiddenPathCount > 0" class="px-1 py-0.5 text-[11px] tabular-nums text-slate-500">
            {{ hiddenPathCountLabel }}
          </span>
        </div>
      </div>
    </div>

    <!-- Result Data JSON -->
    <div v-if="task.result_data" class="space-y-1.5">
      <span class="block font-mono text-xs font-semibold uppercase text-slate-200">
        {{ t('task.result_data_title') }}
      </span>
      <div class="max-h-56 overflow-auto rounded-lg border border-botex-800 bg-botex-950 p-3 font-mono text-xs text-slate-300">
        <pre class="m-0 whitespace-pre-wrap break-words">{{ JSON.stringify(task.result_data, null, 2) }}</pre>
      </div>
    </div>

    <!-- Cancel Action -->
    <div v-if="isActive" class="pt-2">
      <Button
        variant="danger"
        size="sm"
        class="w-full"
        @click="emit('cancel', task.task_id)"
      >
        {{ t('abortTask') }}
      </Button>
    </div>

    <!-- Retry / Clone (terminal states) -->
    <div v-else-if="task.request?.task" class="pt-2">
      <Button
        variant="secondary"
        size="sm"
        class="w-full"
        @click="emit('retry', task)"
      >
        {{ t('retryTask') }}
      </Button>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, watch } from 'vue'
import { storeToRefs } from 'pinia'
import type { TaskDetail, TaskEvent, VerifySummary } from '../../api/types'
import { useI18n } from '../../i18n'
import { useTasksStore } from '../../stores/tasks'
import { wsManager } from '../../api/ws'
import Badge from '../common/Badge.vue'
import Button from '../common/Button.vue'
import LiveEventLog from './LiveEventLog.vue'
import { eventKindColor } from './statusMaps'
import { Loader2 as Loader2Icon } from 'lucide-vue-next'

interface LogRow {
  key: string | number
  time: string
  kind: string
  color: string
  message: string
}

const props = defineProps<{
  task: TaskDetail
}>()

const emit = defineEmits<{
  (e: 'cancel', taskId: string): void
  (e: 'retry', task: TaskDetail): void
}>()

const { t, tc } = useI18n()
const tasksStore = useTasksStore()
const { taskEvents, taskEventMeta } = storeToRefs(tasksStore)

const isActive = computed(() => props.task.status === 'RUNNING' || props.task.status === 'QUEUED')

const inFlight = computed<Record<string, any>>(() => props.task.result_data?.in_flight_state || {})
const synthesizedPlugins = computed<string[]>(() => {
  const tp = inFlight.value.task_plugins || props.task.result_data?.task_plugins
  if (Array.isArray(tp)) return tp.map((x: any) => (typeof x === 'string' ? x : x?.name || JSON.stringify(x)))
  if (tp && typeof tp === 'object') return Object.keys(tp)
  return []
})
const stagedPluginsList = computed<string[]>(() => {
  const sp = inFlight.value.staged_plugins || props.task.result_data?.staged_plugins
  if (Array.isArray(sp)) return sp.map((x: any) => (typeof x === 'string' ? x : x?.name || JSON.stringify(x)))
  return []
})
const stepSnapshotsList = computed<any[]>(() => {
  const ss = inFlight.value.step_snapshots || props.task.result_data?.step_snapshots
  if (Array.isArray(ss)) return ss
  if (ss && typeof ss === 'object') {
    return Object.entries(ss).map(([step, snap]) => ({ ...(snap !== null && typeof snap === 'object' ? snap : { id: snap }), step }))
  }
  return []
})

const verifySummary = computed<VerifySummary | null>(() => {
  const raw = props.task.result_data?.verify_summary
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  return raw
})
const hasVerifySummary = computed(() => Object.keys(verifySummary.value || {}).length > 0)

type VerifyBadgeVariant = 'success' | 'warning' | 'danger' | 'info' | 'default'
const VERIFY_STATUS_VARIANTS: Record<string, VerifyBadgeVariant> = {
  passed: 'success',
  failed: 'danger',
  timeout: 'warning',
  blocked: 'warning',
  cancelled: 'danger',
  error: 'danger'
}
const VERIFY_STATUS_KEYS = new Set(Object.keys(VERIFY_STATUS_VARIANTS))
const verifyStatusKey = computed(() => {
  const raw = verifySummary.value?.status
  const normalized = typeof raw === 'string' ? raw.trim().toLowerCase() : ''
  return VERIFY_STATUS_KEYS.has(normalized) ? normalized : 'unknown'
})
const verifyStatusVariant = computed<VerifyBadgeVariant>(
  () => VERIFY_STATUS_VARIANTS[verifyStatusKey.value] || 'default'
)
const verifyStatusLabel = computed(() => t(`task.verify.status.${verifyStatusKey.value}`))
const verifyDurationLabel = computed(() => formatDurationMs(verifySummary.value?.duration_ms))
const verifyExitCodeLabel = computed(() => {
  const code = verifySummary.value?.exit_code
  return typeof code === 'number' && Number.isInteger(code) ? String(code) : '—'
})
const restoredPaths = computed<string[]>(() => {
  const paths = verifySummary.value?.restored_paths
  if (!Array.isArray(paths)) return []
  const out: string[] = []
  for (const item of paths) {
    if (typeof item !== 'string') continue
    const clean = item.trim()
    if (!clean || out.includes(clean)) continue
    out.push(clean)
    if (out.length >= 20) break
  }
  return out
})
const visibleRestoredPaths = computed(() => restoredPaths.value.slice(0, 6))
const hiddenPathCount = computed(() => Math.max(0, restoredPaths.value.length - visibleRestoredPaths.value.length))
const restoredCountLabel = computed(() => tc('task.verify.restored_files', restoredPaths.value.length))
const hiddenPathCountLabel = computed(() => tc('task.verify.more_paths', hiddenPathCount.value))
const hasRollbackStatus = computed(() => typeof verifySummary.value?.rollback_ok === 'boolean')
const hasRollbackSummary = computed(() => hasRollbackStatus.value || restoredPaths.value.length > 0)

let unsubscribe: (() => void) | null = null

const events = computed<TaskEvent[]>(() => taskEvents.value.get(props.task.task_id) || [])
const eventMeta = computed(
  () =>
    taskEventMeta.value.get(props.task.task_id) || {
      minSeq: null,
      dropped: 0,
      lastSeq: null
    }
)
const visibleEvents = computed(() => events.value.slice(-200))
const logRows = computed<LogRow[]>(() =>
  visibleEvents.value.map((ev) => ({
    key: ev.seq,
    time: formatTs(ev.ts),
    kind: ev.kind,
    color: eventKindColor(ev.kind),
    message: describe(ev)
  }))
)

const WAITING_KEYS: Record<string, string> = {
  approval: 'waitingApproval',
  retry: 'waitingRetry',
  input: 'waitingInput',
  model: 'waitingModel'
}
const waitingLabel = computed(() => {
  const waiting = props.task.progress?.waiting_for
  if (waiting) return t(WAITING_KEYS[waiting] || waiting)
  return isActive.value ? t('task.state.working') : '—'
})

function describe(ev: TaskEvent): string {
  const d = (ev.data || {}) as Record<string, any>
  switch (ev.kind) {
    case 'tool_call':
      return `${d.tool ?? '?'} ${d.ok ? 'ok' : 'FAILED'}`
    case 'retry_wait':
      return `${d.delay_s ?? '?'}s — ${d.error ?? ''}`
    case 'usage':
      return `turn ${d.turn ?? '?'}/${d.max_turns ?? '?'} $${Number(d.cost_usd ?? 0).toFixed(4)}`
    case 'devin_update':
      return [d.update_kind, d.title, d.status].filter(Boolean).join(' · ')
    case 'provider_resolved':
      return `${d.provider ?? ''} → ${(d.candidates || []).join(', ')}`
    case 'attempt_start':
      return `${d.model ?? ''} (${d.attempt_index ?? '?'}/${d.attempt_count ?? '?'})`
    case 'attempt_end':
      return `${d.model ?? ''} ${d.status ?? ''} ${d.failure_kind ?? ''}`
    case 'task_state':
      return `${d.state ?? ''}`
    case 'contract_gate':
      return `${d.ok ? 'ok' : 'FAILED'} ${d.missing ?? ''}`
    case 'waiting_for_input':
      return `idle ${d.idle_s ?? '?'}s`
    case 'no_progress':
      return `turn ${d.turn ?? '?'}`
    case 'error':
      return `${d.message ?? d.error ?? ''}`
    default:
      return Object.entries(d)
        .map(([k, v]) => `${k}=${typeof v === 'object' ? JSON.stringify(v) : v}`)
        .join(' ')
        .slice(0, 280)
  }
}

function formatDurationMs(value: number | null | undefined): string {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) return '—'
  if (value < 1000) return `${Math.round(value)} ms`
  const seconds = value / 1000
  return `${seconds < 10 ? seconds.toFixed(1) : Math.round(seconds)} s`
}

function formatTs(ts: number): string {
  try {
    return new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })
  } catch {
    return ''
  }
}

function subscribe(taskId: string) {
  unsubscribe?.()
  unsubscribe = null
  if (!taskId) return
  tasksStore.loadTaskEvents(taskId).catch(() => {})
  unsubscribe = wsManager.subscribeTask(taskId, (ev) => tasksStore.handleTaskEvent(taskId, ev))
}

watch(() => props.task.task_id, (id) => subscribe(id), { immediate: true })
onBeforeUnmount(() => unsubscribe?.())
</script>
