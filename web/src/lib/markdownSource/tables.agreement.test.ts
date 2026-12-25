import { afterEach, describe, expect, it } from 'vitest'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import Markdown from 'react-markdown'
import { forceParsing } from '@codemirror/language'
import { EditorState, type ChangeSpec } from '@codemirror/state'
import { EditorView } from '@codemirror/view'
import { readViewRemarkPlugins } from '../readViewPlugins'
import { markdownSourceExtensions } from './extensions'
import { gridsOf } from './tableGrid'

// What the editor takes for a table, and for its cells, is what the read view
// draws. The two views have two parsers, so the agreement is a property to
// hold and not a consequence: a table the editor sees and the reader does not
// is a paragraph with a guard on it, which writes `\|` into the author's
// text, and a cell only one of them sees is a place where typing goes nowhere.
//
// The reader's side is the reader's own plugin list, over every fixture of the
// corpus and over the cases below. Seen failing on 983e654b in 19 of the 55:
// what follows the last row (a paragraph line, `===`, `--`, a list, a quote, an
// indented block, a link definition), a row or a header with no pipe or with
// one alone, an indented table, a delimiter row with a column too many or too
// few or with no outer pipe, a heading with a pipe in it, a table in an HTML
// block.

type Table = { from: number; to: number; rows: string[][] }

const fixtures = import.meta.glob('../../../test/markdown-corpus/*.md', {
  query: '?raw',
  import: 'default',
  eager: true,
}) as Record<string, string>

