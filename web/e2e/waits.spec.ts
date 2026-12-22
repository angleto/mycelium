import { test, expect, type Page } from '@playwright/test'
import { authedApi } from './api'
import { E2E_EMAIL as EMAIL, E2E_PASSWORD as PASSWORD } from './global-setup'

// A task that waits for another says it where it is met, and the wait is
// ended and put back there (docs/adr/0129). On 2026-12-19 a person needed
// three attempts to end one: the task did not say it was waiting, and the
// graph removed the wrong row of two that began alike, with no way back.

async function login(page: Page) {
  await page.goto('/login')
  await page.locator('input[type=email]').fill(EMAIL)
  await page.locator('input[type=password]').fill(PASSWORD)
  await page.locator('button[type=submit]').click()
  await page.waitForURL('**/today', { timeout: 15_000 })
}

const END = /^(Stop waiting|Non aspettare più)$/
const ASK = /^(Stop waiting\?|Non aspettare più\?)$/
const UNDO = /^(Undo|Annulla)$/
const BACK = /^(Put the wait back|Rimetti l’attesa)$/
const BACK_ASK = /^(Put the wait back\?|Rimettere l’attesa\?)$/

async function world() {
  const { ctx, headers } = await authedApi()
  const stamp = Date.now()
  const task = async (title: string) =>
    ((await (await ctx.post('/tasks', { headers, data: { title: `${title} ${stamp}` } })).json()) as { id: string }).id
  const first = await task('shared first')
  const a = await task('reader A')
  const b = await task('reader B')
  for (const successor of [a, b]) {
    const r = await ctx.post('/dependencies', {
      headers,
      data: { predecessor_id: first, successor_id: successor, type: 'FS', reason: 'it reads what that writes' },
    })
    expect(r.ok()).toBe(true)
  }
  const holds = async (id: string) =>
    ((await (await ctx.get(`/tasks/${id}`, { headers })).json()) as { held_back_by: Record<string, unknown>[] }).held_back_by
  return { ctx, stamp, first, a, b, holds }
}

for (const viewport of [
  { width: 1280, height: 900 },
  { width: 390, height: 844 },
]) {
  test(`a held task says why, is let go and held again at ${viewport.width}px`, async ({ page }) => {
    const w = await world()
    await page.setViewportSize(viewport)
    await login(page)
    const before = await w.holds(w.a)
    expect(before).toHaveLength(1)

    await page.goto(`/tasks/${w.a}`)
    const notice = page.getByTestId('wait-notice')
    await expect(notice).toContainText(`shared first ${w.stamp}`)
    await expect(notice).toContainText(/Cannot start until this finishes|Non può iniziare: aspetta che finisca/)
    await expect(notice).toContainText('it reads what that writes')
    // Told before anything else of the task, and reachable without scrolling.
    await expect(notice.getByRole('button', { name: END })).toBeInViewport()

    await notice.getByRole('button', { name: END }).click()
    const dialog = page.getByRole('dialog', { name: ASK })
    await expect(dialog).toContainText(`reader A ${w.stamp}`)
    await expect(dialog).toContainText(`shared first ${w.stamp}`)
    await expect(dialog).toContainText(/able to start immediately|potrà iniziare subito/)
    await dialog.getByRole('button', { name: END }).click()

    await expect(notice).toHaveCount(0)
    expect(await w.holds(w.a)).toEqual([])
    expect(await w.holds(w.b)).toHaveLength(1)

    await page.getByRole('button', { name: UNDO }).click()
    await expect(notice).toContainText('it reads what that writes')
    // As it was, and who put it back is said beside who set it.
    await expect(notice).toContainText(/Put back by|Rimessa da/)
    expect((await w.holds(w.a)).map((h) => ({ ...h, put_back: null }))).toEqual(before)
    await w.ctx.dispose()
  })
}

