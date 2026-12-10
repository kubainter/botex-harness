import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { api, ApiError } from '../api/client'
import { wsManager } from '../api/ws'
import { setUiLang } from '../i18n'
import {
  DEFAULT_SWARM_WATCH_POLICY,
  applyBystanderPrivacy,
  approvalDeepLink,
  isQuietHours,
  normalizePolicy,
  notificationAllowed,
  orderDeepLink,
  parseHhMm,
  useNotificationsStore,
  watchKindForStatus
} from '../stores/notifications'
import type { PendingAction, SwarmWatchPolicy } from '../api/types'
import type { FakeWsManager } from './support/fakeWs'

// The fake is loaded inside the factory: vi.mock is hoisted above every import.
vi.mock('../api/ws', async () => {
  const { createFakeWsManager } = await import('./support/fakeWs')
  return { wsManager: createFakeWsManager() }
})

const ws = wsManager as unknown as FakeWsManager

class FakeNotification {
  static permission: NotificationPermission = 'default'
  static requestPermission = vi.fn(async (): Promise<NotificationPermission> => FakeNotification.permission)
  static instances: FakeNotification[] = []
  onclick: (() => void) | null = null

  constructor(
    public title: string,
    public options?: NotificationOptions
  ) {
    FakeNotification.instances.push(this)
  }
}

let pageHidden = false

function setPageHidden(hidden: boolean): void {
  pageHidden = hidden
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => pageHidden })
}

function at(hour: number, minute: number): void {
  vi.setSystemTime(new Date(2026, 0, 1, hour, minute, 0))
}

function approval(actionId = 'act_1', overrides: Partial<PendingAction> = {}): PendingAction {
  return { action_id: actionId, tool_name: 'write_file', risk_level: 'MUTATIONS', params: {}, task_id: 'task_1', ...overrides }
}

function useStore(policyReady = true): ReturnType<typeof useNotificationsStore> {
  setActivePinia(createPinia())
  const store = useNotificationsStore()
  // Most tests exercise policy logic, not the load race: they start loaded.
  if (policyReady) store.policyLoaded = true
  return store
}

/** A payload the types would reject: what a drifted backend might still send. */
function untrustedPolicy(raw: Record<string, unknown>): SwarmWatchPolicy {
  return raw as unknown as SwarmWatchPolicy
}

beforeEach(() => {
  vi.useFakeTimers()
  at(12, 0)
  // No test may reach the network: every API call is answered by an explicit spy.
  vi.stubGlobal('fetch', vi.fn(() => Promise.reject(new Error('Unexpected network call in unit test'))))
  vi.spyOn(api, 'getSwarmWatchPolicy').mockResolvedValue({ ok: true, policy: DEFAULT_SWARM_WATCH_POLICY })
  localStorage.clear()
  setUiLang('en')
  FakeNotification.permission = 'default'
  FakeNotification.requestPermission.mockClear()
  FakeNotification.instances.length = 0
  setPageHidden(false)
})

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  vi.useRealTimers()
  Reflect.deleteProperty(document, 'hidden')
})

