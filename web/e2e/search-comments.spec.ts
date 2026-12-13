import { test, expect, type Page, type Response } from '@playwright/test'
import { E2E_EMAIL as EMAIL, E2E_PASSWORD as PASSWORD } from './global-setup'
import { authedApi } from './api'

// Task 5b1d64f0, docs/adr/0120: a sentence written in a task's comment finds
// the task, with the comment shown under it as the snippet, from the two
// boxes a person types it in: the task list's search box and the Cmd/Ctrl+K
// palette. The word is only in the comment, never in the title, so the
// client-side title filter cannot be what shows the row.

async function login(page: Page) {
  await page.goto('/login')
  await page.locator('input[type=email]').fill(EMAIL)
  await page.locator('input[type=password]').fill(PASSWORD)
  await page.locator('button[type=submit]').click()
  await page.waitForURL('**/notes', { timeout: 15_000 })
}

async function seed(word: string): Promise<{ taskId: string; commentId: string; title: string }> {
  const { ctx, headers } = await authedApi()
  const title = `e2e diario ${Date.now()}`
  const task = await (await ctx.post('/tasks', { headers, data: { title } })).json()
  const comment = await (
    await ctx.post('/annotations/comment', {
      headers,
      data: {
        doc_kind: 'task_description',
        doc_id: task.id,
        body: `oggi il fornitore ha confermato ${word} per giovedi`,
      },
    })
  ).json()
  await ctx.dispose()
  return { taskId: task.id as string, commentId: comment.id as string, title }
}

function searchFor(page: Page, word: string): Promise<Response> {
  return page.waitForResponse(
    (r) =>
      r.url().endsWith('/search') &&
      r.request().method() === 'POST' &&
      (r.request().postData() ?? '').includes(word),
    { timeout: 15_000 },
  )
}

async function expectCommentHit(res: Response, taskId: string, commentId: string) {
  expect(res.ok()).toBeTruthy()
  const hits = (await res.json()) as { kind: string; task_id: string | null; comment_id?: string | null }[]
  const row = hits.find((h) => h.kind === 'task' && h.task_id === taskId)
  expect(row, JSON.stringify(hits)).toBeTruthy()
  expect(row?.comment_id).toBe(commentId)
}

test('a word from a task comment finds the task in the list and the palette', async ({
  page,
}) => {
  const word = `zubrovat${Date.now().toString(36)}`
  const { taskId, commentId, title } = await seed(word)
  await login(page)

  // The task list's search box.
  await page.goto('/tasks')
  const box = page.getByPlaceholder(/state:in_progress/)
  const listed = searchFor(page, word)
  await box.fill(word)
  await expectCommentHit(await listed, taskId, commentId)
  // By its title, whichever view (kanban or list) the context last chose.
  await expect(page.getByText(title, { exact: true }).first()).toBeVisible({ timeout: 10_000 })
  // ...with the comment as its snippet, the matched word highlighted.
  const listSnippet = page.locator('.kanban__snippet, .taskrow__snippet').filter({ hasText: word })
  await expect(listSnippet).toBeVisible()
  await expect(listSnippet.locator('mark.search-snippet__hl')).toHaveText(word)

  // The palette, from another page.
  await page.goto('/notes')
  await page.keyboard.press('ControlOrMeta+k')
  const pal = page.locator('.cmdk')
  await expect(pal).toBeVisible()
  const palette = searchFor(page, word)
  await pal.locator('.cmdk__input').fill(word)
  await expectCommentHit(await palette, taskId, commentId)
  const row = pal.locator('.cmdk__row', { hasText: title })
  await expect(row).toBeVisible({ timeout: 10_000 })
  await expect(row.locator('.cmdk__snippet mark.search-snippet__hl')).toHaveText(word)
})
