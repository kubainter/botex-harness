<template>
  <Teleport to="body">
    <Transition
      enter-active-class="transition duration-150 ease-out"
      enter-from-class="opacity-0"
      enter-to-class="opacity-100"
      leave-active-class="transition duration-100 ease-in"
      leave-from-class="opacity-100"
      leave-to-class="opacity-0"
    >
      <div
        v-if="isOpen"
        class="fixed inset-0 z-[10010] bg-botex-950/85 backdrop-blur-sm flex items-end sm:items-center justify-center p-0 sm:p-4"
        role="dialog"
        aria-modal="true"
        :aria-label="t('models.title')"
        @click.self="close"
      >
        <div
          class="w-full sm:max-w-2xl bg-botex-900 border-t sm:border border-botex-700 rounded-t-2xl sm:rounded-xl shadow-2xl text-slate-100 flex flex-col max-h-[88dvh] sm:max-h-[82dvh] px-safe pb-safe overflow-hidden"
          @keydown="handleKeydown"
        >
          <!-- Top Header & Search Input -->
          <div class="p-3.5 sm:p-4 border-b border-botex-800 space-y-3 bg-botex-900">
            <div class="flex items-center justify-between gap-2">
              <div>
                <h3 class="text-sm font-semibold text-slate-100 tracking-tight">
                  {{ t('models.title') }}
                </h3>
                <p class="text-xs text-slate-300 mt-0.5">
                  {{ t('models.subtitle') }}<template v-if="availableModels.length > 0"> ({{ filteredModels.length }} / {{ availableModels.length }})</template>
                </p>
              </div>
              <div class="flex items-center space-x-1.5">
                <button
                  type="button"
                  :title="t('models.refresh')"
                  :aria-label="t('models.refresh')"
                  class="min-w-[44px] min-h-[44px] lg:min-w-[36px] lg:min-h-[36px] px-2.5 rounded-lg bg-botex-950 hover:bg-botex-800 border border-botex-700 text-slate-300 hover:text-white transition flex items-center justify-center"
                  @click="onRefresh"
                >
                  <RefreshCwIcon class="w-3.5 h-3.5" :class="{ 'animate-spin': isLoading }" aria-hidden="true" />
                </button>
                <button
                  type="button"
                  :aria-label="t('models.close')"
                  class="min-w-[44px] min-h-[44px] lg:min-w-[36px] lg:min-h-[36px] px-2.5 rounded-lg bg-botex-950 hover:bg-botex-800 border border-botex-700 text-slate-300 hover:text-white transition flex items-center justify-center"
                  @click="close"
                >
                  <XIcon class="w-4 h-4" aria-hidden="true" />
                </button>
              </div>
            </div>

            <!-- Search & Filter Controls (only when models are available) -->
            <template v-if="availableModels.length > 0">
              <!-- Search Input -->
              <div class="relative">
                <SearchIcon class="w-4 h-4 text-slate-400 absolute left-3.5 top-1/2 -translate-y-1/2 pointer-events-none" aria-hidden="true" />
                <input
                  ref="searchInputRef"
                  v-model="searchQuery"
                  type="text"
                  :placeholder="t('models.search.placeholder')"
                  :aria-label="t('models.search.placeholder')"
                  class="w-full min-h-[44px] lg:min-h-[36px] bg-botex-950 border border-botex-700 rounded-lg pl-10 pr-20 py-2 text-base sm:text-sm text-slate-100 placeholder-slate-400 focus:outline-none focus:border-sky-500 focus:ring-1 focus:ring-sky-500 font-sans"
                />
                <button
                  v-if="searchQuery"
                  type="button"
                  class="absolute right-2.5 top-1/2 -translate-y-1/2 min-h-[32px] px-2.5 py-1 text-xs font-mono text-slate-300 hover:text-white bg-botex-800 rounded flex items-center"
                  @click="searchQuery = ''"
                >
                  Clear
                </button>
                <span
                  v-else
                  class="hidden sm:inline-block absolute right-3 top-1/2 -translate-y-1/2 px-1.5 py-0.5 text-xs font-mono text-slate-400 bg-botex-900 border border-botex-700 rounded"
                >
                  ESC
                </span>
              </div>

              <!-- Provider Filter Pills / Tabs -->
              <div
                class="flex items-center gap-1.5 overflow-x-auto pb-0.5 no-scrollbar"
                role="tablist"
                @wheel="onWheelScrollX"
              >
                <button
                  v-for="pTab in providerTabs"
                  :key="pTab.id"
                  type="button"
                  role="tab"
                  :aria-selected="activeProvider === pTab.id"
                  :class="[
                    'min-h-[40px] lg:min-h-[36px] px-2.5 py-1 rounded-md text-xs font-mono font-medium whitespace-nowrap transition border flex items-center space-x-1.5 shrink-0',
                    activeProvider === pTab.id
                      ? 'bg-emerald-500/15 text-emerald-300 border-emerald-500/50 font-semibold'
                      : 'bg-botex-950 text-slate-400 border-botex-800 hover:border-botex-700 hover:text-white'
                  ]"
                  @click="activeProvider = pTab.id"
                >
                  <span>{{ pTab.label }}</span>
                  <span
                    class="text-xs font-mono tabular-nums px-1 py-px rounded"
                    :class="activeProvider === pTab.id ? 'bg-emerald-500/20 text-emerald-200' : 'bg-botex-900 text-slate-400'"
                  >
                    {{ pTab.count }}
                  </span>
                </button>
              </div>

              <!-- Category Filter Pills / Tabs -->
              <div
                class="flex items-center gap-1.5 overflow-x-auto pb-0.5 no-scrollbar"
                role="tablist"
                @wheel="onWheelScrollX"
              >
                <button
                  v-for="tab in categoryTabs"
                  :key="tab.id"
                  type="button"
                  role="tab"
                  :aria-selected="activeCategory === tab.id"
                  :class="[
                    'min-h-[40px] lg:min-h-[36px] px-3 py-1.5 rounded-lg text-xs font-medium whitespace-nowrap transition border flex items-center space-x-1.5 shrink-0',
                    activeCategory === tab.id
                      ? 'bg-sky-500/15 text-sky-300 border-sky-500/50 font-semibold'
                      : 'bg-botex-950 text-slate-300 border-botex-800 hover:border-botex-700 hover:text-white'
                  ]"
                  @click="setCategory(tab.id)"
                >
                  <span>{{ tab.label }}</span>
                  <span
                    class="text-xs font-mono tabular-nums px-1.5 py-px rounded"
                    :class="activeCategory === tab.id ? 'bg-sky-500/20 text-sky-200' : 'bg-botex-900 text-slate-400'"
                  >
                    {{ tab.count }}
                  </span>
                </button>
              </div>
            </template>
          </div>

          <!-- Stale catalog warning -->
          <div
            v-if="effectiveStale"
            role="status"
            class="mx-3.5 sm:mx-4 mt-3 px-3 py-2 rounded-lg bg-amber-950/60 border border-amber-500/40 flex items-center gap-2 text-xs text-amber-200"
          >
            <AlertTriangleIcon class="w-3.5 h-3.5 text-amber-400 shrink-0" aria-hidden="true" />
            <span class="flex-1">{{ t('models.stale') }}</span>
            <button
              type="button"
              :disabled="isLoading"
              class="min-h-[44px] lg:min-h-[36px] px-2.5 py-1 rounded-md bg-amber-900/60 hover:bg-amber-800/70 border border-amber-400/40 text-xs font-medium text-amber-100 transition flex items-center gap-1.5 shrink-0 disabled:opacity-50"
              @click="onRefresh"
            >
              <RefreshCwIcon class="w-3.5 h-3.5 shrink-0" :class="{ 'animate-spin': isLoading }" aria-hidden="true" />
              <span>{{ t('models.refresh') }}</span>
            </button>
          </div>

          <!-- Skeleton Loader when refreshing empty list -->
          <div v-if="isLoading && models.length === 0" class="p-4 space-y-2.5 overflow-y-auto flex-1" aria-hidden="true">
            <div
              v-for="n in 5"
              :key="n"
              class="h-16 rounded-lg bg-botex-950 border border-botex-800 p-3 animate-pulse flex items-center justify-between"
            >
              <div class="space-y-2 w-2/3">
                <div class="h-3.5 bg-botex-800 rounded w-1/2"></div>
                <div class="h-2.5 bg-botex-800 rounded w-3/4"></div>
              </div>
              <div class="h-6 bg-botex-800 rounded w-20"></div>
            </div>
          </div>

          <!-- Unauthenticated / Empty State when availableModels is 0 and not loading -->
          <div
            v-else-if="availableModels.length === 0"
            class="flex-1 p-8 sm:p-12 text-center flex flex-col items-center justify-center space-y-4 my-auto bg-botex-950/60"
          >
            <div class="w-12 h-12 rounded-full bg-botex-900 border border-botex-700 flex items-center justify-center text-slate-300">
              <LockIcon class="w-6 h-6 text-slate-400" aria-hidden="true" />
            </div>
            <div class="space-y-1.5 max-w-sm">
              <h4 class="text-sm font-semibold text-slate-100">
                {{ t('models.auth_required') }}
              </h4>
              <p class="text-xs text-slate-300 leading-relaxed">
                {{ t('models.auth_required_desc') }}
              </p>
            </div>
          </div>

          <!-- Models List -->
          <div
            v-else
            ref="listContainerRef"
            class="flex-1 overflow-y-auto overscroll-contain divide-y divide-botex-800/70 bg-botex-950/60"
            role="listbox"
            :aria-activedescendant="visibleModels.length > 0 ? `model-opt-${highlightedIndex}` : undefined"
          >
            <div
              v-if="filteredModels.length === 0"
              class="p-10 text-center space-y-3"
            >
              <p class="text-sm font-medium text-slate-200">{{ t('models.empty') }}</p>
              <button
                type="button"
                class="min-h-[44px] lg:min-h-[36px] px-3.5 py-1.5 rounded-lg bg-botex-800 hover:bg-botex-700 text-xs text-slate-200 border border-botex-700 transition"
                @click="resetFilters"
              >
                Reset filters
              </button>
            </div>

            <div
              v-for="(item, idx) in visibleModels"
              :key="`${item.provider}:${item.id}`"
              :id="`model-opt-${idx}`"
              :ref="(el) => setItemRef(el, idx)"
              role="option"
              tabindex="-1"
              :aria-selected="isSelected(item)"
              :class="[
                'relative w-full text-left px-4 py-3 transition flex flex-col sm:flex-row sm:items-center justify-between gap-2.5 focus:outline-none cursor-pointer',
                idx === highlightedIndex
                  ? 'bg-botex-800/90 border-l-2 border-l-sky-400'
                  : isSelected(item)
                  ? 'bg-sky-950/25 border-l-2 border-l-emerald-400'
                  : 'hover:bg-botex-900/80'
              ]"
              @mouseenter="highlightedIndex = idx"
              @click="chooseModel(item)"
            >
              <!-- Left Column: Readable Name + Mono Slug -->
              <div class="min-w-0 flex-1">
                <div class="flex items-center space-x-2">
                  <span class="text-sm font-semibold text-slate-100 truncate">
                    {{ item.name }}
                  </span>
                  <CheckIcon
                    v-if="isSelected(item)"
                    class="w-4 h-4 text-emerald-400 shrink-0"
                    aria-hidden="true"
                  />
                </div>
                <div class="font-mono text-xs text-slate-400 truncate mt-0.5">
                  {{ item.id }}
                </div>
              </div>

              <!-- Right Column: Badges (Provider, Cost, Context Window) -->
              <div class="flex flex-wrap items-center gap-1.5 shrink-0">
                <!-- Provider Badge -->
                <span
                  :class="[
                    'px-2 py-0.5 rounded text-xs font-mono font-medium border',
                    providerBadgeClass(item.provider)
                  ]"
                >
                  {{ formatProviderLabel(item.provider) }}
                </span>

                <!-- Cost Badge -->
                <span
                  v-if="item.is_free"
                  class="px-2 py-0.5 rounded text-xs font-mono tabular-nums font-semibold bg-emerald-950/80 text-emerald-300 border border-emerald-500/40"
                >
                  FREE (0.00$)
                </span>
                <span
                  v-else
                  class="px-2 py-0.5 rounded text-xs font-mono tabular-nums font-medium bg-botex-900 text-slate-200 border border-botex-700"
                >
                  {{ formatPriceLabel(item) }}
                </span>

                <!-- Context Window Pill -->
                <span
                  class="px-2 py-0.5 rounded text-xs font-mono tabular-nums text-slate-300 bg-botex-900 border border-botex-800"
                  :title="t('models.max_context')"
                >
                  {{ formatContextWindow(item.context_length) }}
                </span>

                <!-- Model Info Trigger -->
                <button
                  type="button"
                  :class="[
                    'min-h-[36px] min-w-[36px] p-1.5 rounded transition shrink-0 flex items-center justify-center',
                    infoOpenKey === modelKey(item)
                      ? 'text-cyan-300 bg-cyan-500/15'
                      : 'text-slate-400 hover:text-cyan-300 hover:bg-botex-800'
                  ]"
                  :aria-label="t('models.info_title')"
                  :aria-expanded="infoOpenKey === modelKey(item)"
                  @click.stop.prevent="toggleInfo(item, $event)"
                >
                  <InfoIcon class="w-3.5 h-3.5" aria-hidden="true" />
                </button>
              </div>

              <!-- Model Info Popover -->
              <div
                v-if="infoOpenKey === modelKey(item)"
                :class="[
                  'absolute right-3 z-30 w-72 max-w-[calc(100vw-3rem)] rounded-xl border border-botex-700 bg-botex-950/95 backdrop-blur-md shadow-2xl p-3 space-y-2.5 text-left cursor-default',
                  idx >= visibleModels.length - 2 ? 'bottom-full mb-1' : 'top-full mt-1'
                ]"
                @click.stop
                @mouseenter.stop
              >
                <div class="flex items-center justify-between gap-2">
                  <span class="text-xs font-semibold text-slate-100 truncate">{{ item.name }}</span>
                  <span class="text-xs font-mono text-slate-400 shrink-0">{{ formatProviderLabel(item.provider) }}</span>
                </div>
                <div class="flex flex-wrap gap-1">
                  <span
                    v-for="mod in inferModality(item)"
                    :key="mod"
                    :title="t('models.info_inferred')"
                    class="px-1.5 py-0.5 rounded text-xs font-mono bg-violet-500/15 text-violet-300 border border-violet-500/30 uppercase"
                  >~{{ mod }}</span>
                  <span
                    v-if="item.supports_tools"
                    class="px-1.5 py-0.5 rounded text-xs font-mono bg-sky-500/15 text-sky-300 border border-sky-500/30"
                  >TOOLS</span>
                  <span
                    v-if="isReasoningModel(item)"
                    class="px-1.5 py-0.5 rounded text-xs font-mono bg-amber-500/15 text-amber-300 border border-amber-500/30"
                  >REASONING</span>
                  <span
                    v-if="item.is_zdr_compliant"
                    class="px-1.5 py-0.5 rounded text-xs font-mono bg-emerald-500/15 text-emerald-300 border border-emerald-500/30"
                  >ZDR</span>
                  <span
                    v-if="item.is_free"
                    class="px-1.5 py-0.5 rounded text-xs font-mono bg-emerald-500/15 text-emerald-300 border border-emerald-500/30"
                  >FREE</span>
                </div>
                <div v-if="recommendedFor(item).length" class="text-xs text-slate-300">
                  <span class="text-slate-400">{{ t('models.info_recommended') }}:</span>
                  {{ recommendedFor(item).join(', ') }}
                </div>
                <div class="grid grid-cols-3 gap-1.5 text-center text-xs font-mono tabular-nums">
                  <div class="bg-botex-900 rounded p-1.5 border border-botex-800">
                    <div class="text-slate-400 uppercase">{{ t('models.ctx') }}</div>
                    <div class="text-slate-200 font-semibold">{{ formatContextWindow(item.context_length) }}</div>
                  </div>
                  <div class="bg-botex-900 rounded p-1.5 border border-botex-800">
                    <div class="text-slate-400 uppercase">{{ t('models.input_cost') }}</div>
                    <div class="text-slate-200 font-semibold">{{ item.is_free ? '$0' : '$' + (item.pricing?.prompt_per_m ?? 0).toFixed(2) }}</div>
                  </div>
                  <div class="bg-botex-900 rounded p-1.5 border border-botex-800">
                    <div class="text-slate-400 uppercase">{{ t('models.output_cost') }}</div>
                    <div class="text-slate-200 font-semibold">{{ item.is_free ? '$0' : '$' + (item.pricing?.completion_per_m ?? 0).toFixed(2) }}</div>
                  </div>
                </div>
                <div class="text-xs font-mono text-slate-400 break-all">{{ item.id }}</div>
              </div>
            </div>
          </div>

          <!-- Footer Keyboard Hint -->
          <div class="px-4 py-2.5 bg-botex-900 border-t border-botex-800 flex items-center justify-between text-xs text-slate-300 font-mono">
            <span class="hidden sm:inline">{{ t('models.select_hint') }}</span>
            <span class="sm:hidden">{{ t('models.tap_to_select') }}</span>
            <span>{{ availableModels.length }} catalog models</span>
          </div>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>

