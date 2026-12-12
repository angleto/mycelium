import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { WorkflowsRoute } from './WorkflowsRoute'
import { clearSession, setSession } from '../auth/session'
import type { components } from '../shared'
import '../i18n'
import i18n from '../i18n'

// What a closing state asks of an agent beyond the check (migration 0060,
// docs/adr/0102) is part of the workflow a person edits: the editor shows
// it, and sends it on save. Against a double of the workflow routes.

const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<(...args: unknown[]) => Promise<Response>>()
  globalThis.fetch = fn as unknown as typeof globalThis.fetch
  return fn
})

type State = components['schemas']['StateOut']

const WF = '00000000-0000-4000-8000-0000000000aa'
const state = (id: string, over: Partial<State>): State => ({
  id: `00000000-0000-4000-8000-0000000000${id}`,
  name: id,
  ord: 0,
  is_initial: false,
  is_terminal: false,
  closes_work: false,
  checks_work: false,
  close_evidence: 'check',
  awaits_start: false,
  is_hidden: false,
  description: null,
  ...over,
})
const STATES: State[] = [
  state('01', { name: 'todo', ord: 0, is_initial: true, awaits_start: true }),
  state('02', { name: 'verify', ord: 1, checks_work: true }),
  state('03', { name: 'done', ord: 2, is_terminal: true, closes_work: true }),
  state('04', {
    name: 'duplicated',
    ord: 3,
    is_terminal: true,
    closes_work: true,
    close_evidence: 'duplicate_of',
  }),
]

const patches: unknown[] = []

function json(body: unknown, status = 200): Promise<Response> {
  return Promise.resolve(
    new Response(body === null ? null : JSON.stringify(body), {
      status,
      headers: { 'content-type': 'application/json' },
    }),
  )
}

let host: HTMLDivElement
let root: Root

beforeEach(async () => {
  await i18n.changeLanguage('en')
  setSession({ token: 't', workspaceId: '00000000-0000-4000-8000-000000000001' })
  patches.length = 0
  fetchMock.mockImplementation(async (input: unknown) => {
    const req = input as Request
    const path = new URL(req.url, 'http://t').pathname.replace(/^\/api/, '')
    if (req.method === 'PATCH') {
      patches.push(await req.json())
      return json(null, 204)
    }
    if (path === '/workflows') {
      return json([{ id: WF, name: 'Default', description: null, is_default: true, version: 1 }])
    }
    if (path.endsWith('/states')) return json(STATES)
    return json([])
  })
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
  await act(async () => {
    root.render(
      <MemoryRouter>
        <WorkflowsRoute />
      </MemoryRouter>,
    )
  })
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0))
  })
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
  fetchMock.mockReset()
  clearSession()
})

const button = (name: string) =>
  [...host.querySelectorAll('button')].find((b) => b.textContent === name) as HTMLButtonElement

describe('WorkflowsRoute close evidence', () => {
  it('names what a closing state asks of an agent in the list', () => {
    expect(host.textContent).toContain(`duplicated · ${i18n.t('workflows.terminal')}`)
    expect(host.textContent).toContain(i18n.t('workflows.closeEvidenceDuplicateOf'))
    expect(host.textContent).not.toContain(i18n.t('workflows.closeEvidencePersonDecision'))
  })

  it('edits it and sends it on save', async () => {
    await act(async () => button(i18n.t('workflows.edit')).click())
    const selects = [...host.querySelectorAll('select')].filter((s) =>
      [...s.options].some((o) => o.value === 'person_decision'),
    )
    expect(selects.map((s) => s.value)).toEqual(['check', 'check', 'check', 'duplicate_of'])
    const done = selects[2]
    await act(async () => {
      const set = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value')!.set!
      set.call(done, 'person_decision')
      done.dispatchEvent(new Event('change', { bubbles: true }))
    })
    await act(async () => button(i18n.t('workflows.save')).click())
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0))
    })
    expect(patches).toHaveLength(1)
    const sent = (patches[0] as { states: { name: string; close_evidence: string | null }[] })
      .states
    expect(Object.fromEntries(sent.map((s) => [s.name, s.close_evidence]))).toEqual({
      todo: 'check',
      verify: 'check',
      done: 'person_decision',
      duplicated: 'duplicate_of',
    })
  })
})

// Where a task waits for its start (migration 0088, docs/adr/0113): the
// initial state always does, so its box is ticked and locked; any other is
// the person's to mark, and the mark is sent on save.
describe('WorkflowsRoute awaits start', () => {
  const boxes = () =>
    [...host.querySelectorAll('label')]
      .filter((l) => l.textContent?.includes(i18n.t('workflows.awaitsStart')))
      .map((l) => l.querySelector('input') as HTMLInputElement)

  it('locks the initial state and sends a marked state on save', async () => {
    await act(async () => button(i18n.t('workflows.edit')).click())
    const [todo, verify] = boxes()
    expect(todo.checked).toBe(true)
    expect(todo.disabled).toBe(true)
    expect(verify.checked).toBe(false)
    await act(async () => verify.click())
    await act(async () => button(i18n.t('workflows.save')).click())
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0))
    })
    const sent = (patches[0] as { states: { name: string; awaits_start: boolean | null }[] })
      .states
    expect(Object.fromEntries(sent.map((s) => [s.name, s.awaits_start]))).toEqual({
      todo: true,
      verify: true,
      done: false,
      duplicated: false,
    })
  })
})

