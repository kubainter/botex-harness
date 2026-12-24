import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import {
  api,
  ApiError,
  authError,
  getStoredAccessToken,
  setStoredAccessToken,
  setStoredBackendUrl
} from '../api/client'

function jsonResponse(body: unknown, status = 200, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json', ...headers }
  })
}

beforeEach(() => {
  localStorage.clear()
  sessionStorage.clear()
  authError.value = null
  setStoredBackendUrl('https://cloud.example.test/')
})

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  authError.value = null
})

describe('api/client auth & error handling', () => {
  it('flags authError on 401 and 403 and clears it on the next success', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse({ detail: 'Unauthorized' }, 401))
      .mockResolvedValueOnce(jsonResponse({ detail: 'Forbidden' }, 403))
      .mockResolvedValueOnce(jsonResponse({ ok: true }, 200))
    vi.stubGlobal('fetch', fetchMock)

    await expect(api.getHealth()).rejects.toMatchObject({ name: 'ApiError', status: 401, detail: 'Unauthorized' })
    expect(authError.value).toBe('HTTP 401')

    await expect(api.getHealth()).rejects.toBeInstanceOf(ApiError)
    expect(authError.value).toBe('HTTP 403')

    await api.getHealth()
    expect(authError.value).toBeNull()
  })

  it('attaches Bearer token from storage and normalizes trailing backend slash', async () => {
    setStoredAccessToken('  tok_secret_123  ')
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ ok: true }))
    vi.stubGlobal('fetch', fetchMock)

    await api.getHealth()
    expect(fetchMock).toHaveBeenCalledTimes(1)
    const [url, init] = fetchMock.mock.calls[0]
    expect(url).toBe('https://cloud.example.test/api/health')
    const headers = init.headers as Headers
    expect(headers.get('Authorization')).toBe('Bearer tok_secret_123')
    expect(headers.get('Content-Type')).toBe('application/json')
  })

  it('migrates legacy sessionStorage token into localStorage on read', () => {
    sessionStorage.setItem('botex_access_token', 'legacy_tok')
    expect(getStoredAccessToken()).toBe('legacy_tok')
    expect(localStorage.getItem('botex_access_token')).toBe('legacy_tok')

    setStoredAccessToken('')
    expect(localStorage.getItem('botex_access_token')).toBeNull()
    expect(sessionStorage.getItem('botex_access_token')).toBeNull()
  })

  it('extracts structured detail objects, plain-text bodies, and empty-body statusText fallback', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse({ detail: { error: 'quota_hit', retry_s: 5 } }, 429))
      .mockResolvedValueOnce(new Response('gateway exploded', { status: 502, statusText: 'Bad Gateway' }))
      .mockResolvedValueOnce(new Response('', { status: 503, statusText: 'Service Unavailable' }))
    vi.stubGlobal('fetch', fetchMock)

    await expect(api.getHealth()).rejects.toMatchObject({
      status: 429,
      detail: 'quota_hit',
      payload: { error: 'quota_hit', retry_s: 5 }
    })
    await expect(api.getHealth()).rejects.toMatchObject({
      status: 502,
      detail: 'gateway exploded'
    })
    await expect(api.getHealth()).rejects.toMatchObject({
      status: 503,
      detail: 'Service Unavailable'
    })
    // Non-auth errors must not flip authError.
    expect(authError.value).toBeNull()
  })

  it('refreshGateSession returns false and skips fetch when token is empty', async () => {
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)

    const ok = await api.refreshGateSession('   ')
    expect(ok).toBe(false)
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('refreshGateSession posts Bearer token with same-origin credentials and clears authError on 200', async () => {
    authError.value = 'HTTP 403'
    const fetchMock = vi.fn().mockResolvedValueOnce(jsonResponse({ ok: true }, 200))
    vi.stubGlobal('fetch', fetchMock)

    const ok = await api.refreshGateSession('  tok_op_456  ')
    expect(ok).toBe(true)
    expect(authError.value).toBeNull()
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(fetchMock).toHaveBeenCalledWith('https://cloud.example.test/api/auth/gate', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { Authorization: 'Bearer tok_op_456' }
    })
  })

  it('refreshGateSession returns false without throwing or mutating authError on 403 or network error', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse({ detail: 'Forbidden' }, 403))
      .mockRejectedValueOnce(new TypeError('network down'))
    vi.stubGlobal('fetch', fetchMock)

    expect(await api.refreshGateSession('tok_op_789')).toBe(false)
    expect(authError.value).toBeNull()

    authError.value = 'HTTP 401'
    expect(await api.refreshGateSession('tok_op_789')).toBe(false)
    expect(authError.value).toBe('HTTP 401')
  })
})
