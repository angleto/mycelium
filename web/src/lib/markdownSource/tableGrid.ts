import {
  EditorSelection,
  EditorState,
  Prec,
  StateField,
  Transaction,
  type ChangeSpec,
  type Extension,
  type Range,
  type TransactionSpec,
} from '@codemirror/state'
import { Decoration, type DecorationSet, EditorView, WidgetType, keymap } from '@codemirror/view'
import { syntaxTree } from '@codemirror/language'
import { blocksOf, scannedBlocks } from './blockScan'
import { overlaps, revealedRanges } from './reveal'
import { addRowAfter, tableEdit } from './tableCommands'
import { rowAlignments } from './widgets'

// A GFM table in the visual view, as a grid you write in (task 93e55255,
// ADR-0098).
//
// The table is NOT replaced by a widget. Its lines stay in the editor, so
// each cell is the stretch of source between two pipes and the caret, the
// selection, IME composition, undo, the inline preview (bold, links,
// formulas, chips) and every other consumer of the editor work in a cell as
// they work in a paragraph. What this layer adds is presentation and a guard:
//
//   presentation  each row is a CSS grid on one column template computed
//                 for the whole table (`rowTemplate`), so the columns line up
//                 and a long cell wraps inside its column; the pipes are the
//                 column rules, in tracks of their own, the delimiter row is
//                 folded away, and the header row is a header;
//
//   guard         a transaction filter that lets a keystroke change ONE cell
//                 and nothing else. A change that would delete a pipe, a
//                 line break of the table or the delimiter row is dropped; a
//                 line break typed or pasted into a cell becomes a space, and
//                 a pipe becomes `\|`, the only way a cell can hold one.
//
// The guard is what makes "the table never reformats itself" a property
// rather than a habit: nothing but the cell under the caret can change, so
// the other rows keep their bytes, their padding and their trailing spaces.
// That is precisely the defect of Obsidian's table editor, which re-aligns
// the whole table on every edit and in doing so has deleted text of other
// rows. The structural edits (a row, a column, the whole table, an explicit
// re-align) are the commands of tableCommands.ts, which carry the
// `tableEdit` annotation and are the only changes the guard lets through.
//
// The grid is the table's presentation while the caret is in it or a
// selection stays inside one cell. A selection that reaches past one cell
// touches the table as a construct, and by the reveal rule of ADR-0055 the
// table then shows its source, pipes and delimiter row included, with no
// guard: what is selected is what is on screen, so deleting it or typing
// over it does exactly what it looks like. That is also what a select-all
// shows, as for every other construct.
//
// Undo and redo pass untouched: they restore bytes that were there. So does
// a change with no user event at all, which is a programmatic one (an
// external update of the body), not a keystroke.

type Cell = { from: number; to: number }

type Row = {
  from: number
  to: number
  cells: Cell[]
  /** Positions of the unescaped pipes. */
  pipes: number[]
  /** Leading and trailing whitespace outside the outer pipes. */
  outside: Cell[]
}

export type Grid = {
  from: number
  to: number
  header: Row
  delim: { from: number; to: number }
  body: Row[]
  align: ('left' | 'center' | 'right' | null)[]
  /** Per column, the length of its widest cell in characters, at least 3
   *  and at most MAX_WIDTH: the column's share of the table's width. */
  widths: number[]
}

/** One row line, cut at its unescaped pipes. A backslash escapes the next
 *  character, as in tableCommands.ts' `cellRanges`, so `\|` stays inside
 *  its cell. */