<script setup lang="ts">
import { ref, computed, watch, nextTick } from 'vue'
import type { CatalogModel } from '../../api/types'
import { useI18n } from '../../i18n'
import {
  Search as SearchIcon,
  X as XIcon,
  RefreshCw as RefreshCwIcon,
  Check as CheckIcon,
  Lock as LockIcon,
  Info as InfoIcon,
  AlertTriangle as AlertTriangleIcon
} from 'lucide-vue-next'

export type ModelCategory = 'all' | 'free' | 'cheap' | 'reasoning' | 'coding'

const props = withDefaults(
  defineProps<{
    isOpen: boolean
    models: CatalogModel[]
    selectedModel: string
    selectedProvider?: string
    isLoading?: boolean
    catalogStale?: boolean
    isStale?: boolean
    allowedProviders?: string[]
    excludeProviders?: string[]
  }>(),
  {
    selectedProvider: '',
    isLoading: false,
    catalogStale: false,
    isStale: false,
    allowedProviders: () => [],
    excludeProviders: () => []
  }
)

const effectiveStale = computed(() => Boolean(props.catalogStale || props.isStale))

const availableModels = computed<CatalogModel[]>(() => {
  return props.models.filter((m) => {
    if (props.excludeProviders && props.excludeProviders.length > 0 && props.excludeProviders.includes(m.provider)) {
      return false
    }
    if (props.allowedProviders && props.allowedProviders.length > 0 && !props.allowedProviders.includes(m.provider)) {
      return false
    }
    return true
  })
})

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'select', model: CatalogModel): void
  (e: 'refresh'): void
}>()

