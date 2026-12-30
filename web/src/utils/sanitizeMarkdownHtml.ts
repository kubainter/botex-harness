import DOMPurify from 'dompurify'

const BASE_ALLOWED_TAGS = [
  'a', 'abbr', 'b', 'blockquote', 'br', 'code', 'del', 'details',
  'div', 'em', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'hr', 'i', 'img', 'input',
  'kbd', 'li', 'ol', 'p', 'pre', 's', 'span', 'strong', 'sub', 'summary', 'sup',
  'table', 'tbody', 'td', 'th', 'thead', 'tr', 'ul'
]

const ALLOWED_ATTR = [
  'href', 'title', 'alt', 'src', 'class', 'type', 'checked', 'disabled',
  'colspan', 'rowspan', 'align', 'target', 'rel', 'data-wikilink', 'data-copy-code'
]

interface SanitizeMarkdownHtmlOptions {
  allowTrustedControls?: boolean
}

// Markdown input elements are only meaningful as disabled GFM checkboxes; all
// other inputs are application-like controls and must not survive either pass.
DOMPurify.addHook('uponSanitizeElement', (node) => {
  if ((node as Element).nodeType !== 1) return
  const el = node as Element
  if (el.tagName === 'INPUT') {
    const type = (el.getAttribute('type') || '').toLowerCase()
    if (type !== 'checkbox' || !el.hasAttribute('disabled')) el.remove()
  }
  if (el.tagName === 'A' && (el.getAttribute('target') || '').toLowerCase() === '_blank') {
    el.setAttribute('rel', 'noopener noreferrer')
  }
})

export function sanitizeMarkdownHtml(
  html: string,
  options: SanitizeMarkdownHtmlOptions = {},
): string {
  const allowTrustedControls = options.allowTrustedControls === true
  return DOMPurify.sanitize(html, {
    ALLOWED_TAGS: allowTrustedControls ? [...BASE_ALLOWED_TAGS, 'button'] : BASE_ALLOWED_TAGS,
    ALLOWED_ATTR,
    FORBID_TAGS: ['form', 'iframe', 'object', 'embed', 'meta', 'link', 'base', 'script', 'style', 'svg', 'math'],
    FORBID_ATTR: ['style', 'srcdoc', 'formaction'],
  }) as string
}
