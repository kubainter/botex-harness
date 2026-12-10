<template>
  <div
    v-if="notifications.visibleToasts.length"
    class="pointer-events-none fixed inset-x-0 bottom-[calc(4.5rem+env(safe-area-inset-bottom))] z-[10010] flex flex-col items-center gap-2 px-3 md:inset-x-auto md:bottom-6 md:right-6 md:items-end md:px-0"
    role="status"
    aria-live="polite"
    :aria-label="t('toast.region_label')"
  >
    <TransitionGroup name="toast">
      <div
        v-for="toast in notifications.visibleToasts"
        :key="toast.id"
        :class="[
          'pointer-events-auto w-full max-w-sm overflow-hidden rounded-xl border bg-botex-900 shadow-lg',
          borderClass(toast.severity)
        ]"
      >
        <div class="flex items-start gap-3 p-3">
          <component
            :is="iconFor(toast.severity)"
            :class="['mt-0.5 h-4 w-4 shrink-0', iconClass(toast.severity)]"
            aria-hidden="true"
          />
          <div class="min-w-0 flex-1">
            <p class="break-words text-xs font-semibold text-slate-100">{{ toast.title }}</p>
            <p v-if="toast.body" class="mt-0.5 break-words text-xs text-slate-300">{{ toast.body }}</p>
          </div>
          <button
            type="button"
            class="-mr-1 inline-flex h-11 w-11 shrink-0 items-center justify-center rounded-lg text-slate-400 transition hover:bg-botex-800 hover:text-white"
            :aria-label="t('toast.dismiss')"
            @click="notifications.dismiss(toast.id)"
          >
            <XIcon class="h-4 w-4" aria-hidden="true" />
          </button>
        </div>
        <div
          v-if="toast.deepLink"
          class="flex items-center justify-end border-t border-botex-800 px-3 py-1.5"
        >
          <button
            type="button"
            class="inline-flex min-h-[44px] items-center rounded-lg px-3 text-xs font-semibold text-sky-300 transition hover:bg-botex-800"
            @click="notifications.open(toast)"
          >
            {{ t('toast.open') }}
          </button>
        </div>
      </div>
    </TransitionGroup>
  </div>
</template>

<script setup lang="ts">
import { useNotificationsStore, type ToastSeverity } from '../../stores/notifications'
import { useI18n } from '../../i18n'
import { AlertTriangle as BlockedIcon, CheckCircle2 as DoneIcon, ShieldAlert as ApprovalIcon, X as XIcon } from 'lucide-vue-next'

const notifications = useNotificationsStore()
const { t } = useI18n()

// Green finishes, amber waits, rose needs the operator — the app's status trio.
function iconFor(severity: ToastSeverity) {
  if (severity === 'action') return ApprovalIcon
  if (severity === 'warning') return BlockedIcon
  return DoneIcon
}

function borderClass(severity: ToastSeverity): string {
  if (severity === 'action') return 'border-rose-500/50'
  if (severity === 'warning') return 'border-amber-500/50'
  return 'border-emerald-500/40'
}

function iconClass(severity: ToastSeverity): string {
  if (severity === 'action') return 'text-rose-300'
  if (severity === 'warning') return 'text-amber-300'
  return 'text-emerald-300'
}
</script>

<style scoped>
.toast-enter-active,
.toast-leave-active,
.toast-move {
  transition: opacity 0.18s ease, transform 0.18s ease;
}
.toast-enter-from {
  opacity: 0;
  transform: translateY(8px);
}
.toast-leave-to {
  opacity: 0;
}
</style>
