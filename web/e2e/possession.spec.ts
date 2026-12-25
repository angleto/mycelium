import { test, expect, type Page } from '@playwright/test'
import { E2E_EMAIL as EMAIL, E2E_PASSWORD as PASSWORD } from './global-setup'
import { authedApi } from './api'

// Possession (ADR-0063) on the BOARD, which is the half the unit tests
// cannot reach: they prove the badge renders from a possession, not that
// the board ever hands it one. The wiring is a request, a map and a
// lookup, and each of the three can be right while the card stays blank.
//
// It matters because of what a blank card means here. Ten sessions pull
// from the same column; a taken card that looks free is the collision
// this whole mechanism exists to prevent, discovered one round of wasted
// work later. The task page already said it -- but only to somebody who
// had opened that task, which is exactly the person who no longer needs
// telling.
//
// Seeded through the API rather than clicked into being: a lease is
// taken by a working session, and there is no way to open one from the
// interface (nor should there be -- it is what an agent session does at
// startup).

async function login(page: Page, email = EMAIL, password = PASSWORD) {
  await page.goto('/login')
  await page.locator('input[type=email]').fill(email)
  await page.locator('input[type=password]').fill(password)
  await page.locator('button[type=submit]').click()
  await page.waitForURL('**/today', { timeout: 15_000 })
}

