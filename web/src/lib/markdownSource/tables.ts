import { ensureSyntaxTree, language, syntaxTree } from '@codemirror/language'
import type { EditorState, Text, Transaction } from '@codemirror/state'
import type { SyntaxNode } from '@lezer/common'

// The tables of a note, and their cells, as the editor's parser reads them.
//
// One model, read by everything that has to know what a cell is: the grid and
// its guard (tableGrid.ts), Tab and the table commands (tableCommands.ts). It
// comes from the syntax tree because that parser is the one held to the read
// view's, over a shared corpus (tables.agreement.test.ts). Before it there
// were a regular expression per line to find a table and three functions to
// cut a row, and each disagreement between them was text changed that nobody
// had typed (task cb9d19ad): a guard on paragraphs that wrote `\|` into them,
// a Tab stop on the spaces after the last pipe, and a re-align that read
// `| a \\| b |` as one cell and wrote the two back as one.

/** A stretch of a row between two pipes, its padding included. */
export type Cell = { from: number; to: number }

export type Row = {
  /** The start of the line. */
  line: number
  /** After the line's indentation, and after the marks of the quote or the
   *  list item the table is in. */
  from: number
  /** The end of the line. */
  to: number
  cells: Cell[]
  /** Positions of the pipes that separate, which an escaped one does not. */
  pipes: number[]
  /** Whether the last pipe closes the row, rather than opening a cell. */
  closed: boolean
}

export type Align = 'left' | 'center' | 'right' | null

export type Table = {
  from: number
  to: number
  header: Row
  delim: { from: number; to: number }
  body: Row[]
  align: Align[]
}

/** A node of a tree over the whole of `doc`, or over the part of it that
 *  starts at `at`. */
function rowOf(doc: Text, node: SyntaxNode, at: number): Row {
  const from = at + node.from
  const { from: line, to } = doc.lineAt(from)
  const pipes = node.getChildren('TableDelimiter').map((d) => at + d.from)
  const last = pipes[pipes.length - 1]
  const opened = pipes[0] === from
  // One pipe alone opens the row, it does not close it too.
  const closed =
    pipes.length > (opened ? 1 : 0) && /^[ \t]*$/.test(doc.sliceString(last + 1, to))
  const cells: Cell[] = []
  let start = opened ? from + 1 : from
  for (const p of opened ? pipes.slice(1) : pipes) {
    cells.push({ from: start, to: p })
    start = p + 1
  }
  if (!closed) cells.push({ from: start, to })
  return { line, from, to, cells, pipes, closed }
}

/** The alignments a delimiter row gives its columns. */
function alignments(delim: string): Align[] {
  // A delimiter row holds pipes, dashes, colons and spaces: nothing in it can
  // be escaped, and every column has a dash.
  return (delim.match(/:?-+:?/g) ?? []).map((c) => {
    if (c.startsWith(':') && c.endsWith(':')) return 'center'
    if (c.endsWith(':')) return 'right'
    return c.startsWith(':') ? 'left' : null
  })
}

function tableOf(doc: Text, node: SyntaxNode, at = 0): Table | null {
  const head = node.getChild('TableHeader')
  const mark = node.getChild('TableDelimiter')
  if (!head || !mark) return null
  const header = rowOf(doc, head, at)
  const delim = { from: at + mark.from, to: doc.lineAt(at + mark.from).to }
  const body = node.getChildren('TableRow').map((r) => rowOf(doc, r, at))
  return {
    from: header.from,
    to: body.length ? body[body.length - 1].to : delim.to,
    header,
    delim,
    body,
    align: alignments(doc.sliceString(delim.from, delim.to)),
  }
}

/**
 * The tables at the top level of the document, as far as it is parsed.
 *
 * One in a quote or in a list item is not among them: it is not drawn as a
 * grid (ADR-0098). `tableAt` finds it all the same.
 */
export function tablesOf(state: EditorState): Table[] {
  const out: Table[] = []
  for (let n = syntaxTree(state).topNode.firstChild; n; n = n.nextSibling) {
    if (n.name !== 'Table') continue
    const t = tableOf(state.doc, n)
    if (t) out.push(t)
  }
  return out
}

