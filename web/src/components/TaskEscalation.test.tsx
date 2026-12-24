// A task that returned to a person (docs/adr/0104). Pinned: a waiting task
// shows why it came back and the question it asks (docs/adr/0122). The
// question is addressed to one person, and the server reads the whole
// request only to them (anyone else gets 404): the person it asks answers it
// here, by the option's key with the digest shown; anyone else reads it as
// it stands and is offered nothing to send. A past escalation shows the
// answer it got. The count against the threshold and the spend against the
// budget are shown; an empty budget field is sent as no limit; the
// workflow's threshold is saved through its own endpoint. A round only the
// person may close shows as such, with no decision to take on it. A
// person's decision that a task is not to be done goes to its own endpoint
// (docs/adr/0102), and a live one may be revoked there; the list of tasks
// waiting for the person shows both kinds, oldest first, a page at a time
// with the total. The budget form is the owner's (docs/adr/0109): anyone
// else is offered none and sends nothing.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import i18n from '../i18n'

const question = {
  decision_id: 'd-open',
  context: 'The agent would split the importer from the exporter.',
  question: 'Split the task in two?',
  options: [
    { key: 'k-split', kind: 'answer', label: 'Split it', consequence: 'Two tasks, one per side.' },
    { key: 'k-keep', kind: 'answer', label: 'Keep it whole', consequence: 'The agent carries on as is.' },
  ],
  recommended: 'Split it',
  recommendation: 'The two sides share no code.',
  admits_other: true,
  digest: 'd'.repeat(64),
  status: 'open',
  answer: null,
  answered_via: null,
  url: 'http://app/decisions/d-open',
}
const open = {
  id: 'e-1',
  task_id: 't-1',
  reason: 'scope',
  detail: {},
  work_round: 0,
  raised_by_identity_id: 'i-1',
  worker_id: 'w-1',
  raised_at: '2026-12-07T10:00:00Z',
  resolved_at: null,
  resolved_by_identity_id: null,
  question,
}
const resolved = {
  ...open,
  id: 'e-0',
  reason: 'rounds',
  resolved_at: '2026-12-06T10:00:00Z',
  question: {
    ...question,
    decision_id: 'd-past',
    status: 'answered',
    answer: 'Keep the acceptance, fix the parser.',
    answered_via: 'other',
  },
}
// The whole request, as decisions.show answers the person it asks.
const asked = {
  id: 'd-open',
  subject: 'escalation',
  escalation_id: 'e-1',
  session_id: null,
  context: question.context,
  question: question.question,
  options: question.options.map((o) => ({ ...o, act: null })),
  recommended: question.recommended,
  recommendation: question.recommendation,
  admits_other: true,
  digest: question.digest,
  status: 'open',
  answer: null,
  asked_by: 'the system',
  asker: [{ text: 'the system', theirs: false }],
  about: [],
  created_at: '2026-12-07T10:00:00Z',
  revised_at: null,
  expires_at: null,
  url: question.url,
}
// Whether the viewer is the person the question asks.
const viewer = { asked: true }
let state: Record<string, unknown> = {}
let decisions: Record<string, unknown> = { decisions: [] }
const nothingWaits = { tasks: [], total: 0, next_cursor: null, truncated: false }
let waiting: Record<string, unknown> = nothingWaits
let waitingNext: Record<string, unknown> = nothingWaits
const GET = vi.fn((path: string, opts?: { params?: { query?: { cursor?: string } } }) =>
  path === '/decisions/{decision_id}'
    ? Promise.resolve(
        viewer.asked
          ? { data: asked, response: { status: 200 } }
          : { error: { code: 'decision.not_found', detail: 'Not found.' }, response: { status: 404 } },
      )
    : Promise.resolve({
    data:
      path === '/tasks/decisions'
        ? decisions
        : path === '/tasks/waiting-for-person'
          ? opts?.params?.query?.cursor
            ? waitingNext
            : waiting
          : state,
  }),
)
const POST = vi.fn((path: string, opts: unknown) =>
  Promise.resolve({
    data:
      path === '/decisions/answer'
        ? { ...asked, status: 'answered', answer: { via: 'option', label: 'Split it', channel: 'person_session', answered_at: '2026-12-07T11:00:00Z' } }
        : { path, opts },
  }),
)

