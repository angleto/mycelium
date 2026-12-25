import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { SessionsRoute } from './SessionsRoute'
import { SessionsSummary } from '../components/SessionsSummary'
import { __resetSessions, refreshSessions } from '../lib/useSessions'
import { clearSession, setSession } from '../auth/session'
import type { components } from '../shared'
import '../i18n'
import i18n from '../i18n'

// What the sessions page promises a person (docs/adr/0078), against a double
// of GET /sessions that answers the server's contract:
// - who is waiting comes first, in the server's order, each in words;
// - the tasks a session holds are links, and no id is ever shown;
// - sessions that went quiet are folded away, not mixed in;
// - with nothing reporting, the page says how to connect a machine;
// - a failed refresh keeps what was read and says so, instead of emptying;
// - the top-bar count exists only while somebody waits.

const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<(...args: unknown[]) => Promise<Response>>()
  globalThis.fetch = fn as unknown as typeof globalThis.fetch
  return fn
})

type Page = components['schemas']['SessionsPage']
type Row = components['schemas']['SessionRowOut']

const NOW = '2026-11-26T12:00:00Z'
const ago = (sec: number) => new Date(Date.parse(NOW) - sec * 1000).toISOString()
const UUID_RE = /[0-9a-f]{8}-[0-9a-f]{4}-/

function row(id: string, over: Partial<Row>): Row {
  return {
    session_id: `00000000-0000-4000-8000-0000000000${id}`,
    worker_ids: [`00000000-0000-4000-8000-0000000001${id}`],
    agent: 'claude_code',
    agent_name: 'Claude Code',
    reported_by: 'hooks',
    missing_capabilities: [],
    project: null,
    machine: 'lab',
    title: null,
    label: null,
    attention: 'working',
    blocked_on: null,
    attention_since: ago(600),
    opened_at: ago(7200),
    heard_at: ago(10),
    group: 'working',
    held: [],
    turn: null,
    touched: [],
    touched_more: 0,
    seen_at: null,
    can_send: false,
    ...over,
  }
}

function page(rows: Row[]): Page {
  const count = (g: Row['group']) => rows.filter((r) => r.group === g).length
  return {
    sessions: rows,
    counts: {
      asks_you: count('asks_you'),
      finished_unseen: count('finished_unseen'),
      working: count('working'),
      seen: count('seen'),
      quiet: count('quiet'),
    },
    quiet_after_seconds: 900,
    stale_hold_after_seconds: 1800,
    now: NOW,
  }
}

const FULL = page([
  row('a1', {
    project: 'symbolum',
    attention: 'blocked',
    blocked_on: 'permission',
    attention_since: ago(12 * 60),
    group: 'asks_you',
  }),
  row('a2', {
    project: 'kiwi',
    attention: 'your_turn',
    attention_since: ago(3 * 3600),
    group: 'finished_unseen',
    held: [
      {
        task_id: '00000000-0000-4000-8000-00000000f001',
        title: 'Fix the lease sweep',
        expires_at: ago(-600),
        idle_since: ago(45 * 60),
        stale: true,
      },
    ],
  }),
  row('a3', { project: 'humus', attention_since: ago(40 * 60) }),
  row('a4', { session_id: null, agent: 'unknown', attention: null, attention_since: null, label: 'other-client' }),
  row('a5', { project: 'mycelium', group: 'quiet', heard_at: ago(25 * 60) }),
])

let answer: () => Promise<Response>
const ok = (p: Page) => () =>
  Promise.resolve(new Response(JSON.stringify(p), { status: 200, headers: { 'content-type': 'application/json' } }))
const fail = () => Promise.resolve(new Response('{}', { status: 502 }))

let host: HTMLDivElement
let root: Root

async function settle(): Promise<void> {
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0))
  })
}

async function mount(node: React.ReactNode): Promise<void> {
  await act(async () => {
    root.render(<MemoryRouter>{node}</MemoryRouter>)
  })
  await settle()
}

const text = (sel: string) => [...host.querySelectorAll(sel)].map((e) => e.textContent ?? '')