function shifted(t: Table, by: number): Table {
  const cell = ({ from, to }: Cell) => ({ from: from + by, to: to + by })
  const row = (r: Row): Row => ({
    ...r,
    ...cell(r),
    line: r.line + by,
    cells: r.cells.map(cell),
    pipes: r.pipes.map((p) => p + by),
  })
  return { ...t, ...cell(t), header: row(t.header), delim: cell(t.delim), body: t.body.map(row) }
}

/**
 * The tables after a transaction, given the ones before it.
 *
 * The parse an edit starts has 20 ms of clock, and a busy machine spends them
 * on something else: the tree then stops short of a table that was there one
 * keystroke before, and with it would go the grid, and the guard, which is
 * what keeps the next pipe or line break from splitting the row. A table the
 * tree does not reach is therefore kept where the change moved it, and when
 * the change is in it, it is read again by itself, however long that takes.
 */
export function tablesAfter(before: readonly Table[], tr: Transaction): Table[] {
  const { state, changes } = tr
  const read = tablesOf(state)
  const end = syntaxTree(state).length
  if (end >= state.doc.length) return read
  const kept: Table[] = []
  for (const t of before) {
    const to = changes.mapPos(t.to, 1)
    if (to <= end) continue
    const line = changes.mapPos(t.header.line, 1)
    if (!changes.touchesRange(Math.max(0, t.header.line - 1), t.to + 1)) {
      kept.push(shifted(t, line - t.header.line))
      continue
    }
    const at = state.doc.lineAt(changes.mapPos(t.header.line, -1)).from
    const text = state.sliceDoc(at, state.doc.lineAt(to).to)
    const node = state.facet(language)?.parser.parse(text).topNode.firstChild
    const again = node?.name === 'Table' ? tableOf(state.doc, node, at) : null
    if (again) kept.push(again)
  }
  // The last one read may be the first part of one kept.
  return [...read.filter((t) => !kept.some((k) => k.from <= t.to && k.to >= t.from)), ...kept]
}

/** How long a command may wait for the parser to reach the caret, in ms. */
const PARSE_BUDGET = 200

/** The table a position is in, wherever that table is. */
export function tableAt(state: EditorState, pos: number): Table | null {
  const end = state.doc.lineAt(pos).to
  const tree = ensureSyntaxTree(state, end, PARSE_BUDGET) ?? syntaxTree(state)
  for (const side of [-1, 1] as const) {
    for (let n: SyntaxNode | null = tree.resolveInner(pos, side); n; n = n.parent) {
      if (n.name === 'Table') return tableOf(state.doc, n)
    }
  }
  return null
}

/** Every cell of a table in reading order. */
export function cellsOf(t: Table): Cell[] {
  return [t.header, ...t.body].flatMap((r) => r.cells)
}

/** A cell without the spaces around its content. */
export function contentOf(state: EditorState, c: Cell): Cell {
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

/**
 * Whether the row `row` of the table `t`, written `line` instead, is still the
 * same row to the parser: a row of that table, with its cells, all of them
 * holding what they hold but the `col`th.
 *
 * It is asked of the parser, on the header, the delimiter row and that row
 * alone, because what the pipes of a row separate, and whether a line is a row
 * at all, is its rule and not something to work out again beside it.
 */
export function keepsRow(
  state: EditorState,
  t: Table,
  row: Row,
  col: number,
  line: string,
): boolean {
  const parser = state.facet(language)?.parser
  if (!parser) return true
  const body = row !== t.header
  const delim = state.sliceDoc(t.delim.from, t.delim.to)
  const lines = body ? [state.sliceDoc(t.header.from, t.header.to), delim, line] : [line, delim]
  const doc = state.toText(lines.join(state.lineBreak))
  const node = parser.parse(doc.toString()).topNode.firstChild
  const read = node?.name === 'Table' ? tableOf(doc, node) : null
  const now = body ? read?.body[0] : read?.header
  return (
    !!now &&
    now.cells.length === row.cells.length &&
    now.cells.every(
      (c, i) =>
        i === col ||
        doc.sliceString(c.from, c.to) === state.sliceDoc(row.cells[i].from, row.cells[i].to),
    )
  )
}
