// @vitest-environment happy-dom
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { ref, nextTick } from 'vue'
import {
  useChannelAutoScroll,
  type ChannelScrollableMessage
} from '../composables/useChannelAutoScroll'

function makeScrollElement(scrollHeight: number, clientHeight = 400, scrollTop = 0): HTMLElement {
  const el = document.createElement('div')
  Object.defineProperty(el, 'scrollHeight', { value: scrollHeight, configurable: true, writable: true })
  Object.defineProperty(el, 'clientHeight', { value: clientHeight, configurable: true, writable: true })
  el.scrollTop = scrollTop
  return el
}

describe('useChannelAutoScroll', () => {
  beforeEach(() => {
    vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => {
      cb(0)
      return 1
    })
  })

  it('snaps to bottom when async messages arrive after channel open', async () => {
    const el = makeScrollElement(400, 400, 0)
    const container = ref<HTMLElement | null>(el)
    const channelId = ref<string | null>('arena-1')
    const messages = ref<ChannelScrollableMessage[]>([])

    const { isPinnedToBottom, unseenCount } = useChannelAutoScroll({
      scrollContainer: container,
      channelId,
      messages
    })
    await nextTick()
    expect(isPinnedToBottom.value).toBe(true)
    expect(unseenCount.value).toBe(0)

    // Async fetch resolves with tall history while scrollTop is still 0.
    Object.defineProperty(el, 'scrollHeight', { value: 2400, configurable: true })
    messages.value = [{ message_id: 'm1' }, { message_id: 'm2' }]
    await nextTick()
    expect(el.scrollTop).toBe(2400)
    expect(isPinnedToBottom.value).toBe(true)
    expect(unseenCount.value).toBe(0)
  })

  it('stays pinned to bottom when a tall live message (1200px) arrives', async () => {
    const el = makeScrollElement(1000, 400, 600)
    const container = ref<HTMLElement | null>(el)
    const channelId = ref<string | null>('arena-tall')
    const messages = ref<ChannelScrollableMessage[]>([{ message_id: 'm1' }])

    const { isPinnedToBottom, unseenCount } = useChannelAutoScroll({
      scrollContainer: container,
      channelId,
      messages
    })
    await nextTick()
    expect(el.scrollTop).toBe(1000)
    expect(isPinnedToBottom.value).toBe(true)

    // Simulate a 1200px message mounted before the post-flush watcher runs.
    Object.defineProperty(el, 'scrollHeight', { value: 2200, configurable: true })
    messages.value = [{ message_id: 'm1' }, { message_id: 'm2' }]
    await nextTick()
    expect(el.scrollTop).toBe(2200)
    expect(isPinnedToBottom.value).toBe(true)
    expect(unseenCount.value).toBe(0)
  })

  it('tracks unseen count when scrolled up and resets on jumpToLatest', async () => {
    const el = makeScrollElement(2000, 400, 1600)
    const container = ref<HTMLElement | null>(el)
    const channelId = ref<string | null>('arena-scroll')
    const messages = ref<ChannelScrollableMessage[]>([{ message_id: 'm1' }, { message_id: 'm2' }])

    const { isPinnedToBottom, unseenCount, onScroll, jumpToLatest } = useChannelAutoScroll({
      scrollContainer: container,
      channelId,
      messages
    })
    await nextTick()
    expect(el.scrollTop).toBe(2000)

    // User scrolls up to read history.
    el.scrollTop = 500
    onScroll()
    expect(isPinnedToBottom.value).toBe(false)

    // Two new messages arrive at tail.
    Object.defineProperty(el, 'scrollHeight', { value: 2600, configurable: true })
    messages.value = [...messages.value, { message_id: 'm3' }]
    await nextTick()
    expect(el.scrollTop).toBe(500)
    expect(unseenCount.value).toBe(1)

    messages.value = [...messages.value, { message_id: 'm4' }, { message_id: 'm5' }]
    await nextTick()
    expect(el.scrollTop).toBe(500)
    expect(unseenCount.value).toBe(3)

    jumpToLatest()
    expect(el.scrollTop).toBe(2600)
    expect(isPinnedToBottom.value).toBe(true)
    expect(unseenCount.value).toBe(0)
  })

  it('does not snap or increment unseen count when loadOlder prepends history', async () => {
    const el = makeScrollElement(2000, 400, 1600)
    const container = ref<HTMLElement | null>(el)
    const channelId = ref<string | null>('arena-older')
    const messages = ref<ChannelScrollableMessage[]>([{ message_id: 'm3' }, { message_id: 'm4' }])

    const { isPinnedToBottom, unseenCount, onScroll } = useChannelAutoScroll({
      scrollContainer: container,
      channelId,
      messages
    })
    await nextTick()

    // User scrolls to top and loads older messages.
    el.scrollTop = 0
    onScroll()
    expect(isPinnedToBottom.value).toBe(false)

    Object.defineProperty(el, 'scrollHeight', { value: 3000, configurable: true })
    messages.value = [
      { message_id: 'm1' },
      { message_id: 'm2' },
      { message_id: 'm3' },
      { message_id: 'm4' }
    ]
    await nextTick()
    expect(el.scrollTop).toBe(0)
    expect(unseenCount.value).toBe(0)
  })

  it('resets state and snaps immediately when switching to a cached channel', async () => {
    const el = makeScrollElement(1500, 400, 1500)
    const container = ref<HTMLElement | null>(el)
    const channelId = ref<string | null>('chan-a')
    const messages = ref<ChannelScrollableMessage[]>([{ message_id: 'a1' }])

    const { isPinnedToBottom, unseenCount, onScroll } = useChannelAutoScroll({
      scrollContainer: container,
      channelId,
      messages
    })
    await nextTick()

    // Scroll up and accumulate an unseen message on chan-a.
    el.scrollTop = 100
    onScroll()
    messages.value = [{ message_id: 'a1' }, { message_id: 'a2' }]
    await nextTick()
    expect(unseenCount.value).toBe(1)

    // Switch to cached chan-b.
    Object.defineProperty(el, 'scrollHeight', { value: 1800, configurable: true })
    channelId.value = 'chan-b'
    messages.value = [{ message_id: 'b1' }, { message_id: 'b2' }]
    await nextTick()
    expect(el.scrollTop).toBe(1800)
    expect(isPinnedToBottom.value).toBe(true)
    expect(unseenCount.value).toBe(0)
  })
})