vi.mock('../api/client', async (orig) => {
  const real = await orig<typeof import('../api/client')>()
  return {
    ...real,
    api: { ...real.api, GET, POST },
    workspaceHeader: () => ({ 'X-Workspace-Id': 'ws-1' }),
  }
})

const reads = { economics: true as boolean | null }
vi.mock('../auth/useReadsEconomics', () => ({
  useReadsEconomics: () => reads.economics,
}))

const { TaskEscalation, EscalationDeadlines, EscalationThreshold, TaskDecisions, WaitingForPerson } =
  await import('./TaskEscalation')
const { MemoryRouter } = await import('react-router-dom')

let host: HTMLDivElement
let root: Root

beforeEach(async () => {
  await i18n.changeLanguage('en')
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
  GET.mockClear()
  POST.mockClear()
  reads.economics = true
  viewer.asked = true
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
})

async function flush() {
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0))
  })
}

function type(el: HTMLInputElement | HTMLTextAreaElement, value: string) {
  const proto = Object.getPrototypeOf(el) as object
  const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set
  act(() => {
    setter?.call(el, value)
    el.dispatchEvent(new Event('input', { bubbles: true }))
  })
}

const declared = { possessions: 0, tokens_undeclared: 0, credits_undeclared: 0, held: false }
const noLimit = { tokens: null, credits: null, seconds: null }

