import { test, expect, type Page } from '@playwright/test'
import { E2E_EMAIL as EMAIL, E2E_PASSWORD as PASSWORD } from './global-setup'
import { authedApi } from './api'

// Moving a task on its page (task 774fed68), end to end: the select offers
// the moves of the task's OWN workflow (a project's, here, not the
// workspace default), and choosing a state that closes the work as a
// duplicate asks for the original before anything moves, then records it.
// The unit tests pin the control against a mocked server; what only this
// can show is that the page reads the project's workflow and that the
// close the person makes is the close the server records.
//
// Seeded through the API: a workflow of its own, a project using it and
// two tasks in that project, so nothing here depends on, or changes, the
// workspace's default workflow that the other specs move tasks through.

async function login(page: Page) {
  await page.goto('/login')
  await page.locator('input[type=email]').fill(EMAIL)
  await page.locator('input[type=password]').fill(PASSWORD)
  await page.locator('button[type=submit]').click()
  await page.waitForURL('**/today', { timeout: 15_000 })
}

test('a task is closed as a duplicate from its page, naming the original', async ({ page }) => {
  // Writing a workflow and binding it to a project is the owner's.
  const api = await authedApi({ 'X-Workspace-Role': 'owner' })
  const stamp = Date.now()
  try {
    const wf = await api.ctx.post('/workflows', {
      headers: api.headers,
      data: {
        name: `e2e-close-${stamp}`,
        states: [
          { name: 'open', ord: 0, is_initial: true },
          { name: 'check', ord: 1, checks_work: true },
          { name: 'shipped', ord: 2, is_terminal: true, closes_work: true },
          {
            name: 'same-as',
            ord: 3,
            is_terminal: true,
            closes_work: true,
            close_evidence: 'duplicate_of',
          },
        ],
        transitions: [
          { from_state: 'open', to_state: 'check' },
          { from_state: 'check', to_state: 'open' },
          { from_state: 'check', to_state: 'shipped' },
          { from_state: 'check', to_state: 'same-as' },
          { from_state: 'shipped', to_state: 'open' },
          { from_state: 'same-as', to_state: 'open' },
        ],
      },
    })
    expect(wf.ok(), `create workflow: ${wf.status()} ${await wf.text()}`).toBeTruthy()
    const workflowId = ((await wf.json()) as { id: string }).id

    const pj = await api.ctx.post('/projects', {
      headers: api.headers,
      data: { name: `e2e-close-${stamp}` },
    })
    expect(pj.ok(), `create project: ${pj.status()} ${await pj.text()}`).toBeTruthy()
    const projectId = ((await pj.json()) as { id: string }).id
    const projects = (await (
      await api.ctx.get('/projects', { headers: api.headers })
    ).json()) as { id: string; version: number }[]
    const profile = projects.find((p) => p.id === projectId)!
    const bind = await api.ctx.patch(`/projects/${projectId}/workflow`, {
      headers: api.headers,
      data: { workflow_id: workflowId, expected_version: profile.version },
    })
    expect(bind.ok(), `bind workflow: ${bind.status()} ${await bind.text()}`).toBeTruthy()

    const create = async (title: string) => {
      const r = await api.ctx.post('/tasks', {
        headers: api.headers,
        data: { title, project_tag_id: projectId },
      })
      expect(r.ok(), `create task: ${r.status()} ${await r.text()}`).toBeTruthy()
      return (await r.json()) as { id: string; version: number }
    }
    const original = await create(`e2e-original-${stamp}`)
    const copy = await create(`e2e-copy-${stamp}`)
    const states = (await (
      await api.ctx.get(`/workflows/${workflowId}/states`, { headers: api.headers })
    ).json()) as { id: string; name: string }[]
    const stateId = (name: string) => states.find((s) => s.name === name)!.id
    const toCheck = await api.ctx.post(`/tasks/${copy.id}/state`, {
      headers: api.headers,
      data: { state_id: stateId('check'), expected_version: copy.version },
    })
    expect(toCheck.ok(), `into check: ${toCheck.status()} ${await toCheck.text()}`).toBeTruthy()

    // The body of a move, read in the page: the client clones each request to
    // replay it after a 401, and Chromium reports no body for a request that
    // was cloned (``postData()`` is null), so it is read from a copy here.
    const moves: unknown[] = []
    await page.exposeFunction('e2eMoveSent', (body: string) => moves.push(JSON.parse(body)))
    await page.addInitScript((path) => {
      const send = window.fetch
      window.fetch = async (input, init) => {
        if (input instanceof Request && input.method === 'POST' && input.url.endsWith(path)) {
          const report = (window as unknown as { e2eMoveSent: (body: string) => Promise<void> })
            .e2eMoveSent
          await report(await input.clone().text())
        }
        return send(input, init)
      }
    }, `/tasks/${copy.id}/state`)

    await login(page)
    await page.goto(`/tasks/${copy.id}`)
    // The page's own control, not a row of the list the page may open over.
    const select = page.locator('.taskdetail__work').getByRole('combobox', { name: 'State' })
    await expect(select).toBeVisible()
    // The project's workflow, from where the task is: nothing of the
    // default's, and no state the task cannot reach from here.
    await expect(select.locator('option')).toHaveText(['check', 'open', 'shipped', 'same-as'])

    await select.selectOption({ label: 'same-as' })
    const evidence = page.getByRole('group', { name: /same-as/ })
    await expect(evidence).toBeVisible()
    // Nothing moved yet: the close waits for the original.
    const still = (await (
      await api.ctx.get(`/tasks/${copy.id}`, { headers: api.headers })
    ).json()) as { state: string }
    expect(still.state).toBe('check')

    await evidence.locator('input').fill(`e2e-original-${stamp}`)
    await evidence.getByRole('button', { name: `e2e-original-${stamp}` }).click()
    // A person's close is taken without the original too, so the state
    // alone would not show it was named: the move itself is read.
    const answered = page.waitForResponse(
      (r) => r.request().method() === 'POST' && r.url().endsWith(`/tasks/${copy.id}/state`),
    )
    await evidence.getByRole('button', { name: /Close as same-as/ }).click()
    const response = await answered
    expect(response.status()).toBe(200)
    expect(moves).toEqual([
      expect.objectContaining({ state_id: stateId('same-as'), duplicate_of: original.id }),
    ])

    // The field is gone and the select reads the state the task is now in.
    await expect(evidence).toBeHidden()
    await expect(select).toHaveValue(stateId('same-as'))
    const closed = (await (
      await api.ctx.get(`/tasks/${copy.id}`, { headers: api.headers })
    ).json()) as { state: string }
    expect(closed.state).toBe('same-as')
    const moved = await api.ctx.get(`/tasks/${original.id}`, { headers: api.headers })
    expect(((await moved.json()) as { state: string }).state).toBe('open')
  } finally {
    await api.ctx.dispose()
  }
})
