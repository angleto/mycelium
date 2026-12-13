import { test, expect, type Page } from '@playwright/test'
import { E2E_EMAIL as EMAIL, E2E_PASSWORD as PASSWORD } from './global-setup'
import { readSource, setEditorMode, setSource, sourceContent } from './source-editor'

// A table with long cells, in the rendered view, wherever a note opens
// (ADR-0098, ADR-0099). The defect this pins reached production: each row was
// a line of inline blocks, one per cell, as wide as its column; a row whose
// columns summed past the editor's width wrapped between cells, so in a
// four-column table every cell sat on a line of its own and no column existed.
// The rows are now one CSS grid template per table, and these tests measure
// the geometry the browser actually laid out, not the classes on the DOM.
//
// Observed failing against the layout it replaces (2.6 at 00fe7823): the
// alignment check found the cells of a row 24px apart vertically, stacked one
// per line. The Down-in-a-wrapped-cell check was observed failing with the
// first-or-last-line test removed from `verticalMove` (tableGrid.ts): the
// caret left the cell for the row below.

const LONG =
  'circa 120 policy da riscrivere da uguaglianza su `org_id` a EXISTS su giunzione, ' +
  'tag e grant; le tabelle figlie con un salto in più. **Le 29 funzioni SECURITY ' +
  'DEFINER** del baseline da rivedere, e la GUC `app.current_project` porta un solo ' +
  'UUID, mentre la tabella delle concessioni è letta da due organizzazioni: la sua ' +
  'policy è multi-org, come `p_memberships_self_read`, e va riscritta di conseguenza ' +
  'prima di qualunque migrazione che tocchi le righe condivise tra i workspace.'

const TABLE = [
  '| Area | A. Righe condivise | B. Vista federata | E. Concessione |',
  '|---|---|---|---|',
  `| RLS | ${LONG} | nessuna policy cambia | il termine di progetto richiede \`project_id\` denormalizzato su ogni tabella di contenuto |`,
  '| Scrittura | in quale org si scrive una riga di un progetto condiviso? Il WITH CHECK va ridisegnato | ogni scrittura va all\'org proprietaria | in W, nella sessione dell\'accesso derivato |',
  '| MCP | invariato | il token `account` deve scegliere il workspace per richiesta | come B, più l\'accesso derivato |',
  '',
  'fine',
].join('\n')

async function login(page: Page) {
  await page.goto('/login')
  await page.locator('input[type=email]').fill(EMAIL)
  await page.locator('input[type=password]').fill(PASSWORD)
  await page.locator('button[type=submit]').click()
  await page.waitForURL('**/today', { timeout: 15_000 })
  // The home is Oggi; these specs work on the notes page.
  await page.goto('/notes')
}

/** A new note holding `source` (TABLE by default), saved; returns its id. It opens as a dialog
 *  over the notes list, which is where a note opens from a click. */
async function noteWithTable(page: Page, source = TABLE): Promise<string> {
  await page.getByRole('button', { name: 'New note' }).click()
  await page.locator('.modal__panel input').first().fill(`e2e table grid ${Date.now()}`)
  await page.locator('.modal__foot button:not(.btn--ghost)').first().click()
  await expect(page.locator('.parts-editor')).toBeVisible({ timeout: 10_000 })
  await page.getByRole('button', { name: 'Add part' }).click()
  await expect(sourceContent(page)).toBeVisible({ timeout: 10_000 })
  await page.waitForTimeout(1000)
  await setEditorMode(page, 'visual')
  // The save that carries the whole table, not any earlier save of the
  // part: the address test reloads the page right after, and a reload that
  // overtakes the table's autosave opens a part without it.
  const saved = page.waitForResponse(
    (r) =>
      /\/notes\/[^/]+\/parts\/[^/]+$/.test(r.url()) &&
      r.request().method() === 'PATCH' &&
      (r.request().postData() ?? '').includes('\\nfine') &&
      r.ok(),
    { timeout: 15_000 },
  )
  await setSource(page, source)
  await saved
  const m = /open=note(?::|%3A)([0-9a-f-]{36})/.exec(page.url())
  expect(m, `no open=note in ${page.url()}`).not.toBeNull()
  return m![1]
}

/** Put the caret after the table, so it is drawn as a grid.
 *
 *  By the keyboard, not by clicking the line after the table: CodeMirror
 *  draws only the lines near the visible area, and when the table fills the
 *  dialog that line is not in the DOM at all (CI run 47696000849, where the
 *  part loaded whole from the server and the click waited 45s on nothing). */
