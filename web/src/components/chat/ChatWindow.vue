<template>
  <div class="flex flex-col h-full bg-botex-950">
    <!-- Header / Control Bar (Responsive 2-Row Layout on Mobile) -->
    <div class="px-2.5 sm:px-4 py-2 bg-botex-900 border-b border-botex-800 flex flex-col sm:flex-row sm:items-center justify-between gap-2 w-full max-w-full overflow-hidden">
      <!-- Top Row Mobile / Left Group Desktop: Mode Switcher & Mobile Quick Buttons -->
      <div class="flex items-center justify-between gap-2 w-full sm:w-auto">
        <!-- Mode Switcher -->
        <div class="flex items-center flex-1 min-w-0 sm:flex-none bg-botex-950 p-0.5 sm:p-1 rounded-lg border border-botex-800">
          <button
            type="button"
            :title="t('chat.mode.chat')"
            :aria-pressed="activeMode === 'chat'"
            :class="[
              'min-h-[44px] lg:min-h-[36px] px-2.5 sm:px-3 py-1 rounded-md text-xs font-medium transition-colors flex items-center space-x-1.5 min-w-0',
              activeMode === 'chat'
                ? 'bg-botex-800 text-slate-100 border border-botex-700'
                : 'text-slate-300 hover:text-white'
            ]"
            @click="setMode('chat')"
          >
            <TerminalIcon class="w-3.5 h-3.5 text-sky-400 shrink-0" aria-hidden="true" />
            <span class="truncate"><span class="sm:hidden">{{ t('chat.mode.chat.short') }}</span><span class="hidden sm:inline">{{ t('chat.mode.chat') }}</span></span>
          </button>
          <button
            type="button"
            :title="t('chat.mode.agent')"
            :aria-pressed="activeMode === 'agent'"
            :class="[
              'min-h-[44px] lg:min-h-[36px] px-2.5 sm:px-3 py-1 rounded-md text-xs font-medium transition-colors flex items-center space-x-1.5 min-w-0',
              activeMode === 'agent'
                ? 'bg-botex-800 text-slate-100 border border-botex-700'
                : 'text-slate-300 hover:text-white'
            ]"
            @click="setMode('agent')"
          >
            <CpuIcon class="w-3.5 h-3.5 text-emerald-400 shrink-0" aria-hidden="true" />
            <span class="truncate"><span class="sm:hidden">{{ t('chat.mode.agent.short') }}</span><span class="hidden sm:inline">{{ t('chat.mode.agent') }}</span></span>
          </button>
        </div>

        <!-- Quick Mobile Shortcuts: New Session & History Drawer -->
        <div class="flex items-center space-x-1 sm:hidden shrink-0">
          <button
            type="button"
            :title="t('chat.new_session')"
            :aria-label="t('chat.new_session')"
            class="min-w-[44px] lg:min-w-[36px] min-h-[44px] lg:min-h-[36px] p-2 bg-botex-950 hover:bg-botex-800 border border-botex-700 rounded-lg text-slate-200 hover:text-white transition flex items-center justify-center"
            @click="chatStore.newSession"
          >
            <PlusIcon class="w-4 h-4 text-sky-400" aria-hidden="true" />
          </button>
          <button
            type="button"
            :title="t('chat.history.button')"
            :aria-label="t('chat.history.button') + (sessions.length > 0 ? ` (${sessions.length})` : '')"
            class="min-h-[44px] lg:min-h-[36px] px-2 py-1 bg-botex-950 hover:bg-botex-800 border border-botex-700 rounded-lg text-xs text-slate-200 hover:text-white transition flex items-center space-x-1"
            @click="openHistoryDrawer"
          >
            <HistoryIcon class="w-3.5 h-3.5 text-sky-400" aria-hidden="true" />
            <span
              v-if="sessions.length > 0"
              class="px-1 py-px rounded-full text-xs font-mono bg-botex-800 text-sky-300 font-semibold"
              aria-hidden="true"
            >
              {{ sessions.length }}
            </span>
          </button>
        </div>
      </div>

      <!-- Second Row Mobile / Right Group Desktop: Model Trigger & Actions -->
      <div
        class="flex flex-nowrap items-center gap-1.5 sm:gap-2 w-full sm:w-auto overflow-x-auto no-scrollbar py-1"
        @wheel="onWheelScrollX"
      >
        <button
          type="button"
          data-testid="model-selector-trigger"
          class="min-h-[44px] lg:min-h-[36px] px-2.5 py-1.5 bg-botex-950 hover:bg-botex-800 border border-botex-700 hover:border-slate-500 rounded-lg text-xs text-slate-100 transition flex items-center justify-between gap-1.5 flex-1 sm:max-w-xs min-w-[10rem] truncate"
          :title="t('chat.select_model_title')"
          @click="showModelModal = true"
        >
          <div class="flex items-center gap-1.5 truncate min-w-0">
            <span class="font-medium text-slate-100 truncate text-xs sm:text-xs">{{ currentModelDisplayName }}</span>
            <span
              v-if="isCurrentModelFree"
              class="px-2 py-px rounded text-xs font-mono font-semibold bg-emerald-950 text-emerald-300 border border-emerald-500/40 shrink-0"
            >
              FREE
            </span>
            <span
              v-else-if="selectedModel && selectedProviderLabel"
              :class="[
                'hidden md:inline-block px-2 py-px rounded text-xs font-mono border shrink-0',
                selectedProviderBadgeClass
              ]"
            >
              {{ selectedProviderLabel }}
            </span>
          </div>
          <span
            v-if="catalogStale"
            class="w-1.5 h-1.5 rounded-full bg-amber-400 shrink-0"
            :title="t('models.stale')"
            role="img"
            :aria-label="t('models.stale')"
          ></span>
          <ChevronDownIcon class="w-3.5 h-3.5 text-slate-300 shrink-0" aria-hidden="true" />
        </button>

        <button
          type="button"
          :title="t('chat.new_session')"
          :aria-label="t('chat.new_session')"
          class="hidden sm:flex min-w-[44px] lg:min-w-[36px] min-h-[44px] lg:min-h-[36px] p-2 bg-botex-950 hover:bg-botex-800 border border-botex-700 rounded-lg text-slate-200 hover:text-white transition items-center justify-center shrink-0"
          @click="chatStore.newSession"
        >
          <PlusIcon class="w-4 h-4" aria-hidden="true" />
        </button>

        <!-- History Drawer Button (Desktop) -->
        <button
          type="button"
          :title="t('chat.history.button')"
          :aria-label="t('chat.history.button') + (sessions.length > 0 ? ` (${sessions.length})` : '')"
          class="hidden sm:flex min-h-[44px] lg:min-h-[36px] px-2.5 py-1.5 bg-botex-950 hover:bg-botex-800 border border-botex-700 rounded-lg text-xs text-slate-200 hover:text-white transition items-center space-x-1.5 shrink-0"
          @click="openHistoryDrawer"
        >
          <HistoryIcon class="w-3.5 h-3.5 text-sky-400" aria-hidden="true" />
          <span class="hidden md:inline">{{ t('chat.history.button') }}</span>
          <span
            v-if="sessions.length > 0"
            class="px-1.5 py-px rounded-full text-xs font-mono bg-botex-800 text-sky-300 font-semibold"
            aria-hidden="true"
          >
            {{ sessions.length }}
          </span>
        </button>

        <!-- Manual Compact Button -->
        <button
          v-if="canCompact"
          type="button"
          :disabled="isCompacting || isStreaming"
          :aria-busy="isCompacting || undefined"
          :title="t('chat.compact.button')"
          :aria-label="isCompacting ? t('chat.compact.running') : t('chat.compact.button')"
          class="min-w-[44px] md:min-w-0 min-h-[44px] lg:min-h-[36px] px-2 sm:px-2.5 py-1.5 bg-botex-950 hover:bg-botex-800 border border-botex-700 hover:border-emerald-600/50 rounded-lg text-xs font-medium text-slate-200 hover:text-emerald-300 transition active:scale-[0.98] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-emerald-400/70 focus-visible:ring-offset-1 focus-visible:ring-offset-botex-900 flex items-center justify-center gap-1.5 shrink-0 disabled:opacity-50 disabled:cursor-not-allowed disabled:active:scale-100"
          @click="handleCompact"
        >
          <Loader2Icon v-if="isCompacting" class="w-3.5 h-3.5 text-emerald-400 animate-spin motion-reduce:animate-none shrink-0" aria-hidden="true" />
          <Minimize2Icon v-else class="w-3.5 h-3.5 text-emerald-400 shrink-0" aria-hidden="true" />
          <span class="hidden md:inline">{{ isCompacting ? t('chat.compact.running') : t('chat.compact.button') }}</span>
        </button>

        <!-- Save to Memory Button -->
        <button
          v-if="messages.length > 0"
          type="button"
          :title="t('chat.save_memory.button')"
          :aria-label="t('chat.save_memory.button')"
          class="min-w-[44px] lg:min-w-0 min-h-[44px] lg:min-h-[36px] px-2 sm:px-2.5 py-1.5 bg-botex-950 hover:bg-botex-800 border border-botex-700 rounded-lg text-xs text-slate-200 hover:text-sky-300 transition flex items-center space-x-1 shrink-0"
          @click="openSaveMemoryModal"
        >
          <BookmarkPlusIcon class="w-3.5 h-3.5 text-amber-400" aria-hidden="true" />
          <span class="hidden md:inline">{{ t('chat.save_memory.button') }}</span>
        </button>

        <!-- Vision Triage (dHash) Button -->
        <button
          type="button"
          :title="locale === 'pl' ? 'Wizja (dHash)' : 'Vision Triage'"
          :aria-label="t('vision.button')"
          class="min-w-[44px] lg:min-w-0 min-h-[44px] lg:min-h-[36px] px-2 sm:px-2.5 py-1.5 bg-botex-950 hover:bg-botex-800 border border-botex-700 rounded-lg text-xs text-slate-200 hover:text-cyan-300 transition flex items-center space-x-1 shrink-0"
          @click="showVisionModal = true"
        >
          <EyeIcon class="w-3.5 h-3.5 text-cyan-400" aria-hidden="true" />
          <span class="hidden md:inline">{{ locale === 'pl' ? 'Sprawdź obraz' : 'Inspect image' }}</span>
        </button>

        <button
          v-if="messages.length > 0"
          type="button"
          :aria-label="t('chat.convert_task')"
          class="min-w-[44px] lg:min-w-0 min-h-[44px] lg:min-h-[36px] px-2.5 sm:px-3 py-1.5 bg-sky-600/20 hover:bg-sky-600/30 border border-sky-500/40 rounded-lg text-xs font-medium text-sky-200 transition flex items-center space-x-1 shrink-0"
          @click="onConvertClick"
        >
          <ArrowRightCircleIcon class="w-3.5 h-3.5" aria-hidden="true" />
          <span class="hidden sm:inline">{{ t('chat.convert_task') }}</span>
        </button>
      </div>
    </div>

    <div
      v-if="isCompacting || compactionNoticeText || compactionState"
      role="status"
      aria-live="polite"
      data-testid="compaction-chip"
      :class="[
        'mx-2.5 sm:mx-4 mt-2 rounded-lg border px-3 py-1.5 text-xs flex items-center justify-between gap-2 transition-colors',
        compactionNoticeText
          ? (compactionNoticeTone === 'error'
            ? 'border-rose-700/50 bg-rose-950/40 text-rose-100'
            : 'border-amber-600/40 bg-amber-950/30 text-amber-100')
          : 'border-emerald-700/40 bg-emerald-950/30 text-emerald-200'
      ]"
    >
      <div class="flex items-center gap-2 min-w-0">
        <Loader2Icon
          v-if="isCompacting"
          class="w-3.5 h-3.5 text-emerald-400 animate-spin motion-reduce:animate-none shrink-0"
          aria-hidden="true"
        />
        <Minimize2Icon
          v-else-if="!compactionNoticeText"
          class="w-3.5 h-3.5 text-emerald-400 shrink-0"
          aria-hidden="true"
        />
        <span class="min-w-0 break-words">
          <template v-if="isCompacting">{{ t('chat.compact.running') }}</template>
          <template v-else-if="compactionNoticeText">{{ compactionNoticeText }}</template>
          <template v-else-if="compactionState">
            {{ t('chat.compact.chip') }}
            <span class="font-mono tabular-nums text-emerald-300/90 ml-1">
              {{ formatTokenCount(compactionState.tokens_before) }} → {{ formatTokenCount(compactionState.tokens_after) }} tok<template v-if="compactionSavingsPct > 0"> (−{{ compactionSavingsPct }}%)</template>
            </span>
          </template>
        </span>
      </div>
      <button
        v-if="compactionNoticeText && !isCompacting"
        type="button"
        class="min-w-[28px] min-h-[28px] flex items-center justify-center rounded-md hover:bg-white/10 transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-current shrink-0"
        :aria-label="t('chat.compact.dismiss')"
        @click="chatStore.dismissCompactionNotice"
      >
        ×
      </button>
    </div>

    <div
      v-if="chatStore.errorMessage"
      role="alert"
      class="mx-3 mt-3 rounded-xl border border-rose-700/60 bg-rose-950/60 px-3 py-2.5 text-xs text-rose-100 flex flex-wrap items-center justify-between gap-2"
    >
      <div class="min-w-0">
        <div class="font-semibold">{{ t('chat.error.title') }}</div>
        <div class="text-rose-200/90 break-words">{{ chatErrorText }}</div>
      </div>
      <div class="flex items-center gap-2 shrink-0">
        <button
          type="button"
          class="min-h-[36px] px-2.5 rounded-lg bg-rose-700/70 hover:bg-rose-600 text-white font-medium transition"
          @click="chatStore.retryLastMessage"
        >
          {{ t('chat.error.retry') }}
        </button>
        <button
          type="button"
          class="min-h-[36px] px-2.5 rounded-lg border border-rose-700/70 text-rose-100 hover:bg-rose-900/70 transition"
          :aria-label="t('chat.error.dismiss')"
          @click="chatStore.dismissError"
        >
          ×
        </button>
      </div>
    </div>

    <!-- Messages List / Structured Empty State -->
    <div class="relative flex-1 min-h-0">
    <div ref="scrollContainer" role="log" :aria-label="t('chat.history')" class="h-full overflow-y-auto overscroll-contain p-3 sm:p-5 space-y-3" @scroll="onScroll">
      <div
        v-if="messages.length === 0"
        class="min-h-full flex flex-col items-center justify-center p-4 sm:p-8"
      >
        <div class="w-full max-w-xl rounded-xl border border-botex-800 bg-botex-900/70 p-5 sm:p-6 space-y-5">
          <div class="flex flex-col sm:flex-row sm:items-start sm:justify-between gap-3 sm:gap-4 border-b border-botex-800 pb-4">
            <div class="space-y-1 flex-1 min-w-0">
              <div class="flex items-center space-x-2">
                <TerminalIcon class="w-4 h-4 text-sky-400" aria-hidden="true" />
                <h2 class="text-base font-semibold text-slate-100">{{ t('chat.empty.title') }}</h2>
              </div>
              <p class="text-xs text-slate-300 leading-relaxed">
                {{ t('chat.empty.subtitle') }}
              </p>
            </div>
            <button
              type="button"
              class="shrink-0 min-h-[44px] lg:min-h-[36px] px-2.5 py-1 rounded bg-botex-950 border border-botex-700 text-xs font-mono text-slate-200 hover:border-sky-500/50 transition"
              @click="showModelModal = true"
            >
              {{ isCoarsePointer ? '' : 'Ctrl+K · ' }}{{ locale === 'pl' ? 'Modele' : 'Models' }} ({{ catalogModels.length }})
            </button>
          </div>

          <!-- Actionable Starter Prompts (gated: internal-surface hints stay
               behind auth; prompts must never name internal files/routes) -->
          <div v-if="accessToken" class="space-y-2">
            <span class="block text-xs font-medium text-slate-300">
              {{ t('chat.quick_actions') }}
            </span>
            <div class="grid grid-cols-1 xl:grid-cols-2 gap-2 text-left">
              <button
                v-for="(item, idx) in quickPrompts"
                :key="idx"
                type="button"
                class="min-h-[44px] p-3 rounded-lg bg-botex-950 hover:bg-botex-800 border border-botex-800 hover:border-botex-600 transition text-left flex flex-col justify-between gap-1 group"
                @click="inputText = item.prompt"
              >
                <div class="flex items-center justify-between w-full">
                  <span class="font-mono text-xs font-semibold text-sky-300 group-hover:text-sky-200">
                    {{ item.tag }}
                  </span>
                  <span class="text-xs font-mono text-slate-400">{{ item.shortcut }}</span>
                </div>
                <span class="text-xs text-slate-200 leading-snug">{{ item.prompt }}</span>
              </button>
            </div>
          </div>

          <!-- Keyboard Shortcuts Bar (hidden on touch devices) -->
          <div v-if="!isCoarsePointer" class="pt-3 border-t border-botex-800 flex flex-wrap items-center justify-between gap-2 text-xs font-mono text-slate-300">
            <span><kbd class="px-1.5 py-0.5 rounded bg-botex-950 border border-botex-700">Enter</kbd> {{ t('chat.shortcut.send') }}</span>
            <span><kbd class="px-1.5 py-0.5 rounded bg-botex-950 border border-botex-700">Shift+Enter</kbd> {{ t('chat.shortcut.newline') }}</span>
            <span><kbd class="px-1.5 py-0.5 rounded bg-botex-950 border border-botex-700">Ctrl+K</kbd> {{ t('chat.shortcut.switch_model') }}</span>
          </div>
        </div>
      </div>

      <MessageBubble
        v-for="msg in messages"
        :key="msg.id"
        :message="msg"
      />
    </div>

    <div
      v-if="!isPinnedToBottom || unseenCount > 0"
      aria-live="polite"
      class="pointer-events-none absolute inset-x-0 bottom-3 flex justify-center px-3"
    >
      <button
        type="button"
        class="pointer-events-auto min-h-[44px] lg:min-h-[34px] inline-flex items-center gap-1.5 rounded-full border border-sky-500/40 bg-botex-900/95 hover:bg-botex-800 px-3.5 py-1.5 text-xs font-medium text-sky-200 shadow-lg backdrop-blur transition focus:outline-none focus-visible:ring-2 focus-visible:ring-sky-500/70"
        @click="jumpToLatest()"
      >
        <ArrowDownIcon class="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
        <span>{{ t('chat.scroll.jumpToLatest') }}</span>
        <span
          v-if="unseenCount > 0"
          class="rounded-full bg-sky-500/20 border border-sky-400/40 px-1.5 py-px font-mono text-[11px] text-sky-100"
        >{{ t('chat.scroll.newMessages').replace('{n}', String(unseenCount)) }}</span>
      </button>
    </div>
    </div>

    <!-- Input Bar -->
    <div class="p-3 bg-botex-900 border-t border-botex-800">
      <form class="flex items-end space-x-2" @submit.prevent="handleSend">
        <div class="relative flex-1">
          <textarea
            v-model="inputText"
            rows="2"
            :placeholder="isCoarsePointer ? t('chat.input.placeholder.short') : t('chat.input.placeholder')"
            :aria-label="t('chat.input.placeholder.short')"
            class="w-full bg-botex-950 border border-botex-700 rounded-xl px-3.5 py-2.5 text-base sm:text-sm text-slate-100 placeholder-slate-400 resize-none focus:outline-none focus:ring-1 focus:ring-sky-500 focus:border-sky-500 font-sans"
            @keydown.enter.exact.prevent="handleSend"
          ></textarea>
        </div>
        <!-- Stop / Abort Generation Button -->
        <button
          v-if="isStreaming"
          type="button"
          :title="locale === 'pl' ? 'Zatrzymaj generowanie' : 'Stop generation'"
          :aria-label="locale === 'pl' ? 'Zatrzymaj generowanie' : 'Stop generation'"
          class="min-h-[44px] min-w-[44px] h-11 px-4 rounded-xl bg-rose-600 hover:bg-rose-500 text-white text-xs font-medium transition flex items-center justify-center space-x-1.5 animate-pulse shadow-lg shadow-rose-950/50"
          @click.stop="handleAbort"
        >
          <SquareIcon class="w-4 h-4 fill-current" aria-hidden="true" />
          <span class="hidden sm:inline">{{ locale === 'pl' ? 'Zatrzymaj' : 'Stop' }}</span>
        </button>

        <!-- Send Button -->
        <button
          v-else
          type="submit"
          :disabled="!inputText.trim()"
          :title="t('chat.send')"
          :aria-label="t('chat.send')"
          class="min-h-[44px] min-w-[44px] h-11 px-4 rounded-xl bg-brand-blue hover:bg-blue-600 disabled:opacity-40 disabled:pointer-events-none text-white text-xs font-medium transition flex items-center justify-center space-x-1.5"
        >
          <SendIcon class="w-4 h-4" aria-hidden="true" />
          <span class="hidden sm:inline">{{ t('chat.send') }}</span>
        </button>
      </form>
    </div>

    <!-- Dynamic Searchable Model Selector Modal -->
    <ModelSelectorModal
      :is-open="showModelModal"
      :models="catalogModels"
      :selected-model="selectedModel"
      :selected-provider="selectedProvider"
      :exclude-providers="['nvidia']"
      :is-loading="isLoadingModels"
      :catalog-stale="catalogStale"
      @close="showModelModal = false"
      @select="onSelectModel"
      @refresh="chatStore.fetchCatalogModels(true)"
    />

    <!-- Slide-over Conversation History Drawer -->
    <ChatHistoryDrawer
      :is-open="showHistoryDrawer"
      :sessions="sessions"
      :current-session-id="sessionId"
      :is-loading="isLoadingSessions"
      @close="showHistoryDrawer = false"
      @select="handleSelectSession"
      @new-session="chatStore.newSession"
      @delete="handleDeleteSession"
      @save-memory="handleOpenSaveMemoryForSession"
      @refresh="chatStore.fetchSessions"
    />

    <!-- Save to Memory Vault Modal -->
    <SaveToMemoryModal
      ref="saveModalRef"
      :is-open="showSaveMemoryModal"
      :default-title="memoryInitialTitle"
      :default-content="memoryInitialContent"
      default-kind="context"
      default-scope="local"
      @close="showSaveMemoryModal = false"
      @save="handleSaveToMemory"
    />

    <!-- Vision Triage (dHash) Modal -->
    <VisionTriageModal
      :is-open="showVisionModal"
      @close="showVisionModal = false"
      @insert-diagnosis="handleInsertVisionDiagnosis"
    />
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { useChatAutoScroll } from '../../composables/useChatAutoScroll'
import { storeToRefs } from 'pinia'
import { useChatStore } from '../../stores/chat'
import { useAuthStore } from '../../stores/auth'
import { useI18n } from '../../i18n'
import type { CatalogModel, ChatSessionSummary } from '../../api/types'
import { apiErrorMessage } from '../../api/errors'
import MessageBubble from './MessageBubble.vue'
import ModelSelectorModal from './ModelSelectorModal.vue'
import ChatHistoryDrawer from './ChatHistoryDrawer.vue'
import SaveToMemoryModal from './SaveToMemoryModal.vue'
import VisionTriageModal from './VisionTriageModal.vue'
import {
  Terminal as TerminalIcon,
  Cpu as CpuIcon,
  Plus as PlusIcon,
  Send as SendIcon,
  ArrowRightCircle as ArrowRightCircleIcon,
  ChevronDown as ChevronDownIcon,
  History as HistoryIcon,
  BookmarkPlus as BookmarkPlusIcon,
  Eye as EyeIcon,
  Square as SquareIcon,
  Minimize2 as Minimize2Icon,
  Loader2 as Loader2Icon,
  ArrowDown as ArrowDownIcon
} from 'lucide-vue-next'

