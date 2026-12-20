import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { ConnectionsPanel } from './ConnectionsPanel'
import { clearSession, setSession } from '../auth/session'
import i18n from '../i18n'

// What the connections panel promises (ADR-0077), against a double of the
// API: every connection grouped by meaning with its direction in words; a
// row that can be removed has Disconnect, a mention and a promotion say why
// they cannot; Connect offers only the relations the server lists, and sends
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

beforeEach(async () => {
  await i18n.changeLanguage('it')
  setSession({ token: 't', workspaceId: '00000000-0000-4000-8000-0000000000aa' })
  writes.length = 0
  fetchMock.mockImplementation(async (input: unknown) => {
    const req = input as Request
    const path = new URL(req.url, 'http://t').pathname.replace(/^\/api/, '')
    if (req.method === 'GET' && path === '/connections') return json({ items: ITEMS, choices: CHOICES })
    if (req.method === 'GET' && path === '/tasks') {
      return json([
        { id: id(9), title: 'Deploy', state_id: null, tags: [], is_archived: false },
      ])
    }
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

describe('ConnectionsPanel', () => {
  it('groups by meaning, says the direction, and offers Disconnect only where it works', async () => {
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
    const heads = [...host.querySelectorAll('.connections__grouphead')].map((h) => h.textContent)
    expect(heads).toEqual([
      i18n.t('itemConnections.group.subtask_of.out'),
      i18n.t('itemConnections.group.depends_on.out'),
      i18n.t('itemConnections.group.mentions.in'),
    ])
    expect(host.textContent).toContain(i18n.t('itemConnections.depType.FS'))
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
    expect(host.textContent).toContain(i18n.t('itemConnections.fixed.mentions'))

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