test('the board says which cards are taken, and by which session', async ({ page }) => {
  const api = await authedApi()
  const title = `possession-e2e-${Date.now()}`
  const freeTitle = `possession-e2e-free-${Date.now()}`
  const passedTitle = `possession-e2e-passed-${Date.now()}`
  const author = `w7-${Date.now()}`
  // Unique per run, and not decoration: the e2e database is long
  // lived, a session stays open until somebody closes it, and two runs
  // sharing a label would leave the assertions pointing at whichever
  // row sorted first.
  const label = `verify-${Date.now()}`
  let taskId = ''
  let freeId = ''
  let freeVersion = 1
  let passedId = ''
  let passedVersion = 1
  let authorId = ''
  let taskVersion = 1
  let workerId = ''
  try {
    const taskRes = await api.ctx.post('/tasks', {
      headers: api.headers,
      data: { title },
    })
    expect(
      taskRes.ok(),
      `create task failed: ${taskRes.status()} ${await taskRes.text()}`,
    ).toBeTruthy()
    const task = (await taskRes.json()) as { id: string; version: number }
    taskId = task.id
    taskVersion = task.version

    // A second card, deliberately unheld. The negative case needs a row
    // that is certainly free and certainly rendered: "some other row has
    // no badge" is an assertion about whatever else happens to be in the
    // workspace, which on a fresh database is nothing at all.
    const freeRes = await api.ctx.post('/tasks', {
      headers: api.headers,
      data: { title: freeTitle },
    })
    expect(
      freeRes.ok(),
      `create free task failed: ${freeRes.status()} ${await freeRes.text()}`,
    ).toBeTruthy()
    const freeTask = (await freeRes.json()) as { id: string; version: number }
    freeId = freeTask.id
    freeVersion = freeTask.version

    // A third card, handed on and then left alone: taken by a session,
    // moved to the next station, which releases the lease in the same
    // transaction. Nobody holds it now, and who passed it here is the
    // fact that decides whether the reader should be the one to check
    // it.
    const passedRes = await api.ctx.post('/tasks', {
      headers: api.headers,
      data: { title: passedTitle },
    })
    expect(
      passedRes.ok(),
      `create passed task failed: ${passedRes.status()} ${await passedRes.text()}`,
    ).toBeTruthy()
    const passedTask = (await passedRes.json()) as { id: string; version: number }
    passedId = passedTask.id
    passedVersion = passedTask.version

    const authorRes = await api.ctx.post('/tasks/workers', {
      headers: api.headers,
      data: { label: author },
    })
    expect(authorRes.ok(), `open author worker failed: ${authorRes.status()}`).toBeTruthy()
    authorId = ((await authorRes.json()) as { id: string }).id

    await api.ctx.post(`/tasks/${passedTask.id}/leases`, {
      headers: api.headers,
      data: { worker_id: authorId },
    })
    const states = (await (
      await api.ctx.get(`/tasks/${passedTask.id}/states`, { headers: api.headers })
    ).json()) as { id: string; name: string }[]
    const working = states.find((x) => x.name === 'in_progress')
    expect(working, 'the default workflow has an in_progress station').toBeTruthy()
    const movedRes = await api.ctx.post(`/tasks/${passedTask.id}/state`, {
      headers: api.headers,
      data: {
        state_id: working!.id,
        expected_version: passedTask.version,
        worker_id: authorId,
      },
    })
    expect(
      movedRes.ok(),
      `handoff move failed: ${movedRes.status()} ${await movedRes.text()}`,
    ).toBeTruthy()
    passedVersion = ((await movedRes.json()) as { version: number }).version

    const workerRes = await api.ctx.post('/tasks/workers', {
      headers: api.headers,
      data: { label },
    })
    expect(
      workerRes.ok(),
      `open worker failed: ${workerRes.status()} ${await workerRes.text()}`,
    ).toBeTruthy()
    const worker = (await workerRes.json()) as { id: string }
    workerId = worker.id

    const leaseRes = await api.ctx.post(`/tasks/${task.id}/leases`, {
      headers: api.headers,
      data: { worker_id: worker.id },
    })
    expect(
      leaseRes.ok(),
      `acquire lease failed: ${leaseRes.status()} ${await leaseRes.text()}`,
    ).toBeTruthy()

    await login(page)
    await page.goto('/tasks')

    // The kanban is what the board opens on, so it is what is asserted
    // first. The NAME travels, not the id: nobody reading a board
    // resolves a uuid, which is why the server resolves it into the
    // projection rather than making every client ask.
    const card = page.locator('.kanban__card', { hasText: title }).first()
    await expect(card).toBeVisible({ timeout: 15_000 })
    await expect(card.locator('.leasebadge')).toContainText(label)

    // And the list, which is a second component reading the same map: a
    // badge wired into one view and not the other is the likelier
    // mistake, not a badge that renders nowhere.
    await page.getByRole('tab', { name: /^(list|lista)$/i }).click()
    const row = page.locator('li.taskrow', { hasText: title }).first()
    await expect(row).toBeVisible({ timeout: 15_000 })
    await expect(row.locator('.leasebadge')).toContainText(label)

    // A card nobody holds carries no badge. Asserted on the same page as
    // the positive case, because a badge that rendered on every row would
    // satisfy the assertions above and say nothing.
    const freeRow = page.locator('li.taskrow', { hasText: freeTitle }).first()
    await expect(freeRow).toBeVisible()
    await expect(freeRow.locator('.leasebadge')).toHaveCount(0)

    // And a card nobody holds that WAS handed here says who by, in the
    // quiet variant: one fact per row, and on a free card that fact is
    // the provenance.
    const passedRow = page.locator('li.taskrow', { hasText: passedTitle }).first()
    await expect(passedRow).toBeVisible()
    await expect(passedRow.locator('.leasebadge--handoff')).toContainText(author)

    // And the sessions running, with what each one holds. Nothing in the
    // app showed this before: the possession of one task was visible on
    // that task, so "how many agents are running, and on what" had
    // nowhere to be asked. The board keeps one line that counts them and
    // leads to the sessions page, and the page has the row (docs/adr/0078,
    // section 5). Asserted last because following the line leaves the
    // board. The worker here was opened outside any agent session, so its
    // row is named by its label and is never a quiet one: it was heard
    // from just now.
    const summary = page.locator('p.sessionssummary a')
    await expect(summary).toBeVisible()
    await summary.click()
    await page.waitForURL('**/sessions')
    const sessionRow = page.locator('li.sessionrow', { hasText: label })
    await expect(sessionRow).toBeVisible({ timeout: 15_000 })
    await expect(sessionRow.locator('.sessionrow__task')).toContainText(title)
  } finally {
    // Closing the session gives back everything it holds, which is the
    // fast half of recovery and also the tidy-up this spec owes: an open
    // worker outlives the run otherwise.
    if (workerId) {
      await api.ctx.post(`/tasks/workers/${workerId}/close`, {
        headers: api.headers,
        data: {},
      })
    }
    if (taskId) {
      await api.ctx.post(`/tasks/${taskId}/delete`, {
        headers: api.headers,
        data: { expected_version: taskVersion },
      })
    }
    if (passedId) {
      await api.ctx.post(`/tasks/${passedId}/delete`, {
        headers: api.headers,
        data: { expected_version: passedVersion },
      })
    }
    if (authorId) {
      await api.ctx.post(`/tasks/workers/${authorId}/close`, {
        headers: api.headers,
        data: {},
      })
    }
    if (freeId) {
      await api.ctx.post(`/tasks/${freeId}/delete`, {
        headers: api.headers,
        data: { expected_version: freeVersion },
      })
    }
    await api.ctx.dispose()
  }
})

