<template>
  <div class="h-full overflow-y-auto bg-botex-950 p-4 sm:p-6 space-y-6">
    <!-- View Header -->
    <div class="flex flex-wrap items-center justify-between gap-4 border-b border-botex-800 pb-4">
      <div>
        <h2 class="text-xl font-bold text-slate-100 flex items-center space-x-2">
          <DatabaseIcon class="w-5 h-5 text-cyan-400" aria-hidden="true" />
          <span>{{ t('memoryTitle') }}</span>
        </h2>
        <p class="text-xs text-slate-300 mt-1">
          {{ t('memorySubtitle') }}
        </p>
      </div>

      <div class="flex flex-wrap items-center gap-2 w-full sm:w-auto">
        <!-- View Toggle (Cards vs Graph) -->
        <div class="flex items-center bg-botex-900 border border-botex-700 rounded-lg p-0.5 shrink-0">
          <button
            type="button"
            class="min-h-[44px] lg:min-h-[36px] px-2.5 sm:px-3 py-1 rounded-md text-xs font-medium transition flex items-center space-x-1"
            :class="viewMode === 'cards' ? 'bg-botex-800 text-white shadow' : 'text-slate-400 hover:text-slate-200'"
            :aria-pressed="viewMode === 'cards'"
            @click="switchToCards"
          >
            <LayoutGridIcon class="w-3.5 h-3.5" aria-hidden="true" />
            <span>{{ locale === 'pl' ? 'Karty' : 'Cards' }}</span>
          </button>
          <button
            type="button"
            class="min-h-[44px] lg:min-h-[36px] px-2.5 sm:px-3 py-1 rounded-md text-xs font-medium transition flex items-center space-x-1"
            :class="viewMode === 'graph' ? 'bg-botex-800 text-cyan-400 shadow' : 'text-slate-400 hover:text-slate-200'"
            :aria-pressed="viewMode === 'graph'"
            @click="switchToGraph"
          >
            <NetworkIcon class="w-3.5 h-3.5" aria-hidden="true" />
            <span>{{ locale === 'pl' ? 'Graf' : 'Graph' }}</span>
          </button>
        </div>

        <button
          v-if="projects.length > 0"
          type="button"
          class="min-h-[44px] lg:min-h-[36px] min-w-[44px] justify-center px-2.5 sm:px-3 py-1 rounded-lg bg-botex-900 hover:bg-botex-800 border border-botex-700 text-xs font-medium text-slate-200 transition flex items-center space-x-1 shrink-0 disabled:opacity-50"
          :disabled="mergeableProjects.length === 0"
          :aria-label="t('memory.merge.open')"
          @click="openMergeModal"
        >
          <GitMergeIcon class="w-3.5 h-3.5 text-emerald-400" aria-hidden="true" />
          <span class="hidden sm:inline">{{ t('memory.merge.open') }}</span>
        </button>

        <button
          type="button"
          class="min-h-[44px] lg:min-h-[36px] min-w-[44px] justify-center px-2.5 sm:px-3 py-1 rounded-lg bg-botex-900 hover:bg-botex-800 border border-botex-700 text-xs font-medium text-slate-200 transition flex items-center space-x-1 shrink-0"
          :aria-label="t('refresh')"
          @click="refreshCurrentView"
        >
          <RefreshCwIcon class="w-3.5 h-3.5" :class="{ 'animate-spin': memoryStore.isLoading || memoryStore.isGraphLoading }" aria-hidden="true" />
          <span class="hidden sm:inline">{{ t('refresh') }}</span>
        </button>

        <button
          type="button"
          class="min-h-[44px] lg:min-h-[36px] px-3 py-1 rounded-lg bg-brand-blue hover:bg-blue-600 text-xs font-semibold text-white transition flex items-center space-x-1 shrink-0"
          @click="openCreateModal"
        >
          <PlusIcon class="w-3.5 h-3.5" aria-hidden="true" />
          <span>{{ t('addMemory') }}</span>
        </button>
      </div>
    </div>

    <!-- Error notice -->
    <div
      v-if="memoryStore.errorMessage"
      role="alert"
      class="p-3 rounded-xl bg-rose-950/50 border border-rose-700/60 text-xs text-rose-200 flex items-center justify-between gap-3"
    >
      <span class="font-mono truncate">{{ apiErrorMessage(memoryStore.errorMessage, t) }}</span>
      <button type="button" class="shrink-0 underline hover:text-white min-h-[44px] px-2" @click="refreshCurrentView">{{ t('refresh') }}</button>
    </div>

    <div
      v-if="actionNotice"
      role="status"
      class="p-3 rounded-xl bg-emerald-950/40 border border-emerald-700/50 text-xs text-emerald-200"
    >
      {{ actionNotice }}
    </div>

    <!-- Curator Status Banner / Card -->
    <div
      v-if="curatorStatus"
      class="rounded-xl border border-botex-800 bg-botex-900/60 p-3.5 sm:p-4 text-xs transition space-y-2.5"
    >
      <div class="flex flex-wrap items-center justify-between gap-2.5">
        <div class="flex items-center space-x-2.5">
          <div
            class="w-7 h-7 rounded-lg flex items-center justify-center shrink-0"
            :class="curatorStatus.is_healthy ? 'bg-emerald-950/60 text-emerald-400 border border-emerald-800/60' : 'bg-amber-950/60 text-amber-400 border border-amber-800/60'"
          >
            <ShieldCheckIcon v-if="curatorStatus.is_healthy" class="w-4 h-4" aria-hidden="true" />
            <SparklesIcon v-else class="w-4 h-4" aria-hidden="true" />
          </div>
          <div>
            <div class="flex items-center space-x-2">
              <span class="font-bold text-slate-100">
                {{ locale === 'pl' ? 'Nocny Kurator Grafu Wiedzy' : 'Knowledge Graph Curator' }}
              </span>
              <span
                class="px-2 py-0.5 rounded text-xs font-mono uppercase font-bold"
                :class="curatorStatus.is_healthy ? 'bg-emerald-900/50 text-emerald-300 border border-emerald-700/50' : 'bg-amber-900/50 text-amber-300 border border-amber-700/50'"
              >
                {{ curatorStatus.is_healthy ? (locale === 'pl' ? 'Zdrowy' : 'Healthy') : (locale === 'pl' ? 'Wymaga uwagi' : 'Attention') }}
              </span>
              <span v-if="curatorStatus.tier_used && curatorStatus.tier_used !== 'none'" class="text-xs font-mono text-slate-400 bg-botex-950 px-1.5 py-0.5 rounded border border-botex-800">
                {{ curatorStatus.tier_used }}
              </span>
            </div>
            <p v-if="curatorStatus.summary" class="text-slate-300 text-xs mt-0.5 line-clamp-1">
              {{ curatorStatus.summary }}
            </p>
          </div>
        </div>

        <div class="flex items-center space-x-2 shrink-0">
          <button
            type="button"
            :disabled="isCuratorRunning"
            class="min-h-[44px] lg:min-h-[32px] px-3 py-1 rounded-lg bg-botex-800 hover:bg-botex-700 border border-botex-700 text-xs font-medium text-slate-200 transition flex items-center space-x-1.5 disabled:opacity-50"
            @click="showCuratorConfirm = true"
          >
            <RefreshCwIcon class="w-3.5 h-3.5 text-cyan-400" :class="{ 'animate-spin': isCuratorRunning }" aria-hidden="true" />
            <span>{{ isCuratorRunning ? (locale === 'pl' ? 'Analiza w toku...' : 'Curating...') : (locale === 'pl' ? 'Uruchom Kuratora' : 'Run Curator') }}</span>
          </button>
        </div>
      </div>

      <!-- Quick Metrics Strip -->
      <div class="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs font-mono text-slate-400 pt-1 border-t border-botex-800/60">
        <span>{{ locale === 'pl' ? 'Węzły' : 'Nodes' }}: <strong class="text-slate-200">{{ curatorStatus.total_nodes }}</strong></span>
        <span>{{ locale === 'pl' ? 'Relacje' : 'Edges' }}: <strong class="text-slate-200">{{ curatorStatus.total_edges }}</strong></span>
        <span>{{ locale === 'pl' ? 'Osierocone' : 'Orphans' }}: <strong :class="curatorStatus.orphan_count > 0 ? 'text-amber-400 font-bold' : 'text-slate-200'">{{ curatorStatus.orphan_count }}</strong><span v-if="curatorStatus.orphan_ratio !== undefined" class="text-slate-500 ml-1">({{ Math.round(curatorStatus.orphan_ratio * 100) }}%)</span></span>
        <span v-if="curatorStatus.ledger_count">{{ locale === 'pl' ? 'Ledger' : 'Ledger' }}: <strong class="text-slate-300">{{ curatorStatus.ledger_count }}</strong></span>
        <span>{{ locale === 'pl' ? 'Martwe linki' : 'Broken' }}: <strong :class="curatorStatus.broken_count > 0 ? 'text-rose-400 font-bold' : 'text-slate-200'">{{ curatorStatus.broken_count }}</strong></span>
        <span v-if="curatorStatus.is_stale" class="text-amber-400 font-semibold">
          {{ locale === 'pl' ? 'Nieaktualny' : 'Stale' }}
        </span>
        <span v-if="curatorStatus.last_run_timestamp" class="text-slate-400">
          {{ locale === 'pl' ? 'Ostatni audyt' : 'Last run' }}: {{ new Date(curatorStatus.last_run_timestamp).toLocaleTimeString() }}
        </span>
      </div>

      <div
        v-if="lastCuratorRunResult"
        role="status"
        class="rounded-lg bg-cyan-950/30 border border-cyan-800/40 px-2.5 py-1.5 text-xs text-cyan-100"
      >
        <span class="font-semibold">{{ t('memory.curator.last_result') }}</span>
        <span v-if="lastCuratorRunResult.status" class="font-mono text-cyan-300/90">[{{ lastCuratorRunResult.status }}]</span>
        <span>{{ lastCuratorRunResult.summary }}</span>
      </div>

      <div
        v-if="curatorStatus.degraded_reasons && curatorStatus.degraded_reasons.length > 0"
        class="flex flex-wrap items-center gap-1.5 pt-1 text-xs text-amber-300/90"
      >
        <span
          v-for="(reason, idx) in curatorStatus.degraded_reasons"
          :key="idx"
          class="px-2 py-0.5 rounded bg-amber-950/60 border border-amber-800/60 font-mono"
        >
          {{ reason }}
        </span>
      </div>
    </div>

    <!-- Filter Component -->
    <MemoryFilter
      v-model:scope="activeScope"
      v-model:project="filterProject"
      :projects="projects"
      v-model:query="searchQuery"
      v-model:kind="filterKind"
      :kind-counts="kindCounts"
      v-model:tag="filterTag"
      v-model:hide-receipts="hideReceipts"
      @search="onSearchEnter"
    />

    <!-- GRAPH VIEW MODE -->
    <div v-if="viewMode === 'graph'" class="space-y-4">
      <div
        v-if="memoryStore.graphError"
        role="alert"
        class="p-3 rounded-xl bg-rose-950/50 border border-rose-700/60 text-xs text-rose-200 flex items-center justify-between gap-3"
      >
        <span class="truncate">{{ t('memory.graph.error') }}</span>
        <button type="button" class="shrink-0 underline hover:text-white min-h-[44px] px-2" @click="retryGraph">{{ t('refresh') }}</button>
      </div>
      <div
        v-if="memoryStore.graphNotice === 'GRAPH_PARTIAL'"
        role="status"
        class="p-3 rounded-xl bg-amber-950/50 border border-amber-700/60 text-xs text-amber-200"
      >
        {{ t('memory.graph.partial') }}
      </div>
      <div v-if="memoryStore.isGraphLoading" role="status" class="w-full h-[clamp(320px,65dvh,600px)] flex items-center justify-center rounded-xl border border-botex-800 bg-botex-900/40">
        <div class="flex flex-col items-center space-y-3 text-slate-400 text-xs">
          <RefreshCwIcon class="w-6 h-6 animate-spin text-cyan-400" aria-hidden="true" />
          <span>{{ locale === 'pl' ? 'Ładowanie topologii grafu...' : 'Loading knowledge graph topology...' }}</span>
        </div>
      </div>
      <MemoryGraphView
        v-else
        :nodes="filteredGraphNodes"
        :edges="filteredGraphEdges"
        :health="graphHealth"
        :dataset-key="activeScope"
        :chrome-suppressed="Boolean(memoryStore.graphError)"
        :provenance="graphProvenance"
        @select-node="handleSelectGraphNode"
      />
    </div>

    <!-- CARDS LIST MODE -->
    <div v-else class="space-y-4">
      <div class="flex items-center justify-between text-xs text-slate-300 px-1">
        <span class="font-semibold uppercase tracking-wider font-mono" aria-live="polite">{{ t('vaultEntries') }} ({{ entriesCountLabel }})</span>
      </div>

      <!-- Skeleton Loader -->
      <div v-if="memoryStore.isLoading && entries.length === 0" class="grid grid-cols-1 lg:grid-cols-2 gap-4" aria-hidden="true">
        <div
          v-for="idx in 4"
          :key="idx"
          class="rounded-xl border border-botex-800 bg-botex-900/60 p-4 animate-pulse space-y-3"
        >
          <div class="flex items-center justify-between">
            <div class="h-4 w-44 bg-botex-800 rounded"></div>
            <div class="h-4 w-16 bg-botex-800 rounded"></div>
          </div>
          <div class="h-3 w-28 bg-botex-800/70 rounded"></div>
          <div class="h-12 w-full bg-botex-800/50 rounded"></div>
        </div>
      </div>

      <div
        v-else-if="visibleEntries.length === 0"
        class="rounded-xl border border-botex-800 bg-botex-900/50 p-10 text-center text-slate-300 text-xs space-y-3"
      >
        <p>{{ t('noMemoryFound') }}</p>
        <button
          type="button"
          class="inline-flex items-center space-x-1.5 min-h-[44px] px-3.5 py-2 rounded-lg bg-botex-800 hover:bg-botex-700 border border-botex-700 text-xs font-medium text-slate-100 transition"
          @click="openCreateModal"
        >
          <PlusIcon class="w-3.5 h-3.5 text-cyan-400" aria-hidden="true" />
          <span>{{ t('addMemory') }}</span>
        </button>
      </div>

      <div v-else class="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <MemoryCard
          v-for="entry in visibleEntries"
          :key="entry.memory_id"
          :entry="entry"
          @select="handleSelectCard(entry)"
          @delete="handleDeleteCard(entry)"
          @select-link="loadOtherNode"
          @select-tag="(t) => { filterTag = t }"
          @select-project="(p) => { filterProject = p }"
        />
      </div>

      <div v-if="visibleEntries.length > 0" class="flex flex-col items-center gap-2 pt-1 pb-2">
        <div
          v-if="hasMore"
          ref="loadMoreSentinel"
          class="h-1 w-full"
          aria-hidden="true"
        ></div>
        <button
          v-if="hasMore"
          type="button"
          class="min-h-[44px] px-4 py-2 rounded-lg bg-botex-900 hover:bg-botex-800 border border-botex-700 text-xs font-medium text-slate-100 transition flex items-center gap-2 disabled:opacity-60"
          :disabled="isLoadingMore"
          :aria-busy="isLoadingMore || undefined"
          @click="memoryStore.loadMoreMemory()"
        >
          <RefreshCwIcon class="w-3.5 h-3.5 text-cyan-400" :class="{ 'animate-spin': isLoadingMore }" aria-hidden="true" />
          <span>{{ isLoadingMore ? t('memory.loadingMore') : t('memory.loadMore') }}</span>
          <span v-if="remainingCount > 0" class="font-mono text-slate-400">({{ remainingCount }})</span>
        </button>
        <p v-else-if="totalCount > 0" class="text-xs text-slate-400 font-mono">
          {{ showingCountLabel }}
        </p>
      </div>
    </div>

    <!-- Node Detail Modal from Graph Selection -->
    <Modal
      :is-open="showNodeModal"
      :title="selectedNode?.title || (locale === 'pl' ? 'Szczegóły Notatki' : 'Memory Note Details')"
      :subtitle="selectedNode ? `ID: ${selectedNode.id} | Kind: ${selectedNode.kind} | Scope: ${selectedNode.scope}` : ''"
      max-width="2xl"
      @close="showNodeModal = false"
    >
      <div v-if="selectedNode" class="space-y-4 text-xs">
        <div class="flex flex-wrap items-center gap-2">
          <span class="px-2 py-0.5 rounded text-xs font-bold uppercase font-mono bg-botex-800 text-cyan-300 border border-botex-700">
            {{ selectedNode.kind }}
          </span>
          <span v-if="selectedNode.compiled_truth" class="px-2 py-0.5 rounded text-xs font-bold bg-cyan-950 text-cyan-400 border border-cyan-800 flex items-center space-x-1">
            <span><span aria-hidden="true">⭐ </span>{{ t('memory.compiled_truth') }}</span>
          </span>
          <span v-for="tag in selectedNode.tags" :key="tag" class="px-2 py-0.5 rounded text-xs bg-botex-900 text-slate-300 border border-botex-800 font-mono">
            #{{ tag }}
          </span>
        </div>

        <!-- Backlinks section -->
        <div class="rounded-lg bg-botex-900 border border-botex-800 p-3 space-y-2">
          <h4 class="font-semibold text-slate-200 text-xs flex items-center space-x-1.5">
            <Link2Icon class="w-3.5 h-3.5 text-cyan-400" aria-hidden="true" />
            <span>{{ locale === 'pl' ? 'Przychodzące odnośniki (Backlinks)' : 'Incoming Backlinks' }} ({{ nodeBacklinks.length }})</span>
          </h4>
          <div v-if="nodeBacklinks.length === 0" class="text-slate-400 italic text-xs">
            {{ locale === 'pl' ? 'Brak przychodzących wikilinków do tej notatki.' : 'No incoming wikilinks point to this note.' }}
          </div>
          <div v-else class="flex flex-wrap gap-2">
            <button
              v-for="b in nodeBacklinks"
              :key="b.id"
              type="button"
              class="min-h-[44px] lg:min-h-[36px] px-2 py-1 rounded bg-botex-950 hover:bg-botex-800 border border-botex-700 text-slate-200 font-mono text-xs transition flex items-center space-x-1"
              @click="loadOtherNode(b.id)"
            >
              <span>[[{{ b.id }}]]</span>
              <span class="text-slate-400 font-sans text-xs">({{ b.title }})</span>
            </button>
          </div>
        </div>

        <!-- Full Content View -->
        <div class="rounded-lg bg-botex-900/60 border border-botex-800 p-4 space-y-2 max-h-[55dvh] overflow-y-auto">
          <div class="flex items-center justify-between pb-2 border-b border-botex-800">
            <h4 class="font-semibold text-slate-200 text-xs">{{ locale === 'pl' ? 'Treść Notatki' : 'Note Content' }}</h4>
            <span class="text-xs font-mono text-slate-400 uppercase">{{ selectedNode.scope }}</span>
          </div>
          <MarkdownViewer v-if="nodeContent" :content="nodeContent" @navigate-wikilink="loadOtherNode" />
          <div v-else class="text-slate-400 italic text-xs py-4 text-center">
            {{ locale === 'pl' ? 'Ładowanie zawartości...' : 'Loading content...' }}
          </div>
        </div>
      </div>
      <template #footer>
        <div class="flex items-center justify-between w-full">
          <div v-if="selectedNode" class="flex items-center space-x-2">
            <Button variant="danger" size="sm" @click="showNodeDeleteConfirm = true">
              {{ t('memory.delete_note') }}
            </Button>
          </div>
          <div class="flex items-center space-x-2">
            <Button
              v-if="selectedNode"
              variant="secondary"
              size="sm"
              @click="handleEditSelectedNode"
            >
              {{ locale === 'pl' ? 'Edytuj' : 'Edit' }}
            </Button>
            <Button variant="secondary" size="sm" @click="showNodeModal = false">{{ t('close') }}</Button>
          </div>
        </div>
      </template>
    </Modal>

    <!-- Delete Note Confirmation -->
    <ConfirmDialog
      :open="showNodeDeleteConfirm"
      :title="t('memory.delete_note')"
      :body="t('memory.delete_note_confirm')"
      :busy="deletingNode"
      @close="showNodeDeleteConfirm = false"
      @confirm="handleDeleteSelectedNode"
    />

    <ConfirmDialog
      :open="showCuratorConfirm"
      :title="t('memory.curator.confirm_title')"
      :body="t('memory.curator.confirm_body')"
      :confirm-label="t('memory.curator.confirm_run')"
      :danger="false"
      :busy="isCuratorRunning"
      @close="showCuratorConfirm = false"
      @confirm="handleRunCurator"
    />

    <ConfirmDialog
      :open="showDiscardEntryConfirm"
      :title="t('memory.entry.discard_title')"
      :body="t('memory.entry.discard_body')"
      :confirm-label="t('memory.entry.discard_confirm')"
      @close="showDiscardEntryConfirm = false"
      @confirm="discardEntryChanges"
    />

    <!-- Project Merge Modal -->
    <Modal
      :is-open="showMergeModal"
      :title="t('memory.merge.title')"
      :subtitle="t('memory.merge.subtitle')"
      max-width="md"
      :close-on-backdrop="!isMerging"
      @close="closeMergeModal"
    >
      <form id="memory-merge-form" class="space-y-4 text-xs" @submit.prevent="handleMergeProject">
        <p class="text-xs text-slate-400 font-mono">{{ mergeScopeLabel }}</p>
        <div>
          <label for="memory-merge-source" class="block font-medium text-slate-200 mb-1">
            {{ t('memory.merge.sourceLabel') }}
          </label>
          <select
            id="memory-merge-source"
            v-model="mergeSource"
            :disabled="isMerging"
            class="w-full min-h-[44px] lg:min-h-[36px] bg-botex-950 border border-botex-700 rounded-lg px-3 py-1.5 text-base sm:text-xs text-slate-100 font-mono focus:outline-none focus:border-cyan-500"
          >
            <option v-for="item in mergeableProjects" :key="item.project" :value="item.project">
              {{ item.project }} ({{ item.count }})
            </option>
          </select>
        </div>

        <div>
          <label for="memory-merge-target" class="block font-medium text-slate-200 mb-1">
            {{ t('memory.merge.targetLabel') }}
          </label>
          <select
            id="memory-merge-target"
            v-model="mergeTargetChoice"
            :disabled="isMerging"
            class="w-full min-h-[44px] lg:min-h-[36px] bg-botex-950 border border-botex-700 rounded-lg px-3 py-1.5 text-base sm:text-xs text-slate-100 font-mono focus:outline-none focus:border-cyan-500"
          >
            <option value="__unassigned">{{ t('memory.merge.targetUnassigned') }}</option>
            <option v-for="item in mergeTargetProjects" :key="item.project" :value="item.project">
              {{ item.project }} ({{ item.count }})
            </option>
            <option value="__custom">{{ t('memory.merge.targetCustom') }}</option>
          </select>
        </div>

        <div v-if="mergeTargetChoice === '__custom'">
          <label for="memory-merge-custom-target" class="block font-medium text-slate-200 mb-1">
            {{ t('memory.merge.customLabel') }}
          </label>
          <input
            id="memory-merge-custom-target"
            v-model="mergeCustomTarget"
            type="text"
            autocapitalize="none"
            spellcheck="false"
            :disabled="isMerging"
            :placeholder="t('memory.merge.customPlaceholder')"
            class="w-full min-h-[44px] lg:min-h-[36px] bg-botex-950 border border-botex-700 rounded-lg px-3 py-1.5 text-base sm:text-xs text-slate-100 font-mono focus:outline-none focus:border-cyan-500"
          />
        </div>

        <p v-if="mergeValidationMessage" class="text-xs text-amber-300">
          {{ mergeValidationMessage }}
        </p>

        <div class="rounded-lg border border-amber-800/60 bg-amber-950/35 p-3 text-amber-100 leading-relaxed">
          {{ mergeImpactLabel }}
        </div>

        <div
          v-if="mergeError"
          role="alert"
          class="rounded-lg border border-rose-800/70 bg-rose-950/45 p-3 text-rose-200"
        >
          {{ mergeError }}
        </div>
      </form>

      <template #footer>
        <Button variant="secondary" size="sm" :disabled="isMerging" @click="closeMergeModal">
          {{ t('cancel') }}
        </Button>
        <Button
          variant="primary"
          size="sm"
          type="submit"
          form="memory-merge-form"
          :loading="isMerging"
          :disabled="!mergeFormValid"
        >
          {{ t('memory.merge.confirm') }}
        </Button>
      </template>
    </Modal>

    <!-- Create Memory Modal -->
    <Modal
      :is-open="showCreateModal"
      :title="isEditingEntry ? (locale === 'pl' ? 'Edytuj notatkę w pamięci' : 'Edit Memory Note') : (locale === 'pl' ? 'Zapisz notatkę w pamięci' : 'Save Note to Memory Vault')"
      :subtitle="isEditingEntry ? `ID: ${newEntry.memory_id}` : (locale === 'pl' ? 'Notatki są automatycznie indeksowane z wikilinkami [[target]] w Obsidianie.' : 'Notes are indexed with [[target]] wikilinks in Obsidian.')"
      max-width="xl"
      @close="requestCloseEntryModal"
    >
      <form @submit.prevent="handleSaveMemory" class="space-y-4 text-xs">
        <Input
          v-model="newEntry.title"
          :label="locale === 'pl' ? 'Tytuł notatki *' : 'Title / Summary *'"
          required
          :placeholder="t('memory.form.title_placeholder')"
        />

        <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
          <div>
            <label for="mem-entry-kind" class="block font-medium text-slate-200 mb-1">
              {{ locale === 'pl' ? 'Kategoria' : 'Entry Kind' }}
            </label>
            <select
              id="mem-entry-kind"
              v-model="newEntry.kind"
              class="w-full min-h-[44px] lg:min-h-[36px] bg-botex-950 border border-botex-700 rounded-lg p-2 text-base sm:text-xs text-slate-100"
            >
              <option v-for="kind in entryKindOptions" :key="kind" :value="kind">{{ kindLabel(kind) }}</option>
            </select>
          </div>

          <div>
            <label for="mem-entry-scope" class="block font-medium text-slate-200 mb-1">
              {{ locale === 'pl' ? 'Lokalizacja zapisu' : 'Storage Scope' }}
            </label>
            <select
              id="mem-entry-scope"
              v-model="newEntry.scope"
              class="w-full min-h-[44px] lg:min-h-[36px] bg-botex-950 border border-botex-700 rounded-lg p-2 text-base sm:text-xs text-slate-100 font-mono"
            >
              <option value="local">{{ t('chat.save_memory.scope.local') }}</option>
              <option value="global">{{ t('chat.save_memory.scope.global') }}</option>
            </select>
          </div>
        </div>

        <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
          <div>
            <label for="mem-entry-project" class="block font-medium text-slate-200 mb-1">
              {{ locale === 'pl' ? 'Projekt (slug)' : 'Project (slug)' }}
            </label>
            <input
              id="mem-entry-project"
              v-model="newEntry.project"
              type="text"
              list="botex-project-suggestions"
              :placeholder="t('memory.form.project_placeholder')"
              class="w-full min-h-[44px] lg:min-h-[36px] bg-botex-950 border border-botex-700 rounded-lg p-2 text-base sm:text-xs text-slate-100 font-mono"
            />
            <datalist id="botex-project-suggestions">
              <option v-for="p in projects.filter((i) => i.project)" :key="p.project" :value="p.project" />
            </datalist>
          </div>

          <div>
            <label for="mem-entry-tags" class="block font-medium text-slate-200 mb-1">
              {{ locale === 'pl' ? 'Tagi (oddzielone przecinkiem)' : 'Tags (comma separated)' }}
            </label>
            <input
              id="mem-entry-tags"
              v-model="rawTags"
              type="text"
              :placeholder="t('memory.form.tags_placeholder')"
              class="w-full min-h-[44px] lg:min-h-[36px] bg-botex-950 border border-botex-700 rounded-lg p-2 text-base sm:text-xs text-slate-100 font-mono"
            />
          </div>
        </div>

        <div>
          <label for="mem-entry-content" class="block font-medium text-slate-200 mb-1">
            {{ locale === 'pl' ? 'Treść (Markdown z [[wikilinkami]]) *' : 'Markdown Content (with [[wikilinks]]) *' }}
          </label>
          <textarea
            id="mem-entry-content"
            v-model="newEntry.content"
            rows="5"
            required
            :placeholder="locale === 'pl' ? 'Opisz ustalenia... możesz linkować inne notatki np. [[mem_xyz]]' : 'Describe decisions... link other notes like [[mem_xyz]]'"
            class="w-full rounded-lg bg-botex-950 border border-botex-700 text-slate-100 placeholder-slate-400 p-2.5 text-base sm:text-xs font-mono focus:outline-none focus:border-cyan-500"
          ></textarea>
        </div>
      </form>

      <template #footer>
        <Button variant="secondary" size="sm" @click="requestCloseEntryModal">{{ t('cancel') }}</Button>
        <Button
          variant="primary"
          size="sm"
          :loading="memoryStore.isSaving"
          @click="handleSaveMemory"
        >
          {{ t('saveToVault') }}
        </Button>
      </template>
    </Modal>
  </div>
