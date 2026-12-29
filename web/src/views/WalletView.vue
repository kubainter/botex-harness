<template>
  <div class="h-full overflow-y-auto bg-botex-950 p-4 sm:p-6 space-y-6">
    <!-- View Header -->
    <div class="flex flex-wrap items-center justify-between gap-4 border-b border-botex-800 pb-4">
      <div>
        <h2 class="text-xl font-bold text-slate-100 flex items-center space-x-2">
          <WalletIcon class="w-5 h-5 text-emerald-400" aria-hidden="true" />
          <span>{{ t('walletTitle') }}</span>
        </h2>
        <p class="text-xs text-slate-300 mt-1">
          {{ t('walletSubtitle') }}
        </p>
      </div>

      <div class="flex items-center gap-2 flex-wrap">
        <!-- Provider Segmented Control -->
        <div class="grid grid-cols-2 sm:flex sm:flex-wrap items-center gap-1 bg-botex-950 p-0.5 rounded-lg border border-botex-800">
          <button
            v-for="prov in supportedProviders"
            :key="prov.id"
            type="button"
            :aria-pressed="walletStore.activeProvider === prov.id"
            :class="[
              'min-h-[44px] lg:min-h-[32px] px-3 py-1 rounded text-xs font-medium transition',
              walletStore.activeProvider === prov.id
                ? 'bg-botex-800 text-cyan-200 border border-cyan-500/30'
                : 'text-slate-300 hover:text-white'
            ]"
            @click="walletStore.setProvider(prov.id)"
          >
            {{ t(prov.labelKey) || prov.defaultLabel }}
          </button>
        </div>

        <!-- View Tabs -->
        <div class="flex flex-wrap items-center gap-1 bg-botex-950 p-0.5 rounded-lg border border-botex-800">
          <button
            v-for="tab in tabs"
            :key="tab.value"
            type="button"
            :aria-pressed="activeTab === tab.value"
            :class="[
              'min-h-[44px] lg:min-h-[32px] min-w-[44px] px-3 py-1 rounded text-xs font-medium transition',
              activeTab === tab.value
                ? 'bg-botex-800 text-cyan-200 border border-cyan-500/30'
                : 'text-slate-300 hover:text-white'
            ]"
            @click="activeTab = tab.value"
          >
            {{ t(tab.label) }}
          </button>
        </div>
        <button
          v-if="activeTab === 'budget'"
          type="button"
          class="min-h-[44px] lg:min-h-[32px] px-3 py-1.5 rounded-lg bg-botex-900 hover:bg-botex-800 border border-botex-700 text-xs font-medium text-slate-200 transition flex items-center space-x-1.5"
          @click="walletStore.fetchWallet(true)"
        >
          <RefreshCwIcon class="w-3.5 h-3.5" :class="{ 'animate-spin': walletStore.isLoading }" aria-hidden="true" />
          <span>{{ t('forceRefresh') }}</span>
        </button>
      </div>
    </div>

    <StatsPanel v-if="activeTab === 'stats'" />

    <template v-else>
    <WalletHero v-if="walletInfo" :wallet="walletInfo" />

    <!-- Quota Windows Grid (rendered when provider reports quota windows) -->
    <div v-if="walletInfo?.quota_windows && walletInfo.quota_windows.length > 0" class="space-y-3">
      <div class="flex items-center justify-between text-xs text-slate-300 px-1 border-b border-botex-800 pb-2">
        <span class="font-semibold uppercase tracking-wider font-mono">
          {{ t('wallet.quota.title') }}
        </span>
        <span class="text-slate-400 font-mono">
          {{ walletInfo.label || walletStore.activeProvider }}
        </span>
      </div>
      <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
        <QuotaWindowCard
          v-for="(win, idx) in walletInfo.quota_windows"
          :key="idx"
          :window="win"
        />
      </div>
    </div>

    <!-- Wallet Balance Cards (for USD accounts) -->
    <div v-if="showFinancialCards" class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
      <!-- Balance USD -->
      <div class="rounded-xl border border-botex-800 bg-botex-900 p-4 shadow-sm">
        <div class="flex items-center justify-between text-xs text-slate-300 mb-1">
          <span>{{ t('activeBalance') }}</span>
          <CreditCardIcon class="w-4 h-4 text-emerald-400" aria-hidden="true" />
        </div>
        <div class="text-2xl font-bold text-slate-100 font-mono">
          <span v-if="walletInfo?.balance_usd !== null && walletInfo?.balance_usd !== undefined">
            ${{ Number(walletInfo.balance_usd).toFixed(4) }}
          </span>
          <span v-else class="text-slate-400 text-lg">N/A</span>
        </div>
        <div class="mt-2 flex items-center space-x-1.5">
          <Badge :variant="walletInfo?.is_free_tier ? 'warning' : 'success'">
            {{ walletInfo?.is_free_tier ? t('wallet.free_tier') : t('wallet.paid_quota') }}
          </Badge>
          <span class="text-xs text-slate-300 font-mono">{{ walletInfo?.label || walletStore.activeProvider }}</span>
        </div>
      </div>

      <!-- Total Usage USD -->
      <div class="rounded-xl border border-botex-800 bg-botex-900 p-4 shadow-sm">
        <div class="flex items-center justify-between text-xs text-slate-300 mb-1">
          <span>{{ t('totalUsage') }}</span>
          <TrendingUpIcon class="w-4 h-4 text-cyan-400" aria-hidden="true" />
        </div>
        <div class="text-2xl font-bold text-slate-100 font-mono">
          <span v-if="walletInfo?.usage_usd !== null && walletInfo?.usage_usd !== undefined">
            ${{ Number(walletInfo.usage_usd).toFixed(4) }}
          </span>
          <span v-else class="text-slate-400 text-lg">N/A</span>
        </div>
        <p class="text-xs text-slate-300 mt-2">
          {{ locale === 'pl' ? 'Łączne zużycie na koncie' : 'Cumulative account spend' }}
        </p>
      </div>

      <!-- Limit USD -->
      <div class="rounded-xl border border-botex-800 bg-botex-900 p-4 shadow-sm">
        <div class="flex items-center justify-between text-xs text-slate-300 mb-1">
          <span>{{ t('limitCap') }}</span>
          <ShieldIcon class="w-4 h-4 text-amber-400" aria-hidden="true" />
        </div>
        <div class="text-2xl font-bold text-slate-100 font-mono">
          <span v-if="walletInfo?.limit_usd !== null && walletInfo?.limit_usd !== undefined">
            ${{ Number(walletInfo.limit_usd).toFixed(2) }}
          </span>
          <span v-else class="text-slate-400 text-lg">{{ locale === 'pl' ? 'Brak limitu' : 'No limit' }}</span>
        </div>
        <p class="text-xs text-slate-300 mt-2">
          {{ locale === 'pl' ? 'Skonfigurowany próg wydatków' : 'Configured spend cap' }}
        </p>
      </div>

      <!-- Remaining Limit -->
      <div class="rounded-xl border border-botex-800 bg-botex-900 p-4 shadow-sm">
        <div class="flex items-center justify-between text-xs text-slate-300 mb-1">
          <span>{{ t('remainingQuota') }}</span>
          <ClockIcon class="w-4 h-4 text-cyan-400" aria-hidden="true" />
        </div>
        <div class="text-2xl font-bold text-slate-100 font-mono">
          <span v-if="walletInfo?.limit_remaining_usd !== null && walletInfo?.limit_remaining_usd !== undefined">
            ${{ Number(walletInfo.limit_remaining_usd).toFixed(4) }}
          </span>
          <span v-else class="text-slate-400 text-lg">N/A</span>
        </div>
        <p class="text-xs text-slate-300 mt-2">
          {{ locale === 'pl' ? 'Dostępne środki przed blokadą' : 'Available before hard cap' }}
        </p>
      </div>
    </div>

    <!-- API error notice -->
    <div
      v-if="walletStore.errorMessage"
      role="alert"
      class="p-3 rounded-xl bg-rose-950/50 border border-rose-700/60 text-xs text-rose-200 flex items-center justify-between gap-3"
    >
      <span class="font-mono truncate">{{ apiErrorMessage(walletStore.errorMessage, t) }}</span>
      <button type="button" class="shrink-0 underline hover:text-white min-h-[44px] px-2" @click="walletStore.fetchWallet()">{{ t('refresh') }}</button>
    </div>

    <!-- Rate Limits & Token Buckets Strip -->
    <div class="space-y-3">
      <div class="flex items-center justify-between text-xs text-slate-300 px-1 border-b border-botex-800 pb-2">
        <span class="font-semibold uppercase tracking-wider font-mono">
          {{ t('wallet.rateLimits.title') }}
        </span>
        <span class="text-slate-400">
          <span class="font-mono">{{ activeProviderLabel }}</span>
          <span class="hidden sm:inline"> · {{ t('wallet.rateLimits.subtitle') }}</span>
        </span>
      </div>

      <div v-if="Object.keys(visibleRateLimits).length === 0" class="rounded-xl border border-botex-800 bg-botex-900/50 p-4 text-xs text-slate-400">
        {{ t('wallet.rateLimits.noTelemetry') }}
      </div>

      <div v-else class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
        <div
          v-for="(info, prov) in visibleRateLimits"
          :key="prov"
          class="rounded-xl border border-botex-800 bg-botex-900 p-4 shadow-sm space-y-2"
        >
          <div class="flex items-center justify-between text-xs">
            <span class="font-mono font-bold text-slate-100 uppercase">{{ prov }}</span>
            <Badge :variant="info.cooldown_s > 0 ? 'warning' : 'info'">
              {{ info.cooldown_s > 0 ? `${t('wallet.rateLimits.cooldown')} ${info.cooldown_s.toFixed(0)}s` : t('wallet.rateLimits.active') }}
            </Badge>
          </div>

          <div class="space-y-1 font-mono text-xs">
            <div class="flex justify-between text-slate-300">
              <span>RPM:</span>
              <span class="text-slate-100 font-semibold">
                {{ info.requests_available !== null ? Math.round(info.requests_available) : info.rpm }} / {{ Math.round(info.requests_capacity ?? info.rpm) }}
              </span>
            </div>
            <div class="flex justify-between text-slate-300 tabular-nums">
              <span>TPM:</span>
              <span class="text-slate-100 font-semibold">
                {{ info.tokens_available !== null ? formatCompactTokens(info.tokens_available) : formatCompactTokens(info.tpm) }} / {{ formatCompactTokens(info.tokens_capacity ?? info.tpm) }}
              </span>
            </div>
            <div v-if="info.requests_consumed !== undefined || info.tokens_consumed !== undefined" class="pt-1.5 mt-1.5 border-t border-botex-800/80 space-y-1 text-xs text-slate-400">
              <div v-if="info.requests_consumed !== undefined" class="flex justify-between">
                <span>{{ t('bucketUsedReq') }}:</span>
                <span class="text-slate-200">{{ info.requests_consumed.toLocaleString() }}</span>
              </div>
              <div v-if="info.tokens_consumed !== undefined" class="flex justify-between">
                <span>{{ t('bucketUsedTok') }}:</span>
                <span class="text-slate-200">{{ info.tokens_consumed.toLocaleString() }}</span>
              </div>
              <div v-if="info.cooldown_hits" class="flex justify-between text-amber-300">
                <span>{{ t('bucketHits429') }}:</span>
                <span>{{ info.cooldown_hits }}</span>
              </div>
              <div v-if="info.throttle_wait_ms && info.throttle_wait_ms > 0" class="flex justify-between">
                <span>{{ t('bucketWait') }}:</span>
                <span class="text-slate-200">{{ (info.throttle_wait_ms / 1000).toFixed(1) }}s</span>
              </div>
            </div>
            <div v-if="info.wait_s > 0" class="text-amber-400 text-xs">
              {{ t('wallet.rateLimits.wait') }}: {{ info.wait_s.toFixed(1) }}s
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- Lifetime Per-Provider Usage -->
    <details v-if="providerLedgerRows.length > 0" class="group overflow-hidden rounded-xl border border-botex-800 bg-botex-950/40">
      <summary class="flex min-h-[44px] cursor-pointer select-none items-center justify-between gap-3 px-4 py-3 text-xs text-slate-300 transition hover:bg-botex-800/30 focus:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-cyan-500/60">
        <span class="font-semibold uppercase tracking-wider font-mono">{{ t('providerUsageTitle') }}</span>
        <ChevronDownIcon class="w-4 h-4 shrink-0 text-slate-500 transition-transform group-open:rotate-180" aria-hidden="true" />
      </summary>
      <div class="border-t border-botex-800 p-4">
        <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
          <div
            v-for="p in providerLedgerRows"
            :key="p.provider"
            class="rounded-xl border border-botex-800 bg-botex-900 p-4 shadow-sm space-y-2 font-mono text-xs"
          >
            <div class="flex items-center justify-between">
              <span class="font-bold text-cyan-200 uppercase">{{ p.provider }}</span>
              <span class="text-emerald-300 font-semibold">${{ p.cost_usd.toFixed(4) }}</span>
            </div>
            <div class="space-y-1 text-slate-300">
              <div class="flex justify-between">
                <span>{{ t('colRuns') }}:</span>
                <span class="text-slate-100">{{ p.runs }} ({{ p.done_pct }}%)</span>
              </div>
              <div class="flex justify-between">
                <span>{{ t('colTokens') }}:</span>
                <span class="text-slate-100">{{ p.tokens.toLocaleString() }}</span>
              </div>
              <div v-if="p.cached_tokens > 0" class="flex justify-between text-emerald-400/90">
                <span>{{ t('wallet.cache') }}:</span>
                <span>{{ p.cache_hit_pct ?? 0 }}%</span>
              </div>
            </div>
          </div>
        </div>
      </div>
    </details>

    <!-- Token & Cost Analytics Ledger Table -->
    <details class="group overflow-hidden rounded-xl border border-botex-800 bg-botex-950/40">
      <summary class="flex min-h-[44px] cursor-pointer select-none items-center justify-between gap-3 px-4 py-3 text-xs text-slate-300 transition hover:bg-botex-800/30 focus:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-cyan-500/60">
        <span class="min-w-0">
          <span class="block font-semibold uppercase tracking-wider font-mono">{{ t('ledgerTitle') }}</span>
          <span class="mt-0.5 block text-slate-400">{{ t('ledgerSubtitle') }}</span>
        </span>
        <ChevronDownIcon class="w-4 h-4 shrink-0 text-slate-500 transition-transform group-open:rotate-180" aria-hidden="true" />
      </summary>
      <div class="border-t border-botex-800 p-4">
      <div class="rounded-xl border border-botex-800 bg-botex-900 overflow-hidden shadow-sm">
        <div v-if="ledgerRows.length === 0" class="p-6 text-center text-xs text-slate-400">
          {{ t('noTelemetry') }}
        </div>
        <!-- Mobile: stacked cards instead of a squeezed scrollable table -->
        <div v-else class="lg:hidden divide-y divide-botex-800">
          <div v-for="item in ledgerRows" :key="item.id" class="px-4 py-3 space-y-1.5">
            <div class="flex items-start justify-between gap-2">
              <div class="min-w-0">
                <div class="font-medium text-xs text-slate-100 break-words">{{ item.name }}</div>
                <div v-if="item.name !== item.id" class="text-xs text-slate-400 font-mono break-words">{{ item.id }}</div>
              </div>
              <Badge v-if="item.role" :variant="roleBadgeVariant(item.role)" class="shrink-0">{{ roleLabel(item.role) }}</Badge>
            </div>
            <div class="flex flex-wrap gap-x-4 gap-y-1 text-xs font-mono text-slate-300">
              <span>{{ t('colRuns') }}: <span class="text-slate-100">{{ item.runs }}</span></span>
              <span>{{ t('colTokens') }}: <span class="text-slate-100">{{ item.tokens.toLocaleString() }}</span></span>
              <span v-if="item.cachedTokens > 0" class="text-emerald-400/90">
                {{ item.cachePct }}% · ~${{ item.savings.toFixed(2) }}
              </span>
              <span>{{ t('colCost') }}: <span class="text-emerald-300 font-semibold">${{ item.cost.toFixed(4) }}</span></span>
            </div>
            <div v-if="item.inputCost !== null" class="text-xs font-mono text-slate-400">
              ${{ item.inputCost.toFixed(2) }} / ${{ item.outputCost!.toFixed(2) }} {{ t('wallet.per1M') }}
            </div>
          </div>
        </div>
        <div v-if="ledgerRows.length > 0" class="hidden lg:block overflow-x-auto">
          <table class="w-full text-left border-collapse text-xs min-w-[640px]">
            <thead>
              <tr class="border-b border-botex-800 bg-botex-950/60 text-slate-300 font-mono text-xs">
                <th class="py-2.5 px-4 font-semibold">{{ t('wallet.model') }}</th>
                <th class="py-2.5 px-4 font-semibold">{{ t('wallet.role') }}</th>
                <th class="py-2.5 px-4 font-semibold">{{ t('colRuns') }}</th>
                <th class="py-2.5 px-4 font-semibold">{{ t('colTokens') }}</th>
                <th class="py-2.5 px-4 font-semibold">{{ t('colCacheSave') }}</th>
                <th class="py-2.5 px-4 font-semibold">{{ t('colCost') }}</th>
                <th class="py-2.5 px-4 font-semibold text-right">{{ t('wallet.ratesInOut') }}</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-botex-800 font-mono text-slate-200">
              <tr
                v-for="item in ledgerRows"
                :key="item.id"
                class="hover:bg-botex-800/40 transition"
              >
                <td class="py-2.5 px-4 min-w-[170px]">
                  <div class="font-medium text-slate-100 break-words">{{ item.name }}</div>
                  <div v-if="item.name !== item.id" class="text-xs text-slate-300 break-words">{{ item.id }}</div>
                </td>
                <td class="py-2.5 px-4">
                  <Badge v-if="item.role" :variant="roleBadgeVariant(item.role)">{{ roleLabel(item.role) }}</Badge>
                  <span v-else class="text-slate-400">—</span>
                </td>
                <td class="py-2.5 px-4 text-slate-100">{{ item.runs }}</td>
                <td class="py-2.5 px-4 text-slate-100">{{ item.tokens.toLocaleString() }}</td>
                <td class="py-2.5 px-4 text-slate-300">
                  <template v-if="item.cachedTokens > 0">{{ item.cachePct }}% · ~${{ item.savings.toFixed(2) }}</template>
                  <template v-else>—</template>
                </td>
                <td class="py-2.5 px-4 text-emerald-300 font-semibold">${{ item.cost.toFixed(4) }}</td>
                <td class="py-2.5 px-4 text-right text-slate-300 text-xs">
                  <template v-if="item.inputCost !== null">${{ item.inputCost.toFixed(2) }} / ${{ item.outputCost!.toFixed(2) }}</template>
                  <template v-else>—</template>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
      </div>
    </details>

    <!-- Recommended Models by Role -->
    <details class="group overflow-hidden rounded-xl border border-botex-800 bg-botex-950/40">
      <summary class="flex min-h-[44px] cursor-pointer select-none items-center justify-between gap-3 px-4 py-3 text-xs text-slate-300 transition hover:bg-botex-800/30 focus:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-cyan-500/60">
        <span class="font-semibold uppercase tracking-wider font-mono">{{ t('recommendedRoster') }}</span>
        <ChevronDownIcon class="w-4 h-4 shrink-0 text-slate-500 transition-transform group-open:rotate-180" aria-hidden="true" />
      </summary>
      <div class="border-t border-botex-800 p-4 space-y-4">
      <div class="flex justify-end">
        <!-- Role Filter Tabs -->
        <div class="flex flex-wrap items-center gap-1 bg-botex-950 p-0.5 rounded-lg border border-botex-800">
          <button
            v-for="roleName in ['all', 'planner', 'coder', 'chat', 'reviewer'] as const"
            :key="roleName"
            type="button"
            :aria-pressed="selectedRole === roleName"
            :class="[
              'min-h-[44px] lg:min-h-[36px] min-w-[44px] justify-center px-2.5 py-1 rounded text-xs font-medium capitalize transition',
              selectedRole === roleName
                ? 'bg-botex-800 text-cyan-200 border border-cyan-500/30'
                : 'text-slate-300 hover:text-white'
            ]"
            @click="selectedRole = roleName"
          >
            {{ roleLabel(roleName) }}
          </button>
        </div>
      </div>

      <div v-if="filteredModels.length === 0" class="p-8 text-center text-slate-400 text-xs font-mono rounded-xl border border-botex-800 bg-botex-900/40">
        {{ t('models.empty') }}
      </div>

      <div v-else class="grid grid-cols-1 md:grid-cols-2 gap-4">
        <div
          v-for="model in filteredModels"
          :key="model.id"
          class="rounded-xl border border-botex-800 bg-botex-900 p-4 hover:border-slate-600 transition shadow-sm space-y-3"
        >
          <div class="flex items-start justify-between">
            <div>
              <div class="flex items-center space-x-2">
                <h4 class="text-sm font-semibold text-slate-100">{{ model.name }}</h4>
                <Badge :variant="roleBadgeVariant(model.role)">{{ roleLabel(model.role) }}</Badge>
              </div>
              <p class="text-xs font-mono text-cyan-300 mt-0.5">{{ model.id }}</p>
            </div>
            <span class="text-xs text-slate-300 font-mono">{{ model.provider }}</span>
          </div>

          <p v-if="model.description" class="text-xs text-slate-200 line-clamp-3">{{ model.description }}</p>

          <div class="pt-2 border-t border-botex-800 grid grid-cols-3 gap-2 text-center text-xs font-mono">
            <div class="bg-botex-950 p-2 rounded-lg border border-botex-800 min-w-0">
              <span class="block text-xs text-slate-300 uppercase truncate">{{ t('wallet.context') }}</span>
              <span class="text-slate-100 font-semibold">{{ formatContext(model.context_length) }}</span>
            </div>
            <div class="bg-botex-950 p-2 rounded-lg border border-botex-800 min-w-0">
              <span class="block text-xs text-slate-300 uppercase truncate">{{ t('wallet.inputPer1M') }}</span>
              <span class="text-slate-100 font-semibold">${{ model.input_cost_per_m.toFixed(2) }}</span>
            </div>
            <div class="bg-botex-950 p-2 rounded-lg border border-botex-800 min-w-0">
              <span class="block text-xs text-slate-300 uppercase truncate">{{ t('wallet.outputPer1M') }}</span>
              <span class="text-slate-100 font-semibold">${{ model.output_cost_per_m.toFixed(2) }}</span>
            </div>
          </div>
        </div>
      </div>
      </div>
    </details>

    <!-- BlackBox Rap Sheet (collapsed by default, lazy-loaded on first expand) -->
    <details
      class="group overflow-hidden rounded-xl border border-botex-800 bg-botex-950/40"
      @toggle="onRapSheetToggle"
    >
      <summary class="flex min-h-[44px] cursor-pointer select-none items-center justify-between gap-3 px-4 py-3 text-xs text-slate-300 transition hover:bg-botex-800/30 focus:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-cyan-500/60">
        <span class="min-w-0">
          <span class="flex items-center gap-2 font-mono font-semibold uppercase tracking-wider">
            <ShieldAlertIcon class="h-4 w-4 shrink-0 text-amber-300" aria-hidden="true" />
            <span>{{ t('blackbox.title') }}</span>
            <span
              v-if="rapSheet"
              class="rounded-full border border-botex-700 bg-botex-900 px-2 py-0.5 font-mono text-[11px] font-semibold text-slate-200 tabular-nums"
            >
              {{ rapSheet.total_incidents }}
            </span>
          </span>
          <span class="mt-0.5 block text-slate-400">{{ t('blackbox.subtitle') }}</span>
        </span>
        <ChevronDownIcon class="h-4 w-4 shrink-0 text-slate-500 transition-transform group-open:rotate-180" aria-hidden="true" />
      </summary>

      <div class="space-y-4 border-t border-botex-800 p-4">
        <!-- Controls: window_days segmented toggle + refresh -->
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div
            class="flex items-center gap-1 rounded-lg border border-botex-800 bg-botex-950 p-0.5"
            role="group"
            :aria-label="t('blackbox.window.label')"
          >
            <button
              v-for="days in ([7, 30, 90] as const)"
              :key="days"
              type="button"
              :aria-pressed="rapWindowDays === days"
              :class="[
                'min-h-[44px] min-w-[44px] rounded px-2.5 py-1 font-mono text-xs font-medium tabular-nums transition lg:min-h-[36px]',
                rapWindowDays === days
                  ? 'border border-cyan-500/30 bg-botex-800 text-cyan-200'
                  : 'text-slate-300 hover:text-white'
              ]"
              @click="selectRapWindow(days)"
            >
              {{ t(`blackbox.window.${days}`) }}
            </button>
          </div>

          <button
            type="button"
            :disabled="rapLoading"
            class="inline-flex min-h-[44px] items-center gap-1.5 rounded-lg border border-botex-700 bg-botex-900 px-3 py-1.5 text-xs font-medium text-slate-200 transition hover:bg-botex-800 disabled:opacity-50 lg:min-h-[36px]"
            @click="fetchRapSheet()"
          >
            <RefreshCwIcon class="h-3.5 w-3.5" :class="{ 'animate-spin': rapLoading }" aria-hidden="true" />
            <span>{{ t('blackbox.refresh') }}</span>
          </button>
        </div>

        <!-- Dismissible error banner -->
        <div
          v-if="rapError"
          role="alert"
          class="flex items-center justify-between gap-3 rounded-xl border border-rose-700/60 bg-rose-950/50 p-3 text-xs text-rose-200"
        >
          <span class="min-w-0 break-words font-mono">{{ apiErrorMessage(rapError, t) }}</span>
          <button
            type="button"
            class="min-h-[44px] shrink-0 px-2 text-rose-300 hover:text-white lg:min-h-[36px]"
            @click="rapError = null"
          >
            {{ t('backlog.dismiss_error') }}
          </button>
        </div>

        <!-- Loading -->
        <div v-if="rapLoading && !rapSheet" class="p-6 text-center font-mono text-xs text-slate-400" role="status">
          {{ t('blackbox.loading') }}
        </div>

        <template v-else-if="rapSheet">
          <!-- Summary strip: total + severity + code chips -->
          <div class="flex flex-wrap items-center gap-2">
            <span class="inline-flex items-center gap-1.5 rounded-lg border border-botex-700 bg-botex-900 px-2.5 py-1 font-mono text-xs text-slate-200 tabular-nums">
              <span class="text-slate-400">{{ t('blackbox.total') }}:</span>
              <span class="font-semibold text-slate-100">{{ rapSheet.total_incidents }}</span>
            </span>

            <Badge
              v-for="(count, sev) in rapSheet.counts_by_severity"
              :key="`sev-${sev}`"
              :variant="rapSeverityVariant(String(sev))"
            >
              <span class="inline-flex items-center gap-1 tabular-nums">
                <AlertTriangleIcon class="h-3 w-3" aria-hidden="true" />
                <span>{{ rapSeverityLabel(String(sev)) }}: {{ count }}</span>
              </span>
            </Badge>

            <span
              v-for="(count, code) in rapSheet.counts_by_code"
              :key="`code-${code}`"
              class="inline-flex items-center gap-1 rounded-full border border-botex-700 bg-botex-900 px-2.5 py-0.5 font-mono text-xs text-slate-200 tabular-nums"
            >
              <span>{{ code }}</span>
              <span class="text-slate-400">×{{ count }}</span>
            </span>
          </div>

          <!-- Empty state -->
          <div
            v-if="rapSheet.incidents.length === 0"
            class="rounded-xl border border-botex-800 bg-botex-900 p-6 text-center text-xs text-slate-300"
          >
            {{ t('blackbox.empty').replace('{days}', String(rapSheet.window_days || rapWindowDays)) }}
          </div>

          <!-- Responsive incident list -->
          <ul v-else class="space-y-2">
            <li
              v-for="inc in rapSheet.incidents"
              :key="inc.incident_id"
              class="rounded-xl border border-botex-800 bg-botex-900 p-3.5 text-xs"
            >
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex flex-wrap items-center gap-2">
                  <span class="font-mono font-semibold text-slate-100">{{ inc.violation_code }}</span>
                  <Badge :variant="rapSeverityVariant(inc.severity)">
                    <span class="inline-flex items-center gap-1">
                      <AlertTriangleIcon class="h-3 w-3" aria-hidden="true" />
                      <span>{{ rapSeverityLabel(inc.severity) }}</span>
                    </span>
                  </Badge>
                  <span class="rounded border border-botex-700 bg-botex-950 px-2 py-0.5 font-mono text-[11px] text-slate-300">
                    {{ t('blackbox.field.action') }}: {{ inc.enforcement_action || '—' }}
                  </span>
                </div>
                <span class="font-mono text-[11px] text-slate-400 tabular-nums">
                  {{ formatRapTime(inc.timestamp) }}
                </span>
              </div>

              <p v-if="inc.evidence_snippet" class="mt-2 break-words text-xs leading-relaxed text-slate-200">
                {{ inc.evidence_snippet }}
              </p>

              <div class="mt-2 flex flex-wrap gap-x-4 gap-y-1 font-mono text-[11px] text-slate-400">
                <span>{{ t('blackbox.field.actor') }}: <span class="text-slate-200">{{ inc.actor_agent || '—' }}</span></span>
                <span v-if="inc.skill_recipe">{{ t('blackbox.field.recipe') }}: <span class="text-slate-200">{{ inc.skill_recipe }}</span></span>
                <span v-if="inc.workspace_id">{{ t('blackbox.field.workspace') }}: <span class="text-slate-200">{{ inc.workspace_id }}</span></span>
              </div>
            </li>
          </ul>
        </template>
      </div>
    </details>
    </template>
  </div>
