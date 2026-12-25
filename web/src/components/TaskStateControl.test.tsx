// The control that moves a task (task 774fed68). Pinned: it offers the state
// the task is in and the states its own workflow reaches from there, and
// nothing else; a closing state that asks for evidence opens the field for
// it before anything moves (the original for a duplicate, a decision for a
// wontfix, or the decision taken there and then); a refusal is written in a
// live region beside the select, with the server's message, and the select
// shows the state the task is really in.
//
// Observed failing against 0ce544fc: there the page's select listed every
// state of the workflow, moved at once into a closing state, and wrote the
// refusal at the foot of the page while the select stayed on the refused
// state. The component did not exist, so this file did not compile there.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import i18n from '../i18n'
import { setSession, clearSession } from '../auth/session'

const W = 'w-1'
const S = {
  todo: { id: 's-todo', name: 'todo', ord: 0, is_initial: true, is_terminal: false },
  doing: { id: 's-doing', name: 'in_progress', ord: 1, is_initial: false, is_terminal: false },
  verify: {
    id: 's-verify',
    name: 'verify',
    ord: 2,
    is_initial: false,
    is_terminal: false,
    checks_work: true,
  },
  done: {
    id: 's-done',
    name: 'done',
    ord: 3,
    is_initial: false,
    is_terminal: true,
    closes_work: true,
    close_evidence: 'check',
  },
  dup: {
    id: 's-dup',
    name: 'duplicated',
    ord: 4,
    is_initial: false,
    is_terminal: true,
    closes_work: true,
    close_evidence: 'duplicate_of',
  },
  wontfix: {
    id: 's-wontfix',
    name: 'wontfix',
    ord: 5,
    is_initial: false,
    is_terminal: true,
    closes_work: true,
    close_evidence: 'person_decision',
  },
}
const EDGES: Array<[string, string]> = [
  [S.todo.id, S.doing.id],
  [S.doing.id, S.verify.id],
  [S.verify.id, S.todo.id],
  // Written out of the board's order on purpose: the options follow the board.
  [S.verify.id, S.wontfix.id],
  [S.verify.id, S.done.id],
  [S.verify.id, S.dup.id],
]
const ORIGINAL = {
  id: 't-orig',
  title: 'The importer, the real one',
  state_id: S.doing.id,
  state: 'in_progress',
  version: 1,
  tags: [],
}

let refusal: { status: number; body: unknown } | null = null
// The request never answers: the fetch rejects, as it does with the network
// down, and openapi-fetch rethrows.
let unreachable = false
let decisions: Record<string, unknown>[] = []
const posts: Array<{ path: string; body: unknown }> = []

