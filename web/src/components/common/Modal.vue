<template>
  <Teleport to="body">
    <Transition
      enter-active-class="transition duration-200 ease-out"
      enter-from-class="opacity-0"
      enter-to-class="opacity-100"
      leave-active-class="transition duration-150 ease-in"
      leave-from-class="opacity-100"
      leave-to-class="opacity-0"
    >
      <div
        v-if="isOpen"
        class="fixed inset-0 z-[10000] overflow-y-auto overscroll-contain bg-botex-950/85 backdrop-blur-sm flex items-end sm:items-center justify-center p-2 sm:p-6"
        @click.self="onBackdropClick"
      >
        <Transition
          enter-active-class="transition duration-150 ease-out"
          enter-from-class="opacity-0 translate-y-4 sm:scale-95 sm:translate-y-2"
          enter-to-class="opacity-100 translate-y-0 sm:scale-100"
          leave-active-class="transition duration-100 ease-in"
          leave-from-class="opacity-100 translate-y-0 sm:scale-100"
          leave-to-class="opacity-0 translate-y-4 sm:scale-95 sm:translate-y-2"
        >
          <div
            v-if="isOpen"
            ref="panelRef"
            role="dialog"
            aria-modal="true"
            :aria-labelledby="titleId"
            tabindex="-1"
            :class="[
              'relative w-full max-w-[calc(100vw-16px)] rounded-2xl sm:rounded-xl bg-botex-900 border border-botex-700 shadow-2xl text-slate-100 flex flex-col max-h-[88dvh] sm:max-h-[90dvh] px-safe pb-safe overflow-hidden',
              maxWidthClass
            ]"
          >
            <!-- Header -->
            <div :id="titleId" class="px-4 sm:px-5 py-3.5 sm:py-4 border-b border-botex-800 flex items-center justify-between gap-3">
              <div>
                <slot name="title">
                  <h3 class="text-sm sm:text-base font-semibold leading-6 text-slate-100">{{ title }}</h3>
                </slot>
                <p v-if="subtitle" class="mt-0.5 text-xs text-slate-300">{{ subtitle }}</p>
              </div>
              <button
                type="button"
                :aria-label="t('common.close')"
                :title="t('common.close')"
                class="min-w-[44px] min-h-[44px] lg:min-w-[36px] lg:min-h-[36px] rounded-lg p-1.5 text-slate-300 hover:text-white hover:bg-botex-800 transition flex items-center justify-center"
                @click="$emit('close')"
              >
                <XIcon class="w-5 h-5" aria-hidden="true" />
              </button>
            </div>

            <!-- Body -->
            <div class="px-4 sm:px-5 py-4 overflow-y-auto overscroll-contain flex-1">
              <slot />
            </div>

            <!-- Footer -->
            <div v-if="$slots.footer" class="px-4 sm:px-5 py-3.5 bg-botex-950/70 border-t border-botex-800 flex items-center justify-end space-x-3">
              <slot name="footer" />
            </div>
          </div>
        </Transition>
      </div>
    </Transition>
  </Teleport>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, useId, watch } from 'vue'
import { X as XIcon } from 'lucide-vue-next'
import { useI18n } from '../../i18n'

const { t } = useI18n()

const props = withDefaults(
  defineProps<{
    isOpen: boolean
    title?: string
    subtitle?: string
    maxWidth?: 'sm' | 'md' | 'lg' | 'xl' | '2xl' | '4xl'
    closeOnBackdrop?: boolean
  }>(),
  {
    title: '',
    maxWidth: 'lg',
    closeOnBackdrop: true
  }
)

const emit = defineEmits<{
  (e: 'close'): void
}>()

const maxWidthClass = computed(() => {
  switch (props.maxWidth) {
    case 'sm':
      return 'max-w-sm'
    case 'md':
      return 'max-w-md'
    case 'xl':
      return 'max-w-xl'
    case '2xl':
      return 'max-w-2xl'
    case '4xl':
      return 'max-w-4xl'
    default:
      return 'max-w-lg'
  }
})

function onBackdropClick() {
  if (props.closeOnBackdrop) {
    emit('close')
  }
}

function onEsc(e: KeyboardEvent) {
  if (e.key === 'Escape' && props.isOpen) {
    emit('close')
  }
}

// Focus containment: Tab/Shift+Tab cycle inside the dialog and the application
// behind it is made inert, so keyboard users can never act on the dimmed page.
const FOCUSABLE_SELECTOR =
  'a[href], button:not([disabled]), textarea:not([disabled]), input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])'

function trapFocus(e: KeyboardEvent) {
  if (!props.isOpen || e.key !== 'Tab') return
  const panel = panelRef.value
  if (!panel) return
  const focusable = Array.from(panel.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR)).filter(
    (el) => el.offsetParent !== null || el === document.activeElement
  )
  if (!focusable.length) {
    e.preventDefault()
    panel.focus()
    return
  }
  const first = focusable[0]
  const last = focusable[focusable.length - 1]
  const active = document.activeElement as HTMLElement | null
  if (e.shiftKey) {
    if (!active || !panel.contains(active) || active === first) {
      e.preventDefault()
      last.focus()
    }
  } else if (!active || !panel.contains(active) || active === last) {
    e.preventDefault()
    first.focus()
  }
}

const appRoot = typeof document !== 'undefined' ? document.getElementById('app') : null

function setBackgroundInert(inert: boolean) {
  if (!appRoot) return
  if (inert) appRoot.setAttribute('inert', '')
  else appRoot.removeAttribute('inert')
}

const titleId = useId()
const panelRef = ref<HTMLElement | null>(null)
let restoreFocusEl: HTMLElement | null = null

// Move focus into the dialog on open and hand it back to the trigger on close,
// so keyboard users never land on the page behind the overlay.
watch(
  () => props.isOpen,
  async (open) => {
    if (open) {
      restoreFocusEl = (document.activeElement as HTMLElement | null) ?? null
      await nextTick()
      setBackgroundInert(true)
      panelRef.value?.focus()
    } else {
      setBackgroundInert(false)
      if (restoreFocusEl) {
        restoreFocusEl.focus()
        restoreFocusEl = null
      }
    }
  }
)

onMounted(() => {
  window.addEventListener('keydown', onEsc)
  window.addEventListener('keydown', trapFocus)
})

onUnmounted(() => {
  window.removeEventListener('keydown', onEsc)
  window.removeEventListener('keydown', trapFocus)
  setBackgroundInert(false)
})
</script>
