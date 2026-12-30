// @vitest-environment happy-dom
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { createApp, defineComponent, nextTick } from 'vue'
import { createPinia, setActivePinia, storeToRefs } from 'pinia'
import type { PendingAction } from '../api/types'
import { api } from '../api/client'
import { setUiLang } from '../i18n'
import { useApprovalsStore } from '../stores/approvals'
import ApprovalsView from '../views/ApprovalsView.vue'
import ApprovalModal from '../components/approvals/ApprovalModal.vue'

vi.mock('../api/ws', () => ({
  wsManager: {
    onApproval: vi.fn(() => () => {})
  }
}))

const cleanups: Array<() => void> = []

function approvalAction(actionId: string, overrides: Partial<PendingAction> = {}): PendingAction {
  return {
    action_id: actionId,
    task_id: 'task-contract',
    tool_name: 'apply_patch',
    risk_level: 'medium',
    params: { path: 'src/example.ts' },
    preview: [
      'File: src/example.ts',
      '--- Search Block ---',
      '- const enabled = false',
      '+++ Replace Block +++',
      '+ const enabled = true'
    ].join('\n'),
    timeout_s: 42,
    created_at: 1767225600,
    status: 'pending',
    ...overrides
  }
}

const Harness = defineComponent({
  components: { ApprovalsView, ApprovalModal },
  setup() {
    const approvalsStore = useApprovalsStore()
    const { activeModalAction } = storeToRefs(approvalsStore)
    return { activeModalAction, closeModal: approvalsStore.closeModal }
  },
  template: `
    <div>
      <ApprovalsView />
      <ApprovalModal
        :is-open="Boolean(activeModalAction)"
        :action="activeModalAction"
        @close="closeModal"
      />
    </div>
  `
})

async function flush(): Promise<void> {
  await Promise.resolve()
  await nextTick()
  await Promise.resolve()
  await nextTick()
}

function mountHarness(actions: PendingAction[]) {
  const pinia = createPinia()
  setActivePinia(pinia)
  vi.spyOn(api, 'listApprovals').mockResolvedValue({ pending_actions: actions, count: actions.length })

  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp(Harness)
  app.use(pinia)
  app.mount(host)
  const store = useApprovalsStore()
  cleanups.push(() => {
    app.unmount()
    host.remove()
  })
  return { host, store }
}

