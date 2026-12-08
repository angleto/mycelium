import { generateKeyPairSync, randomBytes } from 'node:crypto'
import { test, expect, request as pwRequest, type Page } from '@playwright/test'
import { API_BASE } from './api'
import { E2E_EMAIL as EMAIL, E2E_PASSWORD as PASSWORD } from './global-setup'

// A browser whose push subscription another person registered is not handed
// over to whoever signs in next (task fcdd05c4, docs/adr/0105). The server
// answers 409, and the page drops that subscription, makes a new one and
// registers it, so the person signed in gets a device of their own.
//
// The server is the real one. The browser's push manager is replaced,
// because a headless browser has no push service to subscribe to: it hands
// out the previous person's endpoint until the page unsubscribes it, then a
// new one. The VAPID key route is answered here too, so the button shows on
// a stack that has no keys configured; registration does not need them.

const RUN = Date.now().toString(36)
const PREVIOUS = `https://fcm.googleapis.com/fcm/send/e2e-previous-${RUN}`
const FRESH = `https://fcm.googleapis.com/fcm/send/e2e-fresh-${RUN}`
// The keys of a browser push subscription (RFC 8291), made now: a fresh
// P-256 public point, uncompressed (0x04, x, y), and 16 random bytes, both
// base64url without padding. Generated rather than written down so that no
// test carries a key-shaped literal for the secret scan to report.
function webPushKeys(): { p256dh: string; auth: string } {
  const { x, y } = generateKeyPairSync('ec', { namedCurve: 'prime256v1' }).publicKey.export({
    format: 'jwk',
  })
  const point = Buffer.concat([
    Buffer.from([4]),
    Buffer.from(x as string, 'base64url'),
    Buffer.from(y as string, 'base64url'),
  ])
  return { p256dh: point.toString('base64url'), auth: randomBytes(16).toString('base64url') }
}
const KEYS = webPushKeys()

async function login(page: Page) {
  await page.goto('/login')
  await page.locator('input[type=email]').fill(EMAIL)
  await page.locator('input[type=password]').fill(PASSWORD)
  await page.locator('button[type=submit]').click()
  await page.waitForURL('**/notes', { timeout: 15_000 })
}

test('a browser holding another person’s push subscription gets a new one of its own', async ({
  page,
}) => {
  // The previous person registers this browser's endpoint.
  const ctx = await pwRequest.newContext({ baseURL: API_BASE })
  const other = await ctx.post('/auth/signup', {
    data: { email: `e2e-push-${RUN}@example.com`, password: 'pw-strong-123', workspace_name: 'P' },
  })
  expect(other.ok(), await other.text()).toBeTruthy()
  const { token, workspace_id } = (await other.json()) as { token: string; workspace_id: string }
  const taken = await ctx.post('/notifications/push/subscribe', {
    headers: { Authorization: `Bearer ${token}`, 'X-Workspace-Id': workspace_id },
    data: { endpoint: PREVIOUS, keys: KEYS },
  })
  expect(taken.status(), await taken.text()).toBe(204)
  await ctx.dispose()

  await page.addInitScript(
    ({ previous, fresh, keys }) => {
      const w = window as unknown as Record<string, unknown>
      w.__pushLog = [] as string[]
      const log = w.__pushLog as string[]
      let current: string | null = previous
      // The page's first read, on mount, finds nothing, so it offers
      // "Enable"; from the press on, the browser hands out the previous
      // person's subscription, as a browser they used would.
      let reads = 0
      const sub = (endpoint: string) => ({
        endpoint,
        toJSON: () => ({ endpoint, keys, expirationTime: null }),
        unsubscribe: async () => {
          log.push(`unsubscribe ${endpoint}`)
          current = null
          return true
        },
      })
      const pushManager = {
        getSubscription: async () => (reads++ === 0 || !current ? null : sub(current)),
        subscribe: async () => {
          log.push('subscribe')
          current = fresh
          return sub(fresh)
        },
      }
      w.PushManager = function PushManager() {}
      Object.defineProperty(navigator, 'serviceWorker', {
        configurable: true,
        value: { ready: Promise.resolve({ pushManager }), register: async () => ({}) },
      })
      Object.defineProperty(Notification, 'permission', { configurable: true, get: () => 'granted' })
    },
    { previous: PREVIOUS, fresh: FRESH, keys: KEYS },
  )
  await page.route('**/api/notifications/push/vapid-public-key', (route) =>
    route.fulfill({ json: { configured: true, public_key: 'BAAA' } }),
  )
  const answers: number[] = []
  page.on('response', (r) => {
    if (r.url().endsWith('/notifications/push/subscribe')) answers.push(r.status())
  })

  await login(page)
  await page.goto('/notifications')
  await page.getByRole('button', { name: 'Enable on this device' }).click()
  await expect(page.getByText('enabled on this device', { exact: true })).toBeVisible()
  expect(answers).toEqual([409, 204])
  const log = await page.evaluate(() => (window as unknown as { __pushLog: string[] }).__pushLog)
  expect(log).toEqual([`unsubscribe ${PREVIOUS}`, 'subscribe'])
})