</template>

<script setup lang="ts">
import { apiErrorMessage } from '../api/errors'
import { ref, computed, watch, onMounted, onBeforeUnmount } from 'vue'
import { storeToRefs } from 'pinia'
import { useMemoryStore } from '../stores/memory'
import { useI18n } from '../i18n'
import type { MemoryEntry, MemorySaveRequest, GraphNode, BacklinkItem } from '../api/types'
import MemoryFilter from '../components/memory/MemoryFilter.vue'
import MemoryCard from '../components/memory/MemoryCard.vue'
import MemoryGraphView from '../components/memory/MemoryGraphView.vue'
import Modal from '../components/common/Modal.vue'
import ConfirmDialog from '../components/common/ConfirmDialog.vue'
import MarkdownViewer from '../components/common/MarkdownViewer.vue'
import Button from '../components/common/Button.vue'
import Input from '../components/common/Input.vue'
import { scheduleSigmaIdlePrefetch } from '../composables/useSigmaIdlePrefetch'
import {
  Database as DatabaseIcon,
  Plus as PlusIcon,
  RefreshCw as RefreshCwIcon,
  LayoutGrid as LayoutGridIcon,
  Network as NetworkIcon,
  Link2 as Link2Icon,
  ShieldCheck as ShieldCheckIcon,
  Sparkles as SparklesIcon,
  GitMerge as GitMergeIcon
} from 'lucide-vue-next'