describe('notification policy evaluation', () => {
  it('parses HH:MM strictly', () => {
    expect(parseHhMm('00:00')).toBe(0)
    expect(parseHhMm(' 23:59 ')).toBe(1439)
    expect(parseHhMm('9:05')).toBeNull()
    expect(parseHhMm('24:00')).toBeNull()
    expect(parseHhMm('12:60')).toBeNull()
    expect(parseHhMm('soon')).toBeNull()
    expect(parseHhMm('')).toBeNull()
    expect(parseHhMm(null)).toBeNull()
  })

  it('treats quiet hours as a half-open range on the same day', () => {
    const policy = { quiet_hours_start: '09:00', quiet_hours_end: '17:00' }
    expect(isQuietHours(policy, 9 * 60)).toBe(true)
    expect(isQuietHours(policy, 12 * 60)).toBe(true)
    expect(isQuietHours(policy, 17 * 60)).toBe(false)
    expect(isQuietHours(policy, 8 * 60 + 59)).toBe(false)
  })

  it('wraps quiet hours past midnight', () => {
    const policy = { quiet_hours_start: '22:00', quiet_hours_end: '06:00' }
    expect(isQuietHours(policy, 23 * 60)).toBe(true)
    expect(isQuietHours(policy, 2 * 60)).toBe(true)
    expect(isQuietHours(policy, 6 * 60)).toBe(false)
    expect(isQuietHours(policy, 12 * 60)).toBe(false)
  })

  it('never goes quiet without a usable range', () => {
    expect(isQuietHours({ quiet_hours_start: null, quiet_hours_end: null }, 0)).toBe(false)
    expect(isQuietHours({ quiet_hours_start: null, quiet_hours_end: '06:00' }, 0)).toBe(false)
    expect(isQuietHours({ quiet_hours_start: '08:00', quiet_hours_end: 'nope' }, 0)).toBe(false)
    expect(isQuietHours({ quiet_hours_start: '08:00', quiet_hours_end: '08:00' }, 8 * 60)).toBe(false)
  })

  it('gates every kind on enabled, allowlist, DND and quiet hours', () => {
    const policy = { ...DEFAULT_SWARM_WATCH_POLICY, quiet_hours_start: '22:00', quiet_hours_end: '06:00' }
    expect(notificationAllowed(policy, 'order_blocked', 12 * 60)).toBe(true)
    expect(notificationAllowed(policy, 'order_blocked', 23 * 60)).toBe(false)
    expect(notificationAllowed({ ...policy, dnd: true }, 'order_blocked', 12 * 60)).toBe(false)
    expect(notificationAllowed({ ...policy, enabled: false }, 'order_blocked', 12 * 60)).toBe(false)
    expect(notificationAllowed({ ...policy, allowed_kinds: ['order_done'] }, 'order_blocked', 12 * 60)).toBe(false)
  })

  it('maps order statuses to watched kinds', () => {
    expect(watchKindForStatus('DONE')).toBe('order_done')
    expect(watchKindForStatus('blocked')).toBe('order_blocked')
    expect(watchKindForStatus('NEEDS_HUMAN')).toBe('approval_required')
    expect(watchKindForStatus('RUNNING')).toBeNull()
    expect(watchKindForStatus(null)).toBeNull()
  })

  it('builds deep links only from plain identifiers', () => {
    expect(orderDeepLink('wo_1')).toBe('#tasks?order=wo_1')
    expect(approvalDeepLink('act_1')).toBe('#approvals?id=act_1')
    expect(orderDeepLink('../../etc/passwd')).toBe('#tasks')
    expect(orderDeepLink('wo 1')).toBe('#tasks')
    expect(orderDeepLink('')).toBe('#tasks')
    expect(approvalDeepLink(undefined)).toBe('#approvals')
    expect(approvalDeepLink('#approvals?id=evil#')).toBe('#approvals')
  })

  it('redacts everything but a generic title when bystander privacy is on', () => {
    const text = { title: 'Order blocked: wo_secret', body: 'worker · host-a' }
    expect(applyBystanderPrivacy({ bystander_privacy: true }, text, 'Something happened')).toEqual({
      title: 'Something happened',
      body: ''
    })
    expect(applyBystanderPrivacy({ bystander_privacy: false }, text, 'Something happened')).toEqual(text)
  })

  it('normalizes an untrusted policy payload', () => {
    const policy = normalizePolicy(
      untrustedPolicy({
        enabled: false,
        dnd: true,
        bystander_privacy: true,
        quiet_hours_start: '25:00',
        quiet_hours_end: '06:00',
        rate_limit_seconds: 9999,
        allowed_kinds: ['order_done', 'bogus', 'order_done'],
        delivery_mode: 42
      })
    )
    expect(policy).toEqual({
      enabled: false,
      dnd: true,
      delivery_mode: 'silent_osd',
      bystander_privacy: true,
      quiet_hours_start: null,
      quiet_hours_end: '06:00',
      rate_limit_seconds: 300,
      allowed_kinds: ['order_done']
    })
    expect(normalizePolicy(null)).toEqual(DEFAULT_SWARM_WATCH_POLICY)
    expect(normalizePolicy({ rate_limit_seconds: 1 }).rate_limit_seconds).toBe(5)
    expect(normalizePolicy(untrustedPolicy({ rate_limit_seconds: 'soon' })).rate_limit_seconds).toBe(30)
    expect(normalizePolicy(untrustedPolicy({ allowed_kinds: 'nope' })).allowed_kinds).toEqual([
      ...DEFAULT_SWARM_WATCH_POLICY.allowed_kinds
    ])
  })
})

