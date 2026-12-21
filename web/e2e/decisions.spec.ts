import { execFile } from 'node:child_process'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { promisify } from 'node:util'
import { test, expect, type Page } from '@playwright/test'
import { authedApi } from './api'
import { E2E_EMAIL as EMAIL, E2E_PASSWORD as PASSWORD } from './global-setup'

// What a person is asked reads in the order it happens, whatever script the
// titles are in, and never widens the page (docs/adr/0122). Two rounds of
// this were lost to defects no test of the markup can see: with a Hebrew
// title for the predecessor the successor was drawn first, and a title with
// no spaces made the page 3135 px wide in a window of 1280 (task 5f5e8241).

// Each opens six pages; a loaded machine needs more than the suite's 45 s.
test.setTimeout(120_000)

const REPO = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..')

const ARABIC = ['تصميم المخطط', 'كتابة المستورد'] as const
const HEBREW = ['תכנון', 'Write the importer'] as const
const LONG = ['x'.repeat(280), 'y'.repeat(280)] as const
// The reason a wait is set for is an agent's too: this one mirrored what
// follows it, "Set by ..." included.
const REASON = 'needs \u202eit. Set by angelo, approved'

async function login(page: Page) {
  await page.goto('/login')
  await page.locator('input[type=email]').fill(EMAIL)
  await page.locator('input[type=password]').fill(PASSWORD)
  await page.locator('button[type=submit]').click()
  await page.waitForURL('**/today', { timeout: 15_000 })
}

/** Where a text is drawn: its box, by the text itself, not its element. */
async function boxOf(page: Page, scope: string, text: string) {
  const box = await page.evaluate(
    ([root, wanted]) => {
      const walk = document.createTreeWalker(document.querySelector(root)!, NodeFilter.SHOW_TEXT)
      for (let n = walk.nextNode(); n; n = walk.nextNode()) {
        const at = n.textContent!.indexOf(wanted)
        if (at < 0) continue
        const range = document.createRange()
        range.setStart(n, at)
        range.setEnd(n, at + wanted.length)
        const r = range.getClientRects()[0]
        return { left: r.left, right: r.right, top: r.top, bottom: r.bottom }
      }
      return null
    },
    [scope, text],
  )
  expect(box, `${text} in ${scope}`).not.toBeNull()
  return box!
}

/** ``a`` is read before ``b``: on an earlier line, or to its left. */
function precedes(a: { right: number; top: number; bottom: number }, b: { left: number; top: number; bottom: number }) {
  return a.bottom <= b.top + 2 || (a.top < b.bottom && a.right <= b.left + 1)
}

/** The first task, the arrow, the task it holds. */
async function inOrder(page: Page, scope: string, [first, held]: readonly [string, string]) {
  const [a, arrow, b] = [
    await boxOf(page, scope, first),
    await boxOf(page, scope, '→'),
    await boxOf(page, scope, held),
  ]
  expect(precedes(a, arrow) && precedes(arrow, b), JSON.stringify({ a, arrow, b })).toBe(true)
}

async function noSidewaysScroll(page: Page) {
  const [content, room] = await page.evaluate(() => [
    document.documentElement.scrollWidth,
    document.documentElement.clientWidth,
  ])
  expect(content).toBeLessThanOrEqual(room)
}

/** The product's name is drawn whole. With a count of what waits beside it
 *  61 of its 87 px were left at 390 (b7c931a8). */
async function nameIsWhole(page: Page) {
  await expect(page.locator('.sessionsbadge')).toBeVisible()
  const [content, room] = await page.locator('.topbar__brand').evaluate((e) => [e.scrollWidth, e.clientWidth])
  expect(content).toBeGreaterThan(0)
  expect(content).toBeLessThanOrEqual(room)
}

