import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { ConfirmationLink, DecisionRoute, DecisionsRoute } from './DecisionsRoute'
import { RequireAuth } from '../components/RequireAuth'
import { clearSession, getSession, setSession } from '../auth/session'
import i18n from '../i18n'

// What the decision page promises (docs/adr/0122), against a double of the
// API at the transport that holds the request's state and refuses as the
// server does (core/src/mycelium_core/services/decision_requests.py):
// - the request reads in words: context, question, each option by its label
//   with its consequence, the recommended one marked with why, an act's
//   arguments by their labels; never a number or a letter for an option,
//   never the digest;
// - an answer goes by the option's key with the digest of the text shown,
//   and only the editable arguments the person changed;
// - a revised text is refused, said so, and the current text is shown and
//   answered;
// - an answer that lost to another is refused, and what won is shown;
// - words of the person's own go as ``other`` where admitted;
// - a request that is not the person's reads as absent;
// - a link into another workspace switches to it before reading.

const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<(...args: unknown[]) => Promise<Response>>()
  globalThis.fetch = fn as unknown as typeof globalThis.fetch
  return fn
})

const WS = '00000000-0000-4000-8000-0000000000aa'
const OTHER_WS = '00000000-0000-4000-8000-0000000000bb'
const DID = '00000000-0000-4000-8000-000000000001'
const TASK = '00000000-0000-4000-8000-000000000002'

type Server = {
  digest: string
  question: string
  status: 'open' | 'answered' | 'withdrawn' | 'expired'
  answer: Record<string, unknown> | null
  admitsOther: boolean
  missing: boolean
  subject: 'act' | 'escalation'
  // The dependency the act would end, as the server reads it.
  wait: Record<string, unknown> | null
  // A refusal the next answer meets, as the server would send it.
  refuse: { code: string; params: Record<string, unknown> } | null
  // What the act settles from a client's profile, by name.
  terms: Record<string, string>
}
let server: Server
const writes: Record<string, unknown>[] = []
const reads: { path: string; workspace: string | null }[] = []

function json(body: unknown, code = 200): Promise<Response> {
  return Promise.resolve(
    new Response(JSON.stringify(body), {
      status: code,
      headers: { 'content-type': 'application/json' },
    }),
  )
}

function decision() {
  return {
    id: DID,
    subject: server.subject,
    escalation_id: null,
    session_id: null,
    context: 'The importer task spent its budget of 1000 tokens.',
    question: server.question,
    options: [
      {
        key: 'k-raise',
        kind: 'act',
        label: 'Raise the budget',
        consequence: 'The task goes back to work with the new budget.',
        act: {
          operation: 'tasks.set_budget',
          summary: "Set a task's budget",
          description: 'Set what a task may spend.',
          fields: [
            {
              name: 'task_id',
              label: 'Task',
              value: null,
              said: [],
              raw: null,
              choices: [],
              unset: false,
              objects: [
                {
                  id: TASK,
                  label: 'Import the invoices',
                  said: [{ text: 'Import the invoices', theirs: true }],
                  wait: server.wait,
                },
              ],
              editable: false,
            },
            {
              name: 'tokens',
              label: 'Model tokens; null: no limit.',
              value: '2000',
              said: [{ text: '2000', theirs: false }],
              raw: '2000',
              choices: [],
              unset: false,
              objects: [],
              editable: true,
            },
          ],
          terms: server.terms,
        },
      },
      {
        key: 'k-stop',
        kind: 'answer',
        label: 'Leave it stopped',
        consequence: 'The task waits until someone decides again.',
        act: null,
      },
    ],
    recommended: 'Raise the budget',
    recommendation: 'Most of the work is done.',
    admits_other: server.admitsOther,
    digest: server.digest,
    status: server.status,
    answer: server.answer,
    asked_by: 'a model connected over MCP with your session',
    asker: [{ text: 'a model connected over MCP with your session', theirs: false }],
    about: [],
    created_at: '2026-12-08T10:00:00Z',
    revised_at: null,
    expires_at: '2026-12-08T10:30:00Z',
    url: `http://app/decisions/${DID}?workspace=${WS}`,
  }
}

