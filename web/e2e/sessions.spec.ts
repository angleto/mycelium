import { test, expect, type Page } from '@playwright/test'
import { authedApi } from './api'
import { E2E_EMAIL as EMAIL, E2E_PASSWORD as PASSWORD } from './global-setup'

// A session that needs the person is found from anywhere in the app, and
// reads as what it is (docs/adr/0078).
//
// What this replaced was a collapsed list of worker rows on the tasks board
// that could not say which session was waiting. The question the page exists
// for is asked in a browser, from another page: is anything waiting for me,
// and which one. The session is opened and reported the way an agent host's
// hooks do it, with an agent token, because a person's browser cannot.
//
// The e2e database is long-lived and shared by every spec, so the session is
// found by a project name unique to this run, never by position or count.

async function login(page: Page) {
  await page.goto('/login')
  await page.locator('input[type=email]').fill(EMAIL)
  await page.locator('input[type=password]').fill(PASSWORD)
  await page.locator('button[type=submit]').click()
  await page.waitForURL('**/today', { timeout: 15_000 })
}

interface Host {
  id: string
  project: string
  workspaceId: string
  report: (attention: string, blockedOn?: string) => Promise<void>
  /** What the hooks send on UserPromptSubmit and on Stop (docs/adr/0079,
   *  amendment of 2026-12-08): the prompt with working, the answer with
   *  your_turn. */
  turn: (exchange: { prompt?: string; reply?: string }) => Promise<void>
  /** What a relay that can end its session does with a close: take it,
   *  end the process (nothing to end here), say it is done, or why not. */
  carryOutClose: (failure?: string) => Promise<boolean>
  /** What a relay does (docs/adr/0079): take the next message, say it arrived. */
  deliver: () => Promise<string | null>
  /** What the agent inside the session does: open its worker with the
   *  session's key, then take a task it creates under that title. */
  hold: (title: string) => Promise<string>
  close: () => Promise<void>
}

async function hostSession(
  project: string,
  acceptsMessages = false,
  workspaceId?: string,
): Promise<Host> {
  // Minting a credential is an owner's act, taken explicitly (roles are sudo-style).
  const { ctx, headers } = await authedApi({
    'X-Workspace-Role': 'owner',
    ...(workspaceId ? { 'X-Workspace-Id': workspaceId } : {}),
  })
  const minted = await ctx.post('/agent-tokens', {
    headers,
    data: { name: `e2e-hooks-${project}`, scope: 'cli' },
  })
  expect(minted.ok(), await minted.text()).toBeTruthy()
  const raw = ((await minted.json()) as { raw: string }).raw
  const hooks = {
    Authorization: `Bearer ${raw}`,
    'X-Workspace-Id': headers['X-Workspace-Id'],
    'Content-Type': 'application/json',
  }
  const opened = await ctx.post('/sessions/open', {
    headers: hooks,
    data: {
      agent: 'claude_code',
      host_ref: `e2e-${project}`,
      project,
      machine: 'e2e-box',
      accepts_messages: acceptsMessages,
    },
  })
  expect(opened.ok(), await opened.text()).toBeTruthy()
  const openedBody = (await opened.json()) as { session: { id: string }; join_key: string }
  const id = openedBody.session.id
  return {
    id,
    project,
    workspaceId: headers['X-Workspace-Id'],
    hold: async (title) => {
      const worker = await ctx.post('/tasks/workers', {
        headers: hooks,
        data: { label: `e2e-${project}`, join_key: openedBody.join_key },
      })
      expect(worker.ok(), await worker.text()).toBeTruthy()
      const workerId = ((await worker.json()) as { id: string }).id
      const task = await ctx.post('/tasks', { headers, data: { title } })
      expect(task.ok(), await task.text()).toBeTruthy()
      const taskId = ((await task.json()) as { id: string }).id
      const lease = await ctx.post(`/tasks/${taskId}/leases`, {
        headers: hooks,
        data: { worker_id: workerId },
      })
      expect(lease.ok(), await lease.text()).toBeTruthy()
      return taskId
    },
    report: async (attention, blockedOn) => {
      const r = await ctx.post('/sessions/report', {
        headers: hooks,
        data: { session_id: id, attention, blocked_on: blockedOn ?? null },
      })
      expect(r.ok(), await r.text()).toBeTruthy()
    },
    turn: async (exchange) => {
      const r = await ctx.post('/sessions/report', {
        headers: hooks,
        data: {
          session_id: id,
          attention: exchange.reply === undefined ? 'working' : 'your_turn',
          blocked_on: null,
          ...exchange,
        },
      })
      expect(r.ok(), await r.text()).toBeTruthy()
    },
    carryOutClose: async (failure) => {
      const claimed = await ctx.post('/sessions/messages/claim', {
        headers: hooks,
        data: { session_id: id, kinds: ['text', 'close'] },
      })
      expect(claimed.ok(), await claimed.text()).toBeTruthy()
      const message = ((await claimed.json()) as { message: { id: string; kind: string } | null })
        .message
      if (message === null || message.kind !== 'close') return false
      const settled = await ctx.post('/sessions/messages/outcome', {
        headers: hooks,
        data: { message_id: message.id, delivered: !failure, failure: failure ?? null },
      })
      expect(settled.ok(), await settled.text()).toBeTruthy()
      return true
    },
    deliver: async () => {
      const claimed = await ctx.post('/sessions/messages/claim', {
        headers: hooks,
        data: { session_id: id },
      })
      expect(claimed.ok(), await claimed.text()).toBeTruthy()
      const message = ((await claimed.json()) as { message: { id: string; text: string } | null })
        .message
      if (message === null) return null
      const settled = await ctx.post('/sessions/messages/outcome', {
        headers: hooks,
        data: { message_id: message.id, delivered: true },
      })
      expect(settled.ok(), await settled.text()).toBeTruthy()
      return message.text
    },
    close: async () => {
      await ctx.post('/sessions/close', { headers: hooks, data: { session_id: id } })
      await ctx.dispose()
    },
  }
}

