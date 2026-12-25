import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { ConnectionsPanel } from './ConnectionsPanel'
import { clearSession, setSession } from '../auth/session'
import i18n from '../i18n'
import type { components } from '../shared'

// What the connections panel promises (ADR-0077), against a double of the
// API: every row says its relation, with its direction in words; an item is
// one row per typed connection, and a mention of it is a mark there; a row
// that can be removed has Disconnect, a promotion says why it cannot, and
// the mentions say it once for all of them; Connect offers only the relations the server lists, and sends
// the relation, the direction and the other item; a dependency also sends
// its type and wait, and a dependency that still holds the task back says so.

const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<(...args: unknown[]) => Promise<Response>>()
  globalThis.fetch = fn as unknown as typeof globalThis.fetch
  return fn
})

const id = (n: number) => `00000000-0000-4000-8000-0000000000${String(n).padStart(2, '0')}`
const ME = id(1)
const writes: { path: string; body: Record<string, unknown> }[] = []

function json(body: unknown): Promise<Response> {
  return Promise.resolve(
    new Response(JSON.stringify(body), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }),
  )
}

const ITEMS = [
  {
    handle: 'parent:x',
    relation: 'subtask_of',
    direction: 'out',
    other_kind: 'task',
    other_id: id(2),
    other_title: 'Release',
    removable: true,
  },
  {
    handle: 'dep:y',
    relation: 'depends_on',
    direction: 'out',
    other_kind: 'task',
    other_id: id(3),
    other_title: 'Build',
    removable: true,
    wait: {
      id: id(7),
      predecessor_id: id(3),
      predecessor_title: 'Build',
      predecessor_state: 'todo',
      successor_id: ME,
      successor_title: 'Ship',
      successor_state: 'todo',
      type: 'FS',
      lag_working_minutes: 30,
      version: 1,
      reason: 'there is nothing to ship before',
      set_by: 'ada',
      set_by_agent: false,
      set_at: '2026-12-19T10:00:00Z',
      holding: true,
      other_holds: 0,
    },
  },
  {
    handle: 'mention:in:note:z',
    relation: 'mentions',
    direction: 'in',
    other_kind: 'note',
    other_id: id(4),
    other_title: 'Diario',
    removable: false,
  },
]
const CHOICES = [
  { relation: 'related', direction: 'none', other_kind: 'task' },
  { relation: 'subtask_of', direction: 'in', other_kind: 'task' },
  { relation: 'depends_on', direction: 'out', other_kind: 'task' },
]

const task = (n: number, title: string) => ({
  id: id(n),
  title,
  state_id: null,
  tags: [],
  is_archived: false,
})
let listed: object[] = ITEMS
let taskRows: object[] = []

beforeEach(async () => {
  listed = ITEMS
  taskRows = [task(9, 'Deploy')]
  await i18n.changeLanguage('it')
  setSession({ token: 't', workspaceId: '00000000-0000-4000-8000-0000000000aa' })
  writes.length = 0
  fetchMock.mockImplementation(async (input: unknown) => {
    const req = input as Request
    const path = new URL(req.url, 'http://t').pathname.replace(/^\/api/, '')
    if (req.method === 'GET' && path === '/connections') return json({ items: listed, choices: CHOICES })
    if (req.method === 'GET' && path === '/tasks') return json(taskRows)
    if (req.method === 'GET') return json([])
    writes.push({ path, body: (await req.json()) as Record<string, unknown> })
    return json({ done: true })
  })
})

afterEach(() => {
  clearSession()
  fetchMock.mockReset()
})

async function settle(): Promise<void> {
  for (let i = 0; i < 4; i++) await act(async () => new Promise((r) => setTimeout(r, 0)))
}

/** The relation each row says, in the order of the rows. */
function relations(host: HTMLElement): (string | null)[] {
  return [...host.querySelectorAll('.connections__row')].map(
    (r) => r.querySelector('.connections__relation')?.textContent ?? null,
  )
}

/** Every relation a page can be sent, by the kind of item it is about. Keyed
 *  by the API's own type, so a relation added there does not compile until
 *  its words are listed here. A mention both ways is the panel's own merge. */
type Relation = components['schemas']['Relation']
const SAID: Record<Relation, { note: string[]; task: string[] }> = {
  related: { note: ['none'], task: ['none'] },
  works_on: { note: ['in'], task: ['out'] },
  derives_from: { note: ['out', 'in'], task: ['out'] },
  promoted_to: { note: ['out'], task: ['in'] },
  result_of: { note: ['out'], task: ['in'] },
  supersedes: { note: ['out', 'in'], task: [] },
  contradicts: { note: ['out', 'in'], task: [] },
  subtask_of: { note: [], task: ['out', 'in'] },
  depends_on: { note: [], task: ['out', 'in'] },
  mentions: { note: ['out', 'in', 'both'], task: ['out', 'in', 'both'] },
}

