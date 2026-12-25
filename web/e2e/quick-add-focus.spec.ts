import { test, expect, type Page } from '@playwright/test'
import { E2E_EMAIL as EMAIL, E2E_PASSWORD as PASSWORD } from './global-setup'
import { authedApi } from './api'

// Task 730f5d56: with the focus on a client other than the default one and no
// project, the quick add sent the client alone, which the server refuses
// (`tag.client_project_mismatch`): the task was not created, and the person
// learnt it only after sending. The project decides the client, so the form
// asks for it first, and takes it by itself when the client has only one.
//
// Seen failing on 983e654b, all three: the only project was not proposed, and
// nothing said that a project was needed, or that the client had none.

async function login(page: Page) {
  await page.goto('/login')
  await page.locator('input[type=email]').fill(EMAIL)
  await page.locator('input[type=password]').fill(PASSWORD)
  await page.locator('button[type=submit]').click()
  await page.waitForURL('**/today', { timeout: 15_000 })
}

/** A client with as many projects as asked, and the focus on the client. */
async function focusOnNewClient(page: Page, projects: number) {
  const { ctx, headers, workspaceId } = await authedApi({ 'X-Workspace-Role': 'owner' })
  const name = `E2E QA ${projects} ${Date.now()}`
  const made = await ctx.post('/clients', { headers, data: { name, legal_name: name } })
  expect(made.ok(), await made.text()).toBe(true)
  const clientId = (await made.json()).id as string
  const names = Array.from({ length: projects }, (_, i) => `${name} p${i + 1}`)
  for (const p of names) {
    const res = await ctx.post('/projects', { headers, data: { name: p, client_tag_id: clientId } })
    expect(res.ok(), await res.text()).toBe(true)
  }
  await ctx.dispose()
  await page.evaluate(
    ([ws, id, clientName]) => {
      localStorage.setItem(
        `mycelium-focus:${ws}`,
        JSON.stringify({ clientId: id, projectId: '', clientName }),
      )
    },
    [workspaceId, clientId, name],
  )
  return { name, names }
}

// The form with a title typed in it, once the clients it chooses from are there.
// On a phone it is only the title until something is typed.
const typeInForm = async (page: Page, text: string) => {
  const quick = page.locator('form.quickadd')
  const title = page.getByPlaceholder(/quick add a task|aggiungi task al volo/i)
  await title.fill(text)
  await expect(quick.getByRole('combobox', { name: /^client/i })).toHaveValue(/.+/, { timeout: 15_000 })
  return { title, project: quick.getByRole('combobox', { name: /project|progetto/i }) }
}

test('one project: the quick add creates the task in it, from the keyboard', async ({ page }) => {
  await login(page)
  const { names } = await focusOnNewClient(page, 1)
  await page.goto('/tasks')
  const { title, project } = await typeInForm(page, 'una sola via')
  await expect(project).toHaveValue(/.+/)
  await expect(project.locator('option:checked')).toHaveText(names[0])
  const sent = page.waitForResponse((r) => r.url().endsWith('/tasks') && r.request().method() === 'POST')
  await title.press('Enter')
  expect((await sent).status()).toBe(200)
  await expect(title).toHaveValue('')
})

test('several projects: the form asks for one before sending, then creates the task', async ({ page }) => {
  await login(page)
  const { name, names } = await focusOnNewClient(page, 2)
  await page.goto('/tasks')
  const posts: number[] = []
  page.on('response', (r) => {
    if (r.url().endsWith('/tasks') && r.request().method() === 'POST') posts.push(r.status())
  })
  const { title, project } = await typeInForm(page, 'quale progetto')
  await expect(page.getByText(new RegExp(`${name}.*(needs one of its projects|bisogno di uno dei suoi progetti)`))).toBeVisible()
  await title.press('Enter')
  // The browser holds the form and puts the caret where the answer goes.
  await expect(project).toBeFocused()
  expect(posts).toEqual([])
  await project.selectOption({ label: names[1] })
  await title.press('Enter')
  await expect(title).toHaveValue('')
  expect(posts).toEqual([200])
})

test('no project, on a phone: the form says the client has none and sends nothing', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 780 })
  await login(page)
  const { name } = await focusOnNewClient(page, 0)
  await page.goto('/tasks')
  const posts: number[] = []
  page.on('response', (r) => {
    if (r.url().endsWith('/tasks') && r.request().method() === 'POST') posts.push(r.status())
  })
  const { project } = await typeInForm(page, 'senza progetto')
  await expect(page.getByText(new RegExp(`${name} (has no project yet|non ha ancora un progetto)`))).toBeVisible()
  await page.getByRole('button', { name: /add & open|aggiungi e apri/i }).click()
  await expect(project).toBeFocused()
  expect(posts).toEqual([])
})
