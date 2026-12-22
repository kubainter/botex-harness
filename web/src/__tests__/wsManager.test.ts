import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { wsManager } from '../api/ws'
import { setStoredAccessToken, setStoredBackendUrl } from '../api/client'

class MockWebSocket {
  static CONNECTING = 0
  static OPEN = 1
  static CLOSING = 2
  static CLOSED = 3
  static instances: MockWebSocket[] = []

  readyState = MockWebSocket.CONNECTING
  sent: Record<string, unknown>[] = []
  onopen: (() => void) | null = null
  onmessage: ((ev: { data: string }) => void) | null = null
  onerror: ((ev: unknown) => void) | null = null
  onclose: ((ev: { code: number }) => void) | null = null

  constructor(public url: string) {
    MockWebSocket.instances.push(this)
  }

  open() {
    this.readyState = MockWebSocket.OPEN
    this.onopen?.()
  }

  receive(payload: Record<string, unknown>) {
    this.onmessage?.({ data: JSON.stringify(payload) })
  }

  close(code = 1000) {
    this.readyState = MockWebSocket.CLOSED
    this.onclose?.({ code })
  }

  send(data: string) {
    this.sent.push(JSON.parse(data))
  }
}

const unsubs: Array<() => void> = []

beforeEach(() => {
  vi.useFakeTimers()
  vi.spyOn(Math, 'random').mockReturnValue(0)
  MockWebSocket.instances = []
  vi.stubGlobal('WebSocket', MockWebSocket)
  localStorage.clear()
  setStoredBackendUrl('https://cloud.example.test')
  setStoredAccessToken('tok_ws')
})

afterEach(() => {
  while (unsubs.length > 0) {
    unsubs.pop()?.()
  }
  wsManager.disconnect()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

describe('api/ws WebSocketManager', () => {
  it('isolates SWARM_EVENT_TYPES from chat chunk listeners', () => {
    const chunks: unknown[] = []
    const swarm: unknown[] = []
    unsubs.push(wsManager.onChunk((c) => chunks.push(c)))
    unsubs.push(wsManager.onSwarmEvent((e) => swarm.push(e)))

    wsManager.connect()
    const socket = MockWebSocket.instances[0]
    expect(socket.url).toBe('wss://cloud.example.test/api/chat/ws')
    socket.open()

    for (const type of [
      'bot_status',
      'host_harness_update',
      'work_order_update',
      'work_order_event',
      'channel_message',
      'host_workspace_update',
      'host_workspaces_update'
    ]) {
      socket.receive({ type, ok: true })
    }
    socket.receive({ type: 'token', content: 'hi' })

    expect(swarm).toHaveLength(7)
    expect(chunks).toEqual([{ type: 'token', content: 'hi' }])
  })

  it('authenticates, answers ping with pong, and resubscribes tasks on reconnect', () => {
    const taskEvents: unknown[] = []
    unsubs.push(wsManager.subscribeTask('task_42', (ev) => taskEvents.push(ev)))

    wsManager.connect()
    const sock1 = MockWebSocket.instances[0]
    sock1.open()
    expect(sock1.sent).toEqual([
      { type: 'auth', token: 'tok_ws' },
      { type: 'task_subscribe', task_id: 'task_42' }
    ])

    sock1.receive({ type: 'ping' })
    expect(sock1.sent.at(-1)?.type).toBe('pong')

    sock1.receive({ type: 'task_event', task_id: 'task_42', event: { kind: 'step', seq: 1 } })
    expect(taskEvents).toEqual([{ kind: 'step', seq: 1 }])

    // Unexpected close triggers reconnect + resubscribe.
    sock1.close(1006)
    vi.advanceTimersByTime(1000)
    expect(MockWebSocket.instances).toHaveLength(2)
    const sock2 = MockWebSocket.instances[1]
    sock2.open()
    expect(sock2.sent).toEqual([
      { type: 'auth', token: 'tok_ws' },
      { type: 'task_subscribe', task_id: 'task_42' }
    ])
  })

  it('backs off exponentially on unexpected closes and halts on 1008 Unauthorized', () => {
    wsManager.connect()
    MockWebSocket.instances[0].close(1006)
    vi.advanceTimersByTime(999)
    expect(MockWebSocket.instances).toHaveLength(1)
    vi.advanceTimersByTime(1)
    expect(MockWebSocket.instances).toHaveLength(2)

    MockWebSocket.instances[1].close(1006)
    vi.advanceTimersByTime(1499)
    expect(MockWebSocket.instances).toHaveLength(2)
    vi.advanceTimersByTime(1)
    expect(MockWebSocket.instances).toHaveLength(3)

    // 1008 stops reconnect loop completely.
    MockWebSocket.instances[2].close(1008)
    vi.advanceTimersByTime(60_000)
    expect(MockWebSocket.instances).toHaveLength(3)
  })
})
