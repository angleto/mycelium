import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { TaskDetailRoute } from './TaskDetailRoute'
import { clearSession, setSession } from '../auth/session'
import '../i18n'
import i18n from '../i18n'

// The verifier on the task's page (migration 0060, docs/adr/0102): shown
// apart from the assignee, and changed through its own operation
// (``POST /tasks/verifier``), never through the task's PATCH, because the
// server refuses a model that would remove a person named there and the
// PATCH does not carry that rule. Against a double of every request the
// screen makes, answered with the emptiest real shape (as in
// ``EntityDialogs.test``).

const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<(...args: unknown[]) => Promise<Response>>()
  globalThis.fetch = fn as unknown as typeof globalThis.fetch
  return fn
})

vi.setConfig({ testTimeout: 30_000 })

const STATE_ID = '00000000-0000-4000-8000-0000000000aa'
const ID = '7b2ea76f-a08e-460c-854f-1ec265aceaec'
const TASK = {
  id: ID,
  title: 'Una card',
  description: null,
  state: 'verify',
  state_id: STATE_ID,
  version: 4,
  tags: [],
  checklist: [],
  assignee_handle: '_a_claude',
  assignee_kind: 'ai_assistant',
}

const posts: { path: string; body: unknown }[] = []
let task: Record<string, unknown> = TASK
const reads: string[] = []
let connections: unknown = []
let endedWaits: unknown[] = []

function answerAll(): void {
  fetchMock.mockImplementation(async (input: unknown) => {
    const req = input as Request
    const path = new URL(req.url, 'http://t').pathname.replace(/^\/api/, '')
    if (req.method === 'GET') reads.push(path)
    if (req.method === 'DELETE') {
      posts.push({ path, body: null })
      return new Response(null, { status: 204 })
    }
    if (req.method === 'POST' || req.method === 'PATCH') {
      posts.push({ path, body: await req.json() })
    }
    const body =
      path === `/tasks/${ID}`
        ? task
        : path === '/workspaces/me'
          ? { id: 'w', name: 'W', settings: {} }
          : path === `/garden/classify/${ID}`
            ? { tags: [], links: [], maturity: null, signals_used: [] }
            : path === `/tasks/${ID}/states`
              ? [{ id: STATE_ID, name: 'verify', ord: 0, is_terminal: false }]
              : path === '/tasks/verifier'
                ? { task_id: ID, version: 5, verifier_id: null }
                : path === '/tasks/escalations'
                  ? {
                      task_id: ID,
                      waiting: false,
                      escalations: [],
                      failures: 0,
                      threshold: 3,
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
                    }
                  : path === '/tasks/decisions'
                    ? { decisions: [] }
                    : path === '/dependencies/ended'
                      ? { items: endedWaits, next_cursor: null }
                      : path === '/connections'
                      ? connections
                      : []
    return new Response(JSON.stringify(body), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    })
  })
}

let host: HTMLDivElement
let root: Root

async function mount(): Promise<void> {
  await act(async () => {
    root.render(
      <MemoryRouter>
        <TaskDetailRoute id={ID} onLeave={() => undefined} />
      </MemoryRouter>,
    )
  })
  for (let i = 0; i < 5; i++) {
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0))
    })
  }
}

const verifier = () => host.querySelector('fieldset.taskdetail__verifier') as HTMLFieldSetElement

