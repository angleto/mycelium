// What a selection of tasks may be moved to at once (task 774fed68): only a
// state every selected task reaches from where it is, so the bulk move skips
// nothing for the workflow. The list offered every state of the default
// workflow and counted the illegal ones as "skipped" afterwards.

import { describe, expect, it } from 'vitest'
import { bulkMoves } from './taskMoves'

const st = (id: string, close_evidence = 'check') => ({
  id,
  name: id,
  ord: 0,
  is_initial: false,
  is_terminal: false,
  close_evidence: close_evidence as 'check' | 'duplicate_of' | 'person_decision',
})
const todo = st('todo')
const doing = st('doing')
const verify = st('verify')
const done = st('done')
const dup = st('duplicated', 'duplicate_of')
const wontfix = st('wontfix', 'person_decision')
const next: Record<string, ReturnType<typeof st>[]> = {
  todo: [doing, wontfix],
  doing: [verify, wontfix],
  verify: [todo, done, dup, wontfix],
}
const graph = { nextOf: (id: string) => next[id] ?? [] }

describe('bulkMoves', () => {
  it('offers only what every selected task reaches', () => {
    expect(bulkMoves(['todo', 'doing'], graph).targets.map((s) => s.id)).toEqual(['wontfix'])
    expect(bulkMoves(['todo', 'verify'], graph).targets.map((s) => s.id)).toEqual(['wontfix'])
  })

  it('keeps a duplicate out of a bulk move, and says it is there', () => {
    const got = bulkMoves(['verify', 'verify'], graph)
    expect(got.targets.map((s) => s.id)).toEqual(['todo', 'done', 'wontfix'])
    expect(got.byDuplicate?.id).toBe('duplicated')
  })

  it('offers nothing when the selection shares no move, and nothing for no selection', () => {
    expect(bulkMoves(['todo', 'done'], graph).reachable).toEqual([])
    expect(bulkMoves([], graph).reachable).toEqual([])
  })
})