const CASES: Record<string, string> = {
  'a plain table': '| a | b |\n| --- | --- |\n| 1 | 2 |\n',
  'no outer pipes': 'a | b\n--- | ---\n1 | 2\n',
  'spaces after the last pipe': '| a | b |  \n| --- | --- |  \n| 1 | 2 |  \n',
  'a tab after the last pipe': '| a | b |\t\n| --- | --- |\n| 1 | 2 |\t\n',
  'an escaped pipe': '| a \\| b | c |\n| --- | --- |\n| 1 | 2 \\| 3 |\n',
  'an escaped backslash before a pipe': '| a \\\\| b |\n| --- | --- |\n| c \\\\| d |\n',
  'an escaped pipe that ends the row': '| a | b |\n| --- | --- |\n| 1 | 2 \\|\n',
  'an escaped backslash before the last pipe': '| a | b |\n| --- | --- |\n| 1 | 2 \\\\|\n',
  'a pipe in inline code': '| a | b |\n| --- | --- |\n| `x | y` | 2 |\n',
  'an escaped pipe in inline code': '| a | b |\n| --- | --- |\n| `x \\| y` | 2 |\n',
  'empty cells': '| a | b |\n| --- | --- |\n|  | 2 |\n|| 2 |\n| 1 ||\n',
  'a row with fewer cells': '| a | b |\n| --- | --- |\n| 1 |\n',
  'a row with more cells': '| a | b |\n| --- | --- |\n| 1 | 2 | 3 |\n',
  'a row with no pipe': '| a | b |\n| --- | --- |\nsolo\n| 1 | 2 |\n',
  'a paragraph line after the last row': '| a | b |\n| --- | --- |\n| 1 | 2 |\ntesto\n\nfine\n',
  'an indented table': '   | a | b |\n   | --- | --- |\n   | 1 | 2 |\n',
  'one column': '| a |\n| --- |\n| 1 |\n',
  'one column, no outer pipe in the delimiter row': '| a |\n---\n| 1 |\n',
  'a heading with a pipe in it': 'costs a | b\n---\n\ntesto\n',
  'a delimiter row with a column too many': '| a | b |\n| --- | --- | --- |\n| 1 | 2 |\n',
  'a delimiter row with a column too few': '| a | b |\n| --- |\n| 1 | 2 |\n',
  'a table in an HTML block': '<div>\n| a | b |\n| --- | --- |\n| 1 | 2 |\n</div>\n',
  'a table in a fence': '```\n| a | b |\n| --- | --- |\n```\n',
  'an indented code block': 'testo\n\n    | a | b |\n    | --- | --- |\n',
  'a paragraph before the header row': 'testo\n| a | b |\n| --- | --- |\n| 1 | 2 |\n',
  'a rule after the last row': '| a | b |\n| --- | --- |\n| 1 | 2 |\n---\n\nfine\n',
  'an equals line after the last row': '| a | b |\n| --- | --- |\n| 1 | 2 |\n===\n\nfine\n',
  'a heading after the last row': '| a | b |\n| --- | --- |\n| 1 | 2 |\n# titolo\n',
  'a list after the last row': '| a | b |\n| --- | --- |\n| 1 | 2 |\n- voce | x\n',
  'a quote after the last row': '| a | b |\n| --- | --- |\n| 1 | 2 |\n> x | y\n',
  'a fence after the last row': '| a | b |\n| --- | --- |\n| 1 | 2 |\n```\nx | y\n```\n',
  'maths after the last row': '| a | b |\n| --- | --- |\n| 1 | 2 |\n$$\nx | y\n$$\n',
  'an empty list item after the last row': '| a | b |\n| --- | --- |\n| 1 | 2 |\n-\n',
  'a list that starts at 2 after the last row': '| a | b |\n| --- | --- |\n| 1 | 2 |\n2. x | y\n',
  'a list that starts at 1 after the last row': '| a | b |\n| --- | --- |\n| 1 | 2 |\n1. x | y\n',
  'two dashes after the last row': '| a | b |\n| --- | --- |\n| 1 | 2 |\n--\n',
  'a spaced rule after the last row': '| a | b |\n| --- | --- |\n| 1 | 2 |\n- - -\n',
  'an indented block after the last row':
    '| a | b |\n| --- | --- |\n| 1 | 2 |\n    | 3 | 4 |\n',
  'inline HTML after the last row': '| a | b |\n| --- | --- |\n| 1 | 2 |\n<b>x</b> | y\n',
  'an HTML tag alone after the last row': '| a | b |\n| --- | --- |\n| 1 | 2 |\n<b>\n',
  'a closing tag alone after the last row': '| a | b |\n| --- | --- |\n| 1 | 2 |\n</b>\n',
  'an HTML block after the last row': '| a | b |\n| --- | --- |\n| 1 | 2 |\n<div>\n',
  'a link definition after the last row':
    '| a | b |\n| --- | --- |\n| 1 | 2 |\n[x]: https://e.test/\n',
  'a delimiter row among the rows': '| a | b |\n| --- | --- |\n| 1 | 2 |\n| --- | --- |\n',
  'a column with only an alignment': '| a |\n:-:\n| 1 |\n',
  'a paragraph before a header with no pipe': 'testo\na\n:-:\n| 1 |\n',
  'a paragraph with a pipe before the header row':
    'x | y\n| a | b |\n| --- | --- |\n| 1 | 2 |\n',
  'a delimiter row twice': '| a | b |\n| --- | --- |\n| --- | --- |\n| 1 | 2 |\n',
  'a header with no pipe': 'a\n:-:\n| 1 |\n',
  'a delimiter row with two pipes together': '| a | b |\n| --- || --- |\n| 1 | 2 |\n',
  'a header that is one pipe': '|\n| - |\n| 1 |\n',
  'a header row of empty cells': '| | |\n| - | - |\n| 1 | 2 |\n',
  'an empty table': '| a | b |\n| --- | --- |\n',
  'a table at the end of the note': '| a | b |\n| --- | --- |\n| 1 | 2 |',
  'two tables in a row': '| a |\n| - |\n| 1 |\n\n| b |\n| - |\n| 2 |\n',
  'formulas and links in cells': '| $a$ | [x](https://e.test/a) |\n| --- | --- |\n| **b** | @7d101690 |\n',
}

const views: EditorView[] = []
afterEach(() => {
  while (views.length) views.pop()?.destroy()
})

function open(src: string): EditorView {
  const view = new EditorView({
    state: EditorState.create({
      doc: src,
      extensions: markdownSourceExtensions({ src, mode: 'visual', onChange: () => {} }),
    }),
  })
  views.push(view)
  forceParsing(view, src.length, 5_000)
  return view
}

function tablesIn(view: EditorView): Table[] {
  return gridsOf(view.state).map((g) => ({
    from: g.from,
    to: g.to,
    rows: [g.header, ...g.body].map((r) =>
      r.cells.map((c) => view.state.sliceDoc(c.from, c.to).trim()),
    ),
  }))
}

type Node = {
  type: string
  children?: Node[]
  position?: { start: { offset?: number }; end: { offset?: number } }
}

/** The tables at the top level of the reader's document. One in a quote or in
 *  a list item is drawn by the read view and is no grid (ADR-0098). */
