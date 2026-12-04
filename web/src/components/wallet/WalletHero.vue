<template>
  <section class="rounded-2xl border border-cyan-500/20 bg-botex-900 p-4 sm:p-5 shadow-sm space-y-4" aria-live="polite">
    <div class="flex flex-col gap-4 lg:flex-row lg:items-end lg:justify-between">
      <div class="min-w-0 space-y-2">
        <div class="flex flex-wrap items-center gap-2">
          <span class="text-xs font-mono font-semibold uppercase tracking-wider text-slate-400">
            {{ t('wallet.hero.eyebrow') }}
          </span>
          <Badge :variant="wallet.is_free_tier ? 'warning' : 'success'">
            {{ wallet.is_free_tier ? t('wallet.tier.free') : t('wallet.tier.paid') }}
          </Badge>
          <span class="text-xs text-slate-400 font-mono truncate">{{ wallet.label || wallet.provider }}</span>
        </div>

        <div class="flex flex-wrap items-baseline gap-x-3 gap-y-1">
          <span class="text-3xl sm:text-4xl font-bold text-slate-50 font-mono tabular-nums" :title="primaryExactValue">
            {{ primaryDisplay }}
          </span>
          <span class="text-sm text-slate-300">
            {{ primaryLabel }}<span v-if="quotaRemainingPct !== null"> · {{ quotaRemainingPct.toFixed(1) }}%</span>
          </span>
        </div>

        <div v-if="usageParts.length" class="flex flex-wrap gap-x-3 gap-y-1 text-xs sm:text-sm text-slate-300 font-mono tabular-nums">
          <span v-for="part in usageParts" :key="part" class="whitespace-nowrap">{{ part }}</span>
        </div>
      </div>

      <div class="grid grid-cols-2 gap-3 sm:min-w-[300px]">
        <div class="min-w-0">
          <div class="flex items-center gap-1.5 text-xs text-slate-400">
            <ClockIcon class="w-3.5 h-3.5 text-cyan-400" aria-hidden="true" />
            <span>{{ t('wallet.hero.reset') }}</span>
          </div>
          <div class="mt-1 text-sm sm:text-base font-semibold text-slate-100 font-mono tabular-nums">
            {{ countdownDisplay || t('wallet.hero.noReset') }}
          </div>
        </div>
        <div class="min-w-0">
          <div class="flex items-center gap-1.5 text-xs text-slate-400">
            <TrendingUpIcon class="w-3.5 h-3.5 text-emerald-400" aria-hidden="true" />
            <span>{{ t('wallet.hero.spend') }}</span>
          </div>
          <div class="mt-1 text-sm sm:text-base font-semibold text-slate-100 font-mono tabular-nums">
            {{ spendDisplay }}
          </div>
        </div>
      </div>
    </div>

    <div
      v-if="wallet.error"
      role="alert"
      class="rounded-xl border border-amber-700/60 bg-amber-950/50 px-3 py-2 text-xs text-amber-200"
    >
      <span class="font-semibold">{{ t('wallet.providerNotice') }}:</span> {{ apiErrorMessage(wallet.error, t) }}
    </div>
    <div
      v-else-if="!wallet.supported"
      class="rounded-xl border border-botex-800 bg-botex-950/60 px-3 py-2 text-xs text-slate-300 flex flex-wrap items-center gap-2"
    >
      <Badge variant="info">{{ wallet.is_free_tier ? t('wallet.tier.free') : t('wallet.tier.direct') }}</Badge>
      <span>{{ t('wallet.hero.unsupported') }}</span>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { Clock as ClockIcon, TrendingUp as TrendingUpIcon } from 'lucide-vue-next'
import Badge from '../common/Badge.vue'
import { apiErrorMessage } from '../../api/errors'
import { useI18n } from '../../i18n'
import type { QuotaWindow, WalletInfo } from '../../api/types'

const props = defineProps<{
  wallet: WalletInfo
}>()

const { t } = useI18n()

const isUsd = computed(() => (props.wallet.units || 'usd').toLowerCase() === 'usd')

const dominantWindow = computed<QuotaWindow | null>(() => {
  const windows = props.wallet.quota_windows || []
  if (!windows.length) return null
  return windows.reduce((dominant, win) => (usagePct(win) > usagePct(dominant) ? win : dominant), windows[0])
})

