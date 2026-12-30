<template>
  <div class="h-full flex flex-col bg-botex-950 min-h-0">
    <!-- View header -->
    <header
      class="shrink-0 border-b border-botex-800 px-4 sm:px-6 py-3 flex-wrap items-center justify-between gap-x-4 gap-y-2"
      :class="swarm.selectedChannelId ? 'hidden lg:flex' : 'flex'"
    >
      <div class="min-w-0">
        <h2 class="text-xl font-bold text-slate-100 flex items-center space-x-2">
          <HashIcon class="w-5 h-5 text-sky-400" aria-hidden="true" />
          <span>{{ t('channels.title') }}</span>
        </h2>
        <p class="text-xs text-slate-300 mt-1">{{ t('channels.subtitle') }}</p>
      </div>
      <div class="flex items-center gap-2 shrink-0">
        <span
          class="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full border text-xs font-mono uppercase tracking-wide"
          :class="realtimePillClass"
          role="status"
        >
          <span class="w-1.5 h-1.5 rounded-full shrink-0" :class="realtimeDotClass" aria-hidden="true" />
          {{ t(realtimeLabelKey) }}
        </span>
        <button
          type="button"
          class="min-h-[44px] lg:min-h-[32px] px-3 py-1.5 rounded-lg bg-botex-900 hover:bg-botex-800 border border-botex-700 text-xs font-medium text-slate-200 transition flex items-center space-x-1.5 focus:outline-none focus-visible:ring-2 focus-visible:ring-sky-500/60"
          @click="reload()"
        >
          <RefreshCwIcon class="w-3.5 h-3.5" :class="{ 'animate-spin': swarm.loadingChannels }" aria-hidden="true" />
          <span class="hidden sm:inline">{{ t('channels.refresh') }}</span>
        </button>
        <Button variant="primary" size="sm" @click="openCreate()">
          <PlusIcon class="w-3.5 h-3.5 mr-1.5" aria-hidden="true" />
          {{ t('channels.new') }}
        </Button>
      </div>
    </header>

    <!-- Channel feed error -->
    <div
      v-if="swarm.channelError"
      role="alert"
      class="shrink-0 mx-4 sm:mx-6 mt-3 p-3 rounded-xl bg-rose-950/50 border border-rose-700/60 text-xs text-rose-200 flex items-center justify-between gap-3"
    >
      <span class="font-mono truncate">{{ apiErrorMessage(swarm.channelError, t) }}</span>
      <button type="button" class="shrink-0 underline hover:text-white min-h-[44px] px-2" @click="reload()">
        {{ t('channels.retry') }}
      </button>
    </div>

    <!-- Split pane: channel list + message stream -->
    <div class="flex-1 min-h-0 flex">
      <!-- Channel list -->
      <aside
        :class="[
          swarm.selectedChannelId ? 'hidden lg:flex' : 'flex',
          'flex-col min-h-0 min-w-0 flex-1 lg:flex-none lg:w-[340px] bg-botex-900/50 border-b lg:border-b-0 lg:border-r border-botex-800'
        ]"
      >
        <div class="shrink-0 px-3 py-2.5 border-b border-botex-800 flex items-center justify-between gap-2">
          <span class="text-xs font-semibold uppercase tracking-wider font-mono text-slate-300">
            {{ t('channels.list.title') }}
          </span>
          <span class="text-xs text-slate-400 font-mono">{{ swarm.channels.length }}</span>
        </div>

        <ul v-if="swarm.channels.length" class="flex-1 min-h-0 overflow-y-auto divide-y divide-botex-800">
          <li v-for="ch in swarm.sortedChannels" :key="ch.channel_id">
            <button
              type="button"
              :aria-current="swarm.selectedChannelId === ch.channel_id ? 'true' : undefined"
              class="w-full text-left px-3 py-2.5 min-h-[44px] transition focus:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-sky-500/60"
              :class="swarm.selectedChannelId === ch.channel_id ? 'bg-sky-950/40' : 'hover:bg-botex-800/40'"
              @click="openChannel(ch.channel_id)"
            >
              <span class="flex items-center justify-between gap-2">
                <span class="min-w-0 flex items-center gap-1.5">
                  <HashIcon
                    class="w-3.5 h-3.5 shrink-0"
                    :class="swarm.selectedChannelId === ch.channel_id ? 'text-sky-300' : 'text-slate-400'"
                    aria-hidden="true"
                  />
                  <span
                    class="font-mono text-xs font-semibold truncate"
                    :class="swarm.selectedChannelId === ch.channel_id ? 'text-sky-100' : 'text-slate-100'"
                  >{{ ch.name }}</span>
                </span>
                <span class="text-xs font-mono text-slate-400 shrink-0">{{ formatRelative(ch.updated_at) }}</span>
              </span>
              <span v-if="ch.topic" class="block text-xs text-slate-400 truncate mt-0.5 pl-5">{{ ch.topic }}</span>
              <span class="mt-1.5 pl-5 flex items-center gap-1.5 flex-wrap">
                <Badge v-if="isClosed(ch)" variant="default">{{ t('channels.status.closed') }}</Badge>
                <Badge :variant="isClosed(ch) ? 'default' : (ch.acl_mode === 'open' ? 'success' : 'info')">{{ aclLabel(ch.acl_mode) }}</Badge>
                <span
                  v-for="p in ch.participants.slice(0, 3)"
                  :key="p"
                  class="text-xs font-mono text-slate-300 bg-botex-950 border border-botex-800 rounded px-1.5 py-0.5 max-w-[110px] truncate"
                >{{ p }}</span>
                <span v-if="ch.participants.length > 3" class="text-xs font-mono text-slate-400">
                  +{{ ch.participants.length - 3 }}
                </span>
              </span>
            </button>
          </li>
        </ul>

        <div v-else-if="swarm.loadingChannels" class="p-3 space-y-2" aria-busy="true">
          <div v-for="i in 4" :key="i" class="h-14 rounded-lg bg-botex-950 border border-botex-800 animate-pulse" />
        </div>

        <div v-else class="flex-1 flex flex-col items-center justify-center text-center p-6 gap-3">
          <div class="w-11 h-11 rounded-full bg-botex-950 border border-botex-800 flex items-center justify-center">
            <HashIcon class="w-5 h-5 text-slate-400" aria-hidden="true" />
          </div>
          <p class="text-xs text-slate-400 max-w-[230px]">{{ t('channels.list.empty') }}</p>
          <Button variant="secondary" size="sm" @click="openCreate()">
            <PlusIcon class="w-3.5 h-3.5 mr-1.5" aria-hidden="true" />
            {{ t('channels.new') }}
          </Button>
        </div>
      </aside>

      <!-- Message stream -->
      <section
        :class="[
          swarm.selectedChannelId ? 'flex' : 'hidden lg:flex',
          'flex-col flex-1 min-w-0 min-h-0'
        ]"
      >
        <!-- Nothing selected (desktop) -->
        <div v-if="!swarm.selectedChannel" class="flex-1 flex flex-col items-center justify-center text-center p-6 gap-3">
          <div class="w-11 h-11 rounded-full bg-botex-950 border border-botex-800 flex items-center justify-center">
            <HashIcon class="w-5 h-5 text-slate-400" aria-hidden="true" />
          </div>
          <h3 class="text-sm font-semibold text-slate-200">{{ t('channels.noSelection.title') }}</h3>
          <p class="text-xs text-slate-400 max-w-sm">{{ t('channels.noSelection.subtitle') }}</p>
        </div>

        <template v-else>
          <!-- Channel header -->
          <div class="shrink-0 border-b border-botex-800 bg-botex-900/50 px-2.5 sm:px-4 py-1.5 sm:py-2.5 space-y-1">
            <div class="flex items-center gap-1.5 min-w-0">
              <button
                type="button"
                class="lg:hidden -ml-1 min-h-[44px] min-w-[44px] rounded-lg p-2 text-slate-300 hover:text-white hover:bg-botex-800 transition flex items-center justify-center shrink-0"
                :aria-label="t('channels.back')"
                :title="t('channels.back')"
                @click="swarm.selectChannel(null)"
              >
                <ArrowLeftIcon class="w-4 h-4" aria-hidden="true" />
              </button>
              <HashIcon class="w-4 h-4 text-sky-400 shrink-0 hidden sm:block" aria-hidden="true" />
              <h3 class="text-sm sm:text-base font-bold font-mono text-slate-100 truncate min-w-0 flex-1">{{ swarm.selectedChannel.name }}</h3>
              <div class="hidden lg:contents">
                <Badge v-if="isClosed(swarm.selectedChannel)" variant="default" class="shrink-0">
                  {{ t('channels.status.closed') }}
                </Badge>
                <span
                  v-if="isClosed(swarm.selectedChannel) && swarm.selectedChannel.memory_id"
                  class="inline-flex items-center gap-1 text-xs font-mono text-emerald-300 bg-emerald-950/60 border border-emerald-500/30 rounded px-1.5 py-0.5 shrink-0 max-w-[150px]"
                  :title="`${t('channels.finalize.memoryLinked')}: ${swarm.selectedChannel.memory_id}`"
                >
                  <BookmarkCheckIcon class="w-3 h-3 shrink-0" aria-hidden="true" />
                  <span class="truncate">{{ swarm.selectedChannel.memory_id }}</span>
                </span>
                <Badge :variant="isClosed(swarm.selectedChannel) ? 'default' : (swarm.selectedChannel.acl_mode === 'open' ? 'success' : 'info')" class="shrink-0">
                  {{ aclLabel(swarm.selectedChannel.acl_mode) }}
                </Badge>
              </div>
              <button
                v-if="!isClosed(swarm.selectedChannel)"
                type="button"
                class="min-h-[44px] lg:min-h-[36px] px-2.5 py-1 rounded-lg bg-amber-950/50 hover:bg-amber-900/60 border border-amber-500/40 text-xs font-medium text-amber-200 transition flex items-center gap-1.5 shrink-0 disabled:opacity-50 focus:outline-none focus-visible:ring-2 focus-visible:ring-amber-400/60"
                :disabled="isFinalizingSelected"
                :aria-label="isFinalizingSelected ? t('channels.finalize.busy') : t('channels.finalize.button')"
                :title="isFinalizingSelected ? t('channels.finalize.busy') : t('channels.finalize.button')"
                @click="openFinalizeConfirm()"
              >
                <Loader2Icon v-if="isFinalizingSelected" class="w-3.5 h-3.5 animate-spin shrink-0" aria-hidden="true" />
                <CheckCircle2Icon v-else class="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
                <span class="hidden sm:inline">{{ isFinalizingSelected ? t('channels.finalize.busy') : t('channels.finalize.button') }}</span>
              </button>
              <button
                type="button"
                class="lg:hidden min-h-[44px] px-2 py-1 rounded-lg bg-botex-950 border border-botex-700 text-xs font-mono text-slate-200 flex items-center gap-1 shrink-0 focus:outline-none focus-visible:ring-2 focus-visible:ring-sky-500/60"
                :aria-expanded="showMobileDetails"
                :aria-label="t('channels.details.toggle')"
                :title="t('channels.details.toggle')"
                @click="showMobileDetails = !showMobileDetails"
              >
                <UsersIcon class="w-3.5 h-3.5 text-sky-400" aria-hidden="true" />
                <span>{{ swarm.selectedChannel.participants.length }}</span>
                <ChevronDownIcon class="w-3.5 h-3.5 transition-transform" :class="{ 'rotate-180': showMobileDetails }" aria-hidden="true" />
              </button>
              <button
                type="button"
                class="lg:hidden min-h-[44px] min-w-[44px] rounded-lg text-slate-300 hover:text-white hover:bg-botex-800 transition flex items-center justify-center shrink-0 relative focus:outline-none focus-visible:ring-2 focus-visible:ring-sky-500/60"
                :aria-label="t('channels.refresh')"
                :title="t('channels.refresh')"
                @click="reload()"
              >
                <span class="absolute top-2 right-2 w-1.5 h-1.5 rounded-full" :class="realtimeDotClass" aria-hidden="true" />
                <RefreshCwIcon class="w-4 h-4" :class="{ 'animate-spin': swarm.loadingChannels }" aria-hidden="true" />
              </button>
              <span class="hidden lg:inline ml-auto text-xs font-mono text-slate-400 shrink-0">
                {{ formatRelative(swarm.selectedChannel.updated_at) }}
              </span>
            </div>
            <div class="flex lg:hidden flex-wrap items-center gap-1.5 pl-0.5">
              <Badge v-if="isClosed(swarm.selectedChannel)" variant="default">
                {{ t('channels.status.closed') }}
              </Badge>
              <span
                v-if="isClosed(swarm.selectedChannel) && swarm.selectedChannel.memory_id"
                class="inline-flex items-center gap-1 text-xs font-mono text-emerald-300 bg-emerald-950/60 border border-emerald-500/30 rounded px-1.5 py-0.5 max-w-[150px]"
                :title="`${t('channels.finalize.memoryLinked')}: ${swarm.selectedChannel.memory_id}`"
              >
                <BookmarkCheckIcon class="w-3 h-3 shrink-0" aria-hidden="true" />
                <span class="truncate">{{ swarm.selectedChannel.memory_id }}</span>
              </span>
              <Badge :variant="isClosed(swarm.selectedChannel) ? 'default' : (swarm.selectedChannel.acl_mode === 'open' ? 'success' : 'info')">
                {{ aclLabel(swarm.selectedChannel.acl_mode) }}
              </Badge>
            </div>
            <div
              v-if="finalizeError"
              role="alert"
              class="p-2 rounded-lg bg-rose-950/50 border border-rose-700/60 text-xs text-rose-200 flex items-center justify-between gap-2"
            >
              <span class="font-mono break-words">{{ apiErrorMessage(finalizeError, t) }}</span>
              <button type="button" class="shrink-0 underline hover:text-white min-h-[44px] lg:min-h-[32px] px-1.5" @click="finalizeError = null">
                {{ t('channels.dismiss') }}
              </button>
            </div>
            <div :class="showMobileDetails ? 'block' : 'hidden lg:block'" class="space-y-1.5 pt-1">
              <div v-if="swarm.selectedChannel.topic" class="flex items-start justify-between gap-2">
                <p class="text-xs text-slate-400 break-words lg:truncate pl-0.5 min-w-0">
                  {{ swarm.selectedChannel.topic }}
                </p>
                <span class="lg:hidden text-[11px] font-mono text-slate-400 shrink-0">
                  {{ formatRelative(swarm.selectedChannel.updated_at) }}
                </span>
              </div>
              <span v-else class="lg:hidden block text-[11px] font-mono text-slate-400 pl-0.5">
                {{ formatRelative(swarm.selectedChannel.updated_at) }}
              </span>
              <div class="flex items-center gap-1.5 flex-wrap">
                <span class="text-xs uppercase tracking-wider font-mono text-slate-400">
                  {{ t('channels.participants') }}:
                </span>
                <span
                  v-for="p in swarm.selectedChannel.participants"
                  :key="p"
                  class="inline-flex items-center gap-1.5 text-xs font-mono border rounded px-1.5 py-0.5 max-w-[160px]"
                  :class="participantStyle(p).chipClass"
                >
                  <span class="w-1.5 h-1.5 rounded-full shrink-0" :class="participantStyle(p).dotClass" aria-hidden="true" />
                  <span class="truncate">{{ p }}</span>
                </span>
                <span v-if="!swarm.selectedChannel.participants.length" class="text-xs font-mono text-slate-500">
                  {{ t('channels.participants.none') }}
                </span>
              </div>
            </div>
          </div>

          <!-- Live Arena Banner -->
          <div
            v-if="selectedArena"
            class="shrink-0 border-b border-botex-800 bg-botex-900/70 px-3 sm:px-4 py-2 space-y-1.5"
            role="region"
            :aria-label="t('channels.arena.label')"
          >
            <div class="flex flex-wrap items-center gap-2">
              <span class="inline-flex items-center gap-1.5 text-xs font-mono font-semibold uppercase tracking-wide text-slate-300">
                <span
                  v-if="selectedArena.status === 'running'"
                  class="w-1.5 h-1.5 rounded-full bg-cyan-400 animate-pulse shrink-0"
                  aria-hidden="true"
                />
                {{ t('channels.arena.label') }}
              </span>
              <Badge :variant="arenaBadgeVariant(selectedArena.status)">
                {{ t(arenaStatusKey(selectedArena.status)) }}
              </Badge>
              <span class="text-xs font-mono tabular-nums text-slate-200">
                {{ t('channels.arena.round').replace('{current}', String(displayArenaRound)).replace('{max}', String(selectedArena.max_rounds)) }}
              </span>
              <span class="text-xs font-mono tabular-nums text-slate-400">
                {{ t('channels.arena.budget').replace('{spent}', Number(selectedArena.spent_usd || 0).toFixed(2)).replace('{budget}', Number(selectedArena.budget_usd || 0).toFixed(2)) }}
              </span>
              <div class="ml-auto flex items-center gap-1.5">
                <button
                  v-if="canExtendArena"
                  type="button"
                  class="min-h-[44px] lg:min-h-[32px] px-2.5 py-1 rounded-lg bg-botex-800 hover:bg-botex-700 border border-botex-700 text-xs font-medium text-slate-200 transition disabled:opacity-50 focus:outline-none focus-visible:ring-2 focus-visible:ring-sky-500/60"
                  :disabled="isArenaBusy"
                  @click="onExtendArena()"
                >
                  {{ arenaAction === 'extend' ? t('channels.arena.extending') : t('channels.arena.extend') }}
                </button>
                <button
                  v-if="selectedArena.status === 'running'"
                  type="button"
                  class="min-h-[44px] lg:min-h-[32px] px-2.5 py-1 rounded-lg bg-rose-950/60 hover:bg-rose-900/70 border border-rose-500/40 text-xs font-medium text-rose-200 transition disabled:opacity-50 focus:outline-none focus-visible:ring-2 focus-visible:ring-rose-400/60"
                  :disabled="isArenaBusy"
                  @click="onCancelArena()"
                >
                  {{ arenaAction === 'cancel' ? t('channels.arena.cancelling') : t('channels.arena.cancel') }}
                </button>
              </div>
            </div>
            <div
              v-if="arenaFailureDetail"
              role="alert"
              class="text-xs font-mono text-rose-200/90 break-words"
            >
              {{ arenaFailureDetail }}
            </div>
            <div
              v-if="arenaError"
              role="alert"
              class="text-xs font-mono text-rose-200 flex items-center justify-between gap-2"
            >
              <span class="break-words">{{ apiErrorMessage(arenaError, t) }}</span>
              <button
                type="button"
                class="shrink-0 underline hover:text-white min-h-[44px] lg:min-h-[32px] px-1.5 focus:outline-none focus-visible:ring-2 focus-visible:ring-rose-400/60"
                @click="arenaError = null"
              >
                {{ t('channels.dismiss') }}
              </button>
            </div>
          </div>

          <!-- Messages -->
          <div class="relative flex-1 min-h-0 flex flex-col">
            <div
              ref="streamRef"
              role="log"
              :aria-label="t('channels.list.title')"
              class="flex-1 min-h-0 overflow-y-auto px-3 sm:px-4 py-3 space-y-2.5"
              @scroll="onScroll"
            >
              <div v-if="hasMoreOlder" class="flex justify-center py-1">
                <button
                  type="button"
                  class="min-h-[44px] lg:min-h-[32px] px-3 py-1.5 rounded-lg bg-botex-900 hover:bg-botex-800 border border-botex-700 text-xs font-medium text-slate-300 transition disabled:opacity-50"
                  :disabled="swarm.loadingMessages"
                  @click="loadOlder()"
                >
                  {{ swarm.loadingMessages ? t('channels.loadingOlder') : t('channels.loadOlder') }}
                </button>
              </div>

              <div v-if="swarm.loadingMessages && !swarm.selectedChannelMessages.length" class="space-y-2" aria-busy="true">
                <div v-for="i in 4" :key="i" class="h-12 rounded-xl bg-botex-900 border border-botex-800 animate-pulse" />
              </div>

              <div v-else-if="!swarm.selectedChannelMessages.length" class="h-full flex flex-col items-center justify-center text-center gap-2 py-10">
                <MessageSquareIcon class="w-5 h-5 text-slate-400" aria-hidden="true" />
                <p class="text-xs text-slate-400 max-w-[260px]">{{ t('channels.messages.empty') }}</p>
              </div>

              <template v-else>
                <article
                  v-for="msg in swarm.selectedChannelMessages"
                  :key="msg.message_id"
                  class="flex w-full"
                  :class="isAnchorSender(msg.sender_slug) ? 'justify-start' : 'sm:justify-end justify-start'"
                >
                  <div
                    class="w-full sm:w-auto sm:max-w-[88%] lg:max-w-[76%] min-w-0 overflow-hidden rounded-xl border px-3 sm:px-3.5 py-2.5 text-left"
                    :class="[
                      participantStyle(msg.sender_slug).bubbleClass,
                      isAnchorSender(msg.sender_slug)
                        ? participantStyle(msg.sender_slug).accentLeftClass
                        : [participantStyle(msg.sender_slug).accentLeftClass, 'sm:border-l', participantStyle(msg.sender_slug).accentRightClass]
                    ]"
                  >
                    <div class="flex flex-wrap items-center gap-x-2 gap-y-0.5 mb-1">
                      <span
                        class="w-1.5 h-1.5 rounded-full shrink-0"
                        :class="participantStyle(msg.sender_slug).dotClass"
                        aria-hidden="true"
                      />
                      <span
                        class="font-mono text-xs font-semibold"
                        :class="participantStyle(msg.sender_slug).nameClass"
                      >{{ msg.sender_slug }}</span>
                      <span
                        v-if="roleLabelFor(msg.sender_slug)"
                        class="text-[11px] font-mono font-semibold uppercase tracking-wide border rounded px-1 py-px"
                        :class="participantStyle(msg.sender_slug).badgeClass"
                      >{{ roleLabelFor(msg.sender_slug) }}</span>
                      <span
                        v-if="msg.sender_origin"
                        class="text-xs font-mono uppercase tracking-wide text-slate-400 bg-botex-950 border border-botex-800 rounded px-1 py-px"
                      >{{ msg.sender_origin }}</span>
                      <Badge v-if="msg.untrusted" variant="warning">
                        <ShieldAlertIcon class="w-3 h-3 mr-1 -mt-px inline" aria-hidden="true" />
                        {{ t('channels.untrusted') }}
                      </Badge>
                      <span class="text-xs font-mono text-slate-400 ml-auto">{{ formatTimestamp(msg.created_at) }}</span>
                    </div>
                    <div
                      class="channel-markdown text-[13px] sm:text-sm leading-relaxed text-slate-100 break-words text-left select-text"
                      v-html="renderSafeChannelMarkdown(msg.content)"
                    />
                  </div>
                </article>
              </template>
            </div>

            <div
              v-if="!isPinnedToBottom || unseenCount > 0"
              aria-live="polite"
              class="pointer-events-none absolute inset-x-0 bottom-3 flex justify-center px-3"
            >
              <button
                type="button"
                class="pointer-events-auto min-h-[44px] lg:min-h-[34px] inline-flex items-center gap-1.5 rounded-full border border-sky-500/40 bg-botex-900/95 hover:bg-botex-800 px-3.5 py-1.5 text-xs font-medium text-sky-200 shadow-lg backdrop-blur transition focus:outline-none focus-visible:ring-2 focus-visible:ring-sky-500/70"
                @click="jumpToLatest()"
              >
                <ArrowDownIcon class="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
                <span>{{ t('channels.scroll.jumpToLatest') }}</span>
                <span
                  v-if="unseenCount > 0"
                  class="rounded-full bg-sky-500/20 border border-sky-400/40 px-1.5 py-px font-mono text-[11px] text-sky-100"
                >{{ t('channels.scroll.newMessages').replace('{n}', String(unseenCount)) }}</span>
              </button>
            </div>
          </div>

          <!-- Compose -->
          <div class="shrink-0 border-t border-botex-800 bg-botex-900/50 px-2.5 sm:px-4 py-2 space-y-1.5">
            <div
              v-if="postError"
              role="alert"
              class="p-2 rounded-lg bg-rose-950/50 border border-rose-700/60 text-xs text-rose-200 flex items-center justify-between gap-2"
            >
              <span class="font-mono truncate">{{ apiErrorMessage(postError, t) }}</span>
              <button type="button" class="shrink-0 underline hover:text-white min-h-[44px] px-1.5" @click="postError = null">
                {{ t('channels.dismiss') }}
              </button>
            </div>
            <div class="flex items-center gap-2">
              <label class="text-[11px] font-mono text-slate-400 shrink-0" for="channel-sender">{{ t('channels.compose.sender') }}:</label>
              <select
                id="channel-sender"
                v-model="senderSlug"
                :aria-label="t('channels.compose.sender')"
                class="min-h-[44px] lg:min-h-[34px] rounded-md bg-botex-900 border border-botex-700 text-slate-100 text-base sm:text-xs font-mono px-2 py-1 max-w-[180px] sm:max-w-xs transition-colors focus:outline-none focus:ring-1 focus:ring-brand-blue focus:border-brand-blue"
              >
                <option value="operator">{{ t('channels.compose.senderOperator') }}</option>
                <option v-for="slug in senderOptions" :key="slug" :value="slug">{{ slug }}</option>
                <option value="__custom__">{{ t('channels.compose.senderCustom') }}</option>
              </select>
              <input
                v-if="senderSlug === '__custom__'"
                v-model="customSlug"
                type="text"
                :placeholder="t('channels.compose.senderCustomLabel')"
                :aria-label="t('channels.compose.senderCustomLabel')"
                class="flex-1 min-w-0 min-h-[44px] lg:min-h-[34px] rounded-md bg-botex-950 border border-botex-700 text-slate-100 placeholder-slate-400 text-base sm:text-xs font-mono px-2 py-1 transition-colors focus:outline-none focus:ring-1 focus:ring-brand-blue focus:border-brand-blue"
              >
            </div>
            <div class="flex items-end gap-2">
              <textarea
                id="channel-compose"
                ref="composeRef"
                v-model="draft"
                rows="1"
                :placeholder="isCoarsePointer ? t('channels.compose.placeholder.short') : t('channels.compose.placeholder')"
                :aria-label="isCoarsePointer ? t('channels.compose.placeholder.short') : t('channels.compose.placeholder')"
                class="flex-1 min-w-0 min-h-[44px] max-h-28 sm:max-h-40 rounded-xl bg-botex-950 border border-botex-700 text-slate-100 placeholder-slate-400 text-base sm:text-sm px-3 py-2.5 transition-colors focus:outline-none focus:ring-1 focus:ring-brand-blue focus:border-brand-blue resize-none"
                @input="autoResizeCompose"
                @keydown="onComposeKeydown"
              />
              <button
                type="button"
                class="min-h-[44px] min-w-[44px] h-11 px-3.5 sm:px-4 rounded-xl bg-brand-blue hover:bg-blue-600 disabled:opacity-40 disabled:pointer-events-none text-white text-xs font-medium transition flex items-center justify-center gap-1.5 shrink-0 focus:outline-none focus-visible:ring-2 focus-visible:ring-sky-500/70"
                :disabled="!canSend || swarm.postingMessage"
                :aria-label="swarm.postingMessage ? t('channels.compose.sending') : t('channels.compose.send')"
                :title="swarm.postingMessage ? t('channels.compose.sending') : t('channels.compose.send')"
                @click="send()"
              >
                <SendIcon class="w-4 h-4 shrink-0" aria-hidden="true" />
                <span class="hidden sm:inline">{{ swarm.postingMessage ? t('channels.compose.sending') : t('channels.compose.send') }}</span>
              </button>
            </div>
          </div>
        </template>
      </section>
    </div>

    <!-- New channel modal -->
    <Modal
      :is-open="showCreate"
      :title="t('channels.modal.title')"
      :subtitle="t('channels.modal.subtitle')"
      max-width="md"
      @close="closeCreate()"
    >
      <form class="space-y-3.5" @submit.prevent="submitCreate()">
        <Input
          v-model="form.channelId"
          :label="t('channels.form.channelId')"
          :hint="t('channels.form.channelIdHint')"
          :error="errors.channelId"
          placeholder="coord-deploy"
        />
        <Input
          v-model="form.name"
          :label="t('channels.form.name')"
          :error="errors.name"
          placeholder="Deployment coordination"
        />
        <Input
          v-model="form.topic"
          :label="t('channels.form.topic')"
          :hint="t('channels.form.topicHint')"
        />
        <div
          v-if="relatedChannelsPreview.length || relatedVaultPreview.length"
          role="status"
          aria-live="polite"
          class="rounded-lg border border-amber-500/40 bg-amber-950/35 p-2.5 space-y-2 text-xs text-amber-100"
        >
          <div class="flex items-center gap-1.5 font-medium text-amber-200">
            <AlertTriangleIcon class="w-3.5 h-3.5 shrink-0 text-amber-400" aria-hidden="true" />
            <span>{{ t('channels.related.heading') }}</span>
          </div>
          <div v-if="relatedChannelsPreview.length" class="space-y-1">
            <p class="text-[11px] uppercase tracking-wider font-mono text-amber-300/80">
              {{ t('channels.related.channels') }}
            </p>
            <ul class="space-y-1">
              <li v-for="ch in relatedChannelsPreview" :key="ch.channel_id">
                <button
                  type="button"
                  class="w-full min-h-[44px] lg:min-h-[36px] text-left rounded-md border border-amber-500/25 bg-botex-950/60 hover:bg-botex-900 px-2.5 py-1.5 flex items-center justify-between gap-2 transition"
                  @click="jumpToRelatedChannel(ch.channel_id)"
                >
                  <span class="min-w-0">
                    <span class="block font-mono text-xs text-amber-100 truncate">{{ ch.name }}</span>
                    <span v-if="ch.topic" class="block text-[11px] text-slate-400 truncate">{{ ch.topic }}</span>
                  </span>
                  <span class="text-xs font-medium text-amber-300 shrink-0">{{ t('channels.related.open') }}</span>
                </button>
              </li>
            </ul>
          </div>
          <div v-if="relatedVaultPreview.length" class="space-y-1">
            <p class="text-[11px] uppercase tracking-wider font-mono text-amber-300/80">
              {{ t('channels.related.vault') }}
            </p>
            <ul class="space-y-1">
              <li
                v-for="hit in relatedVaultPreview"
                :key="hit.memory_id || hit.id"
                class="rounded-md border border-amber-500/20 bg-botex-950/50 px-2.5 py-1.5 flex items-center justify-between gap-2"
              >
                <span class="truncate text-slate-200">{{ hit.title || hit.memory_id || hit.id }}</span>
                <span class="font-mono text-[11px] text-amber-300/90 shrink-0">{{ hit.memory_id || hit.id }}</span>
              </li>
            </ul>
          </div>
        </div>
        <div>
          <span class="block text-xs font-medium text-slate-300 mb-1.5">{{ t('channels.form.acl') }}</span>
          <div
            class="flex items-center bg-botex-950 p-0.5 rounded-lg border border-botex-800 space-x-1"
            role="group"
            :aria-label="t('channels.form.acl')"
          >
            <button
              type="button"
              :aria-pressed="form.aclMode === 'participants'"
              class="flex-1 min-h-[44px] lg:min-h-[36px] px-2 py-1.5 rounded text-xs font-medium transition"
              :class="form.aclMode === 'participants'
                ? 'bg-botex-800 text-sky-200 border border-sky-500/30'
                : 'text-slate-300 hover:text-white'"
              @click="form.aclMode = 'participants'"
            >
              {{ t('channels.form.aclParticipants') }}
            </button>
            <button
              type="button"
              :aria-pressed="form.aclMode === 'open'"
              class="flex-1 min-h-[44px] lg:min-h-[36px] px-2 py-1.5 rounded text-xs font-medium transition"
              :class="form.aclMode === 'open'
                ? 'bg-botex-800 text-sky-200 border border-sky-500/30'
                : 'text-slate-300 hover:text-white'"
              @click="form.aclMode = 'open'"
            >
              {{ t('channels.form.aclOpen') }}
            </button>
          </div>
        </div>
        <Input
          v-model="form.participantsRaw"
          :label="t('channels.form.participants')"
          :hint="t('channels.form.participantsHint')"
          :error="errors.participants"
          placeholder="worker-alpha, reviewer-beta"
        />
        <div
          v-if="formError"
          role="alert"
          class="p-2.5 rounded-lg bg-rose-950/50 border border-rose-700/60 text-xs text-rose-200 font-mono break-words"
        >
          {{ apiErrorMessage(formError, t) }}
        </div>
      </form>
      <template #footer>
        <Button variant="ghost" size="sm" @click="closeCreate()">{{ t('channels.form.cancel') }}</Button>
        <Button variant="primary" size="sm" :loading="creating" @click="submitCreate()">
          <PlusIcon class="w-3.5 h-3.5 mr-1.5" aria-hidden="true" />
          {{ creating ? t('channels.form.creating') : t('channels.form.submit') }}
        </Button>
      </template>
    </Modal>

    <ConfirmDialog
      :open="showFinalizeConfirm"
      :title="t('channels.finalize.title')"
      :body="t('channels.finalize.body')"
      :confirm-label="t('channels.finalize.confirm')"
      :danger="true"
      :busy="isFinalizingSelected"
      @close="showFinalizeConfirm = false"
      @confirm="confirmFinalize()"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { api } from '../api/client'