describe('useNotificationsStore · toasts', () => {
  it('raises a warning toast for a blocked order and links to it', () => {
    const store = useStore()
    store.handleOrderUpdate({ order_id: 'wo_1', status: 'BLOCKED', order: { bot_slug: 'worker', host_id: 'host-a' } })
    expect(store.visibleToasts).toHaveLength(1)
    expect(store.visibleToasts[0]).toMatchObject({
      kind: 'order_blocked',
      severity: 'warning',
      title: 'Order blocked: wo_1',
      body: 'worker · host-a',
      deepLink: '#tasks?order=wo_1'
    })
  })

  it('raises an info toast for a finished order', () => {
    const store = useStore()
    store.handleOrderUpdate({ order_id: 'wo_1', order: { status: 'DONE' } })
    expect(store.visibleToasts[0]).toMatchObject({
      kind: 'order_done',
      severity: 'info',
      title: 'Order done: wo_1'
    })
  })

  it('raises an action toast for a pending approval', () => {
    const store = useStore()
    store.handleApproval(approval('act_1'))
    expect(store.visibleToasts[0]).toMatchObject({
      kind: 'approval_required',
      severity: 'action',
      title: 'Approval required',
      body: 'write_file · task task_1',
      deepLink: '#approvals?id=act_1'
    })
  })

  it('ignores statuses the watch policy does not cover', () => {
    const store = useStore()
    store.handleOrderUpdate({ order_id: 'wo_1', status: 'RUNNING' })
    store.handleOrderUpdate({ order_id: 'wo_1' })
    expect(store.toasts).toHaveLength(0)
  })

  it('ignores order frames without a usable order id', () => {
    const store = useStore()
    store.handleOrderUpdate({ order_id: '../../etc/passwd', status: 'BLOCKED' })
    store.handleOrderUpdate({ status: 'BLOCKED' })
    expect(store.toasts).toHaveLength(0)
  })

  it('shows three toasts at a time and counts the rest as queued', () => {
    const store = useStore()
    for (let i = 1; i <= 5; i++) store.handleApproval(approval(`act_${i}`))
    expect(store.visibleToasts.map((toast) => toast.title)).toEqual([
      'Approval required',
      'Approval required',
      'Approval required'
    ])
    expect(store.queuedCount).toBe(2)

    store.dismiss(store.visibleToasts[0].id)
    expect(store.visibleToasts.map((toast) => toast.deepLink)).toEqual([
      '#approvals?id=act_2',
      '#approvals?id=act_3',
      '#approvals?id=act_4'
    ])
    expect(store.queuedCount).toBe(1)
  })

  it('keeps toasts that wait for the operator until they are dismissed', () => {
    const store = useStore()
    store.handleApproval(approval('act_1'))
    store.handleOrderUpdate({ order_id: 'wo_1', status: 'BLOCKED' })
    vi.advanceTimersByTime(60_000)
    expect(store.toasts).toHaveLength(2)
  })

  it('dismisses finished-order toasts after eight seconds', () => {
    const store = useStore()
    store.handleOrderUpdate({ order_id: 'wo_1', status: 'DONE' })
    vi.advanceTimersByTime(7_999)
    expect(store.toasts).toHaveLength(1)
    vi.advanceTimersByTime(1)
    expect(store.toasts).toHaveLength(0)
  })

  it('shows a repeated broadcast only once', () => {
    const store = useStore()
    store.handleOrderUpdate({ order_id: 'wo_1', status: 'BLOCKED' })
    store.handleOrderUpdate({ order_id: 'wo_1', order: { status: 'BLOCKED' } })
    store.handleApproval(approval('act_1'))
    store.handleApproval(approval('act_1'))
    expect(store.toasts).toHaveLength(2)
  })

  it('delivers nothing until the stored policy has loaded', async () => {
    const store = useStore(false)
    store.handleApproval(approval('act_1'))
    store.handleOrderUpdate({ order_id: 'wo_1', status: 'BLOCKED' })
    expect(store.toasts).toHaveLength(0)
    await store.fetchPolicy()
    store.handleApproval(approval('act_2'))
    expect(store.toasts).toHaveLength(1)
  })

  it('opens the deep link and drops the toast', () => {
    const store = useStore()
    store.handleOrderUpdate({ order_id: 'wo_1', status: 'BLOCKED' })
    store.open(store.toasts[0])
    expect(window.location.hash).toBe('#tasks?order=wo_1')
    expect(store.toasts).toHaveLength(0)
  })
})

