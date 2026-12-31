import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { Link, MemoryRouter, Routes, Route, useLocation, useNavigate } from 'react-router-dom'
import { EntityDialogs, OpenOver } from './EntityDialogs'
import { useEntityLinks } from '../lib/useEntityLinks'
import { seedEntity } from '../lib/open'
import { clearSession, setSession } from '../auth/session'
import '../i18n'

// The one way a task or a note opens (ADR-0099): a dialog over the page,
// with its address in the page's query. Asserted through what a person does:
// a link clicked anywhere in the shell, an old address typed in, Escape.
// What opens is the detail screen itself, not a second rendering of it, so
// the probes are the editor and the properties column, which only the real
// screen has.
//
// The stub has to be installed BEFORE this module's imports run, not in a
// `beforeEach`: openapi-fetch destructures `globalThis.fetch` when the
// client is created, which happens while `api/client` is being imported.
// A later `vi.stubGlobal('fetch', …)` replaces a reference nobody reads,
// and the suite then quietly talks to the real network.
const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<(...args: unknown[]) => Promise<Response>>()
  globalThis.fetch = fn as unknown as typeof globalThis.fetch
  return fn
})

// This file mounts the REAL detail screen, which is the point of the
// dialog and also what it costs: eleven requests answered by the double,
// the markdown editor, the properties column and the tab strip, all under
// jsdom. Measured on 2026-09-14 inside the full suite: 13.3s for the first
// test (it pays the module init too), 4.5s and 3.7s for the next two, and
// 108ms for the one that short-circuits on a 404. The default 5s budget
// therefore fails whenever the machine is loaded, and passed in isolation,
// which is the shape of a flake rather than of a defect. The budget is
// raised here, in the one file that needs it, instead of globally.
vi.setConfig({ testTimeout: 30_000 })

let host: HTMLDivElement
let root: Root

/** The current route, rendered rather than captured into a variable: a
 *  component that writes to something outside itself during render is
 *  impure, and the lint rules say so. */
function Probe() {
  const { pathname, search } = useLocation()
  return <p className="probe-path">{pathname + search}</p>
}

function path(): string {
  return host.querySelector('.probe-path')?.textContent ?? ''
}

const STATE_ID = '00000000-0000-4000-8000-0000000000aa'
const TASK = {
  id: '7b2ea76f-a08e-460c-854f-1ec265aceaec',
  title: 'Una card',
  description: 'il **corpo** del task',
  state: 'todo',
  state_id: STATE_ID,
  version: 1,
  tags: [],
  checklist: [
    { id: 'c1', text: 'fatto', done: true },
    { id: 'c2', text: 'da fare', done: false },
  ],
}

/** Endpoints whose payload is an OBJECT. Everything else in this screen is
 *  a collection, and the difference is not cosmetic: `/garden/classify`
 *  returns `{tags, links, maturity}` and its panel reads `.tags.length`
 *  straight away. */
