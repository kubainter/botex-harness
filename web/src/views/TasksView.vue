<template>
  <div class="flex h-full flex-col overflow-hidden bg-botex-950">
    <!-- View Header -->
    <div class="flex shrink-0 flex-wrap items-center justify-between gap-3 border-b border-botex-800 px-4 py-3 sm:px-6">
      <div class="min-w-0">
        <h2 class="flex items-center space-x-2 text-xl font-bold text-slate-100">
          <CpuIcon class="h-5 w-5 shrink-0 text-cyan-400" aria-hidden="true" />
          <span>{{ t('tasksTitle') }}</span>
        </h2>
        <p class="mt-1 hidden text-xs text-slate-300 sm:block">{{ t('tasksSubtitle') }}</p>
      </div>

      <div class="flex flex-wrap items-center gap-2">
        <div class="flex overflow-hidden rounded-lg border border-botex-700 bg-botex-900" role="tablist">
          <button
            type="button"
            role="tab"
            :aria-selected="activeTab === 'tasks'"
            :class="tabClass(activeTab === 'tasks')"
            @click="activeTab = 'tasks'"
          >
            {{ t('tasksTitle') }}
          </button>
          <button
            type="button"
            role="tab"
            :aria-selected="activeTab === 'orders'"
            :class="tabClass(activeTab === 'orders')"
            @click="activeTab = 'orders'"
          >
            {{ t('orders.title') }}
          </button>
        </div>
        <button
          type="button"
          class="flex min-h-[44px] items-center space-x-1.5 rounded-lg border border-botex-700 bg-botex-900 px-3 py-1.5 text-xs font-medium text-slate-200 transition hover:bg-botex-800 lg:min-h-[36px]"
          @click="refreshCurrent"
        >
          <RefreshCwIcon class="h-3.5 w-3.5" :class="{ 'animate-spin': isRefreshing }" aria-hidden="true" />
          <span>{{ t('refresh') }}</span>
        </button>
        <button
          v-if="activeTab === 'tasks'"
          type="button"
          class="flex min-h-[44px] items-center space-x-1.5 rounded-lg bg-brand-blue px-4 py-1.5 text-xs font-semibold text-white transition hover:bg-blue-600 lg:min-h-[36px]"
          @click="showCreateModal = true"
        >
          <PlusIcon class="h-4 w-4" aria-hidden="true" />
          <span>{{ t('newTask') }}</span>
        </button>
      </div>
    </div>

    <!-- Error notice -->
    <div
      v-if="activeError"
      role="alert"
      class="mx-4 mt-3 flex shrink-0 items-center justify-between gap-3 rounded-xl border border-rose-700/60 bg-rose-950/50 p-3 text-xs text-rose-200 sm:mx-6"
    >
      <span class="min-w-0 truncate font-mono">{{ apiErrorMessage(activeError, t) }}</span>
      <button type="button" class="min-h-[44px] shrink-0 px-2 underline hover:text-white" @click="refreshCurrent">
        {{ t('refresh') }}
      </button>
    </div>

    <!-- Body: rail (list) + live workspace inspector -->
    <div class="grid min-h-0 flex-1 grid-cols-1 grid-rows-[minmax(0,1fr)] gap-4 p-3 sm:p-4 lg:grid-cols-12 lg:gap-5 lg:overflow-hidden">
      <!-- Rail -->
      <section
        :class="['min-h-0 flex-col gap-3 lg:col-span-4', mobileShowsDetail ? 'hidden lg:flex' : 'flex']"
        :aria-label="activeTab === 'tasks' ? t('tasks.list.label') : t('orders.list.label')"
      >
        <!-- Connected Devices (tasks tab) -->
        <div
          v-if="activeTab === 'tasks' && connectedDevices.length > 0"
          class="shrink-0 rounded-xl border border-botex-800 bg-botex-900/70"
        >
          <div class="flex items-center justify-between gap-2 px-3 py-1 text-xs">
            <button
              type="button"
              class="flex min-h-[44px] flex-1 items-center justify-between gap-2 text-left font-mono font-semibold uppercase tracking-wider text-slate-300 hover:text-white lg:min-h-[36px]"
              :aria-expanded="devicesOpen"
              @click="devicesOpen = !devicesOpen"
            >
              <span>{{ t('connectedDevices') }} ({{ connectedDevices.length }})</span>
              <ChevronDownIcon
                :class="['h-4 w-4 transition-transform', devicesOpen ? 'rotate-180' : '']"
                aria-hidden="true"
              />
            </button>
            <button
              type="button"
              class="min-h-[44px] px-2 font-mono text-cyan-400 hover:text-cyan-300 lg:min-h-[36px]"
              @click="refreshConnectedDevices"
            >
              {{ t('refresh') }}
            </button>
          </div>
          <ul v-if="devicesOpen" class="space-y-2 border-t border-botex-800 p-3">
            <li
              v-for="dev in connectedDevices"
              :key="`${dev.device_id}:${dev.workspace_id}`"
              class="flex items-center justify-between gap-2 rounded-lg border border-botex-800 bg-botex-950 px-3 py-2 text-xs"
            >
              <div class="min-w-0">
                <div class="flex items-center space-x-1.5">
                  <span
                    :class="['h-2 w-2 shrink-0 rounded-full', dev.healthy ? 'bg-emerald-400' : 'bg-amber-400']"
                    aria-hidden="true"
                  ></span>
                  <span class="truncate font-mono font-semibold text-slate-100">{{ dev.device_id }}</span>
                  <Badge :variant="dev.healthy ? 'success' : 'warning'">
                    {{ dev.healthy ? t('deviceOnline') : t('deviceStale') }}
                  </Badge>
                </div>
                <p class="mt-0.5 truncate font-mono text-slate-400">{{ safeDeviceWorkspaceLabel(dev.workspace_id) }}</p>
              </div>
              <button
                v-if="dev.can_delegate"
                type="button"
                class="min-h-[44px] shrink-0 rounded border border-cyan-500/40 bg-botex-800 px-2.5 py-1 font-medium text-cyan-300 transition hover:bg-botex-700 lg:min-h-[36px]"
                @click="openDeviceDelegateModal(dev)"
              >
                {{ t('delegateDeviceTitle') }}
              </button>
            </li>
          </ul>
        </div>

        <!-- Filter pills + search -->
        <div class="shrink-0 space-y-2">
          <div
            class="flex overflow-x-auto rounded-lg border border-botex-700 bg-botex-900"
            role="group"
            :aria-label="t('tasks.filter.label')"
          >
            <button
              v-for="option in filterOptions"
              :key="option.value"
              type="button"
              :aria-pressed="statusFilter === option.value"
              :class="pillClass(statusFilter === option.value)"
              @click="statusFilter = option.value"
            >
              {{ t(option.labelKey) }}
            </button>
          </div>
          <div class="relative">
            <SearchIcon
              class="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400"
              aria-hidden="true"
            />
            <input
              v-model="search"
              type="search"
              :aria-label="t('tasks.search.label')"
              :placeholder="t('tasks.search.placeholder')"
              class="min-h-[44px] w-full rounded-lg border border-botex-700 bg-botex-950 py-1.5 pl-8 pr-3 text-base text-slate-100 placeholder:text-slate-400 focus:border-cyan-500 focus:outline-none sm:text-xs lg:min-h-[36px]"
            />
          </div>
        </div>

        <!-- Bounded list: active runs pinned above history -->
        <div class="min-h-0 flex-1 overflow-y-auto">
          <div v-if="isListLoading && !filteredRows.length" class="space-y-2" aria-hidden="true">
            <div
              v-for="idx in 3"
              :key="idx"
              class="flex animate-pulse items-center justify-between rounded-lg border border-botex-800 bg-botex-900/60 p-3"
            >
              <div class="space-y-2">
                <div class="h-4 w-32 rounded bg-botex-800"></div>
                <div class="h-3 w-44 rounded bg-botex-800/70"></div>
              </div>
              <div class="h-5 w-16 rounded bg-botex-800"></div>
            </div>
          </div>

          <div
            v-else-if="!listGroups.length"
            class="rounded-xl border border-botex-800 bg-botex-900/50 p-6 text-center"
          >
            <p class="text-sm text-slate-300">{{ hasFilter ? t('tasks.empty.filter') : emptyListLabel }}</p>
            <button
              v-if="activeTab === 'tasks' && !hasFilter"
              type="button"
              class="mt-3 inline-flex min-h-[44px] items-center space-x-1.5 rounded-lg border border-botex-700 bg-botex-800 px-3.5 py-2 text-xs font-medium text-slate-100 transition hover:bg-botex-700 lg:min-h-[36px]"
              @click="showCreateModal = true"
            >
              <PlusIcon class="h-3.5 w-3.5 text-cyan-400" aria-hidden="true" />
              <span>{{ t('newTask') }}</span>
            </button>
          </div>

          <section
            v-for="group in listGroups"
            :key="group.key"
            class="space-y-1"
            :class="{ 'mt-4': group.key === 'history' }"
            :aria-label="group.label"
          >
            <h3
              :class="[
                'sticky top-0 z-10 bg-botex-950 px-1 py-1 font-mono text-xs font-semibold uppercase tracking-wider',
                group.key === 'active' ? 'text-cyan-300' : 'text-slate-300'
              ]"
            >
              {{ group.label }} ({{ group.count }})
            </h3>
            <ul class="space-y-1">
              <li v-for="row in group.rows" :key="row.id">
                <button
                  type="button"
                  :aria-current="row.id === selectedId ? 'true' : undefined"
                  :class="rowClass(row.id === selectedId)"
                  @click="selectRow(row.id)"
                >
                  <span class="flex min-w-0 items-center gap-2">
                    <span :class="['h-2.5 w-2.5 shrink-0 rounded-full', dotClass(row.status)]" aria-hidden="true"></span>
                    <span class="min-w-0 flex-1 truncate font-mono text-xs font-semibold text-slate-100">{{ row.id }}</span>
                    <Badge :variant="row.variant">{{ row.status }}</Badge>
                  </span>
                  <span class="mt-1 block truncate font-mono text-xs text-slate-400">{{ row.meta }}</span>
                </button>
              </li>
            </ul>
            <button
              v-if="group.key === 'history' && historyLimit < filteredHistory.length"
              type="button"
              class="mt-1 min-h-[44px] w-full rounded-lg border border-transparent px-3 py-2 text-left text-xs font-medium text-cyan-300 transition hover:border-botex-700 hover:bg-botex-900 lg:min-h-[36px]"
              @click="historyLimit += HISTORY_PAGE"
            >
              {{ tc('tasks.show_more', filteredHistory.length - historyLimit) }}
            </button>
          </section>
        </div>
      </section>

      <!-- Live Workspace Inspector -->
      <section
        :class="['min-h-0 flex-col gap-3 lg:col-span-8', mobileShowsDetail ? 'flex' : 'hidden lg:flex']"
        :aria-label="activeTab === 'tasks' ? t('tasks.inspector.label') : t('orders.inspector.label')"
      >
        <div class="shrink-0 lg:hidden">
          <button
            type="button"
            class="inline-flex min-h-[44px] items-center space-x-1.5 rounded-lg border border-botex-700 bg-botex-900 px-3 py-1.5 text-xs font-medium text-slate-200 transition hover:text-white"
            @click="mobileDetailOpen = false"
          >
            <ArrowLeftIcon class="h-3.5 w-3.5" aria-hidden="true" />
            <span>{{ t('tasks.back') }}</span>
          </button>
        </div>

        <div class="flex min-h-0 flex-1 flex-col overflow-hidden rounded-xl border border-botex-800 bg-botex-900">
          <template v-if="activeTab === 'tasks'">
            <div v-if="selectedTask" class="flex min-h-0 flex-1 flex-col overflow-y-auto">
              <div class="sticky top-0 z-10 flex items-start justify-between gap-3 border-b border-botex-800 bg-botex-900 px-5 py-3">
                <div class="min-w-0">
                  <h3 class="break-words font-mono text-sm font-bold text-slate-100">{{ selectedTask.task_id }}</h3>
                  <p class="mt-0.5 font-mono text-xs text-slate-400">{{ formatDate(selectedTask.created_at) }}</p>
                </div>
                <Badge :variant="statusBadgeVariant(selectedTask.status)">{{ selectedTask.status }}</Badge>
              </div>
              <div class="p-5">
                <TaskDetailPanel :task="selectedTask" @cancel="cancelTask" @retry="retryTask" />
              </div>
            </div>
            <div v-else-if="selectedTaskId" class="p-6 text-center text-xs text-slate-400" role="status">
              {{ t('tasks.loading_detail') }}
            </div>
            <div v-else class="rounded-xl border border-botex-800 bg-botex-900/50 p-6 text-center text-xs text-slate-300">
              {{ t('selectTaskPrompt') }}
            </div>
          </template>

          <template v-else>
            <div v-if="selectedOrder" class="min-h-0 flex-1 overflow-y-auto">
              <WorkOrderDetailPanel
                :order="selectedOrder"
                :busy="mutatingOrderId === selectedOrder.order_id"
                @pause="pauseOrder"
                @resume="resumeOrder"
                @cancel="cancelOrder"
                @fence="fenceOrder"
              >
                <template #dispatch="{ order }">
                  <!-- Inline dispatch controls for QUEUED orders -->
                  <div v-if="order.status === 'QUEUED'" class="space-y-3 rounded-xl border border-botex-800 bg-botex-950/60 p-4">
                    <div class="flex items-center justify-between gap-2 font-mono text-xs text-slate-300">
                      <span class="font-semibold uppercase tracking-wider text-cyan-300">{{ t('orders.dispatch.title') }}</span>
                      <span
                        v-if="dispatchDraft(order).host_id && isHostInventoryLoading(dispatchDraft(order).host_id)"
                        class="flex items-center gap-1.5 text-slate-400"
                      >
                        <Loader2Icon class="h-3 w-3 animate-spin text-cyan-400" aria-hidden="true" />
                        <span>{{ t('orders.dispatch.loadingInventory') }}</span>
                      </span>
                    </div>

                    <div class="grid grid-cols-1 items-end gap-3 sm:grid-cols-2 xl:grid-cols-4">
                      <div>
                        <label :for="`dispatch-host-${order.order_id}`" class="mb-1 block font-mono text-xs text-slate-400">
                          {{ t('orders.host') }}
                        </label>
                        <select
                          :id="`dispatch-host-${order.order_id}`"
                          :value="dispatchDraft(order).host_id"
                          class="min-h-[44px] w-full rounded-lg border border-botex-700 bg-botex-950 px-2.5 py-1.5 font-mono text-base text-slate-100 focus:border-cyan-500 focus:outline-none sm:text-xs lg:min-h-[36px]"
                          @change="onDispatchHostSelect(order.order_id, ($event.target as HTMLSelectElement).value)"
                        >
                          <option value="">
                            {{ dispatchHosts.length ? t('orders.dispatch.selectHost') : t('orders.dispatch.noHosts') }}
                          </option>
                          <option v-for="h in dispatchHosts" :key="h.host_id" :value="h.host_id">
                            {{ h.host_id }}
                          </option>
                        </select>
                      </div>

                      <div>
                        <label :for="`dispatch-ws-${order.order_id}`" class="mb-1 block font-mono text-xs text-slate-400">
                          {{ t('orders.workspace') }}
                        </label>
                        <select
                          :id="`dispatch-ws-${order.order_id}`"
                          :value="dispatchDraft(order).workspace_id"
                          :disabled="!dispatchDraft(order).host_id"
                          class="min-h-[44px] w-full rounded-lg border border-botex-700 bg-botex-950 px-2.5 py-1.5 font-mono text-base text-slate-100 focus:border-cyan-500 focus:outline-none disabled:opacity-50 sm:text-xs lg:min-h-[36px]"
                          @change="onDispatchFieldChange(order.order_id, 'workspace_id', ($event.target as HTMLSelectElement).value)"
                        >
                          <option value="">
                            {{
                              !dispatchDraft(order).host_id || dispatchWorkspacesForHost(dispatchDraft(order).host_id).length
                                ? t('orders.dispatch.selectWorkspace')
                                : t('orders.dispatch.noWorkspaces')
                            }}
                          </option>
                          <option
                            v-for="ws in dispatchWorkspacesForHost(dispatchDraft(order).host_id)"
                            :key="ws.workspace_id"
                            :value="ws.workspace_id"
                          >
                            {{ formatDispatchWorkspaceOption(ws) }}
                          </option>
                        </select>
                      </div>

                      <div>
                        <label :for="`dispatch-harness-${order.order_id}`" class="mb-1 block font-mono text-xs text-slate-400">
                          {{ t('orders.harness') }}
                        </label>
                        <select
                          :id="`dispatch-harness-${order.order_id}`"
                          :value="dispatchDraft(order).harness_id"
                          :disabled="!dispatchDraft(order).host_id"
                          class="min-h-[44px] w-full rounded-lg border border-botex-700 bg-botex-950 px-2.5 py-1.5 font-mono text-base text-slate-100 focus:border-cyan-500 focus:outline-none disabled:opacity-50 sm:text-xs lg:min-h-[36px]"
                          @change="onDispatchFieldChange(order.order_id, 'harness_id', ($event.target as HTMLSelectElement).value)"
                        >
                          <option value="">
                            {{
                              !dispatchDraft(order).host_id || dispatchHarnessesForHost(dispatchDraft(order).host_id).length
                                ? t('orders.dispatch.selectHarness')
                                : t('orders.dispatch.noHarnesses')
                            }}
                          </option>
                          <option
                            v-for="h in dispatchHarnessesForHost(dispatchDraft(order).host_id)"
                            :key="h.harness_id"
                            :value="h.harness_id"
                          >
                            {{ formatDispatchHarnessOption(h) }}
                          </option>
                        </select>
                      </div>

                      <div>
                        <button
                          type="button"
                          :disabled="!canSubmitDispatch(order)"
                          class="flex min-h-[44px] w-full items-center justify-center space-x-1.5 rounded-lg bg-cyan-600 px-3 py-1.5 text-xs font-semibold text-white transition hover:bg-cyan-500 disabled:cursor-not-allowed disabled:opacity-50 lg:min-h-[36px]"
                          @click="submitOrderDispatch(order)"
                        >
                          <Loader2Icon
                            v-if="dispatchingOrderId === order.order_id || mutatingOrderId === order.order_id"
                            class="h-3.5 w-3.5 animate-spin"
                            aria-hidden="true"
                          />
                          <SendIcon v-else class="h-3.5 w-3.5" aria-hidden="true" />
                          <span>
                            {{
                              dispatchingOrderId === order.order_id
                                ? t('orders.dispatch.submitting')
                                : t('orders.dispatch.submit')
                            }}
                          </span>
                        </button>
                      </div>
                    </div>

                    <p
                      v-if="dispatchErrorByOrder[order.order_id]"
                      role="alert"
                      class="rounded-lg border border-rose-700/50 bg-rose-950/40 px-2.5 py-1.5 font-mono text-xs text-rose-300"
                    >
                      {{ apiErrorMessage(dispatchErrorByOrder[order.order_id], t) }}
                    </p>
                  </div>
                </template>
              </WorkOrderDetailPanel>
            </div>
            <div v-else-if="swarmStore.selectedOrderId" class="p-6 text-center text-xs text-slate-400" role="status">
              {{ t('orders.loading_detail') }}
            </div>
            <div v-else class="rounded-xl border border-botex-800 bg-botex-900/50 p-6 text-center text-xs text-slate-300">
              {{ t('orders.select_prompt') }}
            </div>
          </template>
        </div>
      </section>
    </div>

    <!-- Create Task Modal -->
    <Modal
      :is-open="showCreateModal"
      :title="t('delegateTaskTitle')"
      :subtitle="t('delegateTaskSub')"
      max-width="2xl"
      @close="showCreateModal = false"
    >
      <form class="space-y-4 text-xs" @submit.prevent="handleCreateTask">
        <!-- Task Prompt -->
        <div>
          <label for="task-spec" class="mb-1 block font-medium text-slate-200">{{ t('taskSpecLabel') }}</label>
          <textarea
            id="task-spec"
            v-model="newTask.task"
            rows="4"
            :required="selectedExecutorMode !== 'device'"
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
              v-model="selectedExecutorMode"
              class="min-h-[44px] w-full rounded-lg border border-botex-700 bg-botex-950 p-2 text-base text-slate-100 lg:min-h-[36px] sm:text-xs"
            >
              <option value="botex">{{ t('executorBotex') }}</option>
              <option value="device">
                {{ t('executorDevice') }} ({{ connectedDevices.filter((d) => d.can_delegate).length }})
              </option>
            </select>
          </div>

          <div v-if="selectedExecutorMode === 'device'">
            <label for="task-device" class="mb-1 block font-medium text-slate-200">{{ t('targetDeviceLabel') }}</label>
            <select
              id="task-device"
              v-model="selectedDeviceKey"
              class="min-h-[44px] w-full rounded-lg border border-botex-700 bg-botex-950 p-2 text-base text-slate-100 lg:min-h-[36px] sm:text-xs"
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
              :aria-label="`${t('execModelLabel')}: ${newTask.model} (${newTask.provider || 'openrouter'})`"
              @click="showModelSelector = true"
            >
              <div class="min-w-0 pr-2">
                <div class="truncate font-mono text-xs text-slate-100">{{ newTask.model }}</div>
                <div class="font-mono text-xs uppercase text-slate-400">{{ newTask.provider || 'openrouter' }}</div>
              </div>
              <span class="shrink-0 rounded border border-botex-700 bg-botex-800 px-2 py-0.5 font-mono text-xs text-cyan-300">
                {{ t('tasks.browse_model') }}
              </span>
            </button>
          </div>
        </div>

        <!-- Controlled Device Delegation Panel -->
        <div v-if="selectedExecutorMode === 'device'" class="space-y-3 rounded-lg border border-botex-800 bg-botex-950 p-3">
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
        <div v-if="selectedExecutorMode === 'botex'" class="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div>
            <label for="task-perm-mode" class="mb-1 block font-medium text-slate-200">{{ t('permModeLabel') }}</label>
            <select
              id="task-perm-mode"
              v-model="newTask.mode"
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
        <div v-if="selectedExecutorMode === 'botex'" class="space-y-2 rounded-lg border border-botex-800 bg-botex-950 p-3">
          <span class="block font-mono text-xs font-semibold uppercase text-slate-300">
            {{ t('tasks.capabilities_title') }}
          </span>
          <div class="grid grid-cols-1 gap-2 sm:grid-cols-3">
            <label class="inline-flex min-h-[44px] cursor-pointer items-center space-x-2 text-slate-200 lg:min-h-[36px]">
              <input v-model="newTask.allow_exec" type="checkbox" class="h-5 w-5 shrink-0 rounded border-botex-700 bg-botex-900 text-cyan-500" />
              <span>{{ t('tasks.allow_exec') }}</span>
            </label>
            <label class="inline-flex min-h-[44px] cursor-pointer items-center space-x-2 text-slate-200 lg:min-h-[36px]">
              <input v-model="newTask.allow_net" type="checkbox" class="h-5 w-5 shrink-0 rounded border-botex-700 bg-botex-900 text-cyan-500" />
              <span>{{ t('tasks.allow_net') }}</span>
            </label>
            <label class="inline-flex min-h-[44px] cursor-pointer items-center space-x-2 text-slate-200 lg:min-h-[36px]">
              <input v-model="newTask.allow_destructive" type="checkbox" class="h-5 w-5 shrink-0 rounded border-botex-700 bg-botex-900 text-rose-500" />
              <span class="text-rose-300">{{ t('tasks.allow_destructive') }}</span>
            </label>
          </div>
        </div>

        <!-- Budget & Turns (botex executor only) -->
        <div v-if="selectedExecutorMode === 'botex'" class="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <Input
            v-model="newTask.budget_limit_usd"
            type="number"
            :label="t('budgetLimitLabel')"
            :placeholder="t('tasks.budget.placeholder')"
            :hint="t('tasks.budget.hint')"
          />
          <Input
            v-model="newTask.max_turns"
            type="number"
            :label="t('maxTurnsLabel')"
            :placeholder="t('tasks.turns.placeholder')"
            :hint="t('tasks.turns.hint')"
          />
        </div>
      </form>

      <template #footer>
        <Button variant="secondary" size="sm" @click="showCreateModal = false">{{ t('cancel') }}</Button>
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

    <!-- Dynamic Model Selector Modal -->
    <ModelSelectorModal
      :is-open="showModelSelector"
      :models="chatStore.catalogModels"
      :is-loading="chatStore.isLoadingModels"
      :selected-model="newTask.model || chatStore.selectedModel"
      :selected-provider="newTask.provider || chatStore.selectedProvider"
      :catalog-stale="chatStore.catalogStale"
      @close="showModelSelector = false"
      @select="onSelectTaskModel"
      @refresh="chatStore.fetchCatalogModels(true)"
    />
  </div>