beforeEach(async () => {
  await i18n.changeLanguage('en')
  setSession({ token: 't', workspaceId: '00000000-0000-4000-8000-000000000001' })
  __resetSessions()
  answer = ok(FULL)
  fetchMock.mockImplementation(() => answer())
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

describe('SessionsRoute', () => {
  it('puts what asks the person first, then what finished, each state in words', async () => {
    await mount(<SessionsRoute />)
    expect(text('h2')).toEqual(['Asks you something · 1', 'Finished, not seen · 1', 'Working · 2'])
    const asks = host.querySelector('section[aria-labelledby="sessions-asks-you"]')!
    expect([...asks.querySelectorAll('.sessionrow__name')].map((e) => e.textContent)).toEqual([
      'symbolum',
    ])
    expect(asks.textContent).toContain('Waiting for a permission · 12 min')
    const finished = host.querySelector('section[aria-labelledby="sessions-finished"]')!
    expect(finished.textContent).toContain('kiwi')
    expect(finished.textContent).toContain('Finished, waiting for your next instruction · 3 h')
    expect(host.textContent).toContain('Working · 40 min')
    expect(host.textContent).toContain('Not reporting (another client)')
  })

  it('links the tasks a session holds and never shows an id', async () => {
    await mount(<SessionsRoute />)
    const link = [...host.querySelectorAll('a')].find((a) => a.textContent === 'Fix the lease sweep')
    expect(link?.getAttribute('href')).toBe('/tasks/00000000-0000-4000-8000-00000000f001')
    // Hrefs may carry ids; what a person reads must not.
    expect(host.textContent).not.toMatch(UUID_RE)
  })

  it('says a held task has gone without a write, measured on the server clock', async () => {
    await mount(<SessionsRoute />)
    const item = [...host.querySelectorAll('li')].find((li) =>
      li.textContent?.startsWith('Fix the lease sweep'),
    )
    expect(item?.textContent).toBe('Fix the lease sweep held nothing written on it for 45 min')
  })

  it('shows which waiting sessions tell the person, and sends a new choice', async () => {
    answer = ok({ ...FULL, alerts: 'blocked' })
    const posts: { path: string; body: unknown }[] = []
    fetchMock.mockImplementation(async (input: unknown, init?: unknown) => {
      const req = input instanceof Request ? input : new Request(String(input), init as RequestInit)
      const path = new URL(req.url).pathname
      if (req.method === 'POST') {
        posts.push({ path, body: await req.json() })
        return new Response(JSON.stringify({ level: 'none' }), {
          headers: { 'content-type': 'application/json' },
        })
      }
      return answer()
    })
    await mount(<SessionsRoute />)
    const select = host.querySelector<HTMLSelectElement>('.sessionspage__alerts select')!
    expect(select.value).toBe('blocked')
    expect([...select.options].map((o) => o.textContent)).toEqual([
      'every session',
      'only those that cannot go on',
      'never',
    ])
    await act(async () => {
      select.value = 'none'
      select.dispatchEvent(new Event('change', { bubbles: true }))
    })
    await settle()
    expect(posts).toEqual([{ path: '/api/sessions/alerts', body: { level: 'none' } }])
  })

  it('folds the sessions that went quiet away from the working ones', async () => {
    await mount(<SessionsRoute />)
    const quiet = host.querySelector('details')!
    expect(quiet.open).toBe(false)
    expect(quiet.querySelector('summary')?.textContent).toBe('Gone quiet · 1')
    expect(quiet.textContent).toContain('No news for 25 min')
  })

  it('says when a successor of a reset waits for a prompt, and only then', async () => {
    answer = ok(
      page([
        row('w1', { project: 'cleared', attention: 'your_turn', group: 'asks_you', successor_waiting: true }),
        row('w2', { project: 'plain', attention: 'your_turn', group: 'finished_unseen' }),
      ]),
    )
    await mount(<SessionsRoute />)
    const items = [...host.querySelectorAll('li.sessionrow')]
    expect(items.map((li) => li.textContent?.includes('Successor waiting for a prompt'))).toEqual([true, false])
  })

  it('tells a person with no reporting session how to connect a machine', async () => {
    answer = ok(page([]))
    await mount(<SessionsRoute />)
    expect(host.querySelector('code')?.textContent).toBe('mycelium session install-hooks --apply')
    expect(host.querySelectorAll('h2')).toHaveLength(0)
  })

  it('keeps what it read when a refresh fails, and says so', async () => {
    await mount(<SessionsRoute />)
    answer = fail
    await act(async () => {
      await refreshSessions()
    })
    expect(host.querySelector('[role="status"]')?.textContent).toMatch(/latest refresh failed/)
    expect(host.textContent).toContain('symbolum')
  })

  it('says it could not read rather than claiming nobody is waiting', async () => {
    answer = fail
    await mount(<SessionsRoute />)
    expect(host.querySelector('[role="status"]')?.textContent).toMatch(/Could not read/)
    expect(host.textContent).not.toContain('No session asks you anything')
  })
})

describe('SessionsSummary', () => {
  it('is one line on the board, linking to the page', async () => {
    await mount(<SessionsSummary />)
    const link = host.querySelector('a[href="/sessions"]')!
    expect(link.textContent).toBe('5 sessions · 1 waiting for you →')
  })
})

describe('writing to a session', () => {
  const SID = '00000000-0000-4000-8000-0000000000c1'
  const json = (body: unknown, status = 200) =>
    Promise.resolve(
      new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } }),
    )
  let sent: unknown[]
  let mine: components['schemas']['SessionMessageOut'][]
  let refuse: boolean

  beforeEach(() => {
    sent = []
    mine = []
    refuse = false
    const sessions = page([
      row('c1', { project: 'steer', attention: 'your_turn', group: 'finished_unseen', can_send: true }),
      row('c2', { project: 'other', can_send: false }),
    ])
    fetchMock.mockImplementation((input: unknown, init?: unknown) => {
      const req = input instanceof Request ? input : new Request(String(input), init as RequestInit)
      const path = new URL(req.url).pathname
      if (path.endsWith('/sessions/messages')) return json({ messages: mine })
      if (path.endsWith('/sessions/send')) {
        return req.json().then((b: unknown) => {
          sent.push(b)
          if (refuse) return json({ detail: 'its host runs no relay for it on its machine' }, 422)
          mine = [
            {
              id: '00000000-0000-4000-8000-0000000000d1',
              session_id: SID,
              kind: 'text',
              body: 'rebase onto 2.4',
              status: 'queued',
              status_since: NOW,
              created_at: NOW,
              failure: null,
            },
          ]
          return json(mine[0])
        })
      }
      return json(sessions)
    })
  })

  const box = () => host.querySelector<HTMLInputElement>('input[aria-label="Write to steer"]')
  const button = () =>
    [...host.querySelectorAll<HTMLButtonElement>('button')].find((b) => b.textContent === 'Send')

  async function type(value: string) {
    await act(async () => {
      const input = box()!
      const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
      set.call(input, value)
      input.dispatchEvent(new Event('input', { bubbles: true }))
    })
  }

  it('offers a composer only on a session that can receive', async () => {
    await mount(<SessionsRoute />)
    expect(box()).not.toBeNull()
    expect(host.querySelector('input[aria-label="Write to other"]')).toBeNull()
    expect(host.querySelectorAll('input[type="text"]')).toHaveLength(1)
  })

  it('sends what was typed, clears the line, and shows the message waiting', async () => {
    await mount(<SessionsRoute />)
    expect(button()!.disabled).toBe(true) // nothing to send yet
    await type('rebase onto 2.4')
    await act(async () => {
      button()!.click()
    })
    await settle()
    await settle()

    expect(sent).toEqual([{ session_id: SID, body: 'rebase onto 2.4' }])
    expect(box()!.value).toBe('')
    const list = host.querySelector('ul[aria-label="Your last messages to steer"]')!
    expect(list.textContent).toContain('rebase onto 2.4')
    expect(list.textContent).toContain('Waiting to be delivered')
  })

  it('keeps the text and says why when the server refuses', async () => {
    refuse = true
    await mount(<SessionsRoute />)
    await type('rebase onto 2.4')
    await act(async () => {
      button()!.click()
    })
    await settle()

    expect(host.querySelector('[role="alert"]')?.textContent).toBe(
      'its host runs no relay for it on its machine',
    )
    expect(box()!.value).toBe('rebase onto 2.4')
  })
})