const memoryStore = useMemoryStore()
const {
  entries,
  projects,
  activeScope,
  filterProject,
  searchQuery,
  filterKind,
  filterTag,
  viewMode,
  graphNodes,
  graphEdges,
  graphHealth,
  curatorStatus,
  isCuratorRunning,
  totalCount,
  hasMore,
  isLoadingMore,
  hideReceipts
} = storeToRefs(memoryStore)

const { locale, t } = useI18n()

const showCuratorConfirm = ref(false)
const lastCuratorRunResult = ref<{ status?: string; summary?: string } | null>(null)
async function handleRunCurator() {
  try {
    const res = await memoryStore.triggerCuratorRun()
    lastCuratorRunResult.value = {
      status: typeof res?.status === 'string' ? res.status : undefined,
      summary: typeof res?.summary === 'string' ? res.summary : curatorStatus.value?.summary,
    }
    showCuratorConfirm.value = false
  } catch (err) {
    console.warn('Manual curator run failed:', err)
    showCuratorConfirm.value = false
  }
}

const showCreateModal = ref(false)
const showNodeModal = ref(false)
const selectedNode = ref<GraphNode | null>(null)
const showNodeDeleteConfirm = ref(false)
const deletingNode = ref(false)

const nodeContent = ref<string>('')
const nodeBacklinks = ref<BacklinkItem[]>([])
const rawTags = ref('')
const showDiscardEntryConfirm = ref(false)
const actionNotice = ref('')
let actionNoticeTimer: ReturnType<typeof setTimeout> | null = null
function showActionNotice(message: string) {
  actionNotice.value = message
  if (actionNoticeTimer) clearTimeout(actionNoticeTimer)
  actionNoticeTimer = setTimeout(() => {
    actionNotice.value = ''
    actionNoticeTimer = null
  }, 4000)
}

