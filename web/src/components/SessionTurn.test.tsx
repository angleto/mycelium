import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { SessionActions, SessionTasks, SessionTurn } from './SessionTurn'
import { clearSession, setSession } from '../auth/session'
import type { SessionRow } from '../lib/sessionView'
import '../i18n'
import i18n from '../i18n'

// What a session row says about its last turn and what a person can do on
// it (docs/adr/0079 and docs/adr/0078, amendments of 2026-12-08), selected
// by role and accessible name, as assistive technology reaches them:
// - the state and the question of the last answer, the prompt it answered,
//   and the whole answer behind a disclosure;
// - the tasks touched in the last turn with their state now, held or not;
// - "seen" only on a finished turn, and a close only after a confirmation.

const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<(...args: unknown[]) => Promise<Response>>()
  globalThis.fetch = fn as unknown as typeof globalThis.fetch
  return fn
})

const NOW = '2026-12-08T12:00:00Z'
const NOW_MS = Date.parse(NOW)
const MIN_AGO = (m: number) => new Date(NOW_MS - m * 60_000).toISOString()
const SID = '00000000-0000-4000-8000-0000000000e1'
const TASK = '00000000-0000-4000-8000-00000000f0e1'
const REPLY =
  'Stato: consegnato in verify, la CI la lanci tu.\n\n' +
  'Ho misurato i tre casi.\n\n' +
  'Lancio la CI adesso, o aspetti il secondo branch?'

function row(over: Partial<SessionRow> = {}): SessionRow {
  return {
    session_id: SID,
    worker_ids: [],
    agent: 'claude_code',
    agent_name: 'Claude Code',
    reported_by: 'hooks',
    missing_capabilities: [],
    project: 'humus',
    machine: 'lab',
    title: null,
    label: null,
    attention: 'your_turn',
    blocked_on: null,
    attention_since: NOW,
    opened_at: NOW,
    heard_at: NOW,
    group: 'finished_unseen',
    held: [],
    turn: {
      started_at: NOW,
      prompt: 'Consegna il task.',
      reply: REPLY,
      reply_at: NOW,
      status: 'Stato: consegnato in verify, la CI la lanci tu.',
      ask: 'Lancio la CI adesso, o aspetti il secondo branch?',
      asks: true,
    },
    touched: [],
    touched_more: 0,
    seen_at: null,
    can_send: true,
    ...over,
  }
}

let host: HTMLDivElement
let root: Root
let posted: { path: string; body: unknown }[]

// The implicit roles this component relies on, and the explicit ones.
const IMPLICIT: Record<string, string> = {
  button: 'button',
  link: 'a[href]',
  list: 'ul',
  listitem: 'li',
  region: 'section[aria-label]',
  group: 'details, [role="group"]',
  alert: '[role="alert"]',
}
const name = (e: Element) => (e.getAttribute('aria-label') ?? e.textContent ?? '').trim()
const allByRole = (role: string, scope: ParentNode = host) =>
  [...scope.querySelectorAll<HTMLElement>(IMPLICIT[role] ?? `[role="${role}"]`)]
const byRole = (role: string, named: string | RegExp, scope: ParentNode = host) =>
  allByRole(role, scope).find((e) =>
    typeof named === 'string' ? name(e) === named : named.test(name(e)),
  )

async function mount(node: React.ReactNode): Promise<void> {
  await act(async () => {
    root.render(<MemoryRouter>{node}</MemoryRouter>)
  })
}

async function click(el: Element | undefined): Promise<void> {
  expect(el).toBeDefined()
  await act(async () => {
    ;(el as HTMLElement).click()
    await new Promise((r) => setTimeout(r, 0))
  })
}

