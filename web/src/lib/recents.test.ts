// The SPA's list of recent items, against what it leaves on the device.
//
// The title of a note erased for good must not stay in this browser's
// localStorage (docs/adr/0106, point 12). So the store holds a kind and an
// id, the title shown is the one ``GET /lookup`` answers each time the list
// is shown, an item the API no longer answers for leaves the list and the
// store, and the rows an earlier build wrote with their titles are
// rewritten when this module loads.
//
// The transport is faked at ``authFetch``, the network edge: the cases
// assert what the requests asked and what the store holds afterwards.
//
// Observed failing on 0c2fc36e, before the stored row lost its title: all
// six (`resolveRecents` did not exist, the v1 rows kept their titles, and
// `pushRecent` stored the one it was given). The case that asks again
// each time also fails with the lookup served from the tab's cache.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const WS = 'ws-1'
const id = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, '0')}`

vi.mock('../auth/session', () => ({
  getSession: () => ({ workspaceId: WS }),
  subscribe: () => () => {},
}))

/** What the API holds now: id -> title, or absent when it is gone. */
let live: Map<string, { kind: 'task' | 'note'; title: string }>
let failing = false
const asked: string[] = []

vi.mock('../api/client', () => ({
  authFetch: vi.fn(async (path: string) => {
    asked.push(path)
    if (failing) return new Response('{}', { status: 503 })
    const prefix = decodeURIComponent(path.split('?')[0].replace('/lookup/', ''))
    const hit = live.get(prefix)
    const matches = hit
      ? [
          {
            kind: hit.kind,
            id: prefix,
            title: hit.title,
            state_name: null,
            is_terminal: null,
            is_archived: false,
            is_deleted: false,
            route_url: `/${hit.kind}s/${prefix}`,
          },
        ]
      : []
    return new Response(JSON.stringify({ prefix, matches }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    })
  }),
}))

async function load() {
  vi.resetModules()
  return import('./recents')
}

function everythingStored(): string {
  const out: string[] = []
  for (let i = 0; i < localStorage.length; i += 1) {
    const k = localStorage.key(i)
    if (k) out.push(`${k}=${localStorage.getItem(k)}`)
  }
  return out.join('\n')
}

beforeEach(() => {
  localStorage.clear()
  live = new Map()
  failing = false
  asked.length = 0
})

afterEach(() => {
  localStorage.clear()
})

describe('the SPA recents store', () => {
  it('rewrites the rows an earlier build stored with their titles, in every workspace, when it loads', async () => {
    localStorage.setItem(
      `mycelium.recents.v1:${WS}`,
      JSON.stringify([{ kind: 'note', id: id(1), title: 'Erased title', route: `/notes/${id(1)}` }]),
    )
    localStorage.setItem(
      'mycelium.recents.v1:ws-2',
      JSON.stringify([{ kind: 'task', id: id(2), title: 'Other title', route: `/tasks/${id(2)}` }]),
    )
    localStorage.setItem(
      'mycelium.recents.v1',
      JSON.stringify([{ kind: 'note', id: id(3), title: 'Flat title', route: '/notes/x' }]),
    )
    await load()
    const stored = everythingStored()
    expect(stored).not.toContain('Erased title')
    expect(stored).not.toContain('Other title')
    expect(stored).not.toContain('Flat title')
    expect(stored).not.toContain('mycelium.recents.v1')
    expect(JSON.parse(localStorage.getItem(`mycelium.recents.v2:${WS}`) ?? '[]')).toEqual([
      { kind: 'note', id: id(1) },
    ])
    expect(JSON.parse(localStorage.getItem('mycelium.recents.v2:ws-2') ?? '[]')).toEqual([
      { kind: 'task', id: id(2) },
    ])
  })

  it('rewrites the titled rows a browser still holds under the name before the rename, when it loads', async () => {
    // ``lib/legacyStorage`` moves ``flow.*`` keys to ``mycelium.*``, and
    // main.tsx calls it after every import has run, this module included.
    // Observed failing on 575de057: the titles stayed until the next load.
    localStorage.setItem(
      `flow.recents.v1:${WS}`,
      JSON.stringify([{ kind: 'note', id: id(1), title: 'Erased title', route: `/notes/${id(1)}` }]),
    )
    await load()
    const stored = everythingStored()
    expect(stored).not.toContain('Erased title')
    expect(stored).not.toContain('recents.v1')
    expect(JSON.parse(localStorage.getItem(`mycelium.recents.v2:${WS}`) ?? '[]')).toEqual([
      { kind: 'note', id: id(1) },
    ])
  })

  it('stores what was opened as a kind and an id, with no title', async () => {
    const { pushRecent } = await load()
    pushRecent({ kind: 'note', id: id(1), title: 'A title', route: '/notes/x' } as never)
    expect(everythingStored()).not.toContain('A title')
    expect(JSON.parse(localStorage.getItem(`mycelium.recents.v2:${WS}`) ?? '[]')).toEqual([
      { kind: 'note', id: id(1) },
    ])
  })

  it('shows the title the API answers now, asked by id and kind on the archive shelf too', async () => {
    const { pushRecent, resolveRecents } = await load()
    pushRecent({ kind: 'note', id: id(1) })
    live.set(id(1), { kind: 'note', title: 'Renamed since' })
    const rows = await resolveRecents()
    expect(rows).toEqual([
      { kind: 'note', id: id(1), title: 'Renamed since', route: `/notes/${id(1)}` },
    ])
    expect(asked).toEqual([
      `/lookup/${id(1)}?kinds=note&include_archived=true&include_gated=true`,
    ])
  })

  it('drops an item the API no longer answers for from the list and from the store', async () => {
    const { pushRecent, resolveRecents } = await load()
    pushRecent({ kind: 'note', id: id(1) })
    pushRecent({ kind: 'task', id: id(2) })
    live.set(id(2), { kind: 'task', title: 'Still here' })
    const rows = await resolveRecents()
    expect(rows.map((r) => r.id)).toEqual([id(2)])
    expect(JSON.parse(localStorage.getItem(`mycelium.recents.v2:${WS}`) ?? '[]')).toEqual([
      { kind: 'task', id: id(2) },
    ])
  })

  it('asks again each time it is shown, so an item erased since the last showing leaves the list', async () => {
    // The tab's lookup cache already holds the answer from the first
    // showing; served from it, the erased note would still be listed.
    const { pushRecent, resolveRecents } = await load()
    pushRecent({ kind: 'note', id: id(1) })
    live.set(id(1), { kind: 'note', title: 'Erased next' })
    expect((await resolveRecents()).map((r) => r.title)).toEqual(['Erased next'])
    live.delete(id(1))
    expect(await resolveRecents()).toEqual([])
    expect(localStorage.getItem(`mycelium.recents.v2:${WS}`)).toBeNull()
  })

  it('hides an item it could not ask about, and keeps it for the next time', async () => {
    const { pushRecent, resolveRecents } = await load()
    pushRecent({ kind: 'note', id: id(1) })
    failing = true
    expect(await resolveRecents()).toEqual([])
    expect(JSON.parse(localStorage.getItem(`mycelium.recents.v2:${WS}`) ?? '[]')).toEqual([
      { kind: 'note', id: id(1) },
    ])
  })
})