function interpolateMessage(template: string, values: Record<string, string | number>): string {
  let out = template
  for (const [key, value] of Object.entries(values)) {
    out = out.split(`{${key}}`).join(String(value))
  }
  return out
}

const showMergeModal = ref(false)
const mergeSource = ref('')
const mergeTargetChoice = ref('__unassigned')
const mergeCustomTarget = ref('')
const isMerging = ref(false)
const mergeError = ref('')

const mergeableProjects = computed(() => projects.value.filter((item) => item.project))
const mergeTargetProjects = computed(() => mergeableProjects.value.filter((item) => item.project !== mergeSource.value))
const mergeTargetProject = computed(() => {
  if (mergeTargetChoice.value === '__unassigned') return ''
  if (mergeTargetChoice.value === '__custom') return mergeCustomTarget.value.trim().toLowerCase()
  return mergeTargetChoice.value
})
const mergeCustomSlugValid = computed(() => /^[a-z0-9_-]{1,64}$/.test(mergeTargetProject.value))
const mergeValidationMessage = computed(() => {
  if (mergeTargetChoice.value === '__custom') {
    if (!mergeTargetProject.value) return t('memory.merge.customRequired')
    if (!mergeCustomSlugValid.value) return t('memory.merge.customInvalid')
  }
  if (mergeTargetProject.value && mergeTargetProject.value === mergeSource.value) {
    return t('memory.merge.sameProject')
  }
  return ''
})
const mergeFormValid = computed(() => {
  if (!mergeSource.value || mergeValidationMessage.value) return false
  return mergeTargetProject.value !== mergeSource.value
})
const mergeImpactLabel = computed(() => {
  const count = mergeableProjects.value.find((item) => item.project === mergeSource.value)?.count ?? 0
  const target = mergeTargetProject.value || t('memory.merge.targetUnassigned')
  return interpolateMessage(t('memory.merge.warning'), {
    count,
    source: mergeSource.value,
    target
  })
})
const mergeScopeLabel = computed(() => interpolateMessage(t('memory.merge.scopeNote'), { scope: activeScope.value }))