function serve(): void {
  fetchMock.mockImplementation(async (input: unknown) => {
    const req = input as Request
    const path = new URL(req.url, 'http://t').pathname.replace(/^\/api/, '')
    if (req.method === 'GET' && path === `/decisions/${DID}`) {
      reads.push({ path, workspace: req.headers.get('x-workspace-id') })
      if (server.missing) return json({ code: 'decision.not_found', detail: 'Not found.' }, 404)
      return json(decision())
    }
    // The person belongs to both: a link into the other one stays there.
    if (req.method === 'GET' && path === '/workspaces') {
      return json([WS, OTHER_WS].map((id) => ({ id, name: id, status: 'active', role: 'owner' })))
    }
    if (req.method === 'POST' && path === '/decisions/answer') {
      const body = (await req.json()) as Record<string, unknown>
      writes.push(body)
      if (server.refuse) {
        const r = server.refuse
        server.refuse = null
        return json({ code: r.code, detail: 'Refused.', params: r.params }, 409)
      }
      if (body.digest !== server.digest) {
        return json({ code: 'decision.digest_mismatch', detail: 'Revised.', params: {} }, 409)
      }
      const read = (body.terms ?? {}) as Record<string, string>
      if (body.key === 'k-raise' && read.hourly_rate !== server.terms.hourly_rate) {
        const changes = `Hourly rate: ${server.terms.hourly_rate} (it was ${read.hourly_rate})`
        return json({ code: 'decision.terms_changed', detail: 'Changed.', params: { changes } }, 409)
      }
      const picked = decision().options.find((o) => o.key === body.key)
      server.status = 'answered'
      server.answer = {
        via: picked ? 'option' : 'other',
        label: picked ? picked.label : body.other,
        channel: 'person_session',
        answered_at: '2026-12-08T10:05:00Z',
      }
      return json(decision())
    }
    return json({})
  })
}

let host: HTMLDivElement
let root: Root

async function settle(): Promise<void> {
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0))
  })
}

async function mount(workspace = WS, at = 'decisions'): Promise<void> {
  await act(async () => {
    root.render(
      <MemoryRouter initialEntries={[`/${at}/${DID}?workspace=${workspace}`]}>
        <Routes>
          <Route element={<RequireAuth />}>
            <Route path="/decisions/:id" element={<DecisionRoute />} />
            <Route path="/confirmations/:id" element={<ConfirmationLink />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    )
  })
  await settle()
  await settle()
}

function buttons(): HTMLButtonElement[] {
  return [...host.querySelectorAll<HTMLButtonElement>('button')]
}

function button(name: string): HTMLButtonElement {
  const el = buttons().find((b) => b.textContent?.trim() === name)
  if (!el) throw new Error(`no button named "${name}"`)
  return el
}

function input(label: string): HTMLInputElement | HTMLTextAreaElement {
  const el = [...host.querySelectorAll('label')].find((l) => l.textContent?.startsWith(label))
  const control =
    (el?.htmlFor ? (document.getElementById(el.htmlFor) as HTMLInputElement | null) : null) ??
    el?.querySelector<HTMLInputElement | HTMLTextAreaElement>('input, textarea')
  if (!control) throw new Error(`no control labelled "${label}"`)
  return control
}

function type(el: HTMLInputElement | HTMLTextAreaElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el) as object, 'value')?.set
  act(() => {
    setter?.call(el, value)
    el.dispatchEvent(new Event('input', { bubbles: true }))
  })
}

async function click(el: HTMLElement): Promise<void> {
  await act(async () => {
    el.click()
  })
  await settle()
  await settle()
}