const { t } = useI18n()

const searchQuery = ref('')
const activeCategory = ref<ModelCategory>('all')
const activeProvider = ref<string>('all')
const highlightedIndex = ref(0)
const searchInputRef = ref<HTMLInputElement | null>(null)
const listContainerRef = ref<HTMLElement | null>(null)
const itemRefs = ref<Record<number, HTMLElement | null>>({})

function onWheelScrollX(e: WheelEvent) {
  const el = e.currentTarget as HTMLElement | null
  if (el) el.scrollLeft += e.deltaY || e.deltaX
}

function setItemRef(el: any, idx: number) {
  if (el) {
    itemRefs.value[idx] = el as HTMLElement
  }
}

function isReasoningModel(m: CatalogModel): boolean {
  const s = `${m.id} ${m.name}`.toLowerCase()
  return (
    s.includes('r1') ||
    s.includes('thinking') ||
    s.includes('reason') ||
    s.includes('/o1') ||
    s.includes('/o3') ||
    s.includes('/o4') ||
    s.includes('qwq') ||
    s.includes('opus') ||
    s.includes('ultra')
  )
}

function isCodingModel(m: CatalogModel): boolean {
  const s = `${m.id} ${m.name}`.toLowerCase()
  return (
    s.includes('coder') ||
    s.includes('code') ||
    s.includes('codestral') ||
    s.includes('devstral') ||
    s.includes('starcoder') ||
    s.includes('laguna') ||
    s.includes('sonnet') ||
    s.includes('deepseek-v3') ||
    s.includes('deepseek-v4') ||
    s.includes('gpt-4.1') ||
    s.includes('gpt-4o')
  )
}

