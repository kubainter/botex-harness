<template>
  <form class="flex shrink-0 items-center gap-2" @submit.prevent="onQuickAdd">
    <input
      :value="quickText"
      type="text"
      :aria-label="t('backlog.quick_add.label')"
      :placeholder="t('backlog.quick_add.placeholder')"
      :disabled="mutatingId === '__create__'"
      class="min-h-[44px] min-w-0 flex-1 rounded-lg border border-botex-700 bg-botex-950 px-3 py-1.5 text-base text-slate-100 placeholder:text-slate-400 focus:border-sky-400 focus:outline-none disabled:opacity-50 sm:text-xs lg:min-h-[36px]"
      @input="emit('update:quickText', ($event.target as HTMLInputElement).value)"
    />
    <button
      type="submit"
      :disabled="!quickText.trim() || mutatingId === '__create__'"
      class="inline-flex min-h-[44px] shrink-0 items-center gap-1.5 rounded-lg border border-botex-700 bg-botex-800 px-3 py-1.5 text-xs font-medium text-slate-100 transition hover:bg-botex-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sky-500/60 disabled:opacity-50 lg:min-h-[36px]"
    >
      <Loader2Icon v-if="mutatingId === '__create__'" class="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
      <PlusIcon v-else class="h-3.5 w-3.5 text-sky-300" aria-hidden="true" />
      <span>{{ t('backlog.quick_add.submit') }}</span>
    </button>
  </form>

  <div
    class="flex shrink-0 overflow-x-auto rounded-lg border border-botex-700 bg-botex-900"
    role="group"
    :aria-label="t('backlog.filter.label')"
  >
    <button
      v-for="option in backlogFilterOptions"
      :key="option.value"
      type="button"
      :aria-pressed="statusFilter === option.value"
      :class="pillClass(statusFilter === option.value)"
      @click="emit('update:statusFilter', option.value)"
    >
      {{ t(option.labelKey) }}
    </button>
  </div>

  <div class="min-h-0 flex-1 overflow-y-auto" :aria-busy="loading ? 'true' : 'false'">
    <div v-if="loading && !filteredItems.length" class="space-y-2" aria-hidden="true">
      <div
        v-for="idx in 3"
        :key="idx"
        class="flex animate-pulse items-center justify-between rounded-lg border border-botex-800 bg-botex-900/60 p-3"
      >
        <div class="space-y-2">
          <div class="h-4 w-44 rounded bg-botex-800"></div>
          <div class="h-3 w-28 rounded bg-botex-800/70"></div>
        </div>
        <div class="h-5 w-16 rounded bg-botex-800"></div>
      </div>
    </div>

    <div
      v-else-if="!filteredItems.length"
      class="rounded-xl border border-botex-800 bg-botex-900/50 p-6 text-center"
    >
      <p class="text-xs leading-relaxed text-slate-300">
        {{ items.length > 0 ? t('backlog.empty.filter') : t('backlog.empty') }}
      </p>
    </div>

    <ul v-else class="space-y-1.5">
      <li v-for="item in filteredItems" :key="item.item_id">
        <button
          type="button"
          :aria-current="item.item_id === selectedId ? 'true' : undefined"
          :class="rowClass(item.item_id === selectedId)"
          @click="emit('select', item.item_id)"
        >
          <span class="flex items-start justify-between gap-2">
            <span class="line-clamp-2 min-w-0 flex-1 text-xs font-medium leading-snug text-slate-100">
              {{ item.transcript_masked || item.item_id }}
            </span>
            <Badge :variant="backlogBadgeVariant(item.status)" class="shrink-0">
              <span class="inline-flex items-center gap-1">
                <component :is="backlogStatusIcon(item.status)" class="h-3 w-3" aria-hidden="true" />
                <span>{{ statusLabel(item.status) }}</span>
              </span>
            </Badge>
          </span>
          <span class="mt-1.5 flex items-center justify-between gap-2 font-mono text-[11px] text-slate-400 tabular-nums">
            <span class="min-w-0 truncate">
              {{ [item.repo_hint, item.workspace_id].filter(Boolean).join(' · ') || item.item_id }}
            </span>
            <span class="shrink-0">{{ formatIsoTime(item.created_at, lang) }}</span>
          </span>
        </button>
      </li>
    </ul>
  </div>
