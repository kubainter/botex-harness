<template>
  <div class="h-screen supports-[height:100dvh]:h-dvh w-full flex flex-col md:flex-row bg-botex-950 text-slate-100 font-sans overflow-hidden pt-safe pl-safe pr-safe">
    <a
      href="#main-content"
      class="skip-link px-4 py-2.5 rounded-lg bg-sky-600 text-white text-sm font-semibold shadow-lg"
      @click="onSkipToContent"
    >{{ lang === 'pl' ? 'Przejdź do treści' : 'Skip to main content' }}</a>
    <!-- Tablet / Desktop Sidebar -->
    <aside
      id="app-sidebar"
      :class="[
        'hidden md:flex flex-col bg-botex-900 border-r border-botex-800 shrink-0 transition-all duration-150 select-none',
        sidebarCollapsed ? 'w-16' : 'w-56 lg:w-64'
      ]"
    >
      <!-- App Brand -->
      <div class="px-3.5 py-3.5 border-b border-botex-800 flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center space-x-2.5 min-w-0">
          <button
            type="button"
            class="w-11 h-11 lg:w-9 lg:h-9 rounded-lg bg-botex-950 border border-botex-700 hover:border-sky-500/50 flex items-center justify-center shrink-0 transition"
            :title="t('nav.toggle_sidebar')"
            :aria-label="sidebarCollapsed ? (lang === 'pl' ? 'Rozwiń panel nawigacji' : 'Expand sidebar') : (lang === 'pl' ? 'Zwiń panel nawigacji' : 'Collapse sidebar')"
            :aria-expanded="!sidebarCollapsed"
            aria-controls="app-sidebar"
            @click="sidebarCollapsed = !sidebarCollapsed"
          >
            <span class="font-mono font-bold text-sky-400 text-sm">BX</span>
          </button>
          <button
            v-if="!sidebarCollapsed"
            type="button"
            class="text-left truncate select-none rounded focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sky-400"
            :title="t('nav.go_chat')"
            @click="currentView = 'chat'"
          >
            <h1 class="text-base font-bold text-slate-100 tracking-tight truncate hover:text-sky-300 transition">BoteX Control</h1>
            <p class="text-xs text-slate-300 font-mono truncate">{{ t('app.subtitle') }}</p>
          </button>
        </div>

        <!-- Connection Status, Theme & Language Switcher -->
        <div v-if="!sidebarCollapsed" class="flex items-center space-x-1.5 shrink-0 ml-auto">
          <button
            type="button"
            class="min-h-[44px] min-w-[44px] lg:min-h-[36px] lg:min-w-[36px] p-1.5 rounded bg-botex-950 border border-botex-700 text-slate-200 hover:border-sky-500/50 transition flex items-center justify-center"
            :title="themeStore.isDark ? t('shell.theme.toLight') : t('shell.theme.toDark')"
            :aria-label="themeStore.isDark ? t('shell.theme.toLight') : t('shell.theme.toDark')"
            :aria-pressed="themeStore.isDark"
            @click="toggleTheme"
          >
            <SunIcon v-if="themeStore.isDark" class="w-3.5 h-3.5 text-amber-400" aria-hidden="true" />
            <MoonIcon v-else class="w-3.5 h-3.5 text-sky-400" aria-hidden="true" />
          </button>
          <button
            type="button"
            class="min-h-[44px] min-w-[44px] lg:min-h-[36px] lg:min-w-[36px] px-2 py-1 rounded bg-botex-950 border border-botex-700 text-xs font-mono font-semibold text-slate-200 hover:border-sky-500/50 transition uppercase"
            :title="t('language.switch')"
            :aria-label="t('language.switch')"
            @click="toggleLang"
          >
            {{ lang }}
          </button>
          <div
            class="flex items-center gap-1.5"
            :title="authStore.isServerHealthy ? t('app.online') : t('app.offline')"
            role="status"
          >
            <span
              class="w-2.5 h-2.5 rounded-full"
              :class="authStore.isServerHealthy ? 'bg-emerald-400' : 'bg-rose-500'"
              aria-hidden="true"
            />
            <!-- Visible non-color signal: color-only status fails color-blind users -->
            <span v-if="!authStore.isServerHealthy" class="text-xs font-medium text-rose-300">{{ t('app.offline') }}</span>
            <span class="sr-only">{{ authStore.isServerHealthy ? t('app.online') : t('app.offline') }}</span>
          </div>
        </div>
      </div>

      <!-- Navigation Links -->
      <nav class="flex-1 px-2.5 py-3 space-y-1 overflow-y-auto" :aria-label="t('nav.primary')">
        <button
          v-for="item in navItems"
          :key="item.id"
          type="button"
          :title="t(item.labelKey)"
          :aria-label="navAriaLabel(item)"
          :aria-current="currentView === item.id ? 'page' : undefined"
          :class="[
            'w-full min-h-[44px] flex items-center justify-between px-3 py-2 rounded-lg text-xs font-medium transition-colors',
            currentView === item.id
              ? 'bg-botex-800 text-slate-100 border border-botex-700'
              : 'text-slate-300 hover:text-white hover:bg-botex-800/60 border border-transparent'
          ]"
          @click="currentView = item.id"
        >
          <div class="flex items-center space-x-3 truncate">
            <component
              :is="item.icon"
              class="w-4 h-4 shrink-0"
              :class="currentView === item.id ? 'text-sky-400' : 'text-slate-300'"
              aria-hidden="true"
            />
            <span v-if="!sidebarCollapsed" class="truncate">{{ t(item.labelKey) }}</span>
          </div>

          <!-- Pending count badge -->
          <span
            v-if="!sidebarCollapsed && item.id === 'approvals' && approvalsCount > 0"
            class="px-2 py-0.5 rounded text-xs font-mono font-bold bg-amber-950 text-amber-300 border border-amber-500/40"
            aria-hidden="true"
          >
            {{ approvalsCount }}
          </span>
          <!-- Truth review queue badge -->
          <span
            v-if="!sidebarCollapsed && item.id === 'truth' && truthCount > 0"
            class="px-2 py-0.5 rounded text-xs font-mono font-bold bg-violet-950 text-violet-300 border border-violet-500/40"
            aria-hidden="true"
          >
            {{ truthCount }}
          </span>
          <!-- Low budget warning badge -->
          <span
            v-if="!sidebarCollapsed && item.id === 'wallet' && isBudgetLow"
            class="px-1.5 py-0.5 rounded text-xs font-mono font-bold bg-rose-950 text-rose-300 border border-rose-500/40"
            :title="t('app.budget.low')"
            aria-hidden="true"
          >
            !$
          </span>
        </button>
      </nav>

      <!-- Sidebar Footer -->
      <div v-if="!sidebarCollapsed" class="p-3 border-t border-botex-800 bg-botex-950/70 text-xs">
        <button
          v-if="isBudgetLow"
          type="button"
          class="mb-2 w-full px-2 py-1 rounded bg-rose-950/90 border border-rose-500/40 text-rose-200 text-xs font-mono flex items-center justify-between text-left hover:bg-rose-900/70 transition"
          @click="currentView = 'wallet'"
        >
          <span class="truncate">{{ t('app.budget.low') }}</span>
        </button>
        <div class="flex items-center justify-between text-xs text-slate-300 font-mono mb-1">
          <span class="truncate max-w-[140px]">{{ backendHost }}</span>
          <span :class="wsColorClass">{{ wsStatus }}</span>
        </div>
        <div class="flex items-center justify-between text-xs text-slate-300 font-mono">
          <button
            type="button"
            class="min-h-[36px] hover:text-sky-300 transition cursor-pointer flex items-center space-x-1 select-none"
            :title="lang === 'pl' ? 'Wersja PWA (kliknij aby sprawdzić aktualizacje)' : 'PWA Version (click to check for updates)'"
            @click="checkForAppUpdate"
          >
            <span class="font-bold">{{ appVersion }}</span>
            <span v-if="updateStatusMessage" role="status" class="text-xs text-amber-300 font-sans">({{ updateStatusMessage }})</span>
          </button>
          <span v-if="authStore.accessToken" class="text-sky-300">{{ t('app.auth.bearer') }}</span>
          <span v-else class="text-slate-300">{{ t('app.auth.local') }}</span>
        </div>
      </div>
    </aside>

    <!-- Main Content Area -->
    <main id="main-content" tabindex="-1" class="flex-1 flex flex-col min-w-0 h-full relative overflow-hidden focus:outline-none">
      <!-- Mobile Top Bar (Strict RWD & Safe Bounds) -->
      <header class="md:hidden px-2.5 sm:px-3.5 py-2 bg-botex-900 border-b border-botex-800 flex items-center justify-between gap-1.5 shrink-0 w-full max-w-full overflow-hidden">
        <button
          type="button"
          class="flex items-center space-x-2 select-none min-w-0 shrink rounded text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sky-400"
          :title="t('nav.go_chat')"
          @click="currentView = 'chat'"
        >
          <div class="w-7 h-7 shrink-0 rounded-lg bg-botex-950 border border-botex-700 hover:border-sky-500/50 flex items-center justify-center text-sky-400 font-bold font-mono text-xs transition">
            BX
          </div>
          <span class="text-base font-bold text-slate-100 hover:text-sky-300 transition truncate">BoteX Control</span>
        </button>

        <div class="flex items-center space-x-1 shrink-0">
          <button
            v-if="isBudgetLow"
            type="button"
            class="min-h-[44px] px-1.5 py-0.5 rounded text-xs font-mono font-bold bg-rose-950 text-rose-300 border border-rose-500/40"
            :title="t('app.budget.low')"
            @click="currentView = 'wallet'"
          >
            !$
          </button>
          <button
            type="button"
            class="min-h-[44px] min-w-[44px] p-1.5 rounded bg-botex-950 border border-botex-700 text-slate-200 flex items-center justify-center transition hover:border-slate-500"
            :title="themeStore.isDark ? t('shell.theme.toLight') : t('shell.theme.toDark')"
            :aria-label="themeStore.isDark ? t('shell.theme.toLight') : t('shell.theme.toDark')"
            :aria-pressed="themeStore.isDark"
            @click="toggleTheme"
          >
            <SunIcon v-if="themeStore.isDark" class="w-4 h-4 text-amber-400" aria-hidden="true" />
            <MoonIcon v-else class="w-4 h-4 text-sky-400" aria-hidden="true" />
          </button>
          <button
            type="button"
            class="min-h-[44px] min-w-[44px] px-2 py-1 rounded bg-botex-950 border border-botex-700 text-xs font-mono font-semibold text-slate-200 uppercase transition hover:border-slate-500 flex items-center justify-center"
            :title="t('language.switch_short')"
            :aria-label="t('language.switch')"
            @click="toggleLang"
          >
            {{ lang }}
          </button>
          <button
            v-if="approvalsCount > 0"
            type="button"
            class="min-h-[44px] px-2 py-0.5 rounded text-xs font-mono font-bold bg-amber-950 text-amber-300 border border-amber-500/40 flex items-center space-x-1"
            :title="t('nav.pending_approvals')"
            :aria-label="`${t('nav.approvals')} (${approvalsCount})`"
            @click="currentView = 'approvals'"
          >
            <ShieldAlertIcon class="w-3.5 h-3.5 text-amber-400" aria-hidden="true" />
            <span aria-hidden="true">{{ approvalsCount }}</span>
          </button>
          <!-- Mobile header dot stays compact: the offline banner directly below
               is the visible non-color signal on this surface. -->
          <div
            class="w-2.5 h-2.5 rounded-full shrink-0 ml-0.5"
            :class="authStore.isServerHealthy ? 'bg-emerald-400' : 'bg-rose-500'"
            :title="authStore.isServerHealthy ? t('app.online') : t('app.offline')"
            role="status"
          >
            <span class="sr-only">{{ authStore.isServerHealthy ? t('app.online') : t('app.offline') }}</span>
          </div>
        </div>
      </header>

      <!-- Connection Warning Banner if offline -->
      <div
        v-if="!authStore.isOnline || !authStore.isServerHealthy"
        role="alert"
        class="bg-amber-950/90 border-b border-amber-500/40 text-amber-200 text-xs px-4 py-1.5 text-center flex items-center justify-center space-x-2 shrink-0"
      >
        <AlertTriangleIcon class="w-3.5 h-3.5 text-amber-400 shrink-0" aria-hidden="true" />
        <span class="truncate">
          {{ !authStore.isOnline ? t('app.offline.banner') : t('app.unreachable.banner') + authStore.backendUrl }}
        </span>
      </div>

      <!-- Auth Failure Banner -->
      <div
        v-if="authError"
        role="alert"
        class="bg-rose-950/90 border-b border-rose-500/40 text-rose-200 text-xs px-4 py-1.5 flex items-center justify-between shrink-0"
      >
        <div class="flex items-center space-x-2 truncate">
          <AlertTriangleIcon class="w-3.5 h-3.5 text-rose-400 shrink-0" aria-hidden="true" />
          <span class="truncate">{{ t(authError === 'HTTP 403' ? 'app.auth.banner.forbidden' : 'app.auth.banner') }}</span>
        </div>
        <div class="flex items-center shrink-0 ml-2 gap-1">
          <a
            v-if="authError === 'HTTP 403'"
            href="/gate"
            class="underline text-xs text-rose-200 hover:text-white font-mono min-h-[44px] px-2 flex items-center"
          >
            {{ t('app.auth.unlock') }} &rarr;
          </a>
          <button
            type="button"
            class="underline text-xs text-rose-300 hover:text-white font-mono min-h-[44px] px-2"
            @click="currentView = 'settings'"
          >
            {{ lang === 'pl' ? 'Ustawienia' : 'Settings' }} &rarr;
          </button>
        </div>
      </div>

      <!-- Low Balance Warning Banner -->
      <div
        v-if="isBudgetLow"
        role="alert"
        class="bg-rose-950/90 border-b border-rose-500/40 text-rose-200 text-xs px-4 py-1.5 flex items-center justify-between shrink-0"
      >
        <div class="flex items-center space-x-2 truncate">
          <AlertTriangleIcon class="w-3.5 h-3.5 text-rose-400 shrink-0" aria-hidden="true" />
          <span class="truncate">
            {{ lang === 'pl' ? 'Niski stan portfela OpenRouter' : 'Low OpenRouter Balance' }}:
            <strong class="font-mono text-white">${{ (walletStore.walletInfo?.balance_usd ?? walletStore.keyStatus?.balance_usd ?? 0).toFixed(2) }}</strong>
            ({{ lang === 'pl' ? 'wymagane zasilenie lub przełączenie na darmowy model :free' : 'top-up required or switch to free model' }})
          </span>
        </div>
        <button
          type="button"
          class="underline text-xs text-rose-300 hover:text-white shrink-0 ml-2 font-mono"
          @click="currentView = 'wallet'"
        >
          {{ lang === 'pl' ? 'Szczegóły' : 'Details' }} &rarr;
        </button>
      </div>

      <!-- Dynamic Views -->
      <div id="main-content" tabindex="-1" class="flex-1 overflow-hidden relative">
        <Transition name="view-fade" mode="out-in">
          <div :key="currentView" class="h-full min-h-0">
            <ChatView
              v-if="currentView === 'chat'"
              @navigate="onNavigate"
            />
            <TasksView
              v-else-if="currentView === 'tasks'"
            />
            <BotsView
              v-else-if="currentView === 'bots'"
            />
            <HostsView
              v-else-if="currentView === 'hosts'"
            />
            <ChannelsView
              v-else-if="currentView === 'channels'"
            />
            <ApprovalsView
              v-else-if="currentView === 'approvals'"
            />
            <TruthReviewView
              v-else-if="currentView === 'truth'"
            />
            <MemoryView
              v-else-if="currentView === 'memory'"
            />
            <WalletView
              v-else-if="currentView === 'wallet'"
            />
            <SettingsView
              v-else-if="currentView === 'settings'"
            />
          </div>
        </Transition>
      </div>

      <!-- Mobile Bottom Navigation Bar: five primary destinations plus an explicit More sheet -->
      <nav class="md:hidden bg-botex-900 border-t border-botex-800 flex items-center gap-0.5 px-1 py-1 pb-safe w-full max-w-full shrink-0 z-30 select-none" :aria-label="t('nav.primary')">
        <button
          v-for="item in primaryNavItems"
          :key="item.id"
          type="button"
          :aria-label="navAriaLabel(item)"
          :aria-current="currentView === item.id ? 'page' : undefined"
          :class="[
            'min-h-[48px] flex-1 min-w-0 overflow-hidden flex flex-col items-center justify-center py-1 px-0.5 rounded-lg text-xs font-medium transition relative',
            currentView === item.id ? 'text-sky-300 bg-botex-800/80 shadow-sm' : 'text-slate-300 hover:text-white'
          ]"
          @click="currentView = item.id"
        >
          <div class="relative shrink-0 flex items-center justify-center">
            <component :is="item.icon" class="w-4 h-4 shrink-0" aria-hidden="true" />
            <span
              v-if="item.id === 'approvals' && approvalsCount > 0"
              class="absolute -top-1 -right-1.5 min-w-4 h-4 px-0.5 bg-amber-500 text-botex-950 text-xs font-mono font-bold rounded-full flex items-center justify-center"
              aria-hidden="true"
            >
              {{ approvalsCount }}
            </span>
          </div>
          <span class="mt-0.5 truncate w-full text-center text-xs tracking-tight leading-none">{{ t(item.shortKey) }}</span>
        </button>
        <button
          type="button"
          :aria-label="t('nav.more')"
          :aria-expanded="showMobileMore"
          :class="[
            'min-h-[48px] flex-1 min-w-0 overflow-hidden flex flex-col items-center justify-center py-1 px-0.5 rounded-lg text-xs font-medium transition',
            showMobileMore || secondaryNavItems.some((item) => item.id === currentView) ? 'text-sky-300 bg-botex-800/80 shadow-sm' : 'text-slate-300 hover:text-white'
          ]"
          @click="showMobileMore = true"
        >
          <div class="relative shrink-0 flex items-center justify-center">
            <MenuIcon class="w-4 h-4 shrink-0" aria-hidden="true" />
            <span
              v-if="secondaryBadgeTotal > 0"
              class="absolute -top-1 -right-1.5 min-w-4 h-4 px-0.5 bg-amber-500 text-botex-950 text-xs font-mono font-bold rounded-full flex items-center justify-center"
              aria-hidden="true"
            >
              {{ secondaryBadgeTotal }}
            </span>
          </div>
          <span class="mt-0.5 truncate w-full text-center text-xs tracking-tight leading-none">{{ t('nav.more') }}</span>
        </button>
      </nav>

      <div
        v-if="showMobileMore"
        class="md:hidden fixed inset-0 z-50 bg-black/60"
        role="presentation"
        @click="showMobileMore = false"
      >
        <div
          class="absolute inset-x-0 bottom-0 rounded-t-2xl border-t border-botex-700 bg-botex-900 p-3 pb-safe shadow-2xl"
          role="dialog"
          :aria-label="t('nav.more')"
          @click.stop
        >
          <div class="mx-auto mb-2 h-1 w-10 rounded-full bg-botex-700" aria-hidden="true"></div>
          <div class="grid grid-cols-2 gap-2">
            <button
              v-for="item in secondaryNavItems"
              :key="item.id"
              type="button"
              :aria-label="navAriaLabel(item)"
              :aria-current="currentView === item.id ? 'page' : undefined"
              class="min-h-[48px] rounded-lg border border-botex-800 bg-botex-950 px-3 py-2 text-left text-xs font-medium text-slate-200 transition hover:border-sky-500/40 hover:bg-botex-800 flex items-center gap-2"
              @click="currentView = item.id; showMobileMore = false"
            >
              <component :is="item.icon" class="w-4 h-4 shrink-0 text-sky-400" aria-hidden="true" />
              <span class="truncate">
                {{ t(item.labelKey) }}
                <span v-if="item.id === 'truth' && navBadgeCount(item) > 0" class="block text-[11px] font-normal text-amber-300/80">{{ t('nav.truth.pending') }}</span>
              </span>
              <span
                v-if="navBadgeCount(item) > 0"
                class="ml-auto min-w-5 h-5 px-1 bg-amber-500 text-botex-950 text-xs font-mono font-bold rounded-full flex items-center justify-center shrink-0"
                aria-hidden="true"
              >
                {{ navBadgeCount(item) }}
              </span>
            </button>
          </div>
        </div>
      </div>
    </main>

    <!-- Global Operator Approval Modal -->
    <ApprovalModal
      :is-open="Boolean(activeModalAction)"
      :action="activeModalAction"
      @close="approvalsStore.closeModal"
      @decide="onModalDecide"
    />

    <!-- Swarm Watch: in-app toasts for finished, blocked and approval-pending work -->
    <ToastStack />

    <!-- Polite live region for realtime announcements (focus never moves) -->
    <div class="sr-only" aria-live="polite" aria-atomic="true">{{ announcement }}</div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch, onMounted, onUnmounted, defineAsyncComponent } from 'vue'
