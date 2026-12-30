import type { PendingAction } from '../api/types'

export type ApprovalPreviewAction = Pick<PendingAction, 'tool_name' | 'params' | 'preview' | 'preview_diff'>

/** Canonical backend preview with the short-lived legacy diff field as a compatibility fallback. */
export function approvalPreviewText(action: ApprovalPreviewAction): string {
  const legacy = typeof action.preview_diff === 'string' ? action.preview_diff : ''
  const canonical = typeof action.preview === 'string' ? action.preview : ''
  return legacy || canonical
}

/** Only apply_patch previews use the backend's pseudo-diff search/replace format. */
export function isPatchPreviewTool(toolName: unknown): boolean {
  return typeof toolName === 'string' && toolName.trim().toLowerCase() === 'apply_patch'
}

export function patchPreviewForAction(action: ApprovalPreviewAction): string {
  return isPatchPreviewTool(action.tool_name) ? approvalPreviewText(action) : ''
}

/**
 * Non-patch preview text worth showing separately. Command previews are
 * suppressed when they merely restate the command block already rendered by the card.
 */
export function plainPreviewForAction(action: ApprovalPreviewAction): string {
  if (isPatchPreviewTool(action.tool_name)) return ''
  const preview = approvalPreviewText(action)
  if (!preview) return ''
  const command = typeof action.params?.command === 'string' ? action.params.command : ''
  if (action.tool_name === 'run_command' && command && preview === `EXEC Command: ${command}`) {
    return ''
  }
  return preview
}
