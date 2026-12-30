<template>
  <Modal
    :is-open="Boolean(target)"
    :title="t('backlog.promote.title')"
    max-width="md"
    @close="emit('close')"
  >
    <form v-if="target" class="space-y-4" @submit.prevent="onSubmit">
      <p class="rounded-lg border border-amber-500/30 bg-amber-950/30 p-3 text-xs leading-relaxed text-amber-100">
        {{ t('backlog.promote.consequence') }}
      </p>

      <div>
        <label for="promote-goal" class="mb-1 block font-mono text-xs font-semibold uppercase tracking-wider text-slate-300">
          {{ t('backlog.promote.goal') }}
        </label>
        <textarea
          id="promote-goal"
          v-model="form.goal"
          rows="3"
          required
          :placeholder="t('backlog.promote.goal_placeholder')"
          class="w-full rounded-lg border border-botex-700 bg-botex-950 px-3 py-2 text-base text-slate-100 placeholder:text-slate-400 focus:border-sky-400 focus:outline-none sm:text-xs"
        ></textarea>
      </div>

      <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <div>
          <label for="promote-workspace" class="mb-1 block font-mono text-xs font-semibold uppercase tracking-wider text-slate-300">
            {{ t('backlog.promote.workspace') }}
          </label>
          <input
            id="promote-workspace"
            v-model="form.workspace_id"
            type="text"
            :placeholder="t('backlog.promote.workspace_placeholder')"
            class="min-h-[44px] w-full rounded-lg border border-botex-700 bg-botex-950 px-3 py-1.5 font-mono text-base text-slate-100 placeholder:text-slate-400 focus:border-sky-400 focus:outline-none sm:text-xs lg:min-h-[36px]"
          />
        </div>

        <div>
          <label for="promote-mode" class="mb-1 block font-mono text-xs font-semibold uppercase tracking-wider text-slate-300">
            {{ t('backlog.promote.mode') }}
          </label>
          <select
            id="promote-mode"
            v-model="form.mode"
            class="min-h-[44px] w-full rounded-lg border border-botex-700 bg-botex-950 px-3 py-1.5 text-base text-slate-100 focus:border-sky-400 focus:outline-none sm:text-xs lg:min-h-[36px]"
          >
            <option value="readonly">{{ t('backlog.promote.mode.readonly') }}</option>
            <option value="edit">{{ t('backlog.promote.mode.edit') }}</option>
            <option value="destructive">{{ t('backlog.promote.mode.destructive') }}</option>
            <option value="full">{{ t('backlog.promote.mode.full') }}</option>
          </select>
        </div>
      </div>
    </form>

    <template #footer>
      <Button variant="secondary" size="sm" @click="emit('close')">{{ t('cancel') }}</Button>
      <Button
        variant="primary"
        size="sm"
        :disabled="!form.goal.trim()"
        :loading="busy"
        @click="onSubmit"
      >
        {{ t('backlog.promote.confirm') }}
      </Button>
    </template>
  </Modal>
</template>

<script setup lang="ts">
import { ref, watch } from 'vue'
import type { BacklogItem } from '../../api/types'
import { useI18n } from '../../i18n'
import Modal from '../common/Modal.vue'
import Button from '../common/Button.vue'
import { parseBacklogPayload } from './BacklogRail.vue'

export interface PromoteBacklogFormPayload {
  goal: string
  workspace_id: string
  mode_request: string
}

const props = defineProps<{
  target: BacklogItem | null
  busy: boolean
}>()

const emit = defineEmits<{
  close: []
  confirm: [payload: PromoteBacklogFormPayload]
}>()

const { t } = useI18n()

const form = ref<{ goal: string; workspace_id: string; mode: string }>({
  goal: '',
  workspace_id: '',
  mode: 'readonly'
})

watch(
  () => props.target,
  (item) => {
    if (!item) return
    const parsed = parseBacklogPayload(item)
    const parsedGoal = typeof parsed.goal === 'string' && parsed.goal.trim() ? parsed.goal.trim() : ''
    const parsedWs =
      typeof parsed.workspace_id === 'string' && parsed.workspace_id.trim()
        ? parsed.workspace_id.trim()
        : ''
    const parsedMode =
      typeof parsed.mode_request === 'string' &&
      ['readonly', 'edit', 'destructive', 'full'].includes(parsed.mode_request.trim())
        ? parsed.mode_request.trim()
        : 'readonly'
    form.value = {
      goal: parsedGoal || item.transcript_masked || item.item_id,
      workspace_id: parsedWs || item.workspace_id || item.repo_hint || '',
      mode: parsedMode
    }
  },
  { immediate: true }
)

function onSubmit(): void {
  if (!props.target || !form.value.goal.trim()) return
  emit('confirm', {
    goal: form.value.goal.trim(),
    workspace_id: form.value.workspace_id.trim(),
    mode_request: form.value.mode
  })
}
</script>
