<template>
  <Modal
    :is-open="isOpen"
    :title="t('delegateTaskTitle')"
    :subtitle="t('delegateTaskSub')"
    max-width="2xl"
    @close="emit('close')"
  >
    <form class="space-y-4 text-xs" @submit.prevent="handleCreateTask">
      <!-- Task Prompt -->
      <div>
        <label for="task-spec" class="mb-1 block font-medium text-slate-200">{{ t('taskSpecLabel') }}</label>
        <textarea
          id="task-spec"
          v-model="task.task"
          rows="4"
          :required="executorMode !== 'device'"
          :placeholder="t('taskSpecPlaceholder')"
          class="w-full rounded-lg border border-botex-700 bg-botex-950 p-2.5 font-sans text-base text-slate-100 placeholder-slate-400 focus:border-cyan-500 focus:outline-none sm:text-xs"
        ></textarea>
      </div>

      <!-- Executor & Model/Agent -->
      <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <div>
          <label for="task-executor" class="mb-1 block font-medium text-slate-200">{{ t('executorLabel') }}</label>
          <select
            id="task-executor"
            :value="executorMode"
            class="min-h-[44px] w-full rounded-lg border border-botex-700 bg-botex-950 p-2 text-base text-slate-100 lg:min-h-[36px] sm:text-xs"
            @change="emit('update:executorMode', ($event.target as HTMLSelectElement).value as 'botex' | 'device')"
          >
            <option value="botex">{{ t('executorBotex') }}</option>
            <option value="device">
              {{ t('executorDevice') }} ({{ connectedDevices.filter((d) => d.can_delegate).length }})
            </option>
          </select>
        </div>

        <div v-if="executorMode === 'device'">
          <label for="task-device" class="mb-1 block font-medium text-slate-200">{{ t('targetDeviceLabel') }}</label>
          <select
            id="task-device"
            :value="selectedDeviceKey"
            class="min-h-[44px] w-full rounded-lg border border-botex-700 bg-botex-950 p-2 text-base text-slate-100 lg:min-h-[36px] sm:text-xs"
            @change="emit('update:selectedDeviceKey', ($event.target as HTMLSelectElement).value)"
          >
            <option v-if="connectedDevices.length === 0" value="" disabled>{{ t('noDevicesConnected') }}</option>
            <option
              v-for="dev in connectedDevices"
              :key="`${dev.device_id}:${dev.workspace_id}`"
              :value="`${dev.device_id}:${dev.workspace_id}`"
            >
              {{ dev.device_id }} · {{ safeDeviceWorkspaceLabel(dev.workspace_id) }}{{ dev.can_delegate ? '' : ` (${t('tasks.device_locked')})` }}
            </option>
          </select>
        </div>

        <div v-else>
          <span class="mb-1 block font-medium text-slate-200">{{ t('execModelLabel') }}</span>
          <button
            type="button"
            class="flex min-h-[44px] w-full items-center justify-between rounded-lg border border-botex-700 bg-botex-950 px-3 py-2 text-left transition hover:bg-botex-900 lg:min-h-[36px]"
            :aria-label="`${t('execModelLabel')}: ${task.model} (${task.provider || 'openrouter'})`"
            @click="emit('open-model-selector')"
          >
            <div class="min-w-0 pr-2">
              <div class="truncate font-mono text-xs text-slate-100">{{ task.model }}</div>
              <div class="font-mono text-xs uppercase text-slate-400">{{ task.provider || 'openrouter' }}</div>
            </div>
            <span class="shrink-0 rounded border border-botex-700 bg-botex-800 px-2 py-0.5 font-mono text-xs text-cyan-300">
              {{ t('tasks.browse_model') }}
            </span>
          </button>
        </div>
      </div>

      <!-- Optional Server-Side Recipe Selector (botex executor) -->
      <div v-if="executorMode === 'botex'">
        <label for="task-recipe" class="mb-1 block font-medium text-slate-200">{{ t('tasks.recipe.label') }}</label>
        <select
          id="task-recipe"
          v-model="task.recipe"
          :disabled="loadingRecipes"
          class="min-h-[44px] w-full rounded-lg border border-botex-700 bg-botex-950 p-2 text-base text-slate-100 disabled:opacity-50 sm:text-xs lg:min-h-[36px]"
        >
          <option value="">{{ loadingRecipes ? t('tasks.recipe.loading') : t('tasks.recipe.none') }}</option>
          <option v-for="rec in availableRecipes" :key="rec.name" :value="rec.name">
            {{ rec.name }}{{ rec.preferred_tier ? ` (${rec.preferred_tier})` : '' }}
          </option>
        </select>
      </div>

      <!-- Controlled Device Delegation Panel -->
      <div v-if="executorMode === 'device'" class="space-y-3 rounded-lg border border-botex-800 bg-botex-950 p-3">
        <div v-if="!selectedDevice || !selectedDevice.can_delegate" class="font-mono text-xs text-amber-300">
          {{ t('deviceOptInDisabled') }}
        </div>
        <template v-else>
          <div>
            <div class="mb-1 flex items-center justify-between">
              <label for="task-device-skill" class="font-medium text-slate-200">{{ t('deviceSkillLabel') }}</label>
              <Badge v-if="selectedDeviceSkill" :variant="selectedDeviceSkill.read_only ? 'success' : 'warning'">
                {{ selectedDeviceSkill.read_only ? t('deviceReadOnlyBadge') : t('deviceMutationBadge') }}
              </Badge>
            </div>
            <select
              id="task-device-skill"
              v-model="deviceDelegateForm.skill"
              class="min-h-[44px] w-full rounded-lg border border-botex-700 bg-botex-900 p-2 text-base text-slate-100 lg:min-h-[36px] sm:text-xs"
            >
              <option v-if="availableDeviceSkills.length === 0" value="" disabled>{{ t('deviceNoSkills') }}</option>
              <option v-for="sk in availableDeviceSkills" :key="sk.name" :value="sk.name">
                {{ sk.name }}{{ sk.description ? ` — ${sk.description}` : '' }}
              </option>
            </select>
            <p v-if="selectedDeviceSkill" class="mt-1 font-mono text-xs text-slate-400">
              {{ t('deviceSkillDigest') }}: {{ selectedDeviceSkill.sha256.slice(0, 16) }}…
            </p>
          </div>

          <div>
            <label for="task-device-params" class="mb-1 block font-medium text-slate-200">{{ t('deviceParamsLabel') }}</label>
            <textarea
              id="task-device-params"
              v-model="deviceDelegateForm.paramsJson"
              rows="3"
              placeholder="{}"
              class="w-full rounded-lg border border-botex-700 bg-botex-900 p-2 font-mono text-base text-slate-100 placeholder-slate-500 focus:border-cyan-500 focus:outline-none sm:text-xs"
            ></textarea>
          </div>

          <label class="inline-flex min-h-[44px] cursor-pointer items-center space-x-2 text-slate-200 lg:min-h-[36px]">
            <input
              v-model="deviceDelegateForm.requireApproval"
              :disabled="selectedDeviceSkill ? !selectedDeviceSkill.read_only : false"
              type="checkbox"
              class="h-5 w-5 rounded border-botex-700 bg-botex-900 text-cyan-500"
            />
            <span>{{ t('deviceRequireApproval') }}</span>
          </label>
        </template>
        <p v-if="deviceDelegateError" role="alert" class="font-mono text-xs text-rose-400">{{ apiErrorMessage(deviceDelegateError, t) }}</p>
      </div>

      <!-- Mode (botex executor only) -->
      <div v-if="executorMode === 'botex'" class="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <div>
          <label for="task-perm-mode" class="mb-1 block font-medium text-slate-200">{{ t('permModeLabel') }}</label>
          <select
            id="task-perm-mode"
            v-model="task.mode"
            class="min-h-[44px] w-full rounded-lg border border-botex-700 bg-botex-950 p-2 text-base text-slate-100 lg:min-h-[36px] sm:text-xs"
          >
            <option value="edit">{{ t('tasks.capability.edit') }}</option>
            <option value="readonly">{{ t('tasks.capability.readonly') }}</option>
            <option value="full">{{ t('tasks.capability.full') }}</option>
            <option value="destructive">{{ t('tasks.capability.destructive') }}</option>
          </select>
        </div>
      </div>

      <!-- Capability Toggles (botex executor only) -->
      <div v-if="executorMode === 'botex'" class="space-y-2 rounded-lg border border-botex-800 bg-botex-950 p-3">
        <span class="block font-mono text-xs font-semibold uppercase text-slate-300">
          {{ t('tasks.capabilities_title') }}
        </span>
        <div class="grid grid-cols-1 gap-2 sm:grid-cols-3">
          <label class="inline-flex min-h-[44px] cursor-pointer items-center space-x-2 text-slate-200 lg:min-h-[36px]">
            <input v-model="task.allow_exec" type="checkbox" class="h-5 w-5 shrink-0 rounded border-botex-700 bg-botex-900 text-cyan-500" />
            <span>{{ t('tasks.allow_exec') }}</span>
          </label>
          <label class="inline-flex min-h-[44px] cursor-pointer items-center space-x-2 text-slate-200 lg:min-h-[36px]">
            <input v-model="task.allow_net" type="checkbox" class="h-5 w-5 shrink-0 rounded border-botex-700 bg-botex-900 text-cyan-500" />
            <span>{{ t('tasks.allow_net') }}</span>
          </label>
          <label class="inline-flex min-h-[44px] cursor-pointer items-center space-x-2 text-slate-200 lg:min-h-[36px]">
            <input v-model="task.allow_destructive" type="checkbox" class="h-5 w-5 shrink-0 rounded border-botex-700 bg-botex-900 text-rose-500" />
            <span class="text-rose-300">{{ t('tasks.allow_destructive') }}</span>
          </label>
        </div>
      </div>

      <!-- Budget & Turns (botex executor only) -->
      <div v-if="executorMode === 'botex'" class="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <Input
          v-model="task.budget_limit_usd"
          type="number"
          :label="t('budgetLimitLabel')"
          :placeholder="t('tasks.budget.placeholder')"
          :hint="t('tasks.budget.hint')"
        />
        <Input
          v-model="task.max_turns"
          type="number"
          :label="t('maxTurnsLabel')"
          :placeholder="t('tasks.turns.placeholder')"
          :hint="t('tasks.turns.hint')"
        />
      </div>
    </form>

    <template #footer>
      <Button variant="secondary" size="sm" @click="emit('close')">{{ t('cancel') }}</Button>
      <Button
        variant="primary"
        size="sm"
        :loading="tasksStore.isCreating"
        @click="handleCreateTask"
      >
        {{ t('launchTask') }}
      </Button>
    </template>
  </Modal>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { api } from '../../api/client'
