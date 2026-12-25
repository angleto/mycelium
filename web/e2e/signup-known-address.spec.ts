import { expect, test, type Page } from '@playwright/test'
import { spawn, type ChildProcess } from 'node:child_process'
import { createServer, type AddressInfo } from 'node:net'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

// A signup with an address that has an account ends on the same page as one with
// a new address (task f5a8f50a). It takes an API that asks for the address to be
// confirmed, which the one under test does not, so this starts its own on the
// same database and sends it the page's signup. The known address used to be
// answered 500 (api/tests/test_signup_known_address.py).

const REPO = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..')

let api: ChildProcess
let url: string

test.beforeAll(async () => {
  test.setTimeout(600_000)
  const port = await new Promise<number>((done) => {
    const probe = createServer().listen(0, '127.0.0.1', () => {
      const { port: free } = probe.address() as AddressInfo
      probe.close(() => done(free))
    })
  })
  url = `http://127.0.0.1:${port}`
  // A group of its own, so that stopping it stops what `uv` started too.
  api = spawn('uv', ['run', 'uvicorn', 'mycelium_api.main:app', '--port', String(port)], {
    cwd: REPO,
    env: { ...process.env, MYCELIUM_REQUIRE_EMAIL_VERIFICATION: 'true' },
    stdio: 'ignore',
    detached: true,
  })
  while (!(await fetch(`${url}/openapi.json`).then((r) => r.ok, () => false))) {
    if (api.exitCode !== null) throw new Error(`the API ended with ${api.exitCode}`)
    await new Promise((r) => setTimeout(r, 500))
  }
})

test.afterAll(() => {
  if (api.pid && api.exitCode === null) process.kill(-api.pid)
})

async function signUp(page: Page, email: string): Promise<string> {
  await page.goto('/register')
  await page.getByLabel('Email').fill(email)
  await page.getByLabel('Password').fill('First-password-1')
  const answered = page.waitForResponse('**/api/auth/signup')
  await page.getByRole('button', { name: 'Create account' }).click()
  expect((await answered).status()).toBe(200)
  await expect(
    page.getByText('Check your email to confirm your address, then sign in.'),
  ).toBeVisible()
  return page.locator('body').innerText()
}

test.beforeEach(async ({ page }) => {
  await page.route('**/api/auth/*', async (route) => {
    const path = new URL(route.request().url()).pathname.replace('/api', '')
    await route.fulfill({ response: await route.fetch({ url: `${url}${path}` }) })
  })
})

test('a known address and a new one end on the same page', async ({ page }) => {
  const email = `known-${Date.now()}@example.com`
  const first = await signUp(page, email)
  expect(await signUp(page, email)).toBe(first)
})

// The login used to answer 403 to whoever had just signed up, and the page
// offered the mail on that status alone; it now refuses them in the words it has
// for everyone (task 6cdb534f, api/tests/test_signup_known_address.py).
test('whoever has just signed up can have the confirmation mail again from the login page', async ({
  page,
}) => {
  const email = `just-signed-up-${Date.now()}@example.com`
  await signUp(page, email)
  await page.goto('/login')
  await page.getByLabel('Email').fill(email)
  await page.getByLabel('Password').fill('First-password-1')
  await page.getByRole('button', { name: 'Sign in' }).click()
  await expect(page.getByText('confirm your address first')).toBeVisible()
  const asked = page.waitForResponse('**/api/auth/resend-verification')
  await page.getByRole('button', { name: 'Resend verification email' }).click()
  expect((await asked).status()).toBe(202)
  await expect(page.getByText('Verification email sent if the address exists.')).toBeVisible()
})