describe('TaskEscalation', () => {
  // A cost no agent declared is unknown, and one an agent has still to declare
  // is not the whole (docs/adr/0104).
  // Observed failing on 2026-12-24. On 062028bc, before the change: nine of
  // the twelve below, all but the declared zero and the two readers without
  // the grant, who read nothing there either. On be5fda39, which has the first
  // version of it: the two amounts with a possession still held, read as the
  // whole.
  async function spend(spent: Record<string, unknown>, more: Record<string, unknown>) {
    state = {
      task_id: 't-1',
      waiting: false,
      escalations: [],
      failures: 0,
      threshold: 3,
      budget: { ...noLimit, tokens: 1000 },
      spent: { ...noLimit, ...declared, possessions: 2, seconds: 60, ...spent },
      budget_check: { ...noLimit, tokens: 'unknown' },
      ...more,
    }
    act(() => root.render(<TaskEscalation taskId="t-1" version={1} onChanged={() => {}} />))
    await flush()
    await flush()
    return {
      said: host.querySelector('[data-testid="escalation-spend"]')?.textContent,
      warned: host.querySelector('[data-testid="escalation-unchecked"]')?.textContent ?? null,
    }
  }

  it.each([
    [null, 1, false, 'tokens unknown (possessions with no declared cost: 1 of 2)', 'escalation.unchecked'],
    [600, 1, false, 'at least 600 tokens (possessions with no declared cost: 1 of 2)', 'escalation.unchecked'],
    [null, 0, true, 'tokens not declared yet', 'escalation.uncheckedYet'],
    [600, 0, true, 'at least 600 tokens so far', 'escalation.uncheckedYet'],
    [600, 1, true, 'at least 600 tokens (possessions with no declared cost: 1 of 2)', 'escalation.unchecked'],
    [0, 0, false, '0 tokens', null],
  ])('says a spend of %s with %i undeclared (held: %s) as it is known', async (tokens, missing, held, said, warning) => {
    const check = warning === null ? 'within' : 'unknown'
    const seen = await spend(
      { tokens, tokens_undeclared: missing, credits_undeclared: 2, held },
      { budget_check: { ...noLimit, tokens: check } },
    )
    expect(seen.said).toBe(`Spent: ${said} · 1 min. Budget: 1000 tokens.`)
    expect(seen.warned).toBe(warning === null ? null : i18n.t(warning))
  })

  it.each([
    [null, 1, false, 'credits unknown (possessions with no declared cost: 1 of 2)', 'escalation.unchecked'],
    ['2.5000', 1, false, 'at least 2.5000 credits (possessions with no declared cost: 1 of 2)', 'escalation.unchecked'],
    [null, 0, true, 'credits not declared yet', 'escalation.uncheckedYet'],
    ['2.5000', 0, true, 'at least 2.5000 credits so far', 'escalation.uncheckedYet'],
  ])('says credits of %s with %i undeclared (held: %s) beside a limit on them', async (credits, missing, held, said, warning) => {
    const seen = await spend(
      { tokens: 7, credits, credits_undeclared: missing, held },
      { budget: { ...noLimit, credits: '5.0000' }, budget_check: { ...noLimit, credits: 'unknown' } },
    )
    expect(seen.said).toContain(said)
    expect(seen.said).toContain('Budget: 5.0000 credits.')
    expect(seen.warned).toBe(i18n.t(warning))
  })

  // Null to a reader without the grant is an amount withheld (docs/adr/0109),
  // and says nothing of what was declared; nor does it while the page loads.
  it.each([false, null])('says nothing of tokens or credits to a reader whose grant is %s', async (grant) => {
    reads.economics = grant
    const seen = await spend(
      { tokens_undeclared: 1, credits_undeclared: 1, held: true },
      { budget: noLimit, budget_check: noLimit },
    )
    expect(seen).toEqual({ said: 'Spent: 1 min. Budget: none.', warned: null })
  })

  it('shows why a waiting task came back, and the person it asks answers there', async () => {
    state = {
      task_id: 't-1',
      waiting: true,
      escalations: [open, resolved],
      failures: 1,
      threshold: 3,
      budget: { tokens: 5000, credits: null, seconds: null },
      spent: { tokens: 1200, credits: null, seconds: 600, ...declared },
      budget_check: noLimit,
    }
    const changed = vi.fn()
    act(() => root.render(<TaskEscalation taskId="t-1" version={2} onChanged={changed} />))
    await flush()
    await flush()
    const card = host.querySelector('[data-testid="escalation-open"]')!
    expect(card.textContent).toContain('cutting, splitting or dropping')
    expect(card.textContent).toContain('Split the task in two?')
    expect(card.textContent).toContain('The agent would split the importer from the exporter.')
    expect(card.textContent).toContain('The two sides share no code.')
    expect(GET).toHaveBeenCalledWith('/decisions/{decision_id}', {
      params: { header: { 'X-Workspace-Id': 'ws-1' }, path: { decision_id: 'd-open' } },
    })
    expect(Array.from(card.querySelectorAll('button')).map((b) => b.textContent)).toEqual([
      'Split it',
      'Keep it whole',
      i18n.t('decisionRequest.otherSubmit'),
    ])
    expect(host.querySelector('[data-testid="escalation-count"]')?.textContent).toContain(
      'Sent back 1 times',
    )
    const spend = host.querySelector('[data-testid="escalation-spend"]')?.textContent ?? ''
    expect(spend).toContain('1200 tokens · 10 min')
    expect(spend).toContain('Budget: 5000 tokens')
    const past = host.querySelectorAll('[data-testid="escalation-past"]')
    expect(past).toHaveLength(1)
    expect(past[0].textContent).toContain('Keep the acceptance, fix the parser.')

    await act(async () => {
      Array.from(card.querySelectorAll('button'))
        .find((b) => b.textContent === 'Split it')!
        .click()
    })
    await flush()
    expect(POST).toHaveBeenCalledWith('/decisions/answer', {
      params: { header: { 'X-Workspace-Id': 'ws-1' } },
      body: { decision_id: 'd-open', digest: 'd'.repeat(64), key: 'k-split', params: null },
    })
    expect(POST.mock.calls.map((c) => c[0])).not.toContain('/tasks/escalation/resolve')
    expect(changed).toHaveBeenCalled()
  })

  it('shows the question read-only to anyone it does not ask', async () => {
    viewer.asked = false
    state = {
      task_id: 't-1',
      waiting: true,
      escalations: [open],
      failures: 0,
      threshold: 3,
      budget: { tokens: null, credits: null, seconds: null },
      spent: { tokens: null, credits: null, seconds: null, ...declared },
      budget_check: noLimit,
    }
    act(() => root.render(<TaskEscalation taskId="t-1" version={1} onChanged={() => {}} />))
    await flush()
    await flush()
    const card = host.querySelector('[data-testid="escalation-open"]')!
    const shown = card.querySelector('[data-testid="escalation-question"]')
    expect(shown?.textContent).toContain('Split the task in two?')
    expect(shown?.textContent).toContain('Split it')
    expect(shown?.textContent).toContain('Two tasks, one per side.')
    expect(shown?.textContent).toContain(i18n.t('decisionRequest.notYours'))
    expect(card.querySelectorAll('button, textarea, input')).toHaveLength(0)
  })

  it('shows each open reason on its own, and a round that is the person\'s apart', async () => {
    const budget = { ...open, id: 'e-2', reason: 'budget', worker_id: null }
    state = {
      task_id: 't-1',
      waiting: true,
      round_is_a_persons: true,
      escalations: [open, budget],
      failures: 0,
      threshold: 3,
      budget: { tokens: null, credits: null, seconds: null },
      spent: { tokens: null, credits: null, seconds: null, ...declared },
      budget_check: noLimit,
    }
    act(() => root.render(<TaskEscalation taskId="t-1" version={1} onChanged={() => {}} />))
    await flush()
    const cards = Array.from(host.querySelectorAll('[data-testid="escalation-open"]'))
    expect(cards.map((c) => c.getAttribute('data-reason'))).toEqual(['scope', 'budget'])
    const round = host.querySelector('[data-testid="escalation-round"]')
    expect(round?.textContent).toContain('no agent can close, reopen, delete or archive it')
    expect(round?.querySelector('form')).toBeNull()
  })

  it('shows no round card when the round is not the person\'s', async () => {
    state = {
      task_id: 't-1',
      waiting: false,
      round_is_a_persons: false,
      escalations: [],
      failures: 0,
      threshold: 3,
      budget: { tokens: null, credits: null, seconds: null },
      spent: { tokens: null, credits: null, seconds: null, ...declared },
      budget_check: noLimit,
    }
    act(() => root.render(<TaskEscalation taskId="t-1" version={1} onChanged={() => {}} />))
    await flush()
    expect(host.querySelector('[data-testid="escalation-round"]')).toBeNull()
  })

  it('sends an empty budget field as no limit', async () => {
    state = {
      task_id: 't-1',
      waiting: false,
      escalations: [],
      failures: 0,
      threshold: 3,
      budget: { tokens: null, credits: null, seconds: null },
      spent: { tokens: null, credits: null, seconds: null, ...declared },
      budget_check: noLimit,
    }
    act(() => root.render(<TaskEscalation taskId="t-1" version={1} onChanged={() => {}} />))
    await flush()
    expect(host.querySelector('[data-testid="escalation-open"]')).toBeNull()
    const form = host.querySelectorAll('form')[0]
    const [tokens] = Array.from(form.querySelectorAll('input'))
    type(tokens, '8000')
    await act(async () => {
      form.dispatchEvent(new Event('submit', { bubbles: true }))
    })
    await flush()
    expect(POST).toHaveBeenCalledWith('/tasks/budget', {
      params: { header: { 'X-Workspace-Id': 'ws-1' } },
      body: { task_id: 't-1', tokens: 8000, credits: null, seconds: null },
    })
  })

  it('offers no budget form to anyone but the owner', async () => {
    reads.economics = false
    state = {
      task_id: 't-1',
      waiting: false,
      escalations: [],
      failures: 0,
      threshold: 3,
      budget: { tokens: null, credits: null, seconds: null },
      spent: { tokens: null, credits: null, seconds: 120, ...declared },
      budget_check: noLimit,
    }
    act(() => root.render(<TaskEscalation taskId="t-1" version={1} onChanged={() => {}} />))
    await flush()
    expect(host.querySelector('[data-testid="escalation-count"]')).not.toBeNull()
    expect(host.querySelectorAll('form')).toHaveLength(0)
    expect(host.textContent).not.toContain(i18n.t('escalation.setBudget'))
    expect(POST).not.toHaveBeenCalled()
  })
})

