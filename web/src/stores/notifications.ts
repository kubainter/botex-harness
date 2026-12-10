import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { api, ApiError } from '../api/client'
import { wsManager } from '../api/ws'
import { SWARM_WATCH_KINDS } from '../api/types'
import type {
  PendingAction,
  SwarmWatchKind,
  SwarmWatchPolicy,
  SwarmWatchPolicyPatch
} from '../api/types'
import { useI18n } from '../i18n'

export type ToastSeverity = 'info' | 'warning' | 'action'

export type PermissionState = NotificationPermission | 'unsupported'

export interface SwarmToast {
  id: string
  kind: SwarmWatchKind
  severity: ToastSeverity
  title: string
  body: string
  deepLink: string
}

const MAX_VISIBLE_TOASTS = 3
const MAX_QUEUED_TOASTS = 30
const INFO_AUTO_DISMISS_MS = 8000
const MAX_DEDUPE_KEYS = 200
const BROWSER_OPT_IN_KEY = 'botex_browser_notifications'
// Same identifier rule as the Cloud policy: anything else never reaches a deep link.
const SAFE_ID_RE = /^[A-Za-z0-9._-]{1,80}$/

const KIND_LABEL_KEYS: Record<SwarmWatchKind, string> = {
  order_done: 'watch.kind.order_done',
  order_blocked: 'watch.kind.order_blocked',
  approval_required: 'watch.kind.approval_required'
}

// `info` toasts dismiss themselves; anything that needs the operator stays until dismissed.
const KIND_SEVERITY: Record<SwarmWatchKind, ToastSeverity> = {
  order_done: 'info',
  order_blocked: 'warning',
  approval_required: 'action'
}

export const DEFAULT_SWARM_WATCH_POLICY: SwarmWatchPolicy = {
  enabled: true,
  dnd: false,
  delivery_mode: 'silent_osd',
  bystander_privacy: false,
  quiet_hours_start: null,
  quiet_hours_end: null,
  rate_limit_seconds: 30,
  allowed_kinds: [...SWARM_WATCH_KINDS]
}

/** `HH:MM` -> minutes since midnight, or null when unset or malformed. */
export function parseHhMm(value: string | null | undefined): number | null {
  const match = /^([01]\d|2[0-3]):([0-5]\d)$/.exec((value ?? '').trim())
  return match ? Number(match[1]) * 60 + Number(match[2]) : null
}

/** Mirrors the Cloud policy: inside `[start, end)` with midnight wrap; equal bounds are never quiet. */
export function isQuietHours(
  policy: Pick<SwarmWatchPolicy, 'quiet_hours_start' | 'quiet_hours_end'>,
  nowMinutes: number
): boolean {
  const start = parseHhMm(policy.quiet_hours_start)
  const end = parseHhMm(policy.quiet_hours_end)
  if (start === null || end === null || start === end) return false
  const current = ((Math.trunc(nowMinutes) % 1440) + 1440) % 1440
  if (start < end) return start <= current && current < end
  return current >= start || current < end
}

/** One gate for every channel: toasts and browser notifications obey the same shared policy. */
export function notificationAllowed(
  policy: Pick<
    SwarmWatchPolicy,
    'enabled' | 'dnd' | 'allowed_kinds' | 'quiet_hours_start' | 'quiet_hours_end'
  >,
  kind: SwarmWatchKind,
  nowMinutes: number
): boolean {
  if (!policy.enabled) return false
  if (!policy.allowed_kinds.includes(kind)) return false
  if (policy.dnd) return false
  return !isQuietHours(policy, nowMinutes)
}

/** Order status -> watch kind; null for statuses the Cloud policy does not watch. */
export function watchKindForStatus(status: string | null | undefined): SwarmWatchKind | null {
  switch ((status ?? '').trim().toUpperCase()) {
    case 'DONE':
      return 'order_done'
    case 'BLOCKED':
      return 'order_blocked'
    case 'NEEDS_HUMAN':
      return 'approval_required'
    default:
      return null
  }
}

export function orderDeepLink(orderId: string | null | undefined): string {
  const id = (orderId ?? '').trim()
  return SAFE_ID_RE.test(id) ? `#tasks?order=${encodeURIComponent(id)}` : '#tasks'
}

export function approvalDeepLink(actionId: string | null | undefined): string {
  const id = (actionId ?? '').trim()
  return SAFE_ID_RE.test(id) ? `#approvals?id=${encodeURIComponent(id)}` : '#approvals'
}

/** Bystander privacy keeps the event but drops everything identifying. */
export function applyBystanderPrivacy(
  policy: Pick<SwarmWatchPolicy, 'bystander_privacy'>,
  text: { title: string; body: string },
  genericTitle: string
): { title: string; body: string } {
  return policy.bystander_privacy ? { title: genericTitle, body: '' } : { title: text.title, body: text.body }
}