import { useSwarmStore } from '../stores/swarm'
import { apiErrorMessage } from '../api/errors'
import type { ChannelRelatedResponse, SwarmChannelInfo } from '../api/types'
import { useI18n } from '../i18n'
import Badge from '../components/common/Badge.vue'
import Button from '../components/common/Button.vue'
import ConfirmDialog from '../components/common/ConfirmDialog.vue'
import Input from '../components/common/Input.vue'
import Modal from '../components/common/Modal.vue'
import { useChannelAutoScroll } from '../composables/useChannelAutoScroll'
import { renderSafeChannelMarkdown } from '../utils/safeChannelMarkdown'
import {
  getMessageAlignment,
  getParticipantStyle,
  normalizeParticipantSlug,
  resolveAnchorSlug,
  type ParticipantColorToken
} from '../composables/useChannelParticipantStyle'
import {
  AlertTriangle as AlertTriangleIcon,
  ArrowDown as ArrowDownIcon,
  ArrowLeft as ArrowLeftIcon,
  BookmarkCheck as BookmarkCheckIcon,
  CheckCircle2 as CheckCircle2Icon,
  ChevronDown as ChevronDownIcon,
  Hash as HashIcon,
  Loader2 as Loader2Icon,
  MessageSquare as MessageSquareIcon,
  Plus as PlusIcon,
  RefreshCw as RefreshCwIcon,
  Send as SendIcon,
  ShieldAlert as ShieldAlertIcon,
  Users as UsersIcon
} from 'lucide-vue-next'

