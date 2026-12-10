<template>
  <div class="h-full overflow-y-auto bg-botex-950 p-4 sm:p-6 space-y-6">
    <!-- View Header -->
    <div class="border-b border-botex-800 pb-4">
      <h2 class="text-xl font-bold text-slate-100 flex items-center space-x-2">
        <SettingsIcon class="w-5 h-5 text-cyan-400" aria-hidden="true" />
        <span>{{ t('settingsTitle') }}</span>
      </h2>
      <p class="text-xs text-slate-300 mt-1">
        {{ t('settingsSubtitle') }}
      </p>
    </div>

    <!-- Connection & Auth Card -->
    <div class="rounded-xl border border-botex-800 bg-botex-900 p-5 space-y-5 shadow-sm">
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-botex-800 pb-3">
        <div class="flex items-center space-x-2">
          <ServerIcon class="w-4 h-4 text-cyan-400" aria-hidden="true" />
          <h3 class="text-sm font-semibold text-slate-100">{{ t('backendConnection') }}</h3>
        </div>
        <Badge :variant="authStore.isServerHealthy ? 'success' : 'danger'">
          {{ authStore.isServerHealthy ? (locale === 'pl' ? 'Połączono' : 'Connected') : (locale === 'pl' ? 'Brak połączenia' : 'Unreachable') }}
        </Badge>
      </div>

      <!-- Backend URL Input -->
      <div>
        <div class="mb-1 flex items-center justify-between">
          <label for="settings-backend-url" class="text-xs font-medium text-slate-200">{{ t('settings.backend_url') }}</label>
          <button
            type="button"
            class="min-h-[44px] lg:min-h-[36px] inline-flex items-center text-xs text-cyan-300 hover:text-cyan-200"
            @click="urlInput = 'http://127.0.0.1:8000'"
          >
            {{ locale === 'pl' ? 'Przywróć lokalny adres' : 'Reset to Local Default' }}
          </button>
        </div>
        <input
          id="settings-backend-url"
          v-model="urlInput"
          type="text"
          placeholder="http://127.0.0.1:8000"
          class="w-full min-h-[44px] lg:min-h-[36px] bg-botex-950 border border-botex-700 rounded-lg px-3 py-2 text-base sm:text-xs font-mono text-slate-100 focus:outline-none focus:border-cyan-500"
        />
        <p class="text-xs text-slate-300 mt-1">
          {{ locale === 'pl' ? 'Adres bramki FastAPI obsługującej REST, Remote MCP i WebSockets.' : 'FastAPI gateway address serving REST endpoints, Remote MCP, and WebSockets.' }}
        </p>
      </div>

      <!-- Master Bearer Token Input -->
      <div>
        <label for="settings-token" class="block text-xs font-medium text-slate-200 mb-1 flex items-center justify-between">
          <span>{{ t('settings.token') }}</span>
          <span class="text-slate-300 font-normal">
            {{ locale === 'pl' ? 'Opcjonalny w trybie lokalnym' : 'Optional on localhost' }}
          </span>
        </label>
        <div class="relative">
          <input
            id="settings-token"
            v-model="tokenInput"
            :type="showToken ? 'text' : 'password'"
            :placeholder="locale === 'pl' ? 'Zostaw puste lokalnie lub wpisz token dostępowy' : 'Leave blank on localhost or enter bearer token'"
            class="w-full min-h-[44px] lg:min-h-[36px] bg-botex-950 border border-botex-700 rounded-lg px-3 py-2 pr-10 text-base sm:text-xs font-mono text-slate-100 placeholder-slate-400 focus:outline-none focus:border-cyan-500"
          />
          <button
            type="button"
            class="absolute inset-y-0 right-0 w-11 flex items-center justify-center text-slate-300 hover:text-white"
            :aria-label="showToken ? (locale === 'pl' ? 'Ukryj token' : 'Hide token') : (locale === 'pl' ? 'Pokaż token' : 'Show token')"
            :aria-pressed="showToken"
            @click="showToken = !showToken"
          >
            <EyeOffIcon v-if="showToken" class="w-4 h-4" aria-hidden="true" />
            <EyeIcon v-else class="w-4 h-4" aria-hidden="true" />
          </button>
        </div>
        <p class="text-xs text-slate-300 mt-1">
          {{ locale === 'pl' ? 'Zapisywany w localStorage przeglądarki i wysyłany w nagłówkach HTTP/WS.' : 'Saved in browser localStorage and sent with HTTP and WebSocket requests.' }}
        </p>
      </div>

      <!-- Action Buttons -->
      <div class="pt-2 flex flex-wrap items-center justify-between gap-3 border-t border-botex-800">
        <div class="flex items-center space-x-2">
          <Button
            variant="primary"
            size="sm"
            @click="saveSettings"
          >
            {{ t('saveConfig') }}
          </Button>
          <Button
            variant="secondary"
            size="sm"
            :loading="testingConnection"
            @click="testConnection"
          >
            {{ t('testConnection') }}
          </Button>
          <a
            :href="`${authStore.backendUrl.replace(/\/+$/, '')}/docs`"
            target="_blank"
            rel="noopener noreferrer"
            class="min-h-[44px] lg:min-h-[36px] inline-flex items-center px-3 rounded-lg text-xs font-medium text-cyan-300 hover:text-cyan-200 bg-botex-950 hover:bg-botex-800 border border-botex-700 transition"
          >
            <ExternalLinkIcon class="w-3.5 h-3.5 mr-1.5" aria-hidden="true" />
            {{ locale === 'pl' ? 'Dokumentacja API' : 'API Docs' }}
          </a>
        </div>

        <span v-if="saveMessage" role="status" class="text-xs text-emerald-300 animate-fadeIn">
          {{ saveMessage }}
        </span>
      </div>

      <!-- Probe Result Banner -->
      <div v-if="testResult" :role="testResult.ok ? 'status' : 'alert'" :class="['p-3 rounded-lg border text-xs', testResult.ok ? 'bg-emerald-950/40 border-emerald-700 text-emerald-200' : 'bg-rose-950/40 border-rose-700 text-rose-200']">
        <div class="font-semibold">{{ testResult.title }}</div>
        <p class="mt-0.5 font-mono text-xs">{{ testResult.detail }}</p>
      </div>
    </div>

    <!-- Interface & Language -->
    <div class="rounded-xl border border-botex-800 bg-botex-900 p-5 space-y-4 shadow-sm">
      <div class="flex items-center space-x-2 border-b border-botex-800 pb-3">
        <PaletteIcon class="w-4 h-4 text-cyan-400" aria-hidden="true" />
        <h3 class="text-sm font-semibold text-slate-100">{{ t('interfaceLanguage') }}</h3>
      </div>

      <div class="flex flex-wrap items-center justify-between gap-3">
        <div>
          <span class="text-xs font-medium text-slate-100">{{ locale === 'pl' ? 'Język interfejsu' : 'UI Language' }}</span>
          <p class="text-xs text-slate-300">
            {{ locale === 'pl' ? 'Polski (miodkuj) lub angielski (humanify).' : 'Switch between English (technical) and Polish.' }}
          </p>
        </div>
        <div class="flex items-center bg-botex-950 p-1 rounded-lg border border-botex-800 space-x-1">
          <button
            type="button"
            :aria-pressed="locale === 'en'"
            :class="[
              'min-h-[44px] lg:min-h-[36px] px-3 py-1 rounded text-xs font-mono font-semibold transition',
              locale === 'en' ? 'bg-botex-800 text-cyan-200 border border-cyan-500/30' : 'text-slate-300 hover:text-white'
            ]"
            @click="setLocale('en')"
          >
            English (EN)
          </button>
          <button
            type="button"
            :aria-pressed="locale === 'pl'"
            :class="[
              'min-h-[44px] lg:min-h-[36px] px-3 py-1 rounded text-xs font-mono font-semibold transition',
              locale === 'pl' ? 'bg-botex-800 text-cyan-200 border border-cyan-500/30' : 'text-slate-300 hover:text-white'
            ]"
            @click="setLocale('pl')"
          >
            Polski (PL)
          </button>
        </div>
      </div>

      <!-- Skin Selector (Operate Modes) -->
      <div class="pt-3 border-t border-botex-800 space-y-3">
        <div>
          <span class="text-xs font-medium text-slate-100">{{ locale === 'pl' ? 'Motyw i Skin Operacyjny' : 'Operational Skin & Theme' }}</span>
          <p class="text-xs text-slate-300">
            {{ locale === 'pl' ? 'Wybierz jeden z 5 zoptymalizowanych skinów środowiska BoteX.' : 'Select one of 5 tailored operating skins for BoteX.' }}
          </p>
        </div>

        <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2.5">
          <button
            v-for="s in themeStore.skins"
            :key="s.id"
            type="button"
            :aria-pressed="themeStore.currentSkinId === s.id"
            :class="[
              'p-3 rounded-lg border text-left transition relative flex flex-col justify-between space-y-2',
              themeStore.currentSkinId === s.id
                ? 'bg-botex-800 border-cyan-400/80 shadow-sm ring-1 ring-cyan-500/20'
                : 'bg-botex-950 border-botex-800 hover:border-botex-700 hover:bg-botex-900/50'
            ]"
            @click="themeStore.setSkin(s.id)"
          >
            <div class="flex items-center justify-between">
              <div class="flex items-center space-x-2">
                <span
                  class="w-3.5 h-3.5 rounded-full border border-white/20 shrink-0"
                  :style="{ backgroundColor: s.accentColor }"
                  aria-hidden="true"
                ></span>
                <span class="text-xs font-semibold text-slate-100">
                  {{ locale === 'pl' ? s.namePl : s.name }}
                </span>
              </div>
              <span
                v-if="themeStore.currentSkinId === s.id"
                class="text-xs font-mono font-bold text-cyan-300"
              >
                ACTIVE
              </span>
            </div>
            <p class="text-xs text-slate-300 leading-relaxed">
              {{ locale === 'pl' ? s.descriptionPl : s.description }}
            </p>
          </button>
        </div>
      </div>
    </div>

    <!-- Swarm Watch: one notification policy for this app and the desktop HUD -->
    <div class="rounded-xl border border-botex-800 bg-botex-900 p-5 space-y-4 shadow-sm">
      <div class="flex items-center space-x-2 border-b border-botex-800 pb-3">
        <BellRingIcon class="w-4 h-4 text-cyan-400" aria-hidden="true" />
        <h3 class="text-sm font-semibold text-slate-100">{{ t('settings.watch.title') }}</h3>
        <span v-if="watchSaveState" class="ml-auto text-xs text-slate-300" role="status">{{ watchSaveState }}</span>
      </div>
      <p class="text-xs text-slate-300">{{ t('settings.watch.subtitle') }}</p>

      <div
        v-if="watchPolicyError"
        role="alert"
        class="p-3 rounded-lg border text-xs bg-rose-950/40 border-rose-700 text-rose-200 flex flex-wrap items-center justify-between gap-3"
      >
        <span class="min-w-0 break-words font-mono">
          {{ t(watchSaveFailed ? 'settings.watch.save_failed' : 'settings.watch.load_failed') }}
          {{ apiErrorMessage(watchPolicyError, t) }}
        </span>
        <button type="button" class="shrink-0 underline hover:text-white min-h-[44px] px-2" @click="refreshWatchPolicy">
          {{ t('refresh') }}
        </button>
      </div>

      <div class="space-y-1">
        <label class="flex items-center justify-between gap-3 cursor-pointer min-h-[44px] lg:min-h-[36px]">
          <span class="min-w-0 text-xs font-medium text-slate-100">{{ t('settings.watch.enabled') }}</span>
          <input
            type="checkbox"
            class="h-5 w-5 shrink-0 rounded border-botex-700 bg-botex-900 text-cyan-500"
            :checked="watchPolicy.enabled"
            :disabled="watchSaving"
            @change="setWatchPolicy({ enabled: ($event.target as HTMLInputElement).checked })"
          />
        </label>

        <label class="flex items-center justify-between gap-3 cursor-pointer min-h-[44px] lg:min-h-[36px]">
          <span class="min-w-0">
            <span class="block text-xs font-medium text-slate-100">{{ t('settings.watch.dnd') }}</span>
            <span class="block text-xs text-slate-300">{{ t('settings.watch.dnd.hint') }}</span>
          </span>
          <input
            type="checkbox"
            class="h-5 w-5 shrink-0 rounded border-botex-700 bg-botex-900 text-cyan-500"
            :checked="watchPolicy.dnd"
            :disabled="watchSaving"
            @change="setWatchPolicy({ dnd: ($event.target as HTMLInputElement).checked })"
          />
        </label>

        <label class="flex items-center justify-between gap-3 cursor-pointer min-h-[44px] lg:min-h-[36px]">
          <span class="min-w-0">
            <span class="block text-xs font-medium text-slate-100">{{ t('settings.watch.bystander') }}</span>
            <span class="block text-xs text-slate-300">{{ t('settings.watch.bystander.hint') }}</span>
          </span>
          <input
            type="checkbox"
            class="h-5 w-5 shrink-0 rounded border-botex-700 bg-botex-900 text-cyan-500"
            :checked="watchPolicy.bystander_privacy"
            :disabled="watchSaving"
            @change="setWatchPolicy({ bystander_privacy: ($event.target as HTMLInputElement).checked })"
          />
        </label>
      </div>

      <div class="space-y-2">
        <span class="block text-xs font-medium text-slate-100">{{ t('settings.watch.quiet_hours') }}</span>
        <div class="grid grid-cols-2 gap-3 sm:max-w-sm">
          <div>
            <label for="watch-quiet-start" class="mb-1 block font-mono text-xs text-slate-400">
              {{ t('settings.watch.quiet_hours.start') }}
            </label>
            <input
              id="watch-quiet-start"
              type="time"
              :value="watchPolicy.quiet_hours_start ?? ''"
              :disabled="watchSaving"
              class="min-h-[44px] w-full rounded-lg border border-botex-700 bg-botex-950 px-2.5 py-1.5 font-mono text-base text-slate-100 focus:border-cyan-500 focus:outline-none disabled:opacity-50 sm:text-xs lg:min-h-[36px]"
              @change="setWatchPolicy({ quiet_hours_start: ($event.target as HTMLInputElement).value || null })"
            />
          </div>
          <div>
            <label for="watch-quiet-end" class="mb-1 block font-mono text-xs text-slate-400">
              {{ t('settings.watch.quiet_hours.end') }}
            </label>
            <input
              id="watch-quiet-end"
              type="time"
              :value="watchPolicy.quiet_hours_end ?? ''"
              :disabled="watchSaving"
              class="min-h-[44px] w-full rounded-lg border border-botex-700 bg-botex-950 px-2.5 py-1.5 font-mono text-base text-slate-100 focus:border-cyan-500 focus:outline-none disabled:opacity-50 sm:text-xs lg:min-h-[36px]"
              @change="setWatchPolicy({ quiet_hours_end: ($event.target as HTMLInputElement).value || null })"
            />
          </div>
        </div>
        <p class="text-xs text-slate-300">{{ t('settings.watch.quiet_hours.hint') }}</p>
      </div>

      <fieldset class="space-y-2" :disabled="watchSaving">
        <legend class="text-xs font-medium text-slate-100">{{ t('settings.watch.kinds') }}</legend>
        <div class="grid grid-cols-1 sm:grid-cols-3 gap-2">
          <label
            v-for="option in watchKindOptions"
            :key="option.value"
            class="flex items-center space-x-2 cursor-pointer min-h-[44px] lg:min-h-[36px] rounded-lg border border-botex-800 bg-botex-950 px-3 text-slate-200"
          >
            <input
              type="checkbox"
              class="h-5 w-5 shrink-0 rounded border-botex-700 bg-botex-900 text-cyan-500"
              :checked="watchPolicy.allowed_kinds.includes(option.value)"
              @change="toggleWatchKind(option.value, ($event.target as HTMLInputElement).checked)"
            />
            <span class="text-xs">{{ t(option.labelKey) }}</span>
          </label>
        </div>
      </fieldset>

      <div class="pt-3 border-t border-botex-800 space-y-2">
        <div class="flex flex-wrap items-center justify-between gap-3">
          <div class="min-w-0">
            <span class="block text-xs font-medium text-slate-100">{{ t('settings.watch.browser') }}</span>
            <p class="text-xs text-slate-300">{{ t('settings.watch.browser.hint') }}</p>
          </div>
          <span v-if="browserPermission === 'unsupported'" class="text-xs font-mono text-amber-300">
            {{ t('settings.watch.browser.unsupported') }}
          </span>
          <template v-else-if="browserOptIn">
            <span
              class="text-xs font-mono"
              :class="browserPermission === 'granted' ? 'text-emerald-300' : 'text-amber-300'"
            >
              {{ browserPermission === 'granted' ? t('settings.watch.browser.enabled') : t('settings.watch.browser.denied') }}
            </span>
            <Button variant="secondary" size="sm" @click="notifications.disableBrowserNotifications()">
              {{ t('settings.watch.browser.disable') }}
            </Button>
          </template>
          <Button
            v-else
            variant="primary"
            size="sm"
            :loading="enablingBrowserNotifications"
            @click="enableBrowserNotifications"
          >
            {{ t('settings.watch.browser.enable') }}
          </Button>
        </div>
      </div>
    </div>

    <!-- Progressive Web App Info -->
    <div class="rounded-xl border border-botex-800 bg-botex-900 p-5 space-y-4 shadow-sm">
      <div class="flex items-center justify-between border-b border-botex-800 pb-3">
        <div class="flex items-center space-x-2">
          <SmartphoneIcon class="w-4 h-4 text-cyan-400" aria-hidden="true" />
          <h3 class="text-sm font-semibold text-slate-100">{{ t('settings.pwa_runtime') }}</h3>
        </div>
        <div class="flex items-center space-x-2">
          <span v-if="pwaUpdateMsg" role="status" class="text-xs text-amber-300 font-mono">{{ pwaUpdateMsg }}</span>
          <Button variant="secondary" size="sm" :loading="checkingPwa" @click="checkPwaUpdate">
            <RefreshCwIcon class="w-3.5 h-3.5 mr-1" aria-hidden="true" />
            <span>{{ locale === 'pl' ? 'Sprawdź aktualizacje PWA' : 'Check PWA Update' }}</span>
          </Button>
        </div>
      </div>

      <div class="grid grid-cols-2 sm:grid-cols-4 gap-3 text-xs font-mono">
        <div class="p-3 bg-botex-950 rounded-lg border border-botex-800">
          <span class="block text-xs text-slate-300 uppercase">{{ t('settings.app_version') }}</span>
          <span class="text-sky-300 font-semibold font-mono">v{{ authStore.healthData?.version || '2.2.5' }}</span>
        </div>
        <div class="p-3 bg-botex-950 rounded-lg border border-botex-800">
          <span class="block text-xs text-slate-300 uppercase">{{ t('settings.service_worker') }}</span>
          <span class="text-emerald-300 font-semibold">{{ t('settings.active_precached') }}</span>
        </div>
        <div class="p-3 bg-botex-950 rounded-lg border border-botex-800">
          <span class="block text-xs text-slate-300 uppercase">{{ t('settings.display_mode') }}</span>
          <span class="text-cyan-300 font-semibold">{{ t('settings.standalone_shell') }}</span>
        </div>
        <div class="p-3 bg-botex-950 rounded-lg border border-botex-800">
          <span class="block text-xs text-slate-300 uppercase">{{ t('settings.network_mode') }}</span>
          <span :class="authStore.isOnline ? 'text-emerald-300' : 'text-amber-300'" class="font-semibold">
            {{ authStore.isOnline ? 'Online' : 'Offline Shell' }}
          </span>
        </div>
      </div>
    </div>

    <!-- Server-Side Skills Catalog (Skill Vault) -->
    <div class="rounded-xl border border-botex-800 bg-botex-900 p-5 space-y-4 shadow-sm">
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-botex-800 pb-3">
        <div>
          <div class="flex items-center space-x-2">
            <BookOpenIcon class="w-4 h-4 text-cyan-400" aria-hidden="true" />
            <h3 class="text-sm font-semibold text-slate-100">
              {{ locale === 'pl' ? 'Katalog Skilli BoteX (Skill Vault & L0 Triage)' : 'Server-Side Skills Catalog (Skill Vault)' }}
            </h3>
            <Badge variant="info">{{ skillsList.length }}</Badge>
          </div>
          <p class="text-xs text-slate-300 mt-0.5">
            {{ locale === 'pl'
              ? 'Skille zainstalowane po stronie serwera / VPS, automatycznie dobierane podczas L0 Triage i zarządzane przez Bielika.'
              : 'Server-side skills automatically injected during L0 Triage and administered via Chat or REST.' }}
          </p>
        </div>

        <div class="flex items-center space-x-2">
          <Button variant="secondary" size="sm" :loading="skillsLoading" @click="fetchSkills">
            <RefreshCwIcon class="w-3.5 h-3.5 mr-1" aria-hidden="true" />
            <span>{{ locale === 'pl' ? 'Odśwież' : 'Refresh' }}</span>
          </Button>
          <Button variant="primary" size="sm" @click="showInstallSkillModal = true">
            <PlusIcon class="w-3.5 h-3.5 mr-1" aria-hidden="true" />
            <span>{{ locale === 'pl' ? 'Zainstaluj Skill' : 'Install Skill' }}</span>
          </Button>
        </div>
      </div>

      <div v-if="skillStatusBanner" :role="skillStatusBanner.ok ? 'status' : 'alert'" :class="[
        'p-3 rounded-lg border text-xs',
        skillStatusBanner.ok
          ? 'bg-emerald-950/40 border-emerald-700 text-emerald-200'
          : 'bg-rose-950/40 border-rose-700 text-rose-200'
      ]">
        {{ skillStatusBanner.message }}
      </div>

      <div v-if="skillsLoading && skillsList.length === 0" class="text-xs text-slate-400 py-4 text-center font-mono">
        {{ locale === 'pl' ? 'Ładowanie katalogu skilli...' : 'Loading installed skills...' }}
      </div>

      <div v-else-if="skillsList.length === 0" class="p-6 rounded-lg bg-botex-950 border border-botex-800 text-center text-xs text-slate-400">
        {{ locale === 'pl' ? 'Brak zainstalowanych skilli w katalogu serwera.' : 'No server-side skills installed yet.' }}
      </div>

      <div v-else class="grid grid-cols-1 gap-3">
        <div
          v-for="sk in skillsList"
          :key="sk.name"
          class="p-4 rounded-lg bg-botex-950 border border-botex-800 hover:border-botex-700 transition space-y-2.5"
        >
          <div class="flex flex-wrap items-start justify-between gap-2">
            <div class="space-y-1">
              <div class="flex flex-wrap items-center gap-2">
                <span class="text-xs font-mono font-bold text-cyan-300">{{ sk.name }}</span>
                <span class="px-1.5 py-0.5 rounded text-xs font-mono bg-botex-800 text-slate-200 border border-botex-700">
                  v{{ sk.version || '1.0.0' }}
                </span>
                <span
                  v-for="tax in sk.taxonomy"
                  :key="tax"
                  class="px-1.5 py-0.5 rounded text-xs uppercase font-mono bg-cyan-950/60 text-cyan-300 border border-cyan-800/60"
                >
                  {{ tax }}
                </span>
                <span
                  v-if="sk.audit_verdict === 'PASS'"
                  class="px-1.5 py-0.5 rounded text-xs font-mono bg-emerald-950/60 text-emerald-300 border border-emerald-700/60 flex items-center gap-1"
                  :title="sk.audit_scanner ? `Audited by ${sk.audit_scanner} (Score: ${sk.audit_risk_score ?? 0})` : 'Verified'"
                >
                  ✓ {{ locale === 'pl' ? 'Zweryfikowany' : 'Verified' }} (Score: {{ sk.audit_risk_score ?? 0 }})
                </span>
                <span
                  v-else-if="sk.audit_verdict === 'UNVERIFIED_NO_SCANNER'"
                  class="px-1.5 py-0.5 rounded text-xs font-mono bg-slate-800 text-slate-400 border border-slate-700"
                  :title="t('settings.scanner_unavailable')"
                >
                  {{ locale === 'pl' ? 'Niezweryfikowany' : 'Unverified' }}
                </span>
                <span
                  v-else-if="sk.audit_verdict"
                  class="px-1.5 py-0.5 rounded text-xs font-mono bg-amber-950/60 text-amber-300 border border-amber-700/60"
                >
                  {{ sk.audit_verdict }}
                </span>
              </div>
              <p class="text-xs text-slate-200">{{ sk.description }}</p>
            </div>

            <div class="flex items-center space-x-1.5 shrink-0">
              <button
                type="button"
                class="min-h-[44px] lg:min-h-[36px] px-2.5 py-1 rounded text-xs font-medium text-cyan-300 hover:text-cyan-200 bg-botex-900 hover:bg-botex-800 border border-botex-700 transition"
                @click="openSkillPreview(sk.name)"
              >
                {{ locale === 'pl' ? 'Podgląd SKILL.md' : 'Inspect' }}
              </button>
              <button
                v-if="confirmDeleteSkill !== sk.name"
                type="button"
                class="min-h-[44px] lg:min-h-[36px] min-w-[44px] lg:min-w-[36px] px-2 py-1 rounded text-xs font-medium text-rose-400 hover:text-rose-300 bg-botex-900 hover:bg-rose-950/50 border border-rose-900/50 transition flex items-center justify-center"
                @click="confirmDeleteSkill = sk.name"
                :title="locale === 'pl' ? 'Usuń skill' : 'Delete skill'"
                :aria-label="`${locale === 'pl' ? 'Usuń skill' : 'Delete skill'}: ${sk.name}`"
              >
                <Trash2Icon class="w-3.5 h-3.5" aria-hidden="true" />
              </button>
              <template v-else>
                <button
                  type="button"
                  class="min-h-[44px] lg:min-h-[36px] px-2.5 py-1 rounded text-xs font-semibold bg-rose-600 hover:bg-rose-500 text-white transition"
                  @click="handleDeleteSkill(sk.name)"
                >
                  {{ locale === 'pl' ? 'Usuń' : 'Confirm' }}
                </button>
                <button
                  type="button"
                  class="min-h-[44px] lg:min-h-[36px] px-2.5 py-1 rounded text-xs bg-botex-800 text-slate-300 hover:bg-botex-700 transition"
                  @click="confirmDeleteSkill = null"
                >
                  {{ locale === 'pl' ? 'Anuluj' : 'Cancel' }}
                </button>
              </template>
            </div>
          </div>

          <div class="flex flex-wrap items-center justify-between gap-2 pt-1 border-t border-botex-900 text-xs font-mono text-slate-400">
            <div class="flex items-center space-x-2 truncate">
              <span>{{ t('settings.origin') }}</span>
              <a
                v-if="sk.origin_repo && sk.origin_repo.startsWith('http')"
                :href="sk.origin_repo"
                target="_blank"
                rel="noopener noreferrer"
                class="text-cyan-400 hover:underline truncate max-w-xs sm:max-w-md inline-block py-1.5 -my-1.5"
              >
                {{ sk.origin_repo }}
              </a>
              <span v-else class="text-slate-300">{{ sk.origin_repo || 'builtin' }}</span>
            </div>
            <div class="flex items-center space-x-3 shrink-0">
              <span v-if="sk.commit_sha">SHA: {{ sk.commit_sha.slice(0, 7) }}</span>
              <span>{{ (sk.size_bytes / 1024).toFixed(1) }} KB</span>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- Creator Mode: Dynamic Plugins & Staging Vault -->
    <div class="rounded-xl border border-botex-800 bg-botex-900 p-5 space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-botex-800 pb-3">
        <div>
          <div class="flex flex-wrap items-center gap-2">
            <BlocksIcon class="w-4 h-4 text-cyan-400" aria-hidden="true" />
            <h3 class="text-sm font-semibold text-slate-100">
              {{ locale === 'pl' ? 'Wtyczki i poczekalnia (Creator Mode)' : 'Plugins and staging vault (Creator Mode)' }}
            </h3>
            <Badge variant="info">{{ pluginsStore.localPlugins.length + pluginsStore.globalPlugins.length }}</Badge>
            <Badge v-if="pluginsStore.stagedCount > 0" variant="warning">
              {{ pluginsStore.stagedCount }} {{ locale === 'pl' ? 'do decyzji' : 'pending' }}
            </Badge>
          </div>
          <p class="text-xs text-slate-300 mt-0.5">
            {{ locale === 'pl'
              ? 'Skrypty napisane przez agentów w trakcie zadań. Po zatwierdzeniu trafiają do katalogu projektu lub katalogu globalnego.'
              : 'Scripts written by agents during tasks. Approved scripts move to your project or global vault.' }}
          </p>
        </div>

        <Button variant="secondary" size="sm" :loading="pluginsStore.isLoading" @click="pluginsStore.fetchPlugins()">
          <RefreshCwIcon class="w-3.5 h-3.5 mr-1" aria-hidden="true" />
          <span>{{ locale === 'pl' ? 'Odśwież' : 'Refresh' }}</span>
        </Button>
      </div>

      <div v-if="pluginsStore.errorMessage" role="alert" class="p-3 rounded-lg border text-xs bg-rose-950/40 border-rose-700 text-rose-200">
        {{ apiErrorMessage(pluginsStore.errorMessage, t) }}
      </div>

      <!-- Staging Gate: pending promotion decisions -->
      <div
        v-if="pluginsStore.stagedPlugins.length > 0"
        class="p-3.5 rounded-lg border border-amber-600/50 bg-amber-950/30 space-y-3"
      >
        <h4 class="text-xs font-semibold text-amber-200">
          {{ locale === 'pl' ? 'Nowe wtyczki czekają na zatwierdzenie' : 'New plugins waiting for approval' }}
        </h4>

        <div
          v-for="pl in pluginsStore.stagedPlugins"
          :key="`staged-${pl.name}`"
          class="p-3 rounded-lg bg-botex-950 border border-amber-800/40 space-y-2"
        >
          <div class="flex flex-wrap items-center gap-2">
            <code class="text-xs font-semibold text-amber-200">{{ pl.name }}</code>
            <span
              :class="[
                'px-2 py-0.5 rounded text-xs font-medium border',
                pl.requires_net
                  ? 'bg-amber-950/60 text-amber-300 border-amber-700/60'
                  : 'bg-emerald-950/60 text-emerald-300 border-emerald-700/60'
              ]"
            >
              {{ pl.requires_net ? (locale === 'pl' ? 'Wymaga sieci' : 'Network access') : 'Offline' }}
            </span>
            <code class="text-xs text-slate-400">sha256:{{ pl.sha256.slice(0, 8) }}</code>
          </div>
          <p class="text-xs text-slate-300">{{ pl.description }}</p>
          <div class="flex flex-wrap items-center gap-2 pt-1">
            <Button variant="success" size="sm" @click="pluginsStore.resolveStagedPlugin(pl.name, 'local')">
              {{ locale === 'pl' ? 'Zapisz w projekcie' : 'Save to project' }}
            </Button>
            <Button variant="primary" size="sm" @click="pluginsStore.resolveStagedPlugin(pl.name, 'global')">
              {{ locale === 'pl' ? 'Zapisz globalnie' : 'Save globally' }}
            </Button>
            <Button variant="danger" size="sm" @click="pluginsStore.resolveStagedPlugin(pl.name, 'discard')">
              {{ locale === 'pl' ? 'Odrzuć' : 'Discard' }}
            </Button>
          </div>
        </div>
      </div>

      <!-- Vault Tabs -->
      <div class="flex items-center bg-botex-950 p-1 rounded-lg border border-botex-800 space-x-1 w-fit">
        <button
          type="button"
          :aria-pressed="activePluginTab === 'local'"
          :class="[
            'min-h-[44px] lg:min-h-[36px] px-3 py-1 rounded text-xs font-medium transition-colors',
            activePluginTab === 'local' ? 'bg-botex-800 text-cyan-200 border border-cyan-500/30' : 'text-slate-300 hover:text-white'
          ]"
          @click="activePluginTab = 'local'"
        >
          {{ locale === 'pl' ? 'W projekcie' : 'Project' }} ({{ pluginsStore.localPlugins.length }})
        </button>
        <button
          type="button"
          :aria-pressed="activePluginTab === 'global'"
          :class="[
            'min-h-[44px] lg:min-h-[36px] px-3 py-1 rounded text-xs font-medium transition-colors',
            activePluginTab === 'global' ? 'bg-botex-800 text-cyan-200 border border-cyan-500/30' : 'text-slate-300 hover:text-white'
          ]"
          @click="activePluginTab = 'global'"
        >
          {{ locale === 'pl' ? 'Globalne' : 'Global' }} ({{ pluginsStore.globalPlugins.length }})
        </button>
        <button
          type="button"
          :aria-pressed="activePluginTab === 'index'"
          :class="[
            'min-h-[44px] lg:min-h-[36px] px-3 py-1 rounded text-xs font-medium transition-colors',
            activePluginTab === 'index' ? 'bg-botex-800 text-cyan-200 border border-cyan-500/30' : 'text-slate-300 hover:text-white'
          ]"
          @click="activePluginTab = 'index'"
        >
          <code>_PLUGIN_INDEX.md</code>
        </button>
      </div>

      <!-- Local / Global Vault listing -->
      <template v-if="activePluginTab !== 'index'">
        <div v-if="pluginsStore.isLoading && activeTabPlugins.length === 0" class="text-xs text-slate-400 py-4 text-center">
          {{ locale === 'pl' ? 'Wczytuję wtyczki...' : 'Loading plugins...' }}
        </div>

        <div v-else-if="activeTabPlugins.length === 0" class="p-6 rounded-lg bg-botex-950 border border-botex-800 text-center text-xs text-slate-400">
          {{ locale === 'pl' ? 'Nie masz jeszcze zapisanych wtyczek w tym katalogu.' : 'No saved plugins in this vault yet.' }}
        </div>

        <div v-else class="grid grid-cols-1 gap-3">
          <div
            v-for="pl in activeTabPlugins"
            :key="`${activePluginTab}-${pl.name}`"
            class="p-4 rounded-lg bg-botex-950 border border-botex-800 hover:border-botex-700 transition-colors space-y-2.5"
          >
            <div class="flex flex-wrap items-center gap-2">
              <code class="text-xs font-bold text-cyan-300">{{ pl.name }}</code>
              <span
                :class="[
                  'px-2 py-0.5 rounded text-xs font-medium border',
                  pl.requires_net
                    ? 'bg-amber-950/60 text-amber-300 border-amber-700/60'
                    : 'bg-emerald-950/60 text-emerald-300 border-emerald-700/60'
                ]"
              >
                {{ pl.requires_net ? (locale === 'pl' ? 'Wymaga sieci' : 'Network access') : 'Offline' }}
              </span>
              <code class="text-xs text-slate-400">sha256:{{ pl.sha256.slice(0, 8) }}</code>
            </div>
            <p class="text-xs text-slate-200">{{ pl.description }}</p>
            <p class="text-xs text-slate-400 truncate" :title="pl.script_path"><code>{{ pl.script_path }}</code></p>

            <details class="rounded-lg bg-botex-900/60 border border-botex-800 px-3 py-2">
              <summary class="cursor-pointer text-xs font-medium text-slate-300 hover:text-cyan-300 select-none">
                {{ locale === 'pl' ? 'Parametry i przykład wywołania' : 'Parameters and usage example' }}
              </summary>
              <div class="mt-2 space-y-2">
                <div v-if="pl.example_usage?.input !== undefined">
                  <span class="block text-xs text-slate-400 mb-1">{{ locale === 'pl' ? 'Wejście (input)' : 'Example input' }}</span>
                  <pre class="p-2 rounded bg-botex-950 border border-botex-800 text-xs text-slate-200 overflow-x-auto">{{ formatJson(pl.example_usage.input) }}</pre>
                </div>
                <div v-if="pl.example_usage?.output !== undefined">
                  <span class="block text-xs text-slate-400 mb-1">{{ locale === 'pl' ? 'Wynik (output)' : 'Example output' }}</span>
                  <pre class="p-2 rounded bg-botex-950 border border-botex-800 text-xs text-slate-200 overflow-x-auto">{{ formatJson(pl.example_usage.output) }}</pre>
                </div>
                <div>
                  <span class="block text-xs text-slate-400 mb-1"><code>parameters_schema</code></span>
                  <pre class="p-2 rounded bg-botex-950 border border-botex-800 text-xs text-slate-200 overflow-x-auto">{{ formatJson(pl.parameters_schema) }}</pre>
                </div>
                <p v-if="pl.reusability" class="text-xs text-slate-300">
                  <span class="text-slate-400">{{ locale === 'pl' ? 'Tryb życia:' : 'Lifecycle:' }}</span> {{ pl.reusability }}
                </p>
              </div>
            </details>
          </div>
        </div>
      </template>

      <!-- _PLUGIN_INDEX.md inspector -->
      <div v-else class="space-y-4">
        <div v-if="pluginsStore.indexMarkdown.local" class="space-y-1.5">
          <h4 class="text-xs font-medium text-slate-300">
            <code>_PLUGIN_INDEX.md</code> ({{ locale === 'pl' ? 'katalog projektu' : 'project vault' }})
          </h4>
          <div class="rounded-lg bg-botex-950 border border-botex-800 p-4 max-h-[50dvh] overflow-y-auto">
            <MarkdownViewer :content="pluginsStore.indexMarkdown.local" />
          </div>
        </div>
        <div v-if="pluginsStore.indexMarkdown.global" class="space-y-1.5">
          <h4 class="text-xs font-medium text-slate-300">
            <code>_PLUGIN_INDEX.md</code> ({{ locale === 'pl' ? 'katalog globalny' : 'global vault' }})
          </h4>
          <div class="rounded-lg bg-botex-950 border border-botex-800 p-4 max-h-[50dvh] overflow-y-auto">
            <MarkdownViewer :content="pluginsStore.indexMarkdown.global" />
          </div>
        </div>
        <div
          v-if="!pluginsStore.indexMarkdown.local && !pluginsStore.indexMarkdown.global"
          class="p-6 rounded-lg bg-botex-950 border border-botex-800 text-center text-xs text-slate-400"
        >
          {{ locale === 'pl' ? 'Indeks _PLUGIN_INDEX.md powstanie po zapisaniu pierwszej wtyczki.' : '_PLUGIN_INDEX.md will be generated once you save your first plugin.' }}
        </div>
      </div>
    </div>

    <!-- Skill Preview Modal -->
    <Modal
      :is-open="showSkillPreviewModal"
      :title="activeSkillDetail ? `SKILL: ${activeSkillDetail.name} (v${activeSkillDetail.version})` : 'Skill Detail'"
      :subtitle="activeSkillDetail?.origin_repo || ''"
      max-width="2xl"
      @close="showSkillPreviewModal = false"
    >
      <div v-if="activeSkillDetail" class="space-y-3 text-xs">
        <p class="text-slate-300">{{ activeSkillDetail.description }}</p>
        <div class="rounded-lg bg-botex-950 border border-botex-800 p-4 max-h-[55dvh] overflow-y-auto">
          <MarkdownViewer :content="activeSkillDetail.content" />
        </div>
      </div>
      <template #footer>
        <Button variant="secondary" size="sm" @click="showSkillPreviewModal = false">
          {{ locale === 'pl' ? 'Zamknij' : 'Close' }}
        </Button>
      </template>
    </Modal>

    <!-- Install / Update Skill Modal -->
    <Modal
      :is-open="showInstallSkillModal"
      :title="locale === 'pl' ? 'Zainstaluj lub zaktualizuj Skill (VPS / BoteX)' : 'Install or Update Server-Side Skill'"
      :subtitle="locale === 'pl' ? 'Podaj link do repozytorium GitHub / pliku SKILL.md albo wklej treść Markdown.' : 'Provide a public GitHub/raw URL or paste SKILL.md Markdown content.'"
      max-width="xl"
      @close="showInstallSkillModal = false"
    >
      <form @submit.prevent="handleInstallSkill" class="space-y-3.5 text-xs">
        <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
          <div>
            <label for="skill-install-name" class="block text-slate-200 font-medium mb-1 font-mono uppercase">
              {{ locale === 'pl' ? 'Nazwa skilla (opcjonalnie z URL)' : 'Skill Name' }}
            </label>
            <input
              id="skill-install-name"
              v-model="installForm.name"
              type="text"
              placeholder="e.g. release-readiness"
              class="w-full min-h-[44px] lg:min-h-[36px] bg-botex-950 border border-botex-700 rounded-lg px-3 py-2 text-base sm:text-xs font-mono text-slate-100"
            />
          </div>
          <div>
            <label for="skill-install-version" class="block text-slate-200 font-medium mb-1 font-mono uppercase">
              {{ locale === 'pl' ? 'Wersja' : 'Version' }}
            </label>
            <input
              id="skill-install-version"
              v-model="installForm.version"
              type="text"
              placeholder="1.0.0"
              class="w-full min-h-[44px] lg:min-h-[36px] bg-botex-950 border border-botex-700 rounded-lg px-3 py-2 text-base sm:text-xs font-mono text-slate-100"
            />
          </div>
        </div>

        <div>
          <label for="skill-install-url" class="block text-slate-200 font-medium mb-1 font-mono uppercase">
            {{ locale === 'pl' ? 'Adres URL repozytorium lub pliku SKILL.md' : 'Source Repository or SKILL.md URL' }}
          </label>
          <input
            id="skill-install-url"
            v-model="installForm.source_url"
            type="text"
            placeholder="https://github.com/owner/repo/blob/main/skills/my-skill/SKILL.md"
            class="w-full min-h-[44px] lg:min-h-[36px] bg-botex-950 border border-botex-700 rounded-lg px-3 py-2 text-base sm:text-xs font-mono text-slate-100"
          />
        </div>

        <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
          <div>
            <label for="skill-install-origin" class="block text-slate-200 font-medium mb-1 font-mono uppercase">
              {{ locale === 'pl' ? 'Pochodzenie (Origin Repo)' : 'Origin Repo Label/URL' }}
            </label>
            <input
              id="skill-install-origin"
              v-model="installForm.origin_repo"
              type="text"
              placeholder="https://github.com/owner/repo"
              class="w-full min-h-[44px] lg:min-h-[36px] bg-botex-950 border border-botex-700 rounded-lg px-3 py-2 text-base sm:text-xs font-mono text-slate-100"
            />
          </div>
          <div>
            <label for="skill-install-taxonomy" class="block text-slate-200 font-medium mb-1 font-mono uppercase">
              {{ locale === 'pl' ? 'Taksonomia L0 (po przecinku)' : 'L0 Taxonomy Tags (comma-separated)' }}
            </label>
            <input
              id="skill-install-taxonomy"
              v-model="installForm.taxonomyRaw"
              type="text"
              placeholder="analysis, bugfix, test, general"
              class="w-full min-h-[44px] lg:min-h-[36px] bg-botex-950 border border-botex-700 rounded-lg px-3 py-2 text-base sm:text-xs font-mono text-slate-100"
            />
          </div>
        </div>

        <div>
          <label for="skill-install-content" class="block text-slate-200 font-medium mb-1 font-mono uppercase">
            {{ locale === 'pl' ? 'Treść SKILL.md (opcjonalnie, jeśli nie podano URL)' : 'SKILL.md Content (optional if URL provided)' }}
          </label>
          <textarea
            id="skill-install-content"
            v-model="installForm.content"
            rows="6"
            placeholder="---\nname: my-skill\ndescription: ...\n---\n# Instructions..."
            class="w-full bg-botex-950 border border-botex-700 rounded-lg p-3 text-base sm:text-xs font-mono text-slate-100"
          ></textarea>
        </div>
      </form>
      <template #footer>
        <Button variant="secondary" size="sm" @click="showInstallSkillModal = false">
          {{ locale === 'pl' ? 'Anuluj' : 'Cancel' }}
        </Button>
        <Button
          variant="primary"
          size="sm"
          :loading="installingSkill"
          @click="handleInstallSkill"
        >
          {{ locale === 'pl' ? 'Zainstaluj / Zaktualizuj' : 'Install / Update' }}
        </Button>
      </template>
    </Modal>
  </div>
