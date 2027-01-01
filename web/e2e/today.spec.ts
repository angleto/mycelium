import { test, expect, type APIRequestContext, type Page } from '@playwright/test'
import { authedApi } from './api'
import { E2E_EMAIL as EMAIL, E2E_PASSWORD as PASSWORD } from './global-setup'

// Oggi, the home (task dae41bb8): what waits for the person appears there,
// in its group, and resolves from its row.
//
// The e2e database is long-lived and shared by every spec, so each row is
// found by a title unique to this run, never by position; the badge's count
// is compared with itself before and after, never with a number.

async function login(page: Page) {
  await page.goto('/login')
  await page.locator('input[type=email]').fill(EMAIL)
  await page.locator('input[type=password]').fill(PASSWORD)
  await page.locator('button[type=submit]').click()
  await page.waitForURL('**/today', { timeout: 15_000 })
}

type Api = { ctx: APIRequestContext; headers: Record<string, string> }

async function ok<T>(r: Awaited<ReturnType<APIRequestContext['post']>>): Promise<T> {
  expect(r.ok(), await r.text()).toBeTruthy()
  return (await r.json()) as T
}

/** A second person, a member of the e2e admin's workspace: whoever assigns
 *  a comment to the admin. Signed up with an address unique to the run (the
 *  database is shared and long-lived) and added by the owner, as the
 *  members page does. */
async function colleague(api: Api, run: number): Promise<Api> {
  const email = `e2e-colleague-${run}@example.com`
  await ok(
    await api.ctx.post('/auth/signup', {
      data: { email, password: 'E2eColleaguePw123' },
    }),
  )
  await ok(
    await api.ctx.post('/workspaces/me/members', {
      headers: { ...api.headers, 'X-Workspace-Role': 'owner' },
      data: { email, role: 'member' },
    }),
  )
  const auth = await ok<{ token: string }>(
    await api.ctx.post('/auth/login', { data: { email, password: 'E2eColleaguePw123' } }),
  )
  return {
    ctx: api.ctx,
    headers: {
      Authorization: `Bearer ${auth.token}`,
      'X-Workspace-Id': api.headers['X-Workspace-Id'],
      'Content-Type': 'application/json',
    },
  }
}

async function myHandle(api: Api): Promise<string> {
  const me = await ok<{ user_id: string }>(
    await api.ctx.get('/auth/me', { headers: api.headers }),
  )
  const actors = await ok<{ kind: string; ref_id: string; handle: string }[]>(
    await api.ctx.get('/actors', { headers: api.headers }),
  )
  return actors.find((a) => a.kind === 'user' && a.ref_id === me.user_id)!.handle
}

async function hostSession(api: Api, project: string) {
  const minted = await ok<{ raw: string }>(
    await api.ctx.post('/agent-tokens', {
      headers: { ...api.headers, 'X-Workspace-Role': 'owner' },
      data: { name: `e2e-hooks-${project}`, scope: 'cli' },
    }),
  )
  const hooks = {
    Authorization: `Bearer ${minted.raw}`,
    'X-Workspace-Id': api.headers['X-Workspace-Id'],
    'Content-Type': 'application/json',
  }
  const opened = await ok<{ session: { id: string } }>(
    await api.ctx.post('/sessions/open', {
      headers: hooks,
      data: { agent: 'claude_code', host_ref: `e2e-${project}`, project, machine: 'e2e-box' },
    }),
  )
  const id = opened.session.id
  const report = async (data: Record<string, unknown>) =>
    ok(await api.ctx.post('/sessions/report', { headers: hooks, data: { session_id: id, ...data } }))
  return {
    report,
    close: async () => {
      await api.ctx.post('/sessions/close', { headers: hooks, data: { session_id: id } })
    },
  }
}

async function task(api: Api, title: string, extra: Record<string, unknown> = {}) {
  return ok<{ id: string; version: number }>(
    await api.ctx.post('/tasks', { headers: api.headers, data: { title, ...extra } }),
  )
}

type State = { id: string; name: string; checks_work: boolean; is_terminal: boolean }

async function states(api: Api, workflowId?: string): Promise<State[]> {
  let id = workflowId
  if (!id) {
    const wfs = await ok<{ id: string; is_default: boolean }[]>(
      await api.ctx.get('/workflows', { headers: api.headers }),
    )
    id = wfs.find((w) => w.is_default)!.id
  }
  return ok<State[]>(await api.ctx.get(`/workflows/${id}/states`, { headers: api.headers }))
}

/** A project of this run whose workflow has a checking station: the e2e
 *  workspace's default workflow has none, and changing the default would
 *  change it for every other spec on the shared database. */
