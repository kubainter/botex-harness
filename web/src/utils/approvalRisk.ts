export type ApprovalRiskLevel = 'high' | 'medium' | 'low'

export interface ApprovalRiskInfo {
  level: ApprovalRiskLevel
  inferred: boolean
  raw: string
}

const LEGACY_RISK_MAP: Record<string, ApprovalRiskLevel> = {
  high_risk: 'high',
  mutations: 'medium',
  safe: 'low'
}

/**
 * Normalize server risk metadata without ever treating missing or unknown
 * values as safe. Unknown values are presented as inferred high risk.
 */
export function normalizeApprovalRisk(value: unknown): ApprovalRiskInfo {
  const raw = typeof value === 'string' ? value.trim() : ''
  const normalized = raw.toLowerCase()
  if (normalized === 'high' || normalized === 'medium' || normalized === 'low') {
    return { level: normalized, inferred: false, raw }
  }
  const legacy = LEGACY_RISK_MAP[normalized]
  if (legacy) {
    return { level: legacy, inferred: false, raw }
  }
  return { level: 'high', inferred: true, raw }
}
