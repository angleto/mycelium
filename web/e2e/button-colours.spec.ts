import { test, expect, type Page } from '@playwright/test'
import { E2E_EMAIL as EMAIL, E2E_PASSWORD as PASSWORD } from './global-setup'
import { authedApi } from './api'

// A ghost button whose class gives it a colour is painted in that colour.
//
// Read from the browser, because the defect was in no place a class name can
// show: `button.btn--ghost` beat every one-class rule, so the breadth icon of
// the pinned lists carried `pinscope--focus` and had the text's colour (task
// c57f6ed7). Seen failing on 43441f6e, on the first colour read.

/** What a token is worth where the element is, in the form the browser
 *  gives computed colours. */
async function token(page: Page, name: string): Promise<string> {
  return page.evaluate((n) => {
    const probe = document.createElement('span')
    probe.style.color = `var(${n})`
    document.body.append(probe)
    const value = getComputedStyle(probe).color
    probe.remove()
    return value
  }, name)
}

const colour = (page: Page, selector: string) =>
  page.locator(selector).first().evaluate((el) => getComputedStyle(el).color)

for (const theme of ['light', 'dark'] as const) {
  test(`the pinned lists' icon is red, yellow or grey, and the count muted, in the ${theme} theme`, async ({
    page,
  }) => {
    const { ctx, headers, workspaceId } = await authedApi()
    const stamp = `${theme} ${Date.now()}`
    const post = async (path: string, data: object) => {
      const res = await ctx.post(path, {
        headers: { ...headers, 'X-Workspace-Role': 'owner' },
        data,
      })
      expect(res.status(), `${path}: ${await res.text()}`).toBeLessThan(300)
      return res.status() === 204 ? {} : ((await res.json()) as { id: string })
    }
    const pinned = async (client: string, project: string) => {
      const c = (await post('/clients', { name: client, legal_name: client })) as { id: string }
      const p = (await post('/projects', { name: project, client_tag_id: c.id })) as { id: string }
      const t = (await post('/tasks', { title: `pin ${project}`, project_tag_id: p.id })) as {
        id: string
      }
      await post('/tasks/pin', { task_id: t.id })
      return { client: c.id, project: p.id, task: t.id }
    }
    const here = await pinned(`Here ${stamp}`, `Focus ${stamp}`)
    const other = await pinned(`Other ${stamp}`, `Outside ${stamp}`)

    try {
      await page.emulateMedia({ colorScheme: theme })
      await page.goto('/login')
      await page.locator('input[type=email]').fill(EMAIL)
      await page.locator('input[type=password]').fill(PASSWORD)
      await page.locator('button[type=submit]').click()
      await page.waitForURL('**/today', { timeout: 15_000 })
      await page.evaluate(
        ([key, record]) => localStorage.setItem(key, record),
        [
          `mycelium-focus:${workspaceId}`,
          JSON.stringify({
            clientId: here.client,
            clientName: `Here ${stamp}`,
            projectId: here.project,
          }),
        ],
      )
      await page.goto('/tasks')

      const icon = page.getByRole('button', { name: /^Pinned: / })
      await expect(icon).toHaveAccessibleName('Pinned: only the focus')
      const text = await token(page, '--text')
      for (const [name, wanted] of [
        ['Pinned: only the focus', '--err'],
        ['Pinned: the whole client', '--pin-client'],
        ['Pinned: every client', '--muted'],
      ] as const) {
        await expect(icon).toHaveAccessibleName(name)
        const painted = await colour(page, '.pinscope')
        expect(painted, name).toBe(await token(page, wanted))
        expect(painted, `${name} is not the text's colour`).not.toBe(text)
        if (name === 'Pinned: only the focus') {
          expect(await colour(page, '.pinnedwidget__hidden')).toBe(await token(page, '--muted'))
        }
        await icon.click()
      }
    } finally {
      for (const p of [here, other]) await post('/tasks/unpin', { task_id: p.task })
    }
  })
}