// A refusal is said beside the button and announced, with its reason (task
// 32f751d7). The person is an owner when the page opens and no longer when they
// press: the page cannot know, so the server's answer is what they read.
// Reloaded, the page knows, and names who can do it instead of offering it.
test('a refused take back says why beside the button', async ({ page }) => {
  const api = await authedApi()
  const run = Date.now()
  const email = `e2e-owner-${run}@example.com`
  const password = 'E2eOwnerPw12345'
  const asOwner = { ...api.headers, 'X-Workspace-Role': 'owner' }
  const label = `held-${run}`
  let workerId = ''
  try {
    const up = await api.ctx.post('/auth/signup', { data: { email, password } })
    expect(up.ok(), await up.text()).toBeTruthy()
    const added = await api.ctx.post('/workspaces/me/members', {
      headers: asOwner,
      data: { email, role: 'owner' },
    })
    expect(added.ok(), await added.text()).toBeTruthy()
    const member = ((await added.json()) as { user_id: string; email: string }[]).find(
      (m) => m.email === email,
    )!
    const worker = await api.ctx.post('/tasks/workers', { headers: api.headers, data: { label } })
    workerId = ((await worker.json()) as { id: string }).id
    const task = await api.ctx.post('/tasks', {
      headers: api.headers,
      data: { title: `refused-e2e-${run}` },
    })
    const taskId = ((await task.json()) as { id: string }).id
    const lease = await api.ctx.post(`/tasks/${taskId}/leases`, {
      headers: api.headers,
      data: { worker_id: workerId },
    })
    expect(lease.ok(), await lease.text()).toBeTruthy()

    await login(page, email, password)
    // The link names the workspace, as the one in a message does.
    await page.goto(`/tasks/${taskId}?workspace=${api.workspaceId}`)
    const back = page.getByRole('button', { name: /^(Take it back|Riprendilo)/ })
    await expect(back).toBeVisible({ timeout: 30_000 })

    const demoted = await api.ctx.patch(`/workspaces/me/members/${member.user_id}`, {
      headers: asOwner,
      data: { role: 'member' },
    })
    expect(demoted.ok(), await demoted.text()).toBeTruthy()
    const [answer] = await Promise.all([
      page.waitForResponse((r) => r.url().endsWith(`/tasks/${taskId}/leases/preempt`)),
      back.click(),
    ])
    expect(answer.status()).toBe(403)
    const why = /^(Only an owner of the workspace can|Solo un proprietario del workspace può)/
    await expect(back.locator('..').getByRole('alert')).toContainText(why)
    await expect(page.getByRole('status').filter({ hasText: label })).toBeVisible()

    await page.reload()
    await expect(page.getByText(why)).toBeVisible({ timeout: 30_000 })
    await expect(back).toHaveCount(0)
  } finally {
    if (workerId) {
      await api.ctx.post(`/tasks/workers/${workerId}/close`, { headers: api.headers, data: {} })
    }
    await api.ctx.dispose()
  }
})
