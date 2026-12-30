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
        <div
          class="flex overflow-hidden rounded-lg border border-botex-700 bg-botex-900"
          role="tablist"
          @keydown="onTabKeydown"
        >
          <button
            :ref="(el) => setTabRef('tasks', el)"
            type="button"
            role="tab"
            :aria-selected="activeTab === 'tasks'"
            :tabindex="activeTab === 'tasks' ? 0 : -1"
            :class="tabClass(activeTab === 'tasks')"
            @click="activeTab = 'tasks'"
          >
            {{ t('tasksTitle') }}
          </button>
          <button
            :ref="(el) => setTabRef('orders', el)"
            type="button"
            role="tab"
            :aria-selected="activeTab === 'orders'"
            :tabindex="activeTab === 'orders' ? 0 : -1"
            :class="tabClass(activeTab === 'orders')"
            @click="activeTab = 'orders'"
          >
            {{ t('orders.title') }}
          </button>
          <button
            :ref="(el) => setTabRef('backlog', el)"
            type="button"
            role="tab"
            :aria-selected="activeTab === 'backlog'"
            :tabindex="activeTab === 'backlog' ? 0 : -1"
            :aria-label="t('backlog.tab.aria').replace('{count}', String(pendingBacklogCount))"
            :class="tabClass(activeTab === 'backlog')"
            @click="activeTab = 'backlog'"
          >
            <span class="inline-flex items-center gap-1.5">
              <span>{{ t('backlog.title') }}</span>
              <span
                v-if="pendingBacklogCount > 0"
                class="inline-flex min-w-[1.25rem] items-center justify-center rounded-full border border-amber-500/40 bg-amber-950/70 px-1.5 py-0.5 font-mono text-[11px] font-semibold leading-none text-amber-200 tabular-nums"
              >
                {{ pendingBacklogCount }}
              </span>
            </span>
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
          v-if="activeTab === 'orders'"
          type="button"
          :disabled="reconcilingOrders"
          class="flex min-h-[44px] items-center space-x-1.5 rounded-lg border border-botex-700 bg-botex-900 px-3 py-1.5 text-xs font-medium text-slate-200 transition hover:bg-botex-800 disabled:opacity-50 lg:min-h-[36px]"
          @click="previewReconcileOrders"
        >
          <Loader2Icon v-if="reconcilingOrders" class="h-3.5 w-3.5 animate-spin text-amber-300" aria-hidden="true" />
          <SparklesIcon v-else class="h-3.5 w-3.5 text-amber-300" aria-hidden="true" />
          <span>{{ t('orders.reconcile.button') }}</span>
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

    <!-- Reconcile status notice (orders tab) -->
    <div
      v-if="activeTab === 'orders' && reconcileNotice"
      role="status"
      class="mx-4 mt-3 flex shrink-0 items-center justify-between gap-3 rounded-xl border border-sky-700/50 bg-sky-950/40 p-3 text-xs text-sky-100 sm:mx-6"
    >
      <span class="min-w-0 break-words">{{ reconcileNotice }}</span>
      <button
        type="button"
        class="min-h-[44px] shrink-0 px-2 text-sky-300 hover:text-white lg:min-h-[36px]"
        @click="reconcileNotice = null"
      >
        {{ t('backlog.dismiss_error') }}
      </button>
    </div>

    <!-- Error notice -->
    <div
      v-if="activeError"
      role="alert"
      class="mx-4 mt-3 flex shrink-0 items-center justify-between gap-3 rounded-xl border border-rose-700/60 bg-rose-950/50 p-3 text-xs text-rose-200 sm:mx-6"
    >
      <span class="min-w-0 truncate font-mono">{{ apiErrorMessage(activeError, t) }}</span>
      <div class="flex shrink-0 items-center gap-2">
        <button type="button" class="min-h-[44px] px-2 underline hover:text-white lg:min-h-[36px]" @click="refreshCurrent">
          {{ t('refresh') }}
        </button>
        <button
          v-if="activeTab === 'backlog'"
          type="button"
          class="min-h-[44px] px-2 text-rose-300 hover:text-white lg:min-h-[36px]"
          @click="backlogError = null"
        >
          {{ t('backlog.dismiss_error') }}
        </button>
      </div>
    </div>

    <!-- Body: rail (list) + live workspace inspector -->
    <div class="grid min-h-0 flex-1 grid-cols-1 grid-rows-[minmax(0,1fr)] gap-4 p-3 sm:p-4 lg:grid-cols-12 lg:gap-5 lg:overflow-hidden">
      <!-- Rail -->
      <section
        :class="['min-h-0 flex-col gap-3 lg:col-span-4', mobileShowsDetail ? 'hidden lg:flex' : 'flex']"
        :aria-label="activeTab === 'tasks' ? t('tasks.list.label') : activeTab === 'orders' ? t('orders.list.label') : t('backlog.list.label')"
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

        <!-- Backlog rail controls & list -->
        <BacklogRail
          v-if="activeTab === 'backlog'"
          :items="backlogItems"
          :status-filter="backlogStatusFilter"
          :selected-id="selectedBacklogId"
          :loading="loadingBacklog"
          :mutating-id="mutatingBacklogId"
          :quick-text="quickBacklogText"
          @update:status-filter="backlogStatusFilter = $event"
          @update:quick-text="quickBacklogText = $event"
          @submit-quick-add="submitQuickBacklog"
          @select="selectBacklogItem"
        />

        <!-- Filter pills + search (tasks / orders) -->
        <template v-else>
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
        </template>
      </section>

      <!-- Live Workspace Inspector -->
      <section
        :class="['min-h-0 flex-col gap-3 lg:col-span-8', mobileShowsDetail ? 'flex' : 'hidden lg:flex']"
        :aria-label="activeTab === 'tasks' ? t('tasks.inspector.label') : activeTab === 'orders' ? t('orders.inspector.label') : t('backlog.inspector.label')"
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

          <template v-else-if="activeTab === 'backlog'">
            <div v-if="promoteSuccessOrderId" role="status" class="mx-5 mt-4 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-emerald-500/40 bg-emerald-950/40 px-3 py-2 text-xs text-emerald-200">
              <span>{{ t('backlog.promote.success').replace('{id}', promoteSuccessOrderId) }}</span>
              <button
                type="button"
                class="min-h-[44px] font-mono text-xs font-semibold text-emerald-300 underline hover:text-white lg:min-h-[36px]"
                @click="openPromotedOrder(promoteSuccessOrderId)"
              >
                {{ t('backlog.promote.open_order') }}
              </button>
            </div>
            <div v-if="selectedBacklogItem" class="flex min-h-0 flex-1 flex-col overflow-y-auto">
              <div class="sticky top-0 z-10 flex flex-wrap items-start justify-between gap-3 border-b border-botex-800 bg-botex-900 px-5 py-3">
                <div class="min-w-0">
                  <h3 class="break-words font-mono text-sm font-bold text-slate-100">{{ selectedBacklogItem.item_id }}</h3>
                  <p v-if="selectedBacklogItem.host_origin" class="mt-0.5 font-mono text-xs text-slate-400">
                    {{ selectedBacklogItem.host_origin }}
                  </p>
                </div>
                <Badge :variant="backlogBadgeVariant(selectedBacklogItem.status)">
                  <span class="inline-flex items-center gap-1">
                    <component :is="backlogStatusIcon(selectedBacklogItem.status)" class="h-3 w-3" aria-hidden="true" />
                    <span>{{ backlogStatusLabel(selectedBacklogItem.status, t) }}</span>
                  </span>
                </Badge>
              </div>

              <div class="space-y-5 p-5">
                <p class="break-words text-sm leading-relaxed text-slate-100">
                  {{ selectedBacklogItem.transcript_masked || '—' }}
                </p>

                <dl class="grid grid-cols-1 gap-3 rounded-xl border border-botex-800 bg-botex-950/60 p-4 sm:grid-cols-2">
                  <div>
                    <dt class="font-mono text-[11px] font-semibold uppercase tracking-wider text-slate-400">{{ t('backlog.field.origin') }}</dt>
                    <dd class="mt-1 break-words font-mono text-xs text-slate-200">{{ selectedBacklogItem.host_origin || '—' }}</dd>
                  </div>
                  <div>
                    <dt class="font-mono text-[11px] font-semibold uppercase tracking-wider text-slate-400">{{ t('backlog.field.workspace') }}</dt>
                    <dd class="mt-1 break-words font-mono text-xs text-slate-200">{{ selectedBacklogItem.workspace_id || '—' }}</dd>
                  </div>
                  <div>
                    <dt class="font-mono text-[11px] font-semibold uppercase tracking-wider text-slate-400">{{ t('backlog.field.repo') }}</dt>
                    <dd class="mt-1 break-words font-mono text-xs text-slate-200">{{ selectedBacklogItem.repo_hint || '—' }}</dd>
                  </div>
                  <div>
                    <dt class="font-mono text-[11px] font-semibold uppercase tracking-wider text-slate-400">{{ t('backlog.field.created') }}</dt>
                    <dd class="mt-1 font-mono text-xs text-slate-200 tabular-nums">{{ formatIsoTime(selectedBacklogItem.created_at, lang) }}</dd>
                  </div>
                  <div>
                    <dt class="font-mono text-[11px] font-semibold uppercase tracking-wider text-slate-400">{{ t('backlog.field.expires') }}</dt>
                    <dd class="mt-1 font-mono text-xs text-slate-200 tabular-nums">{{ formatIsoTime(selectedBacklogItem.expires_at, lang) }}</dd>
                  </div>
                </dl>

                <div v-if="selectedBacklogParsedPreview" class="space-y-2">
                  <h4 class="font-mono text-xs font-semibold uppercase tracking-wider text-slate-300">
                    {{ t('backlog.field.parsed') }}
                  </h4>
                  <pre class="overflow-x-auto rounded-xl border border-botex-800 bg-botex-950 p-3 font-mono text-xs leading-relaxed text-slate-200">{{ selectedBacklogParsedPreview }}</pre>
                </div>

                <div class="flex flex-wrap items-center gap-2 border-t border-botex-800 pt-4">
                  <button
                    type="button"
                    :disabled="selectedBacklogItem.status === 'dispatched' || mutatingBacklogId === selectedBacklogItem.item_id"
                    class="inline-flex min-h-[44px] items-center gap-1.5 rounded-lg bg-brand-blue px-4 py-2 text-xs font-semibold text-white transition hover:bg-blue-600 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sky-500/60 disabled:opacity-50 lg:min-h-[36px]"
                    @click="promoteTarget = selectedBacklogItem"
                  >
                    <ArrowUpRightIcon class="h-4 w-4" aria-hidden="true" />
                    <span>{{ t('backlog.action.promote') }}</span>
                  </button>

                  <button
                    v-if="selectedBacklogItem.status !== 'deferred'"
                    type="button"
                    :disabled="mutatingBacklogId === selectedBacklogItem.item_id"
                    class="inline-flex min-h-[44px] items-center gap-1.5 rounded-lg border border-botex-700 bg-botex-800 px-3 py-1.5 text-xs font-medium text-slate-200 transition hover:bg-botex-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sky-500/60 disabled:opacity-50 lg:min-h-[36px]"
                    @click="setBacklogStatus(selectedBacklogItem.item_id, 'deferred')"
                  >
                    <span>{{ t('backlog.action.defer') }}</span>
                  </button>
                  <button
                    v-else
                    type="button"
                    :disabled="mutatingBacklogId === selectedBacklogItem.item_id"
                    class="inline-flex min-h-[44px] items-center gap-1.5 rounded-lg border border-botex-700 bg-botex-800 px-3 py-1.5 text-xs font-medium text-slate-200 transition hover:bg-botex-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sky-500/60 disabled:opacity-50 lg:min-h-[36px]"
                    @click="setBacklogStatus(selectedBacklogItem.item_id, 'pending')"
                  >
                    <span>{{ t('backlog.action.restore') }}</span>
                  </button>

                  <button
                    v-if="selectedBacklogItem.status !== 'dismissed'"
                    type="button"
                    :disabled="mutatingBacklogId === selectedBacklogItem.item_id"
                    class="inline-flex min-h-[44px] items-center gap-1.5 rounded-lg border border-botex-700 bg-botex-800 px-3 py-1.5 text-xs font-medium text-slate-200 transition hover:bg-botex-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sky-500/60 disabled:opacity-50 lg:min-h-[36px]"
                    @click="setBacklogStatus(selectedBacklogItem.item_id, 'dismissed')"
                  >
                    <span>{{ t('backlog.action.dismiss') }}</span>
                  </button>

                  <button
                    type="button"
                    :disabled="mutatingBacklogId === selectedBacklogItem.item_id"
                    class="inline-flex min-h-[44px] items-center gap-1.5 rounded-lg border border-rose-700/50 bg-rose-950/40 px-3 py-1.5 text-xs font-medium text-rose-200 transition hover:bg-rose-900/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-rose-500/60 disabled:opacity-50 lg:min-h-[36px]"
                    @click="deleteBacklogTarget = selectedBacklogItem"
                  >
                    <Trash2Icon class="h-3.5 w-3.5" aria-hidden="true" />
                    <span>{{ t('backlog.action.delete') }}</span>
                  </button>
                </div>
              </div>
            </div>
            <div v-else class="p-6 text-center text-xs text-slate-300">
              {{ t('backlog.select_prompt') }}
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
                  <OrderDispatchPanel :order="order" />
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
    <CreateTaskModal
      :is-open="showCreateModal"
      :task="newTask"
      :executor-mode="selectedExecutorMode"
      :connected-devices="connectedDevices"
      :selected-device-key="selectedDeviceKey"
      @close="showCreateModal = false"
      @open-model-selector="showModelSelector = true"
      @refresh-devices="refreshConnectedDevices"
      @task-created="onTaskCreated"
      @update:executor-mode="selectedExecutorMode = $event"
      @update:selected-device-key="selectedDeviceKey = $event"
    />

    <!-- Promote Backlog Item Modal -->
    <PromoteBacklogModal
      :target="promoteTarget"
      :busy="Boolean(promoteTarget && mutatingBacklogId === promoteTarget.item_id)"
      @close="promoteTarget = null"
      @confirm="confirmPromoteBacklog"
    />

    <!-- Reconcile Stale WorkOrders Confirmation (Step B after dry_run preview) -->
    <ConfirmDialog
      :open="reconcileCandidates.length > 0"
      :title="t('orders.reconcile.confirm_title')"
      :body="reconcileConfirmBody"
      :confirm-label="t('orders.reconcile.confirm_btn')"
      :danger="true"
      :busy="reconcilingOrders"
      @close="reconcileCandidates = []"
      @confirm="confirmReconcileOrders"
    >
      <ul
        v-if="reconcileCandidates.length > 0"
        class="mt-3 max-h-40 space-y-1 overflow-y-auto rounded-lg border border-botex-800 bg-botex-950 p-2.5 font-mono text-xs text-slate-200 tabular-nums"
      >
        <li v-for="cid in reconcileCandidates.slice(0, 10)" :key="cid" class="truncate">
          {{ cid }}
        </li>
        <li v-if="reconcileCandidates.length > 10" class="text-slate-400">
          {{ t('orders.reconcile.more').replace('{count}', String(reconcileCandidates.length - 10)) }}
        </li>
      </ul>
    </ConfirmDialog>

    <!-- Delete Backlog Item Confirmation -->
    <ConfirmDialog
      :open="Boolean(deleteBacklogTarget)"
      :title="t('backlog.delete.title')"
      :body="deleteBacklogTarget ? t('backlog.delete.body').replace('{id}', deleteBacklogTarget.item_id) : ''"
      :confirm-label="t('backlog.delete.confirm')"
      :danger="true"
      :busy="Boolean(deleteBacklogTarget && mutatingBacklogId === deleteBacklogTarget.item_id)"
      @close="deleteBacklogTarget = null"
      @confirm="confirmDeleteBacklog"
    />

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
import { useSwarmStore } from '../stores/swarm'
import { useI18n } from '../i18n'
import { parseHashQuery, parseHashRoute } from '../utils/hashRoute'
import type {
  BacklogItem,
  BacklogStatus,
  CatalogModel,
  ConnectedDeviceInfo,
  TaskCreateRequest,
  TaskDetail,
  WorkOrderInfo
} from '../api/types'
import { api } from '../api/client'
import ConfirmDialog from '../components/common/ConfirmDialog.vue'
import Badge from '../components/common/Badge.vue'
import ModelSelectorModal from '../components/chat/ModelSelectorModal.vue'
import BacklogRail, {
  backlogBadgeVariant,
  backlogStatusIcon,
  backlogStatusLabel,
  formatIsoTime,
  parseBacklogPayload,
  type BacklogFilter
} from '../components/tasks/BacklogRail.vue'
import CreateTaskModal from '../components/tasks/CreateTaskModal.vue'
import OrderDispatchPanel from '../components/tasks/OrderDispatchPanel.vue'
import PromoteBacklogModal, { type PromoteBacklogFormPayload } from '../components/tasks/PromoteBacklogModal.vue'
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
  ArrowUpRight as ArrowUpRightIcon,
  ChevronDown as ChevronDownIcon,
  Cpu as CpuIcon,
  Loader2 as Loader2Icon,
  Plus as PlusIcon,
  RefreshCw as RefreshCwIcon,
  Search as SearchIcon,
  Sparkles as SparklesIcon,
  Trash2 as Trash2Icon
} from 'lucide-vue-next'