</template>

<script setup lang="ts">
import { apiErrorMessage } from '../api/errors'
import { ref, computed, watch, onMounted, onUnmounted } from 'vue'
import { storeToRefs } from 'pinia'
import { useTasksStore } from '../stores/tasks'
import { useChatStore } from '../stores/chat'
import { useApprovalsStore } from '../stores/approvals'
import { useSwarmStore } from '../stores/swarm'
import { useI18n } from '../i18n'
import { parseHashQuery, parseHashRoute } from '../utils/hashRoute'
import type {
  CatalogModel,
  ConnectedDeviceInfo,
  ConnectedDeviceSkill,
  HostHarnessInfo,
  HostWorkspace,
  TaskCreateRequest,
  TaskDetail,
  WorkOrderDispatchPayload,
  WorkOrderInfo
} from '../api/types'
import { api } from '../api/client'
import Modal from '../components/common/Modal.vue'
import Button from '../components/common/Button.vue'
import Badge from '../components/common/Badge.vue'
import Input from '../components/common/Input.vue'
import ModelSelectorModal from '../components/chat/ModelSelectorModal.vue'
import TaskDetailPanel from '../components/tasks/TaskDetailPanel.vue'
import WorkOrderDetailPanel from '../components/tasks/WorkOrderDetailPanel.vue'
import {
  ACTIVE_STATUSES,
  ERROR_STATUSES,
  isTaskErrorStatus,
  orderBadgeVariant,
  orderDotColor,
  statusBadgeVariant,
  statusDotColor,
  type BadgeVariant
} from '../components/tasks/statusMaps'
import {
  ArrowLeft as ArrowLeftIcon,
  ChevronDown as ChevronDownIcon,
  Cpu as CpuIcon,
  Loader2 as Loader2Icon,
  Plus as PlusIcon,
  RefreshCw as RefreshCwIcon,
  Search as SearchIcon,
  Send as SendIcon
} from 'lucide-vue-next'

