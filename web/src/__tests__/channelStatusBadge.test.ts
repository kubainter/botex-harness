import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { pl } from '../locales/pl'
import { en } from '../locales/en'

describe('channel status vs ACL badges (plan 030)', () => {
  const requiredKeys = [
    'channels.status.open',
    'channels.status.closed',
    'channels.acl.open',
    'channels.acl.participants',
    'channels.form.aclOpen'
  ] as const

  it('defines status and ACL keys in both pl and en locales', () => {
    for (const key of requiredKeys) {
      expect(pl[key], `pl missing ${key}`).toBeTruthy()
      expect(en[key], `en missing ${key}`).toBeTruthy()
    }
  })

  it('keeps ACL open label distinct from lifecycle status wording', () => {
    expect(pl['channels.acl.open']).not.toBe(pl['channels.status.open'])
    expect(pl['channels.acl.open']).not.toBe('otwarty')
    expect(en['channels.acl.open']).not.toBe(en['channels.status.open'])
    expect(en['channels.acl.open']).not.toBe('open')
  })

  it('distinguishes closed status from open acl_mode in ChannelsView.vue', () => {
    const viewPath = resolve(__dirname, '../views/ChannelsView.vue')
    const source = readFileSync(viewPath, 'utf-8')

    expect(source).toContain('function isClosed(')
    expect(source).toContain("ch.status === 'closed'")
    expect(source).toContain("v-if=\"isClosed(ch)\"")
    expect(source).toContain("v-if=\"isClosed(swarm.selectedChannel)\"")
    expect(source).toContain("t('channels.status.closed')")
    // Both list card and detail header mute ACL badge when closed instead of showing green 'success'.
    expect(source).toContain("isClosed(ch) ? 'default' : (ch.acl_mode === 'open' ? 'success' : 'info')")
    expect(source).toContain(
      "isClosed(swarm.selectedChannel) ? 'default' : (swarm.selectedChannel.acl_mode === 'open' ? 'success' : 'info')"
    )
  })
})