const emit = defineEmits<{
  (e: 'convert-to-task', draft: string): void
  (e: 'switch-mode', mode: 'chat' | 'agent'): void
}>()

const chatStore = useChatStore()
const authStore = useAuthStore()
const { accessToken } = storeToRefs(authStore)
const { locale, t } = useI18n()
const {
  sessionId,
  messages,
  isStreaming,
  activeMode,
  selectedModel,
  selectedProvider,
  catalogModels,
  isLoadingModels,
  catalogStale,
  activeModelMeta,
  sessions,
  isLoadingSessions,
  errorMessage,
  compactionState,
  isCompacting,
  compactionNotice
} = storeToRefs(chatStore)

const inputText = ref('')
const isCoarsePointer = typeof window !== 'undefined' && window.matchMedia('(pointer: coarse)').matches
const showModelModal = ref(false)
const showHistoryDrawer = ref(false)
const showSaveMemoryModal = ref(false)
const showVisionModal = ref(false)
const saveModalRef = ref<InstanceType<typeof SaveToMemoryModal> | null>(null)
const memoryInitialTitle = ref('')
const memoryInitialContent = ref('')
const scrollContainer = ref<HTMLElement | null>(null)
const chatErrorText = computed(() => apiErrorMessage(errorMessage.value || '', t))
const userTurnCount = computed(() => messages.value.filter((m) => m.role === 'user').length)
const canCompact = computed(() => userTurnCount.value > 4)
const compactionNoticeText = computed(() => {
  const code = compactionNotice.value
  if (!code || code === 'compacted') return ''
  if (code === 'session_busy') return t('chat.compact.notice.session_busy')
  if (code === 'insufficient_turns') return t('chat.compact.notice.insufficient_turns')
  return t('chat.compact.notice.error')
})
const compactionNoticeTone = computed<'warn' | 'error'>(() =>
  compactionNotice.value === 'session_busy' || compactionNotice.value === 'insufficient_turns' ? 'warn' : 'error'
)
const compactionSavingsPct = computed(() => {
  const st = compactionState.value
  if (!st || st.tokens_before <= 0 || st.tokens_after >= st.tokens_before) return 0
  return Math.round(((st.tokens_before - st.tokens_after) / st.tokens_before) * 100)
})
function formatTokenCount(n: number): string {
  return Math.max(0, Math.round(n)).toLocaleString(locale.value === 'pl' ? 'pl-PL' : 'en-US')
}

