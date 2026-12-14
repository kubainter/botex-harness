// @vitest-environment happy-dom
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { ref, nextTick } from 'vue'
import { useChatAutoScroll, type ScrollableMessage } from '../composables/useChatAutoScroll'

describe('useChatAutoScroll', () => {
  beforeEach(() => {
    vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => {
      cb(0)
      return 1
    })
  })

  it('scrolls to bottom on initial hydration and when switching to a session with equal message count', async () => {
    const el = document.createElement('div')
    Object.defineProperty(el, 'scrollHeight', { value: 1200, configurable: true })
    el.scrollTop = 0

    const container = ref<HTMLElement | null>(el)
    const sessionId = ref('sess-a')
    const messages = ref<ScrollableMessage[]>([
      { content: 'first' },
      { content: 'second' },
    ])

    useChatAutoScroll(container, sessionId, messages)
    await nextTick()
    expect(el.scrollTop).toBe(1200)

    // User scrolls to top, then opens another history session with the exact same length (2)
    el.scrollTop = 0
    sessionId.value = 'sess-b'
    messages.value = [{ content: 'other first' }, { content: 'other second' }]
    await nextTick()
    expect(el.scrollTop).toBe(1200)
  })

  it('scrolls to bottom when the last message streams new content', async () => {
    const el = document.createElement('div')
    Object.defineProperty(el, 'scrollHeight', { value: 900, configurable: true })
    el.scrollTop = 0

    const container = ref<HTMLElement | null>(el)
    const sessionId = ref('sess-stream')
    const messages = ref<ScrollableMessage[]>([{ content: 'hello' }])

    useChatAutoScroll(container, sessionId, messages)
    await nextTick()
    expect(el.scrollTop).toBe(900)

    Object.defineProperty(el, 'scrollHeight', { value: 1500, configurable: true })
    messages.value[0].content = 'hello world streaming...'
    await nextTick()
    expect(el.scrollTop).toBe(1500)
  })
})
