<template>
  <div
    ref="rootRef"
    class="relative w-full rounded-xl border border-botex-800 bg-botex-950 overflow-hidden flex flex-col select-none"
    :class="isFullscreen ? 'fixed inset-0 z-[9999] rounded-none h-[100dvh] w-screen border-none' : 'h-[clamp(360px,72dvh,720px)] min-h-[360px]'"
  >
    <!-- Top Bar: Health Stats & Navigation Controls -->
    <div v-if="showGraphChrome" class="absolute top-2.5 left-2.5 right-2.5 z-10 flex flex-wrap items-start justify-between gap-2 pointer-events-none max-w-full">
      <!-- Left column: Health Badge + Compact Search + Filters Popover -->
      <div class="flex flex-wrap items-center gap-1.5 min-w-0 w-full max-w-full sm:w-auto sm:max-w-[calc(100%-116px)]">
      <div ref="healthWrapRef" class="relative pointer-events-auto min-w-0 order-1 sm:order-none">
        <button
          type="button"
          class="flex items-center space-x-1.5 bg-botex-900/95 border border-botex-700 rounded-lg px-2.5 sm:px-3 py-1.5 min-h-[44px] lg:min-h-[34px] text-xs min-w-0 truncate hover:border-botex-500 hover:bg-botex-800/90 transition cursor-pointer"
          :aria-expanded="showHealthPopover"
          :title="t('memory.graph.diagnostics')"
          @click="showHealthPopover = !showHealthPopover"
        >
          <span class="flex items-center space-x-1.5 font-medium text-slate-100 shrink-0">
            <span
              class="w-2.5 h-2.5 rounded-full inline-block shadow-sm"
              :class="health?.is_healthy ? 'bg-emerald-400 shadow-emerald-500/50 animate-pulse' : 'bg-amber-400 shadow-amber-500/50'"
              aria-hidden="true"
            ></span>
            <span class="hidden sm:inline font-semibold">{{ health?.is_healthy ? t('memory.graph.status.healthy') : t('memory.graph.status.issues') }}</span>
          </span>
          <span class="text-botex-600">|</span>
          <span class="text-slate-200 font-mono font-medium">{{ nodes.length }} <span class="hidden sm:inline text-slate-400">{{ t('memory.graph.units.nodes') }}</span></span>
          <span class="text-botex-600">|</span>
          <span class="text-slate-200 font-mono font-medium">{{ edges.length }} <span class="hidden sm:inline text-slate-400">{{ t('memory.graph.units.edges') }}</span></span>
          <template v-if="orphanCount > 0">
            <span class="text-botex-600">|</span>
            <span class="text-amber-300 font-mono font-semibold">{{ orphanCount }} <span class="hidden sm:inline">{{ t('memory.graph.units.orphans') }}</span></span>
          </template>
        </button>
        <!-- Diagnostics Popover: legend + orphans + broken links -->
        <div
          v-if="showHealthPopover"
          class="absolute top-full left-0 mt-2 z-30 w-[min(300px,calc(100vw-24px))] max-h-[300px] overflow-y-auto rounded-xl border border-botex-700 bg-botex-900/95 shadow-lg p-3 space-y-3 text-xs select-text cursor-auto"
        >
          <div class="flex items-center justify-between border-b border-botex-800 pb-1.5">
            <span class="font-semibold text-slate-100">{{ t('memory.graph.diagnostics') }}</span>
            <button type="button" class="text-slate-400 hover:text-white min-w-[44px] min-h-[44px] px-1 transition" :aria-label="t('memory.graph.closeDiagnostics')" @click="showHealthPopover = false">✕</button>
          </div>
          <div class="space-y-1.5">
            <div class="text-xs font-semibold uppercase tracking-wider text-slate-400">{{ t('memory.graph.legend') }}</div>
            <div class="grid grid-cols-2 gap-1.5">
              <div v-for="item in legendItems" :key="item.kind" class="flex items-center space-x-1.5">
                <span class="w-2.5 h-2.5 rounded-full inline-block shrink-0" :style="{ backgroundColor: item.color }"></span>
                <span class="text-slate-300 font-mono text-xs">{{ item.label }}</span>
              </div>
              <div class="flex items-center space-x-1.5 col-span-2">
                <span class="w-2.5 h-2.5 rounded-full inline-block shrink-0 border border-cyan-300"></span>
                <span class="text-cyan-300 font-mono text-xs"><span aria-hidden="true">⭐</span> {{ t('memory.graph.compiledTruthLegend') }}</span>
              </div>
            </div>
          </div>
          <div class="space-y-1">
            <div class="text-xs font-semibold uppercase tracking-wider text-amber-300">
              {{ t('memory.graph.orphans') }} ({{ orphanList.length }})
            </div>
            <div v-if="orphanList.length === 0" class="text-slate-500 italic">{{ t('memory.graph.noOrphans') }}</div>
            <div v-else class="space-y-0.5">
              <button
                v-for="o in orphanList"
                :key="o.id"
                type="button"
                class="w-full text-left px-2 py-1 rounded hover:bg-botex-800 text-slate-200 font-mono text-xs truncate transition"
                :title="o.title || o.id"
                @click="focusNodeById(o.id)"
              >
                {{ o.id }}<span v-if="o.title" class="text-slate-500 font-sans"> · {{ o.title }}</span>
              </button>
            </div>
          </div>
          <div v-if="brokenLinks.length > 0" class="space-y-1">
            <div class="text-xs font-semibold uppercase tracking-wider text-rose-400">
              {{ t('memory.graph.brokenLinks') }} ({{ brokenLinks.length }})
            </div>
            <div class="space-y-0.5">
              <button
                v-for="(b, i) in brokenLinks"
                :key="i"
                type="button"
                class="w-full text-left px-2 py-1 rounded hover:bg-botex-800 font-mono text-xs truncate transition"
                :title="t('memory.graph.focusSource')"
                @click="focusNodeById(b.source)"
              >
                <span class="text-slate-200">{{ b.source }}</span>
                <span class="text-slate-500"> → </span>
                <span class="text-rose-400">{{ b.target }}</span>
              </button>
            </div>
          </div>
        </div>
      </div>
      <!-- Quick Node Search: title/id match → dim non-matches, Enter or pick centers it -->
      <div class="relative pointer-events-auto order-4 sm:order-none w-full sm:w-[200px] sm:max-w-[52vw]">
        <svg class="absolute left-2 top-1/2 -translate-y-1/2 w-3.5 h-3.5 text-slate-400 pointer-events-none" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
          <circle cx="11" cy="11" r="7" />
          <line x1="16.5" y1="16.5" x2="21" y2="21" />
        </svg>
        <input
          v-model="searchQuery"
          type="text"
          :placeholder="t('memory.graph.searchPlaceholder')"
          :aria-label="t('memory.graph.searchAria')"
          class="w-full bg-botex-900/95 border border-botex-700 rounded-lg pl-7 pr-10 lg:pr-7 py-1.5 min-h-[44px] lg:min-h-[34px] text-base sm:text-xs text-slate-100 placeholder-botex-500 focus:outline-none focus:border-cyan-500/60 transition"
          @focus="showHealthPopover = false"
          @keydown.enter.prevent="onSearchEnter"
          @keydown.esc.prevent="clearSearch"
        />
        <button
          v-if="searchQuery"
          type="button"
          class="absolute right-1 top-1/2 -translate-y-1/2 w-11 h-11 lg:w-7 lg:h-7 flex items-center justify-center text-slate-400 hover:text-white transition"
          :title="t('memory.graph.clear')"
          :aria-label="t('memory.graph.clearSearch')"
          @click="clearSearch"
        >✕</button>
        <div
          v-if="searchQuery.trim()"
          class="absolute top-full left-0 right-0 mt-1 z-30 rounded-lg border border-botex-700 bg-botex-900/95 shadow-lg max-h-56 overflow-y-auto"
        >
          <div v-if="searchMatches.length === 0" class="px-2.5 py-2 text-xs text-slate-500 italic">
            {{ t('memory.graph.noMatches') }}
          </div>
          <button
            v-for="m in searchMatches.slice(0, 7)"
            :key="m.id"
            type="button"
            class="w-full text-left px-2.5 py-1.5 min-h-[44px] lg:min-h-[34px] hover:bg-botex-800 flex items-center gap-1.5 text-xs min-w-0 transition"
            @click="onSearchPick(m.id)"
          >
            <span class="w-2 h-2 rounded-full shrink-0" :style="{ backgroundColor: clusterColorForNode(m) }"></span>
            <span class="truncate text-slate-200">{{ m.title || m.id }}</span>
            <span class="ml-auto shrink-0 max-w-[45%] truncate font-mono text-[11px] text-slate-500">{{ m.id }}</span>
          </button>
        </div>
      </div>
      <!-- Quick Constellation Noise Toggles Popover (keeps canvas clear on mobile/PWA) -->
      <div class="relative pointer-events-auto order-2 sm:order-none">
        <button
          type="button"
          class="px-2.5 py-1.5 min-h-[44px] lg:min-h-[34px] rounded-lg text-xs font-medium border transition flex items-center gap-1.5"
          :class="activeNoiseFiltersCount > 0 ? 'bg-cyan-500/20 text-cyan-200 border-cyan-500/40' : 'bg-botex-900/95 text-slate-300 border-botex-700 hover:text-white'"
          :aria-expanded="showFilterPopover"
          @click="showFilterPopover = !showFilterPopover; showHealthPopover = false"
        >
          <span class="w-1.5 h-1.5 rounded-full" :class="activeNoiseFiltersCount > 0 ? 'bg-cyan-400' : 'bg-slate-500'" aria-hidden="true"></span>
          <span>{{ t('memory.graph.filters') }}</span>
          <span v-if="activeNoiseFiltersCount > 0" class="font-mono text-xs opacity-85">({{ activeNoiseFiltersCount }})</span>
        </button>
        <div
          v-if="showFilterPopover"
          class="absolute top-full left-0 mt-1.5 z-30 min-w-[190px] p-1.5 rounded-xl border border-botex-700 bg-botex-900/95 shadow-lg space-y-1"
        >
          <button
            type="button"
            class="w-full px-2.5 py-1.5 min-h-[44px] lg:min-h-[32px] rounded-lg text-xs font-medium transition flex items-center justify-between gap-2"
            :class="hideReceipts ? 'bg-cyan-500/20 text-cyan-200' : 'text-slate-300 hover:text-white hover:bg-botex-800/70'"
            :aria-pressed="hideReceipts"
            @click="hideReceipts = !hideReceipts"
          >
            <span>{{ t('memory.graph.hideReceipts') }}</span>
            <span class="w-2 h-2 rounded-full" :class="hideReceipts ? 'bg-cyan-400' : 'bg-slate-600'" aria-hidden="true"></span>
          </button>
          <button
            type="button"
            class="w-full px-2.5 py-1.5 min-h-[44px] lg:min-h-[32px] rounded-lg text-xs font-medium transition flex items-center justify-between gap-2"
            :class="hideOrphans ? 'bg-amber-500/20 text-amber-200' : 'text-slate-300 hover:text-white hover:bg-botex-800/70'"
            :aria-pressed="hideOrphans"
            @click="hideOrphans = !hideOrphans"
          >
            <span>{{ t('memory.graph.hideOrphans') }}</span>
            <span class="w-2 h-2 rounded-full" :class="hideOrphans ? 'bg-amber-400' : 'bg-slate-600'" aria-hidden="true"></span>
          </button>
          <button
            type="button"
            class="w-full px-2.5 py-1.5 min-h-[44px] lg:min-h-[32px] rounded-lg text-xs font-medium transition flex items-center justify-between gap-2"
            :class="hideDeprecated ? 'bg-rose-500/20 text-rose-200' : 'text-slate-300 hover:text-white hover:bg-botex-800/70'"
            :aria-pressed="hideDeprecated"
            @click="hideDeprecated = !hideDeprecated"
          >
            <span>{{ t('memory.graph.hideDeprecated') }}</span>
            <span class="w-2 h-2 rounded-full" :class="hideDeprecated ? 'bg-rose-400' : 'bg-slate-600'" aria-hidden="true"></span>
          </button>
          <button
            type="button"
            class="w-full px-2.5 py-1.5 min-h-[44px] lg:min-h-[32px] rounded-lg text-xs font-medium transition flex items-center justify-between gap-2"
            :class="hidePeriphery ? 'bg-violet-500/20 text-violet-200' : 'text-slate-300 hover:text-white hover:bg-botex-800/70'"
            :aria-pressed="hidePeriphery"
            @click="hidePeriphery = !hidePeriphery"
          >
            <span>{{ t('memory.graph.hidePeriphery') }}</span>
            <span class="w-2 h-2 rounded-full" :class="hidePeriphery ? 'bg-violet-400' : 'bg-slate-600'" aria-hidden="true"></span>
          </button>
          <div class="px-2.5 pt-1 pb-0.5 border-t border-botex-800 text-xs font-mono text-slate-500">
            {{ t('memory.graph.hiddenCount').replace('{count}', String(hiddenByNoiseCount)) }}
          </div>
        </div>
      </div>
      <!-- Export focused node neighborhood as an Obsidian JSON Canvas download -->
      <button
        type="button"
        class="order-3 sm:order-none px-2.5 py-1.5 min-h-[44px] min-w-[44px] lg:min-h-[34px] lg:min-w-0 rounded-lg text-xs font-medium border transition flex items-center justify-center gap-1.5 disabled:opacity-40 disabled:cursor-not-allowed"
        :class="exportState === 'error' ? 'bg-rose-500/20 text-rose-200 border-rose-500/40' : 'bg-botex-900/95 text-slate-300 border-botex-700 hover:text-white'"
        :disabled="!canExportCanvas"
        :title="t('memory.graph.exportCanvasTitle')"
        :aria-label="exportState === 'error' ? t('memory.graph.exportCanvasError') : t('memory.graph.exportCanvas')"
        @click="onExportCanvas"
      >
        <span class="w-1.5 h-1.5 rounded-full" :class="exportState === 'error' ? 'bg-rose-400' : 'bg-violet-400'" aria-hidden="true"></span>
        <span class="hidden sm:inline">{{ exportState === 'error' ? t('memory.graph.exportCanvasError') : t('memory.graph.exportCanvas') }}</span>
      </button>
      </div>
      <!-- Controls: Zoom & Fit & Fullscreen Toggle -->
      <div class="flex items-center space-x-1.5 pointer-events-auto shrink-0 ml-auto">
        <button
          type="button"
          class="w-11 h-11 rounded-lg bg-botex-900/90 hover:bg-botex-800 border border-botex-700/80 text-sm text-slate-200 font-bold transition flex items-center justify-center hover:text-white"
          @click="zoomBy(1.2)"
          :title="t('memory.graph.zoomInTitle')"
          :aria-label="t('memory.graph.zoomIn')"
        >
          +
        </button>
        <button
          type="button"
          class="w-11 h-11 rounded-lg bg-botex-900/90 hover:bg-botex-800 border border-botex-700/80 text-sm text-slate-200 font-bold transition flex items-center justify-center hover:text-white"
          @click="zoomBy(0.8)"
          :title="t('memory.graph.zoomOutTitle')"
          :aria-label="t('memory.graph.zoomOut')"
        >
          -
        </button>
        <button
          type="button"
          class="min-h-[44px] min-w-[44px] lg:min-h-[34px] lg:min-w-0 px-2.5 rounded-lg bg-botex-900/90 hover:bg-botex-800 border border-botex-700/80 text-xs text-slate-200 font-medium transition flex items-center justify-center space-x-1.5 hover:text-white"
          @click="resetView"
          :title="t('memory.graph.fitAll')"
          :aria-label="t('memory.graph.fitAll')"
        >
          <svg class="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
            <circle cx="12" cy="12" r="10" />
            <line x1="12" y1="8" x2="12" y2="16" />
            <line x1="8" y1="12" x2="16" y2="12" />
          </svg>
          <span class="hidden sm:inline">{{ t('memory.graph.fitAllLabel') }}</span>
        </button>
        <button
          type="button"
          class="w-11 h-11 rounded-lg bg-botex-900/90 hover:bg-botex-800 border border-botex-700/80 text-slate-200 hover:text-white transition flex items-center justify-center"
          @click="toggleFullscreen"
          :title="isFullscreen ? t('memory.graph.exitFullscreenEsc') : t('memory.graph.fullscreen')"
          :aria-label="isFullscreen ? t('memory.graph.exitFullscreen') : t('memory.graph.fullscreen')"
          :aria-pressed="isFullscreen"
        >
          <svg v-if="!isFullscreen" class="w-4 h-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
            <path stroke-linecap="round" stroke-linejoin="round" d="M3.75 3.75v4.5m0-4.5h4.5m-4.5 0L9 9M3.75 20.25v-4.5m0 4.5h4.5m-4.5 0L9 15M20.25 3.75h-4.5m4.5 0v4.5m0-4.5L15 9m5.25 11.25h-4.5m4.5 0v-4.5m0 4.5L15 15" />
          </svg>
          <svg v-else class="w-4 h-4 text-cyan-400" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
            <path stroke-linecap="round" stroke-linejoin="round" d="M9 9V4.5M9 9H4.5M9 9L3.75 3.75M9 15v4.5M9 15H4.5M9 15l-5.25 5.25M15 9h4.5M15 9V4.5M15 15v4.5m0-4.5l5.25-5.25M15 15h4.5M15 15v4.5m0-4.5l5.25-5.25M15 15h4.5M15 15v4.5m0-4.5l5.25 5.25" />
          </svg>
        </button>
      </div>
    </div>
    <!-- WebGL Viewport (sigma.js) -->
    <div ref="containerRef" class="w-full h-full relative cursor-grab active:cursor-grabbing touch-none overflow-hidden">
      <!-- Static Obsidian-style cosmic nebula + subtle dot-grid backdrop (0 FPS cost) -->
      <div
        class="pointer-events-none absolute inset-0"
        aria-hidden="true"
        style="
          background-color: #050811;
          background-image:
            radial-gradient(ellipse 68% 54% at 52% 46%, rgba(56, 189, 248, 0.08) 0%, rgba(13, 19, 36, 0.45) 45%, transparent 75%),
            radial-gradient(ellipse 50% 42% at 24% 68%, rgba(129, 140, 248, 0.07) 0%, transparent 70%),
            radial-gradient(ellipse 46% 38% at 78% 26%, rgba(168, 85, 247, 0.06) 0%, transparent 70%),
            radial-gradient(rgba(148, 163, 184, 0.055) 1px, transparent 1px);
          background-size: 100% 100%, 100% 100%, 100% 100%, 36px 36px;
        "
      ></div>
      <SigmaViewport
        ref="viewportRef"
        :nodes="baseVisibleNodes"
        :edges="baseVisibleEdges"
        :dataset-key="datasetKey"
        :place-node="placeNode"
        :hidden-ids="hiddenIds"
        :muted-ids="mutedIds"
        :search-match-ids="searchMatchIds"
        :focused-id="focusedId"
        :aria-label="t('memory.graph.ariaLabel') + ': ' + baseVisibleNodes.length + ' ' + t('memory.graph.units.nodes') + ', ' + baseVisibleEdges.length + ' ' + t('memory.graph.units.edges')"
        @hover-node="onHoverNode"
        @focus-node="onFocusNode"
        @select-node="onSelectNode"
        @blur-stage="onBlurStage"
        @camera-updated="onCameraUpdated"
      />
      <!-- Hover / Focused Spotlight Tooltip (Viewport-Clamped for Mobile & Desktop) -->
      <div
        v-if="tooltipNode"
        class="absolute z-20 bg-botex-900/95 border border-cyan-500/40 rounded-xl p-3 shadow-lg text-xs space-y-1.5 w-[min(270px,calc(100vw-24px))] transition-opacity duration-150 ring-1 ring-cyan-500/20"
        :class="focusedNode ? 'pointer-events-auto' : 'pointer-events-none'"
        :style="tooltipStyle"
        @mousedown.stop
        @touchstart.stop
        @dblclick.stop
      >
        <div class="flex items-center justify-between gap-2 border-b border-botex-800 pb-1.5">
          <span class="font-bold text-slate-100 truncate text-sm">{{ tooltipNode.title }}</span>
          <span
            class="px-2 py-0.5 rounded text-xs uppercase font-mono font-bold tracking-wider shrink-0"
            :style="{ backgroundColor: `${getNodeColor(tooltipNode.kind)}25`, color: getNodeColor(tooltipNode.kind) }"
          >
            {{ tooltipNode.kind }}
          </span>
        </div>
        <div class="text-xs font-mono text-cyan-400/90 truncate">ID: {{ tooltipNode.id }}</div>
        <ProvenanceBadge
          :origin="tooltipProvenance?.origin"
          :status="tooltipProvenance?.status ?? tooltipNode.status"
          :confidence="tooltipProvenance?.confidence"
          size="sm"
        />
        <div class="flex items-center space-x-1.5 text-slate-300 text-xs min-w-0">
          <span class="w-2 h-2 rounded-full shrink-0" :style="{ backgroundColor: clusterColorForNode(tooltipNode) }" aria-hidden="true"></span>
          <span class="truncate">{{ t('memory.graph.cluster') }}: <b class="text-white">{{ clusterLabelForNode(tooltipNode) }}</b></span>
        </div>
        <div class="flex items-center space-x-3 text-slate-300 text-xs pt-1">
          <span>{{ t('memory.graph.degree') }}: <b class="text-white">{{ tooltipNode.in_degree + tooltipNode.out_degree }}</b></span>
          <span>{{ t('memory.graph.inbound') }}: <b class="text-white">{{ tooltipNode.in_degree }}</b></span>
          <span>{{ t('memory.graph.outbound') }}: <b class="text-white">{{ tooltipNode.out_degree }}</b></span>
        </div>
        <div v-if="tooltipNode.compiled_truth" class="flex items-center space-x-1 text-cyan-300 font-semibold text-xs">
          <span><span aria-hidden="true">⭐</span> {{ t('memory.graph.compiledTruth') }}</span>
        </div>
        <div class="text-xs text-slate-400 pt-0.5 italic">
          {{ isTooltipFocused ? t('memory.graph.tooltip.hintFocused') : t('memory.graph.tooltip.hintHover') }}
        </div>
        <div v-if="isTooltipFocused" class="flex items-center gap-1.5 mt-1">
          <button
            type="button"
            class="flex-1 px-2 py-1.5 rounded-lg border text-xs font-semibold transition"
            :class="egoOnly ? 'bg-violet-500/25 border-violet-400/60 text-violet-200' : 'bg-botex-800/80 border-botex-700 text-slate-300 hover:text-white'"
            :aria-pressed="egoOnly"
            @click.stop="toggleEgoOnly"
          >
            {{ t('memory.graph.egoOnly') }}
          </button>
          <button
            type="button"
            class="flex-1 px-2 py-1.5 rounded-lg bg-cyan-500/20 border border-cyan-500/50 text-cyan-200 font-semibold text-xs hover:bg-cyan-500/35 active:bg-cyan-500/40 transition"
            @click.stop="emitSelectNode(focusedNode)"
          >
            <span aria-hidden="true">📖</span> {{ t('memory.graph.openDetails') }}
          </button>
        </div>
      </div>
    </div>
    <!-- Bottom: Obsidian-Style Cluster Galaxy Navigator Ribbon -->
    <div v-if="showGraphChrome" class="absolute bottom-2.5 left-2.5 right-2.5 z-10 flex items-center justify-between pointer-events-none gap-2">
      <!-- Galaxy Selector Pills (single slim row on all viewports) -->
      <div class="relative flex items-center gap-1 p-1 bg-botex-900/95 border border-botex-700 rounded-xl pointer-events-auto max-w-full md:max-w-[calc(100%-80px)]">
        <div class="flex items-center gap-1 overflow-x-auto no-scrollbar">
        <button
          type="button"
          class="px-2 py-1 min-h-[44px] lg:min-h-[32px] rounded-lg text-xs sm:text-xs font-medium transition flex items-center space-x-1 shrink-0 whitespace-nowrap"
          :class="activeClusterId === null ? 'bg-cyan-500/20 text-cyan-300 border border-cyan-500/40 font-semibold shadow-sm' : 'text-slate-300 hover:text-white hover:bg-botex-800/80'"
          :aria-pressed="activeClusterId === null"
          @click="selectCluster(null); showMoreClusters = false"
        >
          <span aria-hidden="true">✨</span>
          <span>{{ t('memory.graph.all') }} ({{ nodes.length }})</span>
          <span v-if="hiddenReceiptCount > 0" class="text-xs opacity-75 font-mono">· {{ t('memory.graph.hiddenCount').replace('{count}', String(hiddenReceiptCount)) }}</span>
        </button>
        <button
          v-for="c in visibleClusters"
          :key="c.id"
          type="button"
          class="px-2 py-1 min-h-[44px] lg:min-h-[32px] rounded-lg text-xs sm:text-xs font-medium transition flex items-center space-x-1 shrink-0 whitespace-nowrap"
          :class="activeClusterId === c.id ? 'bg-botex-800 text-white border font-semibold shadow-sm' : 'text-slate-300 hover:text-white hover:bg-botex-800/60'"
          :style="activeClusterId === c.id ? { borderColor: `${c.color}80`, color: c.color } : {}"
          :aria-pressed="activeClusterId === c.id"
          @click="selectCluster(c.id); showMoreClusters = false"
        >
          <span class="w-2 h-2 rounded-full inline-block" :style="{ backgroundColor: c.color }" aria-hidden="true"></span>
          <span>{{ clusterLabel(c) }}</span>
          <span class="text-xs opacity-75 font-mono">({{ c.count }})</span>
        </button>
        </div>
        <div v-if="overflowClusters.length > 0" class="relative shrink-0">
          <button
            type="button"
            class="px-2 py-1 min-h-[44px] lg:min-h-[32px] rounded-lg text-xs sm:text-xs font-medium transition flex items-center space-x-1 text-slate-300 hover:text-white hover:bg-botex-800/80 border border-botex-700/60 whitespace-nowrap"
            :aria-expanded="showMoreClusters"
            @click="showMoreClusters = !showMoreClusters"
          >
            <span>{{ t('memory.graph.moreClusters').replace('{count}', String(overflowClusters.length)) }}</span>
          </button>
          <div
            v-if="showMoreClusters"
            class="absolute bottom-full right-0 mb-2 z-30 min-w-[180px] p-1.5 rounded-xl border border-botex-700 bg-botex-900/95 shadow-lg space-y-1"
          >
            <button
              v-for="c in overflowClusters"
              :key="c.id"
              type="button"
              class="w-full px-2.5 py-1.5 min-h-[44px] lg:min-h-[32px] rounded-lg text-xs font-medium transition flex items-center justify-between gap-2"
              :class="activeClusterId === c.id ? 'bg-botex-800 text-white font-semibold' : 'text-slate-300 hover:text-white hover:bg-botex-800/60'"
              :style="activeClusterId === c.id ? { color: c.color } : {}"
              @click="selectCluster(c.id); showMoreClusters = false"
            >
              <span class="flex items-center gap-1.5">
                <span class="w-2 h-2 rounded-full inline-block" :style="{ backgroundColor: c.color }" aria-hidden="true"></span>
                <span>{{ clusterLabel(c) }}</span>
              </span>
              <span class="text-xs opacity-75 font-mono">({{ c.count }})</span>
            </button>
          </div>
        </div>
      </div>
      <!-- Quick Reset Indicator -->
      <div class="pointer-events-auto shrink-0 bg-botex-900/95 border border-botex-700 rounded-xl px-2.5 py-1 text-xs text-slate-300 font-mono hidden md:flex items-center space-x-1">
        <span class="text-cyan-400 font-bold">LOD</span>
        <span class="text-slate-500">|</span>
        <span>{{ zoomPercent }}%</span>
      </div>
    </div>
  </div>
