import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

const webRoot = resolve(__dirname, '../..')

describe('PWA fast-follow accessibility and performance guards', () => {
  it('keeps the approval action on the WCAG-conformant emerald ramp', () => {
    const source = readFileSync(resolve(webRoot, 'src/components/approvals/ApprovalCard.vue'), 'utf-8')

    expect(source).toContain('bg-emerald-700 hover:bg-emerald-600')
    expect(source).not.toContain('bg-emerald-600 hover:bg-emerald-500')
  })

  it('disables continuous pulse animation when reduced motion is requested', () => {
    const source = readFileSync(resolve(webRoot, 'src/style.css'), 'utf-8')
    const blockStart = source.indexOf('@media (prefers-reduced-motion: reduce)')
    const blockEnd = source.indexOf('\n}\n\n@keyframes fadeIn', blockStart)
    const block = source.slice(blockStart, blockEnd)

    expect(blockStart).toBeGreaterThanOrEqual(0)
    expect(blockEnd).toBeGreaterThan(blockStart)
    expect(block).toContain('.animate-pulse')
    expect(block).toContain('animation: none')
  })

  it('keeps the heavy Sigma graph payload out of the install precache with runtime caching', () => {
    const source = readFileSync(resolve(webRoot, 'vite.config.ts'), 'utf-8')

    expect(source).toContain("globPatterns: ['**/*.{js,css,html,woff2}']")
    expect(source).toContain("globIgnores: ['**/SigmaViewport-*.js']")
    expect(source).toContain('runtimeCaching')
    expect(source).toContain('sameOrigin')
    expect(source).toContain('memory-graph-assets')
    expect(source).toContain("'CacheFirst'")
  })
})