async function projectWithStation(api: Api, run: number) {
  const owner = { ...api.headers, 'X-Workspace-Role': 'owner' }
  const wf = await ok<{ id: string }>(
    await api.ctx.post('/workflows', {
      headers: owner,
      data: {
        name: `e2e stations ${run}`,
        states: [
          { name: 'todo', ord: 0, is_initial: true },
          { name: 'in_progress', ord: 1 },
          { name: 'verify', ord: 2, checks_work: true },
          { name: 'done', ord: 3, is_terminal: true },
        ],
        transitions: [
          { from_state: 'todo', to_state: 'in_progress' },
          { from_state: 'in_progress', to_state: 'verify' },
          { from_state: 'verify', to_state: 'done' },
          { from_state: 'verify', to_state: 'todo' },
        ],
      },
    }),
  )
  const project = await ok<{ id: string; version: number }>(
    await api.ctx.post('/projects', { headers: owner, data: { name: `e2e-today-${run}` } }),
  )
  await ok(
    await api.ctx.patch(`/projects/${project.id}/workflow`, {
      headers: owner,
      data: { expected_version: project.version, workflow_id: wf.id },
    }),
  )
  return { projectId: project.id, workflowId: wf.id }
}

async function move(api: Api, taskId: string, names: string[], workflowId?: string) {
  const all = await states(api, workflowId)
  for (const name of names) {
    const t = await ok<{ version: number }>(
      await api.ctx.get(`/tasks/${taskId}`, { headers: api.headers }),
    )
    await ok(
      await api.ctx.post(`/tasks/${taskId}/state`, {
        headers: api.headers,
        data: { expected_version: t.version, state_id: all.find((s) => s.name === name)!.id },
      }),
    )
  }
}

const region = (page: Page, name: RegExp) => page.getByRole('region', { name })
const ASKS = /^(Asks you something|Ti chiede qualcosa)$/
const ADDRESSED = /^(Addressed to you|Indirizzato a te)$/
const FINISHED = /^(Finished, not seen|Finito, non visto)$/

async function badgeCount(page: Page): Promise<number> {
  const badge = page.getByRole('link', { name: /(ask you something|asks you something|ti chied)/i })
  if ((await badge.count()) === 0) return 0
  const label = (await badge.getAttribute('aria-label')) ?? ''
  const m = /(\d+)/.exec(label)
  return m ? Number(m[1]) : 1
}

test('a waiting session, a task to verify, a proposal and a closed note each resolve from their row', async ({
  page,
}) => {
  const run = Date.now()
  const { ctx, headers } = await authedApi()
  const api = { ctx, headers }
  const project = `e2e-today-${run}`
  const host = await hostSession(api, project)
  try {
    // A session that finished asking something.
    await host.report({ attention: 'working', prompt: 'Deliver it.', turn: 't1' })
    await host.report({
      attention: 'your_turn',
      reply: 'Delivered to verify.\n\nShall I start CI now?',
      turn: 't1',
    })

    // A task in verify whose verifier is the person.
    const station = await projectWithStation(api, run)
    const verified = await task(api, `e2e verify ${run}`, { project_tag_id: station.projectId })
    await ok(
      await ctx.post('/tasks/verifier', {
        headers: { ...headers, 'X-Workspace-Role': 'owner' },
        data: { task_id: verified.id, expected_version: verified.version, verifier_handle: EMAIL },
      }),
    )
    await move(api, verified.id, ['in_progress', 'verify'], station.workflowId)

    // A link proposal between two notes of this run.
    const noteA = await ok<{ id: string }>(
      await ctx.post('/notes', { headers, data: { kind: 'text', title: `e2e idea A ${run}` } }),
    )
    const noteB = await ok<{ id: string }>(
      await ctx.post('/notes', { headers, data: { kind: 'text', title: `e2e idea B ${run}` } }),
    )
    await ok(
      await ctx.post('/garden/link-proposals', {
        headers,
        data: { source_note_id: noteA.id, target_note_id: noteB.id },
      }),
    )

    // A note whose linked work is closed.
    const closing = await task(api, `e2e closing ${run}`)
    await ok(
      await ctx.post(`/tasks/${closing.id}/notes`, {
        headers,
        data: { kind: 'text', title: `e2e closed theme ${run}`, text: 'done' },
      }),
    )
    await move(api, closing.id, ['in_progress', 'done'])

    await login(page)

    // The session asks: it is in the first group, and "seen" resolves it.
    const asks = region(page, ASKS)
    const sessionRow = asks.getByRole('listitem').filter({ hasText: project })
    await expect(sessionRow).toBeVisible({ timeout: 20_000 })
    await sessionRow.getByRole('button', { name: /(seen|vist)/i }).click()
    await expect(sessionRow).toHaveCount(0, { timeout: 20_000 })

    // The task to verify opens over Oggi, and closing it there resolves it.
    const verifyRow = asks.getByRole('listitem').filter({ hasText: `e2e verify ${run}` })
    await expect(verifyRow).toBeVisible()
    await verifyRow.getByRole('link', { name: `e2e verify ${run}` }).click()
    await page.waitForURL(/\/today\?open=task%3A/, { timeout: 15_000 })
    const dialog = page.locator('.entity-dialog')
    await expect(dialog).toBeVisible()
    const done = (await states(api, station.workflowId)).find((s) => s.name === 'done')!
    await dialog.getByLabel(/^(State|Stato)$/).selectOption(done.id)
    await page.goBack()
    await expect(verifyRow).toHaveCount(0, { timeout: 20_000 })

    // The proposal is addressed to the person, and is accepted from its row.
    const addressed = region(page, ADDRESSED)
    const proposalRow = addressed
      .getByRole('listitem')
      .filter({ hasText: `e2e idea A ${run}` })
    await expect(proposalRow).toBeVisible()
    await proposalRow.getByRole('button', { name: /^(Accept|Accetta)$/ }).click()
    await expect(proposalRow).toHaveCount(0, { timeout: 20_000 })

    // The closed note waits as finished; archiving it resolves it.
    const finished = region(page, FINISHED)
    const noteRow = finished.getByRole('listitem').filter({ hasText: `e2e closed theme ${run}` })
    await expect(noteRow).toBeVisible()
    await noteRow.getByRole('button', { name: /^(Archive|Archivia)$/ }).click()
    await expect(noteRow).toHaveCount(0, { timeout: 20_000 })
  } finally {
    await host.close()
    await ctx.dispose()
  }
})

