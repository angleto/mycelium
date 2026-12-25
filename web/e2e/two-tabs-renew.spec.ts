import { expect, test, type BrowserContext, type Page } from '@playwright/test'
import { E2E_EMAIL, E2E_PASSWORD } from './global-setup'

// Two tabs of a browser share one session, and renewing it spends the token
// they both hold: the second to renew presented a spent one, which the server
// takes for a stolen one, and both tabs were signed out. An access token lives
// for an hour: here the server's answer to an expired one is given by hand.

type Session = { token: string; refreshToken: string }

const stored = (page: Page) =>
  page.evaluate(() => JSON.parse(localStorage.getItem('mycelium.session') ?? 'null') as Session)

async function signIn(page: Page): Promise<void> {
  await page.goto('/login')
  await page.getByLabel('Email').fill(E2E_EMAIL)
  await page.getByLabel('Password').fill(E2E_PASSWORD)
  await page.getByRole('button', { name: 'Sign in' }).click()
  await expect(page.getByRole('link', { name: 'Tasks', exact: true })).toBeVisible()
}

/** The page is opened and given what it asks the server for: a tab whose session
 * has ended shows it too, for a moment. */
async function open(page: Page, name: 'Tasks' | 'Notes'): Promise<void> {
  const asked = `/api/${name.toLowerCase()}`
  const given = page.waitForResponse((r) => new URL(r.url()).pathname.startsWith(asked) && r.ok())
  await page.getByRole('link', { name, exact: true }).click()
  await given
  await expect(page).toHaveURL(new RegExp(`/${name.toLowerCase()}`))
  await expect(page.getByRole('heading', { name, level: 1 })).toBeVisible()
}

/** ``token`` has expired for ``page``, and for no other tab: a page asks for
 * things by itself as well, and one just opened would renew the token before the
 * tab whose turn the test is about. */
async function expire(page: Page, token: string): Promise<void> {
  await page.route('**/api/**', async (route) => {
    if (route.request().headers()['authorization'] !== `Bearer ${token}`) return route.fallback()
    await route.fulfill({ status: 401, json: { code: 'auth.token_invalid', detail: 'expired' } })
  })
}

/** A second tab of the session, and the token both hold. */
async function twoTabs(context: BrowserContext, a: Page): Promise<{ b: Page; token: string }> {
  await signIn(a)
  const b = await context.newPage()
  await b.goto('/tasks')
  await expect(b.getByRole('heading', { name: 'Tasks', level: 1 })).toBeVisible()
  return { b, token: (await stored(a)).token }
}

/** The token the tabs share once it is no longer ``before``. */
async function renewed(page: Page, before: string): Promise<string> {
  await expect.poll(async () => (await stored(page))?.token ?? before).not.toBe(before)
  return (await stored(page)).token
}

test('two tabs that renew at the same instant both stay signed in', async ({ context, page: a }) => {
  const { b, token } = await twoTabs(context, a)
  // The first renewal goes no further until a second one is there, or until it
  // is clear that the other tab is not sending one.
  let asked = 0
  let both = () => {}
  const together = new Promise<void>((resolve) => (both = resolve))
  await context.route('**/api/auth/refresh', async (route) => {
    asked += 1
    if (asked > 1) both()
    await Promise.race([together, new Promise((resolve) => setTimeout(resolve, 5_000))])
    await route.fallback()
  })
  await Promise.all([expire(a, token), expire(b, token)])
  await Promise.all([open(a, 'Notes'), open(b, 'Notes')])
  const second = await renewed(a, token)
  expect(asked).toBe(1)
  await Promise.all([expire(a, second), expire(b, second)])
  await Promise.all([open(a, 'Tasks'), open(b, 'Tasks')])
  await renewed(b, second)
  expect(asked).toBe(2)
})

test('a tab left aside while another renewed is still signed in', async ({ context, page: a }) => {
  const { b, token } = await twoTabs(context, a)
  await expire(a, token)
  await open(a, 'Notes')
  const second = await renewed(a, token)
  await expire(b, token)
  await open(b, 'Notes')
  await expire(b, second)
  await open(b, 'Tasks')
  await renewed(b, second)
  await expire(a, second)
  await open(a, 'Tasks')
})

test('a tab closed during its turn leaves the turn to the others', async ({ context, page: a }) => {
  const { b, token } = await twoTabs(context, a)
  // Its renewal never leaves the page. One the server had received would have
  // spent the token, and the answer would be lost with the tab: that one ends
  // the session (``currentToken`` in src/api/client.ts).
  await a.evaluate(() => {
    const send = window.fetch
    window.fetch = (input, init) =>
      String(input).endsWith('/auth/refresh') ? new Promise(() => {}) : send(input, init)
  })
  const tabsInLine = () =>
    b.evaluate(async () => {
      const { held = [], pending = [] } = await navigator.locks.query()
      return new Set([...held, ...pending].map((lock) => lock.clientId)).size
    })
  await expire(a, token)
  await a.getByRole('link', { name: 'Notes', exact: true }).click()
  await expect.poll(tabsInLine).toBe(1)
  await expire(b, token)
  await b.getByRole('link', { name: 'Notes', exact: true }).click()
  await expect.poll(tabsInLine).toBe(2)
  expect((await stored(b)).token).toBe(token)
  await a.close()
  await renewed(b, token)
  await open(b, 'Tasks')
})

test('a browser without locks between tabs signs in and renews', async ({ context, page: a }) => {
  await context.addInitScript(() => {
    Object.defineProperty(Navigator.prototype, 'locks', { value: undefined })
  })
  const { b, token } = await twoTabs(context, a)
  expect(await a.evaluate(() => navigator.locks)).toBeUndefined()
  await expire(a, token)
  await open(a, 'Notes')
  await renewed(a, token)
  await expire(b, token)
  await open(b, 'Notes')
})
