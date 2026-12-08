// Independent verification of task 774fed68 (attacks e and f).
//
// e. The control reads the moves of the task's OWN workflow, not the default:
//    a task of a project workflow is offered that workflow's arcs.
// f. A move that never reaches the server (network error: the fetch rejects,
//    openapi-fetch rethrows) must leave the select on the task's true state,
//    enabled, with a message beside it, exactly like a 4xx refusal does.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import i18n from '../i18n'
import { setSession, clearSession } from '../auth/session'

const st = (id: string, name: string, ord: number, extra: Record<string, unknown> = {}) => ({
  id,
  name,
  ord,
  is_initial: ord === 0,
  is_terminal: false,
  ...extra,
})

// The default workflow: todo -> in_progress -> done.
const DEF = [st('d-todo', 'todo', 0), st('d-doing', 'in_progress', 1), st('d-done', 'done', 2)]
const DEF_EDGES = [
  ['d-todo', 'd-doing'],
  ['d-doing', 'd-done'],
]
// A project's own workflow: backlog -> review | dropped; review -> shipped.
const PRJ = [
  st('p-backlog', 'backlog', 0),
  st('p-review', 'review', 1, { checks_work: true }),
  st('p-shipped', 'shipped', 2, { is_terminal: true, closes_work: true, close_evidence: 'check' }),
  st('p-wontfix', 'dropped', 3, {
    is_terminal: true,
    closes_work: true,
    close_evidence: 'person_decision',
  }),
  st('p-dup', 'duplicated', 4, {
    is_terminal: true,
    closes_work: true,
    close_evidence: 'duplicate_of',
  }),
]
const PRJ_EDGES = [
  ['p-backlog', 'p-review'],
  ['p-review', 'p-shipped'],
  ['p-review', 'p-wontfix'],
  ['p-review', 'p-dup'],
]

let network: 'ok' | 'down' = 'ok'

// Candidates for the original of a duplicate: one live, one closed as
// dropped (wontfix), one closed as a duplicate itself. The server refuses
// the last two as originals (duplicate_of_closed).
const TASKS = [
  { id: 't-live', title: 'LIVE-ORIGINAL', state_id: 'p-backlog', state: 'backlog', version: 1, tags: [] },
  { id: 't-dropped', title: 'DROPPED-ORIGINAL', state_id: 'p-wontfix', state: 'dropped', version: 1, tags: [] },
  { id: 't-dup', title: 'DUP-ORIGINAL', state_id: 'p-dup', state: 'duplicated', version: 1, tags: [] },
]

const GET = vi.fn((path: string, opts?: { params?: { path?: { workflow_id?: string } } }) => {
  const wf = opts?.params?.path?.workflow_id
  const data =
    path === '/workflows'
      ? [
          { id: 'wf-def', name: 'Default', is_default: true },
          { id: 'wf-prj', name: 'Project', is_default: false },
        ]
      : path === '/workflows/{workflow_id}/states'
        ? wf === 'wf-prj'
          ? PRJ
          : DEF
        : path === '/workflows/{workflow_id}/transitions'
          ? (wf === 'wf-prj' ? PRJ_EDGES : DEF_EDGES).map(([from_state_id, to_state_id]) => ({
              from_state_id,
              to_state_id,
            }))
          : path === '/tasks/decisions'
            ? { decisions: [] }
            : path === '/tasks'
              ? TASKS
              : []
  return Promise.resolve({ data, response: new Response(null, { status: 200 }) })
})
const POST = vi.fn(() => {
  if (network === 'down') return Promise.reject(new TypeError('Failed to fetch'))
  return Promise.resolve({ data: {}, response: new Response(null, { status: 200 }) })
})

vi.mock('../api/client', async (orig) => {
  const real = await orig<typeof import('../api/client')>()
  return {
    ...real,
    api: { ...real.api, GET, POST },
    workspaceHeader: () => ({ 'X-Workspace-Id': 'ws-1' }),
  }
})

const { TaskStateControl } = await import('./TaskStateControl')
const { useTaskMoves, useTransitionGraph } = await import('../lib/taskMoves')

type Task = { id: string; version: number; state_id: string; state: string }

function Harness({ task }: { task: Task }) {
  const graph = useTransitionGraph()
  const moves = useTaskMoves(graph, () => undefined)
  return <TaskStateControl task={task} graph={graph} moves={moves} />
}

let host: HTMLDivElement
let root: Root

beforeEach(async () => {
  await i18n.changeLanguage('en')
  setSession({ token: 't', workspaceId: 'ws-1' })
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
  network = 'ok'
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
  clearSession()
})

async function flush() {
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0))
  })
}

async function render(task: Task) {
  act(() => root.render(<Harness task={task} />))
  await flush()
}

const select = () => host.querySelector('select')!
const options = () => [...select().options].map((o) => o.textContent ?? '')

async function choose(stateId: string) {
  await act(async () => {
    const el = select()
    el.value = stateId
    el.dispatchEvent(new Event('change', { bubbles: true }))
  })
  await flush()
}

describe('verify 774fed68: per-task workflow', () => {
  it('offers the arcs of the task own (project) workflow, not the default', async () => {
    await render({ id: 't-1', version: 1, state_id: 'p-review', state: 'review' })
    expect(options()).toEqual(['review', 'shipped', 'dropped', 'duplicated'])
  })

  it('offers the default workflow arcs for a task of the default', async () => {
    await render({ id: 't-1', version: 1, state_id: 'd-todo', state: 'todo' })
    expect(options()).toEqual(['todo', 'in_progress'])
  })
})

describe('verify 774fed68: a move that never reaches the server', () => {
  it('restores the select, re-enables it and says so beside it', async () => {
    network = 'down'
    await render({ id: 't-1', version: 1, state_id: 'd-todo', state: 'todo' })
    await choose('d-doing')
    await flush()
    expect(select().value).toBe('d-todo')
    expect(select().disabled).toBe(false)
    expect((host.querySelector('[aria-live="polite"]')!.textContent ?? '').length).toBeGreaterThan(0)
  })
})

describe('verify 774fed68: the original picker of a duplicate', () => {
  it('does not offer as original a task the server refuses (closed as wontfix or duplicate)', async () => {
    await render({ id: 't-1', version: 1, state_id: 'p-review', state: 'review' })
    await choose('p-dup')
    await flush()
    const text = host.textContent ?? ''
    expect(text).toContain('LIVE-ORIGINAL')
    expect(text).not.toContain('DROPPED-ORIGINAL')
    expect(text).not.toContain('DUP-ORIGINAL')
  })
})
