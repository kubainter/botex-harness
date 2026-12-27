import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { createApp, nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import type { TaskDetail, VerifySummary } from '../api/types'
import { setUiLang } from '../i18n'
import { useTasksStore } from '../stores/tasks'
import TaskDetailPanel from '../components/tasks/TaskDetailPanel.vue'

vi.mock('../api/ws', () => ({
  wsManager: {
    subscribeTask: vi.fn(() => () => {})
  }
}))

const cleanups: Array<() => void> = []

function makeTask(verifySummary?: VerifySummary | null): TaskDetail {
  return {
    task_id: 'task-verify-summary',
    status: 'DONE',
    created_at: 1700000000,
    finished_at: 1700000001,
    result: 'done',
    result_data: verifySummary === undefined ? {} : { verify_summary: verifySummary },
    request: null,
    progress: null,
    turns: []
  }
}

function mountPanel(task: TaskDetail) {
  const pinia = createPinia()
  setActivePinia(pinia)
  const tasksStore = useTasksStore()
  vi.spyOn(tasksStore, 'loadTaskEvents').mockResolvedValue([])

  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp(TaskDetailPanel, { task })
  app.use(pinia)
  app.mount(host)
  cleanups.push(() => {
    app.unmount()
    host.remove()
  })
  return { host, tasksStore }
}

function summaryCard(host: HTMLElement): HTMLElement {
  const card = host.querySelector('[data-testid="verification-summary"]') as HTMLElement | null
  expect(card).toBeTruthy()
  return card as HTMLElement
}

beforeEach(() => {
  setUiLang('en')
})

afterEach(() => {
  while (cleanups.length) cleanups.pop()?.()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('TaskDetailPanel remote verification summary', () => {
  it('stays hidden for legacy results without a verification summary', async () => {
    const { host } = mountPanel(makeTask())
    await nextTick()

    expect(host.querySelector('[data-testid="verification-summary"]')).toBeNull()
    expect(host.textContent).not.toContain('Remote verification')
  })

  it('renders a passing verification with cleanup and positive rollback details', async () => {
    const { host } = mountPanel(
      makeTask({
        status: 'passed',
        exit_code: 0,
        duration_ms: 1540,
        process_reaped: true,
        taint_blocked: false,
        truncated: false,
        rollback_ok: true,
        restored_paths: ['src/app.ts', 'src/lib/util.ts']
      })
    )
    await nextTick()

    const card = summaryCard(host)
    expect(card.textContent).toContain('Remote verification')
    expect(card.textContent).toContain('Passed')
    expect(card.textContent).toContain('1.5 s')
    expect(card.textContent).toContain('0')
    expect(card.textContent).toContain('Process cleanup confirmed')
    expect(card.textContent).toContain('Rollback completed')
    expect(card.textContent).toContain('2 files restored')
    expect(card.textContent).toContain('src/app.ts')
    expect(card.textContent).toContain('src/lib/util.ts')
    expect(card.textContent).not.toContain('Process cleanup not confirmed')

    const statusBadge = Array.from(card.querySelectorAll('span.rounded-full')).find(
      (el) => el.textContent?.trim() === 'Passed'
    ) as HTMLElement
    expect(statusBadge.className).toContain('text-emerald-300')
  })

  it('renders unreaped, guard, truncation, and failed rollback warnings with capped paths', async () => {
    const restoredPaths = Array.from({ length: 8 }, (_, i) => `src/file-${i + 1}.ts`)
    const { host } = mountPanel(
      makeTask({
        status: 'failed',
        exit_code: 1,
        duration_ms: 860,
        process_reaped: false,
        taint_blocked: true,
        truncated: true,
        rollback_ok: false,
        restored_paths: restoredPaths
      })
    )
    await nextTick()

    const card = summaryCard(host)
    expect(card.textContent).toContain('Failed')
    expect(card.textContent).toContain('860 ms')
    expect(card.textContent).toContain('Process cleanup not confirmed')
    expect(card.textContent).toContain('Safety guard blocked the run')
    expect(card.textContent).toContain('Output truncated')
    expect(card.textContent).toContain('Rollback not confirmed')
    expect(card.textContent).toContain('8 files restored')
    expect(card.textContent).toContain('src/file-1.ts')
    expect(card.textContent).toContain('src/file-6.ts')
    expect(card.textContent).not.toContain('src/file-7.ts')
    expect(card.textContent).toContain('+2 more files')

    const cleanupBadge = Array.from(card.querySelectorAll('span.rounded-full')).find(
      (el) => el.textContent?.trim() === 'Process cleanup not confirmed'
    ) as HTMLElement
    expect(cleanupBadge.className).toContain('text-amber-300')
    const rollbackBadge = Array.from(card.querySelectorAll('span.rounded-full')).find(
      (el) => el.textContent?.trim() === 'Rollback not confirmed'
    ) as HTMLElement
    expect(rollbackBadge.className).toContain('text-rose-300')
  })

  it('shows restored files without inventing a rollback failure when the flag is absent', async () => {
    const { host } = mountPanel(
      makeTask({
        status: 'failed',
        exit_code: 1,
        duration_ms: 100,
        process_reaped: true,
        restored_paths: ['src/restored.ts']
      })
    )
    await nextTick()

    const card = summaryCard(host)
    expect(card.textContent).toContain('1 file restored')
    expect(card.textContent).toContain('src/restored.ts')
    expect(card.textContent).not.toContain('Rollback not confirmed')
  })

  it('maps blocked verification to a visible amber status badge', async () => {
    const { host } = mountPanel(
      makeTask({
        status: 'blocked',
        exit_code: null,
        duration_ms: 25,
        process_reaped: true,
        taint_blocked: true
      })
    )
    await nextTick()

    const card = summaryCard(host)
    const statusBadge = Array.from(card.querySelectorAll('span.rounded-full')).find(
      (el) => el.textContent?.trim() === 'Blocked'
    ) as HTMLElement
    expect(statusBadge.className).toContain('text-amber-300')
  })

  it('normalizes unknown status values instead of exposing raw machine strings', async () => {
    const { host } = mountPanel(
      makeTask({
        status: 'unexpected_machine_state',
        exit_code: null,
        duration_ms: null,
        process_reaped: null
      })
    )
    await nextTick()

    const card = summaryCard(host)
    expect(card.textContent).toContain('Unknown')
    expect(card.textContent).not.toContain('unexpected_machine_state')
    expect(card.textContent).toContain('—')
  })

  it('renders Polish operator copy and pluralized restored-file counts', async () => {
    setUiLang('pl')
    const { host } = mountPanel(
      makeTask({
        status: 'passed',
        exit_code: 0,
        duration_ms: 1200,
        process_reaped: true,
        rollback_ok: true,
        restored_paths: ['src/a.ts', 'src/b.ts']
      })
    )
    await nextTick()

    const card = summaryCard(host)
    expect(card.textContent).toContain('Zdalna weryfikacja')
    expect(card.textContent).toContain('Zaliczona')
    expect(card.textContent).toContain('Cofnięcie zakończone')
    expect(card.textContent).toContain('Przywrócono 2 pliki')
    expect(card.textContent).not.toContain('Remote verification')
  })
})
