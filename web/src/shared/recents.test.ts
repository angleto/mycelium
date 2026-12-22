// The recents contract, against the defects it was written for.
//
// One: a flat storage key listed workspace A's rows in workspace B. So a
// caller that cannot name a workspace must get no key at all rather than
// a shared one.
//
// Two: a stored row carried the TITLE of what was opened, so the title of
// a note erased for good stayed on every device that had opened it, where
// no erasure reaches (docs/adr/0106). A stored row is now a kind and an
// id; the title is asked of the API each time the list is shown, and an
// item the API no longer answers for leaves the list. A row an earlier
// build stored with its title is read back without it.
//
// Observed failing on 0c2fc36e, before the stored row lost its title: 15
// of the 16 cases, all but "is null without one" (the key was v1,
// `withRecent` read `item.title`, and `toRecentRefs`, `withoutRecents` and
// `resolveRecent` did not exist).

import { describe, expect, it } from 'vitest'
import type { LookupMatch, LookupOut } from './prefix'
import {
  RECENTS_MAX,
  type RecentRef,
  recentsKey,
  resolveRecent,
  toRecentRefs,
  withRecent,
  withoutRecents,
} from './recents'

const id = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, '0')}`
const ref = (n: number, kind: 'task' | 'note' = 'note'): RecentRef => ({ kind, id: id(n) })

const match = (n: number, over: Partial<LookupMatch> = {}): LookupMatch => ({
  kind: 'note',
  id: id(n),
  title: `Note ${n}`,
  state_name: null,
  is_terminal: null,
  is_archived: false,
  is_deleted: false,
  route_url: `/notes/${id(n)}`,
  ...over,
})

const answer = (...matches: LookupMatch[]): LookupOut => ({ prefix: 'x', matches })

describe('recentsKey', () => {
  it('scopes to the workspace', () => {
    expect(recentsKey('ws-1')).toBe('mycelium.recents.v2:ws-1')
  })

  it('is null without one, so no row is ever written to a shared key', () => {
    expect(recentsKey(null)).toBeNull()
    expect(recentsKey(undefined)).toBeNull()
    expect(recentsKey('')).toBeNull()
  })
})

describe('toRecentRefs', () => {
  it('degrades to empty rather than throwing', () => {
    expect(toRecentRefs(null)).toEqual([])
    expect(toRecentRefs(undefined)).toEqual([])
    expect(toRecentRefs('[]')).toEqual([])
    expect(toRecentRefs({ a: 1 })).toEqual([])
  })

  it('reads a row an earlier build stored with its title back as a kind and an id', () => {
    const titled = [
      { kind: 'note', id: id(1), title: 'Erased later', route: `/notes/${id(1)}` },
      { kind: 'task', id: id(2), title: 'A task', route: `/tasks/${id(2)}`, code: 'abc' },
    ]
    const refs = toRecentRefs(titled)
    expect(refs).toEqual([ref(1), ref(2, 'task')])
    expect(JSON.stringify(refs)).not.toContain('Erased later')
  })

  it('drops malformed rows one by one, not the whole list', () => {
    const raw = [
      ref(1),
      { kind: 'task' },
      { kind: 'blob', id: id(3) },
      { kind: 'note', id: 'nope' },
      ref(2),
      null,
    ]
    expect(toRecentRefs(raw)).toEqual([ref(1), ref(2)])
  })

  it('keeps an item once and caps what it returns even if storage held more', () => {
    expect(toRecentRefs([ref(1), ref(1), ref(2)])).toEqual([ref(1), ref(2)])
    expect(toRecentRefs(Array.from({ length: 40 }, (_, i) => ref(i)))).toHaveLength(RECENTS_MAX)
  })
})

describe('withRecent', () => {
  it('stores no title, whatever the caller had in hand', () => {
    const opened = { ...ref(1), title: 'Secret', route: '/notes/x' } as RecentRef
    const list = withRecent([], opened)
    expect(list).toEqual([ref(1)])
    expect(JSON.stringify(list)).not.toContain('Secret')
  })

  it('moves a revisited item to the front instead of repeating it', () => {
    const list = withRecent([ref(1), ref(2), ref(3)], ref(3))
    expect(list).toEqual([ref(3), ref(1), ref(2)])
  })

  it('caps the list', () => {
    let list: RecentRef[] = []
    for (let i = 0; i < 30; i += 1) list = withRecent(list, ref(i))
    expect(list).toHaveLength(RECENTS_MAX)
    expect(list[0]).toEqual(ref(29))
  })

  it('does not mutate the list it was given', () => {
    const before = [ref(1)]
    withRecent(before, ref(2))
    expect(before).toEqual([ref(1)])
  })
})

describe('withoutRecents', () => {
  it('drops exactly the items named, by kind and id', () => {
    const list = [ref(1), ref(2), ref(3, 'task')]
    expect(withoutRecents(list, [ref(2), ref(3, 'note')])).toEqual([ref(1), ref(3, 'task')])
  })
})

describe('resolveRecent', () => {
  it('shows the title the API answers now, not one kept from before', () => {
    const r = resolveRecent(ref(1), answer(match(1, { title: 'Current' })))
    expect(r).toEqual({ state: 'shown', match: match(1, { title: 'Current' }) })
  })

  it('reports an item the API no longer answers for as gone: erased, or out of reach', () => {
    expect(resolveRecent(ref(1), answer())).toEqual({ state: 'gone' })
    // Another id sharing the prefix is not the item.
    expect(resolveRecent(ref(1), answer(match(2)))).toEqual({ state: 'gone' })
  })

  it('reports a task an erasure left as a tombstone, with no title, as gone', () => {
    const tomb = match(1, { kind: 'task', title: '' })
    expect(resolveRecent(ref(1, 'task'), answer(tomb))).toEqual({ state: 'gone' })
    expect(resolveRecent(ref(1, 'task'), answer({ ...tomb, title: null }))).toEqual({
      state: 'gone',
    })
  })

  it('does not take a match of the other kind for the item', () => {
    expect(resolveRecent(ref(1, 'task'), answer(match(1)))).toEqual({ state: 'gone' })
  })

  it('reports a failed request as unknown, so the item is hidden and kept', () => {
    expect(resolveRecent(ref(1), null)).toEqual({ state: 'unknown' })
  })
})
