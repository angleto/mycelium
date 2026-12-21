// The record of a task's checks (docs/adr/0103) and the escape rates it
// measures. Pinned: each check shows its outcome, its cause when the work
// was sent back, the checker's model, the authors' models, the commands with
// their exit codes and what each examined, the cost, and a reopen when the closed work came back;
// a task never checked shows nothing; the rates show the share in percent
// and say when a model was not declared.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import i18n from '../i18n'

const check = {
  id: 'c-1',
  task_id: 't-1',
  work_round: 0,
  from_state_id: 's-1',
  into_state_id: 's-2',
  checker_identity_id: 'i-1',
  worker_id: 'w-1',
  author_worker_ids: ['w-0'],
  sha: 'abcdef1234567890',
  cost_tokens: null,
  cost_credits: null,
  held_seconds: null,
  recorded_at: '2026-12-07T10:00:00Z',
  reopened_at: null,
}
const sentBack = {
  ...check,
  outcome: 'todo',
  checker_class: 'model',
  model: 'opus',
  provider: 'anthropic',
  author_models: ['sonnet'],
  commands: [{ command: 'pytest -q', exit_code: 1 }],
  cause: 'implementation',
  cost_tokens: 1200,
}
const closed = {
  ...check,
  id: 'c-2',
  work_round: 0,
  outcome: 'done',
  checker_class: 'model',
  model: 'opus',
  provider: 'anthropic',
  author_models: [],
  author_worker_ids: ['w-0', 'w-2'],
  commands: [{ command: 'pytest -q', exit_code: 0, checked_count: 412 }],
  cause: null,
  reopened_at: '2026-12-08T09:00:00Z',
}

let checks: unknown[] = []
const rates = [
  {
    checker_class: 'model',
    model: 'opus',
    provider: 'anthropic',
    same_model: false,
    closed: 4,
    reopened: 1,
    rate: 0.25,
  },
  {
    checker_class: 'person',
    model: null,
    provider: null,
    same_model: null,
    closed: 2,
    reopened: 0,
    rate: 0,
  },
]
const GET = vi.fn((path: string) =>
  Promise.resolve({ data: path === '/tasks/checks' ? checks : rates }),
)

vi.mock('../api/client', async (orig) => {
  const real = await orig<typeof import('../api/client')>()
  return {
    ...real,
    api: { ...real.api, GET },
    workspaceHeader: () => ({ 'X-Workspace-Id': 'ws-1' }),
  }
})

const { TaskChecks } = await import('./TaskChecks')
const { EscapeRates } = await import('./EscapeRates')

let host: HTMLDivElement
let root: Root

beforeEach(async () => {
  await i18n.changeLanguage('en')
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
  GET.mockClear()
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

describe('TaskChecks', () => {
  it('shows every check with its evidence, and the reopen of closed work', async () => {
    checks = [sentBack, closed]
    act(() => root.render(<TaskChecks taskId="t-1" version={3} />))
    await flush()
    expect(GET).toHaveBeenCalledWith('/tasks/checks', {
      params: {
        header: { 'X-Workspace-Id': 'ws-1' },
        query: { task_id: 't-1' },
      },
    })
    const rows = host.querySelectorAll('[data-testid="check-row"]')
    expect(rows).toHaveLength(2)
    const [first, second] = [rows[0].textContent ?? '', rows[1].textContent ?? '']
    expect(first).toContain('Sent back')
    expect(first).toContain('the implementation')
    expect(first).toContain('anthropic / opus')
    expect(first).toContain('sonnet')
    expect(first).toContain('abcdef123456')
    expect(first).toContain('exit 1')
    expect(first).toContain('1200 tokens')
    expect(first).not.toContain('reopened')
    // A command that counted nothing shows no count: null, or a check
    // recorded before checked_count existed.
    expect(first).not.toContain('examined')
    expect(second).toContain('Closed as done')
    expect(second).toContain('2 workers, no model declared')
    expect(second).toContain('412 examined')
    expect(rows[1].querySelector('[data-testid="check-reopened"]')).not.toBeNull()
  })

  it('shows nothing for a task never checked', async () => {
    checks = []
    act(() => root.render(<TaskChecks taskId="t-1" version={1} />))
    await flush()
    expect(host.textContent).toBe('')
  })

  it('reloads when the task moves', async () => {
    checks = []
    act(() => root.render(<TaskChecks taskId="t-1" version={1} />))
    await flush()
    act(() => root.render(<TaskChecks taskId="t-1" version={2} />))
    await flush()
    expect(GET).toHaveBeenCalledTimes(2)
  })
})

describe('EscapeRates', () => {
  it('shows the share of closed work reopened, per configuration', async () => {
    act(() => root.render(<EscapeRates />))
    await flush()
    const rows = host.querySelectorAll('[data-testid="escape-row"]')
    expect(rows).toHaveLength(2)
    expect(rows[0].textContent).toContain('An agent')
    expect(rows[0].textContent).toContain('anthropic / opus')
    expect(rows[0].textContent).toContain('25%')
    expect(rows[1].textContent).toContain('A person')
    expect(rows[1].textContent).toContain('not declared')
  })
})