const swarm = useSwarmStore()
const { t } = useI18n()

// Matches the backend identifier sanitizer: alphanumerics, underscores, hyphens (max 128).
const SAFE_ID_RE = /^[A-Za-z0-9_-]{1,128}$/
const showMobileDetails = ref(false)
const isCoarsePointer = ref(false)
let pointerMedia: MediaQueryList | null = null

function updatePointerMedia(e?: MediaQueryListEvent): void {
  isCoarsePointer.value = e ? e.matches : (pointerMedia?.matches ?? false)
}

onMounted(() => {
  if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
    pointerMedia = window.matchMedia('(pointer: coarse)')
    updatePointerMedia()
    pointerMedia.addEventListener?.('change', updatePointerMedia)
  }
})

onUnmounted(() => {
  pointerMedia?.removeEventListener?.('change', updatePointerMedia)
})

// --- Realtime connection pill ------------------------------------------------
const realtimeLabelKey = computed(() => {
  switch (swarm.realtimeStatus) {
    case 'CONNECTED': return 'channels.realtime.connected'
    case 'CONNECTING': return 'channels.realtime.connecting'
    case 'RECONNECTING': return 'channels.realtime.reconnecting'
    default: return 'channels.realtime.disconnected'
  }
})

const realtimePillClass = computed(() => {
  switch (swarm.realtimeStatus) {
    case 'CONNECTED': return 'bg-emerald-950/70 text-emerald-300 border-emerald-500/40'
    case 'CONNECTING':
    case 'RECONNECTING': return 'bg-amber-950/70 text-amber-300 border-amber-500/40'
    default: return 'bg-botex-950 text-slate-400 border-botex-700'
  }
})

