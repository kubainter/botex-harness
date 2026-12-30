// @vitest-environment jsdom
// NOTE: jsdom, not happy-dom — happy-dom 21.x fails to strip form/object/embed
// with any DOMPurify version and mis-sanitizes scripts with DOMPurify >= 3.4.
// This payload matrix must reflect real-browser sanitizer behavior.
import { describe, it, expect } from 'vitest'
import { marked } from 'marked'
import { sanitizeMarkdownHtml } from '../utils/sanitizeMarkdownHtml'

describe('sanitizeMarkdownHtml', () => {
  it('strips script tags', () => {
    const out = sanitizeMarkdownHtml('<p>hi</p><script>alert(1)</script>')
    expect(out).not.toMatch(/<script\b/i)
    expect(out).not.toContain('alert(1)')
    expect(out).toContain('hi')
  })

  it('strips event-handler attributes from images', () => {
    const out = sanitizeMarkdownHtml('<img src="https://example.com/x.png" onerror="alert(1)">')
    expect(out).not.toContain('onerror')
    expect(out).not.toContain('alert(1)')
    expect(out).toContain('<img')
  })

  it('strips svg and mathml active-content paths', () => {
    const svg = sanitizeMarkdownHtml('<svg onload=alert(1)><circle r="10"/></svg>')
    expect(svg).not.toMatch(/<svg\b/i)
    expect(svg).not.toContain('onload')
    const math = sanitizeMarkdownHtml('<math><mtext><script>alert(1)</script></mtext></math>')
    expect(math).not.toMatch(/<math\b/i)
    expect(math).not.toMatch(/<script\b/i)
  })

  it('neutralizes javascript: hrefs', () => {
    const out = sanitizeMarkdownHtml('<a href="javascript:alert(1)">x</a>')
    expect(out).not.toContain('javascript:')
    expect(out).toContain('x')
  })

  it('does not emit a javascript URL through the marked pipeline', () => {
    const parsed = marked.parse('[x](javascript:alert(1))') as string
    const out = sanitizeMarkdownHtml(parsed)
    expect(out).not.toContain('javascript:')
  })

  it('strips frames, forms, objects and embeds', () => {
    const out = sanitizeMarkdownHtml(
      '<iframe srcdoc="<script>alert(1)</script>"></iframe>' +
        '<form action="https://evil.example"><input type="text"></form>' +
        '<object data="x"></object><embed src="x">'
    )
    expect(out).not.toMatch(/<iframe\b/i)
    expect(out).not.toMatch(/<form\b/i)
    expect(out).not.toMatch(/<object\b/i)
    expect(out).not.toMatch(/<embed\b/i)
    expect(out).not.toContain('srcdoc')
  })

  it('strips inline style attributes', () => {
    const out = sanitizeMarkdownHtml('<p style="position:fixed;inset:0">hi</p>')
    expect(out).not.toContain('style=')
    expect(out).toContain('hi')
  })

  it('preserves benign markdown output', () => {
    const parsed = marked.parse(
      '# Title\n\n- one\n- two\n\n| A | B |\n|---|---|\n| 1 | 2 |\n\n```ts\nconst x = 1\n```\n\n[docs](https://example.com/d)\n\n![alt](https://example.com/i.png)'
    ) as string
    const out = sanitizeMarkdownHtml(parsed)
    expect(out).toMatch(/<h1[ >]/)
    expect(out).toContain('<ul>')
    expect(out).toContain('<table>')
    expect(out).toMatch(/<pre><code/)
    expect(out).toContain('href="https://example.com/d"')
    expect(out).toContain('src="https://example.com/i.png"')
  })

  it('preserves disabled GFM task-list checkboxes', () => {
    const parsed = marked.parse('- [ ] todo\n- [x] done') as string
    const out = sanitizeMarkdownHtml(parsed)
    expect(out).toMatch(/<input[^>]*type="checkbox"/)
    expect(out).toMatch(/<input[^>]*disabled/)
  })

  it('removes enabled or non-checkbox inputs', () => {
    const enabled = sanitizeMarkdownHtml('<input type="checkbox">')
    expect(enabled).not.toMatch(/<input\b/i)
    const text = sanitizeMarkdownHtml('<input type="text" value="x">')
    expect(text).not.toMatch(/<input\b/i)
    const hidden = sanitizeMarkdownHtml('<input type="hidden" value="x">')
    expect(hidden).not.toMatch(/<input\b/i)
  })

  it('strips markdown-supplied buttons in the base pass', () => {
    const out = sanitizeMarkdownHtml('<p>a</p><button type="button" data-wikilink="x">click</button>')
    expect(out).not.toMatch(/<button\b/i)
    expect(out).not.toContain('data-wikilink')
  })

  it('preserves trusted controls in trusted-control mode', () => {
    const html =
      '<button type="button" data-wikilink="mem_1" class="x">[[target]]</button>' +
      '<button type="button" data-copy-code="true">copy</button>'
    const out = sanitizeMarkdownHtml(html, { allowTrustedControls: true })
    expect(out).toContain('data-wikilink="mem_1"')
    expect(out).toContain('data-copy-code="true"')
  })

  it('still strips event handlers from trusted controls', () => {
    const out = sanitizeMarkdownHtml('<button type="button" onclick="alert(1)">x</button>', {
      allowTrustedControls: true
    })
    expect(out).not.toContain('onclick')
    expect(out).not.toContain('alert(1)')
  })

  it('forces rel noopener on target blank links', () => {
    const out = sanitizeMarkdownHtml('<a href="https://example.com" target="_blank">x</a>')
    expect(out).toContain('rel="noopener noreferrer"')
  })
})
