// @vitest-environment happy-dom
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { ref, nextTick } from 'vue'
import { useChatAutoScroll, type ScrollableMessage } from '../composables/useChatAutoScroll'

function makeScrollEl(scrollHeight: number, clientHeight = 600) {
  const el = document.createElement('div')
  Object.defineProperty(el, 'scrollHeight', { value: scrollHeight, configurable: true, writable: true })
  Object.defineProperty(el, 'clientHeight', { value: clientHeight, configurable: true, writable: true })
  el.scrollTop = 0
  return el
}

describe('useChatAutoScroll', () => {
  beforeEach(() => {
    vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => {
      cb(0)
      return 1
    })
  })

  it('snaps to bottom on initial hydration and when switching to a session with equal message count', async () => {
    const el = makeScrollEl(1200)
    const container = ref<HTMLElement | null>(el)
    const sessionId = ref('sess-a')
    const messages = ref<ScrollableMessage[]>([
      { id: 'm1', content: 'first' },
      { id: 'm2', content: 'second' },
    ])

    useChatAutoScroll(container, sessionId, messages)
    await nextTick()
    expect(el.scrollTop).toBe(1200)

    el.scrollTop = 0
    sessionId.value = 'sess-b'
    messages.value = [
      { id: 'x1', content: 'other first' },
      { id: 'x2', content: 'other second' },
    ]
    await nextTick()
    expect(el.scrollTop).toBe(1200)
  })

  it('snaps to bottom when the last message streams new content while pinned', async () => {
    const el = makeScrollEl(900)
    const container = ref<HTMLElement | null>(el)
    const sessionId = ref('sess-stream')
    const messages = ref<ScrollableMessage[]>([{ id: 'm1', content: 'hello' }])

    useChatAutoScroll(container, sessionId, messages)
    await nextTick()
    expect(el.scrollTop).toBe(900)

    Object.defineProperty(el, 'scrollHeight', { value: 1500, configurable: true })
    messages.value[0].content = 'hello world streaming...'
    await nextTick()
    expect(el.scrollTop).toBe(1500)
  })

  it('does not reset scrollTop for streaming growth when the user has scrolled up', async () => {
    const el = makeScrollEl(1200)
    const container = ref<HTMLElement | null>(el)
    const sessionId = ref('sess-read')
    const messages = ref<ScrollableMessage[]>([{ id: 'm1', content: 'hello' }])

    const { onScroll, isPinnedToBottom } = useChatAutoScroll(container, sessionId, messages)
    await nextTick()
    expect(el.scrollTop).toBe(1200)

    // User scrolls up to read history
    el.scrollTop = 100
    onScroll()
    expect(isPinnedToBottom.value).toBe(false)

    messages.value[0].content = 'hello world streaming more tokens...'
    await nextTick()
    expect(el.scrollTop).toBe(100)
  })

  it('increments unseenCount once per newly appended message while unpinned', async () => {
    const el = makeScrollEl(1200)
    const container = ref<HTMLElement | null>(el)
    const sessionId = ref('sess-unseen')
    const messages = ref<ScrollableMessage[]>([{ id: 'm1', content: 'hello' }])

    const { onScroll, unseenCount } = useChatAutoScroll(container, sessionId, messages)
    await nextTick()

    el.scrollTop = 50
    onScroll()

    messages.value.push({ id: 'm2', content: 'tool result arrived' })
    await nextTick()
    expect(unseenCount.value).toBe(1)

    messages.value.push({ id: 'm3', content: 'assistant reply' })
    await nextTick()
    expect(unseenCount.value).toBe(2)
    expect(el.scrollTop).toBe(50)
  })

  it('does not increment unseenCount for repeated token growth of the same streaming message', async () => {
    const el = makeScrollEl(1200)
    const container = ref<HTMLElement | null>(el)
    const sessionId = ref('sess-tokens')
    const messages = ref<ScrollableMessage[]>([{ id: 'm1', content: 'hello' }])

    const { onScroll, unseenCount } = useChatAutoScroll(container, sessionId, messages)
    await nextTick()

    el.scrollTop = 50
    onScroll()

    // New assistant message appears (counts once) ...
    messages.value.push({ id: 'm2', content: 'partial' })
    await nextTick()
    expect(unseenCount.value).toBe(1)

    // ... then streams many token chunks — none of these may re-count.
    for (const chunk of ['partial reply', 'partial reply growing', 'partial reply growing more']) {
      messages.value[messages.value.length - 1].content = chunk
      await nextTick()
    }
    expect(unseenCount.value).toBe(1)
  })

  it('scrolling back into the bottom threshold clears unseenCount and restores pinned snapping', async () => {
    const el = makeScrollEl(1200)
    const container = ref<HTMLElement | null>(el)
    const sessionId = ref('sess-repin')
    const messages = ref<ScrollableMessage[]>([{ id: 'm1', content: 'hello' }])

    const { onScroll, unseenCount, isPinnedToBottom } = useChatAutoScroll(container, sessionId, messages)
    await nextTick()

    el.scrollTop = 50
    onScroll()
    messages.value.push({ id: 'm2', content: 'new' })
    await nextTick()
    expect(unseenCount.value).toBe(1)
    expect(isPinnedToBottom.value).toBe(false)

    // User scrolls back into the 80px bottom threshold (1200 - 600 - 80 = 520)
    el.scrollTop = 560
    onScroll()
    expect(isPinnedToBottom.value).toBe(true)
    expect(unseenCount.value).toBe(0)

    Object.defineProperty(el, 'scrollHeight', { value: 1800, configurable: true })
    messages.value[messages.value.length - 1].content = 'new streaming growth'
    await nextTick()
    expect(el.scrollTop).toBe(1800)
  })

  it('jumpToLatest scrolls to bottom, clears the count, and re-pins streaming', async () => {
    const el = makeScrollEl(1200)
    const container = ref<HTMLElement | null>(el)
    const sessionId = ref('sess-jump')
    const messages = ref<ScrollableMessage[]>([{ id: 'm1', content: 'hello' }])

    const { onScroll, unseenCount, jumpToLatest, isPinnedToBottom } = useChatAutoScroll(container, sessionId, messages)
    await nextTick()

    el.scrollTop = 0
    onScroll()
    messages.value.push({ id: 'm2', content: 'unseen one' })
    messages.value.push({ id: 'm3', content: 'unseen two' })
    await nextTick()
    expect(unseenCount.value).toBe(2)

    jumpToLatest()
    await nextTick()
    expect(el.scrollTop).toBe(1200)
    expect(unseenCount.value).toBe(0)
    expect(isPinnedToBottom.value).toBe(true)

    Object.defineProperty(el, 'scrollHeight', { value: 2000, configurable: true })
    messages.value[messages.value.length - 1].content = 'streaming after jump'
    await nextTick()
    expect(el.scrollTop).toBe(2000)
  })

  it('initial hydration is not counted as unseen', async () => {
    const el = makeScrollEl(1200)
    const container = ref<HTMLElement | null>(el)
    const sessionId = ref('sess-hydrate')
    const messages = ref<ScrollableMessage[]>([])

    const { unseenCount, isPinnedToBottom } = useChatAutoScroll(container, sessionId, messages)
    await nextTick()

    messages.value = [
      { id: 'h1', content: 'history one' },
      { id: 'h2', content: 'history two' },
    ]
    await nextTick()
    expect(el.scrollTop).toBe(1200)
    expect(unseenCount.value).toBe(0)
    expect(isPinnedToBottom.value).toBe(true)
  })
})