const realtimeDotClass = computed(() => {
  switch (swarm.realtimeStatus) {
    case 'CONNECTED': return 'bg-emerald-400'
    case 'CONNECTING':
    case 'RECONNECTING': return 'bg-amber-400 animate-pulse'
    default: return 'bg-slate-500'
  }
})

// --- Channel list & stream ----------------------------------------------------
const hasMoreOlder = computed(() => {
  const id = swarm.selectedChannelId
  return id ? (swarm.hasMoreOlderByChannel[id] ?? false) : false
})

const streamRef = ref<HTMLElement | null>(null)
const selectedChannelIdRef = computed(() => swarm.selectedChannelId)
const selectedChannelMessagesRef = computed(() => swarm.selectedChannelMessages)

const { isPinnedToBottom, unseenCount, onScroll, jumpToLatest } = useChannelAutoScroll({
  scrollContainer: streamRef,
  channelId: selectedChannelIdRef,
  messages: selectedChannelMessagesRef
})

const anchorSlug = computed(() =>
  resolveAnchorSlug(swarm.selectedChannel, swarm.selectedChannelMessages)
)

const orderedParticipants = computed<string[]>(() => {
  const seen = new Set<string>()
  const out: string[] = []
  for (const p of swarm.selectedChannel?.participants ?? []) {
    const norm = normalizeParticipantSlug(p)
    if (!norm || seen.has(norm)) continue
    seen.add(norm)
    out.push(norm)
  }
  for (const msg of swarm.selectedChannelMessages) {
    const norm = normalizeParticipantSlug(msg.sender_slug)
    if (!norm || seen.has(norm)) continue
    seen.add(norm)
    out.push(norm)
  }
  return out
})