describe('EscalationThreshold', () => {
  it("saves the workflow's threshold through its own endpoint", async () => {
    const saved = vi.fn()
    act(() => root.render(<EscalationThreshold workflowId="wf-1" failures={3} onSaved={saved} />))
    type(host.querySelector('input')!, '5')
    await act(async () => {
      host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true }))
    })
    await flush()
    expect(POST).toHaveBeenCalledWith('/tasks/escalation-threshold', {
      params: { header: { 'X-Workspace-Id': 'ws-1' } },
      body: { workflow_id: 'wf-1', failures: 5 },
    })
    expect(saved).toHaveBeenCalled()
  })
})

describe('EscalationDeadlines', () => {
  it("saves the workflow's two deadlines through their own endpoint", async () => {
    const saved = vi.fn()
    act(() =>
      root.render(
        <EscalationDeadlines workflowId="wf-1" atRiskHours={24} overdueHours={72} onSaved={saved} />,
      ),
    )
    const button = host.querySelector<HTMLButtonElement>('button[type="submit"]')!
    expect(button.disabled).toBe(true)
    const [atRisk, overdue] = Array.from(host.querySelectorAll('input'))
    type(atRisk, '8')
    type(overdue, '48')
    await act(async () => {
      host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true }))
    })
    await flush()
    expect(POST).toHaveBeenCalledWith('/tasks/escalation-deadlines', {
      params: { header: { 'X-Workspace-Id': 'ws-1' } },
      body: { workflow_id: 'wf-1', at_risk_hours: 8, overdue_hours: 48 },
    })
    expect(saved).toHaveBeenCalled()
  })
})

