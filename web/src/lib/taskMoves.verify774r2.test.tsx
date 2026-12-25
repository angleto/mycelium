// Independent verification of task 774fed68, round 2: every outcome of a
// move through the one controller every surface shares (the task's page, the
// list's row and the board's drop all go through useTaskMoves.choose/submit/
// decideAndClose). After each outcome the select must show the task's true
// state, be enabled, carry a message beside it, and leave no unhandled
// rejection behind.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, useEffect } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import createClient from 'openapi-fetch'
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
const STATES = [
  st('todo', 'todo', 0),
  st('doing', 'in_progress', 1),
  st('drop', 'dropped', 2, { is_terminal: true, closes_work: true, close_evidence: 'person_decision' }),
]
const EDGES = [
  ['todo', 'doing'],
  ['todo', 'drop'],
  ['doing', 'todo'],
]

type Outcome =
  | { kind: 'ok' }
  | { kind: 'throw'; err: unknown }
  | { kind: 'status'; status: number; error: unknown }
  | { kind: 'deferred' }

let outcome: Outcome = { kind: 'ok' }
let rereadThrows = false
const deferred: Array<(v: unknown) => void> = []

const GET = vi.fn((path: string) => {
  if (path === '/tasks/{task_id}' && rereadThrows) {
    return Promise.reject(new TypeError('Failed to fetch'))
  }
  const data =
    path === '/workflows'
      ? [{ id: 'wf', name: 'Default', is_default: true }]
      : path === '/workflows/{workflow_id}/states'
        ? STATES
        : path === '/workflows/{workflow_id}/transitions'
          ? EDGES.map(([from_state_id, to_state_id]) => ({ from_state_id, to_state_id }))
          : path === '/tasks/decisions'
            ? { decisions: [] }
            : {}
  return Promise.resolve({ data, response: new Response(null, { status: 200 }) })
})
const POST = vi.fn(() => {
  const o = outcome
  if (o.kind === 'throw') return Promise.reject(o.err)
  if (o.kind === 'status') {
    return Promise.resolve({ error: o.error, response: new Response(null, { status: o.status }) })
  }
  if (o.kind === 'deferred') {
    return new Promise((resolve) => deferred.push(resolve))
  }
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

const { TaskStateControl } = await import('../components/TaskStateControl')
const { useTaskMoves, useTransitionGraph, sendMove } = await import('./taskMoves')
const { api } = await import('../api/client')

type Task = { id: string; version: number; state_id: string; state: string }
const box: { moves: ReturnType<typeof useTaskMoves> | null } = { moves: null }

// The view's reread has the real shape of TaskDetailRoute.reload: a GET of
// the task, nothing around it.
function Harness({ task }: { task: Task }) {
  const graph = useTransitionGraph()
  const moves = useTaskMoves(graph, async (id: string) => {
    await api.GET('/tasks/{task_id}', { params: { path: { task_id: id } } } as never)
  })
  useEffect(() => {
    box.moves = moves
  })
  return <TaskStateControl task={task} graph={graph} moves={moves} />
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
  setSession({ token: 't', workspaceId: 'ws-1' })
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
  outcome = { kind: 'ok' }
  rereadThrows = false
  deferred.length = 0
  unhandled.length = 0
  POST.mockClear()
  proc.on('unhandledRejection', onUnhandled)
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
  clearSession()
  proc.off('unhandledRejection', onUnhandled)
})

async function flush() {
  for (let i = 0; i < 3; i++) {
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0))
    })
  }
}
async function render(task: Task) {
  act(() => root.render(<Harness task={task} />))
  await flush()
}
const select = () => host.querySelector('select')!
const live = () => host.querySelector('[aria-live="polite"]')!.textContent ?? ''
async function choose(stateId: string) {
  await act(async () => {
    const el = select()
    el.value = stateId
    el.dispatchEvent(new Event('change', { bubbles: true }))
  })
  await flush()
}
const TODO: Task = { id: 't-1', version: 1, state_id: 'todo', state: 'todo' }

function expectSettled() {
  expect(select().value).toBe('todo')
  expect(select().disabled).toBe(false)
  expect(live().length).toBeGreaterThan(0)
}

