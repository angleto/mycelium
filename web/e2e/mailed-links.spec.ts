import { expect, test, type Page } from '@playwright/test'
import { execFile } from 'node:child_process'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { promisify } from 'node:util'

// The two mailed links, opened as the server composes them (task ea300343).
// Their token is in the fragment, so that no request made on the way carries it
// where an access log keeps it. Observed on the code before it: the three fail,
// both links having the token in the query.

const REPO = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..')

interface Mailed {
  email: string
  password: string
  verify: string
  reset: string
}

let mailed: Mailed

test.beforeAll(async () => {
  test.setTimeout(600_000)
  const { stdout } = await promisify(execFile)('uv', ['run', 'python', 'web/e2e/mailed_links.py'], {
    cwd: REPO,
  })
  mailed = JSON.parse(stdout.trim().split('\n').at(-1)!) as Mailed
})

/** The path and query of every request the page makes: what a log records. */
function requested(page: Page): string[] {
  const seen: string[] = []
  page.on('request', (r) => {
    const { pathname, search } = new URL(r.url())
    seen.push(pathname + search)
  })
  return seen
}

const tokenOf = (link: string) => new URL(link).hash.replace('#token=', '')

test('the verification link confirms the address and opens the session', async ({ page }) => {
  const seen = requested(page)
  const token = tokenOf(mailed.verify)
  expect(token.length).toBeGreaterThan(20)
  await page.goto(mailed.verify)
  await expect(page).toHaveURL(/\/today$/)
  expect(seen).toContain('/verify-email')
  expect(seen.filter((r) => r.includes(token))).toEqual([])
})

test('the reset link sets the new password', async ({ page }) => {
  const seen = requested(page)
  const token = tokenOf(mailed.reset)
  expect(token.length).toBeGreaterThan(20)
  await page.goto(mailed.reset)
  await page.getByLabel('New password').fill('Second-password-2')
  await page.getByRole('button', { name: 'Set password' }).click()
  await expect(page.getByText('Password updated. You can sign in now.')).toBeVisible()
  expect(seen).toContain('/reset-password')
  expect(seen.filter((r) => r.includes(token))).toEqual([])

  await page.goto('/login')
  await page.getByLabel('Email').fill(mailed.email)
  await page.getByLabel('Password').fill('Second-password-2')
  await page.getByRole('button', { name: 'Sign in', exact: true }).click()
  await expect(page).toHaveURL(/\/today$/)
})

test('a link sent before, with the token in the query, says to ask for a new one', async ({
  page,
}) => {
  await page.goto('/reset-password?token=sent-by-an-earlier-version')
  await expect(page.getByText('sent by an earlier version')).toBeVisible()
  await expect(page.getByLabel('New password')).toHaveCount(0)
  await page.getByRole('link', { name: 'Forgot password?' }).click()
  await expect(page).toHaveURL(/\/forgot-password$/)
})
