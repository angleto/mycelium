import { describe, expect, it } from 'vitest'
import {
  openTargets,
  parseOpen,
  searchWith,
  searchWithoutAll,
  searchWithoutTop,
  targetOfPath,
} from './open'

// The address of an open dialog (ADR-0099): what is read back from it is
// what was written into it, and nothing a page put in its own search is
// lost on the way.

const A = '91cf6aaa-0000-4000-8000-000000000001'
const B = '7d101690-0000-4000-8000-000000000002'

describe('the address of the dialogs', () => {
  it('stacks dialogs in order and keeps the page’s own parameters', () => {
    const one = searchWith('?q=roadmap&tag=x', { kind: 'note', id: A })
    const two = searchWith(one, { kind: 'task', id: B })
    expect(two).toBe(`?q=roadmap&tag=x&open=note%3A${A}&open=task%3A${B}`)
    expect(openTargets(two)).toEqual([
      { kind: 'note', id: A },
      { kind: 'task', id: B },
    ])
    expect(searchWithoutTop(two)).toBe(one)
    expect(searchWithoutTop(one)).toBe('?q=roadmap&tag=x')
    expect(searchWithoutTop(`?open=task%3A${A}`)).toBe('')
    expect(searchWithoutAll(`${two}&comment=${A}`)).toBe('?q=roadmap&tag=x')
    expect(searchWithoutAll(`?open=task%3A${A}&comment=${B}`)).toBe('')
  })

  it('does not stack the same entity on itself', () => {
    const one = searchWith('', { kind: 'task', id: A })
    expect(searchWith(one, { kind: 'task', id: A })).toBe(one)
  })

  it('reads the older bare-id deep link as a note, and ignores what is not an id', () => {
    expect(parseOpen(A)).toEqual({ kind: 'note', id: A })
    expect(parseOpen('task:nope')).toBeNull()
    expect(parseOpen('<script>')).toBeNull()
  })

  it('knows a task or a note address, and nothing else', () => {
    expect(targetOfPath(`/tasks/${A}`)).toEqual({ kind: 'task', id: A })
    expect(targetOfPath(`/notes/${A.toUpperCase()}/`)).toEqual({ kind: 'note', id: A })
    expect(targetOfPath('/tasks')).toBeNull()
    expect(targetOfPath('/tasks/91cf6aaa')).toBeNull()
    expect(targetOfPath(`/tasks/${A}/edit`)).toBeNull()
    expect(targetOfPath(`/garden/review/${A}`)).toBeNull()
  })
})