const HISTORY_PAGE = 10
// Only `#tasks…` deep links belong to this view; anything else is left to the shell.
const TASKS_ROUTE_VIEWS = new Set(['tasks'])
const OPAQUE_WS_ID_RE = /^[A-Za-z0-9_-]{1,128}$/

const tasksStore = useTasksStore()
const chatStore = useChatStore()
const approvalsStore = useApprovalsStore()
const swarmStore = useSwarmStore()
const { tasks, currentTask } = storeToRefs(tasksStore)
const { orders, loadingOrders, mutatingOrderId, error: swarmError } = storeToRefs(swarmStore)
const { t, tc } = useI18n()

const activeTab = ref<'tasks' | 'orders'>('tasks')

// --- Rail: filter, search, bounded history ----------------------------------

type StatusFilter = 'active' | 'all' | 'errors'

const filterOptions: ReadonlyArray<{ value: StatusFilter; labelKey: string }> = [
  { value: 'active', labelKey: 'tasks.filter.active' },
  { value: 'all', labelKey: 'tasks.filter.all' },
  { value: 'errors', labelKey: 'tasks.filter.errors' }
]

interface RailRow {
  id: string
  status: string
  meta: string
  active: boolean
  error: boolean
  variant: BadgeVariant
}

const statusFilter = ref<StatusFilter>('active')
const search = ref('')
const historyLimit = ref(HISTORY_PAGE)
const devicesOpen = ref(false)

