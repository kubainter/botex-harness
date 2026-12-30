// Warms the Sigma async chunk (download/parse/eval) during browser idle time so
// the first graph open does not pay the full cold-module cost. Never initializes
// a Sigma instance or runs layout work — graph mode keeps its own loading path.
// The chunk stays out of install-precache; runtime caching is unchanged.

interface IdleCapableWindow {
  requestIdleCallback?: (callback: () => void, options?: { timeout: number }) => number
  cancelIdleCallback?: (handle: number) => void
}

export function scheduleSigmaIdlePrefetch(
  win: IdleCapableWindow = typeof window !== 'undefined' ? window : {},
): () => void {
  let idleHandle: number | null = null
  let fallbackTimer: ReturnType<typeof setTimeout> | null = null

  const warm = () => {
    void import('../components/memory/graph/SigmaViewport.vue').catch(() => {})
  }

  if (typeof win.requestIdleCallback === 'function') {
    idleHandle = win.requestIdleCallback(warm, { timeout: 4000 })
  } else {
    fallbackTimer = setTimeout(warm, 1500)
  }

  return () => {
    if (idleHandle !== null && typeof win.cancelIdleCallback === 'function') {
      win.cancelIdleCallback(idleHandle)
    }
    idleHandle = null
    if (fallbackTimer !== null) clearTimeout(fallbackTimer)
    fallbackTimer = null
  }
}
