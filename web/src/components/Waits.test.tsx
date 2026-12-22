import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const { fetchMock } = vi.hoisted(() => {
  const mock = vi.fn()
  globalThis.fetch = mock as unknown as typeof fetch
  return { fetchMock: mock }
})

import { setSession, clearSession } from '../auth/session'
import i18n from '../i18n'
import type { components } from '../shared'
import { QuestionText } from './DecisionRequest'
import { TaskKanban } from './TaskKanban'
import { type EndedWait, useEndWait } from './useEndWait'
import { WaitBadge, WaitNotice } from './Waits'
import type { TaskMoves } from '../lib/taskMoves'

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

type Hold = components['schemas']['Hold']
const calls: string[] = []
let host: HTMLDivElement
let root: Root

const hold = (n: number, over: Partial<Hold> = {}): Hold => ({
  dependency_id: `00000000-0000-4000-8000-00000000000${n}`,
  task_id: `00000000-0000-4000-8000-00000000001${n}`,
  title: `first ${n}`,
  state: 'in_progress',
  type: 'FS',
  reason: 'it reads what that writes',
  set_by: 'ada',
  set_by_agent: false,
  set_at: '2026-12-19T10:00:00Z',
  ...over,
})

beforeEach(async () => {
  await i18n.changeLanguage('it')
  setSession({ token: 't', workspaceId: '00000000-0000-4000-8000-0000000000aa' })
  calls.length = 0
  refuse = null
  fetchMock.mockImplementation(async (input: unknown) => {
    const req = input as Request
    // What the parts around it read for themselves is not this gesture.
    if (req.method === 'GET')
      return new Response('[]', {
        status: 200,
        headers: { 'content-type': 'application/json' },
      })
    calls.push(`${req.method} ${new URL(req.url, 'http://t').pathname.replace(/^\/api/, '')}`)
    if (refuse)
      return new Response(JSON.stringify({ code: 'x', detail: refuse }), {
        status: 409,
        headers: { 'content-type': 'application/json' },
      })
    return req.method === 'DELETE'
      ? new Response(null, { status: 204 })
      : new Response('{}', { status: 200, headers: { 'content-type': 'application/json' } })
  })
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
  clearSession()
  fetchMock.mockReset()
})

/** What a page does: the notice of its task, and the one gesture. */
function Page({ holds, onChanged }: { holds: Hold[]; onChanged: () => void }) {
  const { ask, ui } = useEndWait(onChanged)
  return (
    <>
      <WaitNotice title="second" holds={holds} ask={ask} />
      {ui}
    </>
  )
}

/** A page that ends whichever of these waits is pressed, by its title. */
function Rows({ waits, onChanged }: { waits: EndedWait[]; onChanged: () => void }) {
  const { ask, ui } = useEndWait(onChanged)
  return (
    <>
      {waits.map((w) => (
        <button key={w.id} onClick={() => ask(w)}>
          {w.predecessor_title}
        </button>
      ))}
      {ui}
    </>
  )
}

const wait = (n: number, over: Partial<EndedWait> = {}): EndedWait => ({
  id: hold(n).dependency_id,
  type: 'FS',
  reason: null,
  predecessor_title: `first ${n}`,
  successor_title: 'second',
  holding: true,
  other_holds: 0,
  ...over,
})

let refuse: string | null = null

const render = (node: React.ReactNode) =>
  act(async () => root.render(<MemoryRouter>{node}</MemoryRouter>))
const button = (name: string) =>
  [...document.querySelectorAll('button')].filter((b) => b.textContent === name)
const click = async (b: HTMLElement) => {
  await act(async () => b.click())
  await act(async () => new Promise((r) => setTimeout(r, 0)))
}