export function rowOf(text: string, from: number): Row {
  const pipes: number[] = []
  let escaped = false
  for (let i = 0; i < text.length; i += 1) {
    const c = text[i]
    if (escaped) {
      escaped = false
      continue
    }
    if (c === '\\') {
      escaped = true
      continue
    }
    if (c === '|') pipes.push(from + i)
  }
  const to = from + text.length
  const lead = /^[ \t]*/.exec(text)?.[0].length ?? 0
  const trail = /[ \t]*$/.exec(text)?.[0].length ?? 0
  const startsWithPipe = pipes.length > 0 && pipes[0] === from + lead
  const endsWithPipe = pipes.length > 0 && pipes[pipes.length - 1] === to - trail - 1
  const cells: Cell[] = []
  const outside: Cell[] = []
  // The stretches between separators. A leading pipe opens the row rather
  // than closing an empty cell, and a trailing one closes it.
  const bounds = [startsWithPipe ? pipes[0] + 1 : from]
  const inner = pipes.filter(
    (_p, i) => !(startsWithPipe && i === 0) && !(endsWithPipe && i === pipes.length - 1),
  )
  for (const p of inner) {
    bounds.push(p)
    bounds.push(p + 1)
  }
  bounds.push(endsWithPipe ? pipes[pipes.length - 1] : to)
  for (let i = 0; i + 1 < bounds.length; i += 2) cells.push({ from: bounds[i], to: bounds[i + 1] })
  if (startsWithPipe && lead > 0) outside.push({ from, to: from + lead })
  if (endsWithPipe && trail > 0) outside.push({ from: to - trail, to })
  return { from, to, cells, pipes, outside }
}

/** The trimmed text of a cell: what the reader sees of it. */
function inner(state: EditorState, c: Cell): Cell {
  const text = state.sliceDoc(c.from, c.to)
  const lead = /^[ \t]*/.exec(text)?.[0].length ?? 0
  const trail = /[ \t]*$/.exec(text)?.[0].length ?? 0
  if (lead >= text.length) {
    // An empty cell: the caret goes after its first space, inside it.
    const at = c.from + Math.min(1, text.length)
    return { from: at, to: at }
  }
  return { from: c.from + lead, to: c.to - trail }
}

const MAX_WIDTH = 40

/**
 * The column template every row of a table is laid out on.
 *
 * A row is its own line, so the rows cannot size their columns together the
 * way a `<table>` does: each line would size its tracks from its own cells and
 * no two rows would agree. The tracks are therefore computed once per table
 * from the source and written identically on every row, which is what lines
 * the columns up, whatever a cell holds or how it wraps.
 *
 * The tracks alternate: a 1px track for a pipe, drawn as the column rule, then
 * a track for a cell, and so on, with a pipe track at each edge. The pipes are
 * grid items like the cells, so each sits where it is drawn: CodeMirror maps a
 * click to a position by scanning the line's children by their rectangles in
 * document order, and a pipe anywhere else than between its two cells sends
 * that scan to the wrong cell (measured: a pipe taken out of flow put a click
 * on the middle of the third column into the fourth).
 *
 * A cell's share is its column's widest cell in characters, capped at
 * MAX_WIDTH so one long column does not take the whole width; `minmax(0, …)`
 * lets a track shrink below its text so a long cell wraps inside its column
 * instead of widening it. The row is as wide as the sum of the shares, plus
 * the cells' padding (`--md-tcell-pad` in theme.ts) and the rules, and never
 * wider than the editor: a short table keeps its natural width, a long one
 * fills the line and its cells wrap.
 *
 * Measured on note faa54adc: with the layout this replaces, an inline block
 * per cell at least as wide as its column, a row whose columns summed past the
 * editor's width wrapped between cells, and in its four-column table every
 * cell landed on a line of its own at the same x.
 */
function rowTemplate(g: Grid): string {
  const cols = g.widths.map((w) => `1px minmax(0,${w}fr)`).join(' ')
  const sum = g.widths.reduce((a, b) => a + b, 0)
  const n = g.widths.length
  return (
    `grid-template-columns:${cols} 1px;` +
    `max-width:calc(${sum}ch + ${n} * var(--md-tcell-pad) + ${n + 1}px)`
  )
}

/** The grid track of the Nth cell of a row, counted from 0. */
function cellTrack(i: number): number {
  return 2 * i + 2
}

/** The grid track of a pipe: the rule before the first cell that starts
 *  after it. */
function pipeTrack(row: Row, p: number): number {
  return 2 * row.cells.filter((c) => c.to <= p).length + 1
}