const HISTORY_PAGE = 10
// Only `#tasks…` deep links belong to this view; anything else is left to the shell.
const TASKS_ROUTE_VIEWS = new Set(['tasks'])
const OPAQUE_WS_ID_RE = /^[A-Za-z0-9_-]{1,128}$/

const tasksStore = useTasksStore()
const chatStore = useChatStore()
const swarmStore = useSwarmStore()
const { tasks, currentTask } = storeToRefs(tasksStore)
const {
  orders,
  loadingOrders,
  mutatingOrderId,
  reconcilingOrders,
  error: swarmError,
  backlogItems,
  loadingBacklog,
  backlogError,
  mutatingBacklogId
} = storeToRefs(swarmStore)
const { t, tc, lang } = useI18n()

type TasksTab = 'tasks' | 'orders' | 'backlog'
const TAB_ORDER: readonly TasksTab[] = ['tasks', 'orders', 'backlog']
const activeTab = ref<TasksTab>('tasks')
const tabRefs = ref<Partial<Record<TasksTab, HTMLButtonElement | null>>>({})

function setTabRef(tab: TasksTab, el: unknown): void {
  tabRefs.value[tab] = el instanceof HTMLButtonElement ? el : null
}

function onTabKeydown(e: KeyboardEvent): void {
  if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return
  e.preventDefault()
  const idx = TAB_ORDER.indexOf(activeTab.value)
  const nextIdx = (idx + (e.key === 'ArrowRight' ? 1 : -1) + TAB_ORDER.length) % TAB_ORDER.length
  const nextTab = TAB_ORDER[nextIdx]
  activeTab.value = nextTab
  tabRefs.value[nextTab]?.focus()
}