</template>
<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted, watch, defineAsyncComponent } from 'vue'
import { useI18n } from '../../i18n'
import type { GraphNode, GraphEdge, GraphHealth, MemoryEntry } from '../../api/types'
import { useMemoryStore } from '../../stores/memory'
import { computePartition } from './graph/clusters'
import type { ClusterDefinition, PartitionResult } from './graph/clusters'
import ProvenanceBadge from './ProvenanceBadge.vue'
const { t } = useI18n()
const SigmaViewport = defineAsyncComponent(() => import('./graph/SigmaViewport.vue'))
const props = defineProps<{
  nodes: GraphNode[]
  edges: GraphEdge[]
  health: GraphHealth | null
  /** memory_id → provenance from the cards dataset. Graph nodes carry only
   * `status`; origin/confidence join client-side, absent on a miss. */
  provenance?: ReadonlyMap<string, Pick<MemoryEntry, 'origin' | 'status' | 'confidence'>>
  /** Identity of the server dataset (e.g. vault scope). A change here means a
   * genuinely new graph: re-seed positions and reset camera/selection, even
   * when node ids happen to overlap (scopes are supersets of each other). */
  datasetKey?: string
  /** Error/empty surfaces suppress graph chrome because it would describe data
   * that is absent or stale. */
  chromeSuppressed?: boolean
}>()
const emit = defineEmits<{
  (e: 'select-node', node: GraphNode): void
}>()
const LOUVAIN_ENABLED =
  typeof localStorage === 'undefined' || localStorage.getItem('botex_graph_louvain') !== '0'
