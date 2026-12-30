import { parseHashQuery, parseHashRoute } from './hashRoute'

/** Extract a syntactically safe approval id from `#approvals?id=...`. */
export function approvalIdFromHash(rawHash: string): string | null {
  const route = parseHashRoute(rawHash, new Set(['approvals']), 'chat')
  if (route.view !== 'approvals') return null
  const params = parseHashQuery(route.query, ['id'])
  const id = params.id?.trim() || ''
  return /^[A-Za-z0-9_-]{1,128}$/.test(id) ? id : null
}
