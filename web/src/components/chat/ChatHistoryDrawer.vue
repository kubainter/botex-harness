<template>
  <Teleport to="body">
    <!-- Backdrop -->
    <Transition
      enter-active-class="transition-opacity duration-200 ease-out"
      enter-from-class="opacity-0"
      enter-to-class="opacity-100"
      leave-active-class="transition-opacity duration-150 ease-in"
      leave-from-class="opacity-100"
      leave-to-class="opacity-0"
    >
      <div
        v-if="isOpen"
        class="fixed inset-0 z-50 bg-botex-950/80 backdrop-blur-sm"
        @click="$emit('close')"
      />
    </Transition>

    <!-- Slide-over panel -->
    <Transition
      enter-active-class="transform transition duration-200 ease-out"
      enter-from-class="translate-x-full"
      enter-to-class="translate-x-0"
      leave-active-class="transform transition duration-150 ease-in"
      leave-from-class="translate-x-0"
      leave-to-class="translate-x-full"
    >
      <div
        v-if="isOpen"
        ref="panelRef"
        role="dialog"
        aria-modal="true"
        :aria-label="t('chat.history.title')"
        tabindex="-1"
        class="fixed inset-y-0 right-0 z-50 w-full max-w-md bg-botex-900 border-l border-botex-800 shadow-2xl flex flex-col h-full text-slate-100 pt-safe pr-safe pb-safe"
      >
        <!-- Header -->
        <div class="px-4 py-3.5 border-b border-botex-800 flex items-center justify-between gap-2">
          <div class="flex items-center space-x-2">
            <HistoryIcon class="w-4 h-4 text-sky-400" aria-hidden="true" />
            <h3 class="text-sm font-semibold text-slate-100 font-mono">
              {{ t('chat.history.title') }}
            </h3>
            <span
              v-if="sessions.length > 0"
              class="px-2 py-0.5 rounded-full text-xs font-mono tabular-nums bg-botex-800 text-sky-300 font-semibold"
            >
              {{ sessions.length }}
            </span>
          </div>

          <div class="flex items-center space-x-1">
            <button
              type="button"
              class="min-h-[44px] min-w-[44px] lg:min-h-[36px] lg:min-w-[36px] rounded-lg text-slate-300 hover:text-white hover:bg-botex-800 transition flex items-center justify-center"
              :title="t('chat.drawer.new_title')"
              :aria-label="t('chat.drawer.new_title')"
              @click="handleNewSession"
            >
              <PlusIcon class="w-4 h-4" aria-hidden="true" />
            </button>
            <button
              type="button"
              class="min-h-[44px] min-w-[44px] lg:min-h-[36px] lg:min-w-[36px] rounded-lg text-slate-300 hover:text-white hover:bg-botex-800 transition flex items-center justify-center"
              :title="t('chat.drawer.refresh')"
              :aria-label="t('chat.drawer.refresh')"
              :disabled="isLoading"
              @click="$emit('refresh')"
            >
              <RefreshCwIcon class="w-4 h-4" :class="{ 'animate-spin': isLoading }" aria-hidden="true" />
            </button>
            <button
              type="button"
              class="min-h-[44px] min-w-[44px] lg:min-h-[36px] lg:min-w-[36px] rounded-lg text-slate-300 hover:text-white hover:bg-botex-800 transition flex items-center justify-center"
              :title="t('chat.drawer.close')"
              :aria-label="t('chat.drawer.close')"
              @click="$emit('close')"
            >
              <XIcon class="w-4 h-4" aria-hidden="true" />
            </button>
          </div>
        </div>

        <!-- Filter Search Bar -->
        <div class="p-3 border-b border-botex-800 bg-botex-950/50">
          <div class="relative">
            <SearchIcon class="absolute left-3 top-1/2 -translate-y-1/2 w-3.5 h-3.5 text-slate-400" aria-hidden="true" />
            <input
              v-model="searchQuery"
              type="text"
              :placeholder="t('chat.history.search')"
              :aria-label="t('chat.history.search')"
              class="w-full bg-botex-950 border border-botex-700 rounded-lg pl-9 pr-3 py-2 text-base sm:text-xs text-slate-100 placeholder-slate-400 focus:outline-none focus:ring-1 focus:ring-sky-500 font-sans"
            />
          </div>
        </div>

        <!-- Sessions List -->
        <div class="flex-1 overflow-y-auto overscroll-contain p-3 space-y-2">
          <div
            v-if="filteredSessions.length === 0"
            class="p-6 text-center text-xs text-slate-300 space-y-2"
          >
            <HistoryIcon class="w-8 h-8 text-slate-400 mx-auto" aria-hidden="true" />
            <p>{{ t('chat.history.empty') }}</p>
            <p class="text-xs text-slate-400">
              New chat sessions are saved automatically.
            </p>
          </div>

          <div
            v-for="s in filteredSessions"
            :key="s.session_id"
            :class="[
              'rounded-xl border transition text-xs group',
              s.session_id === currentSessionId
                ? 'bg-sky-950/30 border-sky-500/50 ring-1 ring-sky-500/20'
                : 'bg-botex-950/70 border-botex-800 hover:border-botex-700 hover:bg-botex-950'
            ]"
          >
            <div class="flex items-start justify-between gap-2 p-3 pb-0">
              <button
                type="button"
                :aria-current="s.session_id === currentSessionId ? 'true' : undefined"
                class="min-w-0 flex-1 text-left font-semibold text-slate-100 group-hover:text-white line-clamp-1"
                @click="handleSelect(s.session_id)"
              >
                {{ s.title }}
              </button>
              <div class="flex items-center space-x-1 shrink-0">
                <button
                  type="button"
                  :title="t('chat.save_memory.button')"
                  :aria-label="t('chat.save_memory.button')"
                  class="min-h-[44px] min-w-[44px] lg:min-h-[36px] lg:min-w-[36px] p-0 rounded text-slate-300 hover:text-sky-300 hover:bg-botex-800 transition flex items-center justify-center"
                  @click.stop="$emit('save-memory', s)"
                >
                  <BookmarkPlusIcon class="w-3.5 h-3.5" aria-hidden="true" />
                </button>
                <button
                  type="button"
                  :title="t('chat.history.delete_title')"
                  :aria-label="t('chat.history.delete_title')"
                  class="min-h-[44px] min-w-[44px] lg:min-h-[36px] lg:min-w-[36px] p-0 rounded text-slate-300 hover:text-rose-400 hover:bg-botex-800 transition flex items-center justify-center"
                  @click.stop="handleDelete(s.session_id)"
                >
                  <Trash2Icon class="w-3.5 h-3.5" aria-hidden="true" />
                </button>
              </div>
            </div>

            <button
              type="button"
              class="w-full text-left p-3 pt-2 flex flex-wrap items-center justify-between gap-1 text-xs font-mono text-slate-300"
              @click="handleSelect(s.session_id)"
            >
              <span class="flex items-center space-x-1.5 truncate">
                <span class="truncate text-slate-300">{{ formatModel(s.model) }}</span>
                <span class="px-1.5 py-px rounded bg-botex-800 text-slate-200 text-xs tabular-nums">
                  {{ s.message_count }} msg
                </span>
              </span>
              <span class="text-slate-400 text-xs shrink-0">
                {{ formatTime(s.updated_at) }}
              </span>
            </button>
          </div>
        </div>

        <!-- Footer -->
        <div class="p-3 border-t border-botex-800 bg-botex-950/60 flex items-center justify-between text-xs font-mono text-slate-300">
          <span>{{ t('chat.session.active') }}: {{ currentSessionId.slice(0, 8) }}...</span>
          <button
            type="button"
            class="min-h-[36px] px-2 -mr-2 rounded text-sky-400 hover:text-sky-300 transition"
            @click="handleNewSession"
          >
            + {{ t('chat.session.start_new') }}
          </button>
        </div>
      </div>
    </Transition>

    <!-- Delete Session Confirmation -->
    <ConfirmDialog
      :open="pendingDeleteId !== null"
      :title="t('chat.history.delete_title')"
      :body="t('chat.history.delete_confirm')"
      @close="pendingDeleteId = null"
      @confirm="confirmDelete"
    />
  </Teleport>