</template>

<script setup lang="ts">
import { apiErrorMessage } from '../api/errors'
import { ref, computed, onMounted } from 'vue'
import { storeToRefs } from 'pinia'
import { useAuthStore } from '../stores/auth'
import { useThemeStore } from '../stores/theme'
import { usePluginsStore } from '../stores/plugins'
import { useChatStore } from '../stores/chat'
import { useWalletStore } from '../stores/wallet'
import { useNotificationsStore } from '../stores/notifications'
import { useI18n } from '../i18n'
import { api, ApiError } from '../api/client'
import type { SkillCatalogItem, SkillDetail, SwarmWatchKind, SwarmWatchPolicyPatch } from '../api/types'
import Badge from '../components/common/Badge.vue'
import Button from '../components/common/Button.vue'
import Modal from '../components/common/Modal.vue'
import MarkdownViewer from '../components/common/MarkdownViewer.vue'
import {
  Settings as SettingsIcon,
  Server as ServerIcon,
  Eye as EyeIcon,
  EyeOff as EyeOffIcon,
  Palette as PaletteIcon,
  Smartphone as SmartphoneIcon,
  BookOpen as BookOpenIcon,
  Blocks as BlocksIcon,
  BellRing as BellRingIcon,
  RefreshCw as RefreshCwIcon,
  Plus as PlusIcon,
  Trash2 as Trash2Icon,
  ExternalLink as ExternalLinkIcon
} from 'lucide-vue-next'