describe('useNotificationsStore · quiet hours, DND and privacy', () => {
  it('stays silent while do-not-disturb is on', () => {
    const store = useStore()
    store.policy = { ...store.policy, dnd: true }
    store.handleApproval(approval('act_1'))
    store.handleOrderUpdate({ order_id: 'wo_1', status: 'BLOCKED' })
    expect(store.toasts).toHaveLength(0)
  })

  it('stays silent inside quiet hours that wrap past midnight', () => {
    const store = useStore()
    store.policy = { ...store.policy, quiet_hours_start: '22:00', quiet_hours_end: '06:00' }
    at(23, 30)
    store.handleOrderUpdate({ order_id: 'wo_1', status: 'BLOCKED' })
    at(5, 59)
    store.handleOrderUpdate({ order_id: 'wo_2', status: 'BLOCKED' })
    expect(store.toasts).toHaveLength(0)
  })

  it('delivers outside the quiet range', () => {
    const store = useStore()
    store.policy = { ...store.policy, quiet_hours_start: '22:00', quiet_hours_end: '06:00' }
    at(12, 0)
    store.handleOrderUpdate({ order_id: 'wo_1', status: 'BLOCKED' })
    expect(store.toasts).toHaveLength(1)
  })

  it('honours the per-kind allowlist', () => {
    const store = useStore()
    store.policy = { ...store.policy, allowed_kinds: ['order_done'] }
    store.handleApproval(approval('act_1'))
    store.handleOrderUpdate({ order_id: 'wo_1', status: 'BLOCKED' })
    store.handleOrderUpdate({ order_id: 'wo_2', status: 'DONE' })
    expect(store.toasts.map((toast) => toast.kind)).toEqual(['order_done'])
  })

  it('hides names when bystander privacy is on', () => {
    const store = useStore()
    store.policy = { ...store.policy, bystander_privacy: true }
    store.handleApproval(approval('act_1'))
    store.handleOrderUpdate({ order_id: 'wo_1', status: 'BLOCKED', order: { bot_slug: 'worker' } })
    expect(store.toasts.map((toast) => [toast.title, toast.body])).toEqual([
      ['You have a new swarm event.', ''],
      ['You have a new swarm event.', '']
    ])
    // The link still takes the operator to the event itself.
    expect(store.toasts[1].deepLink).toBe('#tasks?order=wo_1')
  })
})