const senderOptions = computed<string[]>(() => {
  const seen = new Set<string>(['operator'])
  const out: string[] = []
  for (const p of swarm.selectedChannel?.participants ?? []) {
    const trimmed = p.trim()
    if (!trimmed || seen.has(trimmed)) continue
    seen.add(trimmed)
    out.push(trimmed)
  }
  for (const b of swarm.bots) {
    const trimmed = b.slug.trim()
    if (!trimmed || seen.has(trimmed)) continue
    seen.add(trimmed)
    out.push(trimmed)
  }
  return out
})

function isAnchorSender(slug: string): boolean {
  return getMessageAlignment(slug, anchorSlug.value) === 'left'
}

function participantStyle(slug: string): ParticipantColorToken {
  return getParticipantStyle(slug, orderedParticipants.value, anchorSlug.value)
}

function roleLabelFor(slug: string): string | null {
  if (isAnchorSender(slug) && anchorSlug.value) {
    return t('channels.role.orchestrator')
  }
  if (normalizeParticipantSlug(slug) === 'operator') {
    return t('channels.role.operator')
  }
  return null
}

function openChannel(channelId: string): void {
  void swarm.selectChannel(channelId)
}

async function reload(): Promise<void> {
  if (!swarm.bots.length) void swarm.fetchBots()
  await swarm.fetchChannels()
}

