import { test, expect, type Page } from '@playwright/test'
import { authedApi } from './api'
import { E2E_EMAIL as EMAIL, E2E_PASSWORD as PASSWORD } from './global-setup'

// ADR-0038 layer D (task ec8e141a): the global Cmd/Ctrl+K quick-switcher.
// Its headline is the id branch — typing the 8-char hex CODE of a task
// actually FINDS it (the /tasks + /notes free-text boxes never matched
// the id column, which is exactly the discoverability gap roadmap notes
// hit). This spec drives the real stack and covers: open/close from any
// page, the instant client-side title filter, the id-branch code badge
// with the matched prefix highlighted, Enter-navigation, and the Recent
// section populated by a palette navigation. Asserts by CSS class so it
// is independent of the active UI language.

async function login(page: Page) {
  await page.goto('/login')
  await page.locator('input[type=email]').fill(EMAIL)
  await page.locator('input[type=password]').fill(PASSWORD)
  await page.locator('button[type=submit]').click()
  await page.waitForURL('**/today', { timeout: 15_000 })
}

// Quick-add a task via the /tasks form and return its id, read from the
// detail-route URL. The client select auto-fills from /clients (the
// Personal default); wait for it so the create does not race the
// /tags load (mirrors app.spec's recent-widget setup).
async function createTask(page: Page, title: string): Promise<string> {
  await page.goto('/tasks')
  const form = page.locator('form.quickadd')
  await expect(form.locator('select[required]')).not.toHaveValue('')
  // The recent widget is how this helper reaches the task it just created,
  // and it is closed by default (its own test owns that decision). Open it
  // when it is closed rather than unconditionally: a context that has already
  // chosen must not be toggled shut.
  if ((await page.locator('.recentlist').count()) === 0) {
    await page.locator('.recentwidget__toggle').click()
    await expect(page.locator('.recentlist')).toBeVisible()
  }
  await form.locator('.quickadd__title').fill(title)
  await form.locator('button[type=submit]').click()
  const row = page.locator('.recentlist .recentrow__title', { hasText: title })
  await expect(row).toBeVisible({ timeout: 10_000 })
  await row.click()
  // The row opens the task as a dialog over the list (ADR-0099), its id in
  // the address.
  await page.waitForURL(/open=task%3A[0-9a-f-]{36}/, { timeout: 10_000 })
  const m = page.url().match(/open=task%3A([0-9a-f-]{36})/)
  if (!m) throw new Error(`no task id in URL: ${page.url()}`)
  return m[1]
}

test('Cmd+K quick-switcher: open/close, title filter, id branch, Recent', async ({
  page,
}) => {
  await login(page)
  const stamp = Date.now()
  const title = `QS task ${stamp}`
  const id = await createTask(page, title)
  const prefix = id.replace(/-/g, '').slice(0, 8)
  const pal = page.locator('.cmdk')

  // Opens from the task-detail page with the input focused; Escape closes.
  await page.keyboard.press('ControlOrMeta+k')
  await expect(pal).toBeVisible()
  await expect(pal.locator('.cmdk__input')).toBeFocused()
  await page.keyboard.press('Escape')
  await expect(pal).toBeHidden()

  // Instant title filter: typing the title surfaces the task as a row.
  await page.keyboard.press('ControlOrMeta+k')
  await expect(pal).toBeVisible()
  await pal.locator('.cmdk__input').fill(title)
  await expect(pal.locator('.cmdk__row', { hasText: title })).toBeVisible({
    timeout: 10_000,
  })
  await page.keyboard.press('Escape')
  await expect(pal).toBeHidden()

  // Id branch (the headline) — opens from a *different* page too. Pasting
  // the 8-char hex code resolves the task via /lookup; the code badge
  // shows the matched prefix highlighted, and Enter navigates to it.
  await page.goto('/notes')
  await page.keyboard.press('ControlOrMeta+k')
  await expect(pal).toBeVisible()
  await pal.locator('.cmdk__input').fill(prefix)
  const idRow = pal.locator('.cmdk__row', { hasText: title })
  await expect(idRow).toBeVisible({ timeout: 10_000 })
  await expect(idRow.locator('.cmdk__code mark.cmdk__hl')).toHaveText(prefix)
  await page.keyboard.press('Enter')
  await page.waitForURL(new RegExp(`open=task%3A${id}`), { timeout: 10_000 })
  await expect(page.locator('.entity-dialog')).toBeVisible()

  // Recent: the palette navigation pushed the task to recents, so
  // reopening with an empty query lists it under the Recent section.
  await page.keyboard.press('ControlOrMeta+k')
  await expect(pal).toBeVisible()
  await expect(pal.locator('.cmdk__input')).toHaveValue('')
  await expect(pal.locator('.cmdk__row', { hasText: title })).toBeVisible({
    timeout: 10_000,
  })
  await page.keyboard.press('Escape')
  await expect(pal).toBeHidden()
})

// Task cf2e1540: a note's code comes first even when tasks cite it. The
// palette used to list tasks before notes and cut the list at 20, so a
// note cited by many tasks was buried or absent.
test('Cmd+K: the code of a note cited by tasks opens the note', async ({ page }) => {
  const { ctx, headers } = await authedApi()
  const stamp = Date.now()
  const noteTitle = `QS note ${stamp}`
  const note = await (
    await ctx.post('/notes', { headers, data: { kind: 'text', title: noteTitle } })
  ).json()
  const code = (note.id as string).replace(/-/g, '').slice(0, 8)
  for (let i = 0; i < 3; i++) {
    await ctx.post('/tasks', { headers, data: { title: `QS cites ${code} ${stamp} ${i}` } })
  }
  await ctx.dispose()

  await login(page)
  const pal = page.locator('.cmdk')
  await page.keyboard.press('ControlOrMeta+k')
  await expect(pal).toBeVisible()
  await pal.locator('.cmdk__input').fill(code)
  await expect(pal.locator('.cmdk__row').first()).toContainText(noteTitle, { timeout: 10_000 })
  await page.keyboard.press('Enter')
  await page.waitForURL(new RegExp(`(open=note%3A${note.id}|/notes/${note.id})`), {
    timeout: 10_000,
  })
})