test('two waits for one task are told apart before either is ended', async ({ page }) => {
  const w = await world()
  await login(page)
  await page.goto(`/tasks/${w.first}`)
  for (const name of ['reader A', 'reader B']) {
    const row = page.locator('.connections__row:not(.connections__row--ended)', { hasText: `${name} ${w.stamp}` })
    await row.getByRole('button', { name: /^(Let it start|Non farlo aspettare più)$/ }).click()
    const dialog = page.getByRole('dialog', { name: ASK })
    await expect(dialog).toContainText(`${name} ${w.stamp}`)
    await expect(dialog).not.toContainText(`${name === 'reader A' ? 'reader B' : 'reader A'} ${w.stamp}`)
    await page.keyboard.press('Escape')
    await expect(dialog).toHaveCount(0)
    // Escape closed the question and not the task under it.
    await expect(row).toBeVisible()
  }
  // The board and the list say it too, each on the task that waits.
  await page.goto('/tasks')
  for (const [view, item] of [
    [/^(Board|Kanban)$/, '.kanban__card'],
    [/^(List|Lista|Elenco)$/, '.taskrow'],
  ] as const) {
    await page.getByRole('tab', { name: view }).click()
    const waiting = page.locator(item, { hasText: `reader A ${w.stamp}` })
    await expect(waiting.locator('.waitbadge')).toContainText(`shared first ${w.stamp}`)
  }
  await w.ctx.dispose()
})

test('on the graph the undo is in view from the last row of a long list', async ({ page }) => {
  const w = await world()
  for (let i = 0; i < 4; i++) await world().then((x) => x.ctx.dispose())
  await login(page)
  await page.goto('/graph')
  // Newest first, so the wait made before the others is below them.
  const row = page.locator('.list li', { hasText: `reader A ${w.stamp}` })
  await row.getByRole('button', { name: END }).click()
  const dialog = page.getByRole('dialog', { name: ASK })
  await expect(dialog).toContainText(`reader A ${w.stamp}`)
  await dialog.getByRole('button', { name: END }).click()
  await expect(row).toHaveCount(0)
  expect(await w.holds(w.a)).toEqual([])
  await expect(page.getByRole('button', { name: UNDO })).toBeInViewport()
  await page.getByRole('button', { name: UNDO }).click()
  await expect(row).toHaveCount(1)
  expect(await w.holds(w.a)).toHaveLength(1)
  await w.ctx.dispose()
})

test('the undo of the latest wait ended is in view when they are many', async ({ page }) => {
  const w = await world()
  const { ctx, headers } = await authedApi()
  const names = ['reader A', 'reader B']
  for (const n of [1, 2, 3, 4]) {
    const title = `one more reader whose title is long enough to take several lines on a phone, number ${n}`
    const t = (await (await ctx.post('/tasks', { headers, data: { title: `${title} ${w.stamp}` } })).json()) as { id: string }
    const r = await ctx.post('/dependencies', {
      headers,
      data: { predecessor_id: w.first, successor_id: t.id, type: 'FS', reason: 'it reads what that writes' },
    })
    expect(r.ok()).toBe(true)
    names.push(title)
  }
  await page.setViewportSize({ width: 390, height: 844 })
  await login(page)
  await page.goto(`/tasks/${w.first}`)
  const box = page.locator('.waitnotice--ended')
  for (const name of names) {
    const row = page.locator('.connections__row:not(.connections__row--ended)', { hasText: `${name} ${w.stamp}` })
    await row.getByRole('button', { name: /^(Let it start|Non farlo aspettare più)$/ }).click()
    await page.getByRole('dialog', { name: ASK }).getByRole('button', { name: END }).click()
    const undo = box.locator('li', { hasText: `${name} ${w.stamp}` }).getByRole('button', { name: UNDO })
    await expect(undo).toBeInViewport({ ratio: 1 })
    // As someone who went looking for an earlier one.
    await box.evaluate((el) => el.scrollTo(0, el.scrollHeight))
  }
  // Else the box never filled, and this test looked at nothing.
  expect(await box.evaluate((el) => el.scrollHeight > el.clientHeight)).toBe(true)
  await ctx.dispose()
  await w.ctx.dispose()
})

test('two waits ended in a row are each put back, also on a phone', async ({ page }) => {
  const w = await world()
  await page.setViewportSize({ width: 390, height: 844 })
  await login(page)
  await page.goto(`/tasks/${w.first}`)
  for (const name of ['reader A', 'reader B']) {
    const row = page.locator('.connections__row:not(.connections__row--ended)', { hasText: `${name} ${w.stamp}` })
    await row.getByRole('button', { name: /^(Let it start|Non farlo aspettare più)$/ }).click()
    await page.getByRole('dialog', { name: ASK }).getByRole('button', { name: END }).click()
    await expect(row).toHaveCount(0)
  }
  const ended = page.locator('.waitnotice--ended li')
  await expect(ended).toHaveCount(2)
  for (const name of ['reader A', 'reader B']) {
    const undo = ended.filter({ hasText: `${name} ${w.stamp}` }).getByRole('button', { name: UNDO })
    await expect(undo).toBeInViewport()
    await undo.click()
    await expect(page.locator('.connections__row:not(.connections__row--ended)', { hasText: `${name} ${w.stamp}` })).toHaveCount(1)
  }
  await expect(ended).toHaveCount(0)
  expect(await w.holds(w.a)).toHaveLength(1)
  expect(await w.holds(w.b)).toHaveLength(1)
  await w.ctx.dispose()
})

