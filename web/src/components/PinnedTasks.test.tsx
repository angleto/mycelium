import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { PinnedTasks } from './PinnedTasks'
import { RecentTasks } from './RecentTasks'
import { resetPinsForTest } from '../api/pins'
import { api, workspaceHeader } from '../api/client'
import { clearSession, setSession } from '../auth/session'
import { pinnedScopeCases, type ScopeTag } from './pinnedScope.cases'
import '../i18n'

// What the pinned list promises (migration 0027), against a double of the
// API that keeps its own set of pins, so a press is answered the way the
// server answers it:
// - nothing at all is drawn while nothing is pinned;
// - pins come back newest first, and a closed task is listed like any other;
// - the pin control on a row of this list takes the task off it, and says
//   so to the server.

// Installed before the imports run: openapi-fetch reads `globalThis.fetch`
// when the client module is created.
const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<(...args: unknown[]) => Promise<Response>>()
  globalThis.fetch = fn as unknown as typeof globalThis.fetch
  return fn
})

type T = { id: string; title: string; state: string; tags?: ScopeTag[] }
const TASKS: Record<string, T> = {
  a: { id: '00000000-0000-4000-8000-00000000000a', title: 'Aperto', state: 'todo' },
  b: { id: '00000000-0000-4000-8000-00000000000b', title: 'Chiuso', state: 'done' },
}

let pins: string[] = []
// Tasks a test adds beside the two above (the breadth cases).
let seeded: T[] = []
const known = (id: string) => [...Object.values(TASKS), ...seeded].find((t) => t.id === id)!
let binned: string[] = []
const calls: string[] = []

function row(t: T) {
  return {
    ...t,
    state_id: 's',
    version: 1,
    priority: 1,
    importance: 1,
    urgency: 1,
    tags: t.tags ?? [],
    created_at: '2026-11-01T00:00:00Z',
    updated_at: '2026-11-01T00:00:00Z',
  }
}

function json(body: unknown): Promise<Response> {
  return Promise.resolve(
    new Response(JSON.stringify(body), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }),
  )
}

function answer(): void {
  fetchMock.mockImplementation(async (input: unknown) => {
    const req = input as Request
    const url = new URL(req.url, 'http://t')
    const path = url.pathname.replace(/^\/api/, '')
    calls.push(`${req.method} ${path}${url.search}`)
    if (req.method === 'GET' && path === '/tasks') {
      // A task in the bin is not in the pinned list, as on the server.
      return json(
        pins
          .filter((id) => !binned.includes(id))
          .map((id) => row(known(id))),
      )
    }
    const life = /^\/tasks\/([^/]+)\/(delete|restore)$/.exec(path)
    if (life) {
      if (life[2] === 'delete') binned = [...binned, life[1]]
      else binned = binned.filter((x) => x !== life[1])
      return json({ version: 2 })
    }
    const { task_id } = (await req.json()) as { task_id: string }
    if (path === '/tasks/pin') pins = [task_id, ...pins.filter((x) => x !== task_id)]
    if (path === '/tasks/unpin') pins = pins.filter((x) => x !== task_id)
    return json({ task_id, pinned: path === '/tasks/pin' })
  })
}

let host: HTMLDivElement
let root: Root

async function mount(withRecent: T[] = []): Promise<void> {
  await act(async () => {
    root.render(
      <MemoryRouter>
        <PinnedTasks tasks={[]} />
        {withRecent.length > 0 && <RecentTasks
            tasks={
              // The same partial rows the API double answers with: the list
              // reads only the fields they carry.
              withRecent.map(row) as unknown as Parameters<typeof RecentTasks>[0]['tasks']
            }
          />}
      </MemoryRouter>,
    )
  })
  // Let the store's first read land.
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0))
  })
}

function titles(): string[] {
  return [...host.querySelectorAll('.pinnedwidget .recentrow__title')].map(
    (e) => e.textContent ?? '',
  )
}

