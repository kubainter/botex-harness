// @vitest-environment jsdom
// See sanitizeMarkdownHtml.test.ts for why jsdom is required for sanitizer behavior.
import { describe, it, expect } from 'vitest'
import {
  escapeHtml,
  renderSafeChannelMarkdown,
  sanitizeHref,
  stripUntrustedWrapper
} from '../utils/safeChannelMarkdown'
import { pl } from '../locales/pl'
import { en } from '../locales/en'

describe('safeChannelMarkdown (plan 032)', () => {
  it('strips untrusted channel message wrapper and renders GFM formatting', () => {
    const raw = `<untrusted_channel_message sender="worker-a">
**Status:** OK with \`inline\`

- item one
- item two

\`\`\`ts
const x = 1
\`\`\`

| Col A | Col B |
| --- | --- |
| 1 | 2 |
</untrusted_channel_message>`

    expect(stripUntrustedWrapper(raw)).not.toContain('untrusted_channel_message')
    const html = renderSafeChannelMarkdown(raw)
    expect(html).not.toContain('untrusted_channel_message')
    expect(html).toContain('<strong>Status:</strong>')
    expect(html).toContain('<code>inline</code>')
    expect(html).toContain('<ul>')
    expect(html).toContain('<pre>')
    expect(html).toContain('<div class="channel-md-table-wrap"><table>')
  })

  it('neutralizes raw HTML scripts, img onerror, and svg onload payloads', () => {
    const payload = '<script>alert(1)</script> <img src=x onerror=alert(1)> <svg onload=alert(1)>'
    const html = renderSafeChannelMarkdown(payload)
    expect(html).not.toMatch(/<script\b/i)
    expect(html).not.toMatch(/<img\b/i)
    expect(html).not.toMatch(/<svg\b/i)
    expect(html).toContain('&lt;script&gt;alert(1)&lt;/script&gt;')
    expect(html).toContain('&lt;img src=x onerror=alert(1)&gt;')
    expect(escapeHtml('a & "b" \'c\' <d>')).toBe('a &amp; &quot;b&quot; &#39;c&#39; &lt;d&gt;')
  })

  it('rejects javascript:, data:, vbscript:, and relative hrefs', () => {
    expect(sanitizeHref('javascript:alert(1)')).toBeNull()
    expect(sanitizeHref('data:text/html,<script>alert(1)</script>')).toBeNull()
    expect(sanitizeHref('vbscript:msgbox(1)')).toBeNull()
    expect(sanitizeHref('/relative/path')).toBeNull()

    const jsLink = renderSafeChannelMarkdown('[click](javascript:alert(1))')
    expect(jsLink).not.toContain('href=')
    expect(jsLink).toContain('click')

    const dataLink = renderSafeChannelMarkdown('[click](data:text/html,<script>)')
    expect(dataLink).not.toContain('href=')
    expect(dataLink).not.toMatch(/<script\b/i)
  })

  it('never emits img tags for markdown images and hardens safe https links', () => {
    const beacon = renderSafeChannelMarkdown('![pixel](https://evil.example/track.png)')
    expect(beacon).not.toMatch(/<img\b/i)
    expect(beacon).toContain('[pixel]')
    expect(beacon).toContain('rel="noopener noreferrer"')
    expect(beacon).toContain('target="_blank"')

    const safeLink = renderSafeChannelMarkdown('[docs](https://example.com/docs "Docs")')
    expect(safeLink).toContain('href="https://example.com/docs"')
    expect(safeLink).toContain('target="_blank"')
    expect(safeLink).toContain('rel="noopener noreferrer"')
    expect(safeLink).toContain('title="Docs"')
  })

  it('passes output through the shared DOMPurify boundary as defense in depth', () => {
    // Even if a future renderer change accidentally stops escaping some raw HTML,
    // the shared sanitizer must still strip active content and event attributes.
    const html = renderSafeChannelMarkdown('plain text')
    expect(html).toContain('plain text')
    // The channel table wrapper uses a class attribute, which must survive sanitization.
    const table = renderSafeChannelMarkdown('| A |\n| --- |\n| 1 |')
    expect(table).toContain('<div class="channel-md-table-wrap"><table>')
    expect(table).not.toContain('style=')
  })

  it('defines new mobile channel locale keys in both pl and en', () => {
    expect(pl['channels.details.toggle']).toBeTruthy()
    expect(en['channels.details.toggle']).toBeTruthy()
    expect(pl['channels.compose.placeholder.short']).toBeTruthy()
    expect(en['channels.compose.placeholder.short']).toBeTruthy()
  })
})