</template>

<script setup lang="ts">
import { apiErrorMessage } from '../api/errors'
import { ref, computed, onMounted, watch } from 'vue'
import { storeToRefs } from 'pinia'
import { useWalletStore } from '../stores/wallet'
import { useAnalyticsStore } from '../stores/analytics'
import { useI18n } from '../i18n'
import type { AnalyticsResponse, BlackboxRapSheetResponse } from '../api/types'
import { api } from '../api/client'
import Badge from '../components/common/Badge.vue'
import StatsPanel from '../components/stats/StatsPanel.vue'
import QuotaWindowCard from '../components/wallet/QuotaWindowCard.vue'
import WalletHero from '../components/wallet/WalletHero.vue'
import {
  AlertTriangle as AlertTriangleIcon,
  Wallet as WalletIcon,
  RefreshCw as RefreshCwIcon,
  CreditCard as CreditCardIcon,
  TrendingUp as TrendingUpIcon,
  Shield as ShieldIcon,
  ShieldAlert as ShieldAlertIcon,
  Clock as ClockIcon,
  ChevronDown as ChevronDownIcon
} from 'lucide-vue-next'

const walletStore = useWalletStore()
const analyticsStore = useAnalyticsStore()
const { walletInfo, rateLimits, recommendedModels } = storeToRefs(walletStore)
const { locale, t } = useI18n()