beforeEach(() => {
  setSession({ token: 't', workspaceId: '00000000-0000-4000-8000-000000000001' })
  resetPinsForTest()
  pins = []
  seeded = []
  binned = []
  calls.length = 0
  answer()
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
  fetchMock.mockReset()
  clearSession()
})

describe('PinnedTasks', () => {
  it('draws nothing at all while nothing is pinned', async () => {
    await mount()
    expect(host.querySelector('.pinnedwidget')).toBeNull()
    expect(calls).toContain('GET /tasks?pinned=true')
  })

  it('lists the pins newest first, a closed task like any other', async () => {
    pins = [TASKS.b.id, TASKS.a.id]
    await mount()
    expect(titles()).toEqual(['Chiuso', 'Aperto'])
    const pressed = [...host.querySelectorAll('.pinnedwidget .pinbtn')].map((b) =>
      b.getAttribute('aria-pressed'),
    )
    expect(pressed).toEqual(['true', 'true'])
  })

  it('unpins from its own row, and the list goes when the last pin does', async () => {
    pins = [TASKS.b.id]
    await mount()
    expect(titles()).toEqual(['Chiuso'])
    const btn = host.querySelector<HTMLButtonElement>('.pinnedwidget .pinbtn')!
    await act(async () => {
      btn.click()
      await new Promise((r) => setTimeout(r, 0))
    })
    expect(calls).toContain('POST /tasks/unpin')
    expect(pins).toEqual([])
    expect(host.querySelector('.pinnedwidget')).toBeNull()
  })

  it('keeps a pinned task out of the recent ones, and gives it back on unpin', async () => {
    localStorage.clear()
    pins = [TASKS.a.id]
    await mount([TASKS.a, TASKS.b])
    await act(async () => {
      host.querySelector<HTMLButtonElement>('.recentwidget__toggle')!.click()
    })
    const recent = () =>
      [...host.querySelectorAll('.recentwidget:not(.pinnedwidget) .recentrow__title')].map((e) => e.textContent)
    expect(titles()).toEqual(['Aperto'])
    expect(recent()).toEqual(['Chiuso'])
    await act(async () => {
      host.querySelector<HTMLButtonElement>('.pinnedwidget .pinbtn')!.click()
      await new Promise((r) => setTimeout(r, 0))
    })
    expect(host.querySelector('.pinnedwidget')).toBeNull()
    expect([...recent()].sort()).toEqual(['Aperto', 'Chiuso'])
  })

  it('drops a task put in the bin from another screen, and takes it back on restore', async () => {
    pins = [TASKS.a.id, TASKS.b.id]
    await mount()
    expect(titles()).toEqual(['Aperto', 'Chiuso'])
    // The delete the board or a task page makes: nothing here asks the pin
    // store to re-read.
    await act(async () => {
      await api.POST('/tasks/{task_id}/delete', {
        params: { header: workspaceHeader(), path: { task_id: TASKS.a.id } },
        body: { expected_version: 1 },
      })
      await new Promise((r) => setTimeout(r, 0))
    })
    expect(titles()).toEqual(['Chiuso'])
    await act(async () => {
      await api.POST('/tasks/{task_id}/restore', {
        params: { header: workspaceHeader(), path: { task_id: TASKS.a.id } },
        body: { expected_version: 2 },
      })
      await new Promise((r) => setTimeout(r, 0))
    })
    expect(titles()).toEqual(['Aperto', 'Chiuso'])
  })
})

describe('PinnedTasks', () => {
  pinnedScopeCases({
    render: (fresh) => (
      <PinnedTasks
        tasks={
          fresh.map((f) => row({ ...f, state: 'todo' })) as unknown as Parameters<
            typeof PinnedTasks
          >[0]['tasks']
        }
      />
    ),
    seed: (items) => {
      seeded = items.map((x) => ({ ...x, state: 'todo' }))
      pins = items.map((x) => x.id)
    },
  })
})