// On 2026-12-20 a person ended a wait in production, closed the task, opened
// it again and found no way to put the wait back: the undo lived only on the
// page that had ended it.
for (const viewport of [
  { width: 1280, height: 900 },
  { width: 390, height: 844 },
]) {
  test(`a wait ended is put back after the page is left, at ${viewport.width}px`, async ({ page }) => {
    const w = await world()
    await page.setViewportSize(viewport)
    await login(page)
    await page.goto(`/tasks/${w.a}`)
    const notice = page.getByTestId('wait-notice')
    await notice.getByRole('button', { name: END }).click()
    await page.getByRole('dialog', { name: ASK }).getByRole('button', { name: END }).click()
    await expect(notice).toHaveCount(0)
    expect(await w.holds(w.a)).toEqual([])

    const ended = (where: Page) => where.getByTestId('ended-waits').filter({ hasText: `shared first ${w.stamp}` })
    const putBack = async () => {
      const list = ended(page)
      await list.scrollIntoViewIfNeeded()
      await expect(list).toContainText(/waited for|aspettava che finisse/)
      await expect(list).toContainText('it reads what that writes')
      await expect(list).toContainText(/Ended by|Tolta da/)
      await list.getByRole('button', { name: BACK }).click()
      const dialog = page.getByRole('dialog', { name: BACK_ASK })
      await expect(dialog).toContainText(`reader A ${w.stamp}`)
      await expect(dialog).toContainText(/will not be able to start|non potrà iniziare/)
      await dialog.getByRole('button', { name: BACK }).click()
      await expect(page.getByTestId('wait-notice')).toContainText(`shared first ${w.stamp}`)
      await expect(ended(page)).toHaveCount(0)
      expect(await w.holds(w.a)).toHaveLength(1)
    }

    // Reloaded: the undo is gone with the page, the list is not.
    await page.reload()
    await expect(page.getByRole('button', { name: UNDO })).toHaveCount(0)
    await putBack()

    // Ended again, the task closed, and opened as a window over the list.
    await page.getByTestId('wait-notice').getByRole('button', { name: END }).click()
    await page.getByRole('dialog', { name: ASK }).getByRole('button', { name: END }).click()
    await page.keyboard.press('Escape')
    await page.goto('/tasks')
    await page.locator(`text=reader A ${w.stamp}`).first().click()
    await expect(page.locator('.entity-dialog')).toBeVisible()
    await putBack()
    // The other end of the wait lists it too, and the graph.
    await page.getByTestId('wait-notice').getByRole('button', { name: END }).click()
    await page.getByRole('dialog', { name: ASK }).getByRole('button', { name: END }).click()
    await page.goto(`/tasks/${w.first}`)
    await expect(page.getByTestId('ended-waits')).toContainText(`reader A ${w.stamp}`)
    await page.goto('/graph')
    await expect(page.getByTestId('ended-waits')).toContainText(`reader A ${w.stamp}`)
    await w.ctx.dispose()
  })
}

