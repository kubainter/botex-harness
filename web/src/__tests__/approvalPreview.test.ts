import { describe, expect, it } from 'vitest'
import { approvalPreviewText, isPatchPreviewTool, patchPreviewForAction, plainPreviewForAction } from '../utils/approvalPreview'
import { normalizeApprovalRisk } from '../utils/approvalRisk'

const patchPreview = [
  'File: src/example.ts',
  '--- Search Block ---',
  '- const enabled = false',
  '+++ Replace Block +++',
  '+ const enabled = true'
].join('\n')

describe('approval preview contract', () => {
  it('recognizes canonical backend preview as patch data for apply_patch', () => {
    const action = { tool_name: 'apply_patch', params: { path: 'src/example.ts' }, preview: patchPreview }
    expect(patchPreviewForAction(action)).toBe(patchPreview)
    expect(patchPreviewForAction(action)).toContain('--- Search Block ---')
    expect(patchPreviewForAction(action)).toContain('+++ Replace Block +++')
  })

  it('keeps patch previews out of the plain-text fallback', () => {
    const action = { tool_name: 'apply_patch', params: {}, preview: patchPreview }
    expect(plainPreviewForAction(action)).toBe('')
  })

  it('tolerates preview_diff only as a legacy fallback', () => {
    const legacy = { tool_name: 'apply_patch', params: {}, preview_diff: patchPreview }
    expect(approvalPreviewText(legacy)).toBe(patchPreview)
  })

  it('prefers canonical preview when both preview fields are present', () => {
    const action = {
      tool_name: 'apply_patch',
      params: {},
      preview: 'canonical preview',
      preview_diff: 'legacy preview'
    }
    expect(approvalPreviewText(action)).toBe('canonical preview')
  })

  it('normalizes patch tool names before selecting diff rendering', () => {
    expect(isPatchPreviewTool(' APPLY_PATCH ')).toBe(true)
    expect(isPatchPreviewTool('run_command')).toBe(false)
    expect(isPatchPreviewTool(undefined)).toBe(false)
  })

  it('does not render exec command previews as diffs', () => {
    const action = {
      tool_name: 'run_command',
      params: { command: 'npm test' },
      preview: 'EXEC Command: npm test'
    }
    expect(patchPreviewForAction(action)).toBe('')
    expect(plainPreviewForAction(action)).toBe('')
  })

  it('keeps useful non-patch previews as bounded plain text', () => {
    const action = {
      tool_name: 'edge_delegate:custom-skill',
      params: { skill: 'custom-skill' },
      preview: 'Remote Skill: custom-skill\nDevice: edge-1'
    }
    expect(patchPreviewForAction(action)).toBe('')
    expect(plainPreviewForAction(action)).toContain('Remote Skill: custom-skill')
  })

  it('keeps a run_command preview that adds information beyond the command', () => {
    const action = {
      tool_name: 'run_command',
      params: { command: 'npm test' },
      preview: 'EXEC Command: npm test\nWorking directory: web'
    }
    expect(plainPreviewForAction(action)).toContain('Working directory: web')
  })
})

describe('normalizeApprovalRisk', () => {
  it('normalizes canonical values case-insensitively', () => {
    expect(normalizeApprovalRisk('high')).toMatchObject({ level: 'high', inferred: false })
    expect(normalizeApprovalRisk('Medium')).toMatchObject({ level: 'medium', inferred: false })
    expect(normalizeApprovalRisk('LOW')).toMatchObject({ level: 'low', inferred: false })
  })

  it('maps legacy policy labels without treating them as canonical server output', () => {
    expect(normalizeApprovalRisk('HIGH_RISK')).toMatchObject({ level: 'high', inferred: false })
    expect(normalizeApprovalRisk('MUTATIONS')).toMatchObject({ level: 'medium', inferred: false })
    expect(normalizeApprovalRisk('SAFE')).toMatchObject({ level: 'low', inferred: false })
  })

  it('fails closed to inferred high risk for absent or unknown values', () => {
    expect(normalizeApprovalRisk(undefined)).toEqual({ level: 'high', inferred: true, raw: '' })
    expect(normalizeApprovalRisk('')).toEqual({ level: 'high', inferred: true, raw: '' })
    expect(normalizeApprovalRisk('unknown-policy')).toEqual({ level: 'high', inferred: true, raw: 'unknown-policy' })
  })
})