// Identifiers only: a value that is not an opaque id is left out of the rail.
function safeId(value: unknown): string {
  const text = typeof value === 'string' ? value.trim() : ''
  return OPAQUE_WS_ID_RE.test(text) ? text : ''
}

function safeDeviceWorkspaceLabel(wsId: unknown): string {
  return safeId(wsId) || 'workspace'
}

function formatDuration(start: number, end: number | null): string {
  if (!end) return t('tasks.duration_running')
  return `${Math.max(0, Math.round(end - start))}s`
}

function formatDate(ts?: number | null): string {
  if (!ts) return '—'
  const date = new Date(ts * 1000)
  const sameDay = date.toDateString() === new Date().toDateString()
  return date.toLocaleString(
    [],
    sameDay
      ? { hour: '2-digit', minute: '2-digit', second: '2-digit' }
      : { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }
  )
}

const taskRows = computed<RailRow[]>(() =>
  tasks.value.map((item) => ({
    id: item.task_id,
    status: item.status,
    meta: `${formatDate(item.created_at)} · ${formatDuration(item.created_at, item.finished_at)}`,
    active: item.status === 'RUNNING' || item.status === 'QUEUED',
    error: isTaskErrorStatus(item.status),
    variant: statusBadgeVariant(item.status)
  }))
)

