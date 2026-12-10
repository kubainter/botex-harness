import { describe, it, expect } from 'vitest'
import { SKIP_LINK_HASH, isSkipLinkHash, parseHashQuery, parseHashRoute } from '../utils/hashRoute'

const VIEWS = new Set(['chat', 'tasks', 'approvals'])

describe('parseHashRoute', () => {
  it('reads the view from a bare hash', () => {
    expect(parseHashRoute('#tasks', VIEWS)).toEqual({ view: 'tasks', query: '' })
    expect(parseHashRoute('tasks', VIEWS)).toEqual({ view: 'tasks', query: '' })
  })

  it('splits the view from the still-encoded query', () => {
    expect(parseHashRoute('#tasks?order=wo_123', VIEWS)).toEqual({ view: 'tasks', query: 'order=wo_123' })
    expect(parseHashRoute('#approvals?id=act_1', VIEWS)).toEqual({ view: 'approvals', query: 'id=act_1' })
    expect(parseHashRoute('#tasks?order=a%2Fb&task=t_1', VIEWS)).toEqual({
      view: 'tasks',
      query: 'order=a%2Fb&task=t_1'
    })
  })

  it('falls back to the default view for unknown or empty hashes', () => {
    expect(parseHashRoute('', VIEWS)).toEqual({ view: 'chat', query: '' })
    expect(parseHashRoute('#', VIEWS)).toEqual({ view: 'chat', query: '' })
    expect(parseHashRoute('#nope', VIEWS)).toEqual({ view: 'chat', query: '' })
    // A query riding on an unknown view is dropped with it.
    expect(parseHashRoute('#nope?order=wo_123', VIEWS)).toEqual({ view: 'chat', query: '' })
  })

  it('only accepts views from the allowlist, case-sensitively', () => {
    expect(parseHashRoute('#Tasks', VIEWS).view).toBe('chat')
    expect(parseHashRoute('#tasks ', VIEWS).view).toBe('chat')
  })

  it('honours a caller-supplied fallback', () => {
    expect(parseHashRoute('#missing', VIEWS, 'tasks')).toEqual({ view: 'tasks', query: '' })
  })

  it('never treats the skip-link anchor as a route', () => {
    expect(SKIP_LINK_HASH).toBe('#main-content')
    expect(isSkipLinkHash(SKIP_LINK_HASH)).toBe(true)
    expect(isSkipLinkHash('#tasks')).toBe(false)
    expect(isSkipLinkHash('')).toBe(false)
    expect(parseHashRoute(SKIP_LINK_HASH, VIEWS).view).toBe('chat')
  })
})

describe('parseHashQuery', () => {
  it('keeps only the allowed keys', () => {
    expect(parseHashQuery('order=wo_1&task=task_2&redirect=https://evil.example', ['order', 'task'])).toEqual({
      order: 'wo_1',
      task: 'task_2'
    })
  })

  it('decodes values and turns plus signs into spaces', () => {
    expect(parseHashQuery('q=a%20b&name=John+Doe', ['q', 'name'])).toEqual({ q: 'a b', name: 'John Doe' })
  })

  it('drops pairs without a value, empty values and malformed escapes', () => {
    expect(parseHashQuery('order&task=&x=%E0%A4%A&y=%%', ['order', 'task', 'x', 'y'])).toEqual({})
  })

  it('never writes a prototype key, even if the allowlist names one', () => {
    const params = parseHashQuery('__proto__=evil&order=wo_1', ['__proto__', 'order'])
    expect(params).toEqual({ order: 'wo_1' })
    expect(Object.prototype.hasOwnProperty.call(params, '__proto__')).toBe(false)
  })

  it('ignores a repeated key in favour of its last value', () => {
    expect(parseHashQuery('order=wo_1&order=wo_2', ['order'])).toEqual({ order: 'wo_2' })
  })

  it('returns nothing for an empty query or without an allowlist', () => {
    expect(parseHashQuery('', ['order'])).toEqual({})
    expect(parseHashQuery('order=wo_1', [])).toEqual({})
  })
})