describe('a wait, where it is met', () => {
  it('says what the task waits for, why, and who set it, or that nobody recorded why', async () => {
    await render(
      <Page
        holds={[hold(1), hold(2, { type: 'SS', reason: null, set_by_agent: true, set_by: 'bot' })]}
        onChanged={() => {}}
      />,
    )
    const rows = [...host.querySelectorAll('.waitnotice__row')].map((r) => r.textContent ?? '')
    expect(rows[0]).toContain('Non può iniziare: aspetta che finisca first 1 (in_progress)')
    expect(rows[0]).toContain('Perché: «it reads what that writes».')
    expect(rows[0]).toContain('Messa da ada')
    expect(rows[1]).toContain('Non può iniziare: aspetta che inizi first 2')
    expect(rows[1]).toContain('motivo non registrato')
    expect(rows[1]).toContain('Messa da un agente (bot)')
  })

  it('names both tasks and what happens, ends nothing until confirmed, and undoes', async () => {
    const changed = vi.fn()
    await render(<Page holds={[hold(1)]} onChanged={changed} />)
    await click(button('Non aspettare più')[0])
    const dialog = document.querySelector('[role=dialog]')!
    expect(dialog.textContent).toContain('«second» aspetta che finisca «first 1».')
    // Each title is an element of its own, so none can turn the sentence.
    expect([...dialog.querySelectorAll('bdi')].slice(0, 2).map((b) => b.textContent)).toEqual([
      'second',
      'first 1',
    ])
    expect(dialog.textContent).toContain('«second» potrà iniziare subito.')
    expect(calls).toEqual([])

    await click(button('Non aspettare più').at(-1)!)
    expect(calls).toEqual([`DELETE /dependencies/${hold(1).dependency_id}`])
    expect(changed).toHaveBeenCalledTimes(1)
    // The page reads the task again and nothing holds it: the undo stays.
    await render(<Page holds={[]} onChanged={changed} />)
    expect(host.textContent).toContain('«second» non aspetta più «first 1».')
    await click(button('Annulla').at(-1)!)
    expect(calls[1]).toBe('POST /dependencies/restore')
    expect(host.textContent).toBe('')
    // Read again after each act: the page says what is true now.
    expect(changed).toHaveBeenCalledTimes(2)
  })

  it('keeps the undo of each wait ended, not only of the last', async () => {
    await render(<Rows waits={[wait(1), wait(2)]} onChanged={() => {}} />)
    for (const title of ['first 1', 'first 2']) {
      await click(button(title)[0])
      await click(button('Non aspettare più').at(-1)!)
    }
    expect(host.textContent).toContain('«second» non aspetta più «first 1».')
    expect(host.textContent).toContain('«second» non aspetta più «first 2».')
    // The latest is the one in view: the box is cut at the bottom.
    expect(host.querySelector('.waitnotice--ended li')!.textContent).toContain('first 2')
    // The first one, and only it.
    await click(button('Annulla').filter((b) => b.closest('li')?.textContent?.includes('first 1'))[0])
    const body = await (fetchMock.mock.lastCall![0] as Request).clone().json()
    expect(body).toEqual({ dependency_id: wait(1).id })
    expect(host.textContent).not.toContain('non aspetta più «first 1»')
    expect(host.textContent).toContain('non aspetta più «first 2»')
    await click(button('Chiudi').at(-1)!)
    expect(host.textContent).not.toContain('non aspetta più')
  })

  it('shows a refusal where it was met: in the question, and beside the undo', async () => {
    await render(<Rows waits={[wait(1)]} onChanged={() => {}} />)
    await click(button('first 1')[0])
    refuse = 'non si può togliere'
    await click(button('Non aspettare più').at(-1)!)
    expect(document.querySelector('[role=dialog]')!.textContent).toContain(refuse)
    expect(host.textContent).not.toContain('non aspetta più')
    refuse = null
    await click(button('Non aspettare più').at(-1)!)
    refuse = 'ora sarebbe un ciclo'
    await click(button('Annulla').at(-1)!)
    expect(host.querySelector('.waitnotice--ended li')!.textContent).toContain(refuse)
  })

  it('says that nothing changes when this is not what holds the task', async () => {
    await render(<Rows waits={[wait(1, { holding: false })]} onChanged={() => {}} />)
    await click(button('first 1')[0])
    const said = document.querySelector('[role=dialog]')!.textContent
    expect(said).toContain('Ora non cambia niente: non è questo a impedire a «second» di iniziare.')
    expect(said).not.toContain('potrà iniziare subito')
  })

  it('says who put a wait back beside who set it, and whether an agent did', async () => {
    const at = '2026-12-20T10:00:00Z'
    await render(
      <Page
        holds={[
          hold(1, { put_back: { by: 'bot', by_agent: true, at } }),
          hold(2, { put_back: { by: 'ada', by_agent: false, at } }),
          hold(3),
        ]}
        onChanged={() => {}}
      />,
    )
    const rows = [...host.querySelectorAll('.waitnotice__row')].map((r) => r.textContent ?? '')
    expect(rows[0]).toContain('Messa da ada')
    expect(rows[0]).toContain('Rimessa da un agente (bot)')
    expect(rows[1]).toContain('Rimessa da ada')
    expect(rows[2]).not.toContain('Rimessa')
  })

  it('does not promise a start when something else is still waited for', async () => {
    await render(<Page holds={[hold(1), hold(2)]} onChanged={() => {}} />)
    await click(button('Non aspettare più')[0])
    const said = document.querySelector('[role=dialog]')!.textContent
    expect(said).toContain('«second» aspetterà ancora 1 altro task.')
    expect(said).not.toContain('potrà iniziare subito')
  })

  it('puts the whole sentence behind the badge of a list, and nothing on a free task', async () => {
    await render(<WaitBadge holds={[hold(1)]} />)
    expect(host.querySelector('.waitbadge')!.getAttribute('aria-label')).toBe(
      'Non può iniziare: aspetta che finisca first 1 (in_progress)',
    )
    expect(host.textContent).toBe('aspetta first 1')
    await render(<WaitBadge holds={[hold(1), hold(2), hold(3)]} />)
    expect(host.textContent).toBe('aspetta first 1 e altri 2')
    await render(<WaitBadge holds={[]} />)
    expect(host.querySelector('.waitbadge')).toBeNull()
  })
})