/** Every table of the document, cut into rows and cells. */
export function gridsOf(state: EditorState): Grid[] {
  const out: Grid[] = []
  for (const b of blocksOf(state)) {
    if (b.kind !== 'table') continue
    const first = state.doc.lineAt(b.from)
    const last = state.doc.lineAt(b.to)
    if (last.number < first.number + 1) continue
    const delimLine = state.doc.line(first.number + 1)
    const header = rowOf(first.text, first.from)
    const body: Row[] = []
    for (let n = first.number + 2; n <= last.number; n += 1) {
      const line = state.doc.line(n)
      body.push(rowOf(line.text, line.from))
    }
    const align = rowAlignments(delimLine.text)
    const widths: number[] = []
    for (const row of [header, ...body]) {
      row.cells.forEach((c, i) => {
        const t = inner(state, c)
        widths[i] = Math.min(MAX_WIDTH, Math.max(widths[i] ?? 3, t.to - t.from))
      })
    }
    out.push({
      from: b.from,
      to: b.to,
      header,
      delim: { from: delimLine.from, to: delimLine.to },
      body,
      align,
      widths,
    })
  }
  return out
}

/** The grid and cell a position is in, edges included. */
export function cellAt(
  grids: Grid[],
  pos: number,
): { grid: Grid; row: number; col: number; cell: Cell } | null {
  for (const grid of grids) {
    if (pos < grid.from || pos > grid.to) continue
    const rows = [grid.header, ...grid.body]
    for (let r = 0; r < rows.length; r += 1) {
      const row = rows[r]
      if (pos < row.from || pos > row.to) continue
      const col = row.cells.findIndex((c) => pos >= c.from && pos <= c.to)
      if (col >= 0) return { grid, row: r, col, cell: row.cells[col] }
    }
  }
  return null
}

// ----------------------------------------------------------- presentation

/** What a pipe is replaced with: the column rule, in its own 1px track of
 *  the row's grid (`rowTemplate`), as tall as the row however many lines its
 *  cells wrap to. A widget, so the pipe is atomic for the caret. */
class RuleWidget extends WidgetType {
  readonly track: number
  constructor(track: number) {
    super()
    this.track = track
  }
  eq(other: WidgetType): boolean {
    return other instanceof RuleWidget && other.track === this.track
  }
  toDOM(): HTMLElement {
    const span = document.createElement('span')
    span.className = 'cm-md-tsep'
    span.style.gridColumn = String(this.track)
    span.setAttribute('aria-hidden', 'true')
    return span
  }
  ignoreEvent(): boolean {
    return false
  }
}

/** A cell with no characters between its pipes (`||`): nothing to mark, so a
 *  widget holds its column. */
class EmptyCell extends WidgetType {
  readonly cls: string
  readonly style: string
  constructor(cls: string, style: string) {
    super()
    this.cls = cls
    this.style = style
  }
  eq(other: WidgetType): boolean {
    return other instanceof EmptyCell && other.cls === this.cls && other.style === this.style
  }
  toDOM(): HTMLElement {
    const span = document.createElement('span')
    span.className = this.cls
    span.setAttribute('style', this.style)
    return span
  }
  ignoreEvent(): boolean {
    return false
  }
}

/** `grids`: every table of the document. `drawn`: the ones shown as a grid
 *  now, which are the ones the guard keeps. */
type Built = { deco: DecorationSet; atomic: DecorationSet; grids: Grid[]; drawn: Grid[] }

/** A selection that reaches past one cell of the table: the reveal rule of
 *  ADR-0055 applies to the table as a construct, so it shows its source, as
 *  every construct a selection touches does. A caret, or a selection inside
 *  one cell, keeps the grid: there the cell is the construct. */
function revealsTable(state: EditorState, g: Grid): boolean {
  return state.selection.ranges.some((r) => {
    if (r.empty || r.to < g.from || r.from > g.to) return false
    const a = cellAt([g], r.from)
    return !a || r.to > a.cell.to
  })
}