// --- Personal Backlog --------------------------------------------------------

const backlogStatusFilter = ref<BacklogFilter>('pending')
const quickBacklogText = ref('')
const selectedBacklogId = ref<string>('')
const deleteBacklogTarget = ref<BacklogItem | null>(null)
const promoteTarget = ref<BacklogItem | null>(null)
const promoteSuccessOrderId = ref<string | null>(null)

const pendingBacklogCount = computed(
  () => backlogItems.value.filter((item) => item.status === 'pending').length
)

const filteredBacklogItems = computed(() => {
  if (backlogStatusFilter.value === 'all') return backlogItems.value
  return backlogItems.value.filter((item) => item.status === backlogStatusFilter.value)
})

const selectedBacklogItem = computed<BacklogItem | null>(
  () => backlogItems.value.find((item) => item.item_id === selectedBacklogId.value) ?? null
)

const selectedBacklogParsedPreview = computed<string>(() => {
  if (!selectedBacklogItem.value) return ''
  const parsed = parseBacklogPayload(selectedBacklogItem.value)
  if (Object.keys(parsed).length === 0) return ''
  return JSON.stringify(parsed, null, 2)
})

function selectBacklogItem(itemId: string): void {
  selectedBacklogId.value = itemId
  promoteSuccessOrderId.value = null
  mobileDetailOpen.value = true
  syncSelectionHash()
}