import { storeToRefs } from 'pinia'
import { authError } from './api/client'
import { useAuthStore } from './stores/auth'
import { useApprovalsStore } from './stores/approvals'
import { useTruthReviewStore } from './stores/truthReview'
import { useChatStore } from './stores/chat'
import { useWalletStore } from './stores/wallet'
import { useThemeStore } from './stores/theme'
import { useSwarmStore } from './stores/swarm'
import { useNotificationsStore } from './stores/notifications'
import { useAnnouncer } from './composables/useAnnouncer'
import { useI18n } from './i18n'
import { isSkipLinkHash, parseHashRoute } from './utils/hashRoute'
import ChatView from './views/ChatView.vue'
import ApprovalModal from './components/approvals/ApprovalModal.vue'
import ToastStack from './components/common/ToastStack.vue'
import {
  MessageSquare as MessageSquareIcon,
  Cpu as CpuIcon,
  Bot as BotIcon,
  Server as ServerIcon,
  Hash as HashIcon,
  ShieldAlert as ShieldAlertIcon,
  Sparkles as SparklesIcon,
  Database as DatabaseIcon,
  Wallet as WalletIcon,
  Settings as SettingsIcon,
  AlertTriangle as AlertTriangleIcon,
  Sun as SunIcon,
  Moon as MoonIcon,
  Menu as MenuIcon
} from 'lucide-vue-next'

