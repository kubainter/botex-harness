<template>
  <div class="rounded-xl border border-botex-700 bg-botex-900 p-4 transition-all hover:border-slate-600 space-y-3">
    <div class="flex flex-wrap items-start justify-between gap-2">
      <div class="min-w-0 w-full sm:w-auto sm:flex-1">
        <div class="flex flex-wrap items-center gap-2 min-w-0 max-w-full">
          <h3 class="text-sm font-semibold text-slate-100 min-w-0 max-w-full break-words">{{ entry.title }}</h3>
          <Badge :variant="kindBadgeVariant">{{ entry.kind }}</Badge>
          <span
            v-if="entry.compiled_truth"
            class="text-xs px-1.5 py-0.5 rounded font-bold font-mono tracking-wider bg-cyan-950/80 text-cyan-300 border border-cyan-700/80"
          >
            <span aria-hidden="true">⭐</span> Compiled
          </span>
          <button
            v-if="entry.project"
            type="button"
            class="text-xs min-h-[44px] max-w-full min-w-0 inline-flex items-center px-2.5 py-0.5 lg:min-h-0 lg:px-2 lg:py-0.5 rounded font-mono font-semibold bg-emerald-950/70 text-emerald-300 border border-emerald-700/60 hover:border-emerald-500 transition cursor-pointer"
            :title="locale === 'pl' ? 'Filtruj po tym projekcie' : 'Filter by this project'"
            @click="emit('select-project', entry.project)"
          >
            <span aria-hidden="true">📁</span> <span class="min-w-0 max-w-full break-words text-left">{{ entry.project }}</span>
          </button>
          <span
            :class="[
              'text-xs px-1.5 py-0.5 rounded uppercase font-mono font-bold tracking-wider border',
              entry.scope === 'global'
                ? 'bg-botex-800 text-slate-200 border-botex-600'
                : 'bg-cyan-950/60 text-cyan-200 border-cyan-700/60'
            ]"
          >
            {{ entry.scope || 'local' }}
          </span>
        </div>
        <div class="flex flex-wrap items-center gap-x-2 gap-y-1 mt-0.5">
          <span class="text-xs text-slate-300 font-mono break-words">
            ID: {{ entry.memory_id }}
          </span>
          <ProvenanceBadge
            :origin="entry.origin"
            :status="entry.status"
            :confidence="entry.confidence"
            size="sm"
          />
        </div>
      </div>

      <div class="flex items-center space-x-1.5 shrink-0 ml-auto">
        <button
          type="button"
          class="min-h-[44px] lg:min-h-[36px] px-2 py-1 text-xs text-cyan-400 hover:text-cyan-300 hover:bg-botex-800 rounded font-medium transition border border-cyan-800/60"
          @click="emit('select')"
          :title="t('memory.card.preview_tooltip')"
        >
          {{ locale === 'pl' ? 'Podgląd' : 'Details' }}
        </button>
        <button
          type="button"
          class="min-h-[44px] lg:min-h-[36px] px-2 py-1 text-xs text-slate-300 hover:text-white hover:bg-botex-800 rounded font-medium transition"
          :aria-expanded="expanded"
          @click="expanded = !expanded"
        >
          {{ expanded ? (locale === 'pl' ? 'Zwiń' : 'Collapse') : (locale === 'pl' ? 'Rozwiń' : 'Expand') }}
        </button>
        <button
          v-if="!confirmDelete"
          type="button"
          class="min-h-[44px] lg:min-h-[36px] min-w-[44px] lg:min-w-[36px] px-2 py-1 text-xs text-rose-400 hover:text-rose-300 hover:bg-rose-950/50 rounded font-medium transition border border-rose-900/50 flex items-center justify-center"
          @click="confirmDelete = true"
          :title="locale === 'pl' ? 'Usuń notatkę' : 'Delete note'"
          :aria-label="locale === 'pl' ? 'Usuń notatkę' : 'Delete note'"
        >
          <Trash2Icon class="w-3.5 h-3.5" aria-hidden="true" />
        </button>
        <template v-else>
          <button
            type="button"
            class="min-h-[44px] lg:min-h-[36px] px-2 py-1 text-xs bg-rose-600 hover:bg-rose-500 text-white rounded font-semibold transition"
            @click="emit('delete'); confirmDelete = false"
          >
            {{ locale === 'pl' ? 'Potwierdź' : 'Confirm' }}
          </button>
          <button
            type="button"
            class="min-h-[44px] lg:min-h-[36px] px-2 py-1 text-xs bg-botex-800 hover:bg-botex-700 text-slate-300 rounded font-medium transition"
            @click="confirmDelete = false"
          >
            {{ locale === 'pl' ? 'Anuluj' : 'Cancel' }}
          </button>
        </template>
      </div>
    </div>

    <!-- Tags -->
    <div v-if="entry.tags && entry.tags.length > 0" class="flex flex-wrap gap-2 lg:gap-1.5">
      <button
        v-for="tag in entry.tags"
        :key="tag"
        type="button"
        class="text-xs font-mono min-h-[44px] max-w-full min-w-0 inline-flex items-center px-2.5 py-0.5 lg:min-h-0 lg:px-2 lg:py-0.5 rounded-md bg-botex-950 text-slate-300 border border-botex-800 hover:border-cyan-600 hover:text-cyan-300 transition cursor-pointer"
        :title="locale === 'pl' ? 'Filtruj po tym tagu' : 'Filter by this tag'"
        @click="emit('select-tag', tag)"
      >
        <span class="min-w-0 max-w-full break-words text-left">#{{ tag }}</span>
      </button>
    </div>

    <!-- Outbound Wikilinks -->
    <div v-if="entry.links && entry.links.length > 0" class="flex flex-wrap items-center gap-2 lg:gap-1.5 text-xs font-mono text-cyan-400">
      <span class="text-slate-400 text-xs">{{ t('memory.card.links') }}</span>
      <button
        v-for="l in entry.links"
        :key="l"
        type="button"
        class="min-h-[44px] max-w-full min-w-0 inline-flex items-center px-2.5 py-0.5 lg:min-h-0 lg:px-2 lg:py-0.5 rounded bg-botex-950/80 border border-cyan-900/60 text-cyan-300 hover:bg-botex-800 hover:text-cyan-200 hover:border-cyan-600 transition cursor-pointer"
        :title="locale === 'pl' ? 'Otwórz powiązaną notatkę' : 'Open linked note'"
        @click="emit('select-link', l)"
      >
        <span class="min-w-0 max-w-full break-words text-left">[[{{ l }}]]</span>
      </button>
    </div>

    <!-- Content Preview / Full -->
    <div :class="['overflow-hidden transition-all text-xs text-slate-200', expanded ? 'max-h-none' : 'max-h-24 relative']">
      <p v-if="!expanded" class="leading-relaxed break-words text-slate-200">
        {{ previewText }}
      </p>
      <MarkdownViewer v-else :content="fullContent" @navigate-wikilink="(id) => emit('select-link', id)" />
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed } from 'vue'
import { Trash2 as Trash2Icon } from 'lucide-vue-next'
import type { MemoryEntry } from '../../api/types'
import { useI18n } from '../../i18n'
import Badge from '../common/Badge.vue'
import ProvenanceBadge from './ProvenanceBadge.vue'
import MarkdownViewer from '../common/MarkdownViewer.vue'

