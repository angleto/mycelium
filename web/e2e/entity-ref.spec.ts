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

  // Paragraph and cell (the editor's chip widget, no link: a press edits
  // it), comment (read view, a link).
  const chips = page.locator('.eref__chip')
  await expect(chips).toHaveCount(3, { timeout: 15_000 })
  for (const chip of await chips.all()) await expect(chip).toContainText(title)
  await expect(page.locator('.cm-md-entity-ref .eref__chip')).toHaveCount(2)
  const inCell = page.locator('.cm-md-tcell .eref__chip')
  await expect(inCell).toHaveCount(1)
  const inComment = page.locator('.anno__body a.eref__chip')
  await expect(inComment).toHaveCount(1)
  await expect(inComment).toHaveAttribute('href', `/tasks/${target}`)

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

  // The address of a task is its dialog over the list (ADR-0099).
  const self = new RegExp(`/tasks\\?open=task%3A${citing}$`)
  await expect(page).toHaveURL(self)
  const dialogs = page.locator('.entity-dialog')
  await expect(dialogs).toHaveCount(1)

  // On the editor's first line the bar opens over the editor's edge and
  // its toolbar, and is still what is under the pointer: laid out inside
  // the chip, the editor's scroller clipped it and the toolbar covered it.
  await page.mouse.move(0, 0)
  const firstLine = page.locator('.cm-md-entity-ref .eref').first()
  await firstLine.locator('.eref__chip').hover()
  const lineBar = firstLine.locator('[role="toolbar"]')
  await expect(lineBar).toBeVisible({ timeout: 2_000 })
  const onTop = await lineBar.evaluate((b) => {
    const r = b.getBoundingClientRect()
    const at = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2)
    return at !== null && b.contains(at)
  })
  expect(onTop).toBe(true)
  await lineBar.getByRole('button').first().click({ timeout: 5_000 })
  await expect(dialogs).toHaveCount(2, { timeout: 10_000 })
  await page.keyboard.press('Escape')
  await expect(dialogs).toHaveCount(1)

  // The eye opens the cited task in a second dialog, over this one; Escape
  // closes that one only, and the address follows.
  await page.mouse.move(0, 0)
  await inCell.hover()
  await page.locator('.cm-md-tcell .eref__bar button').first().click()
  await expect(dialogs).toHaveCount(2, { timeout: 10_000 })
  await expect(page).toHaveURL(new RegExp(`open=task%3A${citing}&open=task%3A${target}$`))
  await page.keyboard.press('Escape')
  await expect(dialogs).toHaveCount(1)
  await expect(page).toHaveURL(self)

  // A press on the chip in the editor opens its source to edit, and opens
  // nothing.
  await inCell.click()
  await expect(page.locator('.cm-md-tcell .eref__chip')).toHaveCount(0)
  // The source shows in the cell (a cell can be drawn as more than one
  // mark around the caret, so the text is looked for, not one element).
  await expect(
    page.locator('.cm-md-tcell', { hasText: `@${target.slice(0, 8)}` }).first(),
  ).toBeVisible()
  await expect(dialogs).toHaveCount(1)
  await expect(page).toHaveURL(self)

  // A link in a comment opens like everything else: a dialog, and Back
  // closes it.
  await inComment.click()
  await expect(dialogs).toHaveCount(2, { timeout: 10_000 })
  await page.goBack()
  await expect(dialogs).toHaveCount(1)
  await expect(page).toHaveURL(self)
})
