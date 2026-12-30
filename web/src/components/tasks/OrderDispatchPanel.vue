<template>
  <!-- Deterministic Triage action for QUEUED / PENDING orders -->
  <div
    v-if="order.status === 'QUEUED' || order.status === 'PENDING'"
    class="space-y-2 rounded-xl border border-botex-800 bg-botex-950/60 p-4"
  >
    <div class="flex flex-wrap items-center justify-between gap-2">
      <span class="font-mono text-xs font-semibold uppercase tracking-wider text-slate-300">
        {{ t('orders.triage.button') }}
      </span>
      <button
        type="button"
        :disabled="triagingOrderId === order.order_id || mutatingOrderId === order.order_id"
        class="inline-flex min-h-[44px] items-center gap-1.5 rounded-lg border border-botex-700 bg-botex-800 px-3 py-1.5 text-xs font-medium text-slate-100 transition hover:bg-botex-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sky-500/60 disabled:opacity-50 lg:min-h-[36px]"
        @click="runOrderTriage(order.order_id)"
      >
        <Loader2Icon v-if="triagingOrderId === order.order_id" class="h-3.5 w-3.5 animate-spin text-cyan-300" aria-hidden="true" />
        <SparklesIcon v-else class="h-3.5 w-3.5 text-cyan-300" aria-hidden="true" />
        <span>{{ triagingOrderId === order.order_id ? t('orders.triage.running') : t('orders.triage.button') }}</span>
      </button>
    </div>
    <p
      v-if="triageErrorByOrder[order.order_id]"
      role="alert"
      class="rounded-lg border border-rose-700/50 bg-rose-950/40 px-3 py-2 font-mono text-xs text-rose-200"
    >
      {{ triageErrorByOrder[order.order_id] }}
    </p>
  </div>

  <!-- Triage outcome survives status transitions (e.g. auto_dispatch -> RUNNING) -->
  <div
    v-if="triageResultByOrder[order.order_id]"
    role="status"
    class="rounded-lg border border-sky-700/40 bg-sky-950/30 px-3 py-2 text-xs text-sky-100"
  >
    <p class="font-mono font-semibold">
      {{
        t('orders.triage.result')
          .replace('{decision}', triageResultByOrder[order.order_id].decision || '—')
          .replace('{bot}', triageResultByOrder[order.order_id].bot_slug || t('orders.triage.unassigned'))
      }}
    </p>
    <p v-if="triageResultByOrder[order.order_id].reason" class="mt-0.5 break-words text-slate-300">
      {{ triageResultByOrder[order.order_id].reason }}
    </p>
  </div>

  <!-- Inline dispatch controls for QUEUED orders -->
  <div v-if="order.status === 'QUEUED'" class="space-y-3 rounded-xl border border-botex-800 bg-botex-950/60 p-4">
    <div class="flex items-center justify-between gap-2 font-mono text-xs text-slate-300">
      <span class="font-semibold uppercase tracking-wider text-cyan-300">{{ t('orders.dispatch.title') }}</span>
      <span
        v-if="dispatchDraft(order).host_id && isHostInventoryLoading(dispatchDraft(order).host_id)"
        class="flex items-center gap-1.5 text-slate-400"
      >
        <Loader2Icon class="h-3 w-3 animate-spin text-cyan-400" aria-hidden="true" />
        <span>{{ t('orders.dispatch.loadingInventory') }}</span>
      </span>
    </div>

    <div class="grid grid-cols-1 items-end gap-3 sm:grid-cols-2 xl:grid-cols-4">
      <div>
        <label :for="`dispatch-host-${order.order_id}`" class="mb-1 block font-mono text-xs text-slate-400">
          {{ t('orders.host') }}
        </label>
        <select
          :id="`dispatch-host-${order.order_id}`"
          :value="dispatchDraft(order).host_id"
          class="min-h-[44px] w-full rounded-lg border border-botex-700 bg-botex-950 px-2.5 py-1.5 font-mono text-base text-slate-100 focus:border-cyan-500 focus:outline-none sm:text-xs lg:min-h-[36px]"
          @change="onDispatchHostSelect(order.order_id, ($event.target as HTMLSelectElement).value)"
        >
          <option value="">
            {{ dispatchHosts.length ? t('orders.dispatch.selectHost') : t('orders.dispatch.noHosts') }}
          </option>
          <option v-for="h in dispatchHosts" :key="h.host_id" :value="h.host_id">
            {{ h.host_id }}
          </option>
        </select>
      </div>

      <div>
        <label :for="`dispatch-ws-${order.order_id}`" class="mb-1 block font-mono text-xs text-slate-400">
          {{ t('orders.workspace') }}
        </label>
        <select
          :id="`dispatch-ws-${order.order_id}`"
          :value="dispatchDraft(order).workspace_id"
          :disabled="!dispatchDraft(order).host_id"
          class="min-h-[44px] w-full rounded-lg border border-botex-700 bg-botex-950 px-2.5 py-1.5 font-mono text-base text-slate-100 focus:border-cyan-500 focus:outline-none disabled:opacity-50 sm:text-xs lg:min-h-[36px]"
          @change="onDispatchFieldChange(order.order_id, 'workspace_id', ($event.target as HTMLSelectElement).value)"
        >
          <option value="">
            {{
              !dispatchDraft(order).host_id || dispatchWorkspacesForHost(dispatchDraft(order).host_id).length
                ? t('orders.dispatch.selectWorkspace')
                : t('orders.dispatch.noWorkspaces')
            }}
          </option>
          <option
            v-for="ws in dispatchWorkspacesForHost(dispatchDraft(order).host_id)"
            :key="ws.workspace_id"
            :value="ws.workspace_id"
          >
            {{ formatDispatchWorkspaceOption(ws) }}
          </option>
        </select>
      </div>

      <div>
        <label :for="`dispatch-harness-${order.order_id}`" class="mb-1 block font-mono text-xs text-slate-400">
          {{ t('orders.harness') }}
        </label>
        <select
          :id="`dispatch-harness-${order.order_id}`"
          :value="dispatchDraft(order).harness_id"
          :disabled="!dispatchDraft(order).host_id"
          class="min-h-[44px] w-full rounded-lg border border-botex-700 bg-botex-950 px-2.5 py-1.5 font-mono text-base text-slate-100 focus:border-cyan-500 focus:outline-none disabled:opacity-50 sm:text-xs lg:min-h-[36px]"
          @change="onDispatchFieldChange(order.order_id, 'harness_id', ($event.target as HTMLSelectElement).value)"
        >
          <option value="">
            {{
              !dispatchDraft(order).host_id || dispatchHarnessesForHost(dispatchDraft(order).host_id).length
                ? t('orders.dispatch.selectHarness')
                : t('orders.dispatch.noHarnesses')
            }}
          </option>
          <option
            v-for="h in dispatchHarnessesForHost(dispatchDraft(order).host_id)"
            :key="h.harness_id"
            :value="h.harness_id"
          >
            {{ formatDispatchHarnessOption(h) }}
          </option>
        </select>
      </div>

      <div>
        <button
          type="button"
          :disabled="!canSubmitDispatch(order)"
          class="flex min-h-[44px] w-full items-center justify-center space-x-1.5 rounded-lg bg-cyan-600 px-3 py-1.5 text-xs font-semibold text-white transition hover:bg-cyan-500 disabled:cursor-not-allowed disabled:opacity-50 lg:min-h-[36px]"
          @click="submitOrderDispatch(order)"
        >
          <Loader2Icon
            v-if="dispatchingOrderId === order.order_id || mutatingOrderId === order.order_id"
            class="h-3.5 w-3.5 animate-spin"
            aria-hidden="true"
          />
          <SendIcon v-else class="h-3.5 w-3.5" aria-hidden="true" />
          <span>
            {{
              dispatchingOrderId === order.order_id
                ? t('orders.dispatch.submitting')
                : t('orders.dispatch.submit')
            }}
          </span>
        </button>
      </div>
    </div>

    <p
      v-if="dispatchErrorByOrder[order.order_id]"
      role="alert"
      class="rounded-lg border border-rose-700/50 bg-rose-950/40 px-2.5 py-1.5 font-mono text-xs text-rose-300"
    >
      {{ apiErrorMessage(dispatchErrorByOrder[order.order_id], t) }}
    </p>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { storeToRefs } from 'pinia'