async function caretAfterTable(page: Page, rows = 4) {
  await page.getByRole('dialog').locator('.cm-content').focus()
  await page.keyboard.press('ControlOrMeta+End')
  await expect(page.getByRole('dialog').locator('.cm-line', { hasText: /^fine$/ })).toBeVisible()
  await expect(page.locator('.cm-md-trow')).toHaveCount(rows)
}

type Box = { x: number; y: number; width: number; height: number }

async function cellBoxes(page: Page): Promise<Box[][]> {
  const rows = page.locator('.cm-md-trow')
  const out: Box[][] = []
  for (let r = 0; r < (await rows.count()); r += 1) {
    const cells = rows.nth(r).locator('.cm-md-tcell')
    const boxes: Box[] = []
    for (let c = 0; c < (await cells.count()); c += 1) {
      const b = await cells.nth(c).boundingBox()
      if (!b) throw new Error(`cell ${r}:${c} has no box`)
      boxes.push(b)
    }
    out.push(boxes)
  }
  return out
}

async function assertAligned(page: Page) {
  const rows = await cellBoxes(page)
  expect(rows.map((r) => r.length)).toEqual([4, 4, 4, 4])
  for (const row of rows) {
    // One line of cells: every cell of a row starts at the row's top, and
    // each starts where the previous one ends (a rule apart).
    for (const cell of row) expect(Math.abs(cell.y - row[0].y)).toBeLessThanOrEqual(1)
    for (let c = 1; c < row.length; c += 1) {
      expect(row[c].x).toBeGreaterThanOrEqual(row[c - 1].x + row[c - 1].width - 1)
    }
  }
  // A column is one column: the same left edge and width in every row.
  for (let c = 0; c < 4; c += 1) {
    for (const row of rows) {
      expect(Math.abs(row[c].x - rows[0][c].x)).toBeLessThanOrEqual(1)
      expect(Math.abs(row[c].width - rows[0][c].width)).toBeLessThanOrEqual(1)
    }
  }
  // The long cell wraps inside its column rather than widening it.
  const long = rows[1][1]
  expect(long.height).toBeGreaterThan(3 * rows[0][1].height)
  const editor = await page.locator('.rte__src .cm-content').boundingBox()
  const right = rows[1][3].x + rows[1][3].width
  expect(right).toBeLessThanOrEqual(editor!.x + editor!.width + 1)
  // ...and reaches the editor's right edge, less the content padding: the
  // reading measure caps flow text, never a table (in a note's part every
  // table row is a line of the editor, and the cap once narrowed them all).
  expect(right).toBeGreaterThanOrEqual(editor!.x + editor!.width - 14)
}

/** Click a cell (its middle, or its first line), press `keys`, type, and
 *  check that the text landed in that cell's source and nowhere else: the
 *  cell is the stretch of the source from `first` to `last`, both included.
 *  Returns where it landed, counted from the cell's start. */
async function clickAndType(
  page: Page,
  row: number,
  col: number,
  first: string,
  last: string,
  { keys = [] as string[], firstLine = false } = {},
): Promise<number> {
  const before = await readSource(page)
  await caretAfterTable(page)
  const cell = page.locator('.cm-md-trow').nth(row).locator('.cm-md-tcell').nth(col)
  const b = (await cell.boundingBox())!
  await page.mouse.click(b.x + b.width / 2, firstLine ? b.y + 8 : b.y + Math.min(b.height / 2, 40))
  // A click in a cell keeps the grid: the caret is in the cell, the source
  // does not come back.
  await expect(page.locator('.cm-md-trow')).toHaveCount(4)
  for (const k of keys) await page.keyboard.press(k)
  await page.keyboard.type('QQ')
  await expect.poll(() => readSource(page)).not.toBe(before)
  const after = await readSource(page)
  let i = 0
  while (i < before.length && before[i] === after[i]) i += 1
  expect(after).toBe(before.slice(0, i) + 'QQ' + before.slice(i))
  const start = before.indexOf(first)
  const end = before.indexOf(last, start) + last.length
  expect(start).toBeGreaterThanOrEqual(0)
  expect(end).toBeGreaterThan(start)
  expect(i).toBeGreaterThanOrEqual(start)
  expect(i).toBeLessThanOrEqual(end)
  return i - start
}

test.beforeEach(async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
})

