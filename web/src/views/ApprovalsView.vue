<template>
  <div class="h-full overflow-y-auto bg-botex-950 p-4 sm:p-6 space-y-6">
    <!-- View Header -->
    <div class="flex flex-wrap items-center justify-between gap-4 border-b border-botex-800 pb-4">
      <div>
        <div class="flex items-center space-x-3">
          <h2 class="text-xl font-bold text-slate-100 flex items-center space-x-2">
            <ShieldAlertIcon class="w-5 h-5 text-amber-400" aria-hidden="true" />
            <span>{{ t('approvalsTitle') }}</span>
          </h2>
          <Badge v-if="pendingActions.length > 0" variant="warning">
            {{ pendingActions.length }}
          </Badge>
        </div>
        <p class="text-xs text-slate-300 mt-1">
          {{ t('approvalsSubtitle') }}
        </p>
      </div>

      <button
        type="button"
        class="min-h-[44px] lg:min-h-[36px] px-3 py-1.5 rounded-lg bg-botex-900 hover:bg-botex-800 border border-botex-700 text-xs font-medium text-slate-200 transition flex items-center space-x-1.5"
        @click="refreshApprovals"
      >
        <RefreshCwIcon class="w-3.5 h-3.5" :class="{ 'animate-spin': approvalsStore.isLoading }" aria-hidden="true" />
        <span>{{ t('refresh') }}</span>
      </button>
    </div>

    <!-- Error notice -->
    <div
      v-if="approvalsStore.errorMessage"
      role="alert"
      class="p-3 rounded-xl bg-rose-950/50 border border-rose-700/60 text-xs text-rose-200 flex items-center justify-between gap-3"
    >
      <span class="font-mono truncate">{{ apiErrorMessage(approvalsStore.errorMessage, t) }}</span>
      <button type="button" class="shrink-0 underline hover:text-white min-h-[44px] px-2" @click="refreshApprovals">{{ t('refresh') }}</button>
    </div>

    <!-- Empty state -->
    <div
      v-if="pendingActions.length === 0"
      class="rounded-xl border border-botex-800 bg-botex-900/50 p-10 text-center flex flex-col items-center justify-center space-y-3"
    >
      <div class="w-11 h-11 rounded-lg bg-emerald-950/60 border border-emerald-700/50 flex items-center justify-center text-emerald-300" aria-hidden="true">
        <CheckCircle2Icon class="w-5 h-5" />
      </div>
      <h3 class="text-base font-semibold text-slate-100">{{ t('noPendingApprovals') }}</h3>
      <p class="text-xs text-slate-300 max-w-sm leading-relaxed">
        {{ t('noPendingApprovalsDesc') }}
      </p>
    </div>

    <!-- Approvals List -->
    <div v-else class="space-y-4 max-w-4xl">
      <ApprovalCard
        v-for="action in pendingActions"
        :key="action.action_id"
        :action="action"
        @decide="onDecide"
        @inspect="openInspection"
      />
    </div>
  </div>
</template>

<script setup lang="ts">
import { onMounted, onUnmounted } from 'vue'
import { storeToRefs } from 'pinia'
import { useApprovalsStore } from '../stores/approvals'
import { apiErrorMessage } from '../api/errors'
import { useI18n } from '../i18n'
import type { PendingAction } from '../api/types'
import { approvalIdFromHash } from '../utils/approvalDeepLink'
import ApprovalCard from '../components/approvals/ApprovalCard.vue'
import Badge from '../components/common/Badge.vue'
import {
  ShieldAlert as ShieldAlertIcon,
  RefreshCw as RefreshCwIcon,
  CheckCircle2 as CheckCircle2Icon
} from 'lucide-vue-next'

const approvalsStore = useApprovalsStore()
const { pendingActions } = storeToRefs(approvalsStore)
const { t } = useI18n()

function openInspection(action: PendingAction) {
  approvalsStore.openModal(action)
}

function openApprovalFromHash() {
  const id = approvalIdFromHash(window.location.hash)
  if (!id) return
  const action = pendingActions.value.find((candidate) => candidate.action_id === id)
  if (action) approvalsStore.openModal(action)
}

function onHashChange() {
  openApprovalFromHash()
}

async function refreshApprovals() {
  await approvalsStore.fetchApprovals()
  openApprovalFromHash()
}

onMounted(() => {
  window.addEventListener('hashchange', onHashChange)
  void refreshApprovals()
})

onUnmounted(() => {
  window.removeEventListener('hashchange', onHashChange)
})

async function onDecide(actionId: string, approved: boolean, reason: string, remember: boolean) {
  await approvalsStore.decide(actionId, {
    approved,
    reason,
    remember
  })
}
</script>
