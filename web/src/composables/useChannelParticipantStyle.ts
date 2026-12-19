export interface ParticipantStyleChannelLike {
  created_by?: string | null
  participants?: string[]
}

export interface ParticipantStyleMessageLike {
  sender_slug?: string | null
}

export interface ParticipantColorToken {
  key: string
  bubbleClass: string
  accentLeftClass: string
  accentRightClass: string
  nameClass: string
  dotClass: string
  chipClass: string
  badgeClass: string
}

// Explicit static class strings so Tailwind JIT keeps every slot in production builds.
export const PARTICIPANT_PALETTE: readonly ParticipantColorToken[] = [
  {
    key: 'sky',
    bubbleClass: 'bg-sky-950/45 border-sky-500/35',
    accentLeftClass: 'border-l-2 border-l-sky-400',
    accentRightClass: 'border-r-2 border-r-sky-400',
    nameClass: 'text-sky-300',
    dotClass: 'bg-sky-400',
    chipClass: 'bg-sky-950/45 border-sky-500/35 text-sky-200',
    badgeClass: 'bg-sky-500/15 text-sky-200 border-sky-400/30'
  },
  {
    key: 'violet',
    bubbleClass: 'bg-violet-950/45 border-violet-500/35',
    accentLeftClass: 'border-l-2 border-l-violet-400',
    accentRightClass: 'border-r-2 border-r-violet-400',
    nameClass: 'text-violet-300',
    dotClass: 'bg-violet-400',
    chipClass: 'bg-violet-950/45 border-violet-500/35 text-violet-200',
    badgeClass: 'bg-violet-500/15 text-violet-200 border-violet-400/30'
  },
  {
    key: 'emerald',
    bubbleClass: 'bg-emerald-950/45 border-emerald-500/35',
    accentLeftClass: 'border-l-2 border-l-emerald-400',
    accentRightClass: 'border-r-2 border-r-emerald-400',
    nameClass: 'text-emerald-300',
    dotClass: 'bg-emerald-400',
    chipClass: 'bg-emerald-950/45 border-emerald-500/35 text-emerald-200',
    badgeClass: 'bg-emerald-500/15 text-emerald-200 border-emerald-400/30'
  },
  {
    key: 'amber',
    bubbleClass: 'bg-amber-950/45 border-amber-500/35',
    accentLeftClass: 'border-l-2 border-l-amber-400',
    accentRightClass: 'border-r-2 border-r-amber-400',
    nameClass: 'text-amber-300',
    dotClass: 'bg-amber-400',
    chipClass: 'bg-amber-950/45 border-amber-500/35 text-amber-200',
    badgeClass: 'bg-amber-500/15 text-amber-200 border-amber-400/30'
  },
  {
    key: 'rose',
    bubbleClass: 'bg-rose-950/45 border-rose-500/35',
    accentLeftClass: 'border-l-2 border-l-rose-400',
    accentRightClass: 'border-r-2 border-r-rose-400',
    nameClass: 'text-rose-300',
    dotClass: 'bg-rose-400',
    chipClass: 'bg-rose-950/45 border-rose-500/35 text-rose-200',
    badgeClass: 'bg-rose-500/15 text-rose-200 border-rose-400/30'
  },
  {
    key: 'cyan',
    bubbleClass: 'bg-cyan-950/45 border-cyan-500/35',
    accentLeftClass: 'border-l-2 border-l-cyan-400',
    accentRightClass: 'border-r-2 border-r-cyan-400',
    nameClass: 'text-cyan-300',
    dotClass: 'bg-cyan-400',
    chipClass: 'bg-cyan-950/45 border-cyan-500/35 text-cyan-200',
    badgeClass: 'bg-cyan-500/15 text-cyan-200 border-cyan-400/30'
  },
  {
    key: 'fuchsia',
    bubbleClass: 'bg-fuchsia-950/45 border-fuchsia-500/35',
    accentLeftClass: 'border-l-2 border-l-fuchsia-400',
    accentRightClass: 'border-r-2 border-r-fuchsia-400',
    nameClass: 'text-fuchsia-300',
    dotClass: 'bg-fuchsia-400',
    chipClass: 'bg-fuchsia-950/45 border-fuchsia-500/35 text-fuchsia-200',
    badgeClass: 'bg-fuchsia-500/15 text-fuchsia-200 border-fuchsia-400/30'
  },
  {
    key: 'teal',
    bubbleClass: 'bg-teal-950/45 border-teal-500/35',
    accentLeftClass: 'border-l-2 border-l-teal-400',
    accentRightClass: 'border-r-2 border-r-teal-400',
    nameClass: 'text-teal-300',
    dotClass: 'bg-teal-400',
    chipClass: 'bg-teal-950/45 border-teal-500/35 text-teal-200',
    badgeClass: 'bg-teal-500/15 text-teal-200 border-teal-400/30'
  }
] as const