const authStore = useAuthStore()
const themeStore = useThemeStore()
const pluginsStore = usePluginsStore()
const chatStore = useChatStore()
const walletStore = useWalletStore()
const notifications = useNotificationsStore()
const { locale, setLocale, t } = useI18n()

const { policy: watchPolicy, policyError: watchPolicyError, savingPolicy: watchSaving, browserOptIn, permission: browserPermission } = storeToRefs(notifications)

// Unknown error -> readable text, falling back to a caller-supplied default.
function errorText(err: unknown, fallback = ''): string {
  if (err instanceof Error) return err.message || fallback
  if (typeof err === 'string') return err || fallback
  return fallback
}

const urlInput = ref(authStore.backendUrl)
const tokenInput = ref(authStore.accessToken)
const showToken = ref(false)
const saveMessage = ref('')
const testingConnection = ref(false)
const testResult = ref<{ ok: boolean; title: string; detail: string } | null>(null)

function saveSettings() {
  authStore.updateBackendUrl(urlInput.value)
  authStore.updateAccessToken(tokenInput.value)
  chatStore.fetchCatalogModels(true)
  walletStore.fetchWallet(true)
  saveMessage.value = locale.value === 'pl' ? 'Zapisano w localStorage.' : 'Settings saved to localStorage.'
  setTimeout(() => {
    saveMessage.value = ''
  }, 2500)
}