describe('useNotificationsStore · system notifications', () => {
  beforeEach(() => {
    vi.stubGlobal('Notification', FakeNotification)
    FakeNotification.permission = 'granted'
    setPageHidden(true)
  })

  it('sends nothing before the user opts in', () => {
    const store = useStore()
    store.handleOrderUpdate({ order_id: 'wo_1', status: 'BLOCKED' })
    expect(FakeNotification.instances).toHaveLength(0)
    expect(store.toasts).toHaveLength(1)
  })

  it('reaches the system for a hidden tab once the user opted in', async () => {
    const store = useStore()
    await store.enableBrowserNotifications()
    store.handleOrderUpdate({ order_id: 'wo_1', status: 'BLOCKED' })
    expect(FakeNotification.instances).toHaveLength(1)
    expect(FakeNotification.instances[0].title).toBe('Order blocked: wo_1')
    expect(FakeNotification.instances[0].options?.tag).toBe('botex-order_blocked')
  })

  it('skips the system while the tab is visible', async () => {
    const store = useStore()
    await store.enableBrowserNotifications()
    setPageHidden(false)
    store.handleOrderUpdate({ order_id: 'wo_1', status: 'BLOCKED' })
    expect(FakeNotification.instances).toHaveLength(0)
    expect(store.toasts).toHaveLength(1)
  })

  it('skips the system when the browser denied permission', async () => {
    const store = useStore()
    await store.enableBrowserNotifications()
    FakeNotification.permission = 'denied'
    store.handleOrderUpdate({ order_id: 'wo_1', status: 'BLOCKED' })
    expect(FakeNotification.instances).toHaveLength(0)
    expect(store.toasts).toHaveLength(1)
  })

  it('rate-limits each kind while toasts keep coming', async () => {
    const store = useStore()
    await store.enableBrowserNotifications()
    store.handleOrderUpdate({ order_id: 'wo_1', status: 'BLOCKED' })
    store.handleOrderUpdate({ order_id: 'wo_2', status: 'BLOCKED' })
    store.handleOrderUpdate({ order_id: 'wo_3', status: 'DONE' })
    expect(FakeNotification.instances.map((instance) => instance.options?.tag)).toEqual([
      'botex-order_blocked',
      'botex-order_done'
    ])
    vi.advanceTimersByTime(DEFAULT_SWARM_WATCH_POLICY.rate_limit_seconds * 1000)
    store.handleOrderUpdate({ order_id: 'wo_4', status: 'BLOCKED' })
    expect(FakeNotification.instances).toHaveLength(3)
  })

  it('obeys do-not-disturb on the system channel too', async () => {
    const store = useStore()
    await store.enableBrowserNotifications()
    store.policy = { ...store.policy, dnd: true }
    store.handleOrderUpdate({ order_id: 'wo_1', status: 'BLOCKED' })
    expect(FakeNotification.instances).toHaveLength(0)
  })

  it('opens the deep link when the system notification is clicked', async () => {
    const store = useStore()
    await store.enableBrowserNotifications()
    store.handleOrderUpdate({ order_id: 'wo_1', status: 'BLOCKED' })
    FakeNotification.instances[0].onclick?.()
    expect(window.location.hash).toBe('#tasks?order=wo_1')
    expect(store.toasts).toHaveLength(0)
  })

  it('keeps the in-app toast when the system notification throws', async () => {
    vi.stubGlobal(
      'Notification',
      class {
        static permission: NotificationPermission = 'granted'
        static requestPermission = vi.fn(async () => 'granted' as const)
        constructor() {
          throw new Error('blocked by policy')
        }
      }
    )
    const store = useStore()
    await store.enableBrowserNotifications()
    store.handleOrderUpdate({ order_id: 'wo_1', status: 'BLOCKED' })
    expect(store.toasts).toHaveLength(1)
  })
})