const currentModelDisplayName = computed(() => {
  if (activeModelMeta.value?.name) return activeModelMeta.value.name
  if (selectedModel.value) return selectedModel.value
  return t('models.select_model')
})

const isCurrentModelFree = computed(() => {
  if (!selectedModel.value) return false
  if (activeModelMeta.value) return activeModelMeta.value.is_free
  return selectedModel.value.toLowerCase().includes(':free') || selectedProvider.value === 'openrouter-free'
})

const selectedProviderLabel = computed(() => {
  if (!selectedModel.value) return ''
  if (selectedProvider.value === 'openrouter-free') return 'OR Free'
  if (selectedProvider.value === 'nvidia') return 'NIM'
  if (selectedProvider.value === 'google') return 'AI Studio'
  if (selectedProvider.value === 'vertex') return 'Vertex AI'
  if (selectedProvider.value === 'ollama') return 'Ollama'
  if (selectedProvider.value === 'openrouter') return 'OpenRouter'
  return selectedProvider.value || ''
})

const selectedProviderBadgeClass = computed(() => {
  switch (selectedProvider.value) {
    case 'openrouter-free':
      return 'bg-emerald-950/60 text-emerald-300 border-emerald-600/40'
    case 'nvidia':
      return 'bg-lime-950/60 text-lime-300 border-lime-600/40'
    case 'google':
      return 'bg-blue-950/60 text-blue-300 border-blue-600/40'
    case 'vertex':
      return 'bg-amber-950/60 text-amber-300 border-amber-600/40'
    case 'ollama':
      return 'bg-purple-950/60 text-purple-300 border-purple-600/40'
    default:
      return 'bg-botex-900 text-slate-300 border-botex-700'
  }
})