function build(state: EditorState, previous?: Grid[]): Built {
  const grids = previous ?? gridsOf(state)
  const drawn = grids.filter((g) => !revealsTable(state, g))
  const revealed = revealedRanges(state)
  const deco: Range<Decoration>[] = []
  const atomic: Range<Decoration>[] = []
  const hidden = Decoration.replace({})
  for (const g of drawn) {
    const rows = [g.header, ...g.body]
    const template = rowTemplate(g)
    rows.forEach((row, r) => {
      const classes = ['cm-md-trow']
      if (r === 0) classes.push('cm-md-trow--head')
      if (r === rows.length - 1) classes.push('cm-md-trow--last')
      deco.push(
        Decoration.line({ class: classes.join(' '), attributes: { style: template } }).range(
          row.from,
        ),
      )
      for (const o of row.outside) {
        deco.push(hidden.range(o.from, o.to))
        atomic.push(hidden.range(o.from, o.to))
      }
      for (const p of row.pipes) {
        const rule = Decoration.replace({ widget: new RuleWidget(pipeTrack(row, p)) })
        deco.push(rule.range(p, p + 1))
        atomic.push(rule.range(p, p + 1))
      }
      // An escaped pipe reads as the pipe it is, as in the read view; its
      // backslash comes back when the caret is at it (the reveal rule).
      for (const c of row.cells) {
        const text = state.sliceDoc(c.from, c.to)
        for (let i = text.indexOf('\\|'); i >= 0; i = text.indexOf('\\|', i + 2)) {
          const at = c.from + i
          if (!overlaps(revealed, at, at + 2)) deco.push(hidden.range(at, at + 1))
        }
      }
      // Each cell, as each rule, is placed in its track by number, so a row
      // with fewer cells than the table, or anything else the line holds,
      // cannot shift it into another column.
      row.cells.forEach((c, i) => {
        const a = g.align[i]
        const style = `grid-column:${cellTrack(i)}${a ? `;text-align:${a}` : ''}`
        const cls = r === 0 ? 'cm-md-tcell cm-md-th' : 'cm-md-tcell'
        if (c.to <= c.from) {
          // `||`: a cell with no characters at all still holds its column.
          deco.push(Decoration.widget({ widget: new EmptyCell(cls, style), side: 1 }).range(c.from))
          return
        }
        deco.push(Decoration.mark({ class: cls, attributes: { style } }).range(c.from, c.to))
      })
    })
    // The delimiter row says how the columns align; drawn, that is the
    // header's rule and the cells' alignment. Folded with the line break
    // before it, so the header and the first row are adjacent lines.
    const fold = Decoration.replace({})
    deco.push(fold.range(g.header.to, g.delim.to))
    atomic.push(fold.range(g.header.to, g.delim.to))
  }
  return {
    deco: Decoration.set(deco, true),
    atomic: Decoration.set(atomic, true),
    grids,
    drawn,
  }
}

const gridField = StateField.define<Built>({
  create: (state) => build(state),
  update(value, tr) {
    if (tr.docChanged) return build(tr.state)
    // The selection decides only which escaped pipes show their backslash:
    // the cut of the tables is the same.
    if (tr.selection) return build(tr.state, value.grids)
    return value
  },
  provide: (f) => [
    // Lowest, so a cell's mark is the OUTER element of what is in the cell:
    // a widget of a lower layer (a typeset formula, a chip) is drawn inside
    // the cell rather than splitting it in two around itself.
    Prec.lowest(EditorView.decorations.from(f, (v) => v.deco)),
    EditorView.atomicRanges.of((view) => view.state.field(f).atomic),
  ],
})

// ----------------------------------------------------------- the guard

/** Characters of the table no keystroke may delete: the pipes, the line
 *  breaks between its rows, the delimiter row, the whitespace outside the
 *  outer pipes, and the line breaks just before and after it (deleting one
 *  joins a paragraph to the table, or the table to one). */
function protectedRanges(state: EditorState, g: Grid): Cell[] {
  const out: Cell[] = []
  const rows = [g.header, ...g.body]
  for (const row of rows) {
    for (const p of row.pipes) out.push({ from: p, to: p + 1 })
    out.push(...row.outside)
  }
  out.push({ from: g.header.to, to: g.delim.to })
  for (const row of g.body) out.push({ from: row.from - 1, to: row.from })
  if (g.from > 0) out.push({ from: g.from - 1, to: g.from })
  if (g.to < state.doc.length) out.push({ from: g.to, to: g.to + 1 })
  return out
}

/** A line break or an unescaped pipe written into a cell, made into what a
 *  cell can hold: a space, and `\|`. `before` is the character in front of
 *  the insertion, so a pipe typed right after a backslash the author wrote
 *  is left as the escape they meant. */