</template>

<script setup lang="ts">
import { ref, computed, nextTick, onMounted, onUnmounted, watch } from 'vue'
import type { ChatSessionSummary } from '../../api/types'
import ConfirmDialog from '../common/ConfirmDialog.vue'
import { useI18n } from '../../i18n'
import {
  History as HistoryIcon,
  Search as SearchIcon,
  Plus as PlusIcon,
  RefreshCw as RefreshCwIcon,
  X as XIcon,
  Trash2 as Trash2Icon,
  BookmarkPlus as BookmarkPlusIcon
} from 'lucide-vue-next'

const props = defineProps<{
  isOpen: boolean
  sessions: ChatSessionSummary[]
  currentSessionId: string
  isLoading?: boolean
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'select', sessionId: string): void
  (e: 'new-session'): void
  (e: 'delete', sessionId: string): void
  (e: 'save-memory', session: ChatSessionSummary): void
  (e: 'refresh'): void
}>()

const { t } = useI18n()
const searchQuery = ref('')
const pendingDeleteId = ref<string | null>(null)
const panelRef = ref<HTMLElement | null>(null)
let restoreFocusEl: HTMLElement | null = null

function onEsc(e: KeyboardEvent) {
  if (e.key === 'Escape' && props.isOpen) {
    emit('close')
  }
}

// Focus lands in the drawer on open and returns to the trigger on close.
watch(
  () => props.isOpen,
  async (open) => {
    if (open) {
      restoreFocusEl = (document.activeElement as HTMLElement | null) ?? null
      await nextTick()
      panelRef.value?.focus()
    } else if (restoreFocusEl) {
      restoreFocusEl.focus()
      restoreFocusEl = null
    }
  }
)

onMounted(() => {
  window.addEventListener('keydown', onEsc)
})

onUnmounted(() => {
  window.removeEventListener('keydown', onEsc)
})

const filteredSessions = computed(() => {
  const q = searchQuery.value.trim().toLowerCase()
  if (!q) return props.sessions
  return props.sessions.filter(
    (s) =>
      s.title.toLowerCase().includes(q) ||
      s.model.toLowerCase().includes(q) ||
      s.session_id.toLowerCase().includes(q)
  )
})

function formatModel(slug: string): string {
  if (!slug) return 'Default'
  const parts = slug.split('/')
  return parts[parts.length - 1]
}

function formatTime(timestamp: number): string {
  if (!timestamp) return ''
  const date = new Date(timestamp * 1000)
  const now = new Date()
  const diffHours = (now.getTime() - date.getTime()) / (1000 * 60 * 60)
  if (diffHours < 24) {
    return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
  }
  return date.toLocaleDateString([], { month: 'short', day: 'numeric' })
}

function handleSelect(sessionId: string) {
  emit('select', sessionId)
  emit('close')
}

function handleNewSession() {
  emit('new-session')
  emit('close')
}

function handleDelete(sessionId: string) {
  pendingDeleteId.value = sessionId
}

function confirmDelete() {
  const sessionId = pendingDeleteId.value
  if (!sessionId) return
  pendingDeleteId.value = null
  emit('delete', sessionId)
}
</script>