const TasksView = defineAsyncComponent(() => import('./views/TasksView.vue'))
const BotsView = defineAsyncComponent(() => import('./views/BotsView.vue'))
const HostsView = defineAsyncComponent(() => import('./views/HostsView.vue'))
const ChannelsView = defineAsyncComponent(() => import('./views/ChannelsView.vue'))
const ApprovalsView = defineAsyncComponent(() => import('./views/ApprovalsView.vue'))
const TruthReviewView = defineAsyncComponent(() => import('./views/TruthReviewView.vue'))
const MemoryView = defineAsyncComponent(() => import('./views/MemoryView.vue'))
const WalletView = defineAsyncComponent(() => import('./views/WalletView.vue'))
const SettingsView = defineAsyncComponent(() => import('./views/SettingsView.vue'))

const authStore = useAuthStore()
const approvalsStore = useApprovalsStore()
const truthStore = useTruthReviewStore()
const chatStore = useChatStore()
const walletStore = useWalletStore()
const themeStore = useThemeStore()
const swarm = useSwarmStore()
const notifications = useNotificationsStore()
const { lang, setUiLang, t } = useI18n()
const { message: announcement } = useAnnouncer()

const { count: approvalsCount, activeModalAction } = storeToRefs(approvalsStore)
const { count: truthCount } = storeToRefs(truthStore)
const { wsStatus } = storeToRefs(authStore)
const { isBudgetLow } = storeToRefs(walletStore)