const quickPrompts = [
  {
    tag: 'ARCHITECTURE',
    shortcut: 'read-only',
    prompt: 'List the main entry points and routes exposed by this backend.'
  },
  {
    tag: 'SECURITY AUDIT',
    shortcut: 'review',
    prompt: 'Review this workspace for untrusted-input handling gaps worth hardening.'
  },
  {
    tag: 'MODEL CATALOG',
    shortcut: 'pricing',
    prompt: 'Compare the configured free-tier and paid coding models.'
  },
  {
    tag: 'MEMORY VAULT',
    shortcut: 'context',
    prompt: 'Search project memory for recent architecture decisions and handoffs.'
  }
]

function onSelectModel(model: CatalogModel) {
  chatStore.selectModel(model.id, model.provider)
}

function onWheelScrollX(e: WheelEvent) {
  const el = e.currentTarget as HTMLElement | null
  if (el) el.scrollLeft += e.deltaY || e.deltaX
}

function setMode(mode: 'chat' | 'agent') {
  activeMode.value = mode
  emit('switch-mode', mode)
}

function onConvertClick() {
  const draft = chatStore.convertChatToTask()
  emit('convert-to-task', draft)
}

async function handleCompact() {
  if (isCompacting.value || isStreaming.value) return
  await chatStore.compactCurrentSession()
}

