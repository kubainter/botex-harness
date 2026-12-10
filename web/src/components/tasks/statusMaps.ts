// Mirrors the backend task-status / failure-kind taxonomy.
const LIMIT_STATUSES = new Set([
  'MAX_TURNS_REACHED', 'TOKEN_LIMIT', 'TIME_LIMIT', 'BUDGET_EXCEEDED', 'PRICE_EXCEEDED',
  'INCOMPLETE', 'STAGNANT_ROLLBACK', 'BLOCKED', 'UNSUPPORTED'
])
const FAILURE_STATUSES = new Set([
  'FAILED', 'API_ERROR', 'REQUEST_TIMEOUT', 'ERROR', 'CONFIG_ERROR',
  'ZDR_VIOLATION', 'VERIFICATION_FAILED', 'DONE_WITHOUT_WRITE', 'ABORTED'
])

// Dots stay static on purpose: the badge beside each one names the state, and a
// list where every active row pulses reads as noise rather than liveness.
export function statusDotColor(status: string): string {
  if (status === 'DONE') return 'bg-emerald-400'
  if (status === 'RUNNING') return 'bg-cyan-400'
  if (status === 'QUEUED') return 'bg-amber-400'
  if (FAILURE_STATUSES.has(status)) return 'bg-rose-500'
  if (LIMIT_STATUSES.has(status)) return 'bg-amber-400'
  return 'bg-slate-400'
}

export type BadgeVariant = 'default' | 'success' | 'warning' | 'danger' | 'info' | 'purple'

export function statusBadgeVariant(status: string): BadgeVariant {
  if (status === 'DONE') return 'success'
  if (status === 'RUNNING') return 'info'
  if (FAILURE_STATUSES.has(status)) return 'danger'
  if (LIMIT_STATUSES.has(status) || status === 'QUEUED') return 'warning'
  return 'default'
}

// --- WorkOrders ---------------------------------------------------------------

// Mirror of the supervisor WorkOrder FSM: transitions out of these statuses
// are rejected server-side, so the inspector hides lifecycle actions and
// treats the run as settled.
export const ORDER_TERMINAL_STATUSES = new Set(['DONE', 'FAILED', 'BLOCKED', 'NEEDS_HUMAN', 'FENCED', 'CANCELLED'])

/** Pinned in the rail: still moving, or parked until the operator acts. */
export const ACTIVE_STATUSES = new Set([
  'RUNNING',
  'QUEUED',
  'PAUSED',
  'STUCK',
  'TRIAGED',
  'HANDOFF',
  'VERIFYING',
  'BLOCKED',
  'NEEDS_HUMAN'
])

/** The "Errors" filter: failed runs and orders that were fenced off. */
export const ERROR_STATUSES = new Set(['FAILED', 'BLOCKED', 'FENCED'])

export function isTerminalOrder(status: string): boolean {
  return ORDER_TERMINAL_STATUSES.has(status)
}

/** Failed or blocked runs — the task counterpart of the "Errors" filter. */
export function isTaskErrorStatus(status: string): boolean {
  return FAILURE_STATUSES.has(status) || status === 'BLOCKED'
}

export function orderDotColor(status: string): string {
  switch (status) {
    case 'DONE': return 'bg-emerald-400'
    case 'RUNNING':
    case 'VERIFYING':
    case 'HANDOFF': return 'bg-cyan-400'
    case 'QUEUED':
    case 'PAUSED':
    case 'STUCK':
    case 'TRIAGED':
    case 'NEEDS_HUMAN':
    case 'BLOCKED': return 'bg-amber-400'
    case 'FAILED':
    case 'CANCELLED': return 'bg-rose-500'
    case 'FENCED': return 'bg-violet-400'
    default: return 'bg-slate-400'
  }
}

export function orderBadgeVariant(status: string): BadgeVariant {
  switch (status) {
    case 'DONE': return 'success'
    case 'RUNNING':
    case 'VERIFYING':
    case 'HANDOFF': return 'info'
    case 'QUEUED':
    case 'PAUSED':
    case 'STUCK':
    case 'TRIAGED':
    case 'NEEDS_HUMAN':
    case 'BLOCKED': return 'warning'
    case 'FENCED': return 'purple'
    case 'FAILED': return 'danger'
    default: return 'default'
  }
}

// --- Lifecycle events (shared by both inspectors) -----------------------------

const EVENT_KIND_COLORS: Record<string, string> = {
  provider_resolved: 'text-cyan-300',
  attempt_start: 'text-sky-300',
  attempt_end: 'text-sky-400',
  tool_call: 'text-teal-300',
  completion_parse: 'text-emerald-300',
  contract_gate: 'text-amber-300',
  retry_wait: 'text-amber-400',
  approval_wait: 'text-rose-300',
  usage: 'text-slate-400',
  no_progress: 'text-rose-400',
  devin_update: 'text-teal-300',
  waiting_for_input: 'text-amber-300',
  task_state: 'text-cyan-200',
  error: 'text-rose-400',
  started: 'text-cyan-300',
  dispatched: 'text-cyan-300',
  spawned: 'text-sky-300',
  fenced: 'text-violet-300',
  reconciled: 'text-amber-300',
  heartbeat: 'text-slate-400'
}

export function eventKindColor(kind: string): string {
  return EVENT_KIND_COLORS[kind] || 'text-slate-400'
}