const props = defineProps<{
  entry: MemoryEntry
}>()

const emit = defineEmits<{
  (e: 'select'): void
  (e: 'delete'): void
  (e: 'select-link', id: string): void
  (e: 'select-tag', tag: string): void
  (e: 'select-project', project: string): void
}>()

const { locale, t } = useI18n()

const expanded = ref(false)
const confirmDelete = ref(false)

const fullContent = computed(() => props.entry.content || props.entry.preview || '')
const previewText = computed(() => {
  const source = (props.entry.preview || props.entry.content || '').slice(0, 1600)
  const cleaned = source
    .replace(/<untrusted_memory_content[^>]*>/g, '')
    .replace(/<\/untrusted_memory_content>/g, '')
    .replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
    .replace(/\[\[([^\]|]+)(?:\|([^\]]+))?\]\]/g, (_match: string, target: string, label?: string) => label || target)
    .replace(/^\s{0,3}#{1,6}\s+/gm, '')
    .replace(/^\s*>\s?/gm, '')
    .replace(/^\s*(?:[-*+]|\d+\.)\s+/gm, '')
    .replace(/```(?:\w+)?/g, '')
    .replace(/`([^`]+)`/g, '$1')
    .replace(/(\*\*|__)(.*?)\1/g, '$2')
    .replace(/(\*|_)(.*?)\1/g, '$2')
    .replace(/~~(.*?)~~/g, '$1')
    .replace(/\s+/g, ' ')
    .trim()
  if (!cleaned) return t('memory.card.noPreview')
  return cleaned.length > 320 ? `${cleaned.slice(0, 320).trimEnd()}…` : cleaned
})

const kindBadgeVariant = computed(() => {
  switch (props.entry.kind) {
    case 'decision':
      return 'info'
    case 'lesson':
      return 'warning'
    case 'bug':
      return 'danger'
    case 'handoff':
      return 'success'
    default:
      return 'default'
  }
})
</script>