const supportedProviders = [
  { id: 'openrouter', labelKey: 'wallet.provider.openrouter', defaultLabel: 'OpenRouter (USD)' },
  { id: 'nvidia', labelKey: 'wallet.provider.nvidia', defaultLabel: 'NVIDIA NIM' },
  { id: 'google', labelKey: 'wallet.provider.google', defaultLabel: 'Google AI Studio' },
  { id: 'vertex', labelKey: 'wallet.provider.vertex', defaultLabel: 'Vertex AI (GCP)' },
  { id: 'ollama', labelKey: 'wallet.provider.ollama', defaultLabel: 'Ollama' }
]

const activeProviderLabel = computed(() => {
  const provider = supportedProviders.find((p) => p.id === walletStore.activeProvider)
  return provider ? t(provider.labelKey) || provider.defaultLabel : walletStore.activeProvider
})

const visibleRateLimits = computed(() => {
  const info = rateLimits.value?.[walletStore.activeProvider]
  return info ? { [walletStore.activeProvider]: info } : {}
})

const showFinancialCards = computed(() => {
  if (!walletInfo.value) return true
  if (walletInfo.value.units === 'usd') return true
  if (walletInfo.value.balance_usd !== null && walletInfo.value.balance_usd !== undefined) return true
  if (walletInfo.value.supported && (!walletInfo.value.quota_windows || walletInfo.value.quota_windows.length === 0)) return true
  return false
})

