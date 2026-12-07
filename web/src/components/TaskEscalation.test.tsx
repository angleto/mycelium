// A task that returned to a person (docs/adr/0104). Pinned: a waiting task
// shows why it came back and the agent's proposal, and the decision goes to
// the resolve endpoint with what the person wrote; the count against the
// threshold and the spend against the budget are shown; an empty budget
// field is sent as no limit; the workflow's threshold is saved through its
// own endpoint.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import i18n from '../i18n'

const open = {
  id: 'e-1',
  task_id: 't-1',
  reason: 'scope',
  proposal: 'Split the importer from the exporter.',
  detail: {},
  work_round: 0,
  raised_by_identity_id: 'i-1',
  worker_id: 'w-1',
  raised_at: '2026-12-07T10:00:00Z',
  resolved_at: null,
  resolved_by_identity_id: null,
  resolution: null,
}
const resolved = {
  ...open,
  id: 'e-0',
  reason: 'rounds',
  proposal: 'Narrow the acceptance.',
  resolved_at: '2026-12-06T10:00:00Z',
  resolution: 'Keep the acceptance, fix the parser.',
}
let state: Record<string, unknown> = {}
const GET = vi.fn(() => Promise.resolve({ data: state }))
const POST = vi.fn((path: string, opts: unknown) => Promise.resolve({ data: { path, opts } }))

vi.mock('../api/client', async (orig) => {
  const real = await orig<typeof import('../api/client')>()
  return {
    ...real,
    api: { ...real.api, GET, POST },
    workspaceHeader: () => ({ 'X-Workspace-Id': 'ws-1' }),
  }
})

const { TaskEscalation, EscalationThreshold } = await import('./TaskEscalation')

let host: HTMLDivElement
let root: Root

beforeEach(async () => {
  await i18n.changeLanguage('en')
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
  GET.mockClear()
  POST.mockClear()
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

describe('TaskEscalation', () => {
  it('shows why a waiting task came back and sends the decision', async () => {
    state = {
      task_id: 't-1',
      waiting: true,
      escalations: [open, resolved],
      failures: 1,
      threshold: 3,
      budget: { tokens: 5000, credits: null, seconds: null },
      spent: { tokens: 1200, credits: null, seconds: 600 },
    }
    const changed = vi.fn()
    act(() => root.render(<TaskEscalation taskId="t-1" version={2} onChanged={changed} />))
    await flush()
    const card = host.querySelector('[data-testid="escalation-open"]')
    expect(card?.textContent).toContain('cutting, splitting or dropping')
    expect(host.querySelector('[data-testid="escalation-proposal"]')?.textContent).toBe(
      'Split the importer from the exporter.',
    )
    expect(host.querySelector('[data-testid="escalation-count"]')?.textContent).toContain(
      'Sent back 1 times',
    )
    const spend = host.querySelector('[data-testid="escalation-spend"]')?.textContent ?? ''
    expect(spend).toContain('1200 tokens · 10 min')
    expect(spend).toContain('Budget: 5000 tokens')
    expect(host.querySelectorAll('[data-testid="escalation-past"]')).toHaveLength(1)

    type(card!.querySelector('textarea')!, ' Split it. ')
    await act(async () => {
      card!.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true }))
    })
    await flush()
    expect(POST).toHaveBeenCalledWith('/tasks/escalation/resolve', {
      params: { header: { 'X-Workspace-Id': 'ws-1' } },
      body: { task_id: 't-1', resolution: 'Split it.', reason: 'scope' },
    })
    expect(changed).toHaveBeenCalled()
  })

  it('shows each open reason on its own, and offers no decision on unattributed', async () => {
    const unattributed = {
      ...open,
      id: 'e-2',
      reason: 'unattributed',
      proposal: null,
      worker_id: null,
    }
    state = {
      task_id: 't-1',
      waiting: true,
      escalations: [open, unattributed],
      failures: 0,
      threshold: 3,
      budget: { tokens: null, credits: null, seconds: null },
      spent: { tokens: null, credits: null, seconds: null },
    }
    act(() => root.render(<TaskEscalation taskId="t-1" version={1} onChanged={() => {}} />))
    await flush()
    const cards = Array.from(host.querySelectorAll('[data-testid="escalation-open"]'))
    expect(cards.map((c) => c.getAttribute('data-reason'))).toEqual(['scope', 'unattributed'])
    expect(cards[1].querySelector('form')).toBeNull()
    expect(cards[1].textContent).toContain('it ends when you close the task')
    type(cards[0].querySelector('textarea')!, 'Split it.')
    await act(async () => {
      cards[0].querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true }))
    })
    await flush()
    expect(POST).toHaveBeenCalledWith('/tasks/escalation/resolve', {
      params: { header: { 'X-Workspace-Id': 'ws-1' } },
      body: { task_id: 't-1', resolution: 'Split it.', reason: 'scope' },
    })
  })

  it('sends an empty budget field as no limit', async () => {
    state = {
      task_id: 't-1',
      waiting: false,
      escalations: [],
      failures: 0,
      threshold: 3,
      budget: { tokens: null, credits: null, seconds: null },
      spent: { tokens: null, credits: null, seconds: null },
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