const orderRows = computed<RailRow[]>(() =>
  orders.value.map((order) => ({
    id: order.order_id,
    status: order.status,
    meta: [safeId(order.bot_slug), safeId(order.host_id), safeId(order.last_event_kind)]
      .filter(Boolean)
      .join(' · '),
    active: ACTIVE_STATUSES.has(order.status),
    error: ERROR_STATUSES.has(order.status),
    variant: orderBadgeVariant(order.status)
  }))
)

const normalizedSearch = computed(() => search.value.trim().toLowerCase())

function matchesFilter(row: RailRow): boolean {
  if (statusFilter.value === 'active' && !row.active) return false
  if (statusFilter.value === 'errors' && !row.error) return false
  if (!normalizedSearch.value) return true
  return `${row.id} ${row.meta}`.toLowerCase().includes(normalizedSearch.value)
}

const filteredRows = computed<RailRow[]>(() =>
  (activeTab.value === 'tasks' ? taskRows.value : orderRows.value).filter(matchesFilter)
)
const visibleActive = computed(() => filteredRows.value.filter((row) => row.active))
const filteredHistory = computed(() => filteredRows.value.filter((row) => !row.active))
const hasFilter = computed(() => statusFilter.value !== 'all' || normalizedSearch.value !== '')

// Counts follow the filter; history keeps counting rows that wait behind "show more".
const listGroups = computed(() => {
  const groups = [
    { key: 'active', label: t('tasks.section.active'), rows: visibleActive.value, count: visibleActive.value.length },
    { key: 'history', label: t('tasks.section.history'), rows: filteredHistory.value.slice(0, historyLimit.value), count: filteredHistory.value.length }
  ]
  return groups.filter((group) => group.rows.length > 0)
})

