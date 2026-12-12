import { test, expect, type Page } from '@playwright/test'
import { readFile } from 'node:fs/promises'
import { E2E_EMAIL as EMAIL, E2E_PASSWORD as PASSWORD } from './global-setup'
import { authedApi } from './api'
import { setEditorMode, sourceContent } from './source-editor'

// The image viewer, in a real browser: what the unit suite cannot see
// because jsdom has no layout and no canvas. A diagram's standalone SVG
// gets a natural size the viewer can fit, the wheel and a drag change the
// view, and both downloads produce real files. The PNG one is the
// assertion that matters most here: a canvas that the SVG's HTML labels
// tainted would make it throw, and only a browser can say whether it does.
//
// It runs in the note editor because that is where a text note's body is
// read: there a click on a diagram reveals its markdown, so the viewer is
// opened from the corner button, and the spec also asserts that opening it
// left the source hidden.

// A diagram large enough that the fit view is below 100%, so a zoom in is
// visible as a number.
const DIAGRAM = [
  '```mermaid',
  'flowchart LR',
  ...Array.from({ length: 14 }, (_, i) => `  N${i}[Step number ${i}] --> N${i + 1}[Step number ${i + 1}]`),
  '```',
].join('\n')

// 40x20 solid PNG, so the image case needs no upload.
const PNG_40x20 =
  'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAACgAAAAUCAIAAABwJOjsAAAAJElEQVR4nGM4YWMzIIhh1OJRi0ctHrV41OJRi0ctHrV45FgMAGQL6C7l1KfNAAAAAElFTkSuQmCC'

async function login(page: Page) {
  await page.goto('/login')
  await page.locator('input[type=email]').fill(EMAIL)
  await page.locator('input[type=password]').fill(PASSWORD)
  await page.locator('button[type=submit]').click()
  await page.waitForURL('**/notes', { timeout: 15_000 })
}

async function noteWithBody(body: string): Promise<string> {
  const { ctx, headers } = await authedApi()
  const note = await (
    await ctx.post('/notes', { headers, data: { kind: 'text', title: `e2e viewer ${Date.now()}` } })
  ).json()
  await ctx.post(`/notes/${note.id}/parts`, { headers, data: { body } })
  await ctx.dispose()
  return note.id as string
}

function percent(text: string | null): number {
  return Number((text ?? '').replace('%', ''))
}

test('a diagram opens in the viewer, zooms, pans and downloads as SVG and PNG', async ({ page }) => {
  const id = await noteWithBody(`prima\n\n${DIAGRAM}\n\ndopo\n`)
  await login(page)
  await page.goto(`/notes/${id}`)
  await expect(sourceContent(page)).toBeVisible({ timeout: 15_000 })
  await setEditorMode(page, 'visual')

  const diagram = page.locator('.cm-md-mermaid')
  await expect(diagram.locator('svg')).toBeVisible({ timeout: 15_000 })
  await diagram.hover()
  await diagram.getByRole('button', { name: /open in viewer/i }).click()

  const dialog = page.getByRole('dialog').filter({ has: page.locator('.viewer__scale') })
  await expect(dialog).toBeVisible()
  // The source stays hidden: the press on the button was not a press on
  // the widget.
  await expect(page.locator('.cm-line', { hasText: '```mermaid' })).toHaveCount(0)

  // The standalone SVG has the viewBox as its natural size, not the 300x150
  // a sizeless SVG <img> falls back to.
  const img = dialog.locator('img.viewer__img')
  await expect(img).toBeVisible()
  const natural = await img.evaluate((el: HTMLImageElement) => [el.naturalWidth, el.naturalHeight])
  expect(natural[0]).toBeGreaterThan(1000)
  expect(natural).not.toEqual([300, 150])

  const scale = dialog.locator('.viewer__scale')
  const fitted = percent(await scale.textContent())
  expect(fitted).toBeLessThan(100)

  // Wheel up over the stage zooms in.
  const stage = dialog.locator('.viewer__stage')
  const box = (await stage.boundingBox())!
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2)
  await page.mouse.wheel(0, -300)
  await expect.poll(async () => percent(await scale.textContent())).toBeGreaterThan(fitted)

  // A drag moves the image by the distance dragged.
  const before = await img.evaluate((el) => el.getBoundingClientRect().left)
  await page.mouse.down()
  await page.mouse.move(box.x + box.width / 2 + 120, box.y + box.height / 2, { steps: 6 })
  await page.mouse.up()
  const after = await img.evaluate((el) => el.getBoundingClientRect().left)
  expect(after - before).toBeCloseTo(120, 0)

  // SVG: a well-formed standalone file.
  const [svgDl] = await Promise.all([
    page.waitForEvent('download'),
    dialog.getByRole('button', { name: /SVG/ }).click(),
  ])
  expect(svgDl.suggestedFilename()).toBe('diagram.svg')
  const svgText = await readFile((await svgDl.path())!, 'utf8')
  const wellFormed = await page.evaluate((s) => {
    const doc = new DOMParser().parseFromString(s, 'image/svg+xml')
    return doc.getElementsByTagName('parsererror').length === 0
  }, svgText)
  expect(wellFormed).toBe(true)

  // PNG: a real PNG, drawn at 2x.
  const [pngDl] = await Promise.all([
    page.waitForEvent('download'),
    dialog.getByRole('button', { name: /PNG/ }).click(),
  ])
  expect(pngDl.suggestedFilename()).toBe('diagram.png')
  const png = await readFile((await pngDl.path())!)
  expect([...png.subarray(0, 8)]).toEqual([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a])
  const pngWidth = png.readUInt32BE(16)
  expect(pngWidth).toBe(natural[0] * 2)
  await expect(dialog.getByRole('alert')).toHaveCount(0)

  await page.keyboard.press('Escape')
  await expect(dialog).toHaveCount(0)
  await expect(page.locator('.cm-line', { hasText: '```mermaid' })).toHaveCount(0)
})

