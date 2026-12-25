import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'
import { EditorSelection, EditorState } from '@codemirror/state'
import { EditorView, runScopeHandlers } from '@codemirror/view'
import { forceParsing, syntaxTree } from '@codemirror/language'
import { undo } from '@codemirror/commands'
import { markdownSourceExtensions } from './extensions'
import { setMarkdownMode, type MarkdownMode } from './mode'
import { addColumnAfter, nextCell } from './tableCommands'
import { cellText, gridsOf } from './tableGrid'

// The table of the visual view is a grid you write in (task 93e55255): its
// lines stay in the editor, drawn as columns, and a keystroke changes one
// cell and nothing else. Every test reads the DOCUMENT back, because the
// promise is about bytes: the rows nobody touched keep theirs, padding and
// trailing spaces included.

const views: EditorView[] = []

// jsdom has no layout and no `Range.getClientRects`, which CodeMirror's
// `coordsAtPos` calls: Up and Down ask it whether the caret is on the first or
// the last line of a wrapped cell. An empty list is what a browser returns for
// a range with nothing laid out, and it makes every cell one line tall here.
const hadRangeRects = 'getClientRects' in Range.prototype
beforeAll(() => {
  if (!hadRangeRects) {
    Range.prototype.getClientRects = () => document.createElement('i').getClientRects()
  }
})
afterAll(() => {
  if (!hadRangeRects) delete (Range.prototype as { getClientRects?: unknown }).getClientRects
})

function open(src: string, mode: MarkdownMode = 'visual'): EditorView {
  const view = new EditorView({
    state: EditorState.create({
      doc: src,
      extensions: markdownSourceExtensions({ src, mode, onChange: () => {} }),
    }),
    parent: document.body,
  })
  forceParsing(view, src.length, 5_000)
  views.push(view)
  return view
}

afterEach(() => {
  while (views.length) views.pop()?.destroy()
})

/** What a person typing does: a change with a user event, through the
 *  transaction filters. */
function type(view: EditorView, from: number, to: number, insert: string, event = 'input.type') {
  view.dispatch({
    changes: { from, to, insert },
    selection: { anchor: from + insert.length },
    userEvent: event,
  })
}

function key(view: EditorView, name: string): boolean {
  return runScopeHandlers(view, new KeyboardEvent('keydown', { key: name }), 'editor')
}

function rowTexts(view: EditorView): string[] {
  return Array.from(view.contentDOM.querySelectorAll('.cm-md-trow')).map(
    (el) => el.textContent ?? '',
  )
}

const TABLE = 'prima\n\n| a | b |\n| :-- | --: |\n| 1 | 2 |\n| 3 | 4 |\n\ndopo\n'

describe('the grid is drawn over the table lines', () => {
  it('draws rows and cells, folds the delimiter row and keeps the document', () => {
    const view = open(TABLE)
    view.dispatch({ selection: { anchor: TABLE.indexOf('1') } })
    expect(view.state.sliceDoc()).toBe(TABLE)
    // The caret is IN the table, and it is still a grid: no source comes back.
    expect(rowTexts(view)).toEqual([' a  b ', ' 1  2 ', ' 3  4 '])
    expect(view.contentDOM.textContent).not.toContain(':--')
    expect(view.contentDOM.querySelectorAll('.cm-md-trow--head')).toHaveLength(1)
    const cells = Array.from(view.contentDOM.querySelectorAll<HTMLElement>('.cm-md-tcell'))
    expect(cells).toHaveLength(6)
    expect(cells[0].classList.contains('cm-md-th')).toBe(true)
    expect(cells[0].style.textAlign).toBe('left')
    expect(cells[1].style.textAlign).toBe('right')
  })

  it('reads an escaped pipe as a pipe, and shows its escape at the caret', () => {
    const src = '| a |\n|---|\n| uno \\| due |\n\nfine\n'
    const view = open(src)
    view.dispatch({ selection: { anchor: src.length } })
    expect(rowTexts(view)[1]).toBe(' uno | due ')
    view.dispatch({ selection: { anchor: src.indexOf('\\|') + 1 } })
    expect(rowTexts(view)[1]).toBe(' uno \\| due ')
    expect(view.state.sliceDoc()).toBe(src)
  })

  it('leaves the inline layers to draw what is in a cell', async () => {
    const src = '| a | b |\n|---|---|\n| **forte** | $x^2$ |\n| <script>x</script> | c |\n\nfine\n'
    const view = open(src)
    view.dispatch({ selection: { anchor: src.length } })
    await vi.waitFor(() => {
      expect(view.contentDOM.querySelector('.cm-md-tcell .katex')).not.toBeNull()
    })
    const rows = rowTexts(view)
    expect(rows[1]).toContain('forte')
    expect(rows[1]).not.toContain('**')
    // The editor never renders HTML: a script in a cell is its text.
    expect(view.contentDOM.querySelector('script')).toBeNull()
    expect(rows[2]).toContain('<script>x</script>')
  })
})

