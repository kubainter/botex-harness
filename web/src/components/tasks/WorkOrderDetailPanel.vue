<template>
  <div>
    <!-- Sticky execution header (full-bleed inside the inspector's scroll area) -->
    <div class="sticky top-0 z-10 space-y-3 border-b border-botex-800 bg-botex-900 px-5 py-4">
      <div class="min-w-0 space-y-1">
        <div class="flex flex-wrap items-center gap-2">
          <h3 class="min-w-0 break-words font-mono text-sm font-bold text-slate-100">{{ order.order_id }}</h3>
          <Badge :variant="orderBadgeVariant(order.status)">{{ order.status }}</Badge>
          <Badge v-if="order.verification_pending && !terminal" variant="info">
            {{ t('orders.verificationPending') }}
          </Badge>
        </div>
        <p v-if="order.status_reason" class="break-words font-mono text-xs text-amber-300">
          {{ t('orders.reason') }}: {{ order.status_reason }}
        </p>
      </div>

      <dl class="grid grid-cols-2 gap-x-4 gap-y-2 font-mono text-xs sm:grid-cols-3">
        <div v-for="field in metaFields" :key="field.label" class="min-w-0">
          <dt class="truncate text-slate-400">{{ field.label }}</dt>
          <dd class="break-words text-slate-100">{{ field.value }}</dd>
        </div>
      </dl>

      <div class="flex flex-wrap items-center gap-2 border-t border-botex-800 pt-3">
        <Button
          v-if="order.status === 'RUNNING'"
          variant="amber"
          size="sm"
          :disabled="busy"
          @click="emit('pause', order)"
        >
          <PauseIcon class="h-3.5 w-3.5" aria-hidden="true" />
          <span class="ml-1.5">{{ t('orders.pause') }}</span>
        </Button>
        <Button
          v-if="order.status === 'PAUSED'"
          variant="success"
          size="sm"
          :disabled="busy"
          @click="emit('resume', order)"
        >
          <PlayIcon class="h-3.5 w-3.5" aria-hidden="true" />
          <span class="ml-1.5">{{ t('orders.resume') }}</span>
        </Button>
        <Button
          v-if="!terminal"
          variant="secondary"
          size="sm"
          :disabled="busy"
          @click="emit('fence', order)"
        >
          <FenceIcon class="h-3.5 w-3.5" aria-hidden="true" />
          <span class="ml-1.5">{{ t('orders.fence') }}</span>
        </Button>
        <Button
          v-if="!terminal"
          variant="danger"
          size="sm"
          :disabled="busy"
          @click="emit('cancel', order)"
        >
          <BanIcon class="h-3.5 w-3.5" aria-hidden="true" />
          <span class="ml-1.5">{{ t('orders.cancel') }}</span>
        </Button>
        <span v-if="terminal" class="text-xs text-slate-400">{{ t('orders.lifecycle.finished') }}</span>
      </div>
    </div>

    <div class="space-y-4 p-5">
      <!-- Inline dispatch for queued orders; the view owns the host inventory. -->
      <slot name="dispatch" :order="order" />

      <!-- Live lifecycle events -->
      <LiveEventLog
        :rows="logRows"
        :dropped="eventMeta.dropped"
        :title="t('orders.events.title')"
        :empty-label="t('orders.events.empty')"
      />
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { storeToRefs } from 'pinia'
import type { WorkOrderEvent, WorkOrderInfo } from '../../api/types'
import { useI18n } from '../../i18n'
import { useSwarmStore } from '../../stores/swarm'
import Button from '../common/Button.vue'
import Badge from '../common/Badge.vue'
import LiveEventLog from './LiveEventLog.vue'
import { eventKindColor, isTerminalOrder, orderBadgeVariant } from './statusMaps'
import { Ban as BanIcon, Fence as FenceIcon, Pause as PauseIcon, Play as PlayIcon } from 'lucide-vue-next'

interface LogRow {
  key: string | number
  time: string
  kind: string
  color: string
  message: string
}

// Identifiers only: anything that is not an opaque id is hidden, never rendered.
const OPAQUE_ID_RE = /^[A-Za-z0-9_-]{1,128}$/

const props = withDefaults(
  defineProps<{
    order: WorkOrderInfo
    busy?: boolean
  }>(),
  { busy: false }
)

const emit = defineEmits<{
  (e: 'pause', order: WorkOrderInfo): void
  (e: 'resume', order: WorkOrderInfo): void
  (e: 'cancel', order: WorkOrderInfo): void
  (e: 'fence', order: WorkOrderInfo): void
}>()

const { t } = useI18n()
const swarmStore = useSwarmStore()
const { orderEventsById, orderEventMetaById } = storeToRefs(swarmStore)

const terminal = computed(() => isTerminalOrder(props.order.status))

function opaqueId(value: unknown): string {
  const text = typeof value === 'string' ? value.trim() : ''
  return OPAQUE_ID_RE.test(text) ? text : '—'
}

// CostLedger units are strictly separated — each present unit is shown, never summed.
function formatBudget(order: WorkOrderInfo): string {
  const b = order.budget
  if (!b) return '—'
  const parts: string[] = []
  if (b.usd > 0) parts.push(`$${b.usd.toFixed(4)}`)
  if (b.acu > 0) parts.push(`${b.acu} ACU`)
  if (b.quota_units > 0) parts.push(`${b.quota_units} quota`)
  if (b.turns > 0) parts.push(`${b.turns} ${t('orders.turns')}`)
  return parts.join(' · ') || '—'
}

function formatTime(value: unknown): string {
  if (typeof value !== 'string' || !value) return '—'
  const ms = Date.parse(value)
  if (Number.isNaN(ms)) return '—'
  return new Date(ms).toLocaleString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })
}