const isListLoading = computed(() => (activeTab.value === 'tasks' ? tasksStore.isLoading : loadingOrders.value))
const isRefreshing = isListLoading
const activeError = computed(() => (activeTab.value === 'tasks' ? tasksStore.errorMessage : swarmError.value))
const emptyListLabel = computed(() => (activeTab.value === 'tasks' ? t('noTasksYet') : t('orders.empty')))

// --- Selection, deep links & mobile navigation -------------------------------

const selectedTaskId = ref<string>('')
const showCreateModal = ref(false)
const showModelSelector = ref(false)

// <lg the inspector replaces the list; >=lg both are visible side by side.
const lgQuery = typeof window !== 'undefined' ? window.matchMedia('(min-width: 1024px)') : null
const isDesktop = ref<boolean>(lgQuery?.matches ?? true)
const onLgChange = (e: MediaQueryListEvent) => {
  isDesktop.value = e.matches
}
const mobileDetailOpen = ref(false)

const selectedId = computed(() =>
  activeTab.value === 'tasks' ? selectedTaskId.value : (swarmStore.selectedOrderId ?? '')
)
const mobileShowsDetail = computed(() => !isDesktop.value && mobileDetailOpen.value && selectedId.value !== '')
const selectedTask = computed<TaskDetail | null>(() =>
  currentTask.value && currentTask.value.task_id === selectedTaskId.value ? currentTask.value : null
)
const selectedOrder = computed<WorkOrderInfo | null>(
  () => orders.value.find((o) => o.order_id === swarmStore.selectedOrderId) ?? null
)

// Keeps the URL shareable without firing a hashchange round-trip.
function syncSelectionHash(): void {
  if (parseHashRoute(window.location.hash, TASKS_ROUTE_VIEWS).view !== 'tasks') return
  const query = selectedId.value
    ? `${activeTab.value === 'tasks' ? 'task' : 'order'}=${encodeURIComponent(selectedId.value)}`
    : ''
  const next = `#tasks${query ? `?${query}` : ''}`
  if (window.location.hash !== next) window.history.replaceState(null, '', next)
}

function selectTask(id: string): void {
  selectedTaskId.value = id
  syncSelectionHash()
  void tasksStore.fetchTask(id)
}

async function selectOrder(orderId: string): Promise<void> {
  swarmStore.selectOrder(orderId)
  syncSelectionHash()
  await swarmStore.fetchOrderDetail(orderId)
}

function selectRow(id: string): void {
  mobileDetailOpen.value = true
  if (activeTab.value === 'tasks') selectTask(id)
  else void selectOrder(id)
}

// `#tasks?order=<id>` and `#tasks?task=<id>` (also the target of Swarm Watch toasts).
function applyDeepLink(): void {
  const route = parseHashRoute(window.location.hash, TASKS_ROUTE_VIEWS)
  if (route.view !== 'tasks') return
  const params = parseHashQuery(route.query, ['order', 'task'])
  if (params.order) {
    activeTab.value = 'orders'
    void selectOrder(params.order)
    mobileDetailOpen.value = true
  } else if (params.task) {
    activeTab.value = 'tasks'
    selectTask(params.task)
    mobileDetailOpen.value = true
  }
}

// Auto-select the run that is executing right now when nothing is selected.
function ensureAutoSelection(): void {
  if (activeTab.value === 'tasks') {
    if (selectedTaskId.value) return
    const firstActive = tasks.value.find((item) => item.status === 'RUNNING' || item.status === 'QUEUED')
    if (firstActive) selectTask(firstActive.task_id)
    return
  }
  if (swarmStore.selectedOrderId) return
  const firstActive =
    orders.value.find((o) => o.status === 'RUNNING') ?? orders.value.find((o) => o.status === 'QUEUED')
  if (firstActive) void selectOrder(firstActive.order_id)
}

async function refreshCurrent(): Promise<void> {
  if (activeTab.value === 'tasks') await tasksStore.fetchTasks()
  else await refreshOrders()
}

// --- WorkOrder lifecycle -----------------------------------------------------

async function pauseOrder(order: WorkOrderInfo) {
  await swarmStore.pauseOrder(order.order_id, { reason: 'paused from cockpit' })
}

async function resumeOrder(order: WorkOrderInfo) {
  await swarmStore.resumeOrder(order.order_id, { reason: 'resumed from cockpit' })
}

async function cancelOrder(order: WorkOrderInfo) {
  if (!window.confirm(t('orders.confirm.cancel').replace('{id}', order.order_id))) return
  await swarmStore.cancelOrder(order.order_id, { reason: 'cancelled from cockpit' })
}

async function fenceOrder(order: WorkOrderInfo) {
  const prompt = t('orders.confirm.fence').replace('{id}', order.order_id).replace('{epoch}', String(order.epoch))
  if (!window.confirm(prompt)) return
  await swarmStore.fenceOrder(order.order_id, { expected_epoch: order.epoch, reason: 'fenced from cockpit' })
}

// --- WorkOrder dispatch (host inventory) -------------------------------------

interface DispatchHostOption {
  host_id: string
  healthy: boolean
}

const dispatchDraftByOrder = ref<Record<string, WorkOrderDispatchPayload>>({})
const dispatchErrorByOrder = ref<Record<string, string>>({})
const dispatchingOrderId = ref<string | null>(null)

const dispatchHosts = computed<DispatchHostOption[]>(() => {
  const seen = new Map<string, DispatchHostOption>()
  for (const dev of swarmStore.devices) {
    if (!dev.device_id) continue
    const prev = seen.get(dev.device_id)
    if (!prev) {
      seen.set(dev.device_id, { host_id: dev.device_id, healthy: Boolean(dev.healthy) })
    } else if (dev.healthy) {
      prev.healthy = true
    }
  }
  return Array.from(seen.values())
})

function dispatchDraft(order: WorkOrderInfo): WorkOrderDispatchPayload {
  const existing = dispatchDraftByOrder.value[order.order_id]
  if (existing) return existing
  const presetHost =
    order.host_id && dispatchHosts.value.some((h) => h.host_id === order.host_id) ? order.host_id : ''
  return { host_id: presetHost, workspace_id: '', harness_id: '' }
}

