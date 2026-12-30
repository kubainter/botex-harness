import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { pl } from '../locales/pl'
import { en } from '../locales/en'

const chatWindowSource = readFileSync(resolve(__dirname, '../components/chat/ChatWindow.vue'), 'utf-8')
const composableSource = readFileSync(resolve(__dirname, '../composables/useChatAutoScroll.ts'), 'utf-8')
const channelComposableSource = readFileSync(resolve(__dirname, '../composables/useChannelAutoScroll.ts'), 'utf-8')

describe('chat pin-aware scroll wiring (plan 171)', () => {
  it('binds @scroll to onScroll on the message log', () => {
    expect(chatWindowSource).toContain('@scroll="onScroll"')
  })

  it('keeps the scrollable log as role="log"', () => {
    expect(chatWindowSource).toContain('role="log"')
  })

  it('renders the jump control wired to jumpToLatest', () => {
    expect(chatWindowSource).toContain('jumpToLatest()')
    expect(chatWindowSource).toContain("t('chat.scroll.jumpToLatest')")
    expect(chatWindowSource).toContain("t('chat.scroll.newMessages')")
  })

  it('shows the control only while unpinned or with unseen messages', () => {
    expect(chatWindowSource).toContain('!isPinnedToBottom || unseenCount > 0')
  })

  it('pins on send intent before awaiting the streaming promise', () => {
    const handleSend = chatWindowSource.slice(
      chatWindowSource.indexOf('async function handleSend'),
      chatWindowSource.indexOf('async function handleAbort')
    )
    expect(handleSend).toContain('jumpToLatest()')
    expect(handleSend.indexOf('jumpToLatest()')).toBeLessThan(handleSend.indexOf('await chatStore.sendMessage'))
  })

  it('defines chat scroll keys in both locales', () => {
    for (const key of ['chat.scroll.jumpToLatest', 'chat.scroll.newMessages'] as const) {
      expect(pl[key], `pl missing ${key}`).toBeTruthy()
      expect(en[key], `en missing ${key}`).toBeTruthy()
    }
  })

  it('exposes the pin-aware state machine from the composable', () => {
    for (const symbol of ['isPinnedToBottom', 'unseenCount', 'onScroll', 'jumpToLatest', 'scrollToBottom']) {
      expect(composableSource).toContain(symbol)
    }
  })

  it('does not use a broad deep watcher on the messages array', () => {
    expect(composableSource).not.toContain('deep: true')
  })

  it('keeps the channel composable free of unconditional streaming snaps', () => {
    expect(channelComposableSource).not.toContain('deep: true')
  })
})