async function handleSend() {
  const text = inputText.value.trim()
  if (!text || isStreaming.value) return
  if (text === '/compact') {
    inputText.value = ''
    await handleCompact()
    return
  }
  inputText.value = ''
  // Sending is an explicit intent to follow the conversation: pin before the
  // streaming promise so the operator's own message and the reply stay visible.
  jumpToLatest()
  await chatStore.sendMessage(text)
}

async function handleAbort() {
  await chatStore.abortGeneration()
}

function openHistoryDrawer() {
  chatStore.fetchSessions()
  showHistoryDrawer.value = true
}

function handleSelectSession(sid: string) {
  chatStore.switchSession(sid)
  showHistoryDrawer.value = false
}

async function handleDeleteSession(sid: string) {
  await chatStore.deleteSession(sid)
}

function generateTranscriptText(): string {
  const parts: string[] = []
  messages.value.forEach((m) => {
    if (m.content) {
      const role = m.role === 'user' ? 'Operator' : 'BoteX'
      parts.push(`### ${role}\n${m.content}`)
    }
  })
  return parts.join('\n\n')
}

function openSaveMemoryModal() {
  const firstUser = messages.value.find((m) => m.role === 'user')?.content || 'Conversation Summary'
  memoryInitialTitle.value = firstUser.slice(0, 60).replace(/\n/g, ' ')
  memoryInitialContent.value = generateTranscriptText()
  showSaveMemoryModal.value = true
}

