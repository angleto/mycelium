import { test, expect, type Page } from '@playwright/test'
import { E2E_EMAIL as EMAIL, E2E_PASSWORD as PASSWORD } from './global-setup'
import { authedApi } from './api'

// The state a chip and the quick switcher show is the task's state now, not
// the one it had when the page first looked its code up (task d364a976). The
// task is moved from outside the page, as an agent does; the page finds out
// from the tasks counter it polls while a chip is on screen.
//
// Seen failing on 983e654b: the chip still read the first state after the 15
// seconds given here, and so did the switcher, until a reload.

async function login(page: Page) {
  await page.goto('/login')
  await page.locator('input[type=email]').fill(EMAIL)
  await page.locator('input[type=password]').fill(PASSWORD)
  await page.locator('button[type=submit]').click()
  await page.waitForURL('**/today', { timeout: 15_000 })
}

test('a task closed elsewhere is closed in an open note and in the quick switcher', async ({
  page,
}) => {
  const { ctx, headers } = await authedApi()
  try {
    const title = `e2e looked up ${Date.now()}`
    const made = await ctx.post('/tasks', { headers, data: { title } })
    expect(made.ok(), `create task: ${made.status()} ${await made.text()}`).toBeTruthy()
    const task = (await made.json()) as { id: string; version: number; state_id: string }
    const code = task.id.slice(0, 8)
    const note = await ctx.post('/notes', {
      headers,
      data: { kind: 'text', title: `e2e citing ${Date.now()}`, text: `see @${code} here\n` },
    })
    expect(note.ok(), `create note: ${note.status()} ${await note.text()}`).toBeTruthy()
    const noteId = ((await note.json()) as { id: string }).id
    const states = (await (
      await ctx.get(`/tasks/${task.id}/states`, { headers })
    ).json()) as { id: string; name: string; is_terminal: boolean }[]
    const first = states.find((s) => s.id === task.state_id)!
    const closed = states.find((s) => s.is_terminal)!

    await login(page)
    await page.goto(`/notes/${noteId}`)
    const chip = page.getByTitle(`${title} (@${code})`)
    await expect(chip).toContainText(`(${first.name})`, { timeout: 30_000 })
    // The switcher has looked the code up once too, so that what it shows
    // below is not merely a first answer.
    // In the switcher: the timer, a dialog too, lists the task in a select.
    const row = page
      .getByRole('dialog', { name: /^(go to|vai a)/i })
      .getByRole('option', { name: title })
    await page.keyboard.press('ControlOrMeta+k')
    await page.keyboard.type(code)
    await expect(row).toContainText(first.name, { timeout: 10_000 })
    await page.keyboard.press('Escape')
    await expect(row).toBeHidden()

    // The seeded workflow goes to its end through the state of the work.
    let version = task.version
    for (const to of [states.find((s) => s.name === 'in_progress')!, closed]) {
      const moved = await ctx.post(`/tasks/${task.id}/state`, {
        headers,
        data: { state_id: to.id, expected_version: version },
      })
      expect(moved.ok(), `move to ${to.name}: ${moved.status()} ${await moved.text()}`).toBeTruthy()
      version = ((await moved.json()) as { version: number }).version
    }

    // One poll of the counter is 5 s; the rest is a slow machine's.
    await expect(chip).toContainText(`(${closed.name})`, { timeout: 15_000 })
    await page.keyboard.press('ControlOrMeta+k')
    await page.keyboard.type(code)
    await expect(row).toContainText(closed.name, { timeout: 10_000 })
  } finally {
    await ctx.dispose()
  }
})
