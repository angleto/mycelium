import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import { TodayRoute } from './TodayRoute'
import { TodayBadge } from '../components/TodayBadge'
import { __resetToday } from '../lib/useToday'
import { clearSession, setSession } from '../auth/session'
import type { components } from '../shared'
import '../i18n'
import i18n from '../i18n'

// What Oggi promises a person (task dae41bb8), against a double of GET
// /today that answers the server's contract:
// - the groups come in the server's order with the server's words, and an
//   empty group is not drawn;
// - a row resolves where it is: its act is posted, and the page reads again;
// - an entity opens as a dialog over the page, a comment at its anchor;
// - the badge counts what the server counts (the first group only), links
//   to Oggi, is marked blocked when the server says so, and is absent at 0.

const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<(...args: unknown[]) => Promise<Response>>()
  globalThis.fetch = fn as unknown as typeof globalThis.fetch
  return fn
})

type Page = components['schemas']['TodayOut']
type Item = components['schemas']['TodayItem']

const NOW = '2026-12-13T12:00:00Z'
const ago = (sec: number) => new Date(Date.parse(NOW) - sec * 1000).toISOString()
const TASK = '00000000-0000-4000-8000-00000000a001'
const NOTE = '00000000-0000-4000-8000-00000000b001'
const ANN = '00000000-0000-4000-8000-00000000c001'
const CONF = '00000000-0000-4000-8000-00000000d001'
const ASKED = '00000000-0000-4000-8000-00000000d002'

type Decision = components['schemas']['mycelium_core__operations__decisions__DecisionOut']

const RUN = { operation: 'tasks.set_budget', summary: 'Set the budget', description: '', fields: [], terms: { hourly_rate: '40.00 EUR' } }
const ROW = 'Run this act: Set the budget “Fix it” (@15457fa8)'

function decision(id: string, question: string): Decision {
  return {
    id,
    subject: id === CONF ? 'act' : 'escalation',
    escalation_id: null,
    session_id: null,
    task: null,
    context: 'The task spent its budget.',
    question,
    options: [
      { key: 'k-run', kind: 'act', label: 'Set it', consequence: 'The budget is set now, as yours.', act: id === CONF ? RUN : null },
      { key: 'k-no', kind: 'answer', label: 'Leave it', consequence: 'Nothing runs.', act: null },
    ],
    recommended: 'Set it',
    recommendation: 'It is what the agent needs.',
    admits_other: false,
    digest: 'abc',
    status: 'open',
    answer: null,
    asked_by: 'agent',
    asker: [{ text: 'agent', theirs: false }],
    worker: null,
    about: id === CONF ? [{ text: '“Fix it” (@15457fa8)', theirs: false }] : [],
    created_at: ago(600),
    revised_at: null,
    expires_at: ago(-3600),
    url: '',
  }
}

function item(over: Partial<Item> & Pick<Item, 'kind' | 'group'>): Item {
  return { label: over.kind, title: '', actions: ['open'], ...over }
}

function page(over: Partial<Page> = {}): Page {
  return {
    groups: [
      {
        key: 'asks_you',
        title: 'Asks you something',
        items: [
          item({
            kind: 'confirmation',
            group: 'asks_you',
            label: 'Confirmation',
            title: 'Set the budget of Fix it',
            since: ago(600),
            actions: ['open', 'confirm', 'decline'],
            decision: decision(CONF, 'Set the budget of Fix it'),
          }),
          item({
            kind: 'verify',
            group: 'asks_you',
            label: 'To verify',
            title: 'Task to verify',
            since: ago(1200),
            task_id: TASK,
          }),
        ],
        more: [],
      },
      {
        key: 'addressed_to_you',
        title: 'Addressed to you',
        items: [
          item({
            kind: 'comment',
            group: 'addressed_to_you',
            label: 'Comment',
            title: 'Commented task',
            detail: 'Is this right?',
            actions: ['open', 'resolve'],
            task_id: TASK,
            annotation_id: ANN,
            comment: {
              kind: 'comment',
              body: 'Is this right?',
              version: 3,
              doc_kind: 'task_description',
            },
          }),
        ],
        more: [{ kind: 'offer', count: 4, capped: false, label: '4 more' }],
      },
      { key: 'finished_unseen', title: 'Finished, not seen', items: [], more: [] },
      {
        key: 'agenda',
        title: 'Today on the agenda',
        items: [
          item({
            kind: 'work_closed',
            group: 'agenda',
            label: 'Work closed',
            title: 'A note',
            actions: ['open', 'archive'],
            note_id: NOTE,
            version: 7,
          }),
        ],
        more: [],
      },
    ],
    asks_you: 2,
    blocked: false,
    language: 'en',
    empty: 'Nothing waits for you.',
    now: NOW,
    ...over,
  }
}