describe('a keystroke changes one cell and nothing else', () => {
  it('writes into the cell under the caret only', () => {
    const view = open(TABLE)
    const at = TABLE.indexOf('1 |') + 1
    type(view, at, at, '0')
    expect(view.state.sliceDoc()).toBe(TABLE.replace('| 1 | 2 |', '| 10 | 2 |'))
  })

  it('never re-aligns: misaligned columns and trailing spaces stay as they were', () => {
    // The defect of Obsidian's table editor: re-padding the columns on an
    // edit, which has deleted text of other rows.
    const src = '| a |  bb   |\n|:-|---:|\n|  1|2 |   \n| lungo testo | x|\t\n\nfine\n'
    const view = open(src)
    const at = src.indexOf('1|')
    type(view, at + 1, at + 1, 'nuovo')
    const out = view.state.sliceDoc()
    expect(out).toBe(src.replace('|  1|', '|  1nuovo|'))
    const before = src.split('\n')
    const after = out.split('\n')
    expect(after.filter((l, i) => l !== before[i])).toEqual(['|  1nuovo|2 |   '])
  })

  it('makes a typed pipe into an escaped one, and a pasted line break into a space', () => {
    const view = open(TABLE)
    const at = TABLE.indexOf('1 |') + 1
    type(view, at, at, '|')
    expect(view.state.sliceDoc()).toContain('| 1\\| | 2 |')
    const at2 = view.state.sliceDoc().indexOf('3 |') + 1
    type(view, at2, at2, 'x\ny|z', 'input.paste')
    expect(view.state.sliceDoc()).toContain('| 3x y\\|z | 4 |')
    // The table still has its two columns in every row.
    for (const row of gridsOf(view.state)[0].body) expect(row.cells).toHaveLength(2)
  })

  it('leaves a pipe its author escaped by hand alone', () => {
    expect(cellText('|', '\\')).toBe('|')
    expect(cellText('a|b', '')).toBe('a\\|b')
    // Two backslashes are one, written: the pipe after them is not escaped.
    expect(cellText('|', '\\\\')).toBe('\\|')
  })

  it('writes what is typed as it is typed where no grid is drawn', () => {
    // Seen failing: each was taken for a table by the look of its lines, and
    // the pipe was saved as `\\|`.
    for (const src of [
      'costs a | b\n---\n\nfine\n',
      '| a | b |\n| --- | --- | --- |\n\nfine\n',
      '<div>\n| a | b |\n| --- | --- |\n</div>\n',
      '- | a | b |\n  | --- | --- |\n',
    ]) {
      const view = open(src)
      // Counted before the keystroke: the pipe itself may complete a table, as
      // it does for the header that was a column short of its delimiter row.
      const drawn = view.contentDOM.querySelectorAll('.cm-md-trow').length
      const at = src.indexOf('b')
      type(view, at, at, '|')
      expect(view.state.sliceDoc()).toBe(src.slice(0, at) + '|' + src.slice(at))
      expect(drawn).toBe(0)
    }
  })

  // Seen failing with the tables read from the tree alone: a parse that ran
  // out of time left the note with no table for the length of a keystroke, and
  // the next pipe split the row. Found by a run on a loaded machine.
  it('guards the table and draws it while the parser has no time to read it', () => {
    const src = TABLE + '\n| c |\n| --- |\n| 5 |\n'
    const view = open(src)
    // Each look at the clock is a second later than the last.
    let clock = Date.now()
    const now = vi.spyOn(Date, 'now').mockImplementation(() => (clock += 1000))
    try {
      const at = src.indexOf('1 |') + 1
      type(view, at, at, '|')
      expect(syntaxTree(view.state).length).toBeLessThan(view.state.doc.length)
      type(view, at + 2, at + 2, '|')
      type(view, at + 4, at + 4, 'x\ny', 'input.paste')
      expect(key(view, 'Enter')).toBe(true)
      const doc = view.state.sliceDoc()
      expect(doc).toBe(src.replace('| 1 | 2 |', '| 1\\|\\|x y | 2 |'))
      expect(rowTexts(view)).toHaveLength(5)
      // The one below, which no edit touched, has moved with the text.
      const five = doc.indexOf('5')
      type(view, five, five, '|')
      expect(view.state.sliceDoc()).toBe(doc.replace('| 5 |', '| \\|5 |'))
    } finally {
      now.mockRestore()
    }
    forceParsing(view, view.state.doc.length, 5_000)
    expect(rowTexts(view)).toHaveLength(5)
  })

  it('keeps a cell apart from the next one when a backslash ends it', () => {
    const src = '|a|b|\n|---|---|\n|1|2|\n'
    const view = open(src)
    const at = src.indexOf('1') + 1
    type(view, at, at, '\\')
    expect(view.state.sliceDoc()).toBe(src.replace('|1|', '|1\\ |'))
    // The caret is right after it, so a pipe typed next is the escaped one.
    expect(view.state.selection.main.head).toBe(at + 1)
    type(view, at + 1, at + 1, '|')
    expect(view.state.sliceDoc()).toBe(src.replace('|1|', '|1\\| |'))
  })

  it('refuses to take the backslash off an escaped pipe', () => {
    const src = '| a | b |\n| --- | --- |\n| x\\|y | 2 |\n'
    const view = open(src)
    const at = src.indexOf('\\')
    type(view, at, at + 1, '', 'delete.backward')
    expect(view.state.sliceDoc()).toBe(src)
    // Nor escapes that backslash, which would free the pipe as well.
    type(view, at, at, '\\')
    expect(view.state.sliceDoc()).toBe(src)
  })

  it('keeps an emptied cell of a row written without outer pipes', () => {
    // Seen failing: the row lost the cell, and what was typed next went into
    // the one beside it.
    const src = 'a | b\n--- | ---\n1 | 2\n'
    const view = open(src)
    const two = src.indexOf('2')
    type(view, two, two + 1, '', 'delete.backward')
    type(view, view.state.selection.main.head, view.state.selection.main.head, '9')
    expect(view.state.sliceDoc()).toBe('a | b\n--- | ---\n1 | 9 |\n')
    const one = src.indexOf('1')
    type(view, one, one + 1, '', 'delete.backward')
    type(view, view.state.selection.main.head, view.state.selection.main.head, '7')
    expect(view.state.sliceDoc()).toBe('a | b\n--- | ---\n|7 | 9 |\n')
  })

  it('refuses to delete a pipe, a row break or the delimiter row', () => {
    const view = open(TABLE)
    const pipe = TABLE.indexOf('| 1') // the leading pipe of a body row
    type(view, pipe, pipe + 1, '', 'delete.backward')
    const rowBreak = TABLE.indexOf('\n| 3')
    type(view, rowBreak, rowBreak + 1, '', 'delete.backward')
    const delim = TABLE.indexOf('| :--')
    type(view, delim, delim + 4, '', 'delete.forward')
    // Across two cells, a selection typed over.
    const a = TABLE.indexOf('1 |')
    type(view, a, a + 5, 'z')
    expect(view.state.sliceDoc()).toBe(TABLE)
  })

  it('refuses to join the table to the lines around it', () => {
    const view = open(TABLE)
    const before = TABLE.indexOf('| a') - 1
    type(view, before, before + 1, '', 'delete.backward')
    const after = TABLE.indexOf('| 3 | 4 |') + '| 3 | 4 |'.length
    type(view, after, after + 1, '', 'delete.forward')
    expect(view.state.sliceDoc()).toBe(TABLE)
  })

  it('puts what is typed before or after a row into its first or last cell', () => {
    const view = open(TABLE)
    const end = TABLE.indexOf('| 1 | 2 |') + '| 1 | 2 |'.length
    type(view, end, end, '!')
    expect(view.state.sliceDoc()).toContain('| 1 | 2! |')
    expect(view.state.selection.main.head).toBe(TABLE.indexOf('2 |') + 2)
    const start = view.state.sliceDoc().indexOf('| 3')
    type(view, start, start, '>')
    expect(view.state.sliceDoc()).toContain('| >3 | 4 |')
    for (const row of gridsOf(view.state)[0].body) expect(row.cells).toHaveLength(2)
  })

  it('lets undo, programmatic changes and the table commands through', () => {
    const view = open(TABLE)
    const at = TABLE.indexOf('1 |') + 1
    type(view, at, at, '|')
    undo(view)
    expect(view.state.sliceDoc()).toBe(TABLE)
    // An external update of the body has no user event.
    const pipe = TABLE.indexOf('| 1')
    view.dispatch({ changes: { from: pipe, to: pipe + 1 } })
    expect(view.state.sliceDoc()).toBe(TABLE.replace('| 1 | 2 |', ' 1 | 2 |'))
    view.dispatch({ changes: { from: pipe, insert: '|' } })
    view.dispatch({ selection: { anchor: TABLE.indexOf('2 |') } })
    expect(addColumnAfter(view)).toBe(true)
    expect(view.state.sliceDoc()).toContain('| :-- | --: | --- |')
  })

  it('has no guard in the source view, where a table is text', () => {
    const view = open(TABLE, 'source')
    const at = TABLE.indexOf('1 |') + 1
    type(view, at, at, '|')
    expect(view.state.sliceDoc()).toContain('| 1| | 2 |')
    setMarkdownMode(view, 'visual')
    const at2 = view.state.sliceDoc().indexOf('3 |') + 1
    type(view, at2, at2, '|')
    expect(view.state.sliceDoc()).toContain('| 3\\| | 4 |')
  })
})