const ORCHESTRATOR_SLUGS = ['orchestrator', 'coordinator', 'lead', 'host'] as const

export function normalizeParticipantSlug(raw: string | null | undefined): string {
  const trimmed = (raw ?? '').trim().toLowerCase()
  if (!trimmed) return ''
  const atIdx = trimmed.indexOf('@')
  return atIdx > 0 ? trimmed.slice(0, atIdx) : trimmed
}

function fnv1a(input: string): number {
  let hash = 0x811c9dc5
  for (let i = 0; i < input.length; i += 1) {
    hash ^= input.charCodeAt(i)
    hash = Math.imul(hash, 0x01000193)
  }
  return hash >>> 0
}

export function resolveAnchorSlug(
  channel: ParticipantStyleChannelLike | null | undefined,
  messages: readonly ParticipantStyleMessageLike[] = []
): string | null {
  const participants = (channel?.participants ?? []).map(normalizeParticipantSlug).filter(Boolean)
  const senders = messages.map((m) => normalizeParticipantSlug(m.sender_slug)).filter(Boolean)
  const known = new Set<string>([...participants, ...senders])

  // 1. Channel creator (strip @host suffix, lowercase).
  const creator = normalizeParticipantSlug(channel?.created_by)
  if (creator && (known.size === 0 || known.has(creator))) {
    return creator
  }

  // 2. Explicit orchestrator slug present in participants or messages.
  for (const candidate of ORCHESTRATOR_SLUGS) {
    if (known.has(candidate)) {
      return candidate
    }
  }

  // 3. Fallback to first message sender, then first participant.
  return senders[0] ?? participants[0] ?? null
}

export function getMessageAlignment(
  senderSlug: string | null | undefined,
  anchorSlug: string | null | undefined
): 'left' | 'right' {
  const normSender = normalizeParticipantSlug(senderSlug)
  const normAnchor = normalizeParticipantSlug(anchorSlug)
  if (!normAnchor) return 'left'
  return normSender === normAnchor ? 'left' : 'right'
}

export function getParticipantStyle(
  senderSlug: string | null | undefined,
  orderedParticipants: readonly string[],
  anchorSlug: string | null | undefined
): ParticipantColorToken {
  const normSender = normalizeParticipantSlug(senderSlug)
  const normAnchor = normalizeParticipantSlug(anchorSlug)

  if (normAnchor && normSender === normAnchor) {
    return PARTICIPANT_PALETTE[0]
  }

  const nonAnchorParticipants: string[] = []
  const seen = new Set<string>()
  for (const p of orderedParticipants) {
    const norm = normalizeParticipantSlug(p)
    if (!norm || norm === normAnchor || seen.has(norm)) continue
    seen.add(norm)
    nonAnchorParticipants.push(norm)
  }

  const nonAnchorSlots = PARTICIPANT_PALETTE.length - 1
  const idx = nonAnchorParticipants.indexOf(normSender)
  if (idx >= 0) {
    return PARTICIPANT_PALETTE[(idx % nonAnchorSlots) + 1]
  }

  const fallbackIdx = fnv1a(normSender || 'unknown') % nonAnchorSlots
  return PARTICIPANT_PALETTE[fallbackIdx + 1]
}