const GET = vi.fn((path: string) => {
  const data =
    path === '/workflows'
      ? [{ id: W, name: 'Default', is_default: true }]
      : path === '/workflows/{workflow_id}/states'
        ? Object.values(S)
        : path === '/workflows/{workflow_id}/transitions'
          ? EDGES.map(([from_state_id, to_state_id]) => ({ from_state_id, to_state_id }))
          : path === '/tasks'
            ? [ORIGINAL]
            : path === '/tags'
              ? []
              : path === '/tasks/decisions'
                ? { decisions }
                : null
  return Promise.resolve({ data, response: new Response(null, { status: 200 }) })
})
const POST = vi.fn((path: string, opts: { body?: unknown }) => {
  posts.push({ path, body: opts.body })
  if (unreachable) return Promise.reject(new TypeError('Failed to fetch'))
  if (path === '/tasks/decisions') {
    return Promise.resolve({
      data: { id: 'd-new', kind: 'wontfix', reason: 'x', task_ids: ['t-1'] },
      response: new Response(null, { status: 200 }),
    })
  }
  if (refusal) {
    return Promise.resolve({
      error: refusal.body,
      response: new Response(null, { status: refusal.status }),
    })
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

const { TaskStateControl } = await import('./TaskStateControl')
const { useTaskMoves, useTransitionGraph } = await import('../lib/taskMoves')

type Task = { id: string; version: number; state_id: string; state: string }

function Harness({ task, onMoved }: { task: Task; onMoved: () => void }) {
  const graph = useTransitionGraph()
  const moves = useTaskMoves(graph, onMoved)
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
  refusal = null
  unreachable = false
  decisions = []
  posts.length = 0
  GET.mockClear()
  POST.mockClear()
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

async function render(task: Task, onMoved = vi.fn()) {
  act(() => root.render(<Harness task={task} onMoved={onMoved} />))
  await flush()
  return onMoved
}

function select(): HTMLSelectElement {
  return host.querySelector('select')!
}

function options(): string[] {
  return [...select().options].map((o) => o.textContent ?? '')
}

async function choose(stateId: string) {
  await act(async () => {
    const el = select()
    el.value = stateId
    el.dispatchEvent(new Event('change', { bubbles: true }))
  })
  await flush()
}

function type(el: HTMLTextAreaElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')?.set
  act(() => {
    setter?.call(el, value)
    el.dispatchEvent(new Event('input', { bubbles: true }))
  })
}

function button(text: string): HTMLButtonElement {
  const found = [...host.querySelectorAll('button')].find((b) =>
    (b.textContent ?? '').includes(text),
  )
  if (!found) throw new Error(`no button "${text}" in: ${host.innerHTML}`)
  return found
}

const statePosts = () => posts.filter((p) => p.path === '/tasks/{task_id}/state')

describe('TaskStateControl', () => {
  it('offers the current state and only the moves its workflow allows', async () => {
    await render({ id: 't-1', version: 3, state_id: S.todo.id, state: 'todo' })
    expect(options()).toEqual(['todo', 'in_progress'])
  })

  it('lists the moves out of a station in the board order, not the table order', async () => {
    await render({ id: 't-1', version: 3, state_id: S.verify.id, state: 'verify' })
    expect(options()).toEqual(['verify', 'todo', 'done', 'duplicated', 'wontfix'])
  })

  it('asks for the original before closing as a duplicate, and names it', async () => {
    const onMoved = await render({ id: 't-1', version: 3, state_id: S.verify.id, state: 'verify' })
    await choose(S.dup.id)
    expect(statePosts()).toEqual([])
    const group = host.querySelector('[role="group"]')!
    expect(group.getAttribute('aria-label')).toContain('duplicated')
    const close = button('Close as duplicated')
    expect(close.disabled).toBe(true)
    const row = [...host.querySelectorAll('.taskpicklist__item')].find((li) =>
      (li.textContent ?? '').includes('The importer, the real one'),
    ) as HTMLElement
    act(() => row.click())
    expect(button('Close as duplicated').disabled).toBe(false)
    await act(async () => {
      button('Close as duplicated').click()
    })
    await flush()
    expect(statePosts()).toEqual([
      {
        path: '/tasks/{task_id}/state',
        body: { expected_version: 3, state_id: S.dup.id, duplicate_of: 't-orig' },
      },
    ])
    expect(onMoved).toHaveBeenCalledWith('t-1')
  })

  it('offers only the decisions that still stand on the task, and cites one', async () => {
    const base = {
      kind: 'wontfix',
      decided_by_identity_id: 'i-1',
      created_at: '2026-12-07T10:00:00Z',
      task_ids: ['t-1'],
    }
    decisions = [
      { ...base, id: 'd-live', reason: 'Superseded.', revoked_at: null, stands: true },
      { ...base, id: 'd-old', reason: 'Before the reopen.', revoked_at: null, stands: false },
      {
        ...base,
        id: 'd-revoked',
        reason: 'Taken back.',
        revoked_at: '2026-12-07T11:00:00Z',
        stands: false,
      },
      {
        ...base,
        id: 'd-orphan',
        reason: 'The account that decided is gone.',
        decided_by_identity_id: null,
        revoked_at: null,
        stands: false,
      },
    ]
    await render({ id: 't-1', version: 3, state_id: S.verify.id, state: 'verify' })
    await choose(S.wontfix.id)
    expect(statePosts()).toEqual([])
    const text = host.textContent ?? ''
    expect(text).toContain('Superseded.')
    expect(text).not.toContain('Before the reopen.')
    expect(text).not.toContain('Taken back.')
    expect(text).not.toContain('The account that decided is gone.')
    await act(async () => {
      button('citing this decision').click()
    })
    await flush()
    expect(statePosts()).toEqual([
      {
        path: '/tasks/{task_id}/state',
        body: { expected_version: 3, state_id: S.wontfix.id, decision_id: 'd-live' },
      },
    ])
  })

  it('decides and closes as wontfix in one request', async () => {
    await render({ id: 't-1', version: 3, state_id: S.verify.id, state: 'verify' })
    await choose(S.wontfix.id)
    expect(button('Decide and close').disabled).toBe(true)
    type(host.querySelector('textarea')!, ' Nobody needs it any more. ')
    await act(async () => {
      button('Decide and close').click()
    })
    await flush()
    // One act on the server, which records both or neither: never a
    // decision first and the move after it.
    expect(posts.map((p) => [p.path, p.body])).toEqual([
      [
        '/tasks/decisions/close',
        {
          kind: 'wontfix',
          closes: [{ task_id: 't-1', expected_version: 3, state_id: S.wontfix.id }],
          reason: 'Nobody needs it any more.',
        },
      ],
    ])
  })

  it('shows a refused decide-and-close beside the select, with nothing else sent', async () => {
    refusal = {
      status: 409,
      body: { code: 'task.held', detail: 'Someone else holds this task.' },
    }
    await render({ id: 't-1', version: 3, state_id: S.verify.id, state: 'verify' })
    await choose(S.wontfix.id)
    type(host.querySelector('textarea')!, 'Nobody needs it any more.')
    await act(async () => {
      button('Decide and close').click()
    })
    await flush()
    expect(posts.map((p) => p.path)).toEqual(['/tasks/decisions/close'])
    expect(select().value).toBe(S.verify.id)
    expect(host.querySelector('[aria-live="polite"]')!.textContent).toBe(
      'Someone else holds this task.',
    )
  })

  it('shows a refusal beside the select and goes back to the state the task is in', async () => {
    refusal = {
      status: 400,
      body: {
        code: 'workflow.transition_not_allowed',
        detail:
          "This task's workflow has no move from verify to done. From verify it can go to: todo",
        params: { from_state: 'verify', to_state: 'done', allowed: ['todo'] },
      },
    }
    await render({ id: 't-1', version: 3, state_id: S.verify.id, state: 'verify' })
    await choose(S.done.id)
    expect(statePosts()).toHaveLength(1)
    expect(select().value).toBe(S.verify.id)
    const live = host.querySelector('[aria-live="polite"]')!
    expect(live.textContent).toBe(
      "This task's workflow has no move from verify to done. From verify it can go to: todo",
    )
    // Beside the control: in the same wrapper, and named as its description.
    expect(live.parentElement).toBe(select().parentElement)
    expect(select().getAttribute('aria-describedby')).toBe(live.id)
  })

  // Observed failing against 48e88b94 (verification of task 774fed68): the
  // move's request was awaited with nothing around it, so a rejection left
  // the select on the target, disabled, with no message and no reread.
  it('ends a move whose request never answers: back, enabled, said beside it, reread', async () => {
    unreachable = true
    const onMoved = await render({ id: 't-1', version: 3, state_id: S.todo.id, state: 'todo' })
    await choose(S.doing.id)
    expect(statePosts()).toHaveLength(1)
    expect(select().value).toBe(S.todo.id)
    expect(select().disabled).toBe(false)
    expect(host.querySelector('[aria-live="polite"]')!.textContent).toBe(
      i18n.t('taskMove.unreached'),
    )
    expect(onMoved).toHaveBeenCalledWith('t-1')
  })

  it('ends a decide-and-close whose request never answers the same way, in Italian too', async () => {
    unreachable = true
    await i18n.changeLanguage('it')
    const onMoved = await render({ id: 't-1', version: 3, state_id: S.verify.id, state: 'verify' })
    await choose(S.wontfix.id)
    type(host.querySelector('textarea')!, 'Nobody needs it any more.')
    const decide = [...host.querySelectorAll('button')].find(
      (b) => (b.textContent ?? '') === i18n.t('taskMove.decideAndClose', { state: 'wontfix' }),
    )!
    await act(async () => {
      decide.click()
    })
    await flush()
    expect(posts.map((p) => p.path)).toEqual(['/tasks/decisions/close'])
    expect(select().value).toBe(S.verify.id)
    expect(select().disabled).toBe(false)
    expect(host.querySelector('[aria-live="polite"]')!.textContent).toBe(
      'La mossa non ha raggiunto il server, o la sua risposta non è tornata: il task mostra lo stato in cui è.',
    )
    expect(onMoved).toHaveBeenCalledWith('t-1')
  })

  // A refusal the server did not word (an empty 502 from a proxy) is a
  // refusal named by its status, not a success and not a generic line.
  // Observed failing against dd00843c (second verification of task
  // 774fed68): the select said nothing, the move having been taken for done.
  it('names an unworded refusal by its status', async () => {
    refusal = { status: 502, body: '' }
    await render({ id: 't-1', version: 3, state_id: S.todo.id, state: 'todo' })
    await choose(S.doing.id)
    expect(select().value).toBe(S.todo.id)
    expect(host.querySelector('[aria-live="polite"]')!.textContent).toBe(
      i18n.t('error.unworded', { status: 502 }),
    )
  })

  // The reread is part of settling the move: one that throws is said beside
  // the control on its own line, the move's outcome being known. Observed
  // failing against dd00843c: the rejection escaped the controller.
  it('says beside the control that the task could not be read again', async () => {
    const onMoved = vi.fn(() => Promise.reject(new TypeError('Failed to fetch')))
    await render({ id: 't-1', version: 3, state_id: S.todo.id, state: 'todo' }, onMoved)
    await choose(S.doing.id)
    expect(onMoved).toHaveBeenCalledWith('t-1')
    expect(select().disabled).toBe(false)
    expect(host.textContent).toContain(i18n.t('taskMove.rereadFailed'))
  })

  // The workflows' load is not awaited by anyone: one that throws is said
  // beside the control, which offers no move. Observed failing against
  // 5750361c, where it was an unhandled rejection and the control was mute.
  it('says beside the control that the workflow could not be read', async () => {
    GET.mockImplementationOnce(() => Promise.reject(new TypeError('Failed to fetch')))
    await render({ id: 't-1', version: 3, state_id: S.todo.id, state: 'todo' })
    expect(options()).toEqual(['todo'])
    expect(host.textContent).toContain(i18n.t('taskMove.graphFailed'))
  })

  it('cancels the evidence and leaves the task where it is', async () => {
    await render({ id: 't-1', version: 3, state_id: S.verify.id, state: 'verify' })
    await choose(S.dup.id)
    expect(select().value).toBe(S.dup.id)
    act(() => button('Cancel').click())
    expect(select().value).toBe(S.verify.id)
    expect(host.querySelector('[role="group"]')).toBeNull()
    expect(statePosts()).toEqual([])
  })
})