import { apiErrorMessage } from '../../api/errors'
import type {
  ConnectedDeviceInfo,
  ConnectedDeviceSkill,
  RecipeInfo,
  TaskCreateRequest
} from '../../api/types'
import { useI18n } from '../../i18n'
import { useApprovalsStore } from '../../stores/approvals'
import { useTasksStore } from '../../stores/tasks'
import Badge from '../common/Badge.vue'
import Button from '../common/Button.vue'
import Input from '../common/Input.vue'
import Modal from '../common/Modal.vue'

const OPAQUE_WS_ID_RE = /^[A-Za-z0-9_-]{1,128}$/

const props = defineProps<{
  isOpen: boolean
  task: TaskCreateRequest
  executorMode: 'botex' | 'device'
  connectedDevices: ConnectedDeviceInfo[]
  selectedDeviceKey: string
}>()

const emit = defineEmits<{
  close: []
  'open-model-selector': []
  'refresh-devices': []
  'task-created': [taskId: string]
  'update:executorMode': [value: 'botex' | 'device']
  'update:selectedDeviceKey': [value: string]
}>()

const tasksStore = useTasksStore()
const approvalsStore = useApprovalsStore()
const { t } = useI18n()

const availableRecipes = ref<RecipeInfo[]>([])
const loadingRecipes = ref<boolean>(false)
const recipesLoaded = ref<boolean>(false)