const selectedRole = ref<'all' | 'planner' | 'coder' | 'chat' | 'reviewer'>('all')

const activeTab = ref<'budget' | 'stats'>('budget')
const tabs: { value: 'budget' | 'stats'; label: string }[] = [
  { value: 'budget', label: 'tabBudget' },
  { value: 'stats', label: 'tabStats' }
]

const filteredModels = computed(() => {
  if (selectedRole.value === 'all') return recommendedModels.value
  return recommendedModels.value.filter((m) => m.role === selectedRole.value)
})

// Real per-model telemetry from the analytics ledger (lifetime), joined with
// the catalog for role badges and list pricing. Models never used never appear.
const ledgerStats = ref<AnalyticsResponse | null>(null)

const providerLedgerRows = computed(() => ledgerStats.value?.by_provider || [])

const ledgerRows = computed(() => {
  const rows = (ledgerStats.value?.by_model || []).map((s) => {
    const catalog = recommendedModels.value.find((m) => m.id === s.model)
    return {
      id: s.model,
      name: catalog?.name || s.model,
      role: catalog?.role || null,
      runs: s.runs,
      tokens: s.tokens,
      cachedTokens: s.cached_tokens,
      cachePct: Math.round(
        s.cache_hit_pct ??
          ((s.prompt_tokens || 0) > 0 ? (s.cached_tokens / (s.prompt_tokens || 1)) * 100 : 0)
      ),
      savings: s.cache_savings_usd,
      cost: s.cost_usd,
      inputCost: catalog ? catalog.input_cost_per_m : null,
      outputCost: catalog ? catalog.output_cost_per_m : null
    }
  })
  return rows.sort((a, b) => b.cost - a.cost)
})

