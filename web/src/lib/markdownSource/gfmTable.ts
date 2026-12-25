import {
  Table as LezerTable,
  type BlockContext,
  type Element,
  type LeafBlock,
  type LeafBlockParser,
  type Line,
  type MarkdownConfig,
} from '@lezer/markdown'

// GFM tables for the editor's parser, read as the read view reads them.
//
// The nodes are the ones of @lezer/markdown's own table extension; the rule is
// micromark's, which is what remark-gfm draws from. The library's differs from
// it where a line ends the table or belongs to it, and each difference was a
// table one view drew and the other did not (tables.agreement.test.ts):
// - spaces after the last pipe of the delimiter row made it no delimiter row,
//   and the table a paragraph;
// - `---` or `===` under the last row made the whole table a heading. The
//   first is a rule and ends the table, the second is one more row;
// - what may not interrupt a paragraph (a list that does not start at 1, an
//   empty item, an indented block) does end a table.

const DELIMITER = /^\|?[ \t]*:?-+:?[ \t]*(\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$/

/** Positions of the pipes of `text` that separate its cells: an escaped one
 *  does not, and a backslash escapes the character after it, itself included. */
export function pipesOf(text: string): number[] {
  const out: number[] = []
  let escaped = false
  for (let i = 0; i < text.length; i += 1) {
    if (text[i] === '|' && !escaped) out.push(i)
    escaped = !escaped && text[i] === '\\'
  }
  return out
}

/** The content of each cell of a row, or null for an empty one. */
function cellsOf(text: string, pipes: number[]): ({ from: number; to: number } | null)[] {
  const bounds = [-1, ...pipes, text.length]
  const cells = bounds.slice(1).map((to, i) => {
    const from = bounds[i] + 1
    const inner = text.slice(from, to)
    const start = from + (inner.length - inner.trimStart().length)
    return inner.trim() ? { from: start, to: start + inner.trim().length } : null
  })
  // What is before a leading pipe or after a trailing one is no cell.
  if (cells[cells.length - 1] === null) cells.pop()
  if (cells[0] === null) cells.shift()
  return cells
}

const columns = (text: string) => cellsOf(text, pipesOf(text)).length

/** Whether `delim` is the delimiter row of a table whose header is `header`. */
function heads(header: string, delim: string): boolean {
  return /[|:]/.test(delim) && DELIMITER.test(delim) && columns(header) === columns(delim)
}

function row(cx: BlockContext, name: string, text: string, at: number): Element {
  const pipes = pipesOf(text)
  const parts = [
    ...pipes.map((p) => cx.elt('TableDelimiter', at + p, at + p + 1)),
    ...cellsOf(text, pipes).flatMap((c) =>
      c
        ? [
            cx.elt(
              'TableCell',
              at + c.from,
              at + c.to,
              cx.parser.parseInline(text.slice(c.from, c.to), at + c.from),
            ),
          ]
        : [],
    ),
  ].sort((a, b) => a.from - b.from)
  return cx.elt(name, at, at + text.length, parts)
}

/** A line that ends a table, of those that do not end a paragraph: the parser
 *  ends the block by itself at the others. In order: a rule, which under a
 *  paragraph is a heading's underline; an empty item, or one whose number is
 *  not 1; one HTML tag alone. An indented block is seen by its indentation. */
const ENDS_TABLE = new RegExp(
  [
    '-{3,}[ \\t]*',
    '(?:[-+*]|\\d{1,9}[.)])(?:[ \\t].*)?',
    '</[a-z][\\w-]*\\s*>\\s*',
    `<[a-z][\\w-]*(?:\\s+[a-z:_][\\w.:-]*(?:\\s*=\\s*(?:[^\\s"'=<>\`]+|'[^']*'|"[^"]*"))?)*\\s*/?>\\s*`,
  ]
    .map((r) => `^${r}$`)
    .join('|'),
  'i',
)

const endsTable = (line: Line): boolean =>
  line.indent >= line.baseIndent + 4 || ENDS_TABLE.test(line.text.slice(line.pos))

class TableParser implements LeafBlockParser {
  /** Null before the second line, false when that is no delimiter row. */
  rows: Element[] | null | false = null

  nextLine(cx: BlockContext, line: Line, leaf: LeafBlock): boolean {
    const text = line.text.slice(line.pos)
    const at = cx.lineStart + line.pos
    if (this.rows === null) {
      this.rows = heads(leaf.content, text) && [
        row(cx, 'TableHeader', leaf.content, leaf.start),
        cx.elt('TableDelimiter', at, at + text.length),
      ]
      // It is a table now and nothing else: no line below makes it a heading.
      if (this.rows) leaf.parsers = [this]
    } else if (this.rows) {
      if (endsTable(line)) return this.finish(cx, leaf)
      this.rows.push(row(cx, 'TableRow', text, at))
    }
    return false
  }

  finish(cx: BlockContext, leaf: LeafBlock): boolean {
    if (!this.rows) return false
    cx.addLeafElement(
      leaf,
      cx.elt('Table', leaf.start, leaf.start + leaf.content.length, this.rows),
    )
    return true
  }
}

export const gfmTable: MarkdownConfig = {
  defineNodes: LezerTable.defineNodes,
  parseBlock: [
    {
      name: 'Table',
      before: 'SetextHeading',
      leaf: () => new TableParser(),
      // A header row over its delimiter row ends the paragraph above it.
      endLeaf: (cx, line, leaf) => {
        const text = line.text.slice(line.pos)
        return (
          !leaf.parsers.some((p) => p instanceof TableParser && p.rows) &&
          !heads(leaf.content, text) &&
          heads(text, cx.peekLine().replace(/^[>\s]*/, ''))
        )
      },
    },
  ],
}
