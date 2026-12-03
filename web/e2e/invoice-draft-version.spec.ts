import { test, expect, type Page } from '@playwright/test'
import { E2E_EMAIL as EMAIL, E2E_PASSWORD as PASSWORD } from './global-setup'
import { authedApi } from './api'

// A draft invoice is versioned as a whole (task 9ccc15e8): every write from
// the editor presents the version the editor was loaded from, and a write
// composed against a version somebody else has since moved is refused.
//
// Two things are checked in the browser because nothing else checks them:
// the editor's ordinary writes still succeed (it sends the right version, and
// picks up the new one after each write), and a refused write is SHOWN to the
// person while the invoice dialog is open, with the line still there.

async function login(page: Page) {
  await page.goto('/login')
  await page.locator('input[type=email]').fill(EMAIL)
  await page.locator('input[type=password]').fill(PASSWORD)
  await page.locator('button[type=submit]').click()
  await page.waitForURL('**/notes', { timeout: 15_000 })
}

interface Seeded {
  id: string
  description: string
}

async function seedDraft(): Promise<Seeded> {
  const { ctx, headers } = await authedApi({ 'X-Workspace-Role': 'owner' })
  const tag = Math.random().toString(36).slice(2, 8)
  await ctx.post('/issuer-profiles', {
    headers,
    data: {
      label: 'E2E',
      legal_name: 'E2E Srl',
      vat_number: '01234567890',
      address: 'Via Roma 1',
      postal_code: '00100',
      city: 'Roma',
      is_default: true,
    },
  })
  const client = await (
    await ctx.post('/clients', {
      headers,
      data: {
        name: `Versione ${tag}`,
        legal_name: `Versione ${tag} Srl`,
        country_code: 'IT',
        vat_number: '02223334448',
        address: 'Via Esempio 1',
        postal_code: '00142',
        city: 'Roma',
        province: 'RM',
        sdi_code: 'WXYZ123',
      },
    })
  ).json()
  const inv = await (
    await ctx.post('/invoices', {
      headers,
      data: { client_tag_id: client.id, year: 2026, series: 'V' },
    })
  ).json()
  const description = `Riga ${tag}`
  const line = await ctx.post(`/invoices/${inv.id}/lines`, {
    headers,
    data: {
      expected_version: inv.version,
      description,
      unit_price: '1000.00',
      quantity: '1',
    },
  })
  expect(line.ok(), await line.text()).toBe(true)
  await ctx.dispose()
  return { id: inv.id, description }
}

/** Another writer moves the invoice on, the way a second tab or an agent would. */
async function writeElsewhere(id: string): Promise<void> {
  const { ctx, headers } = await authedApi({ 'X-Workspace-Role': 'owner' })
  const current = await (await ctx.get(`/invoices/${id}`, { headers })).json()
  const r = await ctx.patch(`/invoices/${id}`, {
    headers,
    data: { expected_version: current.version, notes: 'edited elsewhere' },
  })
  expect(r.ok(), await r.text()).toBe(true)
  await ctx.dispose()
}

test('the invoice editor writes at the version it shows, and a stale write is refused visibly', async ({
  page,
}) => {
  const seeded = await seedDraft()
  await login(page)
  await page.goto(`/invoices?id=${seeded.id}`)

  const modal = page.locator('.modal__backdrop[role="dialog"]')
  await expect(modal).toBeVisible({ timeout: 15_000 })
  const row = modal.getByRole('row').filter({ hasText: seeded.description })
  await expect(row).toBeVisible()

  // An ordinary edit succeeds: quantity 1 -> 3.
  await row.getByRole('button', { name: /^(Edit|Modifica)$/ }).click()
  const editing = modal.getByRole('row').filter({
    has: page.locator(`input[value="${seeded.description}"]`),
  })
  await editing.locator('input[inputmode=decimal]').first().fill('3')
  await editing.getByRole('button', { name: /^(Save|Salva)$/ }).click()
  const edited = modal.getByRole('row').filter({ hasText: seeded.description })
  await expect(edited).toContainText('3000.00')

  // A second edit right after the first: the editor must have picked up the
  // version its own write produced, or this one would be refused.
  await edited.getByRole('button', { name: /^(Edit|Modifica)$/ }).click()
  const again = modal.getByRole('row').filter({
    has: page.locator(`input[value="${seeded.description}"]`),
  })
  await again.locator('input[inputmode=decimal]').first().fill('2')
  await again.getByRole('button', { name: /^(Save|Salva)$/ }).click()
  await expect(modal.getByRole('row').filter({ hasText: seeded.description })).toContainText(
    '2000.00',
  )

  // Somebody else writes; this editor still shows the version before it.
  await writeElsewhere(seeded.id)

  // Deleting the line from the stale view is refused, the refusal is visible
  // while the dialog is open, and the line is still there.
  await modal
    .getByRole('row')
    .filter({ hasText: seeded.description })
    .getByRole('button', { name: /^(Delete|Elimina)$/ })
    .click()
  // First run of this spec: the server answered 409 and the dialog showed
  // nothing, because the page's error line sat under the dialog.
  await expect(modal.getByRole('alert')).toContainText(/changed elsewhere|modificata altrove/)
  await expect(modal.getByRole('row').filter({ hasText: seeded.description })).toBeVisible()
  // The dialog now shows the current invoice, the other writer's notes included.
  await expect(modal.getByLabel(/^(Notes|Note)/)).toHaveValue('edited elsewhere')

  // Nothing was lost server-side either.
  const { ctx, headers } = await authedApi({ 'X-Workspace-Role': 'owner' })
  const lines = await (await ctx.get(`/invoices/${seeded.id}/lines`, { headers })).json()
  expect(lines.map((l: { description: string }) => l.description)).toEqual([seeded.description])
  await ctx.dispose()
})