function isUltraCheapModel(m: CatalogModel): boolean {
  if (m.is_free) return true
  const promptRate = m.pricing?.prompt_per_m ?? 0
  return promptRate > 0 && promptRate <= 0.1
}

function matchesCategory(m: CatalogModel, cat: ModelCategory): boolean {
  switch (cat) {
    case 'free':
      return m.is_free || m.provider === 'openrouter-free' || m.provider === 'ollama'
    case 'cheap':
      return isUltraCheapModel(m)
    case 'reasoning':
      return isReasoningModel(m)
    case 'coding':
      return isCodingModel(m)
    default:
      return true
  }
}

const infoOpenKey = ref<string | null>(null)
const modelKey = (m: CatalogModel) => `${m.provider}:${m.id}`

function toggleInfo(item: CatalogModel, ev: Event) {
  ev.stopPropagation()
  const k = modelKey(item)
  infoOpenKey.value = infoOpenKey.value === k ? null : k
}

function inferModality(m: CatalogModel): string[] {
  const s = `${m.id} ${m.name}`.toLowerCase()
  const mods = new Set<string>()
  if (/vision|-vl\b|llava|minicpm-v|pixtral|gemini|claude|gpt-4o|gpt-5|o3|o4/.test(s)) mods.add('vision')
  if (/embed|bge-|e5-|gte-/.test(s)) mods.add('embedding')
  if (/image|flux|dall-e|stable-diffusion|sdxl|imagen|banana/.test(s)) mods.add('image')
  if (/whisper|tts|audio|bark|melo|seamless/.test(s)) mods.add('audio')
  if (/video|veo|sora|kling|hunyuan-video/.test(s)) mods.add('video')
  if (!mods.size) mods.add('text')
  return [...mods]
}

