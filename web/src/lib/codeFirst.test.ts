import { describe, expect, it } from 'vitest'
import { leadByCode, looksLikeCode } from './codeFirst'

const a = { id: 'abcdef12-0000-4000-8000-000000000000' }
const b = { id: '11111111-0000-4000-8000-000000000000' }
const c = { id: '22222222-0000-4000-8000-000000000000' }

describe('leadByCode', () => {
  it('moves the entity a code names to the front, the rest in order', () => {
    expect(leadByCode([b, c, a], 'ABCDEF12')).toEqual([a, b, c])
  })
  it('leaves a list alone when the query is no code', () => {
    expect(leadByCode([b, c, a], 'abcd')).toEqual([b, c, a])
    expect(leadByCode([b, c, a], 'decade words')).toEqual([b, c, a])
    expect(looksLikeCode('cafe')).toBe(false)
    expect(looksLikeCode('abcdef12-00')).toBe(true)
  })
})