for (const viewport of [
  { width: 1280, height: 900 },
  { width: 390, height: 844 },
]) {
  test(`a connection reads as title, then reason, then act at ${viewport.width}px`, async ({ page }) => {
    // On 2026-12-21 the title was a column a few characters wide, drawn over
    // what stood beside it. How narrow depended on the reason: one that fits
    // the line stayed next to the title and took its width, a longer one
    // wrapped by itself and hid the defect on a wide window. Hence two.
    const { ctx, headers } = await authedApi()
    const stamp = Date.now()
    const task = async (title: string) =>
      ((await (await ctx.post('/tasks', { headers, data: { title: `${title} ${stamp}` } })).json()) as { id: string }).id
    const long = 'whose title is as long as the titles people really write for their tasks'
    const first = await task(`The first task ${long}`)
    const waits = [
      { reason: 'it reads the table that the first one writes', id: await task(`The second task ${long}`) },
      {
        reason: 'it reads the table that the first one writes, and until then there is nothing to read, so starting earlier would measure an empty table',
        id: await task(`The third task ${long}`),
      },
    ]
    for (const w of waits) {
      const made = await ctx.post('/dependencies', {
        headers,
        data: { predecessor_id: first, successor_id: w.id, type: 'FS', reason: w.reason },
      })
      expect(made.ok()).toBe(true)
    }
    await page.setViewportSize(viewport)
    await login(page)
    const reads = async (other: string, reason: string) => {
      const row = page
        .getByRole('region', { name: /^(Connections|Connessioni)$/ })
        .getByRole('listitem')
        .filter({ has: page.locator(`a[href="/tasks/${other}"]`) })
      await expect(row).toHaveCount(1)
      const box = async (l: ReturnType<typeof row.locator>) => (await l.boundingBox())!
      const title = await box(row.getByRole('link'))
      const why = await box(row.getByText(reason))
      const act = await box(row.getByRole('button'))
      // Under the title, never beside it, and the title is lines, not a column.
      expect(why.y).toBeGreaterThanOrEqual(title.y + title.height - 1)
      expect(title.width).toBeGreaterThan(title.height)
      for (const text of [title, why])
        expect(act.x >= text.x + text.width - 1 || act.y >= text.y + text.height - 1).toBe(true)
      expect(await row.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true)
    }
    await page.goto(`/tasks/${first}`)
    for (const w of waits) await reads(w.id, w.reason)
    await page.goto(`/tasks/${waits[0].id}`)
    await reads(first, waits[0].reason)
    await ctx.dispose()
  })
}

test('on a phone each act of the panel stays with its own item', async ({ page }) => {
  // The first version of the row above (3fc272bb) let every act wrap, and
  // "Disconnect", which asks nothing before acting, sat nearer to the next
  // item than to its own.
  const { ctx, headers } = await authedApi()
  const stamp = Date.now()
  const task = async (title: string) =>
    ((await (await ctx.post('/tasks', { headers, data: { title: `${title} ${stamp}` } })).json()) as { id: string }).id
  const centre = await task('The centre task')
  const long = 'whose title is as long as the titles people really write for their tasks'
  const related = [await task('Short'), await task(`A related task ${long}`), await task('Also short')]
  for (const other of related) {
    const r = await ctx.post('/connections/connect', {
      headers,
      data: { this_kind: 'task', this_id: centre, that_kind: 'task', that_id: other, relation: 'related', direction: 'none' },
    })
    expect(r.ok(), await r.text()).toBe(true)
  }
  for (const n of [1, 2]) {
    const r = await ctx.post('/dependencies', {
      headers,
      data: { predecessor_id: centre, successor_id: await task(`Reader ${n} ${long}`), type: 'FS', reason: 'it reads what that writes' },
    })
    expect(r.ok(), await r.text()).toBe(true)
  }
  await page.setViewportSize({ width: 390, height: 844 })
  await login(page)
  await page.goto(`/tasks/${centre}`)
  const rows = page
    .getByRole('region', { name: /^(Connections|Connessioni)$/ })
    .getByRole('listitem')
  await expect(rows).toHaveCount(5)
  const boxes = await rows.evaluateAll((items) => {
    const lists = [...new Set(items.map((li) => li.parentElement))]
    return items.map((li) => {
      const at = (el: Element) => el.getBoundingClientRect()
      const act = at(li.querySelector('button')!)
      const title = at(li.querySelector('a')!)
      const text = at(li.querySelector('.connections__body')!)
      return {
        wait: !/Disconnect|Scollega/.test(li.textContent!),
        list: lists.indexOf(li.parentElement),
        top: at(li).top,
        act: { top: act.top, bottom: act.bottom, left: act.left },
        title: { top: title.top, bottom: title.bottom, right: title.right },
        text: { bottom: text.bottom },
      }
    })
  })
  expect(boxes.filter((b) => b.wait)).toHaveLength(2)
  for (const [i, b] of boxes.entries()) {
    if (!b.wait) {
      // Beside its title.
      expect(b.act.left).toBeGreaterThanOrEqual(b.title.right - 1)
      expect(b.act.top).toBeLessThan(b.title.bottom)
    }
    const next = boxes[i + 1]
    if (next && next.list === b.list)
      expect(next.top - b.act.bottom).toBeGreaterThan(Math.max(0, b.act.top - b.text.bottom))
  }
  await ctx.dispose()
})