import {
  Loader2 as Loader2Icon,
  Send as SendIcon,
  Sparkles as SparklesIcon
} from 'lucide-vue-next'
import { apiErrorMessage } from '../../api/errors'
import type {
  HostHarnessInfo,
  HostWorkspace,
  WorkOrderDispatchPayload,
  WorkOrderInfo,
  WorkOrderTriageResponse
} from '../../api/types'
import { useI18n } from '../../i18n'
import { useSwarmStore } from '../../stores/swarm'

const OPAQUE_WS_ID_RE = /^[A-Za-z0-9_-]{1,128}$/

interface DispatchHostOption {
  host_id: string
  healthy: boolean
}

defineProps<{
  order: WorkOrderInfo
}>()

const swarmStore = useSwarmStore()
const { orders, mutatingOrderId, triagingOrderId } = storeToRefs(swarmStore)
const { t } = useI18n()

const triageResultByOrder = ref<Record<string, WorkOrderTriageResponse>>({})
const triageErrorByOrder = ref<Record<string, string>>({})
const dispatchDraftByOrder = ref<Record<string, WorkOrderDispatchPayload>>({})
const dispatchErrorByOrder = ref<Record<string, string>>({})
const dispatchingOrderId = ref<string | null>(null)

async function runOrderTriage(orderId: string): Promise<void> {
  const { [orderId]: _prevErr, ...restErr } = triageErrorByOrder.value
  triageErrorByOrder.value = restErr
  const res = await swarmStore.triageWorkOrder(orderId)
  if (res.ok && res.triage) {
    triageResultByOrder.value = {
      ...triageResultByOrder.value,
      [orderId]: res.triage
    }
  } else if (!res.ok && res.message) {
    triageErrorByOrder.value = {
      ...triageErrorByOrder.value,
      [orderId]: res.message
    }
  }
}

