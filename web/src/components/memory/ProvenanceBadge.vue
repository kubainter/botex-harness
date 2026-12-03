<template>
  <span v-if="hasPills" class="inline-flex items-center gap-1 align-middle" :title="fullTitle">
    <span v-if="originText" :class="[pillClasses, ORIGIN_CLASSES]">
      <component :is="originIcon" :class="iconClasses" aria-hidden="true" />
      {{ originText }}
    </span>
    <span v-if="statusText" :class="[pillClasses, statusClasses]">{{ statusText }}</span>
    <span v-if="showConfidence" :class="[pillClasses, ORIGIN_CLASSES]">{{ confidenceText }}</span>
  </span>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type { Component } from 'vue'
import { Bot, User, Cpu, PenLine } from 'lucide-vue-next'
import { useI18n } from '../../i18n'

const props = withDefaults(
  defineProps<{
    origin?: string
    status?: string
    confidence?: number | null
    size?: 'sm' | 'md'
  }>(),
  { origin: '', status: '', confidence: null, size: 'sm' }
)

const { t } = useI18n()

// Single-source maps: new origin/status values land here + in i18n.ts.
const ORIGIN_LABEL_KEYS: Record<string, string> = {
  devin: 'memory.provenance.origin.devin',
  antigravity: 'memory.provenance.origin.antigravity',
  zcode: 'memory.provenance.origin.zcode',
  botex: 'memory.provenance.origin.botex',
  human: 'memory.provenance.origin.human',
  'human-curated': 'memory.provenance.origin.human-curated',
  operator: 'memory.provenance.origin.operator',
  curator: 'memory.provenance.origin.curator'
}
const ORIGIN_ICONS: Record<string, Component> = {
  human: User,
  'human-curated': PenLine,
  operator: User,
  botex: Cpu,
  curator: Cpu
}
const STATUS_LABEL_KEYS: Record<string, string> = {
  active: 'memory.provenance.status.active',
  candidate: 'memory.provenance.status.candidate',
  deprecated: 'memory.provenance.status.deprecated',
  superseded: 'memory.provenance.status.superseded',
  frozen: 'memory.provenance.status.frozen'
}
const ORIGIN_CLASSES = 'bg-botex-800 text-slate-300 border-botex-700'
const STATUS_CLASSES: Record<string, string> = {
  active: 'bg-emerald-950/80 text-emerald-300 border-emerald-500/40',
  candidate: 'bg-amber-950/80 text-amber-300 border-amber-500/40',
  deprecated: 'bg-rose-950/80 text-rose-300 border-rose-500/40',
  superseded: ORIGIN_CLASSES,
  frozen: ORIGIN_CLASSES
}

const normOrigin = computed(() => (props.origin || '').toLowerCase().trim())
const normStatus = computed(() => (props.status || '').toLowerCase().trim())

const pillClasses = computed(() => [
  'inline-flex items-center gap-0.5 rounded-full border font-mono uppercase tracking-wide',
  props.size === 'md' ? 'px-2 py-0.5 text-xs' : 'px-1.5 py-0.5 text-[10px]'
])
const iconClasses = computed(() => (props.size === 'md' ? 'w-3 h-3' : 'w-2.5 h-2.5'))

const originText = computed(() => {
  if (!normOrigin.value) return ''
  const key = ORIGIN_LABEL_KEYS[normOrigin.value]
  return key ? t(key) : props.origin!.trim()
})
const statusText = computed(() => {
  if (!normStatus.value) return ''
  const key = STATUS_LABEL_KEYS[normStatus.value]
  return key ? t(key) : props.status!.trim()
})
const originIcon = computed(() => ORIGIN_ICONS[normOrigin.value] ?? Bot)
const statusClasses = computed(() => STATUS_CLASSES[normStatus.value] ?? ORIGIN_CLASSES)

const confidenceValue = computed(() => {
  const v = props.confidence
  return typeof v === 'number' && Number.isFinite(v) ? Math.min(1, Math.max(0, v)) : null
})
// Anti-noise rule: confidence shown only for non-active entries or active
// entries below the healthy threshold; active+high-confidence stays quiet.
const showConfidence = computed(
  () => confidenceValue.value !== null && (normStatus.value !== 'active' || confidenceValue.value < 0.7)
)
const confidenceText = computed(() => `${Math.round(confidenceValue.value! * 100)}%`)

const hasPills = computed(() => Boolean(originText.value || statusText.value || showConfidence.value))
const fullTitle = computed(() => {
  const parts: string[] = []
  if (originText.value) parts.push(`${t('memory.provenance.origin')}: ${originText.value}`)
  if (statusText.value) parts.push(`${t('memory.provenance.status')}: ${statusText.value}`)
  if (confidenceValue.value !== null) parts.push(`${t('memory.provenance.confidence')}: ${confidenceText.value}`)
  return parts.join(' · ')
})
</script>
