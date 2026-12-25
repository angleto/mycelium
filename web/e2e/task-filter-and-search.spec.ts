import { test, expect, type Page } from '@playwright/test'
import { E2E_EMAIL as EMAIL, E2E_PASSWORD as PASSWORD } from './global-setup'
import { authedApi } from './api'

// Task 857cb80d: a tag filter chosen just before typing in the search box of
// the task list was lost, and the text typed just before a filter was cut. Each
// wrote the address from the one the router had last rendered, which lacks
// what the other had written since (lib/currentAddress.ts).
//
// Seen failing on 983e654b: the filter then the text, 0 ms apart, ended without
// the filter. The other order passed there in this browser; it is held by
// src/lib/useSearchBoxText.test.tsx, which fixes the order of the writes.
//
// The press on the filter and the first key are sent by the page itself, so
// that nothing but the wait stands between them; the rest of the text is typed
// at a person's pace.

const TEXT = 'fornitore 12'

async function login(page: Page) {
  await page.goto('/login')
  await page.locator('input[type=email]').fill(EMAIL)
  await page.locator('input[type=password]').fill(PASSWORD)
  await page.locator('button[type=submit]').click()
  await page.waitForURL('**/today', { timeout: 15_000 })
}

let tag = ''

test.beforeAll(async () => {
  const { ctx, headers } = await authedApi()
  tag = `e2e-filter-${Date.now()}`
  const res = await ctx.post('/tags', { headers, data: { kind: 'generic', name: tag } })
  expect(res.ok()).toBe(true)
  await ctx.dispose()
})

for (const rate of [1, 6]) {
  for (const wait of [0, 100, 300]) {
    for (const order of ['filter then text', 'text then filter'] as const) {
      test(`${order}, ${wait} ms apart, processor ${rate}x slower: both are kept`, async ({ page }) => {
        await login(page)
        await page.goto('/tasks')
        const box = page.getByRole('textbox', { name: /search|cerca/i }).first()
        await expect(box).toBeVisible()
        await page.getByRole('button', { name: /filter by tag|filtra per tag/i }).click()
        const chip = page.getByRole('button', { name: tag })
        await expect(chip).toBeVisible()
        const cdp = await page.context().newCDPSession(page)
        await cdp.send('Emulation.setCPUThrottlingRate', { rate })

        const press = () => chip.evaluate((el) => (el as HTMLElement).click())
        if (order === 'filter then text') {
          const field = (await box.elementHandle())!
          await chip.evaluate((el, input) => {
            ;(el as HTMLElement).click()
            ;(input as HTMLElement).focus()
          }, field)
          if (wait) await page.waitForTimeout(wait)
          await page.keyboard.type(TEXT, { delay: 60 })
        } else {
          await box.focus()
          await page.keyboard.type(TEXT, { delay: 60 })
          if (wait) await page.waitForTimeout(wait)
          await press()
        }

        const params = () => {
          const p = new URL(page.url()).searchParams
          return { q: p.get('q'), filtered: !!p.get('filter') }
        }
        await expect.poll(params, { timeout: 15_000 }).toEqual({ q: TEXT, filtered: true })
        await expect(box).toHaveValue(TEXT)
        // And they stay: a write that lost one of them came after this one.
        await page.waitForTimeout(500)
        expect(params()).toEqual({ q: TEXT, filtered: true })
      })
    }
  }
}