test('a session waiting for a permission is found from any page and read in words', async ({
  page,
}) => {
  const project = `e2e-proj-${Date.now()}`
  const host = await hostSession(project)
  try {
    await host.report('blocked', 'permission')
    await login(page)

    // From any page: the shell says something asks the person, and leads
    // to Oggi, where the session is the first thing that asks.
    const badge = page.getByRole('link', { name: /(ask you something|asks you something|ti chied)/i })
    await expect(badge).toBeVisible({ timeout: 20_000 })
    await badge.click()
    await page.waitForURL('**/today')
    await expect(
      page
        .getByRole('region', { name: /^(Asks you something|Ti chiede qualcosa)$/ })
        .getByRole('listitem')
        .filter({ hasText: project }),
    ).toBeVisible({ timeout: 20_000 })

    await page.goto('/sessions')
    const waiting = page.getByRole('region', { name: /^(Asks you something|Ti chied)/ })
    const row = waiting.getByRole('listitem').filter({ hasText: project })
    await expect(row).toBeVisible()
    await expect(row).toContainText(/(Waiting for a permission|Aspetta un permesso)/)
    await expect(row).toContainText('e2e-box')

    // The session finishes its turn without a question: it no longer asks,
    // it finished. The page reads it again on its own, without a reload.
    await host.report('your_turn')
    const finished = page
      .getByRole('region', { name: /^(Finished, not seen|Finit[oe], non vist)/ })
      .getByRole('listitem')
      .filter({ hasText: project })
    await expect(finished).toContainText(/(Finished, waiting for your next instruction|Ha finito)/, {
      timeout: 30_000,
    })

    // The board keeps one line that leads here.
    await page.goto('/tasks')
    // In the page itself, not the shell's badge, which says the same.
    const line = page
      .getByRole('main')
      .getByRole('link', { name: /^\d+ (sessions?|sessioni?) · /i })
    await expect(line).toBeVisible()
    await line.click()
    await page.waitForURL('**/sessions')
  } finally {
    await host.close()
  }
})

