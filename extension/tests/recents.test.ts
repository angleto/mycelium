// The panel's list of recent items and its pinned item, against what they
// leave on the device.
//
// Both lived in chrome.storage.local with the TITLE of what was opened, so
// the title of a note erased for good stayed in every browser whose panel
// had opened or pinned it (docs/adr/0106, point 12). They now hold a kind
// and an id; the title shown is the one ``GET /lookup`` answers each time,
// an item the API no longer answers for leaves the list and the store, and
// what an earlier build stored with its title is rewritten when the worker
// starts, before it answers anything.
//
// Driven through the worker's own message seam with fetch faked at the
// network edge, so each case is what the panel would see.
//
// Observed failing on 0c2fc36e, before the stored row lost its title: all
// six (the stored titles survived the start, the list showed them without
// asking the API, an erased item stayed listed, and `find/opened` and
// `pin/set` stored the title they were given).

import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { EntityRow } from '../src/shared/protocol'
import { installFakeChrome, type FakeChrome } from './fake-chrome'

const WS = 'ws-1'
const id = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, '0')}`

const conn = {
  workspaceId: WS,
  workspaceName: 'Personal',
  assistantId: 'a-1',
  scope: ['tasks:read'],
  secret: 'mycelium_at_secret',
}

let fake: FakeChrome
/** What the API holds now: id -> title, or absent when it is gone. */
let live: Map<string, { kind: 'task' | 'note'; title: string }>
let failing: boolean
let asked: string[]

function lookupFetch() {
  return vi.fn(async (url: string) => {
    const u = new URL(url)
    asked.push(u.pathname + u.search)
    if (failing) return new Response('{}', { status: 503 })
    if (!u.pathname.startsWith('/api/lookup/')) {
      return new Response('[]', { headers: { 'content-type': 'application/json' } })
    }
    const prefix = decodeURIComponent(u.pathname.replace('/api/lookup/', ''))
    const hit = live.get(prefix)
    const matches = hit
      ? [
          {
            kind: hit.kind,
            id: prefix,
            title: hit.title,
            state_name: hit.kind === 'task' ? 'todo' : null,
            is_terminal: hit.kind === 'task' ? false : null,
            is_archived: false,
            is_deleted: false,
            route_url: `/${hit.kind}s/${prefix}`,
          },
        ]
      : []
    return new Response(JSON.stringify({ prefix, matches }), {
      headers: { 'content-type': 'application/json' },
    })
  })
}

/** Start the worker over whatever ``seed`` put in local storage, as a
 *  browser does after an update installs this build. */
async function start(seed: Record<string, unknown> = {}) {
  vi.resetModules()
  fake = installFakeChrome()
  live = new Map()
  failing = false
  asked = []
  vi.stubGlobal('fetch', lookupFetch())
  await fake.local.set({
    [`conn:${WS}`]: conn,
    activeWorkspace: WS,
    ...seed,
  })
  await import('../src/bg/index')
}

type Reply<T> = { ok: boolean; data: T }

async function send<T>(op: string, payload: unknown = undefined): Promise<Reply<T>> {
  return (await fake.message({ op, payload })) as Reply<T>
}

const row = (n: number, kind: 'task' | 'note', title: string): EntityRow => ({
  kind,
  id: id(n),
  title,
  code: id(n).slice(0, 8),
  route: `https://mycelium.test/${kind}s/${id(n).slice(0, 8)}`,
})

describe('the panel recents and pin store', () => {
  beforeEach(() => start())

  it('rewrites what an earlier build stored with titles, in every workspace, before answering', async () => {
    await start({
      [`recents:${WS}`]: [{ kind: 'note', id: id(1), title: 'Erased title', route: '/n/1' }],
      'recents:ws-2': [{ kind: 'task', id: id(2), title: 'Other title', route: '/t/2' }],
      [`pin:${WS}`]: row(3, 'note', 'Pinned title'),
    })
    await send('switch/get')
    const stored = JSON.stringify(fake.local.peek())
    expect(stored).not.toContain('Erased title')
    expect(stored).not.toContain('Other title')
    expect(stored).not.toContain('Pinned title')
    expect(fake.local.peek()[`recents:${WS}`]).toEqual([{ kind: 'note', id: id(1) }])
    expect(fake.local.peek()['recents:ws-2']).toEqual([{ kind: 'task', id: id(2) }])
    expect(fake.local.peek()[`pin:${WS}`]).toEqual({ kind: 'note', id: id(3) })
  })

  it('stores an opened item as a kind and an id, with no title', async () => {
    await send('find/opened', { row: row(1, 'note', 'A title'), q: '', rankedCount: 0 })
    expect(JSON.stringify(fake.local.peek())).not.toContain('A title')
    expect(fake.local.peek()[`recents:${WS}`]).toEqual([{ kind: 'note', id: id(1) }])
  })

  it('shows the title the API answers now, asked by id and kind', async () => {
    await send('find/opened', { row: row(1, 'task', 'Old title'), q: '', rankedCount: 0 })
    live.set(id(1), { kind: 'task', title: 'Renamed since' })
    asked = []
    const reply = await send<EntityRow[]>('find/recents')
    expect(reply.data.map((r) => [r.id, r.title, r.state])).toEqual([
      [id(1), 'Renamed since', 'todo'],
    ])
    expect(asked).toEqual([
      `/api/lookup/${id(1)}?kinds=task&include_archived=true&include_gated=true`,
    ])
  })

  it('drops an item the API no longer answers for from the list and from the store', async () => {
    await send('find/opened', { row: row(1, 'note', 'Erased'), q: '', rankedCount: 0 })
    await send('find/opened', { row: row(2, 'task', 'Kept'), q: '', rankedCount: 0 })
    live.set(id(2), { kind: 'task', title: 'Kept' })
    const reply = await send<EntityRow[]>('find/recents')
    expect(reply.data.map((r) => r.id)).toEqual([id(2)])
    expect(fake.local.peek()[`recents:${WS}`]).toEqual([{ kind: 'task', id: id(2) }])
  })

  it('hides an item it could not ask about, and keeps it for the next time', async () => {
    await send('find/opened', { row: row(1, 'note', 'Note'), q: '', rankedCount: 0 })
    failing = true
    const reply = await send<EntityRow[]>('find/recents')
    expect(reply.data).toEqual([])
    expect(fake.local.peek()[`recents:${WS}`]).toEqual([{ kind: 'note', id: id(1) }])
  })

  it('keeps the pin as a kind and an id, shows it under its current title, and drops it once gone', async () => {
    await send('pin/set', { row: row(1, 'note', 'Pinned title') })
    expect(fake.local.peek()[`pin:${WS}`]).toEqual({ kind: 'note', id: id(1) })

    live.set(id(1), { kind: 'note', title: 'Current title' })
    const shown = await send<EntityRow | null>('pin/get')
    expect(shown.data?.title).toBe('Current title')

    live.delete(id(1))
    const gone = await send<EntityRow | null>('pin/get')
    expect(gone.data).toBeNull()
    expect(fake.local.peek()[`pin:${WS}`]).toBeUndefined()
  })
})