function isHostInventoryLoading(hostId: string): boolean {
  if (!hostId) return false
  return swarmStore.loadingWorkspacesHost.has(hostId) || swarmStore.loadingHarnessHost.has(hostId)
}

function dispatchWorkspacesForHost(hostId: string): HostWorkspace[] {
  if (!hostId) return []
  const reported = swarmStore.workspacesByHost[hostId] || []
  const liveWsIds = new Set(
    swarmStore.devices
      .filter((d) => d.device_id === hostId && d.workspace_id && OPAQUE_WS_ID_RE.test(d.workspace_id))
      .map((d) => d.workspace_id)
  )
  const out: HostWorkspace[] = []
  const blockedIds = new Set<string>()
  for (const ws of reported) {
    if (!OPAQUE_WS_ID_RE.test(ws.workspace_id)) continue
    if (ws.state !== 'enrolled') {
      blockedIds.add(ws.workspace_id)
      continue
    }
    if (ws.connected || liveWsIds.has(ws.workspace_id)) {
      out.push(ws)
    }
  }
  for (const wsId of liveWsIds) {
    if (blockedIds.has(wsId) || out.some((w) => w.workspace_id === wsId)) continue
    out.push({
      workspace_id: wsId,
      label: wsId,
      state: 'enrolled',
      connected: true,
      last_seen: ''
    })
  }
  return out
}

function dispatchHarnessesForHost(hostId: string): HostHarnessInfo[] {
  if (!hostId) return []
  return (swarmStore.harnessesByHost[hostId] || []).filter((h) => h.status !== 'offline')
}

function formatDispatchLimitNum(val: number): string {
  return Number.isInteger(val) ? String(val) : val.toFixed(2).replace(/\.?0+$/, '')
}

function formatDispatchWorkspaceOption(ws: HostWorkspace): string {
  const title = ws.label || ws.workspace_id
  return `${title} (${ws.workspace_id})`
}

function formatDispatchHarnessOption(h: HostHarnessInfo): string {
  const lim = h.limits
  if (lim && typeof lim.remaining === 'number' && typeof lim.limit === 'number') {
    const unit = lim.unit && lim.unit !== 'unknown' ? ` ${lim.unit}` : ''
    return `${h.harness_id} (${formatDispatchLimitNum(lim.remaining)}/${formatDispatchLimitNum(lim.limit)}${unit})`
  }
  if (lim && typeof lim.used === 'number' && typeof lim.limit === 'number') {
    const rem = Math.max(0, lim.limit - lim.used)
    const unit = lim.unit && lim.unit !== 'unknown' ? ` ${lim.unit}` : ''
    return `${h.harness_id} (${formatDispatchLimitNum(rem)}/${formatDispatchLimitNum(lim.limit)}${unit})`
  }
  return h.harness_id
}

function syncDefaultHostSelections(orderId: string, hostId: string): void {
  const current = dispatchDraftByOrder.value[orderId]
  if (!current || current.host_id !== hostId) return
  const workspaces = dispatchWorkspacesForHost(hostId)
  const harnesses = dispatchHarnessesForHost(hostId)
  const nextWs =
    current.workspace_id && workspaces.some((w) => w.workspace_id === current.workspace_id)
      ? current.workspace_id
      : workspaces[0]?.workspace_id ?? ''
  const nextHarness =
    current.harness_id && harnesses.some((h) => h.harness_id === current.harness_id)
      ? current.harness_id
      : harnesses[0]?.harness_id ?? ''
  dispatchDraftByOrder.value = {
    ...dispatchDraftByOrder.value,
    [orderId]: { host_id: hostId, workspace_id: nextWs, harness_id: nextHarness }
  }
}

async function onDispatchHostSelect(orderId: string, hostId: string): Promise<void> {
  const { [orderId]: _err, ...restErrors } = dispatchErrorByOrder.value
  dispatchErrorByOrder.value = restErrors
  dispatchDraftByOrder.value = {
    ...dispatchDraftByOrder.value,
    [orderId]: { host_id: hostId, workspace_id: '', harness_id: '' }
  }
  if (!hostId) return
  await Promise.all([swarmStore.fetchHostWorkspaces(hostId), swarmStore.fetchHostHarnesses(hostId)])
  syncDefaultHostSelections(orderId, hostId)
}

function onDispatchFieldChange(
  orderId: string,
  field: 'workspace_id' | 'harness_id',
  value: string
): void {
  const order = orders.value.find((o) => o.order_id === orderId)
  const base = order ? dispatchDraft(order) : { host_id: '', workspace_id: '', harness_id: '' }
  const { [orderId]: _err, ...restErrors } = dispatchErrorByOrder.value
  dispatchErrorByOrder.value = restErrors
  dispatchDraftByOrder.value = {
    ...dispatchDraftByOrder.value,
    [orderId]: { ...base, [field]: value }
  }
}

function canSubmitDispatch(order: WorkOrderInfo): boolean {
  if (order.status !== 'QUEUED') return false
  if (mutatingOrderId.value === order.order_id || dispatchingOrderId.value === order.order_id) return false
  const draft = dispatchDraft(order)
  return Boolean(draft.host_id && draft.workspace_id && draft.harness_id)
}

async function submitOrderDispatch(order: WorkOrderInfo): Promise<void> {
  const draft = dispatchDraft(order)
  if (!draft.host_id || !draft.workspace_id || !draft.harness_id) return
  const { [order.order_id]: _err, ...restErrors } = dispatchErrorByOrder.value
  dispatchErrorByOrder.value = restErrors
  dispatchingOrderId.value = order.order_id
  try {
    const res = await swarmStore.dispatchOrder(order.order_id, {
      host_id: draft.host_id,
      workspace_id: draft.workspace_id,
      harness_id: draft.harness_id
    })
    if (!res.ok) {
      dispatchErrorByOrder.value = {
        ...dispatchErrorByOrder.value,
        [order.order_id]: res.message || t('orders.dispatch.error')
      }
    }
  } finally {
    dispatchingOrderId.value = null
  }
}

watch(
  [orders, dispatchHosts],
  ([orderList, hosts]) => {
    for (const order of orderList) {
      if (order.status !== 'QUEUED') continue
      if (dispatchDraftByOrder.value[order.order_id]) continue
      if (order.host_id && hosts.some((h) => h.host_id === order.host_id)) {
        void onDispatchHostSelect(order.order_id, order.host_id)
      }
    }
  },
  { immediate: true }
)