test('a person writes to their session from the page and reads that it arrived', async ({
  page,
}) => {
  const project = `e2e-steer-${Date.now()}`
  const host = await hostSession(project, true)
  try {
    await host.report('your_turn')
    await login(page)
    await page.goto('/sessions')

    const row = page.getByRole('listitem').filter({ hasText: project }).first()
    const box = row.getByRole('textbox', { name: new RegExp(`(Write to|Scrivi a) ${project}`) })
    await expect(box).toBeVisible({ timeout: 20_000 })
    await box.fill('rebase onto 2.4 and stop')
    await row.getByRole('button', { name: /^(Send|Invia)$/ }).click()

    const mine = row.getByRole('list', { name: /(Your last messages to|I tuoi ultimi messaggi a)/ })
    await expect(mine).toContainText('rebase onto 2.4 and stop')
    await expect(mine).toContainText(/(Waiting to be delivered|In attesa di consegna)/)
    await expect(box).toHaveValue('')

    // The relay takes it: the text names who sent it, and the page, reading
    // again on its own, says it arrived.
    const text = await host.deliver()
    expect(text).toContain('rebase onto 2.4 and stop')
    expect(text).toContain('Mycelium sessions page')
    await expect(mine).toContainText(/(Delivered|Consegnato alle) \d\d:\d\d/, { timeout: 30_000 })
  } finally {
    await host.close()
  }
})

test('a session whose machine runs no relay offers nothing to write in', async ({ page }) => {
  const project = `e2e-norelay-${Date.now()}`
  const host = await hostSession(project)
  try {
    await host.report('your_turn')
    await login(page)
    await page.goto('/sessions')
    const row = page.getByRole('listitem').filter({ hasText: project }).first()
    await expect(row).toBeVisible({ timeout: 20_000 })
    await expect(row.getByRole('textbox')).toHaveCount(0)
  } finally {
    await host.close()
  }
})

test('the row shows what the last turn asked and answered, and a close from the page ends the session', async ({
  page,
}) => {
  // Waits for three consecutive 15s polling windows (turn update, failed close,
  // final close), which can exceed the 45s default test timeout on CI.
  test.setTimeout(90_000)
  const project = `e2e-turn-${Date.now()}`
  const host = await hostSession(project, true)
  try {
    await host.turn({ prompt: 'Deliver the task.' })
    await host.turn({
      reply:
        'Status: delivered to verify, CI is yours to start.\n\n' +
        'x'.repeat(1600) +
        '\n\nShall I start CI now, or wait for the second branch?',
    })
    await login(page)
    await page.goto('/sessions')

    const row = page.getByRole('listitem').filter({ hasText: project }).first()
    const turn = row.getByRole('region', { name: /(The last turn of|L’ultimo turno di)/ })
    await expect(turn).toBeVisible({ timeout: 20_000 })
    // The state and the question, though the question is past character 1500.
    await expect(turn).toContainText('Status: delivered to verify, CI is yours to start.')
    await expect(turn).toContainText('Shall I start CI now, or wait for the second branch?')
    await expect(turn).toContainText('Deliver the task.')

    // The next turn replaces the last: only the new exchange is on the row.
    await host.turn({ prompt: 'Start it.' })
    await host.turn({ reply: 'Status: CI started, nothing waits for you.' })
    await expect(turn).toContainText('Status: CI started, nothing waits for you.', {
      timeout: 30_000,
    })
    await expect(turn).not.toContainText('Shall I start CI now')
    await expect(turn).not.toContainText('Deliver the task.')

    // Close, confirmed. The row says it was asked; the relay cannot, and the
    // row says why; asked again, the relay carries it out, and the page says
    // that the session is closed and which task that freed (task 32f751d7).
    const title = `Held by ${project}`
    await host.hold(title)
    const said = row.getByRole('status')
    await row.getByRole('button', { name: new RegExp(`^(Close|Chiudi) ${project}$`) }).click()
    const confirm = row.getByRole('group', { name: new RegExp(`^(Close|Chiudi) ${project}$`) })
    await expect(confirm).toContainText('e2e-box')
    await confirm.getByRole('button', { name: /^(Close it|Chiudila)$/ }).click()
    await expect(said).toContainText(/(Close requested at|Chiusura richiesta alle)/)
    await expect(said).toBeFocused()
    expect(await host.carryOutClose('still_running')).toBe(true)
    await expect(said).toContainText(/(did not stop when asked|non si è fermato alla richiesta)/, {
      timeout: 30_000,
    })
    await row.getByRole('button', { name: new RegExp(`^(Close|Chiudi) ${project}$`) }).click()
    await confirm.getByRole('button', { name: /^(Close it|Chiudila)$/ }).click()
    await expect(said).toContainText(/(Close requested at|Chiusura richiesta alle)/)
    expect(await host.carryOutClose()).toBe(true)
    const closed = page
      .getByRole('list', { name: /^(Sessions just closed|Sessioni appena chiuse)$/ })
      .getByRole('listitem')
      .filter({ hasText: project })
    await expect(closed).toContainText(/(It freed one task|Ha liberato un task)/, {
      timeout: 30_000,
    })
    await expect(closed.getByRole('link', { name: title })).toBeVisible()
    await expect(page.locator('li.sessionrow').filter({ hasText: project })).toHaveCount(0)
  } finally {
    await host.close()
  }
})

