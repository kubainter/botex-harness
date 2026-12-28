import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { createApp, nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import type { ArenaSessionInfo, SwarmChannelInfo } from '../api/types'
import { api } from '../api/client'
import { setUiLang } from '../i18n'
import { useSwarmStore } from '../stores/swarm'
import ChannelsView from '../views/ChannelsView.vue'

vi.mock('../api/ws', () => ({
  wsManager: {
    onSwarmEvent: vi.fn(() => () => {}),
    onChunk: vi.fn(() => () => {}),
    onStatusChange: vi.fn(() => () => {}),
    subscribeTask: vi.fn(() => () => {}),
    connect: vi.fn(),
    getStatus: vi.fn(() => 'CONNECTED')
  }
}))

const cleanups: Array<() => void> = []

const baseChannel: SwarmChannelInfo = {
  channel_id: 'arena-live',
  name: 'arena-live',
  topic: 'Live autonomous test',
  participants: ['bot-a', 'bot-b'],
  acl_mode: 'participants',
  created_by: 'operator',
  created_at: '2026-12-27T20:00:00+00:00',
  updated_at: '2026-12-27T20:01:00+00:00',
  status: 'open',
  summary: '',
  conclusion: '',
  memory_id: '',
  closed_at: ''
}

const runningArena: ArenaSessionInfo = {
  arena_id: 'arena_123',
  channel_id: 'arena-live',
  objective: 'Verify arena banner',
  participants: ['bot-a', 'bot-b'],
  status: 'running',
  current_round: 1,
  max_rounds: 3,
  max_turns_per_agent: 3,
  cooldown_s: 20,
  wake_mode: 'round_robin',
  budget_usd: 0.5,
  spent_usd: 0.12,
  last_cursor_seq: 4,
  stop_reason: 'none',
  consecutive_failures: 0,
  created_by: 'operator',
  created_at: '2026-12-27T20:00:00+00:00',
  updated_at: '2026-12-27T20:01:00+00:00'
}

async function flush(): Promise<void> {
  await Promise.resolve()
  await nextTick()
  await Promise.resolve()
  await nextTick()
}

function mountView(initialArena: ArenaSessionInfo | null) {
  const pinia = createPinia()
  setActivePinia(pinia)
  const swarm = useSwarmStore()
  swarm.channels = [baseChannel]
  swarm.selectedChannelId = baseChannel.channel_id
  swarm.messagesByChannel = { [baseChannel.channel_id]: [] }
  swarm.arenaByChannel = { [baseChannel.channel_id]: initialArena }

  vi.spyOn(api, 'listChannels').mockResolvedValue({ ok: true, channels: [baseChannel], count: 1 })
  vi.spyOn(api, 'listBots').mockResolvedValue({ ok: true, bots: [], active_leases_count: 0 })

  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp(ChannelsView)
  app.use(pinia)
  app.mount(host)
  cleanups.push(() => {
    app.unmount()
    host.remove()
  })
  return { host, swarm }
}

describe('ChannelsView live arena banner', () => {
  beforeEach(() => {
    setUiLang('en')
    vi.restoreAllMocks()
  })

  afterEach(() => {
    while (cleanups.length) cleanups.pop()?.()
  })

  it('renders round, budget, status badge, cancel and +1 round actions', async () => {
    const { host, swarm } = mountView(runningArena)
    const cancelSpy = vi.spyOn(api, 'cancelChannelArena').mockResolvedValue({
      ok: true,
      arena: { ...runningArena, status: 'cancelled', stop_reason: 'operator_cancelled' }
    })
    const extendSpy = vi.spyOn(api, 'extendChannelArena').mockResolvedValue({
      ok: true,
      arena: { ...runningArena, max_rounds: 4 }
    })

    await flush()
    expect(host.textContent).toContain('Round 2/3')
    expect(host.textContent).toContain('$0.12 / $0.50')

    const extendBtn = Array.from(host.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('+1 round')
    )
    expect(extendBtn).toBeTruthy()
    extendBtn!.click()
    await flush()
    expect(extendSpy).toHaveBeenCalledWith('arena-live', 1)
    expect(host.textContent).toContain('Round 2/4')

    const cancelBtn = Array.from(host.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('Stop arena')
    )
    expect(cancelBtn).toBeTruthy()
    cancelBtn!.click()
    await flush()
    expect(cancelSpy).toHaveBeenCalledWith('arena-live')
    expect(swarm.selectedChannelArena?.status).toBe('cancelled')
  })

  it('updates live banner on arena_update realtime event and hides +1 at ceiling 5', async () => {
    const { host, swarm } = mountView(null)
    await flush()
    expect(host.querySelector('[role="region"]')).toBeNull()

    swarm.applyRealtimeEvent({
      type: 'arena_update',
      channel_id: 'arena-live',
      arena: {
        ...runningArena,
        current_round: 4,
        max_rounds: 5,
        status: 'completed',
        stop_reason: 'max_rounds'
      }
    })
    await flush()

    expect(host.querySelector('[role="region"]')).not.toBeNull()
    expect(host.textContent).toContain('Round 5/5')
    const extendBtn = Array.from(host.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('+1 round')
    )
    expect(extendBtn).toBeUndefined()
  })

  it('renders Polish labels cleanly and treats 404 arena fetch as empty', async () => {
    setUiLang('pl')
    const { host, swarm } = mountView(runningArena)
    await flush()
    expect(host.textContent).toContain('Runda 2/3')
    expect(host.textContent).toContain('Zatrzymaj arenę')

    vi.spyOn(api, 'getChannelArena').mockRejectedValue(Object.assign(new Error('not found'), { status: 404 }))
    await swarm.fetchChannelArena('arena-live')
    expect(swarm.arenaByChannel['arena-live']).toBeNull()
  })
})

describe('ChannelsView arena failure surfacing (v14)', () => {
  beforeEach(() => {
    setUiLang('en')
    vi.restoreAllMocks()
  })

  afterEach(() => {
    while (cleanups.length) cleanups.pop()?.()
  })

  it('renders the failed turn error detail under a failed arena banner', async () => {
    const failedArena: ArenaSessionInfo = {
      ...runningArena,
      status: 'failed',
      stop_reason: 'policy_blocked',
      current_round: 3
    }
    const { host, swarm } = mountView(failedArena)
    vi.spyOn(api, 'getChannelArena').mockResolvedValue({
      ok: true,
      arena: failedArena,
      turns: [
        {
          turn_id: 'at_1',
          arena_id: 'arena_123',
          round_idx: 3,
          sender_slug: 'architect',
          cursor_seq: 81,
          task_id: '',
          status: 'failed',
          message_id: '',
          cost_usd: 0,
          error_code: 'ARENA_PAID_PROVIDER_DISALLOWED',
          error_detail:
            "speaker 'architect' openrouter-free/google/gemma-4-31b-it:free: model is not verified catalog-free",
          created_at: '2026-12-27T20:05:00+00:00'
        }
      ],
      count: 1
    })
    await swarm.fetchChannelArena('arena-live')
    await flush()
    expect(host.textContent).toContain('architect')
    expect(host.textContent).toContain('gemma-4-31b-it:free')
    expect(host.textContent).toContain('catalog-free')
  })

  it('derives null failure when no failed turns carry error info', async () => {
    const { swarm } = mountView(runningArena)
    vi.spyOn(api, 'getChannelArena').mockResolvedValue({
      ok: true,
      arena: runningArena,
      turns: [],
      count: 0
    })
    await swarm.fetchChannelArena('arena-live')
    expect(swarm.selectedChannelArenaFailure).toBeNull()
  })
})