async function testConnection() {
  saveSettings()
  testingConnection.value = true
  testResult.value = null
  try {
    const health = await api.getHealth()
    let walletMsg = 'Wallet probe passed'
    try {
      const wallet = await api.getWallet()
      walletMsg = `Wallet: $${wallet.balance_usd ?? '0.00'} (${wallet.label})`
    } catch (e: unknown) {
      walletMsg = `Wallet notice: ${errorText(e)}`
    }

    testResult.value = {
      ok: true,
      title: locale.value === 'pl' ? 'Połączenie aktywne' : 'Connection Verified',
      detail: `Health: ${health.status} v${health.version} (uptime ${health.uptime_s}s) | ${walletMsg}`
    }
  } catch (err: unknown) {
    testResult.value = {
      ok: false,
      title: locale.value === 'pl' ? 'Błąd połączenia' : 'Connection Failed',
      detail: errorText(err, 'Server did not respond to the health check.')
    }
  } finally {
    testingConnection.value = false
  }
}

// Swarm Watch: shared notification policy (optimistic save with rollback)
const watchKindOptions: ReadonlyArray<{ value: SwarmWatchKind; labelKey: string }> = [
  { value: 'order_done', labelKey: 'settings.watch.kinds.order_done' },
  { value: 'order_blocked', labelKey: 'settings.watch.kinds.order_blocked' },
  { value: 'approval_required', labelKey: 'settings.watch.kinds.approval_required' }
]
const watchSaveFailed = ref(false)
const watchSavedFlash = ref(false)
const enablingBrowserNotifications = ref(false)