const navItems = [
  { id: 'chat', labelKey: 'nav.chat', shortKey: 'nav.chat.short', icon: MessageSquareIcon },
  { id: 'tasks', labelKey: 'nav.tasks', shortKey: 'nav.tasks.short', icon: CpuIcon },
  { id: 'bots', labelKey: 'nav.bots', shortKey: 'nav.bots.short', icon: BotIcon },
  { id: 'hosts', labelKey: 'nav.hosts', shortKey: 'nav.hosts.short', icon: ServerIcon },
  { id: 'channels', labelKey: 'nav.channels', shortKey: 'nav.channels.short', icon: HashIcon },
  { id: 'approvals', labelKey: 'nav.approvals', shortKey: 'nav.approvals.short', icon: ShieldAlertIcon },
  { id: 'truth', labelKey: 'nav.truth', shortKey: 'nav.truth.short', icon: SparklesIcon },
  { id: 'memory', labelKey: 'nav.memory', shortKey: 'nav.memory.short', icon: DatabaseIcon },
  { id: 'wallet', labelKey: 'nav.wallet', shortKey: 'nav.wallet.short', icon: WalletIcon },
  { id: 'settings', labelKey: 'nav.settings', shortKey: 'nav.settings.short', icon: SettingsIcon }
]

const viewIds = new Set(navItems.map((item) => item.id))