async function submitQuickBacklog(): Promise<void> {
  const text = quickBacklogText.value.trim()
  if (!text) return
  const res = await swarmStore.createBacklogItem({ transcript_masked: text, status: 'pending' })
  if (res.ok && res.item) {
    quickBacklogText.value = ''
    if (backlogStatusFilter.value !== 'all' && backlogStatusFilter.value !== 'pending') {
      backlogStatusFilter.value = 'pending'
    }
    selectBacklogItem(res.item.item_id)
  }
}

async function setBacklogStatus(itemId: string, status: BacklogStatus): Promise<void> {
  await swarmStore.updateBacklogItem(itemId, { status })
}

async function confirmPromoteBacklog(payload: PromoteBacklogFormPayload): Promise<void> {
  const item = promoteTarget.value
  if (!item) return
  const res = await swarmStore.promoteBacklogToOrder(item, { payload: { goal: payload.goal, workspace_id: payload.workspace_id, mode_request: payload.mode_request } })
  if (res.ok && res.order_id) {
    promoteTarget.value = null
    promoteSuccessOrderId.value = res.order_id
  }
}

function openPromotedOrder(orderId: string): void {
  if (activeTab.value !== 'orders') {
    preserveMobileDetailOnTabChange = true
    activeTab.value = 'orders'
  }
  void selectOrder(orderId)
  mobileDetailOpen.value = true
}