function handleOpenSaveMemoryForSession(sess: ChatSessionSummary) {
  memoryInitialTitle.value = sess.title || 'Chat Summary'
  memoryInitialContent.value = `Chat session ${sess.session_id} (${sess.model})\nSaved messages: ${sess.message_count}`
  showSaveMemoryModal.value = true
}

async function handleSaveToMemory(payload: {
  title: string
  kind: string
  scope: string
  tags: string[]
  content: string
}) {
  const res = await chatStore.saveCurrentToMemory(
    payload.title,
    payload.kind,
    payload.scope,
    payload.content,
    payload.tags
  )
  if (res.ok) {
    saveModalRef.value?.setStatusFeedback({
      type: 'success',
      message: t('chat.save_memory.success')
    })
    setTimeout(() => {
      showSaveMemoryModal.value = false
      saveModalRef.value?.setStatusFeedback(null)
      saveModalRef.value?.setSubmitting(false)
    }, 1200)
  } else {
    saveModalRef.value?.setStatusFeedback({
      type: 'error',
      message: res.error || t('chat.save_memory.error')
    })
    saveModalRef.value?.setSubmitting(false)
  }
}

function handleInsertVisionDiagnosis(diagnosisText: string) {
  inputText.value = inputText.value ? `${inputText.value}\n${diagnosisText}` : diagnosisText
  showVisionModal.value = false
}

function handleGlobalKeydown(e: KeyboardEvent) {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault()
    showModelModal.value = !showModelModal.value
  }
}

const { isPinnedToBottom, unseenCount, onScroll, jumpToLatest } = useChatAutoScroll(scrollContainer, sessionId, messages)

onMounted(() => {
  window.addEventListener('keydown', handleGlobalKeydown)
  if (selectedProvider.value === 'nvidia') {
    const defaultChatModel = catalogModels.value.find((m) => m.provider === 'ollama')
      || catalogModels.value.find((m) => m.provider === 'openrouter-free')
    if (defaultChatModel) {
      chatStore.selectModel(defaultChatModel.id, defaultChatModel.provider)
    }
  }
  if (messages.value.length > 0) {
    jumpToLatest()
  }
})

onUnmounted(() => {
  window.removeEventListener('keydown', handleGlobalKeydown)
})
</script>