function viewFromHash(): string {
  return parseHashRoute(window.location.hash, viewIds).view
}

// The skip link must never write #main-content into the location hash: the hash
// router would treat it as an unknown route and fall back to the chat view,
// ejecting keyboard users out of the view they were reading.
function onSkipToContent(e: MouseEvent) {
  e.preventDefault()
  const el = document.getElementById('main-content')
  if (!el) return
  el.focus()
  el.scrollIntoView()
}

// Initialized straight from the URL hash so deep links render the target view
// on first paint instead of flashing the chat fallback and correcting after mount.
const currentView = ref<string>(viewFromHash())
const sidebarCollapsed = ref<boolean>(false)
const showMobileMore = ref<boolean>(false)
let stopSwarmRealtime: (() => void) | null = null
let stopNotifications: (() => void) | null = null

const primaryNavIds = new Set(['chat', 'tasks', 'approvals', 'memory', 'wallet'])
const primaryNavItems = navItems.filter((item) => primaryNavIds.has(item.id))
const secondaryNavItems = navItems.filter((item) => !primaryNavIds.has(item.id))

function navBadgeCount(item: { id: string }): number {
  if (item.id === 'truth') return truthCount.value
  if (item.id === 'approvals') return approvalsCount.value
  return 0
}

const secondaryBadgeTotal = computed(() =>
  secondaryNavItems.reduce((sum, item) => sum + navBadgeCount(item), 0)
)