describe('the board', () => {
  it('marks the card of a task that waits, and not the others', async () => {
    const task = (id: string, held_back_by: Hold[]) =>
      ({ id, title: id, state_id: 's', state: 'todo', tags: [], held_back_by }) as unknown as
        components['schemas']['TaskOut']
    const state = { id: 's', name: 'todo', ord: 0 } as unknown as
      React.ComponentProps<typeof TaskKanban>['states'][number]
    await render(
      <TaskKanban
        tasks={[task('held', [hold(1)]), task('free', [])]}
        states={[state]}
        graph={{ ready: true, stateById: new Map([[state.id, state]]), nextOf: () => [] }}
        moves={{
          get: () => ({}) as ReturnType<TaskMoves['get']>,
          choose: () => {},
          submit: async () => true,
          decideAndClose: async () => true,
          cancel: () => {},
        }}
      />,
    )
    const badges = [...host.querySelectorAll('.waitbadge')]
    expect(badges.map((b) => b.textContent)).toEqual(['aspetta first 1'])
  })
})

describe('an escalation option', () => {
  it('says that it changes nothing by itself when it carries no act', async () => {
    const said = i18n.t('decisionRequest.recordsOnly')
    const option = (kind: 'act' | 'answer') => ({ key: kind, label: kind, consequence: kind, kind })
    await render(
      <QuestionText
        id="q"
        context=""
        question="?"
        options={[option('act'), option('answer')]}
        recommended="act"
        recommendation=""
        records
        control={(o) => <strong>{o.label}</strong>}
      />,
    )
    const lines = [...host.querySelectorAll('li')].map((l) => (l.textContent ?? '').includes(said))
    expect(lines).toEqual([false, true])
  })
})
