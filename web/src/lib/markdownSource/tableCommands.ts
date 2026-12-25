import type { ChangeSpec, EditorState, Extension } from '@codemirror/state'
import { Annotation, EditorSelection } from '@codemirror/state'
import { EditorView, keymap } from '@codemirror/view'
import { Prec } from '@codemirror/state'
import { cellsOf, contentOf, tableAt, type Row, type Table } from './tables'

// Editing a GFM table as source.
//
// The tiptap surface gave a grid: Tab between cells, buttons for rows and
// columns. It also, measurably, destroyed tables -- editing one cell of an
// aligned table dropped the alignment row, a cell holding only an image was
// deleted, an escaped `\|` truncated the row, and pressing Enter in a cell
// replaced the whole table with the literal string `[table]`. So the trade
// here is a real one in both directions, and it is worth stating plainly:
// grid navigation for correctness.
//
// What is kept is Tab/Shift-Tab across cells, add row, add column, delete
// table, and an explicit re-align. What is deliberately NOT kept is
// automatic reformatting: `formatTable` is a button the author presses, never
// something that fires on Tab. Rewriting bytes nobody typed is the category
// of behaviour this whole substrate exists to remove, and a table is not an
// exception to it.

/** A structural edit of a table: a row, a column, the whole table, an
 *  explicit re-align. The visual view's grid (tableGrid.ts) lets a
 *  keystroke change one cell and nothing else; a change carrying this
 *  annotation is one of these commands, and is let through whole. */
export const tableEdit = Annotation.define<boolean>()

function moveCell(dir: 1 | -1) {
  return (view: EditorView): boolean => {
    const { state } = view
    const pos = state.selection.main.head
    const t = tableAt(state, pos)
    if (!t) return false
    // From a pipe, or from the spaces after the last one, the next cell is the
    // first that starts after the caret and the previous the last that ends
    // before it.
    const cells = cellsOf(t)
    const cell =
      dir > 0 ? cells.find((c) => c.from > pos) : cells.filter((c) => c.to < pos).pop()
    if (!cell) return false
    // Select the cell's content (trimmed), so typing replaces it -- the one
    // grid affordance worth keeping, and it needs no reformatting to work.
    const { from, to } = contentOf(state, cell)
    view.dispatch({ selection: EditorSelection.range(from, to), scrollIntoView: true })
    return true
  }
}

export const nextCell = moveCell(1)
export const prevCell = moveCell(-1)

/** What a line of the table starts with before its first pipe: the marks of
 *  the quote or the indentation of the list item it is in. The delimiter row
 *  says it, being never the line that holds a list item's own marker. */
function prefixOf(state: EditorState, t: Table): string {
  return state.sliceDoc(state.doc.lineAt(t.delim.from).from, t.delim.from)
}

/** An empty row under the caret's, with the caret in its column `col` when one
 *  is asked for. */
export function insertRowAfter(view: EditorView, col?: number): boolean {
  const { state } = view
  const pos = state.selection.main.head
  const t = tableAt(state, pos)
  if (!t) return false
  // Never above the delimiter row: a row inserted there would become the
  // header separator and the table would lose its shape.
  const from = Math.max(state.doc.lineAt(pos).to, t.delim.to)
  const lead = state.lineBreak + prefixOf(state, t) + '|'
  const cell = '  |'
  // After the pipe that opens the column and the space that pads it.
  const caret = col === undefined ? null : Math.min(col, t.align.length - 1)
  view.dispatch({
    changes: { from, insert: lead + cell.repeat(t.align.length) },
    ...(caret === null
      ? {}
      : { selection: { anchor: from + lead.length + caret * cell.length + 1 } }),
    userEvent: 'input.format',
    annotations: tableEdit.of(true),
    scrollIntoView: true,
  })
  view.focus()
  return true
}

export function addRowAfter(view: EditorView): boolean {
  return insertRowAfter(view)
}

export function addColumnAfter(view: EditorView): boolean {
  const { state } = view
  const t = tableAt(state, state.selection.main.head)
  if (!t) return false
  // Written after what each row holds, and nothing else is: the spaces that
  // follow the last pipe stay. A row that no pipe closes gets one first, so the
  // new cell cannot merge into its last one.
  const append = (line: { from: number; to: number }, closed: boolean, cell: string) => {
    const text = state.sliceDoc(line.from, line.to)
    const at = line.from + text.replace(/[ \t]+$/, '').length
    return { from: at, insert: (closed ? '' : ' |') + cell }
  }
  const delim = state.sliceDoc(t.delim.from, t.delim.to)
  const changes: ChangeSpec[] = [
    append(t.header, t.header.closed, '   |'),
    append(t.delim, /\|[ \t]*$/.test(delim), ' --- |'),
    ...t.body.map((r) => append(r, r.closed, '   |')),
  ]
  view.dispatch({
    changes,
    userEvent: 'input.format',
    annotations: tableEdit.of(true),
    scrollIntoView: true,
  })
  view.focus()
  return true
}

