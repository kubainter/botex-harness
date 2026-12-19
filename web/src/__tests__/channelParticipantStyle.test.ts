import { describe, it, expect } from 'vitest'
import {
  getMessageAlignment,
  getParticipantStyle,
  normalizeParticipantSlug,
  PARTICIPANT_PALETTE,
  resolveAnchorSlug
} from '../composables/useChannelParticipantStyle'

describe('useChannelParticipantStyle', () => {
  it('resolves anchor from created_by with @host suffix stripped', () => {
    const anchor = resolveAnchorSlug(
      { created_by: 'Devin@workstation-1', participants: ['devin', 'claude', 'gemini'] },
      [{ sender_slug: 'claude' }, { sender_slug: 'devin' }]
    )
    expect(anchor).toBe('devin')
  })

  it('resolves anchor from explicit orchestrator slug when created_by is absent or not in channel', () => {
    const anchor = resolveAnchorSlug(
      { created_by: 'unknown-service@cloud', participants: ['claude', 'coordinator', 'gemini'] },
      [{ sender_slug: 'claude' }, { sender_slug: 'coordinator' }]
    )
    expect(anchor).toBe('coordinator')
  })

  it('falls back to first message sender, then first participant', () => {
    expect(
      resolveAnchorSlug(
        { created_by: '', participants: ['alpha', 'beta'] },
        [{ sender_slug: 'beta' }, { sender_slug: 'alpha' }]
      )
    ).toBe('beta')
    expect(resolveAnchorSlug({ created_by: '', participants: ['alpha', 'beta'] }, [])).toBe('alpha')
    expect(resolveAnchorSlug(null, [])).toBeNull()
  })

  it('aligns only the anchor left and all responders right across 5 participants', () => {
    const participants = ['devin', 'claude', 'gemini', 'llama', 'operator']
    const anchor = resolveAnchorSlug({ created_by: 'devin@edge', participants }, [])
    expect(anchor).toBe('devin')

    expect(getMessageAlignment('devin', anchor)).toBe('left')
    for (const responder of ['claude', 'gemini', 'llama', 'operator']) {
      expect(getMessageAlignment(responder, anchor)).toBe('right')
    }
  })

  it('assigns zero colliding colors across 5+ ordered participants and pins anchor to slot 0', () => {
    const participants = ['orchestrator', 'devin', 'claude', 'gemini', 'llama', 'operator']
    const anchor = 'orchestrator'
    const assigned = participants.map((p) => getParticipantStyle(p, participants, anchor))

    expect(assigned[0].key).toBe(PARTICIPANT_PALETTE[0].key)
    const uniqueKeys = new Set(assigned.map((t) => t.key))
    expect(uniqueKeys.size).toBe(participants.length)

    // Out-of-list sender still gets deterministic non-anchor palette token.
    const extraA = getParticipantStyle('guest-bot', participants, anchor)
    const extraB = getParticipantStyle('guest-bot', participants, anchor)
    expect(extraA.key).toBe(extraB.key)
    expect(extraA.key).not.toBe(PARTICIPANT_PALETTE[0].key)
  })

  it('normalizes slugs consistently', () => {
    expect(normalizeParticipantSlug('  Devin@Host-A ')).toBe('devin')
    expect(normalizeParticipantSlug('')).toBe('')
    expect(normalizeParticipantSlug(null)).toBe('')
  })
})