/** Defensive view of a policy payload: unknown kinds are dropped, bounds are clamped. */
export function normalizePolicy(raw: Partial<SwarmWatchPolicy> | null | undefined): SwarmWatchPolicy {
  const source = raw ?? {}
  const kinds: SwarmWatchKind[] = Array.from(
    new Set(
      Array.isArray(source.allowed_kinds)
        ? source.allowed_kinds.filter((kind): kind is SwarmWatchKind => (SWARM_WATCH_KINDS as readonly string[]).includes(kind))
        : SWARM_WATCH_KINDS
    )
  )
  const rate = Number(source.rate_limit_seconds)
  return {
    enabled: source.enabled !== false,
    dnd: source.dnd === true,
    delivery_mode: typeof source.delivery_mode === 'string' ? source.delivery_mode : 'silent_osd',
    bystander_privacy: source.bystander_privacy === true,
    quiet_hours_start: parseHhMm(source.quiet_hours_start) === null ? null : String(source.quiet_hours_start),
    quiet_hours_end: parseHhMm(source.quiet_hours_end) === null ? null : String(source.quiet_hours_end),
    rate_limit_seconds: Number.isFinite(rate) ? Math.min(300, Math.max(5, Math.trunc(rate))) : 30,
    allowed_kinds: kinds
  }
}

function errorMessage(e: unknown): string {
  if (e instanceof ApiError) return e.detail || e.message
  if (e instanceof Error) return e.message
  return String(e)
}

function minutesNow(): number {
  const now = new Date()
  return now.getHours() * 60 + now.getMinutes()
}

function readBrowserOptIn(): boolean {
  try {
    return typeof localStorage !== 'undefined' && localStorage.getItem(BROWSER_OPT_IN_KEY) === '1'
  } catch {
    return false
  }
}

function readPermission(): PermissionState {
  if (typeof Notification === 'undefined' || typeof Notification.requestPermission !== 'function') return 'unsupported'
  // Plain HTTP on a non-local origin exposes the API but always denies it.
  if (typeof window !== 'undefined' && window.isSecureContext === false) return 'unsupported'
  return Notification.permission
}

