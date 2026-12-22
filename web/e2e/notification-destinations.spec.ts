import { test, expect, request as pwRequest } from '@playwright/test'
import { API_BASE } from './api'

// The notifications page of a member, in both languages, on the real server
// (task fcdd05c4, docs/adr/0105): a channel shows where it delivers and
// offers no field to change it, Telegram without a linked chat is refused
// with a sentence in the person's language, and a browser subscription the
// server does not deliver to leaves the device off with an error shown.

const RUN = Date.now().toString(36)

const TEXT = {
  en: {
    enable: 'Enable on this device',
    off: 'not enabled on this device',
    needLink: 'Link Telegram in Settings, Account first',
    refused: 'The telegram channel cannot be enabled before it is linked',
  },
  it: {
    enable: 'Abilita su questo dispositivo',
    off: 'non abilitate su questo dispositivo',
    needLink: 'Collega prima Telegram in Impostazioni, Account',
    refused: /telegram/i,
  },
} as const

for (const lang of ['en', 'it'] as const) {
  test(`the notifications page names each destination and refuses the rest (${lang})`, async ({
    page,
  }) => {
    const email = `e2e-dest-${lang}-${RUN}@example.com`
    const ctx = await pwRequest.newContext({ baseURL: API_BASE })
    const up = await ctx.post('/auth/signup', {
      data: { email, password: 'pw-strong-123', workspace_name: 'D' },
    })
    expect(up.ok(), await up.text()).toBeTruthy()
    const { token, workspace_id } = (await up.json()) as { token: string; workspace_id: string }
    const me = await ctx.patch('/auth/me', {
      headers: { Authorization: `Bearer ${token}`, 'X-Workspace-Id': workspace_id },
      data: { language: lang },
    })
    expect(me.ok(), await me.text()).toBeTruthy()

    await page.addInitScript(() => {
      const w = window as unknown as Record<string, unknown>
      const endpoint = 'http://169.254.169.254/latest/x'
      const sub = {
        endpoint,
        toJSON: () => ({ endpoint, keys: { p256dh: 'BAAA', auth: 'AAAA' }, expirationTime: null }),
        unsubscribe: async () => true,
      }
      w.PushManager = function PushManager() {}
      const pushManager = { getSubscription: async () => null, subscribe: async () => sub }
      Object.defineProperty(navigator, 'serviceWorker', {
        configurable: true,
        value: { ready: Promise.resolve({ pushManager }), register: async () => ({}) },
      })
      Object.defineProperty(Notification, 'permission', { configurable: true, get: () => 'granted' })
    })
    await page.route('**/api/notifications/push/vapid-public-key', (route) =>
      route.fulfill({ json: { configured: true, public_key: 'BAAA' } }),
    )

    await page.goto('/login')
    await page.locator('input[type=email]').fill(email)
    await page.locator('input[type=password]').fill('pw-strong-123')
    await page.locator('button[type=submit]').click()
    await page.waitForURL('**/today', { timeout: 30_000 })
    await page.goto('/notifications')

    const mail = page.getByRole('checkbox', { name: 'email' })
    const telegram = page.getByRole('checkbox', { name: 'telegram' })
    await expect(mail).toBeChecked()
    await expect(page.getByRole('listitem').filter({ has: mail })).toContainText(email)
    await expect(page.getByText(TEXT[lang].needLink)).toBeVisible()

    await mail.click()
    await expect(mail).not.toBeChecked()
    await page.reload()
    await expect(mail).not.toBeChecked()

    await telegram.click()
    await expect(page.locator('p.err')).toContainText(TEXT[lang].refused)
    await expect(telegram).not.toBeChecked()

    await page.getByRole('button', { name: TEXT[lang].enable }).click()
    await expect(page.locator('p.err')).toBeVisible()
    await expect(page.getByText(TEXT[lang].off, { exact: true })).toBeVisible()
    const shot = process.env.MYCELIUM_E2E_SHOTS
    if (shot) await page.screenshot({ path: `${shot}/notifications-${lang}.png`, fullPage: true })
    await ctx.dispose()
  })
}