const watchSaveState = computed(() => {
  if (watchSaving.value) return t('settings.watch.saving')
  return watchSavedFlash.value ? t('settings.watch.saved') : ''
})

async function setWatchPolicy(patch: SwarmWatchPolicyPatch): Promise<void> {
  watchSaveFailed.value = !(await notifications.updatePolicy(patch))
  if (!watchSaveFailed.value) {
    watchSavedFlash.value = true
    setTimeout(() => {
      watchSavedFlash.value = false
    }, 2000)
  }
}

function toggleWatchKind(kind: SwarmWatchKind, enabled: boolean): void {
  const current = watchPolicy.value.allowed_kinds
  const next = enabled ? Array.from(new Set([...current, kind])) : current.filter((k) => k !== kind)
  void setWatchPolicy({ allowed_kinds: next })
}

async function refreshWatchPolicy(): Promise<void> {
  watchSaveFailed.value = false
  await notifications.fetchPolicy()
}

async function enableBrowserNotifications(): Promise<void> {
  // Explicit user action: the only path that may prompt for notification permission.
  enablingBrowserNotifications.value = true
  try {
    await notifications.enableBrowserNotifications()
  } finally {
    enablingBrowserNotifications.value = false
  }
}

// PWA Update Check
const checkingPwa = ref(false)
const pwaUpdateMsg = ref('')