const metaFields = computed(() => {
  const o = props.order
  const fencingToken =
    typeof o.fencing_token === 'number' || typeof o.fencing_token === 'string' ? String(o.fencing_token) : '—'
  const fields = [
    { label: t('orders.bot'), value: opaqueId(o.bot_slug) },
    { label: t('orders.host'), value: opaqueId(o.host_id) },
    { label: t('orders.workspace'), value: opaqueId(o.workspace_id) },
    { label: t('orders.harness'), value: opaqueId(o.harness_id) },
    { label: t('orders.epoch'), value: String(o.epoch ?? '—') },
    { label: t('orders.fencing_token'), value: fencingToken },
    { label: t('orders.pid'), value: typeof o.pid === 'number' ? String(o.pid) : '—' },
    { label: t('orders.cost'), value: formatBudget(o) },
    { label: t('orders.created'), value: formatTime(o.created_at) },
    { label: t('orders.updated'), value: formatTime(o.updated_at) }
  ]
  if (o.last_event_kind) {
    fields.push({
      label: t('orders.lastEvent'),
      value: `${String(o.last_event_kind).slice(0, 64)} · ${formatTime(o.last_event_ts)}`
    })
  }
  return fields
})

const events = computed<WorkOrderEvent[]>(() => orderEventsById.value.get(props.order.order_id) || [])
const eventMeta = computed(
  () => orderEventMetaById.value.get(props.order.order_id) || { minSeq: null, maxSeq: null, dropped: 0 }
)

function eventColor(ev: WorkOrderEvent): string {
  if (ev.kind === 'exited') {
    const returncode = (ev.data as { returncode?: unknown } | undefined)?.returncode
    return returncode === 0 ? 'text-emerald-300' : 'text-rose-300'
  }
  return eventKindColor(ev.kind)
}

function describeEvent(ev: WorkOrderEvent): string {
  const data = ev.data || {}
  const entries = Object.entries(data)
  if (!entries.length) return ''
  const flat = entries.every(([, v]) => v === null || ['string', 'number', 'boolean'].includes(typeof v))
  if (!flat) return JSON.stringify(data, null, 2)
  return entries.map(([k, v]) => `${k}=${v === null ? 'null' : String(v)}`).join(' · ')
}

const logRows = computed<LogRow[]>(() =>
  // Unsequenced frames have no stable id: the index keeps their list keys unique.
  events.value.map((ev, index) => ({
    key: ev.seq ?? `u${index}`,
    time: formatTime(ev.ts),
    kind: ev.kind || '—',
    color: eventColor(ev),
    message: describeEvent(ev)
  }))
)
</script>
