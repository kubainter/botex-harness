import { ApiError } from './client'

type Translate = (key: string) => string

function rawMessage(err: unknown): string {
  if (err instanceof Error) return err.message
  return typeof err === 'string' ? err : ''
}

export function apiErrorMessage(err: unknown, t: Translate): string {
  const raw = rawMessage(err)
  const status = err instanceof ApiError
    ? err.status
    : Number(raw.match(/^API Error (\d+):/)?.[1] || 0)

  if (status === 401) return t('errors.unauthorized')
  if (status === 403) return t('errors.forbidden')
  if (status === 404) return t('errors.not_found')
  if (status === 429) return t('errors.rate_limited')
  if (status >= 500) return t('errors.server')
  if (raw) return raw.replace(/^API Error \d+:\s*/, '')
  return t('errors.generic')
}
