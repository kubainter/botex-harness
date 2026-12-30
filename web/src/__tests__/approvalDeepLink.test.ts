import { describe, expect, it } from 'vitest'
import { approvalIdFromHash } from '../utils/approvalDeepLink'

describe('approvalIdFromHash', () => {
  it('extracts a valid approval id from the approvals route', () => {
    expect(approvalIdFromHash('#approvals?id=act_123')).toBe('act_123')
    expect(approvalIdFromHash('#approvals?id=ABC-def_123&other=ignored')).toBe('ABC-def_123')
    expect(approvalIdFromHash('#approvals?id=act%5Fencoded%2Dsafe')).toBe('act_encoded-safe')
  })

  it('ignores missing ids, wrong routes, and malformed values', () => {
    expect(approvalIdFromHash('')).toBeNull()
    expect(approvalIdFromHash('#approvals')).toBeNull()
    expect(approvalIdFromHash('#tasks?id=act_123')).toBeNull()
    expect(approvalIdFromHash('#approvals?id=act%20space')).toBeNull()
    expect(approvalIdFromHash('#approvals?id=act/../../secret')).toBeNull()
    expect(approvalIdFromHash('#approvals?id=act%')).toBeNull()
    expect(approvalIdFromHash(`#approvals?id=${'a'.repeat(129)}`)).toBeNull()
  })
})