const json = (body: unknown, status = 200) =>
  Promise.resolve(
    new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } }),
  )

let current: Page
let asked: boolean
let posted: { path: string; body: unknown }[]
let host: HTMLDivElement
let root: Root
// Where the router stands, rendered rather than written to a variable from
// the render: a component may not reassign what lives outside it.
function Where() {
  return <output aria-label="location">{useLocation().search}</output>
}
const seenSearch = () => host.querySelector('output[aria-label="location"]')?.textContent ?? ''

async function settle(): Promise<void> {
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0))
  })
}

async function mount(node: React.ReactNode): Promise<void> {
  await act(async () => {
    root.render(
      <MemoryRouter initialEntries={['/today']}>
        <Routes>
          <Route
            path="*"
            element={
              <>
                {node}
                <Where />
              </>
            }
          />
        </Routes>
      </MemoryRouter>,
    )
  })
  await settle()
}

const text = (sel: string) => [...host.querySelectorAll(sel)].map((e) => e.textContent ?? '')
const button = (label: string) =>
  [...host.querySelectorAll('button')].find((b) => b.textContent === label) as HTMLButtonElement

beforeEach(async () => {
  await i18n.changeLanguage('en')
  setSession({ token: 't', workspaceId: '00000000-0000-4000-8000-000000000001' })
  __resetToday()
  current = page()
  asked = true
  posted = []
  fetchMock.mockImplementation((input: unknown, init?: unknown) => {
    const req = input instanceof Request ? input : new Request(String(input), init as RequestInit)
    const path = new URL(req.url).pathname
    if (path.endsWith('/today')) return json(current)
    if (req.method === 'GET' && path === `/api/decisions/${ASKED}`) {
      return asked ? json(decision(ASKED, 'Raise the budget?')) : json({ code: 'decision.not_found' }, 404)
    }
    return req.text().then((b) => {
      posted.push({ path, body: b ? JSON.parse(b) : null })
      return json({})
    })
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

describe('TodayRoute', () => {
  it('draws the groups in the server order with its words, leaving empty ones out', async () => {
    await mount(<TodayRoute />)
    expect(text('h2')).toEqual(['Asks you something', 'Addressed to you', 'Today on the agenda'])
    expect(text('.todaygroup--asks_you .todayrow__title')).toEqual([
      ROW,
      'Task to verify',
    ])
    expect(host.textContent).toContain('4 more')
  })

  it('answers a proposed act from its row, by key with the digest, and reads again', async () => {
    await mount(<TodayRoute />)
    const reads = fetchMock.mock.calls.length
    current = page({ groups: page().groups.map((g) => (g.key === 'asks_you' ? { ...g, items: g.items.slice(1) } : g)) })
    const link = [...host.querySelectorAll('a.todayrow__title')].find(
      (a) => a.textContent === ROW,
    )
    expect(link?.getAttribute('href')).toBe(`/decisions/${CONF}`)
    await act(async () => {
      button('Set it').click()
    })
    await settle()
    expect(posted).toEqual([
      { path: '/api/decisions/answer', body: { decision_id: CONF, digest: 'abc', key: 'k-run', params: null, terms: RUN.terms } },
    ])
    expect(fetchMock.mock.calls.length).toBeGreaterThan(reads + 1)
    expect(host.textContent).not.toContain(ROW)
  })

  // The row is Oggi's and the request under it reads itself again: without
  // Oggi reading too, the row kept the terms that were refused (observed
  // failing with onReread left out, 2026-12-22).
  it("shows a refused act's current terms on its row", async () => {
    const at = (rate: string): Decision => ({
      ...decision(CONF, 'Set the budget of Fix it'),
      about: [{ text: `Hourly rate: ${rate}`, theirs: false }],
    })
    const withRate = (rate: string) =>
      page({
        groups: page().groups.map((g) => ({
          ...g,
          items: g.items.map((i) => (i.kind === 'confirmation' ? { ...i, decision: at(rate) } : i)),
        })),
      })
    current = withRate('40.00 EUR')
    const others = fetchMock.getMockImplementation()
    fetchMock.mockImplementation((input: unknown, init?: unknown) => {
      const { pathname } = new URL(input instanceof Request ? input.url : String(input))
      if (pathname === '/api/decisions/answer') {
        const changes = 'Hourly rate: 60.00 EUR (it was 40.00 EUR)'
        return Promise.resolve(
          new Response(JSON.stringify({ code: 'decision.terms_changed', params: { changes } }), {
            status: 409,
            headers: { 'content-type': 'application/json' },
          }),
        )
      }
      if (pathname === `/api/decisions/${CONF}`) return json(at('60.00 EUR'))
      return others!(input, init)
    })
    await mount(<TodayRoute />)
    expect(text('.todaygroup--asks_you .todayrow__title')[0]).toContain('40.00 EUR')
    current = withRate('60.00 EUR')
    await act(async () => {
      button('Set it').click()
    })
    await settle()
    expect(text('.todaygroup--asks_you .todayrow__title')[0]).toContain('60.00 EUR')
    expect(host.querySelector('[role="alert"]')?.textContent).toContain('it was 40.00 EUR')
  })

  it("answers an escalation's question on its row only for the person it asks", async () => {
    const escalation = item({
      kind: 'escalation',
      group: 'asks_you',
      label: 'Escalation',
      title: 'Fix it',
      actions: ['open', 'decide'],
      task_id: TASK,
      escalation: { reason: 'budget', question: 'Raise the budget?', decision_id: ASKED },
    })
    current = page({
      groups: page().groups.map((g) => (g.key === 'asks_you' ? { ...g, items: [escalation] } : g)),
    })
    await mount(<TodayRoute />)
    await settle()
    const row = host.querySelector('li[data-kind="escalation"]')!
    expect([...row.querySelectorAll('button')].map((b) => b.textContent)).toEqual(['Set it', 'Leave it'])

    act(() => root.unmount())
    root = createRoot(host)
    asked = false
    __resetToday()
    await mount(<TodayRoute />)
    await settle()
    expect(host.querySelector('li[data-kind="escalation"]')!.querySelectorAll('button')).toHaveLength(0)
  })

  it('resolves a comment and archives a closed note with the versions they were read at', async () => {
    await mount(<TodayRoute />)
    await act(async () => {
      button('Resolve').click()
    })
    await settle()
    await act(async () => {
      button('Archive').click()
    })
    await settle()
    expect(posted).toEqual([
      { path: `/api/annotations/${ANN}/resolve`, body: { expected_version: 3 } },
      { path: `/api/notes/${NOTE}/archive`, body: { expected_version: 7 } },
    ])
  })

  it('opens an entity over the page, and a comment at its anchor', async () => {
    await mount(<TodayRoute />)
    const links = [...host.querySelectorAll('a.todayrow__title')] as HTMLAnchorElement[]
    const verify = links.find((a) => a.textContent === 'Task to verify')!
    expect(verify.getAttribute('href')).toBe(`/today?open=task%3A${TASK}`)
    const comment = links.find((a) => a.textContent === 'Commented task')!
    expect(comment.getAttribute('href')).toBe(`/today?open=task%3A${TASK}&comment=${ANN}`)
    await act(async () => {
      comment.click()
    })
    expect(new URLSearchParams(seenSearch()).get('comment')).toBe(ANN)
  })

  it('says nothing waits, in the server words, when every group is empty', async () => {
    current = page({
      groups: page().groups.map((g) => ({ ...g, items: [], more: [] })),
      asks_you: 0,
    })
    await mount(<TodayRoute />)
    expect(host.querySelectorAll('h2')).toHaveLength(0)
    expect(host.textContent).toContain('Nothing waits for you.')
  })
})

describe('TodayBadge', () => {
  it('shows the server count, links to Oggi, and marks a blocked one', async () => {
    current = page({ asks_you: 3, blocked: true })
    await mount(<TodayBadge />)
    const badge = host.querySelector('a[href="/today"]')!
    expect(badge.getAttribute('aria-label')).toBe('3 things ask you something')
    expect(badge.className).toContain('sessionsbadge--blocked')
  })

  it('is absent while nothing asks the person anything', async () => {
    current = page({ asks_you: 0 })
    await mount(<TodayBadge />)
    expect(host.querySelector('a')).toBeNull()
  })
})