function recommendedFor(m: CatalogModel): string[] {
  return (['coding', 'reasoning', 'cheap', 'free'] as ModelCategory[]).filter((c) =>
    matchesCategory(m, c)
  )
}

function normalizeSearchText(str: string): string {
  return str.toLowerCase().replace(/[-_/:()]/g, ' ').replace(/\s+/g, ' ').trim()
}

const providerFilteredModels = computed(() =>
  activeProvider.value === 'all'
    ? availableModels.value
    : availableModels.value.filter((m) => m.provider === activeProvider.value)
)

const categoryFilteredModels = computed(() =>
  availableModels.value.filter((m) => matchesCategory(m, activeCategory.value))
)

const providerTabs = computed(() => {
  const base = categoryFilteredModels.value
  const providers = Array.from(new Set(base.map((m) => m.provider))).filter(Boolean)
  const tabs = [
    { id: 'all', label: t('models.all_providers'), count: base.length }
  ]
  for (const p of providers) {
    tabs.push({
      id: p,
      label: formatProviderLabel(p),
      count: base.filter((m) => m.provider === p).length
    })
  }
  return tabs
})

const categoryTabs = computed(() => {
  const base = providerFilteredModels.value
  return [
    { id: 'all' as ModelCategory, label: t('models.filter.all'), count: base.length },
    {
      id: 'free' as ModelCategory,
      label: t('models.filter.free'),
      count: base.filter((m) => matchesCategory(m, 'free')).length
    },
    {
      id: 'cheap' as ModelCategory,
      label: t('models.filter.cheap'),
      count: base.filter((m) => matchesCategory(m, 'cheap')).length
    },
    {
      id: 'reasoning' as ModelCategory,
      label: t('models.filter.reasoning'),
      count: base.filter((m) => matchesCategory(m, 'reasoning')).length
    },
    {
      id: 'coding' as ModelCategory,
      label: t('models.filter.coding'),
      count: base.filter((m) => matchesCategory(m, 'coding')).length
    }
  ]
})