onMounted(async () => {
  walletStore.fetchWallet()
  walletStore.fetchRecommended('all')
  ledgerStats.value = await analyticsStore.fetchPeriodStats('all')
})

watch(selectedRole, (r) => {
  walletStore.fetchRecommended(r)
})

function roleLabel(role: string) {
  const key = `wallet.role.${role}`
  const label = t(key)
  return label === key ? role : label
}

function roleBadgeVariant(role: string) {
  switch (role) {
    case 'coder':
      return 'info'
    case 'planner':
      return 'success'
    case 'reviewer':
      return 'warning'
    default:
      return 'default'
  }
}

function formatContext(tokens: number) {
  if (tokens >= 1000000) return `${(tokens / 1000000).toFixed(1)}M`
  return `${Math.round(tokens / 1024)}k`
}

function formatCompactTokens(tokens: number) {
  const n = Math.round(tokens)
  if (n >= 1000000) return `${(n / 1000000).toFixed(1)}M`
  if (n >= 1000) return `${(n / 1000).toFixed(0)}k`
  return String(n)
}

// --- BlackBox Rap Sheet (lazy-loaded on first expand) -----------------------
const rapSheet = ref<BlackboxRapSheetResponse | null>(null)
const rapLoading = ref<boolean>(false)
const rapError = ref<unknown>(null)
const rapWindowDays = ref<7 | 30 | 90>(30)
const rapLoadedOnce = ref<boolean>(false)
let rapFetchSeq = 0