describe('TaskDecisions', () => {
  it('lists the decisions on the task and records the person\'s with its reason', async () => {
    decisions = {
      decisions: [
        {
          id: 'd-1',
          kind: 'wontfix',
          reason: 'Superseded by the new importer.',
          decided_by_identity_id: 'i-1',
          created_at: '2026-12-07T10:00:00Z',
          revoked_at: null,
          task_ids: ['t-1', 't-2'],
        },
      ],
    }
    const changed = vi.fn()
    act(() => root.render(<TaskDecisions taskId="t-1" onChanged={changed} />))
    await flush()
    const rows = host.querySelectorAll('[data-testid="decision-row"]')
    expect(rows).toHaveLength(1)
    expect(rows[0].textContent).toContain('Superseded by the new importer.')
    const button = host.querySelector<HTMLButtonElement>('button[type="submit"]')!
    expect(button.disabled).toBe(true)
    type(host.querySelector('textarea')!, ' Not needed any more. ')
    await act(async () => {
      host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true }))
    })
    await flush()
    expect(POST).toHaveBeenCalledWith('/tasks/decisions', {
      params: { header: { 'X-Workspace-Id': 'ws-1' } },
      body: { kind: 'wontfix', task_ids: ['t-1'], reason: 'Not needed any more.' },
    })
    expect(changed).toHaveBeenCalled()
  })

  it('revokes a live decision, and shows a revoked one as such', async () => {
    decisions = {
      decisions: [
        {
          id: 'd-1',
          kind: 'wontfix',
          reason: 'Superseded.',
          decided_by_identity_id: 'i-1',
          created_at: '2026-12-07T10:00:00Z',
          revoked_at: null,
          task_ids: ['t-1'],
        },
        {
          id: 'd-0',
          kind: 'wontfix',
          reason: 'Not now.',
          decided_by_identity_id: 'i-1',
          created_at: '2026-12-06T10:00:00Z',
          revoked_at: '2026-12-06T12:00:00Z',
          task_ids: ['t-1'],
        },
      ],
    }
    const changed = vi.fn()
    act(() => root.render(<TaskDecisions taskId="t-1" onChanged={changed} />))
    await flush()
    const rows = host.querySelectorAll('[data-testid="decision-row"]')
    expect(rows[1].textContent).toContain('revoked')
    expect(rows[1].querySelector('button')).toBeNull()
    await act(async () => {
      rows[0].querySelector('button')!.click()
    })
    await flush()
    expect(POST).toHaveBeenCalledWith('/tasks/decisions/revoke', {
      params: { header: { 'X-Workspace-Id': 'ws-1' } },
      body: { decision_id: 'd-1' },
    })
    expect(changed).toHaveBeenCalled()
  })
})

