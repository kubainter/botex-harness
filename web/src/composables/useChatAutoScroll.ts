import { nextTick, ref, watch, type Ref } from 'vue'

export interface ScrollableMessage {
  id?: string
  content?: string
}

// Pin-aware auto-scroll: initial hydration and session switches snap to the
// latest message, streaming snaps only while the operator is pinned near the
// bottom, and scrolling up preserves reading position with an unseen count.
// All auto-scroll decisions must go through this composable — never reintroduce
// unconditional bottom snapping in streaming code paths.
export function useChatAutoScroll(
  scrollContainer: Ref<HTMLElement | null>,
  sessionId: Ref<string>,
  messages: Ref<ScrollableMessage[]>,
  bottomThresholdPx: number = 80
) {
  const isPinnedToBottom = ref(true)
  const unseenCount = ref(0)

  let lastSessionId: string | undefined = undefined
  let lastTailId: string | null = null
  let pendingInitialSnap = true

  function snapToBottom() {
    const el = scrollContainer.value
    if (el) {
      el.scrollTop = el.scrollHeight
    }
    if (typeof requestAnimationFrame === 'function') {
      requestAnimationFrame(() => {
        const target = scrollContainer.value
        if (target) {
          target.scrollTop = target.scrollHeight
        }
      })
    }
  }

  async function scrollToBottom() {
    await nextTick()
    snapToBottom()
  }

  function onScroll(): void {
    const el = scrollContainer.value
    if (!el) return
    const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight
    const pinned = distanceFromBottom <= bottomThresholdPx
    isPinnedToBottom.value = pinned
    if (pinned) {
      unseenCount.value = 0
    }
  }

  function jumpToLatest(): void {
    isPinnedToBottom.value = true
    unseenCount.value = 0
    snapToBottom()
  }

  function tailIdOf(list: ScrollableMessage[]): string | null {
    const tail = list[list.length - 1]
    if (!tail) return null
    // Production ChatMessage always carries a stable id; the length fallback
    // keeps id-less fixtures/appends distinguishable in tests.
    return tail.id ?? `len:${list.length}`
  }

  watch(
    [() => sessionId.value, () => messages.value, () => messages.value.length],
    () => {
      const currentSessionId = sessionId.value
      const list = messages.value

      if (currentSessionId !== lastSessionId) {
        lastSessionId = currentSessionId
        isPinnedToBottom.value = true
        unseenCount.value = 0
        pendingInitialSnap = true
        lastTailId = null

        if (list.length > 0) {
          lastTailId = tailIdOf(list)
          pendingInitialSnap = false
          snapToBottom()
        }
        return
      }

      if (list.length === 0) {
        return
      }

      const tailId = tailIdOf(list)

      if (pendingInitialSnap) {
        pendingInitialSnap = false
        lastTailId = tailId
        isPinnedToBottom.value = true
        unseenCount.value = 0
        snapToBottom()
        return
      }

      // Same tail means the list re-rendered unchanged or history was prepended.
      if (tailId === lastTailId) {
        return
      }

      const prevTailId = lastTailId
      lastTailId = tailId

      if (isPinnedToBottom.value) {
        snapToBottom()
        return
      }

      if (prevTailId) {
        const prevIdx = list.findIndex((m) => m.id === prevTailId)
        if (prevIdx >= 0) {
          const added = list.length - 1 - prevIdx
          unseenCount.value += Math.max(1, added)
          return
        }
      }
      unseenCount.value += 1
    },
    { immediate: true, flush: 'post' }
  )

  // Streaming growth of the same tail message: follow only while pinned, and
  // never count token-level growth as unseen.
  watch(
    () => messages.value[messages.value.length - 1]?.content,
    () => {
      if (messages.value.length > 0 && isPinnedToBottom.value) {
        snapToBottom()
      }
    },
    { flush: 'post' }
  )

  return {
    isPinnedToBottom,
    unseenCount,
    onScroll,
    jumpToLatest,
    scrollToBottom
  }
}