export function cellText(text: string, before: string): string {
  let out = ''
  let prev = before
  for (const ch of text.replace(/\r\n?|\n/g, ' ')) {
    out += ch === '|' && prev !== '\\' ? '\\|' : ch
    prev = ch
  }
  return out
}

function guard(tr: Transaction): Transaction | TransactionSpec | readonly TransactionSpec[] {
  if (!tr.docChanged) return tr
  if (tr.annotation(tableEdit)) return tr
  if (!tr.annotation(Transaction.userEvent)) return tr
  if (tr.isUserEvent('undo') || tr.isUserEvent('redo')) return tr
  const state = tr.startState
  const grids = state.field(gridField, false)?.drawn ?? gridsOf(state)
  if (!grids.length) return tr
  let reject = false
  let rewrote = false
  let caret: number | null = null
  const specs: ChangeSpec[] = []
  tr.changes.iterChanges((fromA, toA, _fromB, _toB, inserted) => {
    const text = inserted.toString()
    const g = grids.find((x) => fromA <= x.to + 1 && toA >= x.from - 1)
    if (!g || (fromA <= g.from && toA >= g.to)) {
      specs.push({ from: fromA, to: toA, insert: text })
      return
    }
    if (toA > fromA && protectedRanges(state, g).some((p) => fromA < p.to && toA > p.from)) {
      reject = true
      return
    }
    if (fromA < g.from || fromA > g.to) {
      // On the far side of the line break before or after the table.
      specs.push({ from: fromA, to: toA, insert: text })
      return
    }
    const where = cellAt([g], fromA)
    if (!where && toA === fromA) {
      // The caret before a row's leading pipe or after its trailing one
      // (Home, End): what is typed goes into the nearest cell, as it reads.
      const rows = [g.header, ...g.body]
      const r = rows.findIndex((row) => fromA >= row.from && fromA <= row.to)
      const row = rows[r]
      if (row?.cells.length) {
        const first = fromA <= (row.pipes[0] ?? row.from)
        const col = first ? 0 : row.cells.length - 1
        const t = inner(state, row.cells[col])
        const at = first ? t.from : t.to
        const fixed = cellText(text, at > 0 ? state.sliceDoc(at - 1, at) : '')
        specs.push({ from: at, insert: fixed })
        caret = at + fixed.length
        rewrote = true
        return
      }
    }
    if (!where || toA > where.cell.to) {
      reject = true
      return
    }
    const fixed = cellText(text, fromA > 0 ? state.sliceDoc(fromA - 1, fromA) : '')
    if (fixed !== text) rewrote = true
    specs.push({ from: fromA, to: toA, insert: fixed })
  })
  if (reject) return []
  if (!rewrote) return tr
  const changes = state.changes(specs)
  const single = specs.length === 1 && state.selection.ranges.length === 1
  return {
    changes,
    selection:
      caret !== null && single ? EditorSelection.cursor(caret) : state.selection.map(changes, 1),
    userEvent: tr.annotation(Transaction.userEvent),
    scrollIntoView: tr.scrollIntoView,
  }
}

// ----------------------------------------------------------- the keyboard

function grids(view: EditorView): Grid[] {
  return view.state.field(gridField, false)?.grids ?? gridsOf(view.state)
}

function caretIn(view: EditorView, row: Row, col: number, offset: number): void {
  const cell = row.cells[Math.min(col, row.cells.length - 1)]
  const t = inner(view.state, cell)
  view.dispatch({
    selection: EditorSelection.cursor(Math.min(t.from + offset, t.to)),
    scrollIntoView: true,
  })
}

/** Up or down a row, in the same column. Past the header or the last row
 *  the caret leaves the table, onto a new line when there is none. */