const OBJECT_ENDPOINTS = new Set([
  `/tasks/${TASK.id}`,
  '/workspaces/me',
  `/garden/classify/${TASK.id}`,
  '/tasks/escalations',
  '/tasks/decisions',
])
/** What ``GET /tasks/escalations`` returns for a task that never came back. */
const NO_ESCALATION = {
  task_id: TASK.id,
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

/** The detail screen is not one request: it asks for the task, its states,
 *  the tags, the projects, the sibling tasks, the dependencies, the
 *  workspace, the reminders, the notes, the relations and its own
 *  annotations. A double that answers only the first would put the screen
 *  in a permanent loading state and prove nothing, so this answers each by
 *  path with the emptiest shape that endpoint really returns. */
function answerAll(task: unknown = TASK): void {
  fetchMock.mockImplementation((input: unknown) => {
    // The client prefixes every path with /api; the set below names the
    // endpoints, not the mount point.
    const url = new URL(
      typeof input === 'string' ? input : (input as Request).url,
      'http://t',
    ).pathname.replace(/^\/api/, '')
    // Shape matters, not just status: a panel that reads `data.tags.length`
    // crashes on `[]` exactly as it would on a wrong payload in production,
    // which is the contract a double owes: the real one, failure modes included.
    const body = url.startsWith('/garden/classify/')
      ? { tags: [], links: [], maturity: null, signals_used: [] }
      : OBJECT_ENDPOINTS.has(url)
      ? url === `/tasks/${TASK.id}`
        ? task
        : url === '/workspaces/me'
          ? { id: 'w', name: 'W', settings: {} }
          : url === '/tasks/escalations'
            ? NO_ESCALATION
            : url === '/tasks/decisions'
              ? { decisions: [] }
              : { tags: [], links: [], maturity: null, signals_used: [] }
      : url === `/tasks/${TASK.id}/states`
        ? [{ id: STATE_ID, name: 'todo', ord: 0, is_terminal: false }]
        : []
    return Promise.resolve(
      new Response(JSON.stringify(body), {
        status: 200,
        headers: { 'content-type': 'application/json' },
      }),
    )
  })
}

/** A page under the shell's link interception, with a link to the task. */
function Page() {
  useEntityLinks(useNavigate())
  return (
    <>
      <Link to={`/tasks/${TASK.id}`}>row</Link>
      <EntityDialogs />
    </>
  )
}

function mount(at = '/tasks?q=una'): void {
  act(() =>
    root.render(
      <MemoryRouter initialEntries={[at]}>
        <Probe />
        <Routes>
          <Route path="/tasks" element={<Page />} />
          <Route path="/tasks/:id" element={<OpenOver kind="task" />} />
        </Routes>
      </MemoryRouter>,
    ),
  )
}

async function settle(): Promise<void> {
  // The responses land a microtask after the render; act() flushes React,
  // not the network.
  for (let i = 0; i < 3; i++)
    await act(async () => {
      await Promise.resolve()
    })
}

function dialogs(): HTMLElement[] {
  return [...document.querySelectorAll<HTMLElement>('.entity-dialog')]
}

const OPEN = `open=task%3A${TASK.id}`

beforeEach(() => {
  // Every surface in this app runs under RequireAuth, and the workspace
  // header is read from the session: without one the request cannot even
  // be addressed.
  setSession({ token: 't', workspaceId: '00000000-0000-4000-8000-000000000001' })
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

describe('a task opens as a dialog with an address', () => {
  it('a link opens it over the page, keeping the page and its search', async () => {
    answerAll()
    mount()
    const link = host.querySelector('a') as HTMLAnchorElement
    await act(async () => {
      link.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, button: 0 }))
    })
    await settle()
    expect(path()).toBe(`/tasks?q=una&${OPEN}`)
    const [dialog] = dialogs()
    // Named by kind and code, whatever the link said; the title is the
    // screen's own first field.
    expect(dialog.querySelector('.modal__head')?.textContent).toContain(`task ${TASK.id.slice(0, 8)}`)
    expect(dialog.querySelector('input')?.value).toBe('Una card')
    // The screen itself, and no way back to a list that is right behind it.
    expect(dialog.querySelector('.taskdetail__main')).not.toBeNull()
    expect(dialog.querySelector('.taskdetail__back')).toBeNull()
  })

  it('Escape closes it and gives the page its address back', async () => {
    answerAll()
    mount()
    const link = host.querySelector('a') as HTMLAnchorElement
    await act(async () => {
      link.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, button: 0 }))
    })
    await settle()
    await act(async () => {
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }))
    })
    expect(dialogs()).toHaveLength(0)
    expect(path()).toBe('/tasks?q=una')
  })

  it('an old address lands on the list with the dialog open', async () => {
    answerAll()
    mount(`/tasks/${TASK.id}`)
    await settle()
    expect(path()).toBe(`/tasks?${OPEN}`)
    expect(dialogs()).toHaveLength(1)
    // Closing what arrived with the address leaves the list, not the app.
    await act(async () => {
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }))
    })
    expect(path()).toBe('/tasks')
  })

  it('a task its creator handed over renders without asking for it', async () => {
    answerAll()
    seedEntity(TASK.id, TASK)
    mount(`/tasks?${OPEN}`)
    await settle()
    expect(dialogs()[0].querySelector('input')?.value).toBe('Una card')
    const urls = fetchMock.mock.calls.map((c) =>
      new URL(typeof c[0] === 'string' ? c[0] : (c[0] as Request).url, 'http://t').pathname,
    )
    expect(urls).not.toContain(`/api/tasks/${TASK.id}`)
  })

  it('shows close-all only when more than one dialog is stacked and omits the duplicate copy button', async () => {
    answerAll()
    mount(`/tasks?q=una&${OPEN}`)
    await settle()
    expect(dialogs()).toHaveLength(1)
    expect(dialogs()[0].querySelector('.modal__close-all')).toBeNull()
    expect(dialogs()[0].querySelector('.taskdetail__tools .chip--copy')).toBeNull()
    expect(dialogs()[0].querySelector('.entity-dialog__idbadge')).not.toBeNull()
    expect(dialogs()[0].querySelector('.entity-dialog__headslot .taskdetail__headeractions--nav')).not.toBeNull()
    expect(dialogs()[0].querySelector('.entity-dialog__headslot .taskdetail__prioritybar')).not.toBeNull()

    await act(async () => root.unmount())
    root = createRoot(host)
    const second = '11111111-1111-4000-8000-000000000002'
    mount(`/tasks?q=una&${OPEN}&open=task%3A${second}`)
    await settle()
    expect(dialogs()).toHaveLength(2)
    const closeAllBtn = dialogs()[1].querySelector('.modal__close-all') as HTMLButtonElement
    expect(closeAllBtn).not.toBeNull()
    await act(async () => closeAllBtn.click())
    expect(dialogs()).toHaveLength(0)
    expect(path()).toBe('/tasks?q=una')
  })
})
