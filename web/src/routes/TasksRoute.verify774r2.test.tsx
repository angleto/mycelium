// Independent verification of task 774fed68, round 2 (attack b): the list's
// bulk move and bulk decide-and-close, mounted for real against a double of
// fetch (so openapi-fetch parses the answers as in the browser). The route
// had no harness of its own; this is the minimal one.
//
// Mixed outcomes across N tasks: each failed task must be recorded as
// refused, the others moved, the loop must complete and report, and no
// rejection may escape.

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
vi.setConfig({ testTimeout: 30_000 })

const { TasksRoute } = await import('./TasksRoute')

const st = (id: string, name: string, ord: number, extra: Record<string, unknown> = {}) => ({
  id,
  name,
  ord,
  is_initial: ord === 0,
  is_terminal: false,
  ...extra,
})
const STATES = [
  st('s-todo', 'todo', 0),
  st('s-doing', 'doing', 1),
  st('s-drop', 'dropped', 2, { is_terminal: true, closes_work: true, close_evidence: 'person_decision' }),
]
const EDGES = [
  { from_state_id: 's-todo', to_state_id: 's-doing' },
  { from_state_id: 's-todo', to_state_id: 's-drop' },
]
const task = (id: string, title: string) => ({
  id,
  title,
  description: null,
  state: 'todo',
  state_id: 's-todo',
  version: 1,
  tags: [],
  checklist: [],
  importance: 2,
  urgency: 2,
  priority: 4,
  created_at: '2026-12-01T00:00:00Z',
  updated_at: '2026-12-01T00:00:00Z',
})
const TASKS = [
  task('t-a', 'TASK-A'),
  task('t-b', 'TASK-B'),
  task('t-c', 'TASK-C'),
  task('t-d', 'TASK-D'),
  task('t-e', 'TASK-E'),
]

// What a move of each task meets.
type Answer = 'ok' | 'throw' | 'empty502' | 'refuse409'
let moveAnswer: Record<string, Answer> = {}
let networkDown = false
let decideAnswer: Answer = 'ok'
const statePosts: string[] = []

const json = (b: unknown, status = 200) =>
  new Response(JSON.stringify(b), { status, headers: { 'Content-Type': 'application/json' } })

function answerAll(): void {
  fetchMock.mockImplementation(async (input: unknown) => {
    const req = input as Request
    const path = new URL(req.url, 'http://t').pathname.replace(/^\/api/, '')
    const m = path.match(/^\/tasks\/([^/]+)\/state$/)
    if (req.method === 'POST' && m) {
      statePosts.push(m[1])
      const a = networkDown ? 'throw' : (moveAnswer[m[1]] ?? 'ok')
      if (a === 'throw') throw new TypeError('Failed to fetch')
      if (a === 'empty502') return new Response('', { status: 502 })
      if (a === 'refuse409')
        return json({ code: 'concurrency.stale_version', detail: 'stale' }, 409)
      return json({ ...TASKS.find((t) => t.id === m[1]), state_id: 's-doing', state: 'doing', version: 2 })
    }
    if (req.method === 'POST' && path === '/tasks/decisions/close') {
      const a = networkDown ? 'throw' : decideAnswer
      if (a === 'throw') throw new TypeError('Failed to fetch')
      if (a === 'empty502') return new Response('', { status: 502 })
      return json({ decision: { id: 'd' }, tasks: [] })
    }
    if (networkDown) throw new TypeError('Failed to fetch')
    if (path === '/tasks') return json(TASKS)
    if (path === '/workflows') return json([{ id: 'wf', name: 'Default', is_default: true }])
    if (path === '/workflows/wf/states') return json(STATES)
    if (path === '/workflows/wf/transitions') return json(EDGES)
    if (path === '/workspaces/me') return json({ id: 'ws-1', name: 'W', settings: {} })
    if (path === '/tasks/decisions') return json({ decisions: [] })
    if (path === '/tasks/waiting-for-person') return json({ tasks: [], total: 0 })
    if (path === '/sessions') return json({ sessions: [] })
    if (path === '/activity/watermark') return json({})
    return json([])
  })
}

let host: HTMLDivElement
let root: Root
// Node's process, typed here: the web tsconfig carries no Node types.
type Listener = (r: unknown) => void
const proc = (
  globalThis as unknown as {
    process: { on: (e: string, f: Listener) => void; off: (e: string, f: Listener) => void }
  }
).process
const unhandled: unknown[] = []
const onUnhandled = (r: unknown) => unhandled.push(r)