describe('ConnectionsPanel', () => {
  // Observed failing on 062028bc, before the relation moved onto the row:
  // no row had one, and the items named twice were two rows each.
  it('shows an item once per typed connection, with its mention as a mark', async () => {
    const row = (relation: string, direction: string, n: number, title: string) => ({
      handle: `${relation}:${direction}:${n}`,
      relation,
      direction,
      other_kind: 'task',
      other_id: id(n),
      other_title: title,
      removable: relation !== 'mentions',
    })
    listed = [
      row('related', 'none', 20, 'Twice typed'),
      row('subtask_of', 'out', 20, 'Twice typed'),
      row('mentions', 'in', 21, 'Mutual'),
      row('mentions', 'in', 22, 'One way'),
      row('mentions', 'out', 20, 'Twice typed'),
      row('mentions', 'out', 21, 'Mutual'),
    ]
    taskRows = [task(20, 'Twice typed'), task(21, 'Mutual'), task(22, 'One way')]
    const host = document.createElement('div')
    document.body.appendChild(host)
    const root: Root = createRoot(host)
    await act(async () =>
      root.render(
        <MemoryRouter>
          <ConnectionsPanel kind="task" id={ME} />
        </MemoryRouter>,
      ),
    )
    await settle()
    const said = (key: string) => i18n.t(`itemConnections.relation.task.${key}`)
    expect(relations(host)).toEqual([
      said('related.none'),
      said('subtask_of.out'),
      said('mentions.both'),
      said('mentions.in'),
    ])
    const rows = [...host.querySelectorAll('.connections__row')].map((r) => r.textContent)
    const mark = i18n.t('itemConnections.alsoMentioned.out')
    expect(rows.map((r) => r?.includes(mark))).toEqual([true, false, false, false])

    // What only a text names can still be connected; what this relation
    // already connects cannot be picked again.
    const select = host.querySelector<HTMLSelectElement>('.connections__add select')!
    await act(async () => {
      select.value = 'related:none:task'
      select.dispatchEvent(new Event('change', { bubbles: true }))
    })
    await settle()
    const offered = [...host.querySelectorAll('.taskpicklist__item')].map((o) => o.textContent)
    expect(offered.some((o) => o?.includes('One way'))).toBe(true)
    expect(offered.some((o) => o?.includes('Twice typed'))).toBe(false)
    act(() => root.unmount())
    host.remove()
  })

  it.each(['en', 'it'])('has words in %s for every relation the server can send', (lng) => {
    const missing = Object.entries(SAID).flatMap(([relation, kinds]) =>
      (['note', 'task'] as const).flatMap((kind) =>
        kinds[kind]
          .map((way) => `itemConnections.relation.${kind}.${relation}.${way}`)
          .filter((key) => !i18n.exists(key, { lng, fallbackLng: [] })),
      ),
    )
    expect(missing).toEqual([])
  })

  // Seen failing on 983e654b: both directions said "until it finishes", which
  // under "Waited for by Ship" reads as Ship, and the task that has to finish
  // is the one the page is on (task e348127a).
  it.each([
    ['en', 'Waits for', 'this task waits until the other one finishes'],
    ['en', 'Waited for by', 'the other task waits until this one finishes'],
    ['it', 'Aspetta', 'questo task aspetta che l’altro finisca'],
    ['it', 'Aspettato da', 'l’altro task aspetta che questo finisca'],
  ])('the line of a wait says who has to finish: %s, %s', async (lng, relation, says) => {
    await i18n.changeLanguage(lng)
    const wait = ITEMS.find((i) => i.relation === 'depends_on')!
    listed = [wait, { ...wait, handle: 'dep:in', direction: 'in', other_id: id(4) }]
    const host = document.createElement('div')
    document.body.appendChild(host)
    const root: Root = createRoot(host)
    await act(async () =>
      root.render(
        <MemoryRouter>
          <ConnectionsPanel kind="task" id={ME} />
        </MemoryRouter>,
      ),
    )
    await settle()
    const row = [...host.querySelectorAll('li')].find(
      (li) => li.querySelector('.connections__relation')?.textContent === relation,
    )
    expect(row?.textContent).toContain(says)
    act(() => root.unmount())
    host.remove()
  })

  it('says the relation on every row, and offers Disconnect only where it works', async () => {
    const host = document.createElement('div')
    document.body.appendChild(host)
    const root: Root = createRoot(host)
    await act(async () =>
      root.render(
        <MemoryRouter>
          <ConnectionsPanel kind="task" id={ME} />
        </MemoryRouter>,
      ),
    )
    await settle()
    expect(relations(host)).toEqual([
      i18n.t('itemConnections.relation.task.subtask_of.out'),
      i18n.t('itemConnections.relation.task.depends_on.out'),
      i18n.t('itemConnections.relation.task.mentions.in'),
    ])
    expect(host.textContent).toContain(i18n.t('itemConnections.depType.out.FS'))
    expect(host.textContent).toContain(i18n.t('itemConnections.lag', { minutes: 30 }))
    // The server says the dependency still holds this task back.
    expect(host.textContent).toContain(i18n.t('itemConnections.holding.out'))
    expect(host.textContent).not.toContain(i18n.t('itemConnections.holding.in'))
    const disconnects = [...host.querySelectorAll('button')].filter(
      (b) => b.textContent === i18n.t('itemConnections.disconnect'),
    )
    // A wait is ended by its own gesture, which names both tasks first.
    expect(disconnects).toHaveLength(1)
    expect(host.textContent).toContain('there is nothing to ship before')
    expect(host.textContent).toContain(i18n.t('itemConnections.mentionsHint'))

    await act(async () => disconnects[0].click())
    await settle()
    expect(writes[0]).toEqual({
      path: '/connections/disconnect',
      body: { this_kind: 'task', this_id: ME, handle: 'parent:x', that_kind: 'task' },
    })

    const select = host.querySelector<HTMLSelectElement>('.connections__add select')!
    const options = [...select.options].map((o) => o.textContent)
    expect(options.slice(1)).toEqual([
      i18n.t('itemConnections.choice.task.related.none.task'),
      i18n.t('itemConnections.choice.task.subtask_of.in.task'),
      i18n.t('itemConnections.choice.task.depends_on.out.task'),
    ])
    await act(async () => {
      select.value = 'depends_on:out:task'
      select.dispatchEvent(new Event('change', { bubbles: true }))
    })
    await settle()
    expect(host.textContent).toContain(i18n.t('itemConnections.depTypeLabel'))
    // Only the two that keep a task from starting are offered to a person.
    const types = host.querySelectorAll<HTMLSelectElement>('.connections__add select')[1]
    expect([...types.options].map((o) => o.value)).toEqual(['FS', 'SS'])
    // Picking the task does not connect it until the reason is written.
    const add = () =>
      [...host.querySelectorAll('button')].find((b) => b.textContent === i18n.t('waits.add'))!
    await act(async () => host.querySelector<HTMLElement>('.taskpicklist__item')!.click())
    expect(add().disabled).toBe(true)
    const why = host.querySelector<HTMLInputElement>('.connections__reason input')!
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(why, 'it reads it')
      why.dispatchEvent(new Event('input', { bubbles: true }))
    })
    expect(writes).toHaveLength(1)
    await act(async () => add().click())
    await settle()
    expect(writes[1]).toMatchObject({
      path: '/connections/connect',
      body: { relation: 'depends_on', dependency_type: 'FS', that_id: id(9), reason: 'it reads it' },
    })
    act(() => root.unmount())
    host.remove()
  })

  it('reads again when the page says so, tells the page what it changed, and ends a wait through it', async () => {
    const host = document.createElement('div')
    document.body.appendChild(host)
    const root: Root = createRoot(host)
    const changed = vi.fn()
    const endWait = vi.fn()
    const show = async (readAgain: number) => {
      await act(async () =>
        root.render(
          <MemoryRouter>
            <ConnectionsPanel
              kind="task"
              id={ME}
              readAgain={readAgain}
              onChanged={changed}
              endWait={endWait}
            />
          </MemoryRouter>,
        ),
      )
      await settle()
    }
    const reads = () =>
      fetchMock.mock.calls.filter(([r]) => {
        const req = r as Request
        return req.method === 'GET' && req.url.includes('/connections')
      }).length
    await show(0)
    const before = reads()
    await show(0)
    expect(reads()).toBe(before)
    await show(1)
    expect(reads()).toBe(before + 1)

    const press = (name: string) =>
      [...host.querySelectorAll('button')].find((b) => b.textContent === name)!
    await act(async () => press(i18n.t('waits.end')).click())
    expect(endWait).toHaveBeenCalledWith(expect.objectContaining({ id: id(7), successor_title: 'Ship' }))
    expect(changed).not.toHaveBeenCalled()
    await act(async () => press(i18n.t('itemConnections.disconnect')).click())
    await settle()
    expect(changed).toHaveBeenCalledTimes(1)
    act(() => root.unmount())
    host.remove()
  })
})