const dispatchHosts = computed<DispatchHostOption[]>(() => {
  const seen = new Map<string, DispatchHostOption>()
  for (const dev of swarmStore.devices) {
    if (!dev.device_id) continue
    const prev = seen.get(dev.device_id)
    if (!prev) {
      seen.set(dev.device_id, { host_id: dev.device_id, healthy: Boolean(dev.healthy) })
    } else if (dev.healthy) {
      prev.healthy = true
    }
  }
  return Array.from(seen.values())
})

function dispatchDraft(order: WorkOrderInfo): WorkOrderDispatchPayload {
  const existing = dispatchDraftByOrder.value[order.order_id]
  if (existing) return existing
  const presetHost =
    order.host_id && dispatchHosts.value.some((h) => h.host_id === order.host_id) ? order.host_id : ''
  return { host_id: presetHost, workspace_id: '', harness_id: '' }
}

function isHostInventoryLoading(hostId: string): boolean {
  if (!hostId) return false
  return swarmStore.loadingWorkspacesHost.has(hostId) || swarmStore.loadingHarnessHost.has(hostId)
}

function dispatchWorkspacesForHost(hostId: string): HostWorkspace[] {
  if (!hostId) return []
  const reported = swarmStore.workspacesByHost[hostId] || []
  const liveWsIds = new Set(
    swarmStore.devices
      .filter((d) => d.device_id === hostId && d.workspace_id && OPAQUE_WS_ID_RE.test(d.workspace_id))
      .map((d) => d.workspace_id)
  )
  const out: HostWorkspace[] = []
  const blockedIds = new Set<string>()
  for (const ws of reported) {
    if (!OPAQUE_WS_ID_RE.test(ws.workspace_id)) continue
    if (ws.state !== 'enrolled') {
      blockedIds.add(ws.workspace_id)
      continue
    }
    if (ws.connected || liveWsIds.has(ws.workspace_id)) {
      out.push(ws)
    }
  }
  for (const wsId of liveWsIds) {
    if (blockedIds.has(wsId) || out.some((w) => w.workspace_id === wsId)) continue
    out.push({
      workspace_id: wsId,
      label: wsId,
      state: 'enrolled',
      connected: true,
      last_seen: ''
    })
  }
  return out
}

function dispatchHarnessesForHost(hostId: string): HostHarnessInfo[] {
  if (!hostId) return []
  return (swarmStore.harnessesByHost[hostId] || []).filter((h) => h.status !== 'offline')
}

function formatDispatchLimitNum(val: number): string {
  return Number.isInteger(val) ? String(val) : val.toFixed(2).replace(/\.?0+$/, '')
}

function formatDispatchWorkspaceOption(ws: HostWorkspace): string {
  const title = ws.label || ws.workspace_id
  return `${title} (${ws.workspace_id})`
}