watch(mergeSource, (source) => {
  if (mergeTargetChoice.value === source) {
    mergeTargetChoice.value = '__unassigned'
  }
})

function openMergeModal() {
  mergeError.value = ''
  const filtered = filterProject.value && filterProject.value !== '_unassigned' ? filterProject.value : ''
  mergeSource.value = mergeableProjects.value.some((item) => item.project === filtered)
    ? filtered
    : (mergeableProjects.value[0]?.project || '')
  mergeTargetChoice.value = '__unassigned'
  mergeCustomTarget.value = ''
  showMergeModal.value = true
}

function closeMergeModal() {
  if (isMerging.value) return
  showMergeModal.value = false
  mergeError.value = ''
}

async function handleMergeProject() {
  if (!mergeFormValid.value || isMerging.value) return
  const source = mergeSource.value
  const target = mergeTargetProject.value
  isMerging.value = true
  mergeError.value = ''
  try {
    const res = await memoryStore.mergeProject(source, target, activeScope.value)
    showMergeModal.value = false
    showActionNotice(interpolateMessage(t('memory.merge.success'), {
      count: res.updated_count,
      source,
      target: target || t('memory.merge.targetUnassigned')
    }))
  } catch (err) {
    mergeError.value = apiErrorMessage(err, t)
  } finally {
    isMerging.value = false
  }
}