const EMPTY_PARTITION: PartitionResult = {
  assignments: new Map<string, string>(),
  definitions: new Map<string, ClusterDefinition>(),
  clusters: [],
}
const partition = ref<PartitionResult>(EMPTY_PARTITION)
const partitionAssignmentsCache = new Map<string, string>()
let partitionDefinitionsCache = new Map<string, ClusterDefinition>()
function getNodeClusterId(node: GraphNode): string {
  return partition.value.assignments.get(node.id) || 'kw:general'
}
function getClusterDefinition(clusterId: string): ClusterDefinition | null {
  return partition.value.definitions.get(clusterId) || null
}
function clusterLabel(cluster: ClusterDefinition | null | undefined): string {
  if (!cluster) return t('memory.graph.clusterNames.general')
  return cluster.labelKey ? t(cluster.labelKey) : cluster.label
}
function clusterLabelForNode(node: GraphNode): string {
  return clusterLabel(getClusterDefinition(getNodeClusterId(node)))
}
function clusterColorForNode(node: GraphNode): string {
  return getClusterDefinition(getNodeClusterId(node))?.color || '#64748b'
}
function refreshPartition(datasetChanged: boolean) {
  if (datasetChanged) {
    partitionAssignmentsCache.clear()
    partitionDefinitionsCache = new Map<string, ClusterDefinition>()
  }
  const previous =
    partitionAssignmentsCache.size > 0 || partitionDefinitionsCache.size > 0
      ? { assignments: partitionAssignmentsCache, definitions: partitionDefinitionsCache }
      : null
  const next = computePartition(props.nodes, props.edges, {
    useLouvain: LOUVAIN_ENABLED,
    previous,
  })
  partition.value = next
  for (const [nodeId, clusterId] of next.assignments) {
    partitionAssignmentsCache.set(nodeId, clusterId)
  }
  partitionDefinitionsCache = new Map(next.definitions)
}
// Dynamic clusters have no fixed taxonomy; seed them on a deterministic wide
// grid so FA2 starts from separated galaxies instead of one central mass.
const CLUSTER_CENTER_SLOTS: Array<[number, number]> = [
  [-460, -300],
  [0, -380],
  [460, -300],
  [-580, 0],
  [580, 0],
  [-460, 300],
  [0, 380],
  [460, 300],
  [-240, -160],
  [240, -160],
  [-240, 180],
  [240, 180],
]
const COLOR_MAP: Record<string, string> = {
  decision: '#a855f7',
  lesson: '#f59e0b',
  handoff: '#10b981',
  context: '#38bdf8',
  deprecated: '#ef4444',
  default: '#64748b',
}
function getNodeColor(kind: string): string {
  const norm = (kind || '').toLowerCase().trim()
  return COLOR_MAP[norm] || COLOR_MAP.default
}
// Deterministic per-id jitter so every node has numeric x/y at add time,
// spread around its cluster centre exactly like the old seeding step did.
function hashId(id: string): number {
  let h = 0
  for (let i = 0; i < id.length; i++) h = (h * 31 + id.charCodeAt(i)) | 0
  return h >>> 0
}
function placeNode(n: GraphNode): { x: number; y: number; color: string; clusterId: string } {
  const h = hashId(n.id)
  const angle = ((h % 6283) / 1000) % (Math.PI * 2)
  const degree = n.in_degree + n.out_degree
  const clusterId = getNodeClusterId(n)
  if (degree === 0) {
    const haloDist = 680 + (h % 160)
    return {
      x: Math.cos(angle) * haloDist,
      y: Math.sin(angle) * haloDist,
      color: clusterColorForNode(n),
      clusterId,
    }
  }
  const center = CLUSTER_CENTER_SLOTS[hashId(`center:${clusterId}`) % CLUSTER_CENTER_SLOTS.length]
  const dist = 60 + ((h >>> 8) % 240)
  return {
    x: center[0] + Math.cos(angle) * dist,
    y: center[1] + Math.sin(angle) * dist,
    color: clusterColorForNode(n),
    clusterId,
  }
}
// Active Galaxy Filter State
const activeClusterId = ref<string | null>(null)
const hideReceipts = ref(true)
const hideOrphans = ref(false)
const hideDeprecated = ref(false)
const hidePeriphery = ref(false)
const egoOnly = ref(false)
const showFilterPopover = ref(false)
const activeNoiseFiltersCount = computed(
  () => Number(hideReceipts.value) + Number(hideOrphans.value) + Number(hideDeprecated.value) + Number(hidePeriphery.value),
)
const showGraphChrome = computed(() => !props.chromeSuppressed && props.nodes.length > 0)
const showMoreClusters = ref(false)
const showHealthPopover = ref(false)
const NO_DATASET = Symbol('no-dataset')
let lastDatasetKey: string | undefined | typeof NO_DATASET = NO_DATASET
// Quick Node Search — title/id match set drives sigma dimming + priority labels
const searchQuery = ref('')
const searchMatches = computed<GraphNode[]>(() => {
  const q = searchQuery.value.trim().toLowerCase()
  if (!q) return []
  return props.nodes.filter((n) => n.title.toLowerCase().includes(q) || n.id.toLowerCase().includes(q))
})
const searchMatchIds = computed(() => new Set(searchMatches.value.map((n) => n.id)))
function clearSearch() {
  searchQuery.value = ''
}
function onSearchEnter() {
  const first = searchMatches.value[0]
  if (first) focusNodeById(first.id)
}
function onSearchPick(id: string) {
  focusNodeById(id)
}
function isReceiptNode(n: GraphNode): boolean {
  if (n.id.startsWith('mem_task_')) return true
  return (n.tags || []).some((tag) => {
    const norm = tag.toLowerCase()
    return norm === 'task-receipt' || norm === 'auto-handoff' || norm === 'task_report' || norm === 'task-report'
  })
}
function isDeprecatedNode(n: GraphNode): boolean {
  const norm = (n.status || '').toLowerCase()
  return norm === 'deprecated' || norm === 'superseded'
}
function orphanIdFromEntry(entry: unknown): string {
  if (typeof entry === 'string') return entry
  if (entry && typeof entry === 'object' && 'id' in entry) return String((entry as { id?: unknown }).id ?? '')
  return ''
}
const orphanIds = computed<ReadonlySet<string>>(() => {
  const ids = new Set<string>()
  const serverOrphans = props.health?.orphans
  if (Array.isArray(serverOrphans)) {
    for (const entry of serverOrphans) {
      const id = orphanIdFromEntry(entry)
      if (id) ids.add(id)
    }
    return ids
  }
  for (const n of props.nodes) {
    if (n.in_degree + n.out_degree === 0) ids.add(n.id)
  }
  return ids
})
function isOrphanNode(n: GraphNode): boolean {
  return orphanIds.value.has(n.id)
}
const orphanCount = computed(() => props.nodes.filter((n) => orphanIds.value.has(n.id)).length)
const baseVisibleNodes = computed<GraphNode[]>(() => {
  const matches = searchMatchIds.value
  return props.nodes.filter(
    (n) =>
      (matches.size > 0 && matches.has(n.id)) ||
      ((!hideReceipts.value || !isReceiptNode(n)) &&
        (!hideOrphans.value || !isOrphanNode(n)) &&
        (!hideDeprecated.value || !isDeprecatedNode(n)) &&
        (!hidePeriphery.value || n.in_degree + n.out_degree >= 2)),
  )
})
const hiddenReceiptCount = computed(() =>
  hideReceipts.value ? props.nodes.filter((n) => isReceiptNode(n)).length : 0,
)
const hiddenByNoiseCount = computed(() => props.nodes.length - baseVisibleNodes.value.length)
const mutedIds = computed<ReadonlySet<string>>(() => {
  const muted = new Set<string>()
  for (const n of baseVisibleNodes.value) {
    if ((!hideOrphans.value && isOrphanNode(n)) || (!hideDeprecated.value && isDeprecatedNode(n))) muted.add(n.id)
  }
  return muted
})
const baseVisibleNodeIds = computed<Set<string>>(() => new Set(baseVisibleNodes.value.map((n) => n.id)))
const baseVisibleEdges = computed<GraphEdge[]>(() => {
  const ids = baseVisibleNodeIds.value
  return props.edges.filter((e) => ids.has(e.source) && ids.has(e.target))
})
const clusterList = computed(() => {
  const counts = new Map<string, number>()
  for (const n of baseVisibleNodes.value) {
    const cid = getNodeClusterId(n)
    counts.set(cid, (counts.get(cid) || 0) + 1)
  }
  return partition.value.clusters
    .map((c) => ({ ...c, count: counts.get(c.id) || 0 }))
    .filter((c) => c.count > 0)
    .sort((a, b) => b.count - a.count || a.label.localeCompare(b.label))
})
const visibleClusters = computed(() => clusterList.value.slice(0, 5))
const overflowClusters = computed(() => clusterList.value.slice(5))
// Nodes outside the selected cluster are rendered hidden by the viewport.
const EMPTY_SET: ReadonlySet<string> = new Set()
const hiddenIds = computed<ReadonlySet<string>>(() => {
  const hidden = new Set<string>()
  const clusterId = activeClusterId.value
  if (clusterId) {
    for (const n of baseVisibleNodes.value) {
      if (getNodeClusterId(n) !== clusterId) hidden.add(n.id)
    }
  }
  if (egoOnly.value && focusedId.value) {
    const keep = new Set<string>([focusedId.value])
    for (const e of baseVisibleEdges.value) {
      if (e.source === focusedId.value) keep.add(e.target)
      else if (e.target === focusedId.value) keep.add(e.source)
    }
    for (const n of baseVisibleNodes.value) {
      if (!keep.has(n.id)) hidden.add(n.id)
    }
  }
  return hidden.size > 0 ? hidden : EMPTY_SET
})
// DOM References
const rootRef = ref<HTMLDivElement | null>(null)
const containerRef = ref<HTMLDivElement | null>(null)
const isFullscreen = ref(false)
const zoomPercent = ref(100)
interface ViewportApi {
  zoomBy(factor: number): void
  fitAll(): void
  focusNode(id: string): void
  focusNodes(ids: string[]): void
  hasNode(id: string): boolean
  nodeViewportPos(id: string): { x: number; y: number } | null
}
const viewportRef = ref<ViewportApi | null>(null)
type FullscreenCapableDocument = Document & {
  webkitFullscreenElement?: Element | null
  webkitExitFullscreen?: () => void
}
type FullscreenCapableElement = HTMLElement & {
  webkitRequestFullscreen?: () => void | Promise<void>
}
// True when native Fullscreen API is unavailable or denied — UI falls back to CSS-only mode
let cssFullscreenFallback = false
function nativeFullscreenElement(): Element | null {
  const doc = document as FullscreenCapableDocument
  return document.fullscreenElement || doc.webkitFullscreenElement || null
}
function scheduleFullscreenReflow() {
  setTimeout(() => resetView(), 50)
  setTimeout(() => resetView(), 250)
}
function enterCssFullscreenFallback() {
  cssFullscreenFallback = true
  isFullscreen.value = true
  document.body.classList.add('overflow-hidden')
  scheduleFullscreenReflow()
}
function toggleFullscreen() {
  const el = rootRef.value as FullscreenCapableElement | null
  if (!el) return
  const doc = document as FullscreenCapableDocument
  if (isFullscreen.value) {
    if (nativeFullscreenElement() === el) {
      if (document.exitFullscreen) {
        document.exitFullscreen().catch(() => {})
      } else {
        doc.webkitExitFullscreen?.()
      }
      // isFullscreen re-syncs via onFullscreenChange
    } else {
      cssFullscreenFallback = false
      isFullscreen.value = false
      document.body.classList.remove('overflow-hidden')
      scheduleFullscreenReflow()
    }
    return
  }
  const requestNative = el.requestFullscreen?.bind(el) ?? el.webkitRequestFullscreen?.bind(el)
  if (!requestNative) {
    enterCssFullscreenFallback()
    return
  }
  try {
    const result = requestNative() as Promise<void> | undefined
    result?.catch?.(() => enterCssFullscreenFallback())
  } catch {
    enterCssFullscreenFallback()
  }
}
function exitFullscreen() {
  const el = rootRef.value
  const doc = document as FullscreenCapableDocument
  if (el && nativeFullscreenElement() === el) {
    if (document.exitFullscreen) {
      document.exitFullscreen().catch(() => {})
    } else {
      doc.webkitExitFullscreen?.()
    }
    return
  }
  if (isFullscreen.value) {
    cssFullscreenFallback = false
    isFullscreen.value = false
    document.body.classList.remove('overflow-hidden')
    scheduleFullscreenReflow()
  }
}
function onFullscreenChange() {
  const el = rootRef.value
  isFullscreen.value = Boolean(el && nativeFullscreenElement() === el) || cssFullscreenFallback
  document.body.classList.toggle('overflow-hidden', isFullscreen.value)
  scheduleFullscreenReflow()
}
function onKeydown(evt: KeyboardEvent) {
  if (evt.key === 'Escape' && isFullscreen.value) {
    exitFullscreen()
  }
}
// Interaction State — ids instead of sim objects; sigma owns positions
const hoveredId = ref<string | null>(null)
const focusedId = ref<string | null>(null)
const hoveredNode = computed<GraphNode | null>(() =>
  hoveredId.value ? props.nodes.find((n) => n.id === hoveredId.value) ?? null : null,
)
const focusedNode = computed<GraphNode | null>(() =>
  focusedId.value ? props.nodes.find((n) => n.id === focusedId.value) ?? null : null,
)
const tooltipNode = computed<GraphNode | null>(() => hoveredNode.value || focusedNode.value)
const tooltipProvenance = computed(() =>
  tooltipNode.value ? props.provenance?.get(tooltipNode.value.id) : undefined,
)
const isTooltipFocused = computed(() => Boolean(focusedNode.value && tooltipNode.value?.id === focusedNode.value.id))
const tooltipPos = ref({ x: 0, y: 0 })
const tooltipStyle = computed(() => {
  const w = containerRef.value?.clientWidth || window.innerWidth || 360
  const h = containerRef.value?.clientHeight || window.innerHeight || 600
  const cardW = Math.min(270, w - 24)
  const cardH = isTooltipFocused.value ? 195 : 155
  const pad = 12
  let left = tooltipPos.value.x + 14
  let top = tooltipPos.value.y + 14
  // If overflowing right edge, flip to left of node or clamp inside viewport
  if (left + cardW > w - pad) {
    left = Math.max(pad, tooltipPos.value.x - cardW - 14)
    if (left + cardW > w - pad) {
      left = Math.max(pad, w - cardW - pad)
    }
  }
  if (left < pad) left = pad
  // If overflowing bottom edge (including bottom galaxy bar), flip above node or clamp
  if (top + cardH > h - 56) {
    top = Math.max(52, tooltipPos.value.y - cardH - 14)
    if (top + cardH > h - 56) {
      top = Math.max(52, h - cardH - 56)
    }
  }
  if (top < 52) top = 52
  return {
    left: `${Math.round(left)}px`,
    top: `${Math.round(top)}px`,
  }
})
function onHoverNode(payload: { id: string; x: number; y: number } | null) {
  hoveredId.value = payload?.id ?? null
  if (payload) tooltipPos.value = { x: payload.x, y: payload.y }
}
function onFocusNode(id: string) {
  focusedId.value = id
  hoveredId.value = null
  const pos = viewportRef.value?.nodeViewportPos(id)
  if (pos) tooltipPos.value = pos
}
function toggleEgoOnly() {
  egoOnly.value = !egoOnly.value
  if (egoOnly.value && focusedId.value) {
    const egoIds = new Set<string>([focusedId.value])
    for (const e of baseVisibleEdges.value) {
      if (e.source === focusedId.value) egoIds.add(e.target)
      else if (e.target === focusedId.value) egoIds.add(e.source)
    }
    viewportRef.value?.focusNodes(Array.from(egoIds))
  }
}
function onBlurStage() {
  focusedId.value = null
  egoOnly.value = false
}
function onCameraUpdated(ratio: number) {
  zoomPercent.value = Math.round(100 / Math.max(0.01, ratio))
  if (focusedId.value) {
    const pos = viewportRef.value?.nodeViewportPos(focusedId.value)
    if (pos) tooltipPos.value = pos
  }
}
function selectCluster(clusterId: string | null) {
  activeClusterId.value = clusterId
  if (!clusterId) {
    viewportRef.value?.fitAll()
    return
  }
  const memberIds = props.nodes.filter((n) => getNodeClusterId(n) === clusterId).map((n) => n.id)
  viewportRef.value?.focusNodes(memberIds)
}
function resetView() {
  activeClusterId.value = null
  viewportRef.value?.fitAll()
}
function zoomBy(factor: number) {
  viewportRef.value?.zoomBy(factor)
}
// Dedupes rapid duplicate 'select-node' emissions (e.g. double-tap followed by a synthetic dblclick)
let lastSelectEmitId: string | null = null
let lastSelectEmitTime = 0
function emitSelectNode(node: GraphNode | null) {
  if (!node) return
  const now = performance.now()
  if (lastSelectEmitId === node.id && now - lastSelectEmitTime < 450) return
  lastSelectEmitId = node.id
  lastSelectEmitTime = now
  // If browser native Fullscreen is active on rootRef, exit native FS so <Teleport to="body"> modal is visible
  const el = rootRef.value
  const doc = document as FullscreenCapableDocument
  if (el && nativeFullscreenElement() === el) {
    if (document.exitFullscreen) {
      document.exitFullscreen().catch(() => {})
    } else {
      doc.webkitExitFullscreen?.()
    }
  }
  emit('select-node', node)
}
function onSelectNode(id: string) {
  emitSelectNode(props.nodes.find((n) => n.id === id) ?? null)
}
// Graph Health Diagnostics Popover state & helpers
const healthWrapRef = ref<HTMLDivElement | null>(null)
const legendItems = computed(() => [
  { kind: 'decision', label: 'decision', color: COLOR_MAP.decision },
  { kind: 'lesson', label: 'lesson', color: COLOR_MAP.lesson },
  { kind: 'handoff', label: 'handoff', color: COLOR_MAP.handoff },
  { kind: 'context', label: 'context', color: COLOR_MAP.context },
  { kind: 'default', label: t('memory.graph.legend.other'), color: COLOR_MAP.default },
])
const orphanList = computed<Array<{ id: string; title: string }>>(() => {
  return [...orphanIds.value].map((id) => ({
    id,
    title: props.nodes.find((n) => n.id === id)?.title || '',
  }))
})
const brokenLinks = computed(() => props.health?.broken_links || [])
function focusNodeById(id: string) {
  showHealthPopover.value = false
  if (!viewportRef.value?.hasNode(id)) return
  focusedId.value = id
  hoveredId.value = null
  viewportRef.value.focusNode(id)
  const pos = viewportRef.value.nodeViewportPos(id)
  if (pos) tooltipPos.value = pos
}
const memoryStore = useMemoryStore()
const exportState = ref<'idle' | 'busy' | 'error'>('idle')
const canExportCanvas = computed(() => Boolean(focusedNode.value) && exportState.value !== 'busy')
let exportResetTimer: ReturnType<typeof setTimeout> | undefined
async function onExportCanvas() {
  const id = focusedId.value
  if (!id || exportState.value === 'busy') return
  exportState.value = 'busy'
  const doc = await memoryStore.fetchMemoryCanvas(id)
  if (!doc) {
    exportState.value = 'error'
    clearTimeout(exportResetTimer)
    exportResetTimer = setTimeout(() => {
      exportState.value = 'idle'
    }, 3000)
    return
  }
  const blob = new Blob([JSON.stringify(doc, null, 2)], { type: 'application/json' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = `${id}.canvas`
  a.click()
  URL.revokeObjectURL(url)
  exportState.value = 'idle'
}
function onDocumentPointerDown(evt: Event) {
  if (!showHealthPopover.value) return
  const el = healthWrapRef.value
  if (el && evt.target instanceof Node && !el.contains(evt.target)) {
    showHealthPopover.value = false
  }
}
// Identity watch: the parent computeds emit fresh arrays on every data change,
// so deep-scanning hundreds of node objects per reactivity pass is wasted work.
// A datasetKey change is a new server dataset even when node ids overlap:
// reset cluster/focus selection here; the viewport re-seeds positions itself.
// A selected cluster whose members were all filtered out must not linger as
// invisible state, but a zero-match filter keeps it (widening restores it).
watch(
  () => [props.nodes, props.edges, props.datasetKey],
  () => {
    const datasetChanged = props.datasetKey !== lastDatasetKey
    lastDatasetKey = props.datasetKey
    refreshPartition(datasetChanged)
    if (datasetChanged) {
      activeClusterId.value = null
      focusedId.value = null
      hoveredId.value = null
      return
    }
    if (
      activeClusterId.value &&
      props.nodes.length > 0 &&
      !props.nodes.some((n) => getNodeClusterId(n) === activeClusterId.value)
    ) {
      activeClusterId.value = null
    }
    if (focusedId.value && !props.nodes.some((n) => n.id === focusedId.value)) {
      focusedId.value = null
    }
    if (hoveredId.value && !props.nodes.some((n) => n.id === hoveredId.value)) {
      hoveredId.value = null
    }
  },
  { immediate: true },
)
onMounted(() => {
  window.addEventListener('keydown', onKeydown)
  document.addEventListener('fullscreenchange', onFullscreenChange)
  document.addEventListener('webkitfullscreenchange', onFullscreenChange)
  document.addEventListener('mousedown', onDocumentPointerDown)
  document.addEventListener('touchstart', onDocumentPointerDown, { passive: true })
})
onUnmounted(() => {
  window.removeEventListener('keydown', onKeydown)
  document.removeEventListener('fullscreenchange', onFullscreenChange)
  document.removeEventListener('webkitfullscreenchange', onFullscreenChange)
  document.removeEventListener('mousedown', onDocumentPointerDown)
  document.removeEventListener('touchstart', onDocumentPointerDown)
  document.body.classList.remove('overflow-hidden')
})
</script>
<style scoped>
.no-scrollbar::-webkit-scrollbar {
  display: none;
}
.no-scrollbar {
  -ms-overflow-style: none;
  scrollbar-width: none;
}
</style>
