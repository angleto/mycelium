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

function answerAll(): void {
  fetchMock.mockImplementation(async (input: unknown) => {
    const req = input as Request
    const path = new URL(req.url, 'http://t').pathname.replace(/^\/api/, '')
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
                      spent: { tokens: null, credits: null, seconds: null },
                    }
                  : path === '/tasks/decisions'
                    ? { decisions: [] }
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
  task = TASK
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
