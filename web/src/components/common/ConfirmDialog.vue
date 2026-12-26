<template>
  <Modal
    :is-open="open"
    :title="titleText"
    max-width="sm"
    @close="$emit('close')"
  >
    <div role="alertdialog" aria-modal="true" :aria-label="titleText">
      <p v-if="body" class="text-xs sm:text-sm text-slate-300 leading-relaxed">{{ body }}</p>
      <slot />
      <div class="-mx-4 sm:-mx-5 mt-4 px-4 sm:px-5 py-3.5 bg-botex-950/70 border-t border-botex-800 flex items-center justify-end space-x-3">
        <Button
          ref="cancelBtnRef"
          variant="secondary"
          size="sm"
          @click="$emit('close')"
        >
          {{ t('common.confirm.cancel') }}
        </Button>
        <Button
          ref="confirmBtnRef"
          :variant="danger ? 'danger' : 'primary'"
          size="sm"
          :loading="busy"
          @click="$emit('confirm')"
        >
          {{ confirmText }}
        </Button>
      </div>
    </div>
  </Modal>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import Modal from './Modal.vue'
import Button from './Button.vue'
import { useI18n } from '../../i18n'

const props = withDefaults(
  defineProps<{
    open: boolean
    title?: string
    body?: string
    confirmLabel?: string
    danger?: boolean
    busy?: boolean
  }>(),
  {
    title: '',
    body: '',
    confirmLabel: '',
    danger: true,
    busy: false
  }
)

const emit = defineEmits<{
  (e: 'confirm'): void
  (e: 'close'): void
}>()

const { t } = useI18n()

const titleText = computed(() => props.title || t('common.confirm.title'))
const confirmText = computed(() => props.confirmLabel || t('common.confirm.confirm'))

const cancelBtnRef = ref<InstanceType<typeof Button> | null>(null)
const confirmBtnRef = ref<InstanceType<typeof Button> | null>(null)

// Window-capture Escape: stops the hosting modal/drawer from closing on the same keypress.
function onEscCapture(e: KeyboardEvent) {
  if (props.open && e.key === 'Escape') {
    e.stopPropagation()
    emit('close')
  }
}

watch(
  () => props.open,
  async (open) => {
    if (!open) return
    // Modal focuses its panel one tick ahead; the second tick hands focus to the action button.
    await nextTick()
    await nextTick()
    const btn = props.danger ? cancelBtnRef.value : confirmBtnRef.value
    const el = btn?.$el as HTMLElement | null
    el?.focus()
  }
)

onMounted(() => {
  window.addEventListener('keydown', onEscCapture, true)
})

onUnmounted(() => {
  window.removeEventListener('keydown', onEscCapture, true)
})
</script>
