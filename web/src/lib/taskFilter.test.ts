import { describe, expect, it } from 'vitest'
import { parseFilter, type FilterCtx } from './taskFilter'

// The list's free text is decided by the server once it answers, and the
// client keeps only the structured part of the query beside it (task
// 5b1d64f0). ``freeText: 'ignore'`` is that structured part.

const ctx: FilterCtx = {
  tagsById: new Map(),
  statesById: new Map([['s1', { name: 'in_progress', is_terminal: false }]]),
  now: new Date('2026-12-13T10:00:00Z'),
}

// Only the fields the predicate reads; the rest of TaskOut is irrelevant here.
function task(over: Record<string, unknown>) {
  return {
    id: 't',
    title: 'Configurare il backup',
    description: '',
    checklist: [],
    tags: [],
    state_id: 's1',
    ...over,
  } as unknown as Parameters<ReturnType<typeof parseFilter>>[0]
}

describe('parseFilter freeText ignore', () => {
  it('passes a task whose title lacks the word', () => {
    const t = task({})
    expect(parseFilter('zubrovat', ctx)(t)).toBe(false)
    expect(parseFilter('zubrovat', ctx, { freeText: 'ignore' })(t)).toBe(true)
  })

  it('keeps the structured atoms', () => {
    const t = task({ state_id: 'other' })
    expect(parseFilter('zubrovat state:in_progress', ctx, { freeText: 'ignore' })(t)).toBe(false)
    expect(
      parseFilter('zubrovat state:in_progress', ctx, { freeText: 'ignore' })(task({})),
    ).toBe(true)
  })

  it('keeps a negated free text, which the server cannot express', () => {
    const t = task({ title: 'backup vecchio' })
    expect(parseFilter('!vecchio', ctx, { freeText: 'ignore' })(t)).toBe(false)
  })
})
