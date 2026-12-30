<template>
  <div v-if="message.kind === 'tool'" class="flex w-full mb-2 justify-start">
    <div
      class="max-w-[92%] sm:max-w-[82%] rounded-lg border px-3 py-2 text-xs font-mono flex items-center gap-2 select-text"
      :class="message.tool_status === 'error'
        ? 'border-rose-700/60 bg-rose-950/30 text-rose-200'
        : 'border-cyan-800/60 bg-cyan-950/20 text-cyan-100'"
      role="status"
    >
      <WrenchIcon class="w-3.5 h-3.5 shrink-0 text-cyan-300" aria-hidden="true" />
      <span class="font-semibold">{{ message.tool_name }}</span>
      <span class="text-slate-300">{{ toolStatusLabel }}</span>
      <span v-if="message.tool_output" class="truncate text-slate-400 max-w-[24rem]">{{ message.tool_output }}</span>
    </div>
  </div>
  <div v-else :class="['flex w-full mb-3', isUser ? 'justify-end' : 'justify-start']">
    <div
      :class="[
        'max-w-[92%] sm:max-w-[82%] min-w-0 rounded-xl px-4 py-3 border transition-colors select-text',
        isUser
          ? 'bg-sky-950/35 border-sky-700/50 text-slate-100 rounded-tr-sm'
          : 'bg-botex-900 border-botex-700 text-slate-100 rounded-tl-sm'
      ]"
    >
      <!-- Sender & metadata header -->
      <div class="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 mb-1.5 text-xs text-slate-300 border-b border-botex-800 pb-1 select-none">
        <div class="flex min-w-0 max-w-full items-center gap-2">
          <span class="font-semibold shrink-0" :class="isUser ? 'text-sky-300' : 'text-slate-100'">
            {{ isUser ? 'Operator' : 'BoteX' }}
          </span>
          <span
            v-if="!isUser && message.model"
            class="text-xs px-1.5 py-0.5 rounded bg-botex-950 border border-botex-800 text-slate-300 font-mono min-w-0 truncate"
            :title="message.model"
          >
            {{ message.model }}
          </span>
        </div>
        <div class="ml-auto flex max-w-full flex-wrap items-center justify-end gap-2">
          <span class="text-xs text-slate-400 font-mono">
            {{ formattedTime }}
          </span>
          <!-- One-click Flag Incident for assistant bubbles (operator-only BlackBox) -->
          <button
            v-if="!isUser && message.content && !message.streaming"
            type="button"
            class="min-h-[44px] lg:min-h-[36px] px-2 py-0.5 rounded text-xs font-mono transition flex items-center space-x-1"
            :class="
              'bg-botex-950 hover:bg-amber-950 text-slate-300 hover:text-amber-300 border border-botex-800 hover:border-amber-700'
            "
            :title="t('chat.flag.button')"
            :aria-label="t('chat.flag.button')"
            @click="flagMessage"
          >
            <FlagIcon class="w-3 h-3" aria-hidden="true" />
            <span class="text-xs">{{ t('chat.flag.button') }}</span>
          </button>
          <!-- One-click Copy Button for both user prompts and model responses -->
          <button
            v-if="message.content"
            type="button"
            class="min-h-[44px] lg:min-h-[36px] px-2 py-0.5 rounded text-xs font-mono transition flex items-center space-x-1"
            :class="
              copied
                ? 'bg-emerald-950 text-emerald-300 border border-emerald-500/50'
                : 'bg-botex-950 hover:bg-botex-800 text-slate-300 hover:text-white border border-botex-800 hover:border-botex-700'
            "
            :title="copied ? t('chat.copied') : t('chat.copy_message')"
            @click="copyContent"
          >
            <CheckIcon v-if="copied" class="w-3 h-3 text-emerald-400" aria-hidden="true" />
            <CopyIcon v-else class="w-3 h-3" aria-hidden="true" />
            <span class="text-xs">{{ copied ? t('chat.copied') : t('chat.copy') }}</span>
          </button>
        </div>
      </div>

      <!-- Reasoning Box (Thinking Process) -->
      <div v-if="message.reasoning || (message.streaming && message.is_thinking)" class="mb-2">
        <details :open="Boolean(message.is_thinking || (!message.content && message.reasoning))" class="bg-botex-950/90 border border-botex-800 rounded-lg p-2 text-xs">
          <summary class="cursor-pointer text-amber-400/90 hover:text-amber-300 font-mono flex items-center justify-between select-none">
            <span class="flex items-center space-x-1.5">
              <BrainIcon class="w-3.5 h-3.5" :class="{'animate-pulse text-amber-400': message.is_thinking}" aria-hidden="true" />
              <span class="font-medium">{{ message.is_thinking ? t('chat.reasoning.generating') : t('chat.reasoning.title') }}</span>
            </span>
            <span v-if="message.is_thinking" class="w-2 h-2 rounded-full bg-amber-400 animate-ping" aria-hidden="true"></span>
          </summary>
          <div class="mt-2 text-slate-300 font-mono text-xs whitespace-pre-wrap max-h-48 overflow-y-auto bg-botex-950 p-2 rounded border border-botex-900 leading-normal select-text">
            {{ message.reasoning }}
          </div>
        </details>
      </div>

      <!-- Message Content -->
      <div class="text-sm leading-relaxed select-text cursor-text">
        <MarkdownViewer v-if="message.content" :content="message.content" />
        <div v-else-if="message.streaming && !message.reasoning" class="flex items-center space-x-2 text-slate-300 py-1">
          <span class="inline-block w-2 h-2 rounded-full bg-sky-400 animate-pulse" aria-hidden="true"></span>
          <span class="text-xs font-mono" role="status">{{ t('chat.streaming') }}</span>
        </div>
      </div>

      <!-- System-prompt leak blocked badge -->
      <div
        v-if="message.leakBlocked"
        class="mt-2 rounded-lg border border-amber-600/50 bg-amber-950/30 px-2.5 py-1.5 text-xs text-amber-200 flex items-center gap-2 select-none"
        role="status"
      >
        <ShieldAlertIcon class="w-3.5 h-3.5 shrink-0 text-amber-400" aria-hidden="true" />
        <span>{{ t('chat.flag.leak_blocked') }}</span>
      </div>

      <!-- Streaming cursor indicator -->
      <div v-if="message.streaming && message.content" class="mt-1 flex items-center space-x-1 text-sky-400 text-xs" aria-hidden="true">
        <span class="w-1.5 h-3.5 bg-sky-400 animate-pulse inline-block"></span>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed } from 'vue'