describe('WaitingForPerson', () => {
  it('lists every task waiting for the person, escalated or a round that is theirs', async () => {
    waiting = {
      tasks: [
        {
          task_id: 't-1',
          title: 'The importer',
          reasons: [],
          round_is_a_persons: true,
          is_archived: true,
        },
        {
          task_id: 't-2',
          title: 'The exporter',
          reasons: ['budget'],
          round_is_a_persons: false,
          is_archived: false,
        },
      ],
      total: 2,
      next_cursor: null,
      truncated: false,
    }
    act(() =>
      root.render(
        <MemoryRouter>
          <WaitingForPerson refresh={0} />
        </MemoryRouter>,
      ),
    )
    await flush()
    const rows = Array.from(host.querySelectorAll('[data-testid="waiting-row"]'))
    expect(rows).toHaveLength(2)
    expect(rows[0].textContent).toContain('yours to close')
    expect(rows[0].textContent).toContain('archived')
    expect(rows[1].textContent).toContain('spent its budget')
    expect(rows[0].querySelector('a')?.getAttribute('href')).toBe('/tasks/t-1')
  })

  it('pages oldest first and says how many there are', async () => {
    const row = (id: string) => ({
      task_id: id,
      title: id,
      reasons: ['scope'],
      round_is_a_persons: false,
      is_archived: false,
    })
    waiting = { tasks: [row('t-1')], total: 2, next_cursor: 'c-1', truncated: true }
    waitingNext = { tasks: [row('t-2')], total: 2, next_cursor: null, truncated: false }
    act(() =>
      root.render(
        <MemoryRouter>
          <WaitingForPerson refresh={0} />
        </MemoryRouter>,
      ),
    )
    await flush()
    expect(host.querySelector('[data-testid="waiting-count"]')?.textContent).toContain('1 of 2')
    const more = Array.from(host.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('Show more'),
    )!
    await act(async () => {
      more.click()
    })
    await flush()
    expect(GET).toHaveBeenLastCalledWith('/tasks/waiting-for-person', {
      params: { header: { 'X-Workspace-Id': 'ws-1' }, query: { cursor: 'c-1' } },
    })
    const rows = Array.from(host.querySelectorAll('[data-testid="waiting-row"]'))
    expect(rows.map((r) => r.querySelector('a')?.textContent)).toEqual(['t-1', 't-2'])
    expect(host.querySelector('[data-testid="waiting-count"]')?.textContent).toContain('2 of 2')
    expect(
      Array.from(host.querySelectorAll('button')).some((b) => b.textContent?.includes('Show more')),
    ).toBe(false)
    waitingNext = nothingWaits
  })

  it('shows nothing when nothing waits', async () => {
    waiting = nothingWaits
    act(() =>
      root.render(
        <MemoryRouter>
          <WaitingForPerson refresh={0} />
        </MemoryRouter>,
      ),
    )
    await flush()
    expect(host.querySelector('[data-testid="waiting-for-person"]')).toBeNull()
  })
})
