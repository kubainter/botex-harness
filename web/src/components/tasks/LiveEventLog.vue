<template>
  <div class="space-y-1.5">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <span class="font-mono text-xs font-semibold uppercase text-slate-200">{{ title }}</span>
      <div class="flex items-center gap-2">
        <button
          v-if="!follow"
          type="button"
          class="min-h-[44px] lg:min-h-[36px] rounded-lg border border-sky-500/40 px-2.5 py-1 text-xs font-medium text-sky-300 transition hover:bg-sky-950/40"
          @click="jumpToLatest"
        >
          {{ t('log.jump_latest') }}
        </button>
        <button
          type="button"
          :aria-pressed="follow"
          :class="[
            'inline-flex min-h-[44px] lg:min-h-[36px] items-center gap-1.5 rounded-lg border px-2.5 py-1 text-xs font-medium transition',
            follow
              ? 'border-cyan-500/50 bg-cyan-950/40 text-cyan-200'
              : 'border-botex-700 bg-botex-900 text-slate-300 hover:text-white'
          ]"
          @click="follow = !follow"
        >
          <span
            :class="['h-2 w-2 shrink-0 rounded-full', follow ? 'bg-cyan-400' : 'bg-slate-500']"
            aria-hidden="true"
          ></span>
          {{ t('log.follow') }}
        </button>
      </div>
    </div>

    <div
      v-if="dropped > 0"
      class="rounded-lg border border-amber-700/50 bg-amber-950/40 px-2 py-1 font-mono text-xs text-amber-300"
    >
      {{ dropped }} {{ t('taskEventsDropped') }}
    </div>

    <div
      ref="logEl"
      role="log"
      tabindex="0"
      :aria-label="title"
      class="min-h-[280px] max-h-[60vh] divide-y divide-botex-800/60 overflow-y-auto rounded-lg bg-botex-950/70 font-mono text-xs focus:outline-none focus-visible:ring-1 focus-visible:ring-cyan-500/60"
      @scroll.passive="onScroll"
    >
      <div v-if="!rows.length" class="p-3 text-slate-400">{{ emptyLabel }}</div>
      <div
        v-for="row in rows"
        :key="row.key"
        class="grid grid-cols-[6rem_1fr] items-start gap-x-2 gap-y-0.5 px-2.5 py-1.5 sm:grid-cols-[6rem_minmax(6.5rem,36%)_1fr]"
      >
        <span class="whitespace-nowrap tabular-nums text-slate-400">{{ row.time }}</span>
        <span :class="['[overflow-wrap:anywhere] font-semibold', row.color]">{{ row.kind }}</span>
        <span class="col-span-2 min-w-0 whitespace-pre-wrap break-words text-slate-300 sm:col-span-1">{{ row.message }}</span>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { nextTick, ref, watch } from 'vue'
import { useI18n } from '../../i18n'

export interface LiveLogRow {
  key: string | number
  time: string
  kind: string
  color: string
  message: string
}

const props = withDefaults(
  defineProps<{
    rows: LiveLogRow[]
    dropped?: number
    title: string
    emptyLabel: string
  }>(),
  { dropped: 0 }
)

const { t } = useI18n()
const logEl = ref<HTMLElement | null>(null)
// New rows are followed only while the reader has not scrolled away from the end.
const follow = ref(true)

function isAtEnd(): boolean {
  const el = logEl.value
  return !el || el.scrollTop + el.clientHeight >= el.scrollHeight - 24
}

function onScroll(): void {
  follow.value = isAtEnd()
}

function jumpToLatest(): void {
  follow.value = true
  void nextTick(() => {
    const el = logEl.value
    if (el) el.scrollTop = el.scrollHeight
  })
}

watch(
  () => props.rows.length,
  () => {
    if (follow.value) jumpToLatest()
  }
)
</script>