beforeEach(async () => {
  await i18n.changeLanguage('en')
  setSession({ token: 't', workspaceId: '00000000-0000-4000-8000-000000000001' })
  posts.length = 0
  reads.length = 0
  task = TASK
  connections = []
  endedWaits = []
  answerAll()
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

describe('TaskDetailRoute verifier', () => {
  it('says that nobody named means any agent that did not do the work', async () => {
    await mount()
    expect(verifier()).not.toBeNull()
    expect(verifier().textContent).toContain(i18n.t('verifierPicker.none'))
    // The assignee is not the verifier: the assignee's handle is not here.
    expect(verifier().textContent).not.toContain('_a_claude')
  })

  it('shows the person named and removes them through its own operation', async () => {
    task = { ...TASK, verifier_id: 'p', verifier_handle: 'angelo', verifier_kind: 'user' }
    await mount()
    expect(verifier().textContent).toContain('@angelo')
    const clear = verifier().querySelector(
      `button[title="${i18n.t('verifierPicker.clear')}"]`,
    ) as HTMLButtonElement
    await act(async () => clear.click())
    for (let i = 0; i < 3; i++) {
      await act(async () => {
        await new Promise((r) => setTimeout(r, 0))
      })
    }
    expect(posts).toEqual([{ path: '/tasks/verifier', body: { task_id: ID, expected_version: 4 } }])
  })
})

// The page's reread says its own failure rather than rejecting: every write
// of the page (a move's settle, the verifier, an autosave) awaits it, so a
// reread that throws used to escape as an unhandled rejection with nothing
// on the page. Observed failing against dd00843c (second verification of
// task 774fed68).
describe('TaskDetailRoute reread', () => {
  it('says on the page that the task could not be read again, and nothing escapes', async () => {
    type Listener = (r: unknown) => void
    const proc = (
      globalThis as unknown as {
        process: { on: (e: string, f: Listener) => void; off: (e: string, f: Listener) => void }
      }
    ).process
    const unhandled: unknown[] = []
    const onUnhandled = (r: unknown) => unhandled.push(r)
    proc.on('unhandledRejection', onUnhandled)
    try {
      task = { ...TASK, verifier_id: 'p', verifier_handle: 'angelo', verifier_kind: 'user' }
      await mount()
      const answer = fetchMock.getMockImplementation()!
      fetchMock.mockImplementation(async (input: unknown, ...rest: unknown[]) => {
        const req = input as Request
        const path = new URL(req.url, 'http://t').pathname.replace(/^\/api/, '')
        if (req.method === 'GET' && path === `/tasks/${ID}`) throw new TypeError('Failed to fetch')
        return answer(input, ...rest)
      })
      const clear = verifier().querySelector(
        `button[title="${i18n.t('verifierPicker.clear')}"]`,
      ) as HTMLButtonElement
      await act(async () => clear.click())
      for (let i = 0; i < 5; i++) {
        await act(async () => {
          await new Promise((r) => setTimeout(r, 0))
        })
      }
      expect(host.textContent).toContain(i18n.t('taskMove.rereadFailed'))
      expect(unhandled).toEqual([])
    } finally {
      proc.off('unhandledRejection', onUnhandled)
    }
  })
})

describe('TaskDetailRoute waits', () => {
  const DEP = '00000000-0000-4000-8000-0000000000d1'
  const FIRST = '00000000-0000-4000-8000-0000000000f1'
  const why = {
    type: 'FS',
    reason: 'it reads what that writes',
    set_by: 'ada',
    set_by_agent: false,
    set_at: '2026-12-19T10:00:00Z',
  }
  const count = (path: string) => reads.filter((r) => r === path).length
  const settle = async () => {
    for (let i = 0; i < 5; i++) await act(async () => new Promise((r) => setTimeout(r, 0)))
  }
  const press = async (label: string, within: ParentNode = document) => {
    const found = [...within.querySelectorAll('button')].filter((b) => b.textContent === label)
    expect(found, label).not.toHaveLength(0)
    await act(async () => found.at(-1)!.click())
    await settle()
  }

  it('reads the notice and the panel again after either of them changes something', async () => {
    task = {
      ...TASK,
      held_back_by: [{ dependency_id: DEP, task_id: FIRST, title: 'First', state: 'todo', ...why }],
    }
    connections = {
      choices: [],
      items: [
        {
          handle: 'parent:x',
          relation: 'subtask_of',
          direction: 'out',
          other_kind: 'task',
          other_id: FIRST,
          other_title: 'Epic',
          removable: true,
        },
        {
          handle: `dep:${DEP}`,
          relation: 'depends_on',
          direction: 'out',
          other_kind: 'task',
          other_id: FIRST,
          other_title: 'First',
          removable: true,
          wait: {
            id: DEP,
            predecessor_id: FIRST,
            predecessor_title: 'First',
            predecessor_state: 'todo',
            successor_id: ID,
            successor_title: 'Una card',
            successor_state: 'verify',
            lag_working_minutes: 0,
            version: 1,
            holding: true,
            other_holds: 0,
            ...why,
          },
        },
      ],
    }
    await mount()
    const after = async (what: () => Promise<void>) => {
      const before = [count(`/tasks/${ID}`), count('/connections')]
      await what()
      return [count(`/tasks/${ID}`) > before[0], count('/connections') > before[1]]
    }
    // From the notice at the top.
    await press(i18n.t('waits.end'), host.querySelector('[data-testid=wait-notice]')!)
    expect(
      await after(() => press(i18n.t('waits.end'), document.querySelector('[role=dialog]')!)),
    ).toEqual([true, true])
    expect(posts).toEqual([{ path: `/dependencies/${DEP}`, body: null }])
    // Its undo.
    expect(await after(() => press(i18n.t('waits.undo')))).toEqual([true, true])
    // Something else disconnected in the panel.
    expect(await after(() => press(i18n.t('itemConnections.disconnect')))).toEqual([true, true])
    // From the panel: one list of undos on the page, not one per part.
    await press(i18n.t('waits.end'), host.querySelector('.connections')!)
    await press(i18n.t('waits.end'), document.querySelector('[role=dialog]')!)
    expect(host.querySelectorAll('.waitnotice--ended')).toHaveLength(1)
  })

  it('lists the waits ended on the task in its Connections, and puts one back from there', async () => {
    connections = { choices: [], items: [] }
    endedWaits = [
      {
        id: DEP,
        type: 'FS',
        reason: 'it reads what that writes',
        set_by: 'ada',
        set_by_agent: false,
        set_at: '2026-12-19T10:00:00Z',
        predecessor_id: FIRST,
        predecessor_title: 'First',
        predecessor_state: 'todo',
        successor_id: ID,
        successor_title: 'Una card',
        successor_state: 'verify',
        lag_working_minutes: 0,
        ended_by: 'ada',
        ended_by_agent: false,
        ended_at: '2026-12-20T21:23:20Z',
        would_hold: true,
      },
    ]
    await mount()
    const list = host.querySelector('.connections [data-testid=ended-waits]')!
    expect(list.textContent).toContain('“Una card” waited for “First” to finish.')
    const before = [count(`/tasks/${ID}`), count('/dependencies/ended')]
    await press(i18n.t('waits.putBack'), list)
    await press(i18n.t('waits.putBack'), document.querySelector('[role=dialog]')!)
    expect(posts).toEqual([{ path: '/dependencies/restore', body: { dependency_id: DEP } }])
    expect(count(`/tasks/${ID}`)).toBeGreaterThan(before[0])
    expect(count('/dependencies/ended')).toBeGreaterThan(before[1])
  })

  it('reads the ended waits again when something is disconnected in the panel', async () => {
    connections = {
      choices: [],
      items: [
        {
          handle: 'parent:x',
          relation: 'subtask_of',
          direction: 'out',
          other_kind: 'task',
          other_id: FIRST,
          other_title: 'Epic',
          removable: true,
        },
      ],
    }
    await mount()
    const before = count('/dependencies/ended')
    await press(i18n.t('itemConnections.disconnect'))
    expect(count('/dependencies/ended')).toBeGreaterThan(before)
  })
})

describe('TaskDetailRoute nav bar and properties panel', () => {
  it('shows visible labels for state, importance and urgency and toggles the properties panel on the rail', async () => {
    localStorage.removeItem('mycelium.task.propsOpen')
    await mount()
    const navLabels = Array.from(host.querySelectorAll('.taskdetail__fieldlabel')).map(
      (el) => el.textContent,
    )
    expect(navLabels).toContain(i18n.t('tasks.state'))
    expect(navLabels).toContain(i18n.t('tasks.importance'))
    expect(navLabels).toContain(i18n.t('tasks.urgency'))
    // None of them should be visually hidden with sr-only.
    expect(host.querySelector('.taskdetail__prioritybar .sr-only')).toBeNull()
    // Disconnected top-nav panel button is gone.
    expect(host.querySelector('button.taskdetail__panelbtn')).toBeNull()

    const aside = host.querySelector('aside.taskdetail__aside') as HTMLElement
    expect(aside.hidden).toBe(false)
    expect(host.querySelector('.taskdetail__asidebody')).not.toBeNull()
    const toggle = host.querySelector('aside.taskdetail__aside button.taskdetail__propstoggle') as HTMLButtonElement
    expect(toggle.getAttribute('aria-expanded')).toBe('true')
    await act(async () => {
      toggle.click()
    })
    expect(toggle.getAttribute('aria-expanded')).toBe('false')
    expect(host.querySelector('.taskdetail__asidebody')).toBeNull()
    expect(aside.hidden).toBe(false)
    expect(aside.classList.contains('taskdetail__aside--collapsed')).toBe(true)
    expect(
      host.querySelector('.taskdetail__grid')?.classList.contains('taskdetail__grid--asideclosed'),
    ).toBe(true)
  })
})