import type { ChatMessage } from '../../api/types'
import { useI18n } from '../../i18n'
import { useChatStore } from '../../stores/chat'
import MarkdownViewer from '../common/MarkdownViewer.vue'
import { Copy as CopyIcon, Check as CheckIcon, Brain as BrainIcon, Wrench as WrenchIcon, Flag as FlagIcon, ShieldAlert as ShieldAlertIcon } from 'lucide-vue-next'

const props = defineProps<{
  message: ChatMessage
}>()

const { t } = useI18n()
const chatStore = useChatStore()
const copied = ref(false)

const isUser = computed(() => props.message.role === 'user')
const toolStatusLabel = computed(() => {
  if (props.message.tool_status === 'error') return t('chat.tool.error')
  if (props.message.tool_status === 'completed') return t('chat.tool.completed')
  return t('chat.tool.running')
})

const formattedTime = computed(() => {
  const d = new Date(props.message.timestamp)
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })
})

function flagMessage() {
  chatStore.requestFlagIncident(props.message)
}

async function copyContent() {
  if (!props.message.content) return
  try {
    if (navigator?.clipboard?.writeText) {
      await navigator.clipboard.writeText(props.message.content)
    } else {
      // Fallback for non-https contexts
      const ta = document.createElement('textarea')
      ta.value = props.message.content
      ta.style.position = 'fixed'
      ta.style.left = '-9999px'
      document.body.appendChild(ta)
      ta.select()
      document.execCommand('copy')
      document.body.removeChild(ta)
    }
    copied.value = true
    setTimeout(() => {
      copied.value = false
    }, 2000)
  } catch (err) {
    console.warn('Failed to copy message content:', err)
  }
}
</script>