async function fetchRapSheet(): Promise<void> {
  const seq = ++rapFetchSeq
  rapLoading.value = true
  rapError.value = null
  try {
    const res = await api.getBlackboxRapSheet({
      limit: 25,
      window_days: rapWindowDays.value
    })
    if (seq !== rapFetchSeq) return
    rapSheet.value = res
    rapLoadedOnce.value = true
  } catch (e) {
    if (seq !== rapFetchSeq) return
    rapError.value = e
  } finally {
    if (seq === rapFetchSeq) rapLoading.value = false
  }
}

function onRapSheetToggle(e: Event): void {
  const el = e.target as HTMLDetailsElement | null
  if (el?.open && !rapLoadedOnce.value && !rapLoading.value) {
    void fetchRapSheet()
  }
}

function selectRapWindow(days: 7 | 30 | 90): void {
  if (rapWindowDays.value === days) return
  rapWindowDays.value = days
  void fetchRapSheet()
}

function rapSeverityVariant(severity: string): 'danger' | 'warning' | 'info' | 'default' {
  const s = severity.trim().toLowerCase()
  if (s === 'high' || s === 'critical') return 'danger'
  if (s === 'medium') return 'warning'
  if (s === 'low') return 'info'
  return 'default'
}

function rapSeverityLabel(severity: string): string {
  const key = `blackbox.severity.${severity.trim().toLowerCase()}`
  const label = t(key)
  return label === key ? severity : label
}

function formatRapTime(raw: string): string {
  if (!raw) return '—'
  const d = new Date(raw)
  if (Number.isNaN(d.getTime())) return raw
  return d.toLocaleString(locale.value === 'pl' ? 'pl-PL' : 'en-US', {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit'
  })
}
</script>

<style scoped>
summary {
  list-style: none;
}

summary::-webkit-details-marker {
  display: none;
}
</style>
