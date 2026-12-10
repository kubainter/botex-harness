// Pure hash-route parsing shared by the app shell and deep-linked views.
// Kept free of DOM access so deep links can be unit-tested.

export interface HashRoute {
  view: string
  query: string
}

/** Anchor target of the keyboard skip link; it is never a route. */
export const SKIP_LINK_HASH = '#main-content'

export function isSkipLinkHash(rawHash: string): boolean {
  return rawHash === SKIP_LINK_HASH
}

/** Parse `#view?a=1&b=2` into its view id and the raw (still encoded) query string. */
export function parseHashRoute(
  rawHash: string,
  validViews: ReadonlySet<string>,
  fallback: string = 'chat'
): HashRoute {
  const trimmed = rawHash.replace(/^#/, '')
  const qIdx = trimmed.indexOf('?')
  const viewPart = qIdx >= 0 ? trimmed.slice(0, qIdx) : trimmed
  const queryPart = qIdx >= 0 ? trimmed.slice(qIdx + 1) : ''
  if (validViews.has(viewPart)) {
    return { view: viewPart, query: queryPart }
  }
  return { view: fallback, query: '' }
}

/**
 * Read the allowed params from a raw hash query string. Unknown keys, empty
 * values and values that do not decode are omitted.
 */
export function parseHashQuery(query: string, allowedKeys: readonly string[]): Record<string, string> {
  const out: Record<string, string> = {}
  if (!query) return out
  for (const pair of query.split('&')) {
    const eq = pair.indexOf('=')
    if (eq < 0) continue
    const key = pair.slice(0, eq)
    // A literal __proto__ would target the result object's prototype; it never
    // passes, even if a caller allows dynamic keys.
    if (key === '__proto__' || !allowedKeys.includes(key)) continue
    let value: string
    try {
      value = decodeURIComponent(pair.slice(eq + 1).replace(/\+/g, ' '))
    } catch {
      continue
    }
    if (value) out[key] = value
  }
  return out
}