export const useNotificationsStore = defineStore('notifications', () => {
  const { t } = useI18n()

  const toasts = ref<SwarmToast[]>([])
  const policy = ref<SwarmWatchPolicy>({ ...DEFAULT_SWARM_WATCH_POLICY })
  const policyLoaded = ref(false)
  const policyError = ref<string | null>(null)
  const savingPolicy = ref(false)
  const browserOptIn = ref(readBrowserOptIn())
  const permission = ref<PermissionState>(readPermission())

  const visibleToasts = computed(() => toasts.value.slice(0, MAX_VISIBLE_TOASTS))
  const queuedCount = computed(() => Math.max(0, toasts.value.length - MAX_VISIBLE_TOASTS))

  // Session memory only: dedupe keys, dismiss timers and the per-kind rate limiter.
  const seenKeys = new Set<string>()
  const dismissTimers = new Map<string, ReturnType<typeof setTimeout>>()
  const lastBrowserNotificationByKind = new Map<SwarmWatchKind, number>()
  let toastSeq = 0

  function rememberKey(key: string): void {
    seenKeys.add(key)
    while (seenKeys.size > MAX_DEDUPE_KEYS) {
      const oldest = seenKeys.values().next().value
      if (oldest === undefined) break
      seenKeys.delete(oldest)
    }
  }

  function dismiss(id: string): void {
    const timer = dismissTimers.get(id)
    if (timer) clearTimeout(timer)
    dismissTimers.delete(id)
    toasts.value = toasts.value.filter((toast) => toast.id !== id)
  }

  function open(toast: SwarmToast): void {
    dismiss(toast.id)
    window.focus()
    window.location.hash = toast.deepLink
  }

  function deliverBrowserNotification(toast: SwarmToast): void {
    // A visible tab already shows the toast; the OS notification is for tabs in the background.
    if (!browserOptIn.value || (typeof document !== 'undefined' && !document.hidden)) return
    permission.value = readPermission()
    if (permission.value !== 'granted') return
    const nowMs = Date.now()
    const lastMs = lastBrowserNotificationByKind.get(toast.kind) ?? 0
    if (nowMs - lastMs < policy.value.rate_limit_seconds * 1000) return
    lastBrowserNotificationByKind.set(toast.kind, nowMs)
    try {
      const notification = new Notification(toast.title, {
        body: toast.body,
        icon: '/icon-192.png',
        tag: `botex-${toast.kind}`
      })
      notification.onclick = () => open(toast)
    } catch {
      // Restricted context: the in-app toast still carries the event.
    }
  }

  function ingest(input: {
    kind: SwarmWatchKind
    dedupeKey: string
    title: string
    body: string
    deepLink: string
  }): void {
    // Consent gate: until the stored policy loads we deliver nothing — the
    // defaults must not speak for a user who turned notifications off.
    if (!policyLoaded.value) return
    if (seenKeys.has(input.dedupeKey)) return
    rememberKey(input.dedupeKey)
    if (!notificationAllowed(policy.value, input.kind, minutesNow())) return
    const text = applyBystanderPrivacy(policy.value, input, t('watch.bystander.title'))
    const toast: SwarmToast = {
      id: `toast_${++toastSeq}`,
      kind: input.kind,
      severity: KIND_SEVERITY[input.kind],
      title: text.title,
      body: text.body,
      deepLink: input.deepLink
    }
    toasts.value.push(toast)
    // In-app toasts are bounded by the queue cap only; rate_limit_seconds is the
    // OS-notification throttle, mirroring the Cloud policy's HUD limit.
    while (toasts.value.length > MAX_QUEUED_TOASTS) dismiss(toasts.value[0].id)
    if (toast.severity === 'info') {
      dismissTimers.set(toast.id, setTimeout(() => dismiss(toast.id), INFO_AUTO_DISMISS_MS))
    }
    deliverBrowserNotification(toast)
  }

  function safeId(value: unknown): string {
    const text = typeof value === 'string' ? value.trim() : ''
    return SAFE_ID_RE.test(text) ? text : ''
  }

  function handleApproval(action: PendingAction): void {
    const kind: SwarmWatchKind = 'approval_required'
    const tool = safeId(action.tool_name) || '—'
    const task = safeId(action.task_id)
    ingest({
      kind,
      dedupeKey: `approval_required:${String(action.action_id ?? '')}`,
      title: t(KIND_LABEL_KEYS[kind]),
      body: task ? `${tool} · ${t('watch.body.task')} ${task}` : tool,
      deepLink: approvalDeepLink(action.action_id)
    })
  }

  function handleOrderUpdate(event: {
    order_id?: string
    status?: string
    order?: { bot_slug?: string; host_id?: string; status?: string } | null
  }): void {
    const kind = watchKindForStatus(event.order?.status ?? event.status)
    const orderId = safeId(event.order_id)
    if (!kind || !orderId) return
    const context = [safeId(event.order?.bot_slug), safeId(event.order?.host_id)].filter(Boolean).join(' · ')
    ingest({
      kind,
      // Re-broadcasts of the same status are not new transitions.
      dedupeKey: `${kind}:${orderId}:${(event.order?.status ?? event.status ?? '').trim().toUpperCase()}`,
      title: `${t(KIND_LABEL_KEYS[kind])}: ${orderId}`,
      body: context,
      deepLink: orderDeepLink(orderId)
    })
  }

  async function fetchPolicy(): Promise<void> {
    try {
      const res = await api.getSwarmWatchPolicy()
      policy.value = normalizePolicy(res.policy)
      policyLoaded.value = true
      policyError.value = null
    } catch (e) {
      policyError.value = errorMessage(e)
    }
  }

  /** Optimistic save: the UI applies the patch at once and rolls back if the Cloud rejects it. */
  async function updatePolicy(patch: SwarmWatchPolicyPatch): Promise<boolean> {
    const previous = policy.value
    policy.value = normalizePolicy({ ...policy.value, ...patch })
    savingPolicy.value = true
    policyError.value = null
    try {
      const res = await api.updateSwarmWatchPolicy(patch)
      policy.value = normalizePolicy(res.policy)
      policyLoaded.value = true
      return true
    } catch (e) {
      policy.value = previous
      policyError.value = errorMessage(e)
      return false
    } finally {
      savingPolicy.value = false
    }
  }

  /**
   * The only place that may prompt for OS permission. Call it solely from an
   * explicit user click — Settings → Swarm Watch → Enable is the one caller;
   * startup and socket events must never reach this.
   */
  async function enableBrowserNotifications(): Promise<PermissionState> {
    if (readPermission() === 'unsupported') {
      permission.value = 'unsupported'
      return 'unsupported'
    }
    browserOptIn.value = true
    try {
      localStorage.setItem(BROWSER_OPT_IN_KEY, '1')
    } catch {
      // Storage may be unavailable; the opt-in then lasts for this session only.
    }
    try {
      permission.value = await Notification.requestPermission()
    } catch {
      permission.value = readPermission()
    }
    return permission.value
  }

  function disableBrowserNotifications(): void {
    browserOptIn.value = false
    try {
      localStorage.removeItem(BROWSER_OPT_IN_KEY)
    } catch {
      // Nothing to clean up when storage is unavailable.
    }
  }

  function init(): () => void {
    const offApproval = wsManager.onApproval(handleApproval)
    const offSwarm = wsManager.onSwarmEvent((event) => {
      if (event.type === 'work_order_update') handleOrderUpdate(event)
    })
    const onVisibilityChange = () => {
      permission.value = readPermission()
      // The policy can change on another device; re-read it whenever the tab's
      // visibility flips so a stale DND or quiet-hours state never lingers.
      void fetchPolicy()
    }
    document.addEventListener('visibilitychange', onVisibilityChange)
    void fetchPolicy()
    return () => {
      offApproval()
      offSwarm()
      document.removeEventListener('visibilitychange', onVisibilityChange)
    }
  }

  return {
    toasts,
    visibleToasts,
    queuedCount,
    policy,
    policyLoaded,
    policyError,
    savingPolicy,
    browserOptIn,
    permission,
    dismiss,
    open,
    handleApproval,
    handleOrderUpdate,
    fetchPolicy,
    updatePolicy,
    enableBrowserNotifications,
    disableBrowserNotifications,
    init
  }
})
