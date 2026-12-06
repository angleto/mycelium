import { test, expect, type Page } from '@playwright/test'
import { E2E_EMAIL as EMAIL, E2E_PASSWORD as PASSWORD } from './global-setup'
import { authedApi } from './api'

// The one chip of a written reference (task dd291bc6, ADR-0096): the same
// `@<code>` in a paragraph of the visual editor, in one of its table cells and
// in a comment is the same element, with the same title and the same route,
// and a click on the one in the cell opens the entity instead of the table's
// source.

async function login(page: Page) {
  await page.goto('/login')
  await page.locator('input[type=email]').fill(EMAIL)
  await page.locator('input[type=password]').fill(PASSWORD)
  await page.locator('button[type=submit]').click()
  await page.waitForURL('**/notes', { timeout: 15_000 })
}

async function seed(): Promise<{ target: string; title: string; citing: string }> {
  const { ctx, headers } = await authedApi()
  const title = `e2e eref target ${Date.now()}`
  const target = (await (await ctx.post('/tasks', { headers, data: { title } })).json()).id as string
  const code = target.slice(0, 8)
  const description = `vedi @${code} qui\n\n| a |\n| --- |\n| @${code} |\n`
  const citing = (
    await (
      await ctx.post('/tasks', { headers, data: { title: `e2e eref citing ${Date.now()}`, description } })
    ).json()
  ).id as string
  await ctx.post(`/tasks/${citing}/comments`, { headers, data: { body: `anche @${code}` } })
  await ctx.dispose()
  return { target, title, citing }
}

test('the same @ reference is the same chip in a paragraph, a table cell and a comment', async ({
  page,
}) => {
  const { target, title, citing } = await seed()
  await login(page)
  await page.goto(`/tasks/${citing}`)

  const chips = page.locator('a.eref__chip')
  // Paragraph and cell (the editor's chip widget: a cell is source drawn as
  // a grid, ADR-0098), comment (read view).
  await expect(chips).toHaveCount(3, { timeout: 15_000 })
  for (const chip of await chips.all()) {
    await expect(chip).toContainText(title)
    await expect(chip).toHaveAttribute('href', `/tasks/${target}`)
  }
  await expect(page.locator('.cm-md-entity-ref a.eref__chip')).toHaveCount(2)
  const inCell = page.locator('.cm-md-tcell a.eref__chip')
  await expect(inCell).toHaveCount(1)
  const inComment = page.locator('.anno__body a.eref__chip')
  await expect(inComment).toHaveCount(1)

  // The bar appears on hover, over the text.
  await inCell.hover()
  await expect(page.locator('.cm-md-tcell [role="toolbar"]')).toBeVisible({ timeout: 2_000 })

  // The keyboard reaches the same bar: focus on the chip opens it, and Tab
  // moves into its actions.
  await page.mouse.move(0, 0)
  await inComment.focus()
  const bar = page.locator('.anno__body [role="toolbar"]')
  await expect(bar).toBeVisible({ timeout: 2_000 })
  await page.keyboard.press('Tab')
  await expect(bar.getByRole('button').first()).toBeFocused()

  // A click on the chip in the cell opens the entity, in the same tab.
  await inCell.click()
  await page.waitForURL(`**/tasks/${target}`, { timeout: 10_000 })
})