function isClosed(ch: Pick<SwarmChannelInfo, 'status'>): boolean {
  return ch.status === 'closed'
}

function aclLabel(mode: string): string {
  return t(mode === 'open' ? 'channels.acl.open' : 'channels.acl.participants')
}

// --- Compose ------------------------------------------------------------------
const draft = ref('')
const composeRef = ref<HTMLTextAreaElement | null>(null)
const postError = ref<string | null>(null)
const senderSlug = ref<string>('operator')
const customSlug = ref<string>('')

const effectiveSender = computed(() =>
  senderSlug.value === '__custom__' ? customSlug.value.trim() : senderSlug.value
)

const canSend = computed(() => Boolean(swarm.selectedChannelId && draft.value.trim() && effectiveSender.value))

function autoResizeCompose(): void {
  const el = composeRef.value
  if (!el) return
  el.style.height = 'auto'
  el.style.height = `${el.scrollHeight}px`
}

function resetComposeHeight(): void {
  const el = composeRef.value
  if (el) el.style.height = ''
}

function onComposeKeydown(e: KeyboardEvent): void {
  if (isCoarsePointer.value) return
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
    e.preventDefault()
    void send()
  }
}

function composeErrorText(message: string): string {
  return /ACL_DENIED/i.test(message) ? `${t('channels.err.acl')}: ${message}` : message
}