const filteredModels = computed<CatalogModel[]>(() => {
  const qRaw = searchQuery.value.trim().toLowerCase()
  const qNorm = normalizeSearchText(qRaw)
  const qTokens = qNorm ? qNorm.split(' ') : []

  return providerFilteredModels.value.filter((m) => {
    if (!matchesCategory(m, activeCategory.value)) return false
    if (!qRaw) return true

    const haystackRaw = `${m.name} ${m.id} ${m.provider} ${formatProviderLabel(m.provider)}`.toLowerCase()
    if (haystackRaw.includes(qRaw)) return true

    const haystackNorm = normalizeSearchText(haystackRaw)
    return qTokens.every((tok) => haystackNorm.includes(tok))
  })
})

// Render up to 150 items at once for instant DOM responsiveness across 500+ models
const visibleModels = computed<CatalogModel[]>(() => {
  return filteredModels.value.slice(0, 150)
})

let restoreFocusEl: HTMLElement | null = null

watch(
  () => props.isOpen,
  async (open) => {
    if (open) {
      restoreFocusEl = (document.activeElement as HTMLElement | null) ?? null
      highlightedIndex.value = 0
      infoOpenKey.value = null
      await nextTick()
      searchInputRef.value?.focus()
    } else if (restoreFocusEl) {
      restoreFocusEl.focus()
      restoreFocusEl = null
    }
  }
)