// The projects of the restart experiment (docs/adr/0119): the person sees
// them, adds one and removes one, against a double of the three endpoints
// that keeps the list the way the server does. Observed failing (vitest,
// 1 failed) on 2026-12-12 against each mutation, applied alone: the remove
// button posting to authorize; no reload after a change; a refused add
// clearing the name.
describe('the restart experiment', () => {
  const json = (body: unknown, status = 200) =>
    Promise.resolve(
      new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } }),
    )
  let projects: string[]
  let posted: { path: string; body: unknown }[]

  beforeEach(() => {
    projects = ['mycelium']
    posted = []
    fetchMock.mockImplementation((input: unknown, init?: unknown) => {
      const req = input instanceof Request ? input : new Request(String(input), init as RequestInit)
      const path = new URL(req.url).pathname
      if (path.endsWith('/sessions/reset-projects')) return json({ projects })
      if (path.includes('/sessions/reset-projects/')) {
        return req.json().then((b: { project: string }) => {
          posted.push({ path, body: b })
          if (b.project === 'x'.repeat(5)) return json({ detail: 'refused' }, 422)
          projects = path.endsWith('/authorize')
            ? [...new Set([...projects, b.project])].sort()
            : projects.filter((p) => p !== b.project)
          return json({ projects })
        })
      }
      return json(page([]))
    })
  })

  const list = () => host.querySelector('ul[aria-label="Projects in the restart experiment"]')
  const input = () =>
    host.querySelector<HTMLInputElement>('input[aria-label="Project to add to the restart experiment"]')!

  async function type(value: string) {
    await act(async () => {
      const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
      set.call(input(), value)
      input().dispatchEvent(new Event('input', { bubbles: true }))
    })
  }

  async function click(button: HTMLButtonElement) {
    await act(async () => {
      button.click()
    })
    await settle()
    await settle()
  }

  it('lists the projects, adds one and removes one', async () => {
    await mount(<SessionsRoute />)
    expect(list()?.textContent).toContain('mycelium')

    await type('  humus ')
    const add = [...host.querySelectorAll<HTMLButtonElement>('button')].find((b) => b.textContent === 'Add')!
    await click(add)
    expect(posted).toEqual([{ path: '/api/sessions/reset-projects/authorize', body: { project: 'humus' } }])
    expect(list()?.textContent).toContain('humus')
    expect(input().value).toBe('')

    await click(host.querySelector<HTMLButtonElement>('button[aria-label="Remove mycelium from the restart experiment"]')!)
    expect(posted[1]).toEqual({ path: '/api/sessions/reset-projects/revoke', body: { project: 'mycelium' } })
    expect(list()?.textContent).not.toContain('mycelium')
  })

  it('says why when the server refuses, and keeps the name', async () => {
    await mount(<SessionsRoute />)
    await type('xxxxx')
    const add = [...host.querySelectorAll<HTMLButtonElement>('button')].find((b) => b.textContent === 'Add')!
    await click(add)
    expect(host.querySelector('.sessionspage__resets [role="alert"]')?.textContent).toBe('refused')
    expect(input().value).toBe('xxxxx')
  })
})