describe('Approvals Inspect flow and deep links', () => {
  beforeEach(() => {
    setUiLang('en')
    window.location.hash = ''
    vi.restoreAllMocks()
  })

  afterEach(() => {
    while (cleanups.length) cleanups.pop()?.()
    window.location.hash = ''
    vi.restoreAllMocks()
  })

  it('non-compact Inspect opens the existing global approval modal with metadata', async () => {
    const action = approvalAction('act_inspect')
    const { host, store } = mountHarness([action])
    await flush()

    const inspectButton = Array.from(host.querySelectorAll('button')).find(
      (button) => button.textContent?.trim() === 'Inspect'
    ) as HTMLButtonElement | undefined
    expect(inspectButton).toBeTruthy()
    inspectButton!.click()
    await flush()

    expect(store.activeModalAction?.action_id).toBe('act_inspect')
    const dialog = document.body.querySelector('[role="dialog"]')
    expect(dialog).toBeTruthy()
    expect(dialog!.textContent).toContain('Operator Approvals')
    expect(dialog!.textContent).toContain('Created')
    expect(dialog!.textContent).toContain('Status')
    expect(dialog!.textContent).toContain('pending')
    expect(dialog!.textContent).toContain('Timeout')
    expect(dialog!.textContent).toContain('42 s')
    const nestedInspect = Array.from(dialog!.querySelectorAll('button')).find(
      (button) => button.textContent?.trim() === 'Inspect'
    )
    expect(nestedInspect).toBeUndefined()
  })

  it.each([0, -2, null])('omits invalid optional timeout metadata from the modal (%s)', async (timeoutS) => {
    const action = approvalAction('act_invalid_metadata', {
      created_at: Number.NaN,
      timeout_s: timeoutS
    })
    const { host } = mountHarness([action])
    await flush()

    const inspectButton = Array.from(host.querySelectorAll('button')).find(
      (button) => button.textContent?.trim() === 'Inspect'
    ) as HTMLButtonElement | undefined
    inspectButton!.click()
    await flush()

    const dialog = document.body.querySelector('[role="dialog"]')
    expect(dialog).toBeTruthy()
    expect(dialog!.textContent).toContain('Status')
    expect(dialog!.textContent).not.toContain('Created')
    expect(dialog!.textContent).not.toContain('Timeout')
    expect(dialog!.textContent).not.toContain(`${timeoutS} s`)
  })

  it('omits missing status and invalid date metadata without inventing defaults', async () => {
    const action = approvalAction('act_invalid_date', {
      created_at: Number.MAX_VALUE,
      timeout_s: 42
    })
    delete action.status
    const { host } = mountHarness([action])
    await flush()

    const inspectButton = Array.from(host.querySelectorAll('button')).find(
      (button) => button.textContent?.trim() === 'Inspect'
    ) as HTMLButtonElement | undefined
    inspectButton!.click()
    await flush()

    const dialog = document.body.querySelector('[role="dialog"]')
    expect(dialog).toBeTruthy()
    expect(dialog!.textContent).not.toContain('Created')
    expect(dialog!.textContent).not.toContain('Status')
    expect(dialog!.textContent).toContain('Timeout')
  })

  it('renders useful non-patch preview text inside the mounted card', async () => {
    const action = approvalAction('act_plain_preview', {
      tool_name: 'run_command',
      risk_level: 'high',
      params: { command: 'npm test' },
      preview: 'EXEC Command: npm test\nWorking directory: web'
    })
    const { host } = mountHarness([action])
    await flush()

    expect(host.textContent).toContain('Working directory: web')
    const plainPreview = Array.from(host.querySelectorAll('pre')).find((node) =>
      node.textContent?.includes('Working directory: web')
    )
    expect(plainPreview).toBeTruthy()
    expect(plainPreview!.className).toContain('whitespace-pre-wrap')
    expect(plainPreview!.className).toContain('break-words')
  })

  it('uses localized Polish metadata labels in the modal', async () => {
    setUiLang('pl')
    const action = approvalAction('act_polish_metadata')
    const { host } = mountHarness([action])
    await flush()

    const inspectButton = Array.from(host.querySelectorAll('button')).find(
      (button) => button.textContent?.trim() === 'Pełny podgląd'
    ) as HTMLButtonElement | undefined
    expect(inspectButton).toBeTruthy()
    inspectButton!.click()
    await flush()

    const dialog = document.body.querySelector('[role="dialog"]')
    expect(dialog).toBeTruthy()
    expect(dialog!.textContent).toContain('Akceptacja operatora')
    expect(dialog!.textContent).toContain('Utworzono')
    expect(dialog!.textContent).toContain('Limit czasu')
  })

  it('keeps long approval identifiers inside wrapping modal content', async () => {
    const longId = `act_${'x'.repeat(118)}`
    const action = approvalAction(longId)
    const { host } = mountHarness([action])
    await flush()

    const inspectButton = Array.from(host.querySelectorAll('button')).find(
      (button) => button.textContent?.trim() === 'Inspect'
    ) as HTMLButtonElement | undefined
    inspectButton!.click()
    await flush()

    const dialog = document.body.querySelector('[role="dialog"]')
    expect(dialog).toBeTruthy()
    const idNode = Array.from(dialog!.querySelectorAll('span')).find((node) => node.textContent === longId)
    expect(idNode).toBeTruthy()
    expect(idNode!.className).toContain('break-words')
    expect(idNode!.closest('p')?.className).toContain('break-words')
  })

  it('renders missing risk metadata as inferred high risk instead of safe', async () => {
    const action = approvalAction('act_inferred_risk')
    delete action.risk_level
    const { host } = mountHarness([action])
    await flush()

    expect(host.textContent).toContain('high risk · client-inferred')
    expect(host.textContent).not.toContain('low risk')
  })

  it('opens a valid approval deep link after fetch without changing the hash', async () => {
    window.location.hash = '#approvals?id=act_deep'
    const { store } = mountHarness([approvalAction('act_deep')])
    await flush()

    expect(store.activeModalAction?.action_id).toBe('act_deep')
    expect(window.location.hash).toBe('#approvals?id=act_deep')
  })

  it('ignores a valid deep-link id when no matching pending action exists', async () => {
    window.location.hash = '#approvals?id=act_missing'
    const { store } = mountHarness([approvalAction('act_present')])
    await flush()

    expect(store.activeModalAction).toBeNull()
    expect(window.location.hash).toBe('#approvals?id=act_missing')
  })

  it('responds to hashchange while mounted and silently ignores invalid ids', async () => {
    window.location.hash = '#approvals'
    const { store } = mountHarness([approvalAction('act_first'), approvalAction('act_second')])
    await flush()
    expect(store.activeModalAction).toBeNull()

    window.location.hash = '#approvals?id=act_second'
    window.dispatchEvent(new Event('hashchange'))
    await flush()
    expect(store.activeModalAction?.action_id).toBe('act_second')

    store.closeModal()
    window.location.hash = '#approvals?id=act%20invalid'
    window.dispatchEvent(new Event('hashchange'))
    await flush()
    expect(store.activeModalAction).toBeNull()
    expect(window.location.hash).toBe('#approvals?id=act%20invalid')
  })

  it('removes the hashchange listener on unmount', async () => {
    window.location.hash = '#approvals'
    const { store } = mountHarness([approvalAction('act_late')])
    await flush()
    expect(store.activeModalAction).toBeNull()

    while (cleanups.length) cleanups.pop()?.()
    window.location.hash = '#approvals?id=act_late'
    window.dispatchEvent(new Event('hashchange'))
    await flush()

    expect(store.activeModalAction).toBeNull()
  })
})
