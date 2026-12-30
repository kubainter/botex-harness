// @vitest-environment jsdom
// See sanitizeMarkdownHtml.test.ts for why jsdom is required for sanitizer behavior.
import { describe, it, expect, beforeEach, afterEach } from 'vitest'
import { createApp, defineComponent, nextTick } from 'vue'
import MarkdownViewer from '../components/common/MarkdownViewer.vue'
import { setUiLang } from '../i18n'

const cleanups: Array<() => void> = []

function mountViewer(content: string): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp(
    defineComponent({
      components: { MarkdownViewer },
      setup() {
        return { content }
      },
      template: '<MarkdownViewer :content="content" />'
    })
  )
  app.mount(host)
  cleanups.push(() => {
    app.unmount()
    host.remove()
  })
  return host
}

beforeEach(() => {
  setUiLang('en')
})

afterEach(() => {
  while (cleanups.length) cleanups.pop()?.()
  document.body.innerHTML = ''
})

describe('MarkdownViewer sanitization', () => {
  it('strips scripts and event handlers embedded in markdown', async () => {
    const host = mountViewer('hello\n\n<script>alert(1)</script>\n\n<img src=x onerror=alert(1)>')
    await nextTick()
    const html = host.innerHTML
    expect(html).not.toMatch(/<script\b/i)
    expect(html).not.toContain('onerror')
    expect(html).toContain('hello')
  })

  it('does not emit javascript URLs from markdown links', async () => {
    const host = mountViewer('[click](javascript:alert(1))')
    await nextTick()
    expect(host.innerHTML).not.toContain('javascript:')
    expect(host.innerHTML).toContain('click')
  })

  it('strips markdown-supplied button controls', async () => {
    const host = mountViewer('<button type="button" data-wikilink="fake">click me</button>')
    await nextTick()
    expect(host.querySelector('button[data-wikilink]')).toBeNull()
  })

  it('keeps generated copy-code chrome and wikilink buttons', async () => {
    const host = mountViewer('```ts\nconst x = 1\n```\n\nSee [[mem_abc]]')
    await nextTick()
    expect(host.querySelector('button[data-copy-code]')).not.toBeNull()
    const wikilink = host.querySelector('button[data-wikilink]')
    expect(wikilink).not.toBeNull()
    expect(wikilink?.getAttribute('data-wikilink')).toBe('mem_abc')
  })

  it('escapes wikilink targets and labels so they cannot break out of attributes or elements', async () => {
    const host = mountViewer('[[" onmouseover="alert(1)|<img src=x onerror=alert(1)>]]')
    await nextTick()
    const html = host.innerHTML
    // The payload may survive as inert entity-encoded text, but never as a raw
    // attribute or element: no unescaped quote+handler sequence, no img node.
    expect(html).not.toContain('" onmouseover=')
    expect(html).not.toMatch(/<img\b/i)
    const wikilink = host.querySelector('button[data-wikilink]')
    if (wikilink) {
      expect(wikilink.hasAttribute('onmouseover')).toBe(false)
      expect(wikilink.querySelector('img')).toBeNull()
    }
  })

  it('keeps GFM task list checkboxes disabled', async () => {
    const host = mountViewer('- [ ] todo\n- [x] done')
    await nextTick()
    const boxes = host.querySelectorAll('input[type="checkbox"]')
    expect(boxes.length).toBeGreaterThan(0)
    boxes.forEach((box) => {
      expect(box.hasAttribute('disabled')).toBe(true)
    })
  })

  it('preserves tables and safe links', async () => {
    const host = mountViewer('| A | B |\n|---|---|\n| 1 | 2 |\n\n[docs](https://example.com/d)')
    await nextTick()
    const html = host.innerHTML
    expect(html).toContain('<table>')
    expect(html).toContain('href="https://example.com/d"')
  })
})