const remainingUsd = computed(() => props.wallet.limit_remaining_usd ?? props.wallet.balance_usd)
const spendUsd = computed(() => props.wallet.spend_usd ?? props.wallet.usage_usd)

const primaryDisplay = computed(() => {
  if (isUsd.value) {
    return remainingUsd.value !== null && remainingUsd.value !== undefined ? formatUsd(remainingUsd.value) : 'N/A'
  }
  const win = dominantWindow.value
  return win ? formatNumber(Math.max(0, win.limit - win.current_usage)) : 'N/A'
})

const primaryExactValue = computed(() => {
  if (isUsd.value) {
    return remainingUsd.value !== null && remainingUsd.value !== undefined ? `$${Number(remainingUsd.value).toFixed(4)}` : ''
  }
  const win = dominantWindow.value
  return win ? String(Math.max(0, win.limit - win.current_usage)) : ''
})

const primaryLabel = computed(() => (isUsd.value ? t('wallet.hero.remainingUsd') : t('wallet.hero.remainingQuota')))

const quotaRemainingPct = computed(() => {
  if (isUsd.value || !dominantWindow.value) return null
  return Math.max(0, 100 - usagePct(dominantWindow.value))
})

const usageParts = computed(() => {
  if (!isUsd.value) {
    const win = dominantWindow.value
    if (!win) return []
    return [
      `${t('wallet.hero.quotaUsage')}: ${usagePct(win).toFixed(1)}%`,
      `${formatNumber(win.current_usage)} / ${formatNumber(win.limit)}`
    ]
  }
  const parts: string[] = []
  if (props.wallet.balance_usd !== null && props.wallet.balance_usd !== undefined) {
    parts.push(`${t('activeBalance')}: ${formatUsd(props.wallet.balance_usd)}`)
  }
  if (props.wallet.limit_usd !== null && props.wallet.limit_usd !== undefined) {
    parts.push(`${t('limitCap')}: ${formatUsd(props.wallet.limit_usd)}`)
  }
  return parts
})

const spendDisplay = computed(() => {
  return spendUsd.value !== null && spendUsd.value !== undefined ? formatUsd(spendUsd.value) : 'N/A'
})

const nowMs = ref(Date.now())
let timerId: ReturnType<typeof setInterval> | null = null

onMounted(() => {
  timerId = setInterval(() => {
    nowMs.value = Date.now()
  }, 1000)
})

onUnmounted(() => {
  if (timerId !== null) {
    clearInterval(timerId)
    timerId = null
  }
})

const resetMs = computed(() => parseEpochMs(props.wallet.resets_at) ?? parseEpochMs(dominantWindow.value?.next_reset_time))

const countdownDisplay = computed(() => {
  if (resetMs.value === null) return null
  const diff = resetMs.value - nowMs.value
  if (diff <= 0) return t('wallet.quota.reset_imminent')
  const totalSec = Math.floor(diff / 1000)
  const days = Math.floor(totalSec / 86400)
  const hours = Math.floor((totalSec % 86400) / 3600)
  const minutes = Math.floor((totalSec % 3600) / 60)
  const seconds = totalSec % 60
  if (days > 0) return `${days}d ${hours}h`
  if (hours > 0) return `${hours}h ${minutes}m ${seconds}s`
  return `${minutes}m ${seconds}s`
})

function usagePct(win: QuotaWindow): number {
  if (win.percentage !== undefined && !isNaN(win.percentage)) {
    return Math.max(0, Math.min(100, Number(win.percentage)))
  }
  if (win.limit > 0) {
    return Math.max(0, Math.min(100, (win.current_usage / win.limit) * 100))
  }
  return 0
}

function parseEpochMs(timeVal: number | string | null | undefined): number | null {
  if (timeVal === null || timeVal === undefined || timeVal === '') return null
  if (typeof timeVal === 'number') {
    return timeVal < 1e11 ? timeVal * 1000 : timeVal
  }
  const parsed = Date.parse(timeVal)
  return isNaN(parsed) ? null : parsed
}

function formatUsd(value: number): string {
  return `$${Number(value).toFixed(2)}`
}

function formatNumber(value: number | null | undefined): string {
  if (value === null || value === undefined) return '0'
  return Number(value).toLocaleString()
}
</script>