watch(activeTab, (tab) => {
  mobileDetailOpen.value = false
  historyLimit.value = HISTORY_PAGE
  if (tab === 'orders') {
    void swarmStore.fetchHosts()
  }
  ensureAutoSelection()
  syncSelectionHash()
})

watch([tasks, orders], ensureAutoSelection)

watch([statusFilter, search], () => {
  historyLimit.value = HISTORY_PAGE
})

async function refreshOrders() {
  await Promise.all([swarmStore.fetchOrders(), swarmStore.fetchHosts()])
}

// --- Task creation & device delegation ---------------------------------------

const newTask = ref<TaskCreateRequest>({
  task: chatStore.pendingTaskDraft || '',
  model: chatStore.selectedModel || 'qwen/qwen3-coder',
  provider: chatStore.selectedProvider || 'openrouter',
  mode: 'edit',
  workspace_dir: '.',
  allow_exec: false,
  allow_net: false,
  allow_destructive: false,
  allow_non_zdr: false,
  budget_limit_usd: -1,
  max_turns: 0,
  executor: 'botex',
  agent_type: 'default'
})

const selectedExecutorMode = ref<'botex' | 'device'>('botex')
const connectedDevices = ref<ConnectedDeviceInfo[]>([])
const selectedDeviceKey = ref<string>('')
const deviceDelegateForm = ref<{ skill: string; paramsJson: string; requireApproval: boolean }>({
  skill: '',
  paramsJson: '{}',
  requireApproval: false
})
const deviceDelegateError = ref<string>('')

const selectedDevice = computed<ConnectedDeviceInfo | null>(() => {
  return (
    connectedDevices.value.find(
      (d) => `${d.device_id}:${d.workspace_id}` === selectedDeviceKey.value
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

watch(selectedExecutorMode, (val) => {
  if (val === 'botex') {
    newTask.value.executor = val
  }
})

async function refreshConnectedDevices() {
  try {
    const res = await api.listConnectedDevices()
    connectedDevices.value = res.devices || []
    if (!selectedDeviceKey.value && connectedDevices.value.length > 0) {
      const preferred = connectedDevices.value.find((d) => d.can_delegate) || connectedDevices.value[0]
      selectedDeviceKey.value = `${preferred.device_id}:${preferred.workspace_id}`
    }
  } catch {
    connectedDevices.value = []
  }
}

function openDeviceDelegateModal(dev: ConnectedDeviceInfo) {
  selectedDeviceKey.value = `${dev.device_id}:${dev.workspace_id}`
  selectedExecutorMode.value = 'device'
  deviceDelegateError.value = ''
  showCreateModal.value = true
}

watch(showCreateModal, (open) => {
  if (open) {
    deviceDelegateError.value = ''
    refreshConnectedDevices()
  }
})

onMounted(() => {
  lgQuery?.addEventListener('change', onLgChange)
  window.addEventListener('hashchange', applyDeepLink)
  applyDeepLink()
  tasksStore.fetchTasks()
  tasksStore.startPolling()
  refreshOrders()
  if (chatStore.catalogModels.length === 0) {
    chatStore.fetchCatalogModels()
  }
  refreshConnectedDevices()

  if (chatStore.pendingTaskDraft) {
    newTask.value.task = chatStore.pendingTaskDraft
    newTask.value.model = chatStore.selectedModel
    newTask.value.provider = chatStore.selectedProvider
    chatStore.pendingTaskDraft = ''
    showCreateModal.value = true
  }
})

onUnmounted(() => {
  lgQuery?.removeEventListener('change', onLgChange)
  window.removeEventListener('hashchange', applyDeepLink)
  tasksStore.stopPolling()
})

function onSelectTaskModel(model: CatalogModel) {
  newTask.value.model = model.id
  newTask.value.provider = model.provider
  newTask.value.allow_non_zdr = !model.is_zdr_compliant || model.is_free
  chatStore.selectModel(model.id, model.provider)
}

async function cancelTask(id: string) {
  if (window.confirm(t('tasks.abort_confirm').replace('{id}', id))) {
    await tasksStore.cancelTask(id)
  }
}

function retryTask(task: TaskDetail) {
  if (!task.request) return
  selectedExecutorMode.value = 'botex'
  newTask.value = {
    ...newTask.value,
    ...task.request,
    task: task.request.task || task.task || newTask.value.task
  }
  showCreateModal.value = true
}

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

async function handleCreateTask() {
  if (selectedExecutorMode.value === 'device') {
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
        task: newTask.value.task.trim(),
        require_approval: deviceDelegateForm.value.requireApproval
      })
      showCreateModal.value = false
      selectTask(res.task_id)
      mobileDetailOpen.value = true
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

  if (!newTask.value.task.trim()) return
  const createdId = await tasksStore.createTask({
    ...newTask.value,
    executor: 'botex',
    budget_limit_usd: Number(newTask.value.budget_limit_usd),
    max_turns: Number(newTask.value.max_turns)
  })
  if (createdId) {
    showCreateModal.value = false
    selectTask(createdId)
    mobileDetailOpen.value = true
  }
}

// --- Class helpers -----------------------------------------------------------

function tabClass(active: boolean): string[] {
  return [
    'min-h-[44px] px-3 py-1.5 text-xs font-medium transition lg:min-h-[36px]',
    active ? 'bg-botex-800 text-sky-300' : 'text-slate-300 hover:text-white'
  ]
}

function pillClass(active: boolean): string[] {
  return [
    'min-h-[44px] shrink-0 px-3 py-1.5 text-xs font-medium transition lg:min-h-[36px]',
    active ? 'bg-botex-800 text-sky-300' : 'text-slate-300 hover:text-white'
  ]
}

function rowClass(selected: boolean): string[] {
  return [
    'w-full min-h-[44px] rounded-lg border px-3 py-2 text-left transition',
    selected ? 'border-cyan-500 bg-botex-800/70' : 'border-transparent hover:border-botex-700 hover:bg-botex-900'
  ]
}

function dotClass(status: string): string {
  return activeTab.value === 'tasks' ? statusDotColor(status) : orderDotColor(status)
}
</script>