async function send(): Promise<void> {
  const channelId = swarm.selectedChannelId
  if (!channelId || swarm.postingMessage) return
  postError.value = null
  const content = draft.value.trim()
  if (!content) return
  const sender = effectiveSender.value
  if (!sender) {
    postError.value = t('channels.compose.customRequired')
    return
  }
  if (!SAFE_ID_RE.test(sender)) {
    postError.value = t('channels.compose.senderInvalid')
    return
  }
  const res = await swarm.postChannelMessage(channelId, {
    sender_slug: sender,
    content,
    sender_origin: 'ui-operator',
    operator_override: true
  })
  if (res.ok) {
    draft.value = ''
    resetComposeHeight()
  }
  else postError.value = composeErrorText(res.message ?? '')
}

// --- Scroll management ---------------------------------------------------------
const showFinalizeConfirm = ref(false)
const finalizeError = ref<string | null>(null)

const isFinalizingSelected = computed(
  () => Boolean(swarm.selectedChannelId && swarm.finalizingChannelId === swarm.selectedChannelId)
)

function openFinalizeConfirm(): void {
  finalizeError.value = null
  showFinalizeConfirm.value = true
}

async function confirmFinalize(): Promise<void> {
  const channelId = swarm.selectedChannelId
  if (!channelId || isFinalizingSelected.value) return
  finalizeError.value = null
  const res = await swarm.finalizeChannel(channelId)
  showFinalizeConfirm.value = false
  if (!res.ok) {
    finalizeError.value = res.message || t('channels.finalize.error')
  }
}

watch(() => swarm.selectedChannelId, () => {
  postError.value = null
  finalizeError.value = null
  arenaError.value = null
  showFinalizeConfirm.value = false
  showMobileDetails.value = false
})

async function loadOlder(): Promise<void> {
  const channelId = swarm.selectedChannelId
  const msgs = swarm.selectedChannelMessages
  if (!channelId || !msgs.length || swarm.loadingMessages) return
  const el = streamRef.value
  const prevHeight = el?.scrollHeight ?? 0
  await swarm.fetchChannelMessages(channelId, { before: msgs[0].created_at, appendOlder: true })
  await nextTick()
  if (el) el.scrollTop += el.scrollHeight - prevHeight
}

// --- New channel modal ---------------------------------------------------------
const showCreate = ref(false)
const creating = ref(false)
const formError = ref<string | null>(null)
const errors = ref<{ channelId?: string; name?: string; participants?: string }>({})
const form = ref({
  channelId: '',
  name: '',
  topic: '',
  aclMode: 'participants' as 'participants' | 'open',
  participantsRaw: ''
})

const relatedResult = ref<ChannelRelatedResponse | null>(null)
let relatedDebounceTimer: ReturnType<typeof setTimeout> | null = null
let relatedRequestSeq = 0

const relatedChannelsPreview = computed(() => (relatedResult.value?.channels ?? []).slice(0, 3))
const relatedVaultPreview = computed(() => (relatedResult.value?.vault ?? []).slice(0, 3))

function resetRelatedLookup(): void {
  if (relatedDebounceTimer !== null) {
    clearTimeout(relatedDebounceTimer)
    relatedDebounceTimer = null
  }
  relatedRequestSeq += 1
  relatedResult.value = null
}

watch([showCreate, () => form.value.topic], ([open, topic]) => {
  if (!open) {
    resetRelatedLookup()
    return
  }
  const trimmed = topic.trim().slice(0, 256)
  if (trimmed.length < 3) {
    resetRelatedLookup()
    return
  }
  if (relatedDebounceTimer !== null) clearTimeout(relatedDebounceTimer)
  const seq = ++relatedRequestSeq
  relatedDebounceTimer = setTimeout(async () => {
    relatedDebounceTimer = null
    try {
      const res = await api.getRelatedChannels(trimmed)
      if (seq === relatedRequestSeq && showCreate.value) {
        relatedResult.value = res
      }
    } catch {
      if (seq === relatedRequestSeq) {
        relatedResult.value = null
      }
    }
  }, 350)
})

onUnmounted(() => {
  resetRelatedLookup()
})

function jumpToRelatedChannel(channelId: string): void {
  closeCreate()
  openChannel(channelId)
}

function openCreate(): void {
  form.value = { channelId: '', name: '', topic: '', aclMode: 'participants', participantsRaw: '' }
  errors.value = {}
  formError.value = null
  resetRelatedLookup()
  showCreate.value = true
}

function closeCreate(): void {
  showCreate.value = false
  formError.value = null
  resetRelatedLookup()
}

function parseParticipants(raw: string): string[] | null {
  const seen = new Set<string>()
  for (const part of raw.split(',')) {
    const slug = part.trim()
    if (!slug) continue
    if (!SAFE_ID_RE.test(slug)) return null
    seen.add(slug)
  }
  return [...seen]
}

async function submitCreate(): Promise<void> {
  if (creating.value) return
  errors.value = {}
  formError.value = null
  const channelId = form.value.channelId.trim()
  const name = form.value.name.trim()
  if (!SAFE_ID_RE.test(channelId)) {
    errors.value.channelId = t('channels.form.errId')
    return
  }
  if (!name) {
    errors.value.name = t('channels.form.errName')
    return
  }
  const participants = parseParticipants(form.value.participantsRaw)
  if (participants === null) {
    errors.value.participants = t('channels.form.errParticipant')
    return
  }
  creating.value = true
  try {
    const res = await swarm.createChannel({
      channel_id: channelId,
      name,
      topic: form.value.topic.trim(),
      acl_mode: form.value.aclMode,
      participants,
      created_by: effectiveSender.value || 'operator'
    })
    if (!res.ok) {
      formError.value = res.message ?? t('channels.form.errSubmit')
      return
    }
    closeCreate()
    openChannel(channelId)
  } finally {
    creating.value = false
  }
}