const newEntry = ref<MemorySaveRequest>({
  title: '',
  content: '',
  kind: 'context',
  tags: [],
  scope: 'local',
  workspace_dir: '.'
})

const isEditingEntry = computed(() => Boolean(newEntry.value.memory_id))
const BASE_KIND_OPTIONS = ['context', 'decision', 'lesson', 'handoff']
const entryKindOptions = computed(() => {
  const kinds = new Set(Object.keys(kindCounts.value))
  for (const kind of BASE_KIND_OPTIONS) kinds.add(kind)
  if (newEntry.value.kind) kinds.add(newEntry.value.kind)
  return [...kinds].sort()
})
function kindLabel(kind: string): string {
  const labels: Record<string, string> = {
    context: 'Context (Background)',
    decision: 'Architectural Decision',
    lesson: 'Meta Lesson',
    handoff: 'Handoff Notes',
  }
  return labels[kind] || kind
}
const entryFormSnapshot = ref('')
function snapshotEntryForm(): string {
  return JSON.stringify({
    title: newEntry.value.title,
    content: newEntry.value.content,
    kind: newEntry.value.kind,
    scope: newEntry.value.scope,
    project: newEntry.value.project || '',
    memory_id: newEntry.value.memory_id || '',
    rawTags: rawTags.value,
  })
}
function captureEntryFormSnapshot() {
  entryFormSnapshot.value = snapshotEntryForm()
}
const entryFormDirty = computed(() => showCreateModal.value && snapshotEntryForm() !== entryFormSnapshot.value)
function requestCloseEntryModal() {
  if (entryFormDirty.value) {
    showDiscardEntryConfirm.value = true
    return
  }
  showCreateModal.value = false
}
function discardEntryChanges() {
  showDiscardEntryConfirm.value = false
  showCreateModal.value = false
}