describe('a selection past one cell shows the source', () => {
  it('a select-all shows the whole table, and a cell selection keeps the grid', () => {
    const view = open(TABLE)
    view.dispatch({ selection: EditorSelection.range(0, TABLE.length) })
    const text = Array.from(view.contentDOM.querySelectorAll('.cm-line')).map((el) => el.textContent)
    expect(text.join('\n')).toBe(TABLE)
    expect(view.contentDOM.querySelectorAll('.cm-md-trow')).toHaveLength(0)
    const one = TABLE.indexOf('| 3 |') + 2
    view.dispatch({ selection: EditorSelection.range(one, one + 1) })
    expect(rowTexts(view)).toHaveLength(3)
  })

  it('a selection from a cell to the paragraph after deletes what it covers', () => {
    const view = open(TABLE)
    const from = TABLE.indexOf('3 |')
    const to = TABLE.indexOf('dopo') + 2
    view.dispatch({ selection: EditorSelection.range(from, to) })
    type(view, from, to, '', 'delete.selection')
    expect(view.state.sliceDoc()).toBe(TABLE.slice(0, from) + TABLE.slice(to))
  })
})

describe('moving in the grid', () => {
  it('Tab and Shift-Tab go across cells, Enter and the arrows down and up a column', () => {
    const view = open(TABLE)
    view.dispatch({ selection: { anchor: TABLE.indexOf('a |') } })
    expect(nextCell(view)).toBe(true)
    expect(view.state.sliceDoc(view.state.selection.main.from, view.state.selection.main.to)).toBe('b')
    view.dispatch({ selection: { anchor: TABLE.indexOf('b |') } })
    expect(key(view, 'Enter')).toBe(true)
    expect(view.state.selection.main.head).toBe(TABLE.indexOf('2 |'))
    expect(key(view, 'ArrowDown')).toBe(true)
    expect(view.state.selection.main.head).toBe(TABLE.indexOf('4 |'))
    expect(key(view, 'ArrowUp')).toBe(true)
    expect(view.state.selection.main.head).toBe(TABLE.indexOf('2 |'))
    expect(view.state.sliceDoc()).toBe(TABLE)
  })

  it('Enter in the last row adds a row and goes into it', () => {
    const view = open(TABLE)
    view.dispatch({ selection: { anchor: TABLE.indexOf('4 |') } })
    expect(key(view, 'Enter')).toBe(true)
    const doc = view.state.sliceDoc()
    expect(doc).toContain('| 3 | 4 |\n|  |  |\n')
    const g = gridsOf(view.state)[0]
    expect(g.body).toHaveLength(3)
    const last = g.body[2]
    expect(view.state.selection.main.head).toBeGreaterThanOrEqual(last.cells[1].from)
    expect(view.state.selection.main.head).toBeLessThanOrEqual(last.cells[1].to)
  })

  it('down from the last row of a table that ends the note opens a paragraph after it', () => {
    const src = '| a |\n|---|\n| 1 |'
    const view = open(src)
    view.dispatch({ selection: { anchor: src.indexOf('1') } })
    expect(key(view, 'ArrowDown')).toBe(true)
    expect(view.state.sliceDoc()).toBe(src + '\n\n')
    expect(view.state.selection.main.head).toBe(src.length + 2)
    type(view, src.length + 2, src.length + 2, 'dopo')
    expect(view.state.sliceDoc()).toBe(src + '\n\ndopo')
  })
})