const selectedArena = computed(() => swarm.selectedChannelArena)
const selectedArenaFailure = computed(() => swarm.selectedChannelArenaFailure)
const arenaFailureDetail = computed(() => {
  const arena = selectedArena.value
  if (!arena || arena.status === 'running' || arena.status === 'completed') return ''
  const failure = selectedArenaFailure.value
  if (!failure || (!failure.error_detail && !failure.error_code)) return ''
  const who = failure.sender_slug ? `${failure.sender_slug}: ` : ''
  return `${who}${failure.error_detail || failure.error_code}`
})
const arenaError = ref<string | null>(null)
const arenaAction = ref<'cancel' | 'extend' | null>(null)
const isArenaBusy = computed(
  () => !!swarm.selectedChannelId && swarm.arenaBusyChannelId === swarm.selectedChannelId
)
const displayArenaRound = computed(() => {
  const a = selectedArena.value
  if (!a) return 0
  return Math.min(Math.max(1, Number(a.current_round || 0) + 1), Math.max(1, Number(a.max_rounds || 1)))
})
const canExtendArena = computed(() => {
  const a = selectedArena.value
  if (!a || Number(a.max_rounds || 0) >= 5) return false
  return a.status === 'running' || (a.status === 'completed' && a.stop_reason === 'max_rounds')
})

function arenaBadgeVariant(status: string): 'default' | 'info' | 'success' | 'warning' | 'danger' {
  switch (status) {
    case 'running': return 'info'
    case 'completed': return 'success'
    case 'budget_exhausted': return 'warning'
    case 'failed': return 'danger'
    default: return 'default'
  }
}

function arenaStatusKey(status: string): string {
  switch (status) {
    case 'running': return 'channels.arena.status.running'
    case 'completed': return 'channels.arena.status.completed'
    case 'cancelled': return 'channels.arena.status.cancelled'
    case 'failed': return 'channels.arena.status.failed'
    case 'budget_exhausted': return 'channels.arena.status.budget_exhausted'
    default: return 'channels.arena.status.completed'
  }
}

async function onCancelArena(): Promise<void> {
  const cid = swarm.selectedChannelId
  if (!cid || isArenaBusy.value) return
  arenaError.value = null
  arenaAction.value = 'cancel'
  try {
    const res = await swarm.cancelChannelArena(cid)
    if (!res.ok) arenaError.value = res.message || t('channels.arena.error')
  } finally {
    arenaAction.value = null
  }
}

async function onExtendArena(): Promise<void> {
  const cid = swarm.selectedChannelId
  if (!cid || isArenaBusy.value) return
  arenaError.value = null
  arenaAction.value = 'extend'
  try {
    const res = await swarm.extendChannelArena(cid, 1)
    if (!res.ok) arenaError.value = res.message || t('channels.arena.error')
  } finally {
    arenaAction.value = null
  }
}

// --- Time formatting ------------------------------------------------------------
const now = ref(Date.now())
const tickTimer = setInterval(() => {
  now.value = Date.now()
}, 30000)
onUnmounted(() => clearInterval(tickTimer))

function formatRelative(iso: string): string {
  const ts = Date.parse(iso)
  if (Number.isNaN(ts)) return iso
  const diffS = Math.max(0, (now.value - ts) / 1000)
  if (diffS < 60) return t('channels.time.now')
  if (diffS < 3600) return t('channels.time.minutesAgo').replace('{n}', String(Math.floor(diffS / 60)))
  if (diffS < 86400) return t('channels.time.hoursAgo').replace('{n}', String(Math.floor(diffS / 3600)))
  return t('channels.time.daysAgo').replace('{n}', String(Math.floor(diffS / 86400)))
}

function formatTimestamp(iso: string): string {
  const ts = Date.parse(iso)
  if (Number.isNaN(ts)) return iso
  const d = new Date(ts)
  const time = d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
  if (d.toDateString() === new Date().toDateString()) return time
  return `${d.toLocaleDateString([], { month: 'short', day: 'numeric' })} ${time}`
}

// Initial load
void swarm.fetchChannels()
if (!swarm.bots.length) void swarm.fetchBots()
</script>

<style scoped>
.channel-markdown :deep(p + p) {
  margin-top: 0.5rem;
}

.channel-markdown :deep(h1),
.channel-markdown :deep(h2),
.channel-markdown :deep(h3),
.channel-markdown :deep(h4) {
  font-weight: 700;
  color: rgb(248 250 252);
  margin-top: 0.75rem;
  margin-bottom: 0.25rem;
}

.channel-markdown :deep(h1:first-child),
.channel-markdown :deep(h2:first-child),
.channel-markdown :deep(h3:first-child),
.channel-markdown :deep(h4:first-child) {
  margin-top: 0;
}

.channel-markdown :deep(ul),
.channel-markdown :deep(ol) {
  margin: 0.375rem 0;
  padding-left: 1.25rem;
}

.channel-markdown :deep(ul) {
  list-style-type: disc;
}

.channel-markdown :deep(ol) {
  list-style-type: decimal;
}

.channel-markdown :deep(li + li) {
  margin-top: 0.125rem;
}

.channel-markdown :deep(code) {
  background-color: rgb(2 6 23 / 0.9);
  border: 1px solid rgb(30 41 59);
  border-radius: 0.25rem;
  padding: 0.0625rem 0.25rem;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 0.88em;
  color: rgb(186 230 253);
}

.channel-markdown :deep(pre) {
  margin: 0.5rem 0;
  padding: 0.625rem;
  border-radius: 0.5rem;
  background-color: rgb(2 6 23);
  border: 1px solid rgb(30 41 59);
  overflow-x: auto;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 0.75rem;
  line-height: 1.5;
}

.channel-markdown :deep(pre code) {
  background: transparent;
  border: 0;
  padding: 0;
  color: inherit;
  font-size: inherit;
}

.channel-markdown :deep(a) {
  color: rgb(125 211 252);
  text-decoration: underline;
  text-underline-offset: 2px;
}

.channel-markdown :deep(blockquote) {
  margin: 0.5rem 0;
  padding-left: 0.75rem;
  border-left: 2px solid rgb(51 65 85);
  color: rgb(203 213 225);
}

.channel-markdown :deep(.channel-md-table-wrap) {
  overflow-x: auto;
  margin: 0.5rem 0;
}

.channel-markdown :deep(table) {
  width: 100%;
  border-collapse: collapse;
  font-size: 0.8125rem;
}

.channel-markdown :deep(th),
.channel-markdown :deep(td) {
  border: 1px solid rgb(30 41 59);
  padding: 0.375rem 0.5rem;
  text-align: left;
  vertical-align: top;
}

.channel-markdown :deep(th) {
  background-color: rgb(2 6 23 / 0.75);
  font-weight: 600;
  color: rgb(226 232 240);
}
</style>