// Second verification of task 47f6a1d0: the creation form's box, which no
// test covered (98556b5d), and the edit form when the person moves the
// initial state onto a state the server sent with ``awaits_start: false``.
describe('WorkflowsRoute awaits start, second verification', () => {
  const boxesIn = (scope: ParentNode) =>
    [...scope.querySelectorAll('label')]
      .filter((l) => l.textContent?.includes(i18n.t('workflows.awaitsStart')))
      .map((l) => l.querySelector('input') as HTMLInputElement)

  it('the creation form locks the initial state and sends a marked state', async () => {
    const posts: unknown[] = []
    const answer = fetchMock.getMockImplementation()!
    fetchMock.mockImplementation(async (input: unknown, ...rest: unknown[]) => {
      const req = input as Request
      if (req.method === 'POST') {
        posts.push(await req.clone().json())
        return json({ id: WF, name: 'n', description: null, is_default: false, version: 1 }, 201)
      }
      return answer(input, ...rest)
    })
    await act(async () => button(i18n.t('workflows.newWorkflow')).click())
    const form = [...host.querySelectorAll('form')].find((f) =>
      f.querySelector('input[name="wf-new-default"]'),
    ) as HTMLFormElement
    const [todo, progress, done] = boxesIn(form)
    expect(todo.checked).toBe(true)
    expect(todo.disabled).toBe(true)
    expect(progress.checked).toBe(false)
    expect(progress.disabled).toBe(false)
    await act(async () => progress.click())
    expect(progress.checked).toBe(true)
    const nameInput = form.querySelector('input[required]') as HTMLInputElement
    await act(async () => {
      const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
      set.call(nameInput, 'with-ready')
      nameInput.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await act(async () => form.requestSubmit())
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0))
    })
    expect(posts).toHaveLength(1)
    const sent = (posts[0] as { states: { name: string; awaits_start: boolean | null }[] }).states
    expect(Object.fromEntries(sent.map((s) => [s.name, s.awaits_start]))).toEqual({
      todo: null,
      in_progress: true,
      done: null,
    })
    void done
  })

  // At b27cb353 the box of the new initial state showed ticked and locked,
  // and the save sent ``awaits_start: false`` with ``is_initial: true``,
  // which the server refuses (workflow.initial_must_await_start).
  it('moving the initial state sends what the locked box shows', async () => {
    await act(async () => button(i18n.t('workflows.edit')).click())
    const radios = [...host.querySelectorAll('input[name="wf-edit-default"]')] as HTMLInputElement[]
    await act(async () => radios[1].click())
    const [, verify] = boxesIn(host)
    expect(verify.checked).toBe(true)
    expect(verify.disabled).toBe(true)
    await act(async () => button(i18n.t('workflows.save')).click())
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0))
    })
    const sent = (
      patches[0] as { states: { name: string; is_initial: boolean; awaits_start: boolean | null }[] }
    ).states
    const initial = sent.find((s) => s.is_initial)!
    expect(initial.name).toBe('verify')
    expect(initial.awaits_start).not.toBe(false)
  })
})

// Fourth verification of task 47f6a1d0: the creation form has the same
// path as the edit form. A person unticks a state's box, which writes
// ``awaits_start: false``, then makes that state the initial one: the box
// shows ticked and locked, and the save must not send the false the server
// refuses. Reverting the creation form's ``sentAwaitsStart`` survived every
// test before this one.
describe('WorkflowsRoute awaits start, fourth verification', () => {
  const boxesIn = (scope: ParentNode) =>
    [...scope.querySelectorAll('label')]
      .filter((l) => l.textContent?.includes(i18n.t('workflows.awaitsStart')))
      .map((l) => l.querySelector('input') as HTMLInputElement)

  it('the creation form sends what the locked box shows when the initial state moves', async () => {
    const posts: unknown[] = []
    const answer = fetchMock.getMockImplementation()!
    fetchMock.mockImplementation(async (input: unknown, ...rest: unknown[]) => {
      const req = input as Request
      if (req.method === 'POST') {
        posts.push(await req.clone().json())
        return json({ id: WF, name: 'n', description: null, is_default: false, version: 1 }, 201)
      }
      return answer(input, ...rest)
    })
    await act(async () => button(i18n.t('workflows.newWorkflow')).click())
    const form = [...host.querySelectorAll('form')].find((f) =>
      f.querySelector('input[name="wf-new-default"]'),
    ) as HTMLFormElement
    const [, progress] = boxesIn(form)
    await act(async () => progress.click())
    await act(async () => progress.click())
    expect(progress.checked).toBe(false)
    const radios = [...form.querySelectorAll('input[name="wf-new-default"]')] as HTMLInputElement[]
    await act(async () => radios[1].click())
    expect(progress.checked).toBe(true)
    expect(progress.disabled).toBe(true)
    const nameInput = form.querySelector('input[required]') as HTMLInputElement
    await act(async () => {
      const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
      set.call(nameInput, 'moved-initial')
      nameInput.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await act(async () => form.requestSubmit())
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0))
    })
    expect(posts).toHaveLength(1)
    const sent = (
      posts[0] as { states: { name: string; is_initial: boolean; awaits_start: boolean | null }[] }
    ).states
    const initial = sent.find((s) => s.is_initial)!
    expect(initial.name).toBe('in_progress')
    expect(initial.awaits_start).not.toBe(false)
  })
})