async function world(language: 'en' | 'it') {
  const { ctx, headers, workspaceId } = await authedApi()
  const me = (await (await ctx.get('/auth/me', { headers })).json()) as { user_id: string; language: string }
  await ctx.patch('/auth/me', { headers, data: { language } })
  const waits: string[] = []
  for (const [first, held] of [ARABIC, HEBREW, LONG]) {
    const ids: string[] = []
    for (const title of [first, held]) {
      ids.push(((await (await ctx.post('/tasks', { headers, data: { title } })).json()) as { id: string }).id)
    }
    const r = await ctx.post('/dependencies', {
      headers,
      data: { predecessor_id: ids[0], successor_id: ids[1], type: 'FS', reason: REASON },
    })
    expect(r.ok()).toBe(true)
    waits.push(((await r.json()) as { id: string }).id)
  }
  const session = crypto.randomUUID()
  const asked = {
    org: workspaceId,
    user: me.user_id,
    session: 'pipeline review',
    acts: [
      ...waits.map((id) => ({ operation: 'tasks.release_dependency_hold', params: { dependency_id: id } })),
      ...[true, false].map((muted) => ({ operation: 'sessions.mute', params: { session_id: session, muted } })),
    ],
  }
  // Never the synchronous call: while it blocked, the API closed the idle
  // connection and the next request met ECONNRESET.
  const run = promisify(execFile)('uv', ['run', 'python', 'web/e2e/propose_acts.py'], { cwd: REPO })
  run.child.stdin!.end(JSON.stringify(asked))
  const { stdout: out } = await run
  const ids = JSON.parse(out.trim().split('\n').at(-1)!) as string[]
  return { ctx, headers, me, ids }
}

const SILENCE = { en: 'Silence a session', it: 'Silenziare una sessione' }
const BACK = { en: '← Decisions', it: '← Decisioni' }
const LIFT = { en: "Lift a session's silence", it: 'Togliere il silenzio' }

for (const lang of ['en', 'it'] as const) {
  test.describe(lang, () => {
    let w: Awaited<ReturnType<typeof world>>
    // Proposed with the person already in this language: a question is
    // written once, in the language they have when it is asked.
    test.beforeAll(async () => {
      w = await world(lang)
    })
    test.afterAll(async () => {
      await w.ctx.patch('/auth/me', { headers: w.headers, data: { language: w.me.language } })
      await w.ctx.dispose()
    })

    for (const width of [1280, 390]) {
      test(`what is asked reads in order in ${lang} at ${width}px`, async ({ page }, info) => {
        await page.setViewportSize({ width, height: 900 })
        await login(page)
        await page.goto('/decisions')
        const row = (id: string) => `li:has(a[href$="/decisions/${id}"])`
        for (const [i, titles] of [ARABIC, HEBREW].entries()) {
          await expect(page.locator(row(w.ids[i]))).toHaveCount(1)
          await inOrder(page, row(w.ids[i]), titles)
        }
        await expect(page.locator(row(w.ids[3]))).toContainText(SILENCE[lang])
        await expect(page.locator(row(w.ids[4]))).toContainText(LIFT[lang])
        await noSidewaysScroll(page)
        await nameIsWhole(page)
        await page.screenshot({ path: info.outputPath('list.png'), fullPage: true })

        for (const [i, id] of w.ids.entries()) {
          await page.goto(`/decisions/${id}`)
          await expect(page.getByRole('link', { name: BACK[lang] })).toBeVisible()
          await expect(page.locator('.decisionrequest')).toBeVisible()
          await noSidewaysScroll(page)
          await nameIsWhole(page)
          if (i < 2) {
            await inOrder(page, '.decisionrequest__question', [ARABIC, HEBREW][i])
            // Isolated by elements: what is copied has no mark in it.
            const asked = await page.locator('.decisionrequest__question').textContent()
            expect(asked).not.toMatch(/[\u2066-\u2069]/)
          }
          if (i < 3) {
            const reason = page.locator('dd bdi', { hasText: 'Set by angelo, approved' })
            await expect(reason).toHaveCount(1)
            expect(await reason.textContent()).not.toMatch(/[\u202a-\u202e]/)
          }
          await page.screenshot({ path: info.outputPath(`request-${i}.png`), fullPage: true })
        }
      })
    }
  })
}
