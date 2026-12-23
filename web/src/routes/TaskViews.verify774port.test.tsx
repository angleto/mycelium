// Independent verification of task 774fed68 after the port to 2.6: the views
// of the tasks with what 2.6 added to them (waits, snippets, the ended-waits
// list, the client that clones each request) when the network goes down, for
// every request at once, before the first load and after it.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { clearSession, setSession } from '../auth/session'
import i18n from '../i18n'

const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<(...args: unknown[]) => Promise<Response>>()
  globalThis.fetch = fn as unknown as typeof globalThis.fetch
  return fn
})
;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true
vi.setConfig({ testTimeout: 30_000 })
const { TasksRoute } = await import('./TasksRoute')
const { TaskDetailRoute } = await import('./TaskDetailRoute')

const ID = '7b2ea76f-a08e-460c-854f-1ec265aceaec'
const S = (id: string, name: string, ord: number, extra = {}) => ({
  id, name, ord, is_initial: ord === 0, is_terminal: false, is_hidden: false, ...extra,
})
const STATES = [
  S('s-todo', 'todo', 0),
  S('s-doing', 'doing', 1),
  S('s-drop', 'dropped', 2, { is_terminal: true, closes_work: true, close_evidence: 'person_decision' }),
  S('s-far', 'far', 3),
]
const HOLD = {
  id: 'dep-1', type: 'FS', reason: 'first', predecessor_id: 'p', predecessor_title: 'First',
  successor_id: ID, successor_title: 'Held', holding: true, other_holds: 0, set_by: 'x',
  created_at: '2026-12-01T00:00:00Z',
}
const TASK = {
  id: ID, title: 'Held', description: null, state: 'todo', state_id: 's-todo', version: 4,
  tags: [], checklist: [], importance: 2, urgency: 2, priority: 4, held_back_by: [HOLD],
  created_at: '2026-12-01T00:00:00Z', updated_at: '2026-12-01T00:00:00Z',
}
let down = false
const posts: { path: string; body: unknown }[] = []
function answer() {
  fetchMock.mockImplementation(async (input: unknown) => {
    const req =
      typeof input === 'string' ? new Request(new URL(input, 'http://t')) : (input as Request)
    const path = new URL(req.url, 'http://t').pathname.replace(/^\/api/, '')
    if (req.method !== 'GET') posts.push({ path, body: await req.clone().json().catch(() => null) })
    if (down) throw new TypeError(`Failed to fetch ${path}`)
    const body: Record<string, unknown> = {
      '/tasks': [TASK],
      [`/tasks/${ID}`]: TASK,
      '/workspaces/me': { id: 'ws-1', name: 'W', settings: {} },
      [`/garden/classify/${ID}`]: { tags: [], links: [], maturity: null, signals_used: [] },
      '/tasks/escalations': {
        task_id: ID, waiting: false, escalations: [], failures: 0, threshold: 3,
        budget: { tokens: null, credits: null, seconds: null },
        spent: {
          tokens: 0,
          credits: '0',
          seconds: 0,
          possessions: 0,
          held: false,
          tokens_undeclared: 0,
          credits_undeclared: 0,
        },
        budget_check: { tokens: null, credits: null, seconds: null },
      },
      '/tasks/decisions': { decisions: [] },
      '/dependencies/ended': { items: [], next_cursor: null },
      '/workflows': [{ id: 'wf', name: 'D', is_default: true }],
      '/workflows/wf/states': STATES,
      '/workflows/wf/transitions': [
        { from_state_id: 's-todo', to_state_id: 's-doing' },
        { from_state_id: 's-todo', to_state_id: 's-drop' },
      ],
      '/tasks/waiting-for-person': { tasks: [], total: 0 },
      '/sessions': { sessions: [] },
      '/activity/watermark': {},
    }
    return new Response(JSON.stringify(body[path] ?? []), {
      status: 200, headers: { 'content-type': 'application/json' },
    })
  })
}
type L = (r: unknown) => void
const proc = (globalThis as unknown as { process: { on: (e: string, f: L) => void; off: (e: string, f: L) => void } }).process
const unhandled: unknown[] = []
const onU: L = (r) => unhandled.push(String((r as Error)?.stack ?? r))
let host: HTMLDivElement
let root: Root
async function flush(n = 10) {
  for (let i = 0; i < n; i++) await act(async () => { await new Promise((r) => setTimeout(r, 5)) })
}
const show = async (what: 'list' | 'kanban' | 'page') => {
  localStorage.setItem('mycelium.tasks.view', what)
  await act(async () => root.render(
    <MemoryRouter>{what === 'page' ? <TaskDetailRoute id={ID} onLeave={() => undefined} /> : <TasksRoute />}</MemoryRouter>,
  ))
  await flush()
}
const sel = () => host.querySelector('.statemove select') as HTMLSelectElement
beforeEach(async () => {
  await i18n.changeLanguage('en')
  setSession({ token: 't', workspaceId: 'ws-1' })
  down = false; posts.length = 0; unhandled.length = 0
  answer()
  host = document.body.appendChild(document.createElement('div'))
  root = createRoot(host)
  proc.on('unhandledRejection', onU)
})
afterEach(async () => {
  act(() => root.unmount()); host.remove(); clearSession()
  await new Promise((r) => setTimeout(r, 5))
  proc.off('unhandledRejection', onU)
})