test('a comment assigned to the person shows in their Oggi, opens at its anchor, and goes when unassigned', async ({
  page,
}) => {
  const run = Date.now()
  const { ctx, headers } = await authedApi()
  const api = { ctx, headers }
  try {
    const handle = await myHandle(api)
    const doc = await task(api, `e2e commented ${run}`, {
      description: `The first line.\n\nA sentence to review ${run}.`,
    })
    const assigner = await colleague(api, run)
    const comment = await ok<{ id: string; version: number }>(
      await ctx.post('/annotations/comment', {
        headers: assigner.headers,
        data: {
          doc_kind: 'task_description',
          doc_id: doc.id,
          body: `Is this right ${run}?`,
          anchor_quote: `A sentence to review ${run}`,
          anchor_domain: 'source',
          assignee_handle: handle,
        },
      }),
    )

    await login(page)
    const addressed = region(page, ADDRESSED)
    const row = addressed.getByRole('listitem').filter({ hasText: `e2e commented ${run}` })
    await expect(row).toBeVisible({ timeout: 20_000 })
    await expect(row).toContainText(`Is this right ${run}?`)

    // The link opens the document over Oggi, landing on the comment.
    await row.getByRole('link', { name: `e2e commented ${run}` }).click()
    await page.waitForURL(new RegExp(`comment=${comment.id}`), { timeout: 15_000 })
    const pop = page.locator('.anno-pop--modal')
    await expect(pop).toBeVisible({ timeout: 15_000 })
    await expect(pop).toContainText(`A sentence to review ${run}`)
    await page.keyboard.press('Escape')
    await page.goBack()

    // Not addressed to whoever assigned it.
    const theirs = await ok<{ groups: { items: { annotation_id?: string | null }[] }[] }>(
      await ctx.get('/today', { headers: assigner.headers }),
    )
    expect(theirs.groups.flatMap((g) => g.items).map((i) => i.annotation_id)).not.toContain(
      comment.id,
    )

    // Unassigned: the row goes.
    await ok(
      await ctx.post(`/annotations/${comment.id}/assign`, {
        headers: assigner.headers,
        data: { expected_version: comment.version, clear: true },
      }),
    )
    await page.reload()
    await expect(
      page.getByRole('listitem').filter({ hasText: `e2e commented ${run}` }),
    ).toHaveCount(0, { timeout: 20_000 })
  } finally {
    await ctx.dispose()
  }
})

test('the badge counts a blocked session and not one that finished without a question', async ({
  page,
}) => {
  const run = Date.now()
  const { ctx, headers } = await authedApi()
  const api = { ctx, headers }
  const project = `e2e-badge-${run}`
  const host = await hostSession(api, project)
  try {
    await login(page)
    const initialToday = page.waitForResponse(
      (r) => new URL(r.url()).pathname === '/api/today' && r.ok(),
    )
    await page.goto('/notes')
    const { asks_you: before } = (await (await initialToday).json()) as { asks_you: number }

    await host.report({ attention: 'blocked', blocked_on: 'permission' })
    await page.reload()
    const badge = page.getByRole('link', { name: /(ask you something|asks you something|ti chied)/i })
    await expect(badge).toBeVisible({ timeout: 20_000 })
    await expect.poll(() => badgeCount(page), { timeout: 20_000 }).toBe(before + 1)
    await expect(badge).toHaveClass(/sessionsbadge--blocked/)

    // It finishes its turn and asks nothing: it waits for nobody.
    await host.report({ attention: 'working', prompt: 'Go on.', turn: 't2' })
    await host.report({ attention: 'your_turn', reply: 'Done. The gate is green.', turn: 't2' })
    await page.reload()
    await expect.poll(() => badgeCount(page), { timeout: 20_000 }).toBe(before)

    // And Oggi has it as finished, not as asking.
    await page.goto('/today')
    await expect(
      region(page, FINISHED).getByRole('listitem').filter({ hasText: project }),
    ).toBeVisible({ timeout: 20_000 })
  } finally {
    await host.close()
    await ctx.dispose()
  }
})