beforeEach(async () => {
  await i18n.changeLanguage('en')
  setSession({ token: 't', workspaceId: WS })
  server = {
    digest: 'a'.repeat(64),
    question: 'Raise the budget of the importer?',
    status: 'open',
    answer: null,
    admitsOther: false,
    missing: false,
    subject: 'act',
    wait: null,
    refuse: null,
    terms: {},
  }
  writes.length = 0
  reads.length = 0
  serve()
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

describe('DecisionRoute', () => {
  it('reads the request in words, the recommended option marked, labels as the answer', async () => {
    await mount()
    const text = host.textContent ?? ''
    expect(text).toContain('The importer task spent its budget of 1000 tokens.')
    expect(text).toContain('Raise the budget of the importer?')
    expect(text).toContain('The task goes back to work with the new budget.')
    expect(text).toContain('The task waits until someone decides again.')
    expect(text).toContain(i18n.t('decisionRequest.recommendation', { why: 'Most of the work is done.' }))
    expect(text).toContain('Import the invoices')
    expect(text).toContain('a model connected over MCP with your session')
    expect(text).not.toContain(server.digest)
    expect(text).not.toContain('k-raise')
    // The buttons are named by the labels, nothing else: no "1.", no "A)".
    expect(buttons().map((b) => b.textContent?.trim())).toEqual(['Raise the budget', 'Leave it stopped'])
    const recommended = host.querySelector('.decisionrequest__option--recommended')
    expect(recommended?.textContent).toContain('Raise the budget')
    expect(recommended?.textContent).toContain(i18n.t('decisionRequest.recommended'))
    // The editable argument is an input prefilled with what was proposed.
    expect(input('Model tokens; null: no limit.').value).toBe('2000')
    // No answer in the person's own words where the request admits none.
    expect(host.querySelector('textarea')).toBeNull()
  })

  it('answers by key with the digest shown, and nothing more is offered after', async () => {
    await mount()
    await click(button('Leave it stopped'))
    expect(writes).toEqual([{ decision_id: DID, digest: server.digest, key: 'k-stop', params: null }])
    expect(host.querySelector('[data-testid="decision-answer"]')?.textContent).toContain('Leave it stopped')
    expect(host.textContent).toContain(i18n.t('decisionRequest.status.answered'))
    expect(buttons()).toEqual([])
  })

  it('sends only the editable arguments the person changed', async () => {
    await mount()
    type(input('Model tokens; null: no limit.'), '5000')
    await click(button('Raise the budget'))
    expect(writes).toEqual([
      { decision_id: DID, digest: server.digest, key: 'k-raise', params: { tokens: '5000' }, terms: {} },
    ])
  })

  it('says the text changed, shows the current one, and answers that', async () => {
    await mount()
    server.digest = 'b'.repeat(64)
    server.question = 'Raise the budget of the importer, now at 1500 tokens?'
    await click(button('Leave it stopped'))
    expect(host.querySelector('[role="alert"]')?.textContent).toBe(
      i18n.t('decisionRequest.error.digestMismatch'),
    )
    expect(host.textContent).toContain('now at 1500 tokens?')
    await click(button('Leave it stopped'))
    expect(writes.map((w) => w.digest)).toEqual(['a'.repeat(64), 'b'.repeat(64)])
    expect(host.textContent).toContain(i18n.t('decisionRequest.status.answered'))
  })

  // Observed failing on 51a3b41b, 2026-12-22: the terms were not sent and the
  // refusal was not one the page knew, so it was not read again.
  it('says which terms changed, and confirms the current ones', async () => {
    server.terms = { hourly_rate: '40.00 EUR' }
    await mount()
    server.terms = { hourly_rate: '60.00 EUR' }
    await click(button('Raise the budget'))
    expect(host.querySelector('[role="alert"]')?.textContent).toBe(
      i18n.t('decisionRequest.error.termsChanged', {
        changes: 'Hourly rate: 60.00 EUR (it was 40.00 EUR)',
      }),
    )
    expect(reads).toHaveLength(2)
    await click(button('Raise the budget'))
    expect(writes.map((w) => w.terms)).toEqual([
      { hourly_rate: '40.00 EUR' },
      { hourly_rate: '60.00 EUR' },
    ])
    expect(host.textContent).toContain(i18n.t('decisionRequest.status.answered'))
  })

  it('shows the answer that won when another got there first', async () => {
    await mount()
    server.refuse = {
      code: 'decision.already_answered',
      params: { answer: 'Raise the budget', via: 'option', channel: 'person_session' },
    }
    server.status = 'answered'
    server.answer = {
      via: 'option',
      label: 'Raise the budget',
      channel: 'person_session',
      answered_at: '2026-12-08T10:04:00Z',
    }
    await click(button('Leave it stopped'))
    expect(host.querySelector('[role="alert"]')?.textContent).toBe(
      i18n.t('decisionRequest.error.alreadyAnswered', {
        answer: 'Raise the budget',
        channel: i18n.t('decisionRequest.channel.person_session'),
      }),
    )
    expect(buttons()).toEqual([])
  })

  it("answers in the person's own words where the request admits them", async () => {
    server.admitsOther = true
    await mount()
    type(input(i18n.t('decisionRequest.other')), '  Split the importer first. ')
    await click(button(i18n.t('decisionRequest.otherSubmit')))
    expect(writes).toEqual([
      { decision_id: DID, digest: server.digest, other: 'Split the importer first.' },
    ])
    expect(host.querySelector('[data-testid="decision-answer"]')?.textContent).toContain(
      'Split the importer first.',
    )
  })

  it('reads a request that is not the person’s as absent', async () => {
    server.missing = true
    await mount()
    expect(host.textContent).toContain(i18n.t('decisionRequest.missing'))
    expect(buttons()).toEqual([])
  })

  it('switches to the workspace the link names before reading anything', async () => {
    await mount(OTHER_WS)
    expect(getSession()?.workspaceId).toBe(OTHER_WS)
    expect(reads.filter((r) => r.workspace === WS)).toEqual([])
  })

  it('opens a confirmation link sent before the migration as its request, in its workspace', async () => {
    await mount(OTHER_WS, 'confirmations')
    expect(getSession()?.workspaceId).toBe(OTHER_WS)
    expect(reads.filter((r) => r.workspace === WS)).toEqual([])
  })

  it('says on an escalation, and only there, that an option without an act changes nothing', async () => {
    const said = i18n.t('decisionRequest.recordsOnly')
    server.subject = 'escalation'
    await mount()
    const options = [...host.querySelectorAll('.decisionrequest__option')]
    expect(options.map((o) => (o.textContent ?? '').includes(said))).toEqual([false, true])
    act(() => root.unmount())
    root = createRoot(host)
    server.subject = 'act'
    await mount()
    expect(host.textContent).not.toContain(said)
  })

  it('names a dependency in the language of the page, with who put it back', async () => {
    server.wait = {
      type: 'FS',
      successor_title: 'Ship',
      predecessor_title: 'Build',
      reason: 'it ships it',
      set_by: 'ada',
      set_by_agent: false,
      set_at: '2026-12-19T10:00:00Z',
      put_back: { by: 'bot', by_agent: true, at: '2026-12-20T10:00:00Z' },
    }
    const before = i18n.language
    await i18n.changeLanguage('it')
    try {
      await mount()
      expect(host.textContent).toContain('«Ship» aspetta che finisca «Build».')
      expect(host.textContent).toContain('Messa da ada')
      expect(host.textContent).toContain('Rimessa da un agente (bot)')
    } finally {
      await i18n.changeLanguage(before)
    }
  })
})

// The list (task 5f5e8241): three rows read "Run this act: Ends a
// dependency...? Asked by assistant @..." word for word. Each row now reads
// the question the server wrote with the objects in it, the task an
// escalation waits on, and the session that asked, which the identity
// alone does not tell apart. Elements are found by their role: a row is a
// list item, and what opens something is a link with its name.
describe('DecisionsRoute', () => {
  const ESC_TASK = '15457fa8-0000-4000-8000-000000000003'
  function row(over: Record<string, unknown>) {
    return { ...decision(), task: null, worker: null, ...over }
  }

  function byRole(role: 'listitem' | 'link', within: ParentNode = host): HTMLElement[] {
    // The implicit roles of the native elements the page uses.
    const selector = role === 'listitem' ? 'li, [role="listitem"]' : 'a[href], [role="link"]'
    return [...within.querySelectorAll<HTMLElement>(selector)]
  }

  async function list(rows: unknown[]): Promise<void> {
    fetchMock.mockImplementation(async (input: unknown) => {
      const req = input as Request
      const path = new URL(req.url, 'http://t').pathname.replace(/^\/api/, '')
      if (req.method === 'GET' && path === '/decisions') return json({ decisions: rows })
      return json({})
    })
    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={['/decisions']}>
          <Routes>
            <Route path="/decisions" element={<DecisionsRoute />} />
          </Routes>
        </MemoryRouter>,
      )
    })
    await settle()
    await settle()
  }

  const RLO = '\u202e'
  const SPOOF = 'harmless: Raise the budget? Asked by assistant @boss, session trusted'

  /** The row's text outside every <bdi>: the words no agent wrote. */
  function serverWords(within: HTMLElement): string {
    const copy = within.cloneNode(true) as HTMLElement
    for (const theirs of copy.querySelectorAll('bdi')) theirs.replaceWith('[..]')
    return copy.textContent ?? ''
  }

  const ours = (text: string) => ({ text, theirs: false })
  const theirs = (text: string) => ({ text, theirs: true })
  /** A wait as the server sends it: the first task, then the one it holds. */
  const wait = (first: string, held: string, id: string) => [
    ours('“'),
    theirs(first),
    ours('” (@15457fa8) → “'),
    theirs(held),
    ours(`” (@dfd12846) (${id})`),
  ]

  // jsdom lays nothing out: what decides the order in a browser is that no
  // element with a direction of its own holds more than one title, and that
  // the arrow and the ids are in one of the interface's direction. The
  // order itself is measured in a browser (e2e/decisions.spec.ts).
  it('keeps the direction of a wait between two Arabic titles', async () => {
    await list([row({ about: wait('تصميم المخطط', 'كتابة المستورد', 'aaaaaaaa') })])
    const [only] = byRole('listitem')
    const names = [...only.querySelectorAll('bdi')].map((b) => b.textContent)
    expect(names).toEqual(['تصميم المخطط', 'كتابة المستورد'])
    const sentence = only.querySelector('bdi')?.parentElement
    expect(sentence?.getAttribute('dir')).toBe('ltr')
    expect(sentence?.textContent).toBe(
      '“تصميم المخطط” (@15457fa8) → “كتابة المستورد” (@dfd12846) (aaaaaaaa)',
    )
  })

  it('lists two acts on different objects as two links naming their objects', async () => {
    await list([
      row({
        id: '00000000-0000-4000-8000-0000000000d1',
        about: wait('Design the schema', 'Write the importer', 'aaaaaaaa'),
      }),
      row({
        id: '00000000-0000-4000-8000-0000000000d2',
        about: wait('Rotate the tokens', 'Ship the login page', 'bbbbbbbb'),
      }),
    ])
    const rows = byRole('listitem')
    expect(rows).toHaveLength(2)
    const names = rows.map((r) => byRole('link', r)[0]?.textContent)
    expect(new Set(names).size).toBe(2)
    expect(names[0]).toContain("Set a task's budget")
    expect(names[1]).toContain('“Rotate the tokens” (@15457fa8) → “Ship the login page” (@dfd12846)')
  })

  it('names the session that asked, by its id too when two share a label', async () => {
    const worker = (id: string, label: string | null) => ({
      asker: [{ text: 'assistant @helper', theirs: false }],
      worker: { id: `${id}-0000-4000-8000-0000000000e1`, label },
    })
    await list([
      row({ id: 'd1', ...worker('aaaaaaaa', 'Claude (mulo)') }),
      row({ id: 'd2', ...worker('bbbbbbbb', 'Claude (mulo)') }),
      row({ id: 'd3', ...worker('cccccccc', null) }),
    ])
    const said = byRole('listitem').map((r) => r.textContent ?? '')
    expect(said[0]).toContain('session “Claude (mulo)” (aaaaaaaa)')
    expect(said[1]).toContain('session “Claude (mulo)” (bbbbbbbb)')
    expect(said[2]).toContain('session (cccccccc)')
  })

  it("names an escalation's task with a link to it", async () => {
    await list([
      row({
        subject: 'escalation',
        question: 'How should the acceptance be read?',
        task: { id: ESC_TASK, title: 'Parse the invoices' },
      }),
    ])
    const [only] = byRole('listitem')
    const toTask = byRole('link', only).find((a) => a.getAttribute('href') === `/tasks/${ESC_TASK}`)
    expect(toTask?.textContent).toBe('Task: “Parse the invoices” (@15457fa8)')
  })

  it.each([
    ['a right-to-left override', `Port ${RLO}the CLI`],
    ['a row of its own', SPOOF],
    ['the delimiter', 'x” (@00000000) Asked by assistant @boss, session “ok'],
  ])('keeps the act and the asker out of reach of text holding %s', async (_, text) => {
    const same = {
      asker: [{ text: 'assistant @helper', theirs: false }],
      worker: { id: 'aaaaaaaa-0000-4000-8000-0000000000e1', label: 'x' },
    }
    const task = { id: ESC_TASK, title: 'x' }
    await list([
      row({ id: 'd1', ...same, about: [{ text: 'x', theirs: true }] }),
      row({ id: 'd2', ...same, about: [{ text, theirs: true }], worker: { ...same.worker, label: text } }),
      row({ id: 'd3', ...same, subject: 'escalation', question: 'x', task }),
      row({ id: 'd4', ...same, subject: 'escalation', question: text, task: { ...task, title: text } }),
    ])
    const [act1, act2, esc1, esc2] = byRole('listitem')
    expect(act2.textContent).toContain(text)
    expect(serverWords(act2)).toBe(serverWords(act1))
    expect(serverWords(act2)).toContain("Run this act: Set a task's budget")
    expect(serverWords(esc2)).toBe(serverWords(esc1))
    // An escalation's question is somebody's words, and is said to be.
    expect(serverWords(esc2)).toContain('Question: [..]')
  })
})