function verticalMove(dir: 1 | -1) {
  return (view: EditorView): boolean => {
    const sel = view.state.selection.main
    if (!sel.empty) return false
    const where = cellAt(grids(view), sel.head)
    if (!where) return false
    const { grid, row, col } = where
    const t = inner(view.state, where.cell)
    // A cell that wraps is several lines tall: Up and Down go through its
    // lines first, as in a paragraph, and leave the cell from its first or
    // its last one.
    const here = view.coordsAtPos(sel.head)
    const edge = view.coordsAtPos(dir < 0 ? t.from : t.to)
    const inside = here && edge && (dir < 0 ? here.top > edge.top + 1 : here.bottom < edge.bottom - 1)
    if (inside) return false
    const rows = [grid.header, ...grid.body]
    const offset = Math.max(0, sel.head - t.from)
    const next = row + dir
    if (next >= 0 && next < rows.length) {
      caretIn(view, rows[next], col, offset)
      return true
    }
    return leave(view, grid, dir)
  }
}

function leave(view: EditorView, grid: Grid, dir: 1 | -1): boolean {
  const { state } = view
  const br = state.lineBreak
  if (dir > 0) {
    if (grid.to < state.doc.length) {
      view.dispatch({ selection: { anchor: state.doc.lineAt(grid.to + 1).from }, scrollIntoView: true })
      return true
    }
    // The table ends the document: a blank line and a new paragraph after
    // it, or the line would read as one more row.
    view.dispatch({
      changes: { from: grid.to, insert: br + br },
      selection: { anchor: grid.to + 2 * br.length },
      annotations: tableEdit.of(true),
      userEvent: 'input',
      scrollIntoView: true,
    })
    return true
  }
  if (grid.from > 0) {
    view.dispatch({ selection: { anchor: state.doc.lineAt(grid.from - 1).to }, scrollIntoView: true })
    return true
  }
  view.dispatch({
    changes: { from: 0, insert: br + br },
    selection: { anchor: 0 },
    annotations: tableEdit.of(true),
    userEvent: 'input',
    scrollIntoView: true,
  })
  return true
}

/** Enter in a cell: the cell below, and a new row past the last one. */
function enterInCell(view: EditorView): boolean {
  const sel = view.state.selection.main
  const where = cellAt(grids(view), sel.head)
  if (!where) return false
  const { grid, row, col } = where
  const rows = [grid.header, ...grid.body]
  if (row + 1 < rows.length) {
    caretIn(view, rows[row + 1], col, 0)
    return true
  }
  addRowAfter(view)
  // The new row is the line after the old last one; its leading pipe is no
  // cell, so the grid is found by where it starts and the row by its line.
  const fresh = grids(view).find((g) => g.from === grid.from)
  const line = view.state.doc.lineAt(grid.to + 1)
  const added = fresh?.body.find((r) => r.from === line.from)
  if (added) caretIn(view, added, col, 0)
  return true
}

// ----------------------------------------------------------- links

/** A press on a link in a cell opens it, as in the read view: the grid is
 *  read as a table, and a link in a table is something to follow. Its
 *  source is still reachable from the keyboard, which puts the caret in it
 *  and brings the markup back by the reveal rule. */
function openLinkInCell(event: MouseEvent, view: EditorView): boolean {
  if (event.button !== 0) return false
  const target = event.target instanceof Element ? event.target : null
  if (!target?.closest('.cm-md-tcell') || !target.closest('.cm-md-linklabel')) return false
  const pos = view.posAtDOM(target)
  let node = syntaxTree(view.state).resolveInner(pos, 1)
  while (node.name !== 'Link' && node.parent) node = node.parent
  if (node.name !== 'Link') return false
  const url = node.getChild('URL')
  if (!url) return false
  const href = view.state.sliceDoc(url.from, url.to).replace(/^<|>$/g, '')
  event.preventDefault()
  window.open(href, '_blank', 'noopener,noreferrer')
  return true
}

/**
 * The table grid of the visual view. Installed with the visual
 * presentation only: the source view has no grid and no guard, and there
 * every byte of a table is editable as text.
 */
export function tableGrid(): Extension {
  return [
    scannedBlocks,
    gridField,
    EditorState.transactionFilter.of(guard),
    EditorView.domEventHandlers({ mousedown: openLinkInCell }),
    Prec.high(
      keymap.of([
        { key: 'ArrowUp', run: verticalMove(-1) },
        { key: 'ArrowDown', run: verticalMove(1) },
        { key: 'Enter', run: enterInCell },
      ]),
    ),
  ]
}
