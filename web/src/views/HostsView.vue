<template>
  <div class="h-full overflow-y-auto bg-botex-950 p-4 sm:p-6">
    <!-- View header -->
    <div class="flex flex-wrap items-center justify-between gap-4 border-b border-botex-800 pb-4 mb-6">
      <div>
        <h2 class="text-xl font-bold text-slate-100 flex items-center space-x-2">
          <MonitorSmartphoneIcon class="w-5 h-5 text-cyan-400" aria-hidden="true" />
          <span>{{ t('hosts.title') }}</span>
        </h2>
        <p class="text-xs text-slate-300 mt-1">
          {{ t('hosts.subtitle') }}
        </p>
      </div>
      <div class="flex items-center gap-2 flex-wrap">
        <span class="text-xs text-slate-300 bg-botex-900 border border-botex-800 rounded-lg px-2.5 py-1.5 flex items-center gap-1.5">
          <RadioIcon class="w-3.5 h-3.5" :class="healthyHostCount ? 'text-emerald-400' : 'text-slate-500'" aria-hidden="true" />
          {{ fleetCountLabel }}
        </span>
        <span class="text-xs text-slate-300 bg-botex-900 border border-botex-800 rounded-lg px-2.5 py-1.5 flex items-center gap-1.5">
          <KeyIcon class="w-3.5 h-3.5 text-amber-400" aria-hidden="true" />
          {{ swarm.activeLeasesCount }} {{ tn('hosts.pl.lease', swarm.activeLeasesCount) }}
        </span>
        <button
          type="button"
          class="min-h-[44px] lg:min-h-[32px] px-3 py-1.5 rounded-lg bg-botex-900 hover:bg-botex-800 border border-botex-700 text-xs font-medium text-slate-200 transition flex items-center space-x-1.5 focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-500/60"
          @click="refreshAll()"
        >
          <RefreshCwIcon class="w-3.5 h-3.5" :class="{ 'animate-spin': swarm.loadingHosts }" aria-hidden="true" />
          <span>{{ t('hosts.refresh') }}</span>
        </button>
      </div>
    </div>

    <!-- Global error -->
    <div
      v-if="swarm.error"
      role="alert"
      class="mb-4 p-3 rounded-xl bg-rose-950/50 border border-rose-700/60 text-xs text-rose-200 flex items-center justify-between gap-3"
    >
      <span class="font-mono break-words">{{ apiErrorMessage(swarm.error, t) }}</span>
      <button type="button" class="shrink-0 underline hover:text-white min-h-[44px] px-2" @click="refreshAll()">
        {{ t('hosts.retry') }}
      </button>
    </div>

    <!-- Loading skeleton -->
    <div v-if="swarm.loadingHosts && !groupedHosts.length" class="grid grid-cols-1 xl:grid-cols-2 gap-4" aria-busy="true">
      <div v-for="i in 2" :key="i" class="rounded-xl border border-botex-800 bg-botex-900 p-4 space-y-3">
        <div class="h-4 w-1/3 rounded bg-botex-950 animate-pulse" />
        <div class="h-3 w-1/2 rounded bg-botex-950 animate-pulse" />
        <div class="h-3 w-2/3 rounded bg-botex-950 animate-pulse" />
      </div>
    </div>

    <!-- Hosts -->
    <div v-else-if="groupedHosts.length" class="grid grid-cols-1 xl:grid-cols-2 gap-4 items-start">
      <article
        v-for="host in groupedHosts"
        :key="host.device_id"
        class="rounded-xl border border-botex-800 bg-botex-900 shadow-sm overflow-hidden"
      >
        <!-- Host header -->
        <div class="p-4 space-y-3">
          <div class="flex items-start justify-between gap-3">
            <div class="min-w-0">
              <div class="flex flex-wrap items-center gap-2">
                <h3 class="text-sm font-bold font-mono text-slate-100 break-words min-w-0">{{ host.device_id }}</h3>
                <Badge :variant="host.healthy ? 'success' : 'danger'">
                  {{ host.healthy ? t('hosts.healthy') : t('hosts.unhealthy') }}
                </Badge>
                <Badge v-if="host.can_delegate" variant="info">{{ t('hosts.delegable') }}</Badge>
              </div>
              <p v-if="host.workspace_ids.length" class="text-xs text-slate-400 mt-1 truncate">
                {{ t('hosts.workspace') }}:
                <span class="text-slate-300">{{ host.workspace_ids.join(', ') }}</span>
              </p>
            </div>
          </div>

          <dl class="flex flex-wrap gap-x-5 gap-y-1.5 text-xs text-slate-400">
            <div class="flex items-center gap-1.5">
              <dt class="uppercase tracking-wide">{{ t('hosts.seen') }}</dt>
              <dd class="text-slate-200 tabular-nums">{{ formatRelativeMs(host.last_seen_at) }}</dd>
            </div>
            <div class="flex items-center gap-1.5">
              <dt class="uppercase tracking-wide">{{ t('hosts.uptime') }}</dt>
              <dd class="text-slate-200 tabular-nums">{{ formatRelativeMs(host.connected_at) }}</dd>
            </div>
            <div v-if="host.pending_calls > 0" class="flex items-center gap-1.5">
              <dt class="uppercase tracking-wide">{{ t('hosts.pending') }}</dt>
              <dd class="text-amber-300 tabular-nums">{{ host.pending_calls }}</dd>
            </div>
            <div v-if="host.client_version" class="flex items-center gap-1.5">
              <dt class="uppercase tracking-wide">ver</dt>
              <dd class="text-slate-200 font-mono">{{ formatClientVersion(host.client_version) }}</dd>
            </div>
          </dl>

          <!-- Capability pills -->
          <div v-if="deviceCapabilityPills(host).length" class="flex flex-wrap gap-1.5">
            <template v-for="pill in deviceCapabilityPills(host)" :key="pill.label">
              <button
                v-if="pill.skillNames"
                type="button"
                class="inline-flex items-center min-h-[44px] lg:min-h-[32px] px-2 py-0.5 rounded-full text-xs tracking-wide border bg-botex-950 text-slate-300 border-botex-700 hover:border-cyan-700 transition focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-500/60"
                :aria-expanded="expandedSkillHosts.has(host.device_id)"
                @click="toggleSkillList(host.device_id)"
              >
                {{ pill.label }}
              </button>
              <span
                v-else
                class="inline-flex items-center px-2 py-0.5 rounded-full text-xs tracking-wide border"
                :class="pill.on
                  ? 'bg-emerald-950/70 text-emerald-300 border-emerald-500/40'
                  : 'bg-botex-950 text-slate-300 border-botex-700'"
                :title="pill.title"
              >
                {{ pill.label }}
              </span>
            </template>
          </div>
          <!-- Skill names reachable without hover: touch/keyboard toggle above -->
          <div
            v-if="expandedSkillHosts.has(host.device_id) && hostSkillNames(host)"
            class="mt-1.5 text-xs text-slate-300 border-l-2 border-cyan-800 pl-2"
          >
            {{ hostSkillNames(host) }}
          </div>
        </div>

        <!-- Per-host Workspaces -->
        <div class="border-t border-botex-800">
          <button
            type="button"
            :aria-expanded="expandedHosts.has(host.device_id + ':workspaces')"
            class="w-full min-h-[44px] px-4 py-2 flex items-center justify-between gap-2 text-left hover:bg-botex-800/40 transition focus:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-cyan-500/60"
            @click="toggleHostDetails(host.device_id, 'workspaces')"
          >
            <span class="flex items-center gap-2 text-xs font-semibold uppercase tracking-wider text-slate-300">
              <LayersIcon class="w-3.5 h-3.5 text-cyan-400" aria-hidden="true" />
              {{ t('hosts.workspaces.title') }}
              <span v-if="workspaceCounts(host.device_id)" class="font-normal normal-case tracking-normal text-slate-400">
                {{ workspaceCounts(host.device_id) }}
              </span>
              <RefreshCwIcon
                v-if="swarm.loadingWorkspacesHost.has(host.device_id)"
                class="w-3 h-3 animate-spin text-cyan-300"
                aria-hidden="true"
              />
            </span>
            <ChevronDownIcon
              class="w-4 h-4 text-slate-400 transition-transform"
              :class="expandedHosts.has(host.device_id + ':workspaces') ? '' : '-rotate-90'"
              aria-hidden="true"
            />
          </button>

          <div v-if="expandedHosts.has(host.device_id + ':workspaces')" class="px-4 pb-4 space-y-2">
            <div
              v-if="swarm.workspaceErrors[host.device_id]"
              role="alert"
              class="p-2.5 rounded-lg bg-rose-950/50 border border-rose-700/60 text-xs text-rose-200 font-mono"
            >
              {{ apiErrorMessage(swarm.workspaceErrors[host.device_id], t) }}
            </div>
            <div
              v-if="!swarm.loadingWorkspacesHost.has(host.device_id) && !hostWorkspaces(host.device_id).length"
              class="py-3 text-center text-xs text-slate-400"
            >
              <!-- Offline hosts cannot report inventory at all; that is different
                   operationally from a host that reported zero items. -->
              <template v-if="!host.healthy">
                {{ t('hosts.inventory.offline').replace('{time}', formatRelativeMs(host.last_seen_at)) }}
              </template>
              <template v-else>
                {{ t('hosts.workspaces.empty') }}
              </template>
            </div>
            <div
              v-for="ws in hostWorkspaces(host.device_id)"
              :key="ws.workspace_id"
              class="rounded-lg border border-botex-800 bg-botex-950 p-3 flex flex-wrap items-center justify-between gap-2"
            >
              <div class="flex items-center gap-2 min-w-0">
                <span
                  class="h-2 w-2 shrink-0 rounded-full"
                  :class="ws.connected ? 'bg-emerald-400' : 'bg-slate-500'"
                  :title="ws.connected ? t('hosts.workspaces.connected') : t('hosts.workspaces.disconnected')"
                />
                <span class="text-xs font-semibold text-slate-100 truncate">
                  {{ ws.label || ws.workspace_id }}
                </span>
                <span
                  class="text-xs font-mono text-cyan-300 bg-botex-900 border border-botex-800 rounded px-1.5 py-0.5 shrink-0"
                >
                  {{ ws.workspace_id }}
                </span>
              </div>

              <div class="flex flex-wrap items-center gap-2 shrink-0">
                <span
                  class="text-xs px-1.5 py-0.5 rounded border"
                  :class="
                    ws.connected
                      ? 'bg-emerald-950/60 text-emerald-300 border-emerald-500/40'
                      : 'bg-botex-900 text-slate-400 border-botex-800'
                  "
                >
                  {{ ws.connected ? t('hosts.workspaces.connected') : t('hosts.workspaces.disconnected') }}
                </span>
                <Badge :variant="workspaceStateVariant(ws.state)">
                  {{ workspaceStateLabel(ws.state) }}
                </Badge>
                <span v-if="ws.last_seen" class="text-xs font-mono text-slate-400">
                  {{ formatIsoAge(ws.last_seen) }}
                </span>
              </div>
            </div>
          </div>
        </div>

        <!-- Harness inventory -->
        <div class="border-t border-botex-800">
          <button
            type="button"
            :aria-expanded="expandedHosts.has(host.device_id + ':harnesses')"
            class="w-full min-h-[44px] px-4 py-2 flex items-center justify-between gap-2 text-left hover:bg-botex-800/40 transition focus:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-cyan-500/60"
            @click="toggleHostDetails(host.device_id, 'harnesses')"
          >
            <span class="flex items-center gap-2 text-xs font-semibold uppercase tracking-wider text-slate-300">
              <CpuIcon class="w-3.5 h-3.5" aria-hidden="true" />
              {{ t('hosts.harnesses.title') }}
              <span v-if="harnessCounts(host.device_id)" class="font-normal normal-case tracking-normal text-slate-400">
                {{ harnessCounts(host.device_id) }}
              </span>
              <RefreshCwIcon
                v-if="swarm.loadingHarnessHost.has(host.device_id)"
                class="w-3 h-3 animate-spin text-cyan-300"
                aria-hidden="true"
              />
            </span>
            <ChevronDownIcon
              class="w-4 h-4 text-slate-400 transition-transform"
              :class="expandedHosts.has(host.device_id + ':harnesses') ? '' : '-rotate-90'"
              aria-hidden="true"
            />
          </button>

          <div v-if="expandedHosts.has(host.device_id + ':harnesses')" class="px-4 pb-4 space-y-2">
            <div
              v-if="swarm.harnessErrors[host.device_id]"
              role="alert"
              class="p-2.5 rounded-lg bg-rose-950/50 border border-rose-700/60 text-xs text-rose-200 font-mono"
            >
              {{ apiErrorMessage(swarm.harnessErrors[host.device_id], t) }}
            </div>
            <div
              v-if="!swarm.loadingHarnessHost.has(host.device_id) && !(swarm.harnessesByHost[host.device_id] || []).length"
              class="py-3 text-center text-xs text-slate-400"
            >
              <template v-if="!host.healthy">
                {{ t('hosts.inventory.offline').replace('{time}', formatRelativeMs(host.last_seen_at)) }}
              </template>
              <template v-else>
                {{ t('hosts.harnesses.empty') }}
              </template>
            </div>
            <div
              v-for="harness in swarm.harnessesByHost[host.device_id] || []"
              :key="harness.harness_id"
              class="rounded-lg border border-botex-800 bg-botex-950 p-3 space-y-2"
            >
              <div class="flex items-center justify-between gap-2">
                <span class="flex items-center gap-2 min-w-0">
                  <span class="h-2 w-2 shrink-0 rounded-full" :class="harnessDotClass(harness.status)" :title="harnessStatusLabel(harness.status)" />
                  <span class="font-mono text-xs font-semibold text-slate-100 truncate">{{ harness.harness_id }}</span>
                </span>
                <span class="flex items-center gap-2 shrink-0">
                  <span class="text-xs font-mono text-slate-400 bg-botex-900 border border-botex-800 rounded px-1.5 py-0.5">{{ harness.transport }}</span>
                  <Badge :variant="harnessStatusVariant(harness.status)">{{ harnessStatusLabel(harness.status) }}</Badge>
                </span>
              </div>

              <!-- Per-harness limits telemetry -->
              <div class="flex flex-wrap items-center justify-between gap-2 rounded bg-botex-900/70 border border-botex-800/80 px-2.5 py-1.5 text-xs">
                <div class="flex flex-wrap items-center gap-2 min-w-0">
                  <GaugeIcon class="w-3.5 h-3.5 shrink-0 text-cyan-400" aria-hidden="true" />
                  <span class="text-slate-400">{{ t('hosts.limits.label') }}:</span>
                  <span :class="limitsValueClass(harness.limits)">
                    {{ formatHarnessLimits(harness.limits) }}
                  </span>
                </div>
                <div class="flex flex-wrap items-center gap-2 shrink-0">
                  <span v-if="harness.limits?.reset_at" class="text-xs text-slate-400">
                    {{ t('hosts.limits.resetsAt') }}:
                    <span class="text-slate-200">{{ formatResetTime(harness.limits.reset_at) }}</span>
                  </span>
                  <Badge :variant="limitsConfidenceVariant(harness.limits)">
                    {{ limitsConfidenceLabel(harness.limits) }}
                  </Badge>
                </div>
              </div>

              <div class="flex flex-wrap items-center justify-between gap-x-4 gap-y-1 text-xs text-slate-400">
                <span>
                  {{ t('hosts.last.seen') }}
                  <span :class="harnessAgeDegraded(harness) || harness.status === 'stale' || harness.status === 'offline' ? 'text-amber-300' : 'text-slate-200'">
                    {{ harnessAge(harness) }}
                  </span>
                </span>
                <span v-if="capabilityPills(harness.capabilities).length" class="flex flex-wrap gap-1.5 w-full pt-1">
                  <span
                    v-for="pill in capabilityPills(harness.capabilities)"
                    :key="pill.label"
                    class="inline-flex items-center px-1.5 py-0.5 rounded-full text-xs tracking-wide border bg-botex-900 text-slate-300 border-botex-700"
                  >
                    {{ pill.label }}
                  </span>
                </span>
              </div>
            </div>
          </div>
        </div>

        <!-- Active leases on this host -->
        <div v-if="(swarm.leasesByHost[host.device_id] || []).length" class="border-t border-botex-800 px-4 py-3 space-y-1.5">
          <div class="text-xs font-semibold uppercase tracking-wider text-slate-300 flex items-center gap-1.5">
            <KeyIcon class="w-3 h-3 text-amber-400" aria-hidden="true" />
            {{ t('hosts.active.leases') }}
          </div>
          <div
            v-for="lease in swarm.leasesByHost[host.device_id]"
            :key="lease.lease_key"
            class="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-xs font-mono"
          >
            <span class="text-slate-100">{{ lease.bot_slug }}</span>
            <span class="text-slate-400 truncate min-w-0 max-w-[220px] font-mono">
              {{ formatSafeLeaseScope(lease.scope_path) }}
            </span>
            <span class="ml-auto tabular-nums" :class="leaseCountdownClass(lease.expires_at)">{{ formatCountdown(lease.expires_at) }}</span>
          </div>
        </div>
      </article>
    </div>

    <!-- Empty state -->
    <div v-else class="rounded-xl border border-botex-800 bg-botex-900/40 p-10 text-center">
      <div class="mx-auto w-11 h-11 rounded-full bg-botex-950 border border-botex-800 flex items-center justify-center">
        <ServerIcon class="w-5 h-5 text-slate-400" aria-hidden="true" />
      </div>
      <h3 class="mt-4 text-sm font-semibold text-slate-200">
        {{ t('hosts.empty.title') }}
      </h3>
      <p class="mt-1.5 text-xs text-slate-400 max-w-sm mx-auto">
        {{
          t('hosts.empty.desc')
        }}
      </p>
    </div>

    <!-- Frozen workspaces: shown only while at least one freeze is active -->
    <div
      v-if="swarm.workspaceFreezes.length"
      class="mt-8 border-t border-rose-700/60 pt-6 space-y-4"
      :aria-label="t('hosts.freezes.title')"
    >
      <div>
        <h3 class="text-base font-bold text-slate-100 flex items-center space-x-2">
          <ShieldAlertIcon class="w-4 h-4 text-rose-400" aria-hidden="true" />
          <span>{{ t('hosts.freezes.title') }} ({{ swarm.workspaceFreezes.length }})</span>
        </h3>
        <p class="mt-1.5 text-xs text-slate-400 max-w-2xl">{{ t('hosts.freezes.desc') }}</p>
      </div>

      <div class="space-y-2">
        <article
          v-for="frz in swarm.workspaceFreezes"
          :key="frz.freeze_id"
          class="rounded-xl border border-rose-700/60 bg-rose-950/20 p-3 flex flex-wrap items-center justify-between gap-3"
          :aria-busy="swarm.unfreezingId === frz.freeze_id || undefined"
        >
          <div class="min-w-0 space-y-1">
            <p class="text-xs font-mono text-slate-100 break-words">{{ frz.workspace_ref || frz.workspace_key }}</p>
            <p class="text-xs text-slate-400 break-words">
              {{ t('hosts.freezes.reason') }}: <span class="font-mono text-rose-200">{{ frz.reason }}</span>
              <span v-if="frz.task_id"> · {{ frz.task_id }}</span>
              <span v-if="frz.created_at"> · {{ formatIsoAge(frz.created_at) }}</span>
            </p>
            <div class="flex flex-wrap gap-1.5">
              <Badge v-if="frz.exec_dirty" variant="warning">{{ t('hosts.freezes.execDirty') }}</Badge>
              <Badge v-if="frz.escalated_hitl_only" variant="danger">{{ t('hosts.freezes.hitlOnly') }}</Badge>
              <Badge v-if="frz.probe_failures > 0" variant="danger">{{ frz.probe_failures }} {{ t('hosts.freezes.probeFailures') }}</Badge>
              <Badge v-if="frz.unconfirmed_files.length" variant="default">
                {{ frz.unconfirmed_files.length }} {{ tn('hosts.pl.freezeFile', frz.unconfirmed_files.length) }}
              </Badge>
            </div>
            <details v-if="frz.unconfirmed_files.length" class="text-xs text-slate-400">
              <summary class="cursor-pointer select-none">{{ t('hosts.freezes.files') }}</summary>
              <ul class="mt-1 font-mono break-words space-y-0.5">
                <li v-for="path in frz.unconfirmed_files" :key="path">{{ path }}</li>
              </ul>
            </details>
          </div>
          <Button
            variant="danger"
            size="sm"
            :loading="swarm.unfreezingId === frz.freeze_id"
            @click="unfreezeTarget = frz"
          >
            {{ t('hosts.unfreeze') }}
          </Button>
        </article>
      </div>
    </div>

    <!-- Access tokens -->
    <div class="mt-8 border-t border-botex-800 pt-6 space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-3">
        <h3 class="text-base font-bold text-slate-100 flex items-center space-x-2">
          <KeyIcon class="w-4 h-4 text-amber-400" aria-hidden="true" />
          <span>{{ t('hosts.access.tokens') }}</span>
        </h3>
        <button
          type="button"
          class="min-h-[44px] lg:min-h-[32px] px-3 py-1.5 rounded-lg bg-botex-900 hover:bg-botex-800 border border-botex-700 text-xs font-medium text-slate-200 transition flex items-center space-x-1.5 focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-500/60"
          @click="openTokenCreate()"
        >
          {{ t('hosts.issue.token') }}
        </button>
      </div>

      <div
        v-if="swarm.tokenError"
        role="alert"
        class="p-3 rounded-xl bg-rose-950/50 border border-rose-700/60 text-xs text-rose-200 font-mono break-words"
      >
        {{ apiErrorMessage(swarm.tokenError, t) }}
      </div>

      <div v-if="swarm.edgeTokens.length" class="hidden md:block rounded-xl border border-botex-800 bg-botex-900 overflow-x-auto">
        <table class="w-full text-xs font-mono">
          <thead>
            <tr class="text-left text-xs uppercase tracking-wider text-slate-300 border-b border-botex-800">
              <th class="px-4 py-2.5">{{ t('hosts.label') }}</th>
              <th class="px-4 py-2.5">{{ t('hosts.device') }}</th>
              <th class="px-4 py-2.5">{{ t('hosts.workspace.2') }}</th>
              <th class="px-4 py-2.5">{{ t('hosts.scopes') }}</th>
              <th class="px-4 py-2.5">{{ t('hosts.issued') }}</th>
              <th class="px-4 py-2.5">{{ t('hosts.expires') }}</th>
              <th class="px-4 py-2.5">{{ t('hosts.status') }}</th>
              <th class="px-4 py-2.5 text-right">{{ t('hosts.actions') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="tok in swarm.edgeTokens" :key="tok.jti" class="border-b border-botex-800/60 last:border-0">
              <td class="px-4 py-2.5 text-slate-100">{{ tok.label || '—' }}</td>
              <td class="px-4 py-2.5 font-mono text-slate-300 break-words max-w-[160px]">{{ tok.device_id }}</td>
              <td class="px-4 py-2.5 font-mono text-slate-300 break-words max-w-[160px]">{{ tok.workspace_id }}</td>
              <td class="px-4 py-2.5 font-mono text-slate-400 max-w-[220px] truncate" :title="tok.scopes.join(', ')">
                {{ tok.scopes.join(', ') }}
              </td>
              <td class="px-4 py-2.5 text-slate-400 whitespace-nowrap">{{ formatEpoch(tok.issued_at) }}</td>
              <td class="px-4 py-2.5 whitespace-nowrap" :class="tok.revoked ? 'text-slate-600' : leaseCountdownClass(tok.expires_at)">
                {{ tok.revoked ? '—' : formatCountdown(tok.expires_at) }}
                <span v-if="!tok.revoked" class="block text-[11px] font-normal text-slate-500 whitespace-nowrap">{{ formatEpoch(tok.expires_at) }}</span>
              </td>
              <td class="px-4 py-2.5">
                <Badge :variant="tokenStatusVariant(tok)">{{ tokenStatusLabel(tok) }}</Badge>
              </td>
              <td class="px-4 py-2.5 text-right whitespace-nowrap">
                <button
                  v-if="!tok.revoked"
                  type="button"
                  class="underline text-slate-300 hover:text-white min-h-[44px] lg:min-h-[32px] px-2 py-1 inline-flex items-center"
                  @click="confirmAction = { kind: 'upgrade', token: tok }"
                >
                  {{ t('hosts.upgrade') }}
                </button>
                <button
                  v-if="!tok.revoked"
                  type="button"
                  class="underline text-rose-300 hover:text-rose-200 min-h-[44px] lg:min-h-[32px] px-2 py-1 ml-2 inline-flex items-center"
                  @click="confirmAction = { kind: 'revoke', token: tok }"
                >
                  {{ t('hosts.revoke') }}
                </button>
                <span v-if="tok.revoked" class="text-slate-600">—</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <!-- Mobile token cards: the 8-column table hides scopes and actions behind
           horizontal scroll, and scopes are the security boundary being reviewed. -->
      <div v-if="swarm.edgeTokens.length" class="md:hidden space-y-3">
        <article
          v-for="tok in swarm.edgeTokens"
          :key="tok.jti"
          class="rounded-xl border border-botex-800 bg-botex-900 p-3.5 space-y-2.5"
        >
          <div class="flex items-center justify-between gap-2">
            <span class="text-sm font-semibold text-slate-100 truncate">{{ tok.label || '—' }}</span>
            <Badge :variant="tokenStatusVariant(tok)">{{ tokenStatusLabel(tok) }}</Badge>
          </div>
          <dl class="space-y-1 text-xs">
            <div class="flex items-center gap-2">
              <dt class="uppercase tracking-wide text-slate-400 shrink-0">{{ t('hosts.device') }}</dt>
              <dd class="font-mono text-slate-200 break-words min-w-0">{{ tok.device_id }}</dd>
            </div>
            <div class="flex items-center gap-2">
              <dt class="uppercase tracking-wide text-slate-400 shrink-0">{{ t('hosts.workspace.2') }}</dt>
              <dd class="font-mono text-slate-200 break-words min-w-0">{{ tok.workspace_id }}</dd>
            </div>
            <div class="flex items-center gap-2">
              <dt class="uppercase tracking-wide text-slate-400 shrink-0">{{ t('hosts.issued') }}</dt>
              <dd class="text-slate-300">{{ formatEpoch(tok.issued_at) }}</dd>
            </div>
            <div class="flex items-center gap-2">
              <dt class="uppercase tracking-wide text-slate-400 shrink-0">{{ t('hosts.expires') }}</dt>
              <dd :class="tok.revoked ? 'text-slate-600' : leaseCountdownClass(tok.expires_at)">
                {{ tok.revoked ? '—' : formatCountdown(tok.expires_at) }}
              </dd>
            </div>
          </dl>
          <div class="flex flex-wrap gap-1.5">
            <span
              v-for="scope in tok.scopes"
              :key="scope"
              class="font-mono text-xs text-cyan-300 bg-botex-950 border border-botex-800 rounded px-1.5 py-0.5 break-words min-w-0 max-w-full"
            >
              {{ scope }}
            </span>
          </div>
          <div v-if="!tok.revoked" class="flex items-center gap-2 pt-1 border-t border-botex-800/60">
            <button
              type="button"
              class="min-h-[44px] px-3 rounded-lg bg-botex-950 border border-botex-700 text-xs font-medium text-slate-200 hover:border-sky-500/60 transition"
              @click="confirmAction = { kind: 'upgrade', token: tok }"
            >
              {{ t('hosts.upgrade') }}
            </button>
            <button
              type="button"
              class="min-h-[44px] px-3 rounded-lg bg-rose-950/60 border border-rose-700/60 text-xs font-medium text-rose-200 hover:bg-rose-900/70 transition"
              @click="confirmAction = { kind: 'revoke', token: tok }"
            >
              {{ t('hosts.revoke') }}
            </button>
          </div>
        </article>
      </div>
      <div v-else-if="!swarm.loadingTokens" class="rounded-xl border border-botex-800 bg-botex-900/40 px-4 py-3 text-xs text-slate-400">
        {{ t('hosts.tokens.empty') }}
      </div>

      <!-- Issue token -->
      <Modal
        :is-open="showTokenCreate"
        :title="t('hosts.issue.access.token')"
        max-width="sm"
        @close="showTokenCreate = false"
      >
        <div class="space-y-3 text-xs">
          <label class="block space-y-1">
            <span class="text-slate-300">{{ t('hosts.device.id') }}</span>
            <!-- Inventory suggestions via datalist: free text stays possible because
                 tokens can target devices that have not connected yet, but typing
                 opaque ids from memory is the error-prone default path. -->
            <input
              ref="deviceInput"
              v-model="tokenForm.device_id"
              type="text"
              list="token-device-options"
              :aria-invalid="!!tokenFieldErrors.device_id || undefined"
              aria-describedby="token-device-error"
              class="w-full rounded-lg bg-botex-950 border px-3 py-2 text-slate-100 font-mono focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-500/60"
              :class="tokenFieldErrors.device_id ? 'border-rose-600' : 'border-botex-800'"
            />
            <datalist id="token-device-options">
              <option v-for="h in groupedHosts" :key="h.device_id" :value="h.device_id" />
            </datalist>
            <p v-if="tokenFieldErrors.device_id" id="token-device-error" role="alert" class="text-rose-300">
              {{ tokenFieldErrors.device_id }}
            </p>
          </label>
          <label class="block space-y-1">
            <span class="text-slate-300">{{ t('hosts.workspace.id') }}</span>
            <input
              ref="workspaceInput"
              v-model="tokenForm.workspace_id"
              type="text"
              list="token-workspace-options"
              :aria-invalid="!!tokenFieldErrors.workspace_id || undefined"
              aria-describedby="token-workspace-error"
              class="w-full rounded-lg bg-botex-950 border px-3 py-2 text-slate-100 font-mono focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-500/60"
              :class="tokenFieldErrors.workspace_id ? 'border-rose-600' : 'border-botex-800'"
            />
            <datalist id="token-workspace-options">
              <option v-for="ws in workspaceOptionsForDevice" :key="ws" :value="ws" />
            </datalist>
            <p v-if="tokenFieldErrors.workspace_id" id="token-workspace-error" role="alert" class="text-rose-300">
              {{ tokenFieldErrors.workspace_id }}
            </p>
          </label>
          <label class="block space-y-1">
            <span class="text-slate-300">{{ t('hosts.label.optional') }}</span>
            <input
              v-model="tokenForm.label"
              type="text"
              class="w-full rounded-lg bg-botex-950 border border-botex-800 px-3 py-2 text-slate-100 font-mono focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-500/60"
            />
          </label>
          <fieldset class="space-y-1">
            <legend class="text-slate-300 mb-1">{{ t('hosts.scopes') }}</legend>
            <label
              v-for="scopeKey in TOKEN_SCOPE_KEYS"
              :key="scopeKey"
              class="flex items-center gap-2 text-slate-300"
            >
              <input v-model="tokenForm.scopes[scopeKey]" type="checkbox" class="accent-cyan-500" />
              <span class="font-mono break-words min-w-0">{{ scopeKey }}:{{ tokenForm.workspace_id || '<workspace>' }}</span>
            </label>
          </fieldset>
          <label class="block space-y-1">
            <span class="text-slate-300">{{ t('hosts.validity') }}</span>
            <select
              v-model.number="tokenForm.ttl_days"
              class="w-full rounded-lg bg-botex-950 border border-botex-800 px-3 py-2 text-slate-100 font-mono focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-500/60"
            >
              <option :value="1">{{ t('hosts.1.day') }}</option>
              <option :value="7">{{ t('hosts.7.days') }}</option>
              <option :value="30">{{ t('hosts.30.days') }}</option>
            </select>
          </label>
          <p v-if="tokenFormError" role="alert" class="text-rose-300">{{ apiErrorMessage(tokenFormError, t) }}</p>
        </div>
        <template #footer>
          <Button variant="secondary" size="sm" @click="showTokenCreate = false">
            {{ t('hosts.cancel') }}
          </Button>
          <Button variant="primary" size="sm" :loading="swarm.tokenBusy" @click="submitIssueToken">
            {{ t('hosts.issue') }}
          </Button>
        </template>
      </Modal>

      <!-- One-time credential display -->
      <Modal
        :is-open="!!createdToken"
        :title="t('hosts.token.issued')"
        max-width="sm"
        @close="createdToken = null"
      >
        <div class="space-y-3 text-xs">
          <p class="text-amber-300 font-semibold">
            {{ t('hosts.token.copyWarning') }}
          </p>
          <pre class="p-3 rounded-lg bg-botex-950 border border-botex-800 text-emerald-300 break-all whitespace-pre-wrap font-mono select-all">{{ createdToken }}</pre>
          <button
            type="button"
            class="min-h-[44px] lg:min-h-[32px] px-3 py-1.5 rounded-lg bg-botex-900 hover:bg-botex-800 border border-botex-700 text-xs font-medium text-slate-200 transition"
            @click="copyCreatedToken"
          >
            {{ copied ? t('hosts.copied') : t('hosts.copy') }}
          </button>
        </div>
        <template #footer>
          <Button variant="primary" size="sm" @click="createdToken = null">
            {{ t('hosts.done') }}
          </Button>
        </template>
      </Modal>

      <!-- Revoke / upgrade confirmation -->
      <ConfirmDialog
        :open="!!confirmAction"
        :title="confirmTitle"
        :body="confirmBody"
        :confirm-label="confirmLabel"
        :busy="swarm.tokenBusy"
        @confirm="confirmTokenAction"
        @close="confirmAction = null"
      />

      <!-- Manual unfreeze: bypasses sentinel verification, so it needs an explicit confirm -->
      <ConfirmDialog
        :open="!!unfreezeTarget"
        :title="t('hosts.unfreeze.title')"
        :body="unfreezeBody"
        :confirm-label="t('hosts.unfreeze')"
        :busy="swarm.unfreezingId !== null"
        @confirm="confirmUnfreeze"
        @close="unfreezeTarget = null"
      />
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onUnmounted, ref } from 'vue'
import { useSwarmStore } from '../stores/swarm'
import { apiErrorMessage } from '../api/errors'
import { useI18n } from '../i18n'
import type {
  ConnectedDeviceInfo,
  EdgeTokenInfo,
  HarnessLimits,
  HostHarnessInfo,
  HostWorkspace,
  WorkspaceFreeze
} from '../api/types'
import Badge from '../components/common/Badge.vue'
import Button from '../components/common/Button.vue'
import ConfirmDialog from '../components/common/ConfirmDialog.vue'
import Modal from '../components/common/Modal.vue'
import {
  ChevronDown as ChevronDownIcon,
  Cpu as CpuIcon,
  Gauge as GaugeIcon,
  KeyRound as KeyIcon,
  Layers as LayersIcon,
  MonitorSmartphone as MonitorSmartphoneIcon,
  Radio as RadioIcon,
  RefreshCw as RefreshCwIcon,
  Server as ServerIcon,
  ShieldAlert as ShieldAlertIcon
} from 'lucide-vue-next'

const swarm = useSwarmStore()
const { locale, t, tn, tc } = useI18n()

interface GroupedHost {
  device_id: string
  workspace_ids: string[]
  healthy: boolean
  can_delegate: boolean
  connected_at: number
  last_seen_at: number
  pending_calls: number
  client_version?: string
  sessions: ConnectedDeviceInfo[]
}

const OPAQUE_ID_RE = /^[A-Za-z0-9_-]{1,128}$/

function isOpaqueWorkspaceId(val: string): boolean {
  return OPAQUE_ID_RE.test(val)
}

const groupedHosts = computed<GroupedHost[]>(() => {
  const byHost = new Map<string, GroupedHost>()
  for (const dev of swarm.devices) {
    const existing = byHost.get(dev.device_id)
    const safeWs = dev.workspace_id && isOpaqueWorkspaceId(dev.workspace_id) ? dev.workspace_id : ''
    if (!existing) {
      byHost.set(dev.device_id, {
        device_id: dev.device_id,
        workspace_ids: safeWs ? [safeWs] : [],
        healthy: Boolean(dev.healthy),
        can_delegate: Boolean(dev.can_delegate),
        connected_at: dev.connected_at,
        last_seen_at: dev.last_seen_at,
        pending_calls: dev.pending_calls ?? 0,
        client_version: dev.client_version,
        sessions: [dev]
      })
    } else {
      if (safeWs && !existing.workspace_ids.includes(safeWs)) {
        existing.workspace_ids.push(safeWs)
      }
      existing.healthy = existing.healthy || Boolean(dev.healthy)
      existing.can_delegate = existing.can_delegate || Boolean(dev.can_delegate)
      existing.connected_at = Math.min(existing.connected_at, dev.connected_at)
      existing.last_seen_at = Math.max(existing.last_seen_at, dev.last_seen_at)
      existing.pending_calls += dev.pending_calls ?? 0
      if (!existing.client_version && dev.client_version) {
        existing.client_version = dev.client_version
      }
      existing.sessions.push(dev)
    }
  }
  // Unhealthy first: an operations console surfaces risk before healthy inventory,
  // stable within each group so the list doesn't jump around on refresh.
  return Array.from(byHost.values()).sort((a, b) => Number(a.healthy) - Number(b.healthy))
})

const healthyHostCount = computed(() => groupedHosts.value.filter((h) => h.healthy).length)

const fleetCountLabel = computed(() => {
  const total = groupedHosts.value.length
  const healthy = healthyHostCount.value
  const count = healthy === total ? `${healthy}` : `${healthy}/${total}`
  return `${count} ${t('hosts.pill.online')}`
})

const expandedHosts = ref<Set<string>>(new Set())

function toggleHostDetails(hostId: string, section: 'workspaces' | 'harnesses'): void {
  const key = `${hostId}:${section}`
  const next = new Set(expandedHosts.value)
  if (next.has(key)) {
    next.delete(key)
    expandedHosts.value = next
    return
  }
  next.add(key)
  expandedHosts.value = next
  if (section === 'workspaces' && !swarm.loadingWorkspacesHost.has(hostId)) void swarm.fetchHostWorkspaces(hostId)
  if (section === 'harnesses' && !swarm.loadingHarnessHost.has(hostId)) void swarm.fetchHostHarnesses(hostId)
}

function refreshAll(): void {
  void swarm.fetchHosts()
  void swarm.fetchLeases()
  void swarm.fetchEdgeTokens()
  void swarm.fetchWorkspaceFreezes()
  for (const key of expandedHosts.value) {
    const idx = key.lastIndexOf(':')
    if (idx <= 0) continue
    const hostId = key.slice(0, idx)
    if (key.endsWith(':workspaces')) void swarm.fetchHostWorkspaces(hostId)
    else if (key.endsWith(':harnesses')) void swarm.fetchHostHarnesses(hostId)
  }
}

function hostWorkspaces(hostId: string): HostWorkspace[] {
  return swarm.workspacesByHost[hostId] || []
}

function workspaceCounts(hostId: string): string {
  const list = swarm.workspacesByHost[hostId]
  if (!list || !list.length) return ''
  const connectedCount = list.filter((w) => w.connected).length
  return `${connectedCount}/${list.length} ${t('hosts.online')}`
}

function workspaceStateVariant(state: string): 'success' | 'warning' | 'danger' | 'default' {
  switch (state) {
    case 'enrolled':
      return 'success'
    case 'candidate':
      return 'warning'
    case 'disabled':
      return 'default'
    default:
      return 'default'
  }
}

function workspaceStateLabel(state: string): string {
  switch (state) {
    case 'enrolled':
      return t('hosts.workspaces.state.enrolled')
    case 'candidate':
      return t('hosts.workspaces.state.candidate')
    case 'disabled':
      return t('hosts.workspaces.state.disabled')
    default:
      return state
  }
}

type Pill = { label: string; on?: boolean; title?: string; skillNames?: string }

function capabilityPills(caps: Record<string, unknown>): Pill[] {
  const out: Pill[] = []
  for (const [key, value] of Object.entries(caps)) {
    if (value === true) out.push({ label: key, on: true })
    else if (typeof value === 'number') out.push({ label: `${key}: ${value}` })
    else if (typeof value === 'string' && value && value.length <= 18 && !value.includes('/') && !value.includes('\\')) {
      out.push({ label: `${key}: ${value}` })
    }
  }
  return out.slice(0, 8)
}

function deviceCapabilityPills(host: GroupedHost): Pill[] {
  const pills: Pill[] = []
  const anyExec = host.sessions.some((s) => s.capabilities?.allow_exec)
  const anyDestructive = host.sessions.some((s) => s.capabilities?.allow_destructive)
  const anySpawn = host.sessions.some((s) => s.capabilities?.harness_spawn)
  if (anyExec) pills.push({ label: t('hosts.exec'), on: true })
  if (anySpawn) pills.push({ label: t('hosts.spawn'), on: true })
  if (anyDestructive) pills.push({ label: t('hosts.destructive'), on: true })

  const skillSet = new Map<string, string>()
  for (const s of host.sessions) {
    const delegation = s.capabilities?.delegation
    if (delegation?.enabled) {
      for (const sk of delegation.skills || []) skillSet.set(sk.name, sk.name)
    }
  }
  if (skillSet.size > 0 || host.sessions.some((s) => s.capabilities?.delegation?.enabled)) {
    const names = Array.from(skillSet.keys()).join(', ')
    pills.push({
      label: `${t('hosts.pill.delegation')}: ${skillSet.size} ${tn('hosts.pl.skill', skillSet.size)}`,
      title: names || undefined,
      skillNames: names || undefined
    })
  }
  const repCaps = host.sessions[0]?.capabilities
  if (Array.isArray(repCaps?.allowed_tools) && repCaps.allowed_tools.length) {
    pills.push({ label: `${repCaps.allowed_tools.length} ${tn('hosts.pl.tool', repCaps.allowed_tools.length)}` })
  }
  if (typeof repCaps?.max_output_bytes === 'number' && repCaps.max_output_bytes > 0) {
    pills.push({ label: `${(repCaps.max_output_bytes / 1024).toFixed(0)} KiB out` })
  }
  return pills.slice(0, 8)
}

// Unknown status values fall through to the raw backend string deliberately -
// better a visible untranslated enum than a silently wrong state.
function harnessStatusLabel(status: string): string {
  const key = `hosts.harness.status.${status}`
  const translated = t(key)
  return translated === key ? status : translated
}

function harnessStatusVariant(status: string): 'success' | 'warning' | 'danger' | 'default' {
  switch (status) {
    case 'online':
      return 'success'
    case 'degraded':
      return 'warning'
    case 'offline':
      return 'danger'
    default:
      return 'default'
  }
}

function harnessDotClass(status: string): string {
  switch (status) {
    case 'online':
      return 'bg-emerald-400'
    case 'degraded':
      return 'bg-amber-400'
    case 'offline':
      return 'bg-rose-400'
    default:
      return 'bg-slate-500'
  }
}

function harnessCounts(hostId: string): string {
  const list = swarm.harnessesByHost[hostId]
  if (!list || !list.length) return ''
  const counts = new Map<string, number>()
  for (const h of list) counts.set(h.status, (counts.get(h.status) || 0) + 1)
  return [...counts.entries()].map(([s, n]) => `${n} ${harnessStatusLabel(s)}`).join(' · ')
}

// Strip the boilerplate product prefix so version+platform survive in narrow rows.
function formatClientVersion(raw: string): string {
  return raw.replace(/^botex-edge\//i, '')
}

function formatMetricNum(val: number): string {
  const loc = locale.value === 'pl' ? 'pl-PL' : 'en-US'
  return Number.isInteger(val) ? val.toLocaleString(loc) : val.toLocaleString(loc, { maximumFractionDigits: 2 })
}

function formatUnitSuffix(unit?: string): string {
  if (!unit || unit === 'unknown') return ''
  return ` ${unit}`
}

function formatHarnessLimits(limits?: HarnessLimits): string {
  if (!limits) return t('hosts.limits.unavailable')
  const hasRemaining = typeof limits.remaining === 'number' && Number.isFinite(limits.remaining)
  const hasLimit = typeof limits.limit === 'number' && Number.isFinite(limits.limit)
  const hasUsed = typeof limits.used === 'number' && Number.isFinite(limits.used)

  if (hasRemaining && hasLimit) {
    return `${formatMetricNum(limits.remaining!)} / ${formatMetricNum(limits.limit!)}${formatUnitSuffix(limits.unit)}`
  }
  if (hasUsed && hasLimit) {
    const rem = Math.max(0, limits.limit! - limits.used!)
    return `${formatMetricNum(rem)} / ${formatMetricNum(limits.limit!)}${formatUnitSuffix(limits.unit)}`
  }
  if (hasRemaining) {
    return `${formatMetricNum(limits.remaining!)}${formatUnitSuffix(limits.unit)}`
  }
  if (hasUsed) {
    return `${formatMetricNum(limits.used!)}${formatUnitSuffix(limits.unit)}`
  }
  return t('hosts.limits.unavailable')
}

function limitsValueClass(limits?: HarnessLimits): string {
  if (!limits || (limits.confidence || 'unknown') === 'unknown') return 'text-slate-400'
  if (typeof limits.remaining === 'number' && limits.remaining <= 0 && typeof limits.limit === 'number' && limits.limit > 0) {
    return 'text-rose-300 font-semibold'
  }
  if (
    typeof limits.remaining === 'number' &&
    typeof limits.limit === 'number' &&
    limits.limit > 0 &&
    limits.remaining / limits.limit <= 0.15
  ) {
    return 'text-amber-300'
  }
  return 'text-slate-100'
}

function limitsConfidenceVariant(limits?: HarnessLimits): 'success' | 'info' | 'warning' | 'default' {
  const conf = (limits?.confidence || 'unknown').toLowerCase()
  switch (conf) {
    case 'exact':
      return 'success'
    case 'estimated':
      return 'info'
    default:
      return 'default'
  }
}

function limitsConfidenceLabel(limits?: HarnessLimits): string {
  const conf = (limits?.confidence || 'unknown').toLowerCase()
  switch (conf) {
    case 'exact':
      return t('hosts.limits.confidence.exact')
    case 'estimated':
      return t('hosts.limits.confidence.estimated')
    default:
      return t('hosts.limits.confidence.unknown')
  }
}

function formatResetTime(resetAt: string): string {
  const parsed = Date.parse(resetAt)
  if (Number.isNaN(parsed)) return resetAt
  const diffS = Math.round((parsed - now.value) / 1000)
  if (diffS <= 0) return t('hosts.now')
  if (diffS < 60) return `${diffS}s`
  if (diffS < 3600) return `${Math.floor(diffS / 60)}m`
  if (diffS < 86400) return `${Math.floor(diffS / 3600)}h`
  return new Date(parsed).toLocaleDateString()
}

function formatSafeLeaseScope(rawScope: string): string {
  const clean = (rawScope || '').trim()
  if (!clean) return t('hosts.lease.scopedWorkspace')
  if (clean.startsWith('edge://')) {
    const rest = clean.slice('edge://'.length)
    const parts = rest.split('/').filter(Boolean)
    if (parts.length === 2 && isOpaqueWorkspaceId(parts[0]) && isOpaqueWorkspaceId(parts[1])) {
      // Lease rows render inside the host card, so the device half is implied;
      // the workspace id alone is the differentiating token.
      return parts[1]
    }
    return t('hosts.lease.scopedWorkspace')
  }
  if (isOpaqueWorkspaceId(clean)) return clean
  return t('hosts.lease.scopedWorkspace')
}

// True when the age could not be computed and the raw backend string is shown -
// degraded data must not look identical to good data.
function harnessAgeDegraded(harness: HostHarnessInfo): boolean {
  return typeof harness.age_s !== 'number' && Number.isNaN(Date.parse(harness.last_seen))
}

function harnessAge(harness: HostHarnessInfo): string {
  const ageS =
    typeof harness.age_s === 'number'
      ? harness.age_s
      : Number.isNaN(Date.parse(harness.last_seen))
        ? null
        : (now.value - Date.parse(harness.last_seen)) / 1000
  if (ageS === null) return harness.last_seen
  if (ageS < 60) return tc('hosts.time.secAgo', Math.max(0, Math.floor(ageS)))
  if (ageS < 3600) return tc('hosts.time.minAgo', Math.floor(ageS / 60))
  if (ageS < 86400) return tc('hosts.time.hourAgo', Math.floor(ageS / 3600))
  return tc('hosts.time.dayAgo', Math.floor(ageS / 86400))
}

function formatIsoAge(iso: string): string {
  const parsed = Date.parse(iso)
  if (Number.isNaN(parsed)) return ''
  return formatRelativeMs(parsed)
}

// --- Time formatting --------------------------------------------------------
const now = ref(Date.now())
let tickTimer: ReturnType<typeof setTimeout> | null = null

function anySubMinuteCountdown(): boolean {
  const nowS = now.value / 1000
  const threshold = nowS + 60
  for (const leases of Object.values(swarm.leasesByHost)) {
    if ((leases || []).some((l) => l.expires_at > nowS && l.expires_at < threshold)) return true
  }
  return swarm.edgeTokens.some((tok) => !tok.revoked && tok.expires_at > nowS && tok.expires_at < threshold)
}

// 30s baseline tick, accelerating to 1s only while any visible countdown is
// sub-minute - otherwise second-precision displays freeze mid-minute.
function scheduleTick() {
  tickTimer = setTimeout(
    () => {
      now.value = Date.now()
      scheduleTick()
    },
    anySubMinuteCountdown() ? 1000 : 30000
  )
}
scheduleTick()
onUnmounted(() => {
  if (tickTimer) clearTimeout(tickTimer)
})

function formatRelativeMs(ts: number): string {
  if (!Number.isFinite(ts) || ts <= 0) return '—'
  const diffS = Math.max(0, (now.value - ts) / 1000)
  if (diffS < 60) return t('hosts.just.now')
  if (diffS < 3600) return tc('hosts.time.minAgo', Math.floor(diffS / 60))
  if (diffS < 86400) return tc('hosts.time.hourAgo', Math.floor(diffS / 3600))
  return tc('hosts.time.dayAgo', Math.floor(diffS / 86400))
}

function formatCountdown(expiresAt: number): string {
  const diffS = expiresAt - now.value / 1000
  if (diffS <= 0) return t('hosts.countdown.expired')
  if (diffS < 60) return `${Math.ceil(diffS)}s`
  if (diffS < 3600) return `${Math.floor(diffS / 60)}m`
  if (diffS < 86400) return `${Math.floor(diffS / 3600)}h`
  return `${Math.floor(diffS / 86400)}d`
}

function leaseCountdownClass(expiresAt: number): string {
  const diffS = expiresAt - now.value / 1000
  if (diffS <= 0) return 'text-rose-300'
  if (diffS < 300) return 'text-amber-300'
  return 'text-emerald-300'
}

// Delegation skill names are otherwise hover-only; toggle state per host.
const expandedSkillHosts = ref<Set<string>>(new Set())
function toggleSkillList(deviceId: string) {
  const next = new Set(expandedSkillHosts.value)
  if (next.has(deviceId)) next.delete(deviceId)
  else next.add(deviceId)
  expandedSkillHosts.value = next
}
function hostSkillNames(host: GroupedHost): string {
  const names = new Set<string>()
  for (const s of host.sessions) {
    const d = s.capabilities?.delegation
    if (d?.enabled) for (const sk of d.skills || []) names.add(sk.name)
  }
  return Array.from(names).join(', ')
}

// --- Access tokens ----------------------------------------------------------

const TOKEN_SCOPE_KEYS = ['task_pull', 'result_push', 'delegate_local'] as const

const showTokenCreate = ref(false)
const createdToken = ref<string | null>(null)
const copied = ref(false)
const confirmAction = ref<{ kind: 'revoke' | 'upgrade'; token: EdgeTokenInfo } | null>(null)
const tokenFormError = ref<string | null>(null)
const tokenForm = ref({
  device_id: '',
  workspace_id: '',
  label: '',
  scopes: { task_pull: true, result_push: true, delegate_local: false } as Record<string, boolean>,
  ttl_days: 30
})

const confirmTitle = computed(() => {
  const kind = confirmAction.value?.kind
  if (kind === 'revoke') return t('hosts.revoke.access.token')
  return t('hosts.upgrade.access.token')
})

const confirmBody = computed(() => {
  const kind = confirmAction.value?.kind
  if (kind === 'revoke') {
    return t('hosts.token.revokeBody')
  }
  return t('hosts.token.upgradeBody')
})

const confirmLabel = computed(() =>
  confirmAction.value?.kind === 'revoke' ? t('hosts.revoke') : t('hosts.upgrade')
)

function openTokenCreate(): void {
  tokenFormError.value = null
  tokenFieldErrors.value = {}
  showTokenCreate.value = true
}

// Field-attached validation: errors render next to their input with
// aria-describedby, and focus moves to the first invalid control.
const deviceInput = ref<HTMLInputElement | null>(null)
const workspaceInput = ref<HTMLInputElement | null>(null)
const tokenFieldErrors = ref<{ device_id?: string; workspace_id?: string }>({})

const workspaceOptionsForDevice = computed(() => {
  const device = tokenForm.value.device_id.trim()
  const host = groupedHosts.value.find((h) => h.device_id === device)
  return host ? host.workspace_ids : []
})

function buildTokenBody(): {
  device_id: string
  workspace_id: string
  scopes: string[] | undefined
  ttl_s: number
  label: string
} | null {
  const device = tokenForm.value.device_id.trim()
  const ws = tokenForm.value.workspace_id.trim()
  const idHint = t('hosts.token.idHint')
  tokenFieldErrors.value = {}
  tokenFormError.value = null
  let firstInvalid: HTMLInputElement | null = null
  if (!device || !isOpaqueWorkspaceId(device)) {
    tokenFieldErrors.value.device_id = `${t('hosts.token.invalidDevice')} ${idHint}`
    firstInvalid = deviceInput.value
  }
  if (!ws || !isOpaqueWorkspaceId(ws)) {
    tokenFieldErrors.value.workspace_id = `${t('hosts.token.invalidWorkspace')} ${idHint}`
    if (!firstInvalid) firstInvalid = workspaceInput.value
  }
  if (firstInvalid) {
    firstInvalid.focus()
    return null
  }
  const scopes = TOKEN_SCOPE_KEYS.filter((k) => tokenForm.value.scopes[k]).map((k) => `${k}:${ws}`)
  return {
    device_id: device,
    workspace_id: ws,
    scopes: scopes.length ? scopes : undefined,
    ttl_s: tokenForm.value.ttl_days * 24 * 3600,
    label: tokenForm.value.label.trim()
  }
}

async function submitIssueToken(): Promise<void> {
  const body = buildTokenBody()
  if (!body) return
  const res = await swarm.issueEdgeToken(body)
  if (res) {
    showTokenCreate.value = false
    createdToken.value = res.raw
    copied.value = false
  }
}

async function confirmTokenAction(): Promise<void> {
  const target = confirmAction.value
  if (!target) return
  if (target.kind === 'revoke') {
    const ok = await swarm.revokeEdgeToken(target.token.jti)
    if (ok) confirmAction.value = null
    return
  }
  const res = await swarm.upgradeEdgeToken({
    device_id: target.token.device_id,
    workspace_id: target.token.workspace_id,
    replace_jti: target.token.jti,
    label: target.token.label || 'Workstation'
  })
  if (res) {
    confirmAction.value = null
    createdToken.value = res.raw
    copied.value = false
  }
}

// --- Frozen workspaces ------------------------------------------------------

const unfreezeTarget = ref<WorkspaceFreeze | null>(null)

const unfreezeBody = computed(() =>
  t('hosts.unfreeze.body').replace(
    '{workspace}',
    unfreezeTarget.value?.workspace_ref || unfreezeTarget.value?.workspace_key || ''
  )
)

async function confirmUnfreeze(): Promise<void> {
  const target = unfreezeTarget.value
  if (!target) return
  const res = await swarm.unfreezeWorkspace(target.freeze_id)
  if (res.ok) unfreezeTarget.value = null
}

async function copyCreatedToken(): Promise<void> {
  if (!createdToken.value) return
  try {
    await navigator.clipboard.writeText(createdToken.value)
    copied.value = true
  } catch {
    // clipboard unavailable — the value stays selectable in the <pre> block
  }
}

function formatEpoch(epochS: number): string {
  const ms = epochS * 1000
  if (!Number.isFinite(ms) || ms <= 0) return '—'
  return new Date(ms).toLocaleString(locale.value === 'pl' ? 'pl-PL' : 'en-US', {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit'
  })
}

function tokenStatusVariant(tok: EdgeTokenInfo): 'success' | 'warning' | 'danger' | 'default' {
  if (tok.revoked) return 'danger'
  return tok.expires_at * 1000 > now.value ? 'success' : 'warning'
}

function tokenStatusLabel(tok: EdgeTokenInfo): string {
  if (tok.revoked) return t('hosts.revoked')
  return tok.expires_at * 1000 > now.value ? t('hosts.active') : t('hosts.expired')
}

// Initial load
void swarm.fetchHosts()
void swarm.fetchLeases()
void swarm.fetchEdgeTokens()
</script>