function isTaskReceipt(tags: string[] | undefined, id: string): boolean {
  if (id.startsWith('mem_task_')) return true
  return (tags || []).some((tag) => tag === 'task-receipt')
}

const visibleEntries = computed(() => {
  if (!hideReceipts.value) return entries.value
  return entries.value.filter((e) => !isTaskReceipt(e.tags, e.memory_id))
})

const entriesCountLabel = computed(() => {
  const shown = visibleEntries.value.length
  const total = totalCount.value || shown
  return total > shown ? `${shown} / ${total}` : String(total)
})
const remainingCount = computed(() => Math.max((totalCount.value || 0) - visibleEntries.value.length, 0))
const showingCountLabel = computed(() => interpolateMessage(t('memory.showingCount'), {
  shown: visibleEntries.value.length,
  total: totalCount.value || visibleEntries.value.length
}))

const loadMoreSentinel = ref<HTMLElement | null>(null)
let loadMoreObserver: IntersectionObserver | null = null

watch(loadMoreSentinel, (el) => {
  loadMoreObserver?.disconnect()
  loadMoreObserver = null
  if (!el || typeof IntersectionObserver === 'undefined') return
  loadMoreObserver = new IntersectionObserver((observed) => {
    if (observed.some((item) => item.isIntersecting)) {
      void memoryStore.loadMoreMemory()
    }
  }, { rootMargin: '240px 0px' })
  loadMoreObserver.observe(el)
}, { flush: 'post' })

onBeforeUnmount(() => {
  loadMoreObserver?.disconnect()
  loadMoreObserver = null
  if (actionNoticeTimer) clearTimeout(actionNoticeTimer)
  cancelSigmaPrefetch?.()
  cancelSigmaPrefetch = null
})