async function checkPwaUpdate() {
  if (checkingPwa.value) return
  checkingPwa.value = true
  pwaUpdateMsg.value = locale.value === 'pl' ? 'Sprawdzam...' : 'Checking...'
  try {
    await authStore.checkHealth()
    if (typeof window !== 'undefined' && window.__checkPwaUpdate) {
      await window.__checkPwaUpdate()
    }
    pwaUpdateMsg.value = locale.value === 'pl' ? 'PWA jest aktualne' : 'PWA is up to date'
  } catch {
    pwaUpdateMsg.value = locale.value === 'pl' ? 'Błąd sprawdzania' : 'Check failed'
  } finally {
    setTimeout(() => {
      checkingPwa.value = false
      pwaUpdateMsg.value = ''
    }, 3000)
  }
}

// Skills Catalog State & Actions
const skillsList = ref<SkillCatalogItem[]>([])
const skillsLoading = ref(false)
const showSkillPreviewModal = ref(false)
const activeSkillDetail = ref<SkillDetail | null>(null)
const showInstallSkillModal = ref(false)
const installingSkill = ref(false)
const confirmDeleteSkill = ref<string | null>(null)
const skillStatusBanner = ref<{ ok: boolean; message: string } | null>(null)

const installForm = ref({
  name: '',
  version: '1.0.0',
  source_url: '',
  origin_repo: '',
  taxonomyRaw: 'general',
  content: ''
})