watch([searchQuery, activeCategory, activeProvider], () => {
  highlightedIndex.value = 0
})

function setCategory(cat: ModelCategory) {
  activeCategory.value = cat
  searchInputRef.value?.focus()
}

function resetFilters() {
  searchQuery.value = ''
  activeCategory.value = 'all'
  activeProvider.value = 'all'
  searchInputRef.value?.focus()
}

function isSelected(item: CatalogModel): boolean {
  if (props.selectedProvider) {
    return item.id === props.selectedModel && item.provider === props.selectedProvider
  }
  return item.id === props.selectedModel
}

function chooseModel(item: CatalogModel) {
  emit('select', item)
  emit('close')
}

function close() {
  emit('close')
}

function onRefresh() {
  emit('refresh')
}

function scrollHighlightedIntoView() {
  const el = itemRefs.value[highlightedIndex.value]
  if (el && typeof el.scrollIntoView === 'function') {
    el.scrollIntoView({ block: 'nearest' })
  }
}

function handleKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape') {
    e.preventDefault()
    // Dismiss the open info popover first; only a second Escape closes the modal.
    if (infoOpenKey.value) {
      infoOpenKey.value = null
    } else {
      close()
    }
    return
  }
  const len = visibleModels.value.length
  if (len === 0) return

  if (e.key === 'ArrowDown') {
    e.preventDefault()
    highlightedIndex.value = (highlightedIndex.value + 1) % len
    nextTick(scrollHighlightedIntoView)
  } else if (e.key === 'ArrowUp') {
    e.preventDefault()
    highlightedIndex.value = (highlightedIndex.value - 1 + len) % len
    nextTick(scrollHighlightedIntoView)
  } else if (e.key === 'Enter') {
    e.preventDefault()
    const picked = visibleModels.value[highlightedIndex.value]
    if (picked) {
      chooseModel(picked)
    }
  }
}

function formatProviderLabel(provider: string): string {
  switch (provider) {
    case 'openrouter-free':
      return 'OpenRouter Free'
    case 'openrouter':
      return 'OpenRouter'
    case 'nvidia':
      return 'NVIDIA NIM'
    case 'ollama':
      return 'Ollama (Lokalny Bielik)'
    case 'google':
      return 'Google AI Studio'
    case 'vertex':
      return 'Vertex AI'
    default:
      return provider
  }
}

function providerBadgeClass(provider: string): string {
  switch (provider) {
    case 'openrouter-free':
      return 'bg-emerald-950/60 text-emerald-300 border-emerald-600/40'
    case 'nvidia':
      return 'bg-lime-950/60 text-lime-300 border-lime-600/40'
    case 'ollama':
      return 'bg-purple-950/60 text-purple-300 border-purple-600/40'
    case 'google':
      return 'bg-blue-950/60 text-blue-300 border-blue-600/40'
    case 'vertex':
      return 'bg-amber-950/60 text-amber-300 border-amber-600/40'
    default:
      return 'bg-sky-950/60 text-sky-300 border-sky-600/40'
  }
}

function formatPriceLabel(item: CatalogModel): string {
  if (item.provider === 'nvidia' && item.pricing.prompt_per_m === 0) {
    return 'NIM Quota'
  }
  const p = item.pricing?.prompt_per_m ?? 0
  if (p === 0) return '$0.00 / 1M'
  if (p < 0.01) return `$${p.toFixed(4)} / 1M`
  return `$${p.toFixed(2)} / 1M`
}

function formatContextWindow(ctx: number): string {
  if (!ctx || ctx <= 0) return '32k'
  if (ctx >= 1000000) {
    const m = ctx / 1000000
    return Number.isInteger(m) ? `${m}M` : `${m.toFixed(1)}M`
  }
  return `${Math.round(ctx / 1024)}k`
}
</script>