const filteredGraphNodes = computed(() => {
  const q = searchQuery.value.trim().toLowerCase()
  const kind = filterKind.value
  const proj = filterProject.value
  const tag = filterTag.value.trim().toLowerCase().replace(/^#/, '')
  return graphNodes.value.filter((n) => {
    if (hideReceipts.value && isTaskReceipt(n.tags, n.id)) return false
    if (kind && n.kind !== kind) return false
    if (proj) {
      const nodeProj = proj === '_unassigned' ? '' : proj
      if ((n.project || '') !== nodeProj) return false
    }
    if (tag && !(n.tags || []).some((t) => t.toLowerCase() === tag)) return false
    if (q && !`${n.title} ${n.id} ${(n.tags || []).join(' ')}`.toLowerCase().includes(q)) return false
    return true
  })
})

const kindCounts = computed<Record<string, number>>(() => {
  const counts: Record<string, number> = {}
  const source = viewMode.value === 'graph' ? graphNodes.value : entries.value
  for (const n of source) {
    const k = n.kind || 'context'
    counts[k] = (counts[k] || 0) + 1
  }
  return counts
})

const filteredGraphEdges = computed(() => {
  const ids = new Set(filteredGraphNodes.value.map((n) => n.id))
  return graphEdges.value.filter((e) => ids.has(e.source) && ids.has(e.target))
})

// Graph node payloads lack origin/confidence (backend projection); join them
// from the already-fetched entries so the tooltip shares card provenance.
const graphProvenance = computed(() => {
  const map = new Map<string, Pick<MemoryEntry, 'origin' | 'status' | 'confidence'>>()
  for (const e of entries.value) {
    map.set(e.memory_id, { origin: e.origin, status: e.status, confidence: e.confidence })
  }
  return map
})

let cancelSigmaPrefetch: (() => void) | null = null

onMounted(() => {
  memoryStore.fetchProjects()
  memoryStore.fetchMemory()
  memoryStore.fetchCuratorStatus()
  if (viewMode.value === 'graph') {
    // viewMode persists in the store, so a re-entered view can mount directly
    // into graph mode with stale data/error — refetch to invalidate.
    memoryStore.fetchGraph()
  }
  cancelSigmaPrefetch = scheduleSigmaIdlePrefetch()
})


// Scope change swaps the server dataset for both modes. In cards mode
// project/kind/tag are server-side query params (store sends them), while in
// graph mode the same filters are applied client-side and must not re-fetch
// (a refetch would unmount the component and reset camera/cluster state).
// Returning to cards mode reconciles through the store's cardsStale check,
// which also covers search text typed live (without Enter) in graph mode.
watch(activeScope, () => {
  memoryStore.fetchProjects()
  if (viewMode.value === 'graph') {
    memoryStore.fetchGraph()
  } else {
    memoryStore.fetchMemory()
  }
})

watch([filterProject, filterKind, filterTag, hideReceipts], () => {
  if (viewMode.value !== 'graph') {
    memoryStore.fetchMemory()
  }
})

function switchToGraph() {
  viewMode.value = 'graph'
  memoryStore.fetchGraph()
}

// Enter in the filter search box: cards mode filters server-side, graph mode
// client-side (refetch would reset the graph camera for no data change).
function onSearchEnter() {
  if (viewMode.value === 'graph') return
  memoryStore.fetchMemory()
}

function switchToCards() {
  viewMode.value = 'cards'
  // Filters or search text may have changed while the graph was showing.
  if (memoryStore.cardsStale) {
    memoryStore.fetchMemory()
  }
}

function retryGraph() {
  memoryStore.fetchGraph()
}

function refreshCurrentView() {
  memoryStore.fetchProjects()
  if (viewMode.value === 'graph') {
    memoryStore.fetchGraph()
  } else {
    memoryStore.fetchMemory()
  }
}

async function handleSelectCard(entry: MemoryEntry) {
  showNodeDeleteConfirm.value = false
  selectedNode.value = {
    id: entry.memory_id,
    title: entry.title,
    kind: entry.kind || 'context',
    tags: entry.tags || [],
    status: entry.status || 'active',
    compiled_truth: Boolean(entry.compiled_truth),
    timestamp: entry.timestamp || '',
    scope: entry.scope || 'local',
    in_degree: 0,
    out_degree: 0
  }
  nodeContent.value = entry.content || ''
  nodeBacklinks.value = []
  showNodeModal.value = true

  const [freshEntry, backlinks] = await Promise.all([
    memoryStore.loadEntry(entry.memory_id, entry.scope),
    memoryStore.fetchBacklinks(entry.memory_id, entry.scope)
  ])
  if (freshEntry?.content) {
    nodeContent.value = freshEntry.content
  }
  nodeBacklinks.value = backlinks
}

async function handleSelectGraphNode(node: GraphNode) {
  selectedNode.value = node
  showNodeDeleteConfirm.value = false
  nodeContent.value = ''
  nodeBacklinks.value = []
  showNodeModal.value = true

  // Fetch full content and backlinks concurrently
  const [entry, backlinks] = await Promise.all([
    memoryStore.loadEntry(node.id, node.scope),
    memoryStore.fetchBacklinks(node.id, node.scope)
  ])

  nodeContent.value = entry?.content || (locale.value === 'pl' ? 'Brak dodatkowej treści.' : 'No additional content.')
  nodeBacklinks.value = backlinks
}

async function loadOtherNode(nodeId: string) {
  const targetNode = graphNodes.value.find((n) => n.id === nodeId)
  if (targetNode) {
    handleSelectGraphNode(targetNode)
  } else {
    // If not in local list, load entry directly
    const entry = await memoryStore.loadEntry(nodeId, activeScope.value)
    if (entry) {
      selectedNode.value = {
        id: entry.memory_id,
        title: entry.title,
        kind: entry.kind || 'context',
        tags: entry.tags || [],
        status: entry.status || 'active',
        compiled_truth: Boolean(entry.compiled_truth),
        timestamp: entry.timestamp || '',
        scope: entry.scope || 'local',
        in_degree: 0,
        out_degree: 0
      }
      nodeContent.value = entry.content || ''
      nodeBacklinks.value = await memoryStore.fetchBacklinks(nodeId, activeScope.value)
    }
  }
}

function openCreateModal() {
  const defaultProject = filterProject.value && filterProject.value !== '_unassigned' ? filterProject.value : 'botex'
  newEntry.value = {
    title: '',
    content: '',
    kind: 'context',
    tags: [],
    scope: 'local',
    project: defaultProject,
    workspace_dir: '.',
    memory_id: undefined
  }
  rawTags.value = ''
  captureEntryFormSnapshot()
  showCreateModal.value = true
}

function handleEditSelectedNode() {
  if (!selectedNode.value) return
  const existingProj = memoryStore.activeEntry?.memory_id === selectedNode.value.id
    ? (memoryStore.activeEntry?.project || '')
    : ''
  newEntry.value = {
    memory_id: selectedNode.value.id,
    title: selectedNode.value.title,
    kind: selectedNode.value.kind || 'context',
    scope: selectedNode.value.scope === 'global' ? 'global' : 'local',
    project: existingProj,
    content: nodeContent.value,
    tags: [...(selectedNode.value.tags || [])],
    workspace_dir: '.'
  }
  rawTags.value = (selectedNode.value.tags || []).join(', ')
  showNodeDeleteConfirm.value = false
  showNodeModal.value = false
  captureEntryFormSnapshot()
  showCreateModal.value = true
}

async function handleSaveMemory() {
  if (!newEntry.value.title.trim() || !newEntry.value.content.trim()) return

  newEntry.value.tags = rawTags.value
    .split(',')
    .map((tag) => tag.trim())
    .filter(Boolean)

  const ok = await memoryStore.saveEntry(newEntry.value)
  if (ok) {
    showCreateModal.value = false
    newEntry.value.title = ''
    newEntry.value.content = ''
    newEntry.value.memory_id = undefined
    if (viewMode.value === 'graph') {
      memoryStore.fetchGraph()
    }
  }
}

async function handleDeleteCard(entry: MemoryEntry) {
  const ok = await memoryStore.deleteEntry(entry.memory_id, entry.scope || 'local')
  if (ok) {
    showActionNotice(t('memory.notice.deleted'))
    if (viewMode.value === 'graph') {
      memoryStore.fetchGraph()
    }
  }
}


async function handleDeleteSelectedNode() {
  if (!selectedNode.value || deletingNode.value) return
  deletingNode.value = true
  try {
    const ok = await memoryStore.deleteEntry(selectedNode.value.id, selectedNode.value.scope || 'local')
    if (ok) {
      showNodeDeleteConfirm.value = false
      showNodeModal.value = false
      selectedNode.value = null
      showActionNotice(t('memory.notice.deleted'))
      if (viewMode.value === 'graph') {
        memoryStore.fetchGraph()
      } else {
        memoryStore.fetchMemory()
      }
    }
  } finally {
    deletingNode.value = false
  }
}
</script>
