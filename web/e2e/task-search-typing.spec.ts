import { test, expect, type Page } from '@playwright/test'
import { E2E_EMAIL as EMAIL, E2E_PASSWORD as PASSWORD } from './global-setup'

// Task 4e9e8325: typing fast in the task list's search box lost characters
// while "searching…" showed. The box was controlled by the URL's ``q``, and
// the router applies every location change inside a React transition, which
// an urgent update (the "searching" flag, the list re-filtering) interrupts:
// the input committed with the previous text and the next keystroke landed on
// it.
//
// Observed failing, 20 December 2026, CPU throttled 6x as below:
// - the first test on 2.6 a87463ce, 3 runs of 3: of the 50 characters typed
//   the box held "fo" or "fao";
// - the second test with the fix but without the branch that ends the wait
//   when the URL equals the text written, 2 runs of 2: the box stayed on
//   "alfa beta" instead of following the navigation to "gamma".
// Observed failing, 21 December 2026: the third test on the first round of
// the fix (c2a1c0a9), the box stayed on "alfab" with the URL at "zeta". The
// fourth has not been seen failing here; what it guards is seen failing in
// useSearchBoxText.test.tsx.

async function login(page: Page) {
  await page.goto('/login')
  await page.locator('input[type=email]').fill(EMAIL)
  await page.locator('input[type=password]').fill(PASSWORD)
  await page.locator('button[type=submit]').click()
  await page.waitForURL('**/today', { timeout: 15_000 })
}

function searchBox(page: Page) {
  // The box's accessible name is its placeholder ("Search…" / "Cerca…").
  return page.getByRole('textbox', { name: /search|cerca/i }).first()
}

test('every character typed fast into the task search box stays in it and in the URL', async ({
  page,
}) => {
  // A slow server keeps "searching…" on screen for the whole burst, which is
  // when the characters went missing.
  await page.route('**/search', async (route) => {
    await new Promise((r) => setTimeout(r, 800))
    await route.continue()
  })
  await login(page)
  await page.goto('/tasks')
  // A slower machine than the runner: the interruption needs renders that
  // take longer than the gap between two keystrokes.
  const cdp = await page.context().newCDPSession(page)
  await cdp.send('Emulation.setCPUThrottlingRate', { rate: 6 })

  const text = 'fornitore conferma consegna giovedi mattina presto'
  const box = searchBox(page)
  await box.click()
  await page.keyboard.type(text, { delay: 10 })

  await expect(box).toHaveValue(text)
  await expect
    .poll(() => new URL(page.url()).searchParams.get('q'), { timeout: 10_000 })
    .toBe(text)
})

test('a link carrying q and the Back button still set the task search box', async ({ page }) => {
  await login(page)
  await page.goto('/tasks?q=alfa')
  const box = searchBox(page)
  await expect(box).toHaveValue('alfa')

  await box.fill('alfa beta')
  await expect.poll(() => new URL(page.url()).searchParams.get('q')).toBe('alfa beta')

  // Away and back: the list URL, with its q, is the Back target.
  await page.goto('/today')
  await page.goBack()
  await expect(searchBox(page)).toHaveValue('alfa beta')

  // A character typed and deleted at once writes back the text the URL
  // already holds; the box must still follow the next navigation.
  await searchBox(page).press('End')
  await page.keyboard.type('x', { delay: 0 })
  await page.keyboard.press('Backspace')
  await expect(searchBox(page)).toHaveValue('alfa beta')

  // A navigation inside the page that changes q from outside the box (the
  // route stays mounted, as with Back) replaces its text.
  await page.evaluate(() => {
    window.history.pushState(null, '', '/tasks?q=gamma')
    window.dispatchEvent(new PopStateEvent('popstate'))
  })
  await expect(searchBox(page)).toHaveValue('gamma')
})

test('a keystroke and a navigation in the same task: the box follows that navigation and the next', async ({
  page,
}) => {
  await login(page)
  await page.goto('/tasks?q=alfa')
  await expect(searchBox(page)).toHaveValue('alfa')
  // One input event and one popstate before React renders either: the
  // router has not rendered the keystroke's URL when the navigation arrives.
  await page.evaluate(() => {
    const input = [...document.querySelectorAll('input')].find((i) =>
      /search|cerca/i.test(i.placeholder),
    )!
    const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
    setValue.call(input, 'alfab')
    input.dispatchEvent(new Event('input', { bubbles: true }))
    window.history.pushState(null, '', '/tasks?q=zeta')
    window.dispatchEvent(new PopStateEvent('popstate'))
  })
  await expect(searchBox(page)).toHaveValue('zeta')
  await page.evaluate(() => {
    window.history.pushState(null, '', '/tasks?q=omega')
    window.dispatchEvent(new PopStateEvent('popstate'))
  })
  await expect(searchBox(page)).toHaveValue('omega')
})

test('Back onto a list address the box wrote sets the box to it', async ({ page }) => {
  await login(page)
  await page.goto('/tasks')
  await searchBox(page).fill('alfa')
  await expect.poll(() => new URL(page.url()).searchParams.get('q')).toBe('alfa')
  // A navigation inside the page to another q, then Back to the entry the
  // box wrote: the route stays mounted, so only the navigation can set it.
  await page.evaluate(() => {
    window.history.pushState(null, '', '/tasks?q=beta')
    window.dispatchEvent(new PopStateEvent('popstate'))
  })
  await expect(searchBox(page)).toHaveValue('beta')
  await page.goBack()
  await expect.poll(() => new URL(page.url()).searchParams.get('q')).toBe('alfa')
  await expect(searchBox(page)).toHaveValue('alfa')
})