describe('a link in a cell', () => {
  it('opens on a press, and the table stays a grid', () => {
    const src = '| a |\n|---|\n| [sito](https://example.test/x) |\n\nfine\n'
    const view = open(src)
    view.dispatch({ selection: { anchor: src.length } })
    const label = view.contentDOM.querySelector('.cm-md-tcell .cm-md-linklabel') as HTMLElement
    expect(label).not.toBeNull()
    const open_ = vi.spyOn(window, 'open').mockReturnValue(null)
    const ev = new MouseEvent('mousedown', { bubbles: true, cancelable: true, button: 0 })
    label.dispatchEvent(ev)
    expect(open_).toHaveBeenCalledWith('https://example.test/x', '_blank', 'noopener,noreferrer')
    expect(ev.defaultPrevented).toBe(true)
    expect(view.state.sliceDoc()).toBe(src)
    expect(rowTexts(view)).toHaveLength(2)
    open_.mockRestore()
  })
})

// The columns line up because every row of a table carries the same grid
// template and each cell and rule is placed in its track by number. jsdom
// lays nothing out, so these assert the template and the placement; the
// geometry the browser draws is measured by e2e/table-grid.spec.ts.
describe('every row of a table is laid out on one column template', () => {
  const LONG = 'x'.repeat(300)
  const SRC = `| a | bb |\n|---|---|\n| ${LONG} | c |\n| d |\n\nfine\n`

  function trackOf(el: Element): string {
    return (el as HTMLElement).style.gridColumn
  }

  it('writes the same template on every row, a share per column capped at 40', () => {
    const view = open(SRC)
    view.dispatch({ selection: { anchor: SRC.length } })
    const rows = Array.from(view.contentDOM.querySelectorAll<HTMLElement>('.cm-md-trow'))
    expect(rows).toHaveLength(3)
    const templates = rows.map((r) => r.style.gridTemplateColumns)
    expect(new Set(templates).size).toBe(1)
    expect(templates[0]).toBe('1px minmax(0,40fr) 1px minmax(0,3fr) 1px')
  })

  it('puts each cell and each rule in its own track, a short row included', () => {
    const view = open(SRC)
    view.dispatch({ selection: { anchor: SRC.length } })
    const rows = Array.from(view.contentDOM.querySelectorAll('.cm-md-trow'))
    const cells = rows.map((r) => Array.from(r.querySelectorAll('.cm-md-tcell')).map(trackOf))
    expect(cells).toEqual([['2', '4'], ['2', '4'], ['2']])
    const rules = rows.map((r) => Array.from(r.querySelectorAll('.cm-md-tsep')).map(trackOf))
    expect(rules).toEqual([['1', '3', '5'], ['1', '3', '5'], ['1', '3']])
  })

  it('keeps the column of a cell with no characters at all', () => {
    const src = '| a | b | c |\n|---|---|---|\n| 1 || 3 |\n\nfine\n'
    const view = open(src)
    view.dispatch({ selection: { anchor: src.length } })
    const row = view.contentDOM.querySelectorAll('.cm-md-trow')[1]
    expect(Array.from(row.querySelectorAll('.cm-md-tcell')).map(trackOf)).toEqual(['2', '4', '6'])
    expect(view.state.sliceDoc()).toBe(src)
  })
})

describe('cutting a row', () => {
  it('honours escapes and optional outer pipes', () => {
    const src = '| a | b \\| c |\na | b\n  | a |  \n'.split('\n')
    const view = open(`${src[0]}\n| --- | --- |\n${src[1]}\n${src[2]}\n`)
    const [g] = gridsOf(view.state)
    const cells = (r: number) =>
      [g.header, ...g.body][r].cells.map((c) => view.state.sliceDoc(c.from, c.to))
    expect(cells(0)).toEqual([' a ', ' b \\| c '])
    expect(cells(1)).toEqual(['a ', ' b'])
    expect(cells(2)).toEqual([' a '])
  })
})

describe('selection still works across the grid', () => {
  it('a selection inside one cell can be typed over', () => {
    const view = open(TABLE)
    const a = TABLE.indexOf('| 3 |') + 2
    view.dispatch({ selection: EditorSelection.range(a, a + 1) })
    type(view, a, a + 1, 'tre')
    expect(view.state.sliceDoc()).toBe(TABLE.replace('| 3 | 4 |', '| tre | 4 |'))
  })
})