</template>

<script lang="ts">
import {
  CheckCircle2 as CheckCircle2Icon,
  Clock as ClockIcon,
  PauseCircle as PauseCircleIcon,
  XCircle as XCircleIcon
} from 'lucide-vue-next'
import type { BacklogItem, BacklogStatus } from '../../api/types'
import type { BadgeVariant } from './statusMaps'

export type BacklogFilter = BacklogStatus | 'all'

export function parseBacklogPayload(item: BacklogItem): Record<string, unknown> {
  if (item.parsed_work_order && typeof item.parsed_work_order === 'object') {
    return item.parsed_work_order
  }
  const raw = item.parsed_work_order_json
  if (raw && typeof raw === 'object') return raw
  if (typeof raw === 'string' && raw.trim()) {
    try {
      const parsed = JSON.parse(raw)
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        return parsed as Record<string, unknown>
      }
    } catch {
      return {}
    }
  }
  return {}
}

export function backlogBadgeVariant(status: string): BadgeVariant {
  if (status === 'dispatched') return 'success'
  if (status === 'pending') return 'warning'
  if (status === 'deferred') return 'info'
  return 'default'
}

export function backlogStatusIcon(status: string) {
  if (status === 'dispatched') return CheckCircle2Icon
  if (status === 'pending') return ClockIcon
  if (status === 'deferred') return PauseCircleIcon
  return XCircleIcon
}

export function backlogStatusLabel(status: string, t: (key: string) => string): string {
  const key = `backlog.status.${status}`
  const translated = t(key)
  return translated === key ? status : translated
}

export function formatIsoTime(raw?: string | null, lang = 'en'): string {
  if (!raw) return '—'
  const d = new Date(raw)
  if (Number.isNaN(d.getTime())) return raw
  const sameDay = d.toDateString() === new Date().toDateString()
  return d.toLocaleString(
    lang === 'pl' ? 'pl-PL' : 'en-US',
    sameDay
      ? { hour: '2-digit', minute: '2-digit' }
      : { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }
  )
}
</script>

<script setup lang="ts">
import { computed } from 'vue'
import { Loader2 as Loader2Icon, Plus as PlusIcon } from 'lucide-vue-next'
import { useI18n } from '../../i18n'
import Badge from '../common/Badge.vue'

const props = defineProps<{
  items: BacklogItem[]
  statusFilter: BacklogFilter
  selectedId: string
  loading: boolean
  mutatingId: string | null
  quickText: string
}>()

const emit = defineEmits<{
  'update:statusFilter': [value: BacklogFilter]
  'update:quickText': [value: string]
  'submit-quick-add': []
  select: [itemId: string]
}>()

const { t, lang } = useI18n()

const backlogFilterOptions: ReadonlyArray<{ value: BacklogFilter; labelKey: string }> = [
  { value: 'pending', labelKey: 'backlog.filter.pending' },
  { value: 'all', labelKey: 'backlog.filter.all' },
  { value: 'dispatched', labelKey: 'backlog.filter.dispatched' },
  { value: 'deferred', labelKey: 'backlog.filter.deferred' },
  { value: 'dismissed', labelKey: 'backlog.filter.dismissed' }
]

const filteredItems = computed(() => {
  if (props.statusFilter === 'all') return props.items
  return props.items.filter((item) => item.status === props.statusFilter)
})

function statusLabel(status: string): string {
  return backlogStatusLabel(status, t)
}

function onQuickAdd(): void {
  if (!props.quickText.trim()) return
  emit('submit-quick-add')
}

function pillClass(active: boolean): string[] {
  return [
    'min-h-[44px] shrink-0 px-3 py-1.5 text-xs font-medium transition lg:min-h-[36px]',
    active ? 'bg-botex-800 text-sky-300' : 'text-slate-300 hover:text-white'
  ]
}

function rowClass(selected: boolean): string[] {
  return [
    'w-full min-h-[44px] rounded-lg border px-3 py-2 text-left transition',
    selected ? 'border-cyan-500 bg-botex-800/70' : 'border-transparent hover:border-botex-700 hover:bg-botex-900'
  ]
}
</script>