beforeEach(async () => {
  await i18n.changeLanguage('en')
  setSession({ token: 't', workspaceId: '00000000-0000-4000-8000-000000000001' })
  posted = []
  fetchMock.mockImplementation(async (input: unknown, init?: unknown) => {
    const req = input instanceof Request ? input : new Request(String(input), init as RequestInit)
    posted.push({ path: new URL(req.url).pathname, body: await req.json() })
    return new Response('{}', { status: 200, headers: { 'content-type': 'application/json' } })
  })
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

describe('SessionTurn', () => {
  it('shows the state and the question of the last answer, and the prompt it answered', async () => {
    await mount(<SessionTurn row={row()} name="humus" />)
    const turn = byRole('region', 'The last turn of humus')!
    expect(turn).toBeDefined()
    const lines = [...turn.querySelectorAll('p')].map((p) => p.textContent)
    expect(lines).toContain('You asked: Consegna il task.')
    expect(lines).toContain('Stato: consegnato in verify, la CI la lanci tu.')
    expect(lines).toContain('Lancio la CI adesso, o aspetti il secondo branch?')
    // The middle of the answer is not on the row, only behind the disclosure.
    expect(lines.join('\n')).not.toContain('Ho misurato i tre casi.')
  })

  it('keeps the whole answer behind a closed disclosure', async () => {
    await mount(<SessionTurn row={row()} name="humus" />)
    const whole = byRole('group', /^The whole answer/)! as HTMLDetailsElement
    expect(whole.open).toBe(false)
    expect(whole.querySelector('summary')?.textContent).toBe('The whole answer')
    expect(whole.textContent).toContain('Ho misurato i tre casi.')
  })

  it('says the turn is running when there is no answer yet', async () => {
    const turn = { ...row().turn!, reply: null, reply_at: null, status: null, ask: null, asks: false }
    await mount(<SessionTurn row={row({ turn, attention: 'working', group: 'working' })} name="humus" />)
    const region = byRole('region', 'The last turn of humus')!
    expect(region.textContent).toContain('Working on it: no answer yet.')
    expect(byRole('group', /^The whole answer/)).toBeUndefined()
  })

  it('draws nothing for a session with no turn', async () => {
    await mount(<SessionTurn row={row({ turn: null })} name="humus" />)
    expect(allByRole('region')).toHaveLength(0)
  })

  it('is translated', async () => {
    await i18n.changeLanguage('it')
    await mount(<SessionTurn row={row()} name="humus" />)
    expect(byRole('region', 'L’ultimo turno di humus')).toBeDefined()
    expect(byRole('group', /^La risposta intera/)).toBeDefined()
  })
})

describe('SessionTasks', () => {
  it('lists a task delivered in the last turn with its state, though no longer held', async () => {
    const r = row({
      held: [],
      touched: [
        { task_id: TASK, title: 'Fix the sweep', state: 'verify', escalated: false, touched_at: NOW },
      ],
      touched_more: 2,
    })
    await mount(<SessionTasks row={r} name="humus" now={NOW_MS} />)
    const list = byRole('list', 'Tasks humus touched in its last turn, and those it holds')!
    const link = byRole('link', 'Fix the sweep', list)!
    expect(link.getAttribute('href')).toBe(`/tasks/${TASK}`)
    expect(list.textContent).toContain('Fix the sweep verify')
    expect(list.textContent).toContain('and 2 more')
    expect(host.textContent).not.toContain('No task in its last turn')
  })

  it('says a task waits for a decision, and does not list a held task twice', async () => {
    const r = row({
      held: [{ task_id: TASK, title: 'Fix the sweep', expires_at: NOW, idle_since: NOW, stale: false }],
      touched: [
        { task_id: TASK, title: 'Fix the sweep', state: 'verify', escalated: true, touched_at: NOW },
      ],
    })
    await mount(<SessionTasks row={r} name="humus" now={NOW_MS} />)
    const list = byRole('list', /^Tasks humus touched/)!
    expect(allByRole('link', list)).toHaveLength(1)
    expect(list.textContent).toContain('verify, waiting for a decision')
  })

  it('says how long a stale hold has gone without a write, and only on a stale one', async () => {
    const OTHER = '00000000-0000-4000-8000-00000000f0e2'
    const r = row({
      held: [
        { task_id: TASK, title: 'Fix the sweep', expires_at: NOW, idle_since: MIN_AGO(42), stale: true },
        { task_id: OTHER, title: 'Write the ADR', expires_at: NOW, idle_since: MIN_AGO(5), stale: false },
      ],
      touched: [],
    })
    await mount(<SessionTasks row={r} name="humus" now={NOW_MS} />)
    const items = allByRole('listitem', byRole('list', /^Tasks humus touched/)!)
    expect(items[0].textContent).toBe('Fix the sweep held nothing written on it for 42 min')
    expect(items[1].textContent).toBe('Write the ADR held')
  })

  it('marks a stale hold on a task also touched this turn', async () => {
    const r = row({
      held: [{ task_id: TASK, title: 'Fix the sweep', expires_at: NOW, idle_since: MIN_AGO(31), stale: true }],
      touched: [
        { task_id: TASK, title: 'Fix the sweep', state: 'in_progress', escalated: false, touched_at: NOW },
      ],
    })
    await mount(<SessionTasks row={r} name="humus" now={NOW_MS} />)
    expect(host.textContent).toContain('Fix the sweep in_progress nothing written on it for 31 min')
  })

  it('says a stale hold in Italian', async () => {
    await i18n.changeLanguage('it')
    const r = row({
      held: [{ task_id: TASK, title: 'Fix the sweep', expires_at: NOW, idle_since: MIN_AGO(42), stale: true }],
    })
    await mount(<SessionTasks row={r} name="humus" now={NOW_MS} />)
    expect(host.textContent).toContain('Fix the sweep in mano niente scritto da 42 min')
  })

  it('says so when the last turn touched nothing and nothing is held', async () => {
    await mount(<SessionTasks row={row()} name="humus" now={NOW_MS} />)
    expect(allByRole('list')).toHaveLength(0)
    expect(host.textContent).toBe('No task in its last turn')
  })
})

describe('SessionActions', () => {
  it('marks a finished turn seen', async () => {
    const done = vi.fn()
    await mount(<SessionActions row={row()} name="humus" onDone={done} />)
    await click(byRole('button', 'Mark the last turn of humus as seen'))
    expect(posted).toEqual([{ path: '/api/sessions/seen', body: { session_id: SID } }])
    expect(done).toHaveBeenCalledOnce()
  })

  it('offers no seen mark on a blocked session, which cannot go on whatever was read', async () => {
    await mount(
      <SessionActions row={row({ attention: 'blocked', blocked_on: 'question' })} name="humus" onDone={() => {}} />,
    )
    expect(byRole('button', 'Mark the last turn of humus as seen')).toBeUndefined()
  })

  it('closes only after a confirmation that names the machine', async () => {
    const done = vi.fn()
    await mount(<SessionActions row={row()} name="humus" onDone={done} />)
    await click(byRole('button', 'Close humus'))
    expect(posted).toEqual([]) // nothing sent before the confirmation
    const confirm = byRole('group', 'Close humus')!
    expect(confirm.textContent).toContain('Its process on lab is ended')

    await click(byRole('button', 'Keep it', confirm))
    expect(posted).toEqual([])
    expect(byRole('group', 'Close humus')).toBeUndefined()

    await click(byRole('button', 'Close humus'))
    await click(byRole('button', 'Close it', byRole('group', 'Close humus')!))
    expect(posted).toEqual([{ path: '/api/sessions/request-close', body: { session_id: SID } }])
    expect(done).toHaveBeenCalledOnce()
  })

  it('offers no close on a session the person cannot write to', async () => {
    await mount(<SessionActions row={row({ can_send: false })} name="humus" onDone={() => {}} />)
    expect(byRole('button', 'Close humus')).toBeUndefined()
  })

  it('silences a session and lifts the silence, the button saying which it is', async () => {
    const done = vi.fn()
    await mount(<SessionActions row={row()} name="humus" onDone={done} />)
    const silence = byRole('button', 'Stop humus telling you when it waits for you')!
    expect(silence.getAttribute('aria-pressed')).toBe('false')
    await click(silence)
    expect(posted).toEqual([{ path: '/api/sessions/mute', body: { session_id: SID, muted: true } }])
    expect(done).toHaveBeenCalledOnce()
  })

  it('offers to lift the silence of a silenced session, blocked or not', async () => {
    await mount(
      <SessionActions
        row={row({ muted: true, attention: 'blocked', blocked_on: 'permission', can_send: false })}
        name="humus"
        onDone={() => {}}
      />,
    )
    const lift = byRole('button', 'humus tells you nothing while it waits: lift the silence')!
    expect(lift.getAttribute('aria-pressed')).toBe('true')
    await click(lift)
    expect(posted).toEqual([{ path: '/api/sessions/mute', body: { session_id: SID, muted: false } }])
  })

  it('says why when the server refuses the close', async () => {
    fetchMock.mockImplementation(async () =>
      new Response(JSON.stringify({ detail: 'session not found' }), {
        status: 404,
        headers: { 'content-type': 'application/json' },
      }),
    )
    const done = vi.fn()
    await mount(<SessionActions row={row()} name="humus" onDone={done} />)
    await click(byRole('button', 'Close humus'))
    await click(byRole('button', 'Close it'))
    expect(allByRole('alert')[0]?.textContent).toBe('session not found')
    expect(done).not.toHaveBeenCalled()
  })
})

// A prompt and an answer are whatever a person typed and a model wrote, and
// every member of the workspace reads them: they render as text, never as
// markup or as markdown that becomes a link.
describe('SessionTurn against markup in a prompt or an answer', () => {
  it('renders HTML and markdown links as literal text', async () => {
    const evil = '<img src=x onerror="window.__pwned=1"><a href="javascript:alert(1)">x</a>'
    const md = '[clicca](javascript:alert(1)) ![i](https://example.test/t.png) **grassetto**'
    await mount(
      <SessionTurn
        row={row({
          turn: {
            started_at: NOW,
            prompt: evil,
            reply: `${md}\n\n${evil}`,
            reply_at: NOW,
            status: md,
            ask: evil,
            asks: false,
          },
        })}
        name="humus"
      />,
    )
    const turn = byRole('region', 'The last turn of humus')!
    expect(turn).toBeDefined()
    expect(turn.querySelector('img')).toBeNull()
    expect(turn.querySelector('a')).toBeNull()
    expect(turn.querySelector('strong, b')).toBeNull()
    expect((window as unknown as { __pwned?: number }).__pwned).toBeUndefined()
    expect(turn.textContent).toContain('<img src=x onerror=')
    expect(turn.textContent).toContain('[clicca](javascript:alert(1))')
  })
})