function readerTables(src: string): Table[] {
  let root: Node = { type: 'root' }
  // A copy taken before the other transforms, so the tree is the one the parser
  // built: a node one of them makes of a reference has no position.
  const capture = () => (tree: Node) => {
    root = structuredClone(tree)
  }
  renderToStaticMarkup(
    createElement(Markdown, { remarkPlugins: [capture, ...readViewRemarkPlugins] }, src),
  )
  const at = (n: Node, end: 'start' | 'end') => n.position?.[end].offset ?? -1
  return (root.children ?? [])
    .filter((n) => n.type === 'table')
    .map((t) => ({
      from: at(t, 'start'),
      to: at(t, 'end'),
      rows: (t.children ?? []).map((r) =>
        (r.children ?? []).map((c) => {
          const kids = c.children ?? []
          return kids.length ? src.slice(at(kids[0], 'start'), at(kids[kids.length - 1], 'end')) : ''
        }),
      ),
    }))
}

describe('the editor and the read view agree on the tables of a note', () => {
  it('is looking at tables on both sides', () => {
    expect(Object.keys(fixtures).length).toBeGreaterThan(10)
    const withTables = Object.values(fixtures).filter((src) => readerTables(src).length)
    expect(withTables.length).toBeGreaterThan(1)
  })

  for (const [path, src] of Object.entries(fixtures)) {
    it(`fixture ${path.split('/').pop()}`, () => {
      expect(tablesIn(open(src))).toEqual(readerTables(src))
    })
  }
  for (const [name, src] of Object.entries(CASES)) {
    it(name, () => {
      expect(tablesIn(open(src))).toEqual(readerTables(src))
    })
  }
})

// The grid's promise: an edit in a cell changes that cell and nothing else.
// Every keystroke below is made at every offset of every cell of every table,
// and what is read back is what the READER makes of the text saved: the bytes
// around the cell are the ones that were there, every other cell holds what it
// held, and no row has gained or lost one. A keystroke the guard refuses
// changes nothing, which is also right.
describe('an edit in a cell changes that cell and nothing else', () => {
  const EDITS: Record<string, (at: number, end: number) => ChangeSpec | null> = {
    'a letter': (at) => ({ from: at, insert: 'X' }),
    'a pipe': (at) => ({ from: at, insert: '|' }),
    'a backslash': (at) => ({ from: at, insert: '\\' }),
    'a pasted line break and pipes': (at) => ({ from: at, insert: 'x\n|y\\|' }),
    'a deletion': (at, end) => (at < end ? { from: at, to: at + 1 } : null),
    'the deletion of the rest': (at, end) => (at < end ? { from: at, to: end } : null),
  }

  // Each table on its own: what is around it is not what an edit in it reads.
  const sources = [
    ...Object.entries(fixtures).map(([p, src]) => [p.split('/').pop() ?? p, src] as const),
    ...Object.entries(CASES),
  ].flatMap(([name, src]) =>
    readerTables(src).map((t, i) => [`${name}, table ${i + 1}`, src.slice(t.from, t.to)] as const),
  )

  it('has tables to edit', () => {
    expect(sources.length).toBeGreaterThan(20)
  })

  for (const [name, src] of sources) {
    it(name, () => {
      // Parsed once, in a view; each edit is a transaction of that state.
      const { state } = open(src)
      const [grid] = gridsOf(state)
      const [before] = readerTables(src)
      const wrong: string[] = []
      ;[grid.header, ...grid.body].forEach((row, r) => {
        row.cells.forEach((cell, c) => {
          const others = (rows: string[][]) =>
            JSON.stringify(rows.map((cells, i) => cells.map((x, j) => (i === r && j === c ? '' : x))))
          for (const [edit, make] of Object.entries(EDITS)) {
            for (let at = cell.from; at <= cell.to; at += 1) {
              const changes = make(at, cell.to)
              if (!changes) continue
              const out = state.update({ changes, userEvent: 'input.type' }).newDoc.toString()
              const kept =
                out.startsWith(src.slice(0, cell.from)) &&
                out.endsWith(src.slice(cell.to)) &&
                others(readerTables(out)[0]?.rows ?? []) === others(before.rows)
              if (!kept) wrong.push(`${edit} at ${at}: ${JSON.stringify(out)}`)
            }
          }
        })
      })
      expect(wrong).toEqual([])
    })
  }
})
