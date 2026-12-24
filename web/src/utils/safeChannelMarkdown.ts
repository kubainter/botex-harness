import { Marked, Renderer, type Tokens } from 'marked'

const UNTRUSTED_WRAPPER_RE = /^\s*<untrusted_channel_message\b[^>]*>([\s\S]*?)<\/untrusted_channel_message>\s*$/

const HTML_ESCAPE_MAP: Record<string, string> = {
  '&': '&amp;',
  '<': '&lt;',
  '>': '&gt;',
  '"': '&quot;',
  "'": '&#39;'
}

export function stripUntrustedWrapper(raw: string): string {
  const m = raw.match(UNTRUSTED_WRAPPER_RE)
  return m ? m[1].replace(/^\r?\n/, '').replace(/\r?\n$/, '') : raw
}

export function escapeHtml(raw: string): string {
  return raw.replace(/[&<>"']/g, (ch) => HTML_ESCAPE_MAP[ch] ?? ch)
}

export function sanitizeHref(href: string | null | undefined): string | null {
  if (!href) return null
  const trimmed = href.trim()
  if (!trimmed) return null
  try {
    const parsed = new URL(trimmed)
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
      return parsed.href
    }
    return null
  } catch {
    return null
  }
}

function createSafeChannelRenderer(): Partial<Renderer> {
  return {
    html({ text }: Tokens.HTML | Tokens.Tag): string {
      return escapeHtml(text)
    },
    link(this: Renderer, { href, title, tokens }: Tokens.Link): string {
      const label = this.parser.parseInline(tokens)
      const safe = sanitizeHref(href)
      if (!safe) return label
      const titleAttr = title ? ` title="${escapeHtml(title)}"` : ''
      return `<a href="${escapeHtml(safe)}" target="_blank" rel="noopener noreferrer"${titleAttr}>${label}</a>`
    },
    image({ href, text }: Tokens.Image): string {
      const alt = escapeHtml(text || 'image')
      const safe = sanitizeHref(href)
      if (!safe) return escapeHtml(text || '')
      return `<a href="${escapeHtml(safe)}" target="_blank" rel="noopener noreferrer">[${alt}]</a>`
    },
    table(this: Renderer, token: Tokens.Table): string {
      const rendered = Renderer.prototype.table.call(this, token)
      return `<div class="channel-md-table-wrap">${rendered}</div>`
    }
  }
}

// Isolated instance so global Marked options used by other views are never mutated.
const channelMarked = new Marked({ gfm: true, breaks: true })
channelMarked.use({ renderer: createSafeChannelRenderer() })

export function renderSafeChannelMarkdown(raw: string): string {
  const clean = stripUntrustedWrapper(raw)
  try {
    const parsed = channelMarked.parse(clean, { async: false })
    return typeof parsed === 'string' ? parsed : `<p>${escapeHtml(clean)}</p>`
  } catch {
    return `<p>${escapeHtml(clean)}</p>`
  }
}