export function deleteTable(view: EditorView): boolean {
  const { state } = view
  const t = tableAt(state, state.selection.main.head)
  if (!t) return false
  const firstLine = state.doc.lineAt(t.from).number
  const lastLine = state.doc.lineAt(t.to).number
  // Its whole lines go, unless the first one also holds the mark of the quote
  // or the list item the table is in, which stays.
  const alone = !state.sliceDoc(t.header.line, t.from).trim()
  const from = alone ? t.header.line : t.from
  let to = Math.min(state.doc.length, state.doc.line(lastLine).to + 1)
  // A table sitting between two blank lines leaves one blank line behind if
  // only its own lines go: the separator above and the separator below would
  // become a double gap. Take the one below in that case, so the blocks that
  // surrounded it end up separated exactly as they were.
  const blankAbove = firstLine > 1 && state.doc.line(firstLine - 1).text.trim() === ''
  const blankBelow =
    lastLine + 1 <= state.doc.lines && state.doc.line(lastLine + 1).text.trim() === ''
  if (blankAbove && blankBelow) {
    to = Math.min(state.doc.length, state.doc.line(lastLine + 1).to + 1)
  }
  if (!alone) to = t.to
  view.dispatch({
    changes: { from, to },
    userEvent: 'delete',
    annotations: tableEdit.of(true),
  })
  view.focus()
  return true
}

/**
 * Re-pad the pipes so the columns line up, PRESERVING the alignment markers
 * (`:--`, `--:`, `:-:`) that the previous editor silently dropped.
 *
 * Explicitly a command, never automatic. It rewrites bytes the author did
 * not type, which is only acceptable when the author asked for it.
 */
export function formatTable(view: EditorView): boolean {
  const { state } = view
  const t = tableAt(state, state.selection.main.head)
  if (!t) return false
  // Each cell is the stretch of source it is, escapes included: a cell read as
  // its text would have to be escaped again to be written back, and the row
  // would gain a cell wherever the two did not match.
  const texts = (r: Row) =>
    r.cells.map((c) => {
      const inner = contentOf(state, c)
      return state.sliceDoc(inner.from, inner.to)
    })
  const rows = [t.header, ...t.body].map((r) => ({ at: r, cells: texts(r) }))
  // The table has the columns its delimiter row gives it. A row may hold more
  // cells, which the read view does not draw: they keep their place, and no
  // other row is widened to them, because a header with more cells than the
  // delimiter row is not a table any more.
  const { align } = t
  // A column is as wide as its widest cell OR its delimiter, whichever is
  // larger: `:---` is four characters, so a column of one-character cells
  // whose width was capped at three would leave the delimiter row sticking
  // out and the whole point of re-padding lost.
  const delimWidth = (a: (typeof align)[number]) => 3 + (a === 'center' ? 2 : a ? 1 : 0)
  const width: number[] = []
  for (let c = 0; c < align.length; c += 1) {
    let w = delimWidth(align[c])
    for (const r of rows) w = Math.max(w, r.cells[c]?.length ?? 0)
    width.push(w)
  }
  const pad = (s: string, c: number) => s.padEnd(width[c] ?? 0)
  const dashes = align.map((a, c) => {
    const run = '-'.repeat(Math.max(3, width[c] - (a === 'center' ? 2 : a ? 1 : 0)))
    if (a === 'center') return `:${run}:`
    if (a === 'right') return `${run}:`
    if (a === 'left') return `:${run}`
    return run
  })
  const line = (cells: string[]) => '| ' + cells.join(' | ') + ' |'
  view.dispatch({
    changes: [
      { from: t.delim.from, to: t.delim.to, insert: line(dashes) },
      ...rows.map((r) => ({
        from: r.at.from,
        to: r.at.to,
        insert: line(
          Array.from({ length: Math.max(align.length, r.cells.length) }, (_v, c) =>
            pad(r.cells[c] ?? '', c),
          ),
        ),
      })),
    ],
    userEvent: 'input.format',
    annotations: tableEdit.of(true),
  })
  view.focus()
  return true
}

/**
 * Tab / Shift-Tab move between cells INSIDE a table and do nothing anywhere
 * else, so the key keeps its accessibility meaning (move focus out of the
 * editor) everywhere it is not obviously a table navigation.
 */
export function tableKeymap(): Extension {
  return Prec.high(
    keymap.of([
      { key: 'Tab', run: nextCell },
      { key: 'Shift-Tab', run: prevCell },
    ]),
  )
}
