import { describe, it, expect, vi, afterEach } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { scheduleSigmaIdlePrefetch } from '../composables/useSigmaIdlePrefetch'

const webRoot = resolve(__dirname, '../..')

function src(rel: string): string {
  return readFileSync(resolve(webRoot, rel), 'utf-8')
}

describe('Sigma idle prefetch scheduler', () => {
  afterEach(() => {
    vi.restoreAllMocks()
    vi.useRealTimers()
  })

  it('uses requestIdleCallback when available and supports cancellation', () => {
    const ric = vi.fn((_cb: () => void, _opts?: { timeout: number }) => 42)
    const cic = vi.fn()
    const cancel = scheduleSigmaIdlePrefetch({ requestIdleCallback: ric, cancelIdleCallback: cic })
    expect(ric).toHaveBeenCalledTimes(1)
    expect(ric.mock.calls[0][1]).toEqual({ timeout: 4000 })
    cancel()
    expect(cic).toHaveBeenCalledWith(42)
  })

  it('falls back to a timeout when requestIdleCallback is unavailable', () => {
    vi.useFakeTimers()
    const spy = vi.spyOn(globalThis, 'setTimeout')
    const cancel = scheduleSigmaIdlePrefetch({})
    expect(spy).toHaveBeenCalledTimes(1)
    expect(spy.mock.calls[0][1]).toBe(1500)
    expect(() => cancel()).not.toThrow()
  })
})

describe('populated-mobile reflow regression guards', () => {
  it('constrains the Memory card title and wraps long identifiers', () => {
    const source = src('src/components/memory/MemoryCard.vue')
    const title = source.match(/<h3[^>]*>(?!\s)/)
    expect(title).toBeTruthy()
    expect(title![0]).toContain('min-w-0')
    expect(title![0]).toContain('break-words')
    expect(source).not.toContain('break-all')
  })

  it('keeps Memory project/tag/wikilink chips on the 44px coarse contract with wrapping inner spans', () => {
    const source = src('src/components/memory/MemoryCard.vue')
    const chips = source.match(/min-h-\[44px\][^"']*inline-flex items-center px-2\.5/g) || []
    expect(chips.length).toBeGreaterThanOrEqual(3)
    expect(source).toContain('break-words text-left')
    expect(source).not.toContain('min-h-[36px] inline-flex items-center px-2.5')
  })

  it('wraps approval shell commands instead of spilling them', () => {
    const source = src('src/components/approvals/ApprovalCard.vue')
    const command = source.match(/action\.params\.command/g)
    expect(command).toBeTruthy()
    expect(source).toMatch(/whitespace-pre-wrap break-words">\{\{ action\.params\.command \}\}/)
  })

  it('keeps approval identifiers wrap-safe without truncation of decision payload', () => {
    const source = src('src/components/approvals/ApprovalCard.vue')
    expect(source).toMatch(/font-mono break-words">\{\{ action\.tool_name \}\}/)
    expect(source).not.toContain('truncate')
  })

  it('keeps the approval Inspect control on the 44px coarse contract', () => {
    const source = src('src/components/approvals/ApprovalCard.vue')
    expect(source).toContain('min-h-[44px] lg:min-h-[36px] inline-flex items-center text-xs text-cyan-300')
  })

  it('keeps the chat header wrapping with a shrinkable model badge', () => {
    const source = src('src/components/chat/MessageBubble.vue')
    expect(source).toContain('flex flex-wrap items-center justify-between gap-x-3 gap-y-1')
    expect(source).toContain('flex min-w-0 max-w-full items-center gap-2')
    expect(source).toContain('ml-auto flex max-w-full flex-wrap items-center justify-end gap-2')
    expect(source).toMatch(/font-mono min-w-0 truncate"\s+:title="message\.model"/)
  })

  it('keeps the DiffViewer title yielding before Copy', () => {
    const source = src('src/components/common/DiffViewer.vue')
    expect(source).toContain('flex min-w-0 items-center gap-2')
    expect(source).toContain('flex shrink-0 items-center gap-2')
    expect(source).toContain('min-w-0 truncate')
  })

  it('keeps measured host/channel/model-selector controls on the 44px coarse contract', () => {
    expect(src('src/views/HostsView.vue')).toContain('min-h-[44px] lg:min-h-[32px] px-2 py-0.5 rounded-full')
    const channels = src('src/views/ChannelsView.vue')
    expect(channels).toContain('min-h-[44px] lg:min-h-[34px] rounded-md bg-botex-900')
    expect(channels).toContain('flex-1 min-w-0 min-h-[44px] lg:min-h-[34px] rounded-md')
    const modal = src('src/components/chat/ModelSelectorModal.vue')
    expect(modal).not.toContain('min-h-[40px]')
    expect((modal.match(/min-h-\[44px\] lg:min-h-\[36px\] px-[23]/g) || []).length).toBeGreaterThanOrEqual(2)
  })

  it('warms Sigma during idle time without static import or precache regression', () => {
    const view = src('src/views/MemoryView.vue')
    expect(view).toContain('scheduleSigmaIdlePrefetch')
    expect(view).not.toMatch(/import\s+SigmaViewport/)
    const prefetch = src('src/composables/useSigmaIdlePrefetch.ts')
    expect(prefetch).toContain("import('../components/memory/graph/SigmaViewport.vue')")
    expect(prefetch).toContain('requestIdleCallback')
    const vite = src('vite.config.ts')
    expect(vite).toContain("globIgnores: ['**/SigmaViewport-*.js']")
    expect(vite).toContain('runtimeCaching')
  })
})