test('a long-cell table is a grid of aligned columns, edited by a click, in the dialog', async ({
  page,
}) => {
  await login(page)
  await noteWithTable(page)
  await caretAfterTable(page)
  await assertAligned(page)
  await clickAndType(page, 2, 2, 'ogni scrittura', 'proprietaria')
  await clickAndType(page, 1, 1, 'circa 120', 'tra i workspace.')
  // A cell that wraps is several lines: Down from its first line goes to its
  // second line, further into the same cell, not to the row below.
  const onFirst = await clickAndType(page, 1, 1, 'circa 120', 'tra i workspace.', {
    firstLine: true,
  })
  const below = await clickAndType(page, 1, 1, 'circa 120', 'tra i workspace.', {
    firstLine: true,
    keys: ['ArrowDown'],
  })
  expect(below).toBeGreaterThan(onFirst + 10)
})

test('the same table opened from its address is the same grid, edited the same way', async ({
  page,
}) => {
  await login(page)
  const id = await noteWithTable(page)
  // The old page address (ADR-0099 rule 4) lands on the same dialog.
  await page.goto(`/notes/${id}`)
  await expect(page.getByRole('dialog').locator('.cm-content')).toBeVisible({ timeout: 10_000 })
  await setEditorMode(page, 'visual')
  await caretAfterTable(page)
  await assertAligned(page)
  await clickAndType(page, 3, 3, 'come B', "l'accesso derivato")
})

// A table narrower than the editor, the shape of the one in task 399579f6:
// its rows are not clamped to the editor's width, so each is as wide as its
// own `max-width` in `ch`. The header once carried its bold on the row, where
// `ch` measured wider than on the body rows, and its columns no longer met
// the body's. Observed failing with the weight back on `.cm-md-trow--head`
// (theme.ts, branch table-head-width off 2.6 at 23e5c9a2): the header row
// came out 70.3px wider than the body rows.
const NARROW = [
  '| Stage | 6/12 items | 13/12 items | 6/12 decisions | 13/12 decisions |',
  '|---|---|---|---|---|',
  '| S1 first import on a test server | 36/38 | 36/38 | 1/1 | 1/1 |',
  '| S2 real traffic beside the old system for a while | 8/49 | 8/52 | 16/118 | 16/118 |',
  '| S3 new view behind a switch, run twice | 7/11 | 7/11 | 5/12 | 5/12 |',
  '| S4 first customers | 3/44 | 3/46 | 29/58 | 29/59 |',
  '',
  'fine',
].join('\n')

test('a table narrower than the editor keeps its header on the columns of its body', async ({
  page,
}) => {
  await login(page)
  await noteWithTable(page, NARROW)
  // The defect shows only in a face whose bold digits are wider than its
  // regular ones; Liberation Sans and Noto Sans have equal ones and would let
  // it pass. Pin such a face, and check that it is the one in use: a probe
  // that finds bold and regular equally wide means this test can no longer
  // see the defect, which is a failure, not a pass.
  await page.addStyleTag({
    content: ".cm-scroller { font-family: 'DejaVu Sans', 'Bitstream Vera Sans', Verdana !important; }",
  })
  const [regular, bold] = await page.locator('.cm-scroller').evaluate((el) => {
    const probe = (weight: string) => {
      const s = document.createElement('span')
      s.style.fontWeight = weight
      s.style.position = 'absolute'
      s.textContent = '0'.repeat(50)
      el.appendChild(s)
      const w = s.getBoundingClientRect().width
      s.remove()
      return w
    }
    return [probe('400'), probe('700')]
  })
  expect(bold, 'no face with wider bold digits is installed').toBeGreaterThan(regular + 10)
  await caretAfterTable(page, 5)
  const rows = page.locator('.cm-md-trow')
  const widths: number[] = []
  for (let r = 0; r < 5; r += 1) widths.push((await rows.nth(r).boundingBox())!.width)
  const editor = (await page.locator('.rte__src .cm-content').boundingBox())!
  // The case under test: rows narrower than the editor, not clamped to it.
  expect(widths[1]).toBeLessThan(editor.width - 50)
  for (const w of widths) expect(Math.abs(w - widths[0])).toBeLessThanOrEqual(1)
  const boxes = await cellBoxes(page)
  expect(boxes.map((r) => r.length)).toEqual([5, 5, 5, 5, 5])
  for (let c = 0; c < 5; c += 1) {
    for (const row of boxes) {
      expect(Math.abs(row[c].x - boxes[0][c].x)).toBeLessThanOrEqual(1)
      expect(Math.abs(row[c].width - boxes[0][c].width)).toBeLessThanOrEqual(1)
    }
  }
})
