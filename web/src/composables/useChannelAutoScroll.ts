import { ref, watch, type Ref } from 'vue'

export interface ChannelScrollableMessage {
  message_id?: string
}

export interface UseChannelAutoScrollOptions {
  scrollContainer: Ref<HTMLElement | null>
  channelId: Ref<string | null>
  messages: Ref<ChannelScrollableMessage[]>
  bottomThresholdPx?: number
}

export function useChannelAutoScroll(options: UseChannelAutoScrollOptions) {
  const { scrollContainer, channelId, messages, bottomThresholdPx = 80 } = options

  const isPinnedToBottom = ref(true)
  const unseenCount = ref(0)

  let lastChannelId: string | null | undefined = undefined
  let lastTailId: string | null = null
  let pendingInitialSnap = true

  function snapToBottom(): void {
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

  watch(
    [() => channelId.value, () => messages.value, () => messages.value.length],
    () => {
      const currentChannelId = channelId.value
      const list = messages.value

      if (currentChannelId !== lastChannelId) {
        lastChannelId = currentChannelId
        isPinnedToBottom.value = true
        unseenCount.value = 0
        pendingInitialSnap = true
        lastTailId = null

        if (list.length > 0) {
          lastTailId = list[list.length - 1]?.message_id ?? null
          pendingInitialSnap = false
          snapToBottom()
        }
        return
      }

      if (list.length === 0) {
        return
      }

      const tailId = list[list.length - 1]?.message_id ?? null

      if (pendingInitialSnap) {
        pendingInitialSnap = false
        lastTailId = tailId
        isPinnedToBottom.value = true
        unseenCount.value = 0
        snapToBottom()
        return
      }

      // Same tail means loadOlder() prepended history or list re-rendered unchanged.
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
        const prevIdx = list.findIndex((m) => m.message_id === prevTailId)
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

  return {
    isPinnedToBottom,
    unseenCount,
    onScroll,
    jumpToLatest
  }
}