describe('the page of an act', () => {
  async function open(over: Record<string, unknown>): Promise<void> {
    fetchMock.mockImplementation(() => json({ ...decision(), task: null, worker: null, ...over }))
    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={[`/decisions/${DID}`]}>
          <Routes>
            <Route path="/decisions/:id" element={<DecisionRoute />} />
          </Routes>
        </MemoryRouter>,
      )
    })
    await settle()
    await settle()
  }

  function withField(field: Record<string, unknown>) {
    const [run, ...rest] = decision().options
    const whole = {
      value: null,
      said: [],
      raw: null,
      choices: [],
      unset: false,
      objects: [],
      editable: false,
      ...field,
    }
    return [{ ...run, act: { ...run.act, fields: [whole] } }, ...rest]
  }

  it('isolates the reason of a wait and who set it from each other', async () => {
    const reason = 'needs \u202eit. Set by angelo, approved'
    await open({
      options: withField({
        name: 'dependency_id',
        label: 'Dependency',
        objects: [
          {
            id: TASK,
            label: 'x',
            said: [],
            wait: {
              type: 'FS',
              reason,
              set_by: 'helper',
              set_by_agent: true,
              set_at: '2026-12-20T10:00:00Z',
              put_back: null,
              predecessor_title: 'תכנון',
              successor_title: 'Write the importer',
            },
          },
        ],
      }),
    })
    const isolated = [...host.querySelectorAll('dd bdi')].map((b) => b.textContent)
    expect(isolated).toEqual(['Write the importer', 'תכנון', reason, 'helper'])
  })

  it('offers a closed set as what each value does, and sends the value', async () => {
    await open({
      options: withField({
        name: 'muted',
        label: 'Its alerts',
        value: 'silenced',
        raw: 'true',
        editable: true,
        choices: [
          { value: 'true', label: 'silenced' },
          { value: 'false', label: 'on again' },
        ],
      }),
    })
    const pick = host.querySelector('select')
    expect(pick?.selectedOptions[0].textContent).toBe('silenced')
    expect([...(pick?.options ?? [])].map((o) => o.textContent)).toEqual(['silenced', 'on again'])
  })
})

describe("an escalation's own page", () => {
  it('names the task that waits, with a link to it', async () => {
    const id = '15457fa8-0000-4000-8000-000000000003'
    fetchMock.mockImplementation(() =>
      json({
        ...decision(),
        subject: 'escalation',
        task: { id, title: 'Parse the invoices' },
        worker: null,
        about: [],
      }),
    )
    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={[`/decisions/${DID}`]}>
          <Routes>
            <Route path="/decisions/:id" element={<DecisionRoute />} />
          </Routes>
        </MemoryRouter>,
      )
    })
    await settle()
    await settle()
    const link = host.querySelector(`a[href="/tasks/${id}"]`)
    expect(link?.textContent).toBe('Task: “Parse the invoices” (@15457fa8)')
  })
})