async function fetchSkills() {
  skillsLoading.value = true
  try {
    const res = await api.getSkills()
    if (!res.ok) throw new Error('Failed to load skills catalog')
    skillsList.value = res.skills || []
  } catch (err: unknown) {
    skillStatusBanner.value = { ok: false, message: errorText(err, 'Failed to load skills catalog') }
    console.warn('Failed to fetch skills catalog:', err)
  } finally {
    skillsLoading.value = false
  }
}

async function openSkillPreview(skillName: string) {
  try {
    const res = await api.getSkill(skillName)
    if (!res.ok || !res.skill) throw new Error('Failed to load skill details')
    if (res.ok && res.skill) {
      activeSkillDetail.value = res.skill
      showSkillPreviewModal.value = true
    }
  } catch (err: unknown) {
    skillStatusBanner.value = {
      ok: false,
      message: errorText(err, 'Failed to load skill details')
    }
  }
}

async function handleInstallSkill() {
  if (!installForm.value.source_url.trim() && !installForm.value.content.trim()) {
    skillStatusBanner.value = {
      ok: false,
      message: locale.value === 'pl' ? 'Podaj URL lub treść SKILL.md' : 'Provide either a URL or SKILL.md content'
    }
    return
  }
  installingSkill.value = true
  skillStatusBanner.value = null
  try {
    const taxonomy = installForm.value.taxonomyRaw
      .split(',')
      .map((t) => t.trim())
      .filter(Boolean)
    const res = await api.installSkill({
      name: installForm.value.name.trim() || undefined,
      version: installForm.value.version.trim() || '1.0.0',
      source_url: installForm.value.source_url.trim() || undefined,
      origin_repo: installForm.value.origin_repo.trim() || undefined,
      content: installForm.value.content.trim() || undefined,
      taxonomy
    })
    if (!res.ok) throw new Error('Failed to install skill')
    if (res.ok) {
      showInstallSkillModal.value = false
      installForm.value = {
        name: '',
        version: '1.0.0',
        source_url: '',
        origin_repo: '',
        taxonomyRaw: 'general',
        content: ''
      }
      skillStatusBanner.value = {
        ok: true,
        message: locale.value === 'pl'
          ? `Zainstalowano skill '${res.name}' (v${res.version}).`
          : `Installed skill '${res.name}' (v${res.version}).`
      }
      await fetchSkills()
    }
  } catch (err: unknown) {
    let errMsg = errorText(err, 'Failed to install skill')
    const payload: unknown = err instanceof ApiError ? err.payload : undefined
    const audit = (payload as { audit?: { reason?: unknown } } | null | undefined)?.audit
    const serverError = (payload as { error?: unknown } | null | undefined)?.error
    if (typeof audit?.reason === 'string' && audit.reason) {
      errMsg = `${locale.value === 'pl' ? 'Odrzucono przez SkillSpector' : 'Rejected by SkillSpector'}: ${audit.reason}`
    } else if (typeof serverError === 'string' && serverError) {
      errMsg = serverError
    }
    skillStatusBanner.value = {
      ok: false,
      message: errMsg
    }
  } finally {
    installingSkill.value = false
  }
}

async function handleDeleteSkill(skillName: string) {
  confirmDeleteSkill.value = null
  try {
    const res = await api.deleteSkill(skillName)
    if (!res.ok || !res.deleted) throw new Error('Skill deletion was not confirmed')
    if (res.ok) {
      skillsList.value = skillsList.value.filter((s) => s.name !== skillName)
      skillStatusBanner.value = {
        ok: true,
        message: locale.value === 'pl' ? `Usunięto skill '${skillName}'.` : `Deleted skill '${skillName}'.`
      }
    }
  } catch (err: unknown) {
    skillStatusBanner.value = {
      ok: false,
      message: errorText(err, 'Failed to delete skill')
    }
  }
}

// Dynamic Plugins & Staging Vault State
const activePluginTab = ref<'local' | 'global' | 'index'>('local')
const activeTabPlugins = computed(() =>
  activePluginTab.value === 'global' ? pluginsStore.globalPlugins : pluginsStore.localPlugins
)

function formatJson(value: unknown): string {
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}

onMounted(() => {
  fetchSkills()
  pluginsStore.fetchPlugins()
  // Already loaded at app start; refreshed here so changes made on another device show up.
  void notifications.fetchPolicy()
})
</script>
