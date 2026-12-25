import { test, expect, type Page } from '@playwright/test'
import { E2E_EMAIL as EMAIL, E2E_PASSWORD as PASSWORD } from './global-setup'

// Task afcfc1b2 (docs/adr/0136): whoever creates a task near one that exists
// is told, with a link to it, and is not stopped.
//
// The tasks are really created. Which one is near is written into the answer
// here, because the API these specs run against in CI has no embedding model
// and compares nothing; what the server says is api/tests/
// test_similar_existing_api.py.
//
// Seen failing on 97643a41: nothing was said.

/** Every task created from now on is told of the one created before it. */
async function nearThePrevious(page: Page) {
  let before: { id: string; title: string; state: string }[] = []
  await page.route('**/api/tasks', async (route) => {
    if (route.request().method() !== 'POST') return route.fallback()
    const response = await route.fetch()
    const made = await response.json()
    await route.fulfill({ response, json: { ...made, similar_existing: before } })
    before = [{ id: made.id, title: made.title, state: 'todo' }]
  })
}

async function login(page: Page) {
  await page.goto('/login')
  await page.locator('input[type=email]').fill(EMAIL)
  await page.locator('input[type=password]').fill(PASSWORD)
  await page.locator('button[type=submit]').click()
  await page.waitForURL('**/today', { timeout: 15_000 })
}

const quickAdd = async (page: Page, title: string, open = false) => {
  const quick = page.locator('form.quickadd')
  await page.getByPlaceholder(/quick add a task|aggiungi task al volo/i).fill(title)
  // It takes a client by itself, once the list of them is there.
  await expect(quick.getByRole('combobox', { name: /^client/i })).toHaveValue(/.+/, { timeout: 15_000 })
  await (open
    ? quick.getByRole('button', { name: /add & open|aggiungi e apri/i })
    : quick.locator('button[type=submit]')
  ).click()
}
const said = (page: Page) => page.getByRole('status').filter({ hasText: /this looks like|somiglia a/i })

test('a task near one that exists is made, and says which', async ({ page }) => {
  const word = `w${Date.now()}`
  const title = `Heron count drops twice weekly in the ${word} marsh since the end of May`
  await login(page)
  await nearThePrevious(page)
  await page.goto('/tasks')
  await quickAdd(page, title)
  await expect(page.getByText(title).first()).toBeVisible()
  await expect(said(page)).toHaveCount(0)

  await quickAdd(page, `${title} again`)
  await expect(said(page).getByRole('link', { name: title, exact: true })).toBeVisible()
  await expect(page.getByText(`${title} again`).first()).toBeVisible()

  // The link opens the task that existed, over the list.
  await said(page).getByRole('link', { name: title, exact: true }).click()
  await expect(page.getByRole('dialog')).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(page.getByRole('dialog')).toHaveCount(0)

  await said(page).getByRole('button').click()
  await expect(said(page)).toHaveCount(0)
})

test('opened as it is made, the task itself says which', async ({ page }) => {
  const word = `w${Date.now()}`
  const title = `Otter tracks counted by hand along the ${word} river after the first snow`
  await login(page)
  await nearThePrevious(page)
  await page.goto('/tasks')
  await quickAdd(page, title)
  await expect(page.getByText(title).first()).toBeVisible()

  await quickAdd(page, `${title} again`, true)
  const dialog = page.getByRole('dialog')
  // The task is created, then opened: two answers to wait for.
  await expect(dialog.getByRole('status').getByRole('link', { name: title, exact: true })).toBeVisible({
    timeout: 30_000,
  })
})