// The role chip is left as it is after a login: the person acts as a member of
// the workspace they own (task 32f751d7). On the page of 983e654b the server
// answered 403 here, and the task stayed held.
test('the owner takes a held task back, and reads beside the button that it is free', async ({
  page,
}) => {
  const project = `e2e-back-${Date.now()}`
  const host = await hostSession(project)
  const { ctx, headers } = await authedApi()
  try {
    const taskId = await host.hold(`Held by ${project}`)
    await login(page)
    await page.goto(`/tasks/${taskId}`)
    const said = page.getByRole('status').filter({ hasText: `e2e-${project}` })
    await expect(said).toContainText(/^(Held by|Tenuto da)/, { timeout: 30_000 })

    const back = page.getByRole('button', { name: /^(Take it back|Riprendilo)/ })
    const [answer] = await Promise.all([
      page.waitForResponse((r) => r.url().endsWith(`/tasks/${taskId}/leases/preempt`)),
      back.click(),
    ])
    expect(answer.status()).toBe(200)
    expect(((await answer.json()) as { release_reason: string }).release_reason).toBe('preempted')
    await expect(said).toContainText(/(The task is free|Il task è libero)/)
    await expect(back).toHaveCount(0)
    const leases = await ctx.get(`/tasks/${taskId}/leases`, { headers })
    expect(await leases.json()).toEqual([])
  } finally {
    await ctx.dispose()
    await host.close()
  }
})

test('a held task leads to the session that holds it in one step', async ({ page }) => {
  const project = `e2e-lead-${Date.now()}`
  const host = await hostSession(project)
  try {
    const taskId = await host.hold(`Held by ${project}`)
    await login(page)
    await page.goto(`/tasks/${taskId}`)
    await page
      .getByRole('link', { name: /^(Open its session|Apri la sua sessione)$/ })
      .click({ timeout: 30_000 })
    await expect(page.locator('li.sessionrow').filter({ hasText: project })).toBeFocused({
      timeout: 30_000,
    })
  } finally {
    await host.close()
  }
})

// A held task is on the row, without the stale mark while its holder is
// within the limit. The stale side (thirty minutes without a write of the
// holder) is not reached here: the e2e stack has no clock to move, and the
// mark itself is pinned against Postgres (core/tests/test_agent_sessions.py)
// and in the row's component test.
test('the row lists a task its session holds, not marked stale while it is fresh', async ({
  page,
}) => {
  const project = `e2e-hold-${Date.now()}`
  const title = `Held by ${project}`
  const host = await hostSession(project)
  try {
    await host.report('working')
    await host.hold(title)
    await login(page)
    await page.goto('/sessions')

    const row = page.getByRole('listitem').filter({ hasText: project }).first()
    const tasks = row.getByRole('list', { name: /(touched in its last turn|toccati da)/ })
    const item = tasks.getByRole('listitem').filter({ hasText: title })
    await expect(item).toBeVisible({ timeout: 20_000 })
    await expect(item).toContainText(/(held|in mano)/)
    await expect(item).not.toContainText(/(nothing written|niente scritto)/)
  } finally {
    await host.close()
  }
})