const deviceDelegateForm = ref<{ skill: string; paramsJson: string; requireApproval: boolean }>({
  skill: '',
  paramsJson: '{}',
  requireApproval: false
})
const deviceDelegateError = ref<string>('')

function safeDeviceWorkspaceLabel(wsId: unknown): string {
  const text = typeof wsId === 'string' ? wsId.trim() : ''
  return OPAQUE_WS_ID_RE.test(text) ? text : 'workspace'
}

const selectedDevice = computed<ConnectedDeviceInfo | null>(() => {
  return (
    props.connectedDevices.find(
      (d) => `${d.device_id}:${d.workspace_id}` === props.selectedDeviceKey
    ) || null
  )
})

const availableDeviceSkills = computed<ConnectedDeviceSkill[]>(() => {
  return selectedDevice.value?.capabilities?.delegation?.skills || []
})

const selectedDeviceSkill = computed<ConnectedDeviceSkill | null>(() => {
  return (
    availableDeviceSkills.value.find((s) => s.name === deviceDelegateForm.value.skill) || null
  )
})

watch(selectedDevice, (dev) => {
  if (!dev) {
    deviceDelegateForm.value.skill = ''
    return
  }
  const skills = dev.capabilities?.delegation?.skills || []
  if (skills.length > 0 && !skills.some((s) => s.name === deviceDelegateForm.value.skill)) {
    deviceDelegateForm.value.skill = skills[0].name
  }
})