describe('r2 a: every outcome of a single move ends in words', () => {
  it('network down: the move AND its reread both throw (the realistic case)', async () => {
    outcome = { kind: 'throw', err: new TypeError('Failed to fetch') }
    rereadThrows = true
    await render(TODO)
    await choose('doing')
    expectSettled()
    expect(live()).toBe(i18n.t('taskMove.unreached'))
    expect(unhandled).toEqual([])
  })

  it('a success whose reread throws leaves no unhandled rejection', async () => {
    rereadThrows = true
    await render(TODO)
    await choose('doing')
    expect(select().disabled).toBe(false)
    expect(unhandled).toEqual([])
  })

  it('timeout / abort: the fetch rejects with an AbortError', async () => {
    outcome = { kind: 'throw', err: new DOMException('The operation was aborted.', 'AbortError') }
    await render(TODO)
    await choose('doing')
    expectSettled()
    expect(live()).toBe(i18n.t('taskMove.unreached'))
  })

  it('5xx with an HTML body (what a proxy answers): refused, said beside it', async () => {
    outcome = { kind: 'status', status: 502, error: '<html>Bad Gateway</html>' }
    await render(TODO)
    await choose('doing')
    expectSettled()
  })

  // openapi-fetch 0.17 on a non-2xx: ``error = await response.text()``, then
  // JSON.parse in a try. An empty body leaves ``error === ''``; a
  // Content-Length: 0 body returns ``error: undefined``. Both are falsy.
  it('5xx with an EMPTY body (error === ""): refused, not taken for a success', async () => {
    outcome = { kind: 'status', status: 502, error: '' }
    await render(TODO)
    await choose('doing')
    expectSettled()
  })

  it('5xx with Content-Length: 0 (error undefined): refused, not taken for a success', async () => {
    outcome = { kind: 'status', status: 503, error: undefined }
    await render(TODO)
    await choose('doing')
    expectSettled()
  })

  it('4xx refusal with a JSON body: the server words it beside the select', async () => {
    outcome = {
      kind: 'status',
      status: 422,
      error: { code: 'task.transition.not_allowed', detail: 'REFUSED-BY-SERVER' },
    }
    await render(TODO)
    await choose('doing')
    expectSettled()
    expect(live()).toBe('REFUSED-BY-SERVER')
  })

  it('decide-and-close whose request AND reread throw', async () => {
    outcome = { kind: 'throw', err: new TypeError('Failed to fetch') }
    rereadThrows = true
    await render(TODO)
    await act(async () => {
      void box.moves!.decideAndClose(TODO, 'drop', 'no longer needed').catch(() => {
        /* the caller in TaskStateControl uses `void`: count what it would leak */
        unhandled.push('decideAndClose rejected')
      })
    })
    await flush()
    expectSettled()
    expect(unhandled).toEqual([])
  })

  it('decide-and-close answered 503 with an empty body is a refusal', async () => {
    outcome = { kind: 'status', status: 503, error: '' }
    await render(TODO)
    let ok: boolean | undefined
    await act(async () => {
      ok = await box.moves!.decideAndClose(TODO, 'drop', 'no longer needed')
    })
    await flush()
    expect(ok).toBe(false)
    expectSettled()
  })
})

describe('r2 a: sendMove against the real openapi-fetch parser', () => {
  const client = (res: () => Response) =>
    createClient<Record<string, never>>({
      baseUrl: 'http://x',
      fetch: async () => res(),
    }) as unknown as { POST: (p: string, o: object) => Promise<{ error?: unknown; response: Response }> }

  it('a 502 with an empty body is not ok', async () => {
    const c = client(() => new Response('', { status: 502 }))
    const out = await sendMove(async () => {
      const { error, response } = await c.POST('/tasks/x/state', { body: {} })
      return { error, status: response.status }
    })
    expect(out.ok).toBe(false)
  })

  it('a 504 with Content-Length: 0 is not ok', async () => {
    const c = client(
      () => new Response(null, { status: 504, headers: { 'Content-Length': '0' } }),
    )
    const out = await sendMove(async () => {
      const { error, response } = await c.POST('/tasks/x/state', { body: {} })
      return { error, status: response.status }
    })
    expect(out.ok).toBe(false)
  })
})

describe('r2 c: concurrency on one task', () => {
  it('a second move while the first is in flight stays busy until ITS answer', async () => {
    outcome = { kind: 'deferred' }
    await render(TODO)
    // Board drop: moves.choose has no busy guard, a second drop goes through.
    await act(async () => box.moves!.choose(TODO, 'doing'))
    await act(async () => box.moves!.choose(TODO, 'doing'))
    expect(POST).toHaveBeenCalledTimes(2)
    // The first answers; the second is still in flight.
    await act(async () => {
      deferred[0]({ data: {}, response: new Response(null, { status: 200 }) })
    })
    await flush()
    expect(box.moves!.get('t-1').busy).toBe(true)
    await act(async () => {
      deferred[1]({
        error: { code: 'concurrency.stale_version', detail: 'stale' },
        response: new Response(null, { status: 409 }),
      })
    })
    await flush()
    expect(box.moves!.get('t-1').busy).toBeFalsy()
    expect(live()).toBe(i18n.t('tasks.conflict'))
  })
})
