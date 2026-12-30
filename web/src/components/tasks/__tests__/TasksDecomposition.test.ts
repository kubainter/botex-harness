import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createApp, nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import type { BacklogItem, WorkOrderInfo } from '../../../api/types'
import { setUiLang } from '../../../i18n'
import { useSwarmStore } from '../../../stores/swarm'
import BacklogRail, { parseBacklogPayload } from '../BacklogRail.vue'
import OrderDispatchPanel from '../OrderDispatchPanel.vue'
import PromoteBacklogModal from '../PromoteBacklogModal.vue'

vi.mock('../../../api/ws', async () => {
  const { createFakeWsManager } = await import('../../../__tests__/support/fakeWs')
  return { wsManager: createFakeWsManager() }
})

const cleanups: Array<() => void> = []

function mountComp(comp: unknown, props: Record<string, unknown> = {}) {
  const pinia = createPinia()
  setActivePinia(pinia)
  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp(comp as never, props)
  app.use(pinia)
  app.mount(host)
  cleanups.push(() => {
    app.unmount()
    host.remove()
  })
  return { host, pinia, swarmStore: useSwarmStore() }
}

function makeBacklogItem(overrides: Partial<BacklogItem> = {}): BacklogItem {
  return {
    item_id: 'bl-1',
    host_origin: 'ears@laptop',
    workspace_id: 'ws_alpha',
    repo_hint: 'harness',
    transcript_masked: 'Check flaky unit test',
    parsed_work_order_json: JSON.stringify({
      goal: 'Investigate flaky unit test',
      workspace_id: 'ws_alpha',
      mode_request: 'readonly'
    }),
    status: 'pending',
    created_at: '2026-12-26T09:00:00Z',
    expires_at: '2027-01-02T09:00:00Z',
    ...overrides
  }
}

function makeOrder(overrides: Partial<WorkOrderInfo> = {}): WorkOrderInfo {
  return {
    order_id: 'wo-1',
    status: 'QUEUED',
    epoch: 0,
    host_id: '',
    bot_slug: '',
    last_event_kind: 'created',
    created_at: '2026-12-26T09:00:00Z',
    updated_at: '2026-12-26T09:00:00Z',
    ...overrides
  }
}

beforeEach(() => {
  setUiLang('en')
})

afterEach(() => {
  while (cleanups.length) cleanups.pop()?.()
  vi.restoreAllMocks()
})

describe('BacklogRail', () => {
  it('filters items by status and emits select / update:statusFilter', async () => {
    const onSelect = vi.fn()
    const onFilter = vi.fn()
    const items = [
      makeBacklogItem({ item_id: 'bl-pending', status: 'pending', transcript_masked: 'Pending item' }),
      makeBacklogItem({ item_id: 'bl-done', status: 'dispatched', transcript_masked: 'Dispatched item' })
    ]

    const { host } = mountComp(BacklogRail, {
      items,
      statusFilter: 'pending',
      selectedId: 'bl-pending',
      loading: false,
      mutatingId: null,
      quickText: '',
      onSelect,
      'onUpdate:statusFilter': onFilter
    })
    await nextTick()

    expect(host.textContent).toContain('Pending item')
    expect(host.textContent).not.toContain('Dispatched item')

    const itemBtn = Array.from(host.querySelectorAll('ul button')).find((el) =>
      el.textContent?.includes('Pending item')
    ) as HTMLButtonElement | undefined
    expect(itemBtn).toBeTruthy()
    itemBtn?.click()
    expect(onSelect).toHaveBeenCalledWith('bl-pending')

    const allBtn = Array.from(host.querySelectorAll('[role="group"] button')).find((el) =>
      el.textContent?.trim().toLowerCase().includes('all')
    ) as HTMLButtonElement | undefined
    expect(allBtn).toBeTruthy()
    allBtn?.click()
    expect(onFilter).toHaveBeenCalledWith('all')
  })

  it('disables quick-add submit when quickText is blank', async () => {
    const { host } = mountComp(BacklogRail, {
      items: [],
      statusFilter: 'pending',
      selectedId: '',
      loading: false,
      mutatingId: null,
      quickText: '   '
    })
    await nextTick()

    const submitBtn = host.querySelector('form button[type="submit"]') as HTMLButtonElement | null
    expect(submitBtn?.disabled).toBe(true)
  })

  it('parseBacklogPayload parses JSON string safely and ignores invalid input', () => {
    expect(parseBacklogPayload(makeBacklogItem())).toEqual({
      goal: 'Investigate flaky unit test',
      workspace_id: 'ws_alpha',
      mode_request: 'readonly'
    })
    expect(
      parseBacklogPayload(makeBacklogItem({ parsed_work_order_json: '{bad-json' }))
    ).toEqual({})
  })
})

describe('OrderDispatchPanel', () => {
  it('disables dispatch submit button until host, workspace, and harness are selected', async () => {
    const order = makeOrder()
    const { host, swarmStore } = mountComp(OrderDispatchPanel, { order })
    swarmStore.orders = [order]
    await nextTick()

    const buttons = Array.from(host.querySelectorAll('button'))
    const submitBtn = buttons.find((el) =>
      el.textContent?.toLowerCase().includes('dispatch')
    ) as HTMLButtonElement | undefined
    expect(submitBtn).toBeTruthy()
    expect(submitBtn?.disabled).toBe(true)
  })
})

describe('PromoteBacklogModal', () => {
  it('prefills form from parsed payload and emits confirm payload', async () => {
    const onConfirm = vi.fn()
    const target = makeBacklogItem()
    mountComp(PromoteBacklogModal, {
      target,
      busy: false,
      onConfirm
    })
    await nextTick()

    const goalEl = document.body.querySelector('#promote-goal') as HTMLTextAreaElement | null
    const wsEl = document.body.querySelector('#promote-workspace') as HTMLInputElement | null
    expect(goalEl?.value).toBe('Investigate flaky unit test')
    expect(wsEl?.value).toBe('ws_alpha')

    const footerButtons = Array.from(document.body.querySelectorAll('button'))
    const confirmBtn = footerButtons[footerButtons.length - 1] as HTMLButtonElement | undefined
    expect(confirmBtn).toBeTruthy()
    confirmBtn?.click()
    await nextTick()
    expect(onConfirm).toHaveBeenCalledWith({
      goal: 'Investigate flaky unit test',
      workspace_id: 'ws_alpha',
      mode_request: 'readonly'
    })
  })
})