describe('useNotificationsStore · permission and settings', () => {
  beforeEach(() => {
    vi.stubGlobal('Notification', FakeNotification)
  })

  it('never asks for permission when the app starts', () => {
    const store = useStore()
    const stop = store.init()
    expect(FakeNotification.requestPermission).not.toHaveBeenCalled()
    expect(store.browserOptIn).toBe(false)
    stop()
    expect(ws.listenerCount()).toBe(0)
  })

  it('asks for permission only from the explicit enable action', async () => {
    FakeNotification.permission = 'granted'
    const store = useStore()
    await store.enableBrowserNotifications()
    await store.enableBrowserNotifications()
    expect(FakeNotification.requestPermission).toHaveBeenCalledTimes(2)
    expect(store.browserOptIn).toBe(true)
    expect(store.permission).toBe('granted')
    expect(localStorage.getItem('botex_browser_notifications')).toBe('1')

    store.disableBrowserNotifications()
    expect(store.browserOptIn).toBe(false)
    expect(localStorage.getItem('botex_browser_notifications')).toBeNull()
  })

  it('keeps the opt-in for the session when storage is unavailable', async () => {
    vi.stubGlobal(
      'localStorage',
      <Storage>{
        length: 0,
        clear: () => {},
        getItem: () => null,
        key: () => null,
        removeItem: () => {},
        setItem: () => {
          throw new Error('QuotaExceededError')
        }
      }
    )
    const store = useStore()
    await store.enableBrowserNotifications()
    expect(store.browserOptIn).toBe(true)
  })

  it('reports an unsupported context without prompting', async () => {
    vi.stubGlobal('Notification', undefined)
    const store = useStore()
    expect(store.permission).toBe('unsupported')
    expect(await store.enableBrowserNotifications()).toBe('unsupported')
    expect(store.browserOptIn).toBe(false)
  })

  it('loads the shared policy and sanitizes it', async () => {
    const store = useStore()
    vi.spyOn(api, 'getSwarmWatchPolicy').mockResolvedValue({
      ok: true,
      policy: untrustedPolicy({
        ...DEFAULT_SWARM_WATCH_POLICY,
        dnd: true,
        rate_limit_seconds: 9999,
        allowed_kinds: ['order_done', 'bogus']
      })
    })
    await store.fetchPolicy()
    expect(store.policyLoaded).toBe(true)
    expect(store.policy).toMatchObject({ dnd: true, rate_limit_seconds: 300, allowed_kinds: ['order_done'] })
    expect(store.policyError).toBeNull()
  })

  it('reports a failed policy load and keeps the defaults', async () => {
    const store = useStore(false)
    vi.spyOn(api, 'getSwarmWatchPolicy').mockRejectedValue(new ApiError(503, 'Cloud unavailable'))
    await store.fetchPolicy()
    expect(store.policyLoaded).toBe(false)
    expect(store.policyError).toBe('Cloud unavailable')
    expect(store.policy).toEqual(DEFAULT_SWARM_WATCH_POLICY)
  })

  it('saves optimistically and keeps the answer from the cloud', async () => {
    const store = useStore()
    const saved: SwarmWatchPolicy = { ...DEFAULT_SWARM_WATCH_POLICY, dnd: true, rate_limit_seconds: 60 }
    const spy = vi.spyOn(api, 'updateSwarmWatchPolicy').mockResolvedValue({ ok: true, policy: saved })
    expect(await store.updatePolicy({ dnd: true })).toBe(true)
    expect(spy).toHaveBeenCalledWith({ dnd: true })
    expect(store.policy.dnd).toBe(true)
    expect(store.policy.rate_limit_seconds).toBe(60)
    expect(store.savingPolicy).toBe(false)
    expect(store.policyError).toBeNull()
  })

  it('rolls back when the cloud rejects the change', async () => {
    const store = useStore()
    vi.spyOn(api, 'updateSwarmWatchPolicy').mockRejectedValue(new ApiError(422, 'Invalid quiet hours'))
    expect(await store.updatePolicy({ dnd: true })).toBe(false)
    expect(store.policy.dnd).toBe(false)
    expect(store.policyError).toBe('Invalid quiet hours')
    expect(store.savingPolicy).toBe(false)
  })

  it('routes socket frames through the policy', async () => {
    const store = useStore()
    store.init()
    await store.fetchPolicy()
    ws.emitApproval(approval('act_1'))
    ws.emitSwarm({ type: 'work_order_update', order_id: 'wo_1', status: 'BLOCKED' })
    ws.emitSwarm({ type: 'work_order_update', order_id: 'wo_2', status: 'RUNNING' })
    expect(store.toasts.map((toast) => toast.kind)).toEqual(['approval_required', 'order_blocked'])
  })
})