test('an image in the body opens in the viewer and downloads', async ({ page }) => {
  const id = await noteWithBody(`prima\n\n![tiny.png](${PNG_40x20})\n\ndopo\n`)
  await login(page)
  await page.goto(`/notes/${id}`)
  await expect(sourceContent(page)).toBeVisible({ timeout: 15_000 })
  await setEditorMode(page, 'visual')

  const widget = page.locator('.cm-md-widget-inline').filter({ has: page.locator('img.md-img') })
  await expect(widget).toBeVisible({ timeout: 15_000 })
  await widget.hover()
  await widget.getByRole('button', { name: /open in viewer/i }).click()

  const dialog = page.getByRole('dialog').filter({ has: page.locator('.viewer__scale') })
  await expect(dialog).toBeVisible()
  // Small images are not blown up: fit stops at natural size.
  await expect(dialog.locator('.viewer__scale')).toHaveText('100%')
  await page.keyboard.press('+')
  await expect(dialog.locator('.viewer__scale')).toHaveText('125%')

  const [dl] = await Promise.all([
    page.waitForEvent('download'),
    dialog.getByRole('button', { name: /download/i }).click(),
  ])
  expect(dl.suggestedFilename()).toBe('tiny.png')
})

test('an image in the Attachments panel opens in the same viewer', async ({ page }) => {
  // The panel had its own lightbox (full size, no zoom, no pan). It now
  // opens the shared viewer, so one set of gestures works everywhere.
  const id = await noteWithBody('prima\n')
  await login(page)
  await page.goto(`/notes/${id}`)
  await expect(sourceContent(page)).toBeVisible({ timeout: 15_000 })

  const panel = page.locator('.atts').first()
  await panel.locator('input[type=file]').setInputFiles({
    name: 'panel.png',
    mimeType: 'image/png',
    buffer: Buffer.from(PNG_40x20.slice(PNG_40x20.indexOf(',') + 1), 'base64'),
  })
  const thumb = panel.locator('.att__thumb img')
  await expect(thumb).toBeVisible({ timeout: 15_000 })
  await panel.locator('.att__thumb').click()

  const dialog = page.getByRole('dialog').filter({ has: page.locator('.viewer__scale') })
  await expect(dialog).toBeVisible()
  await expect(dialog.locator('.viewer__scale')).toHaveText('100%')
  await page.keyboard.press('+')
  await expect(dialog.locator('.viewer__scale')).toHaveText('125%')
  const [dl] = await Promise.all([
    page.waitForEvent('download'),
    dialog.getByRole('button', { name: /download/i }).click(),
  ])
  expect(dl.suggestedFilename()).toBe('panel.png')
  await page.keyboard.press('Escape')
  await expect(dialog).toHaveCount(0)
})
