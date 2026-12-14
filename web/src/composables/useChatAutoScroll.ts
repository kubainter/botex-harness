import { nextTick, watch, type Ref } from 'vue'

export interface ScrollableMessage {
  content?: string
}

export function useChatAutoScroll(
  scrollContainer: Ref<HTMLElement | null>,
  sessionId: Ref<string>,
  messages: Ref<ScrollableMessage[]>
) {
  function snapToBottom() {
    if (scrollContainer.value) {
      scrollContainer.value.scrollTop = scrollContainer.value.scrollHeight
    }
  }

  function scheduleSnap() {
    snapToBottom()
    if (typeof requestAnimationFrame === 'function') {
      requestAnimationFrame(snapToBottom)
    }
  }

  async function scrollToBottom() {
    await nextTick()
    scheduleSnap()
  }

  watch(
    [() => sessionId.value, () => messages.value, () => messages.value.length],
    () => {
      if (messages.value.length > 0) {
        scheduleSnap()
      }
    },
    { immediate: true, flush: 'post' }
  )

  watch(
    () => messages.value[messages.value.length - 1]?.content,
    () => {
      if (messages.value.length > 0) {
        scheduleSnap()
      }
    },
    { flush: 'post' }
  )

  return { scrollToBottom }
}