function formatDispatchHarnessOption(h: HostHarnessInfo): string {
  const lim = h.limits
  if (lim && typeof lim.remaining === 'number' && typeof lim.limit === 'number') {
    const unit = lim.unit && lim.unit !== 'unknown' ? ` ${lim.unit}` : ''
    return `${h.harness_id} (${formatDispatchLimitNum(lim.remaining)}/${formatDispatchLimitNum(lim.limit)}${unit})`
  }
  if (lim && typeof lim.used === 'number' && typeof lim.limit === 'number') {
    const rem = Math.max(0, lim.limit - lim.used)
    const unit = lim.unit && lim.unit !== 'unknown' ? ` ${lim.unit}` : ''
    return `${h.harness_id} (${formatDispatchLimitNum(rem)}/${formatDispatchLimitNum(lim.limit)}${unit})`
  }
  return h.harness_id
}

function syncDefaultHostSelections(orderId: string, hostId: string): void {
  const current = dispatchDraftByOrder.value[orderId]
  if (!current || current.host_id !== hostId) return
  const workspaces = dispatchWorkspacesForHost(hostId)
  const harnesses = dispatchHarnessesForHost(hostId)
  const nextWs =
    current.workspace_id && workspaces.some((w) => w.workspace_id === current.workspace_id)
      ? current.workspace_id
      : workspaces[0]?.workspace_id ?? ''
  const nextHarness =
    current.harness_id && harnesses.some((h) => h.harness_id === current.harness_id)
      ? current.harness_id
      : harnesses[0]?.harness_id ?? ''
  dispatchDraftByOrder.value = {
    ...dispatchDraftByOrder.value,
    [orderId]: { host_id: hostId, workspace_id: nextWs, harness_id: nextHarness }
  }
}

async function onDispatchHostSelect(orderId: string, hostId: string): Promise<void> {
  const { [orderId]: _err, ...restErrors } = dispatchErrorByOrder.value
  dispatchErrorByOrder.value = restErrors
  dispatchDraftByOrder.value = {
    ...dispatchDraftByOrder.value,
    [orderId]: { host_id: hostId, workspace_id: '', harness_id: '' }
  }
  if (!hostId) return
  await Promise.all([swarmStore.fetchHostWorkspaces(hostId), swarmStore.fetchHostHarnesses(hostId)])
  syncDefaultHostSelections(orderId, hostId)
}

function onDispatchFieldChange(
  orderId: string,
  field: 'workspace_id' | 'harness_id',
  value: string
): void {
  const order = orders.value.find((o) => o.order_id === orderId)
  const base = order ? dispatchDraft(order) : { host_id: '', workspace_id: '', harness_id: '' }
  const { [orderId]: _err, ...restErrors } = dispatchErrorByOrder.value
  dispatchErrorByOrder.value = restErrors
  dispatchDraftByOrder.value = {
    ...dispatchDraftByOrder.value,
    [orderId]: { ...base, [field]: value }
  }
}

function canSubmitDispatch(order: WorkOrderInfo): boolean {
  if (order.status !== 'QUEUED') return false
  if (mutatingOrderId.value === order.order_id || dispatchingOrderId.value === order.order_id) return false
  const draft = dispatchDraft(order)
  return Boolean(draft.host_id && draft.workspace_id && draft.harness_id)
}

async function submitOrderDispatch(order: WorkOrderInfo): Promise<void> {
  const draft = dispatchDraft(order)
  if (!draft.host_id || !draft.workspace_id || !draft.harness_id) return
  const { [order.order_id]: _err, ...restErrors } = dispatchErrorByOrder.value
  dispatchErrorByOrder.value = restErrors
  dispatchingOrderId.value = order.order_id
  try {
    const res = await swarmStore.dispatchOrder(order.order_id, {
      host_id: draft.host_id,
      workspace_id: draft.workspace_id,
      harness_id: draft.harness_id
    })
    if (!res.ok) {
      dispatchErrorByOrder.value = {
        ...dispatchErrorByOrder.value,
        [order.order_id]: res.message || t('orders.dispatch.error')
      }
    }
  } finally {
    dispatchingOrderId.value = null
  }
}

watch(
  [orders, dispatchHosts],
  ([orderList, hosts]) => {
    for (const order of orderList) {
      if (order.status !== 'QUEUED') continue
      if (dispatchDraftByOrder.value[order.order_id]) continue
      if (order.host_id && hosts.some((h) => h.host_id === order.host_id)) {
        void onDispatchHostSelect(order.order_id, order.host_id)
      }
    }
  },
  { immediate: true }
)
</script>