function onHashChange() {
  // The skip link's target is an anchor, not a route: never let it eject the user from the view.
  if (isSkipLinkHash(window.location.hash)) return
  const view = viewFromHash()
  if (currentView.value !== view) currentView.value = view
}

watch(currentView, (view) => {
  const current = parseHashRoute(window.location.hash, viewIds)
  if (current.view !== view) {
    // Preserve query params when staying on the same deep-linked view; reset on tab switch.
    window.location.hash = `#${view}`
  }
})

const backendHost = computed(() => {
  return authStore.backendUrl.replace(/^https?:\/\//, '')
})

const appVersion = computed(() => {
  return authStore.healthData?.version ? `v${authStore.healthData.version}` : 'v2.3.0'
})

const isCheckingUpdate = ref(false)
const updateStatusMessage = ref('')

async function checkForAppUpdate() {
  if (isCheckingUpdate.value) return
  isCheckingUpdate.value = true
  updateStatusMessage.value = lang.value === 'pl' ? 'Sprawdzam...' : 'Checking...'
  try {
    await authStore.checkHealth()
    if (typeof window !== 'undefined' && window.__checkPwaUpdate) {
      await window.__checkPwaUpdate()
    }
    updateStatusMessage.value = lang.value === 'pl' ? 'Aktualna' : 'Up to date'
  } catch {
    updateStatusMessage.value = lang.value === 'pl' ? 'Błąd' : 'Error'
  } finally {
    setTimeout(() => {
      isCheckingUpdate.value = false
      updateStatusMessage.value = ''
    }, 2500)
  }
}

function navAriaLabel(item: (typeof navItems)[number]): string {
  let label = t(item.labelKey)
  if (item.id === 'approvals' && approvalsCount.value > 0) label += ` (${approvalsCount.value})`
  else if (item.id === 'truth' && truthCount.value > 0) label += ` — ${truthCount.value} ${t('nav.truth.pending')}`
  else if (item.id === 'wallet' && isBudgetLow.value) label += ` — ${t('app.budget.low')}`
  return label
}

const wsColorClass = computed(() => {
  switch (wsStatus.value) {
    case 'CONNECTED':
      return 'text-emerald-400'
    case 'CONNECTING':
    case 'RECONNECTING':
      return 'text-amber-300'
    default:
      return 'text-slate-300'
  }
})

function toggleLang() {
  setUiLang(lang.value === 'en' ? 'pl' : 'en')
}

function toggleTheme() {
  themeStore.toggleMode()
}

onMounted(() => {
  currentView.value = viewFromHash()
  window.addEventListener('hashchange', onHashChange)
  authStore.init()
  approvalsStore.init()
  truthStore.init()
  chatStore.init()
  walletStore.fetchWallet()
  stopSwarmRealtime = swarm.initRealtime()
  stopNotifications = notifications.init()
})

onUnmounted(() => {
  window.removeEventListener('hashchange', onHashChange)
  stopSwarmRealtime?.()
  stopSwarmRealtime = null
  stopNotifications?.()
  stopNotifications = null
})

function onNavigate(viewName: string) {
  currentView.value = viewName
}

async function onModalDecide(actionId: string, approved: boolean, reason: string, remember: boolean) {
  await approvalsStore.decide(actionId, {
    approved,
    reason,
    remember
  })
}
</script>