beforeEach(async () => {
  await i18n.changeLanguage('en')
  localStorage.setItem('mycelium.tasks.view', 'list')
  setSession({ token: 't', workspaceId: 'ws-1' })
  moveAnswer = {}
  networkDown = false
  decideAnswer = 'ok'
  statePosts.length = 0
  unhandled.length = 0
  answerAll()
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
  proc.on('unhandledRejection', onUnhandled)
})
afterEach(() => {
  act(() => root.unmount())
  host.remove()
  clearSession()
  proc.off('unhandledRejection', onUnhandled)
})

async function flush(n = 6) {
  for (let i = 0; i < n; i++) {
    await act(async () => {
      await new Promise((r) => setTimeout(r, 5))
    })
  }
}

async function mount() {
  act(() =>
    root.render(
      <MemoryRouter initialEntries={['/tasks']}>
        <TasksRoute />
      </MemoryRouter>,
    ),
  )
  await flush(10)
}

async function selectAllAndPick(stateId: string) {
  const boxes = [...host.querySelectorAll<HTMLInputElement>('input.taskrow__sel')]
  expect(boxes).toHaveLength(TASKS.length)
  for (const b of boxes) {
    await act(async () => b.click())
  }
  const bulk = host.querySelector<HTMLSelectElement>(
    `select[aria-label="${i18n.t('tasks.bulkState')}"]`,
  )!
  await act(async () => {
    bulk.value = stateId
    bulk.dispatchEvent(new Event('change', { bubbles: true }))
  })
}
const refusals = () =>
  [...host.querySelectorAll('#tasks-bulk-refusals li')].map((li) => li.textContent ?? '')
const applyButton = (label: string) =>
  [...host.querySelectorAll('button')].find((b) => b.textContent === label)!

describe('r2 b: TasksRoute bulk move, mixed outcomes', () => {
  it('records each failed task as refused, moves the others, completes and reports', async () => {
    moveAnswer = { 't-b': 'throw', 't-c': 'empty502', 't-d': 'refuse409' }
    await mount()
    await selectAllAndPick('s-doing')
    await act(async () => applyButton(i18n.t('tasks.bulkApply')).click())
    await flush()
    expect(statePosts).toEqual(['t-a', 't-b', 't-c', 't-d', 't-e'])
    const r = refusals()
    expect(r.some((x) => x.startsWith('TASK-B:'))).toBe(true)
    expect(r.some((x) => x.startsWith('TASK-D:'))).toBe(true)
    expect(r.some((x) => x.startsWith('TASK-C:'))).toBe(true) // 502, empty body
    expect(host.textContent).toContain(i18n.t('tasks.bulkResult', { applied: 2, skipped: 3 }))
    expect(unhandled).toEqual([])
  })

  it('network down for the whole loop: every task refused, loop completes, reported, nothing escapes', async () => {
    await mount()
    await selectAllAndPick('s-doing')
    networkDown = true
    await act(async () => applyButton(i18n.t('tasks.bulkApply')).click())
    await flush()
    expect(statePosts).toHaveLength(5)
    expect(refusals()).toHaveLength(5)
    expect(host.textContent).toContain(i18n.t('tasks.bulkResult', { applied: 0, skipped: 5 }))
    expect(unhandled).toEqual([])
  })
})

describe('r2 b: TasksRoute bulk decide-and-close', () => {
  async function decide() {
    await mount()
    await selectAllAndPick('s-drop')
    const reason = host.querySelector<HTMLInputElement>(
      `input[aria-label="${i18n.t('taskMove.decideReason')}"]`,
    )!
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
      setter.call(reason, 'nobody needs these')
      reason.dispatchEvent(new Event('input', { bubbles: true }))
    })
  }

  it('network down: refused beside the controls, nothing escapes', async () => {
    await decide()
    networkDown = true
    await act(async () =>
      applyButton(i18n.t('taskMove.decideAndClose', { state: 'dropped' })).click(),
    )
    await flush()
    expect(refusals()).toHaveLength(1)
    expect(refusals()[0]).toContain(i18n.t('taskMove.unreached'))
    expect(unhandled).toEqual([])
  })

  it('a 502 with an empty body is a refusal, not "5 updated"', async () => {
    await decide()
    decideAnswer = 'empty502'
    await act(async () =>
      applyButton(i18n.t('taskMove.decideAndClose', { state: 'dropped' })).click(),
    )
    await flush()
    expect(refusals()).toHaveLength(1)
    expect(host.textContent).not.toContain(i18n.t('tasks.bulkResult', { applied: 5, skipped: 0 }))
  })
})
