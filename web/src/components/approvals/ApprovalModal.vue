<template>
  <Modal
    :is-open="isOpen"
    :title="t('approvalsTitle')"
    :subtitle="t('approvalsSubtitle')"
    max-width="2xl"
    :close-on-backdrop="false"
    @close="$emit('close')"
  >
    <div v-if="action" class="py-1 space-y-3">
      <dl
        v-if="metadataRows.length"
        class="grid grid-cols-1 sm:grid-cols-3 gap-2 rounded-lg border border-botex-800 bg-botex-950/70 px-3 py-2 text-xs"
      >
        <div v-for="row in metadataRows" :key="row.label" class="min-w-0">
          <dt class="text-slate-400">{{ row.label }}</dt>
          <dd class="mt-0.5 break-words font-mono text-slate-200">{{ row.value }}</dd>
        </div>
      </dl>
      <ApprovalCard
        :action="action"
        compact
        @decide="onDecide"
      />
    </div>
  </Modal>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type { PendingAction } from '../../api/types'
import { useI18n } from '../../i18n'
import Modal from '../common/Modal.vue'
import ApprovalCard from './ApprovalCard.vue'

const props = defineProps<{
  isOpen: boolean
  action: PendingAction | null
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'decide', actionId: string, approved: boolean, reason: string, remember: boolean): void
}>()

const { locale, t } = useI18n()

const metadataRows = computed(() => {
  const action = props.action
  if (!action) return []
  const rows: Array<{ label: string; value: string }> = []
  if (typeof action.created_at === 'number' && Number.isFinite(action.created_at) && action.created_at > 0) {
    const date = new Date(action.created_at * 1000)
    if (!Number.isNaN(date.getTime())) {
      rows.push({
        label: t('approvals.meta.created'),
        value: new Intl.DateTimeFormat(locale.value === 'pl' ? 'pl-PL' : 'en-US', {
          dateStyle: 'short',
          timeStyle: 'medium'
        }).format(date)
      })
    }
  }
  if (typeof action.status === 'string' && action.status.trim()) {
    rows.push({ label: t('approvals.meta.status'), value: action.status })
  }
  if (typeof action.timeout_s === 'number' && Number.isFinite(action.timeout_s) && action.timeout_s > 0) {
    rows.push({ label: t('approvals.meta.timeout'), value: `${action.timeout_s} s` })
  }
  return rows
})

function onDecide(actionId: string, approved: boolean, reason: string, remember: boolean) {
  emit('decide', actionId, approved, reason, remember)
}
</script>