async function confirmDeleteBacklog(): Promise<void> {
  const item = deleteBacklogTarget.value
  if (!item) return
  const res = await swarmStore.deleteBacklogItem(item.item_id)
  deleteBacklogTarget.value = null
  if (res.ok && selectedBacklogId.value === item.item_id) {
    selectedBacklogId.value = ''
    mobileDetailOpen.value = false
  }
}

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

const isListLoading = computed(() =>
  activeTab.value === 'tasks'
    ? tasksStore.isLoading
    : activeTab.value === 'orders'
      ? loadingOrders.value
      : loadingBacklog.value
)
const isRefreshing = isListLoading
const activeError = computed(() =>
  activeTab.value === 'tasks'
    ? tasksStore.errorMessage
    : activeTab.value === 'orders'
      ? swarmError.value
      : backlogError.value
)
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
  activeTab.value === 'tasks'
    ? selectedTaskId.value
    : activeTab.value === 'orders'
      ? (swarmStore.selectedOrderId ?? '')
      : selectedBacklogId.value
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
  const paramKey =
    activeTab.value === 'tasks' ? 'task' : activeTab.value === 'orders' ? 'order' : 'backlog'
  const query = selectedId.value ? `${paramKey}=${encodeURIComponent(selectedId.value)}` : ''
  const next = `#tasks${query ? `?${query}` : ''}`
  if (window.location.hash !== next) window.history.replaceState(null, '', next)
}