test("a message's link opens the page on its session, and opening it is the person's act", async ({
  page,
}) => {
  // Task 8559f395: the link of "a session is waiting for you" opened the
  // whole list, and the person could not tell which row was theirs. Seen
  // failing before the change: the page ignored `session=`, no row was
  // current, and the session stayed among the finished unseen.
  const others = await Promise.all(
    [1, 2, 3].map((n) => hostSession(`e2e-other-${n}-${Date.now()}`)),
  )
  const project = `e2e-link-${Date.now()}`
  const host = await hostSession(project)
  try {
    for (const o of others) await o.turn({ reply: 'Something else, done.' })
    await host.turn({ prompt: 'split the parser' })
    await host.turn({ reply: 'Split in two.\n\nShall I move the lexer too?' })
    await login(page)

    await page.goto(`/sessions?workspace=${host.workspaceId}&session=${host.id}`)
    const row = page.getByRole('listitem', { name: new RegExp(project) })
    await expect(row).toHaveAttribute('aria-current', 'true', { timeout: 20_000 })
    await expect(row).toBeInViewport()
    await expect(row).toBeFocused()
    // The only one: no other session is current.
    for (const o of others) {
      await expect(page.getByRole('listitem', { name: new RegExp(o.project) })).not.toHaveAttribute(
        'aria-current',
        'true',
      )
    }

    // Opening it from the link marked it seen: it leaves the finished unseen.
    const { ctx, headers } = await authedApi()
    await expect
      .poll(
        async () => {
          const r = await ctx.get('/sessions', { headers })
          const body = (await r.json()) as { sessions: { session_id: string; group: string }[] }
          return body.sessions.find((x) => x.session_id === host.id)?.group
        },
        { timeout: 15_000 },
      )
      .toBe('seen')
    await ctx.dispose()
  } finally {
    await host.close()
    for (const o of others) await o.close()
  }
})

test('the linked session changing group does not take the focus from where the person types', async ({
  page,
}) => {
  // Seen on the first version of the link (a6e68cf4): the row took the focus
  // each time it was mounted, and a change of group mounts it again, so the
  // text being typed in another session's box went nowhere.
  const linked = await hostSession(`e2e-linked-${Date.now()}`, true)
  const other = await hostSession(`e2e-typing-${Date.now()}`, true)
  try {
    for (const h of [linked, other]) {
      await h.turn({ prompt: 'split the parser' })
      await h.turn({ reply: 'Done.' })
    }
    await login(page)
    await page.goto(`/sessions?workspace=${linked.workspaceId}&session=${linked.id}`)
    const row = page.getByRole('listitem', { name: new RegExp(linked.project) })
    await expect(row).toBeFocused({ timeout: 20_000 })
    const box = page
      .getByRole('listitem', { name: new RegExp(other.project) })
      .getByRole('textbox')
    await box.click()
    await box.pressSequentially('hello')

    const working = page
      .getByRole('region', { name: /^(Working|Al lavoro|In corso)/ })
      .getByRole('listitem', { name: new RegExp(linked.project) })
    await expect(working).toHaveCount(0)
    await linked.turn({ prompt: 'a background task ended' })
    await expect(working).toHaveCount(1, { timeout: 30_000 })
    await page.keyboard.type(' world')
    await expect(box).toHaveValue('hello world')
  } finally {
    await linked.close()
    await other.close()
  }
})

test("a message's link opens its session when another workspace is active", async ({ page }) => {
  // The check of 072986a5 measured it: the page listed the active workspace's
  // sessions, the linked one was not among them and stayed unseen.
  // Named last: a login opens the first workspace by name.
  const { ctx, headers } = await authedApi()
  const made = await ctx.post('/workspaces', {
    headers,
    data: { name: `zz-e2e-link-${Date.now()}` },
  })
  expect(made.ok(), await made.text()).toBeTruthy()
  const elsewhere = ((await made.json()) as { id: string }).id
  const there = { ...headers, 'X-Workspace-Id': elsewhere, 'X-Workspace-Role': 'owner' }
  const host = await hostSession(`e2e-elsewhere-${Date.now()}`, false, elsewhere)
  try {
    await host.turn({ prompt: 'split the parser' })
    await host.turn({ reply: 'Shall I move the lexer too?' })
    await login(page)
    const active = await page.evaluate(
      () => (JSON.parse(localStorage.getItem('mycelium.session') ?? '{}') as { workspaceId?: string }).workspaceId,
    )
    expect(active).not.toBe(elsewhere)

    await page.goto(`/sessions?workspace=${elsewhere}&session=${host.id}`)
    const row = page.getByRole('listitem', { name: new RegExp(host.project) })
    await expect(row).toHaveAttribute('aria-current', 'true', { timeout: 20_000 })
    await expect(row).toBeFocused()
    await expect
      .poll(async () => {
        const r = await ctx.get('/sessions', { headers: there })
        const body = (await r.json()) as { sessions: { session_id: string; group: string }[] }
        return body.sessions.find((x) => x.session_id === host.id)?.group
      })
      .toBe('seen')
  } finally {
    await host.close()
    await ctx.post(`/workspaces/${elsewhere}/archive`, { headers: there })
    await ctx.dispose()
  }
})
