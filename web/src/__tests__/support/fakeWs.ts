import type { ConnectionStatus } from '../../api/ws'
import type { PendingAction, SwarmRealtimeEvent } from '../../api/types'

type Listener<T> = (payload: T) => void

/** Socket stand-in for unit tests: stores register listeners, tests push frames. */
export function createFakeWsManager() {
  const swarm = new Set<Listener<SwarmRealtimeEvent>>()
  const approvals = new Set<Listener<PendingAction>>()
  const chunks = new Set<Listener<unknown>>()
  const statuses = new Set<Listener<ConnectionStatus>>()
  let status: ConnectionStatus = 'DISCONNECTED'

  function setStatus(next: ConnectionStatus): void {
    status = next
    for (const fn of [...statuses]) fn(next)
  }

  return {
    emitSwarm(event: SwarmRealtimeEvent): void {
      for (const fn of [...swarm]) fn(event)
    },
    emitApproval(action: PendingAction): void {
      for (const fn of [...approvals]) fn(action)
    },
    emitChunk(payload: unknown): void {
      for (const fn of [...chunks]) fn(payload)
    },
    setStatus,
    listenerCount(): number {
      return swarm.size + approvals.size + chunks.size + statuses.size
    },
    getStatus: (): ConnectionStatus => status,
    connect: (): void => setStatus('CONNECTED'),
    disconnect: (): void => setStatus('DISCONNECTED'),
    onSwarmEvent(fn: Listener<SwarmRealtimeEvent>): () => void {
      swarm.add(fn)
      return () => {
        swarm.delete(fn)
      }
    },
    onApproval(fn: Listener<PendingAction>): () => void {
      approvals.add(fn)
      return () => {
        approvals.delete(fn)
      }
    },
    onChunk(fn: Listener<unknown>): () => void {
      chunks.add(fn)
      return () => {
        chunks.delete(fn)
      }
    },
    onStatusChange(fn: Listener<ConnectionStatus>): () => void {
      statuses.add(fn)
      fn(status)
      return () => {
        statuses.delete(fn)
      }
    }
  }
}

export type FakeWsManager = ReturnType<typeof createFakeWsManager>