describe.each(['list', 'kanban', 'page'] as const)('%s', (view) => {
  it('opened with the network down says so, and nothing escapes', async () => {
    down = true
    await show(view)
    expect(host.querySelector('.err')?.textContent ?? '').not.toBe('')
    // Two panels beside the list reject into the console when they are read
    // with the network down, on 2.6 before this work too: the tasks waiting
    // for a person, and the pins (which reads /tasks itself).
    const known = /waiting-for-person|api\/pins\.ts/
    expect(unhandled.filter((u) => !known.test(String(u)))).toEqual([])
  })
  it('a move after the network drops goes back to the true state, says why', async () => {
    await show(view)
    const s = sel()
    expect([...s.options].map((o) => o.text)).toEqual(['todo', 'doing', 'dropped'])
    // what 2.6 added is still drawn
    expect(host.innerHTML).toMatch(/waitbadge|waitnotice|First/i)
    down = true
    await act(async () => {
      s.value = 's-doing'
      s.dispatchEvent(new Event('change', { bubbles: true }))
    })
    await flush()
    expect(posts.filter((x) => x.path.endsWith('/state'))).toHaveLength(1)
    expect(sel().value).toBe('s-todo')
    expect(sel().disabled).toBe(false)
    expect(host.querySelector('.statemove__err.err')?.textContent).toBe(i18n.t('taskMove.unreached'))
    expect(unhandled).toEqual([])
    down = false
    await act(async () => {
      sel().value = 's-doing'
      sel().dispatchEvent(new Event('change', { bubbles: true }))
    })
    await flush()
    expect(host.querySelector('.statemove__err.err')).toBeNull()
  })
  it('deciding and closing with the network down keeps the page usable', async () => {
    await show(view)
    await act(async () => {
      sel().value = 's-drop'
      sel().dispatchEvent(new Event('change', { bubbles: true }))
    })
    await flush()
    const ta = host.querySelector('.statemove__reason textarea') as HTMLTextAreaElement
    down = true
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(ta, 'no')
      ta.dispatchEvent(new Event('input', { bubbles: true }))
    })
    const b = [...host.querySelectorAll('.statemove__evidence button')].find((x) => /decide/i.test(x.textContent!)) as HTMLButtonElement
    await act(async () => b.click())
    await flush()
    expect(posts.at(-1)).toMatchObject({
      path: '/tasks/decisions/close',
      body: { kind: 'wontfix', reason: 'no', closes: [{ task_id: ID, expected_version: 4, state_id: 's-drop' }] },
    })
    expect(sel().value).toBe('s-todo')
    expect(host.querySelector('.statemove__err.err')?.textContent).toBe(i18n.t('taskMove.unreached'))
    expect(unhandled).toEqual([])
  })
})