describe('closing a session', () => {
  type Close = components['schemas']['SessionCloseOut']
  const ID = '00000000-0000-4000-8000-0000000000a3'
  const open = () => row('a3', { project: 'humus', can_send: true })
  const close = (over: Partial<Close>): Close => ({
    session_id: ID,
    agent: 'claude_code',
    agent_name: 'Claude Code',
    project: 'humus',
    machine: 'lab',
    title: null,
    label: null,
    asked_at: ago(5),
    status: 'queued',
    status_since: ago(5),
    failure: null,
    closed_at: null,
    freed: [],
    held: [],
    ...over,
  })
  const shown = async (rows: Row[], closes: Close[]) => {
    answer = ok({ ...page(rows), closes })
    await act(async () => {
      await refreshSessions()
    })
  }
  const progress = () => host.querySelector('li.sessionrow [role="status"]')
  const offered = () =>
    [...host.querySelectorAll('button')].some((b) => b.getAttribute('aria-label') === 'Close humus')

  beforeEach(() => {
    fetchMock.mockImplementation((input: unknown) => {
      const url = input instanceof Request ? input.url : String(input)
      if (!new URL(url).pathname.endsWith('/sessions/messages')) return answer()
      return Promise.resolve(
        new Response('{"messages": []}', { headers: { 'content-type': 'application/json' } }),
      )
    })
  })

  // Seen failing before task 32f751d7: nothing on the row said a close had
  // been asked, and once closed the page said nothing at all.
  it('says on the row where the close stands, in the region that was there before', async () => {
    answer = ok(page([open()]))
    await mount(<SessionsRoute />)
    const region = progress()
    expect(region?.textContent).toBe('')
    expect(offered()).toBe(true)

    await shown([open()], [close({})])
    expect(progress()).toBe(region)
    expect(region?.textContent).toMatch(
      /^Close requested at \d\d:\d\d [AP]M\. lab has not taken it yet\.$/,
    )
    expect(offered()).toBe(false)

    await shown([open()], [close({ status: 'claimed' })])
    expect(region?.textContent).toBe('lab is ending the session.')
    await shown([open()], [close({ status: 'uncertain', status_since: ago(180) })])
    expect(region?.textContent).toContain('has not said how it ended')
  })

  it('says after a minute that nobody took the request, and what else can be done', async () => {
    answer = ok({ ...page([open()]), closes: [close({ status_since: ago(120) })] })
    await mount(<SessionsRoute />)
    expect(progress()?.textContent).toMatch(/2 min.* ago and lab has not taken it/)
    expect(progress()?.textContent).toContain('take its tasks back one by one')
  })

  it('says why a close failed, and offers it again', async () => {
    answer = ok({
      ...page([open()]),
      closes: [close({ status: 'failed', failure: 'still_running' })],
    })
    await mount(<SessionsRoute />)
    expect(progress()?.textContent).toBe('Not closed: its process did not stop when asked.')
    expect(offered()).toBe(true)
    await shown([open()], [close({ status: 'failed', failure: 'no permission' })])
    expect(progress()?.textContent).toBe('Not closed: no permission')
    await shown([open()], [close({ status: 'failed' })])
    expect(progress()?.textContent).toBe('Not closed, and the machine did not say why.')
  })

  it('says it is closed and which tasks it freed, when the row is no longer there', async () => {
    answer = ok({ ...page([open()]), closes: [close({ status: 'claimed' })] })
    await mount(<SessionsRoute />)
    await shown(
      [],
      [
        close({
          status: 'delivered',
          closed_at: ago(1),
          freed: [{ task_id: '00000000-0000-4000-8000-00000000f001', title: 'Fix the lease sweep' }],
        }),
      ],
    )
    const said = host.querySelector('ul[aria-label="Sessions just closed"]')
    expect(said?.closest('[role="status"]')).not.toBeNull()
    expect(said?.textContent).toMatch(/^humus closed at \d\d:\d\d [AP]M\. It freed one task: Fix the lease sweep/)
    expect(said?.querySelector('a')?.getAttribute('href')).toBe(
      '/tasks/00000000-0000-4000-8000-00000000f001',
    )
    expect(said?.textContent).not.toContain('stays held')

    await shown(
      [],
      [
        close({
          status: 'not_delivered',
          closed_at: ago(1),
          held: [
            {
              task_id: '00000000-0000-4000-8000-00000000f001',
              title: 'Fix the lease sweep',
              expires_at: ago(-600),
              idle_since: ago(20),
              stale: false,
            },
          ],
        }),
      ],
    )
    expect(host.textContent).toContain('One task stays held until its deadline: Fix the lease sweep')
    await shown([], [close({ status: 'delivered', closed_at: ago(1) })])
    expect(host.textContent).toContain('It held no task.')
  })
})

describe('SessionsRoute multi-harness rows', () => {
  it('shows host, model, and missing capabilities on each session row', async () => {
    answer = ok(
      page([
        row('b1', {
          agent: 'agy',
          agent_name: 'Antigravity (agy)',
          project: 'mycelium',
          model: 'gemini-4-neon-high',
          missing_capabilities: ['live_registry', 'wake', 'hub_session_id'],
          attention: 'your_turn',
          group: 'finished_unseen',
        }),
        row('b2', {
          agent: 'codex',
          agent_name: 'Codex',
          project: 'humus',
          model: 'gpt-5-codex',
          missing_capabilities: ['live_registry', 'wake', 'hub_session_id'],
          attention: 'blocked',
          blocked_on: 'permission',
          group: 'asks_you',
        }),
      ]),
    )
    await mount(<SessionsRoute />)
    const metas = text('.sessionrow__meta')
    expect(metas.some((m) => m.includes('Antigravity (agy)') && m.includes('gemini-4-neon-high') && m.includes('wake unavailable'))).toBe(true)
    expect(metas.some((m) => m.includes('Codex') && m.includes('gpt-5-codex') && m.includes('wake unavailable'))).toBe(true)
  })
})