function selectTask(id: string): void {
  selectedTaskId.value = id
  syncSelectionHash()
  void tasksStore.fetchTask(id)
}

function onTaskCreated(id: string): void {
  selectTask(id)
  mobileDetailOpen.value = true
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

// `#tasks?order=<id>`, `#tasks?task=<id>`, `#tasks?backlog=<id>`
function applyDeepLink(): void {
  const route = parseHashRoute(window.location.hash, TASKS_ROUTE_VIEWS)
  if (route.view !== 'tasks') return
  const params = parseHashQuery(route.query, ['order', 'task', 'backlog'])
  if (params.order) {
    if (activeTab.value !== 'orders') {
      preserveMobileDetailOnTabChange = true
      activeTab.value = 'orders'
    }
    void selectOrder(params.order)
    mobileDetailOpen.value = true
  } else if (params.backlog) {
    if (activeTab.value !== 'backlog') {
      preserveMobileDetailOnTabChange = true
      activeTab.value = 'backlog'
    }
    selectedBacklogId.value = params.backlog
    mobileDetailOpen.value = true
  } else if (params.task) {
    if (activeTab.value !== 'tasks') {
      preserveMobileDetailOnTabChange = true
      activeTab.value = 'tasks'
    }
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
  if (activeTab.value === 'backlog') {
    if (selectedBacklogId.value) return
    const firstPending = filteredBacklogItems.value[0]
    if (firstPending) selectedBacklogId.value = firstPending.item_id
    return
  }
  if (swarmStore.selectedOrderId) return
  const firstActive =
    orders.value.find((o) => o.status === 'RUNNING') ?? orders.value.find((o) => o.status === 'QUEUED')
  if (firstActive) void selectOrder(firstActive.order_id)
}

async function refreshCurrent(): Promise<void> {
  if (activeTab.value === 'tasks') await tasksStore.fetchTasks()
  else if (activeTab.value === 'orders') await refreshOrders()
  else await swarmStore.fetchBacklog()
}

// --- 2-Step Stale Reconcile --------------------------------------------------

const reconcileCandidates = ref<string[]>([])
const reconcileNotice = ref<string | null>(null)

const reconcileConfirmBody = computed(() =>
  t('orders.reconcile.confirm_body').replace('{count}', String(reconcileCandidates.value.length))
)

async function previewReconcileOrders(): Promise<void> {
  reconcileNotice.value = null
  const res = await swarmStore.reconcileWorkOrders({ dry_run: true })
  if (!res.ok || !res.result) return
  if (res.result.candidates.length === 0) {
    reconcileNotice.value = t('orders.reconcile.none')
    return
  }
  reconcileCandidates.value = [...res.result.candidates]
}

async function confirmReconcileOrders(): Promise<void> {
  const res = await swarmStore.reconcileWorkOrders({ dry_run: false })
  reconcileCandidates.value = []
  // Backend sets ok: false on partial failure (HTTP 200 with non-empty errors[]),
  // whereas transport/HTTP errors leave res.result undefined and set swarmStore.error.
  if (!res.result) return
  const cancelledCount = res.result.cancelled.length
  const errorCount = res.result.errors.length
  reconcileNotice.value =
    errorCount > 0
      ? t('orders.reconcile.done_with_errors')
          .replace('{cancelled}', String(cancelledCount))
          .replace('{errors}', String(errorCount))
      : t('orders.reconcile.done').replace('{cancelled}', String(cancelledCount))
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

let preserveMobileDetailOnTabChange = false

watch(activeTab, (tab) => {
  if (preserveMobileDetailOnTabChange) {
    preserveMobileDetailOnTabChange = false
  } else {
    mobileDetailOpen.value = false
  }
  historyLimit.value = HISTORY_PAGE
  if (tab === 'orders') {
    void swarmStore.fetchHosts()
  } else if (tab === 'backlog') {
    void swarmStore.fetchBacklog()
  }
  ensureAutoSelection()
  syncSelectionHash()
})

watch([tasks, orders, backlogItems], ensureAutoSelection)

watch([statusFilter, search], () => {
  historyLimit.value = HISTORY_PAGE
})

async function refreshOrders() {
  await Promise.all([swarmStore.fetchOrders(), swarmStore.fetchHosts()])
}

// --- Task creation & connected devices ---------------------------------------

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
  recipe: '',
  executor: 'botex',
  agent_type: 'default'
})

const selectedExecutorMode = ref<'botex' | 'device'>('botex')
const connectedDevices = ref<ConnectedDeviceInfo[]>([])
const selectedDeviceKey = ref<string>('')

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
  showCreateModal.value = true
}

onMounted(() => {
  lgQuery?.addEventListener('change', onLgChange)
  window.addEventListener('hashchange', applyDeepLink)
  applyDeepLink()
  tasksStore.fetchTasks()
  tasksStore.startPolling()
  refreshOrders()
  void swarmStore.fetchBacklog()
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

// --- Class helpers -----------------------------------------------------------

function tabClass(active: boolean): string[] {
  return [
    'min-h-[44px] px-3 py-1.5 text-xs font-medium transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-sky-500/60 lg:min-h-[36px]',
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