watch(selectedDeviceSkill, (sk) => {
  if (sk && !sk.read_only) {
    deviceDelegateForm.value.requireApproval = true
  }
})

watch(
  () => props.executorMode,
  (val) => {
    if (val === 'botex') {
      props.task.executor = val
    }
  }
)

async function loadRecipesOnce(): Promise<void> {
  if (recipesLoaded.value || loadingRecipes.value) return
  loadingRecipes.value = true
  try {
    const list = await api.listRecipes()
    availableRecipes.value = Array.isArray(list) ? list : []
    recipesLoaded.value = true
  } catch {
    availableRecipes.value = []
  } finally {
    loadingRecipes.value = false
  }
}

watch(
  () => props.isOpen,
  (open) => {
    if (open) {
      deviceDelegateError.value = ''
      emit('refresh-devices')
      void loadRecipesOnce()
    }
  }
)

function hasForbiddenCommandKey(obj: unknown, depth = 0): boolean {
  if (depth > 8 || !obj || typeof obj !== 'object') return false
  if (Array.isArray(obj)) {
    return obj.some((item) => hasForbiddenCommandKey(item, depth + 1))
  }
  const blocked = new Set([
    'command',
    'cmd',
    'shell',
    'script',
    'code',
    'eval',
    'exec',
    'argv',
    'args',
    'powershell',
    'pwsh',
    'bash'
  ])
  for (const [k, v] of Object.entries(obj as Record<string, unknown>)) {
    if (blocked.has(k.normalize('NFKC').trim().toLowerCase()) || hasForbiddenCommandKey(v, depth + 1)) {
      return true
    }
  }
  return false
}

async function handleCreateTask(): Promise<void> {
  if (props.executorMode === 'device') {
    deviceDelegateError.value = ''
    const dev = selectedDevice.value
    const sk = selectedDeviceSkill.value
    if (!dev || !dev.can_delegate || !sk) {
      deviceDelegateError.value = t('deviceOptInDisabled')
      return
    }
    let parsedParams: Record<string, unknown> = {}
    try {
      const rawText = (deviceDelegateForm.value.paramsJson || '{}').trim() || '{}'
      const parsed = JSON.parse(rawText)
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        deviceDelegateError.value = t('tasks.params.not_object')
        return
      }
      if (hasForbiddenCommandKey(parsed)) {
        deviceDelegateError.value = t('tasks.params.forbidden_key')
        return
      }
      parsedParams = parsed as Record<string, unknown>
    } catch {
      deviceDelegateError.value = t('tasks.params.invalid_json')
      return
    }
    try {
      const res = await api.delegateToDevice({
        device_id: dev.device_id,
        workspace_id: dev.workspace_id,
        skill: sk.name,
        sha256: sk.sha256,
        params: parsedParams,
        task: props.task.task.trim(),
        require_approval: deviceDelegateForm.value.requireApproval
      })
      emit('close')
      emit('task-created', res.task_id)
      await tasksStore.fetchTasks()
      await tasksStore.fetchTask(res.task_id)
      if (res.approval_required) {
        await approvalsStore.fetchApprovals(res.task_id)
      }
    } catch (err: unknown) {
      const apiErr = err as { detail?: unknown; message?: unknown }
      deviceDelegateError.value = String(apiErr.detail || apiErr.message || t('tasks.delegation_failed'))
    }
    return
  }

  if (!props.task.task.trim()) return
  const createdId = await tasksStore.createTask({
    ...props.task,
    executor: 'botex',
    budget_limit_usd: Number(props.task.budget_limit_usd),
    max_turns: Number(props.task.max_turns)
  })
  if (createdId) {
    emit('close')
    emit('task-created', createdId)
  }
}
</script>
