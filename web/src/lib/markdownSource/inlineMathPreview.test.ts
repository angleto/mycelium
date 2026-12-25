import { afterEach, describe, expect, it } from 'vitest'
import { EditorState } from '@codemirror/state'
import { EditorView } from '@codemirror/view'
import { forceParsing } from '@codemirror/language'
import { markdownSourceExtensions } from './extensions'
import { inlineMathSpans } from './inlineMath'
import { inlineMathLayerState } from './inlineMathPreview'
import { overlaps, revealedRanges } from './reveal'

// The layer keeps its spans across transactions and recomputes only what a
// change can have moved (see the cost note in inlineMathPreview.ts). That is
// a cache, and a cache is right only if it equals what it caches: after every
// transaction of a random edit session, the spans and the drawn ranges must be
// exactly those of a full recomputation on the same state.

const views: EditorView[] = []
afterEach(() => {
  while (views.length) views.pop()?.destroy()
})

function open(src: string): EditorView {
  const view = new EditorView({
    state: EditorState.create({ doc: src, extensions: markdownSourceExtensions({ src, onChange: () => {} }) }),
  })
  forceParsing(view, src.length, 5_000)
  views.push(view)
  return view
}

// What should be drawn: every formula the selection does not touch, the
// wrapped ones by the field wherever they are, the others by the plugin in the
// visible ranges only.
function expected(view: EditorView) {
  const { state } = view
  const spans = inlineMathSpans(state)
  const revealed = revealedRanges(state)
  const visible = (f: { from: number; to: number }) =>
    view.visibleRanges.some((r) => f.from <= r.to && f.to >= r.from)
  const drawn = spans
    .filter((f) => !overlaps(revealed, f.from, f.to))
    .filter((f) => state.doc.lineAt(f.from).to < f.to || visible(f))
    .map((f) => [f.from, f.to])
  return { spans, drawn }
}

function actual(view: EditorView) {
  const layer = inlineMathLayerState(view)
  if (!layer) throw new Error('layer not installed')
  return layer
}

// A small deterministic generator, so a failure names its seed.
function rng(seed: number) {
  let x = seed
  return () => {
    x = (x * 1103515245 + 12345) & 0x7fffffff
    return x / 0x7fffffff
  }
}

// With the pieces of an image: one whose link wraps a line break made the
// editor throw out of the dispatch (task cb1e0096).
const PIECES = [
  '$', '$$', '\n', '\n\n', '$$\n', '\n$$\n', 'x', ' ', '> ', '- ', '  ', '\t', '\\$', 'a $b$ c', '`',
  '![a](', ')', '![a](u\n)',
]
const START =
  'intro $a$ and $b +\nc$ here\n\n> quoted $q$\n> $$\n> z\n> $$\n\n- item $i$\n\n$$\nD\n$$\n\nend $e$ $$f$$\n'

describe('inline maths layer: the incremental cache equals a full recomputation', () => {
  for (const seed of [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20]) {
    it(`random edit session, seed ${seed}`, () => {
      const r = rng(seed)
      const view = open(START)
      for (let step = 0; step < 60; step++) {
        const len = view.state.doc.length
        const at = Math.floor(r() * (len + 1))
        const kind = r()
        if (kind < 0.12 && len > 0) {
          // Several ranges in one transaction, as several cursors type: the
          // walk over changed blocks must run to the LAST change.
          const n = 2 + Math.floor(r() * 3)
          const ats = [...new Set(Array.from({ length: n }, () => Math.floor(r() * (len + 1))))].sort((a, b) => a - b)
          const piece = PIECES[Math.floor(r() * PIECES.length)]
          view.dispatch({ changes: ats.map((from) => ({ from, insert: piece })) })
        } else if (kind < 0.55) {
          view.dispatch({ changes: { from: at, insert: PIECES[Math.floor(r() * PIECES.length)] } })
        } else if (kind < 0.8 && len > 0) {
          const to = Math.min(len, at + 1 + Math.floor(r() * 6))
          view.dispatch({ changes: { from: Math.min(at, to), to } })
        } else {
          view.dispatch({ selection: { anchor: Math.min(at, len) } })
        }
        forceParsing(view, view.state.doc.length, 5_000)
        const want = expected(view)
        const got = actual(view)
        expect(got.spans, `seed ${seed}, step ${step}`).toEqual(want.spans)
        expect(got.drawn, `seed ${seed}, step ${step}`).toEqual(want.drawn)
      }
    })
  }

  // A note too long to parse in one go: the first state holds a partial
  // tree, and the formulas past it appear only through the steps of the
  // background parse. Without the rebuild on those steps they stay undrawn.
  it('the background parse brings the rest of a long note in', () => {
    const para = 'some $a$ text and $b +\nc$ more\n\n> q $d$\n\n'
    const src = para.repeat(20_000)
    const view = new EditorView({
      state: EditorState.create({ doc: src, extensions: markdownSourceExtensions({ src, onChange: () => {} }) }),
    })
    views.push(view)
    const early = actual(view).spans.length
    forceParsing(view, src.length, 60_000)
    const want = expected(view)
    expect(early).toBeLessThan(want.spans.length)
    expect(actual(view).spans).toEqual(want.spans)
  })

  // Found by random session 13, kept as a fixed case so it never depends on a
  // seed: one backtick re-pairs the block scanner's $$ lines, and the display
  // block that used to exclude part of the last paragraph now covers only
  // half of it. Recomputing just that half would lose the paragraph's
  // formula; the dirty range must widen to the whole paragraph.
  it('a moved scanner block that covers half a paragraph', () => {
    const view = open("i`$a$ an\nd b +$$\n$\n$  \n\n\n\n\\$\the\n\n \n$$\n \\$uo$$\nt $q$\n> $$it  em$i$\n- \n$$\nD\n$nd $\\$$a $b$ c $$\nf$$ \n")
    view.dispatch({ changes: { from: 45, insert: '`' } })
    forceParsing(view, view.state.doc.length, 5_000)
    expect(actual(view).spans).toEqual(expected(view).spans)
  })

  // Scrolling moves the visible ranges without touching the document or the
  // selection; the formulas that come into view must be drawn.
  it('formulas scrolled into view are drawn, with no selection change', () => {
    const src = Array.from({ length: 400 }, (_, i) => `line ${i} with $x_{${i}}$ in it\n`).join('\n')
    const view = open(src)
    const far = src.indexOf('line 300 ')
    const head = view.state.selection.main.head
    view.dispatch({ effects: EditorView.scrollIntoView(far, { y: 'start' }) })
    expect(view.state.selection.main.head).toBe(head)
    expect(view.visibleRanges.some((r) => r.from <= far && far <= r.to)).toBe(true)
    const got = actual(view)
    expect(got.drawn).toEqual(expected(view).drawn)
    expect(got.drawn.some(([from]) => from > far)).toBe(true)
  })

  // Found by random session 1155: an edit shrinks a blockquote and opens a
  // $$ block that starts before the edit point. The walk over changed blocks
  // must start at the shrunk blockquote, whose formula comes back into view.
  it('a block that shrinks while a new one starts before the edit', () => {
    const view = open("  int\t\\$r a$ +\nce> $\n\n>$b$  c quo``ted $$\n$q\\$\nx$\n$$$$> $$\nz\n>x $\n\n- \n\n\n\n$\n$$\n \n$$Dx\n  $$\n$$\n\n$`\n\n$\n\n$$\n\nena $$\n\\$\n$$- \n$\\$$\n$b$ ca$$\n $    $`$f$$\n")
    view.dispatch({ changes: { from: 54, insert: '$\n$' } })
    forceParsing(view, view.state.doc.length, 5_000)
    expect(actual(view).spans).toEqual(expected(view).spans)
  })

  // Three cursors type `$` in three distant paragraphs, in one transaction.
  // Between the changes the trees realign on identical blocks, and the walk
  // over changed blocks must not stop there: past the last change only.
  it('a multi-range edit, as three cursors typing', () => {
    const para = (i: number) => `para ${i} has a x$ and y here\n\n`
    const src = Array.from({ length: 30 }, (_, i) => para(i)).join('')
    const view = open(src)
    const at = [3, 15, 27].map((i) => src.indexOf(`para ${i} `) + `para ${i} has a `.length)
    view.dispatch({ changes: at.map((from) => ({ from, insert: '$' })) })
    forceParsing(view, view.state.doc.length, 5_000)
    const want = expected(view)
    expect(want.spans.length).toBe(3)
    expect(actual(view).spans).toEqual(want.spans)
    expect(actual(view).drawn).toEqual(want.drawn)
  })

  // Widening a dirty range to whole top-level blocks is needed at both ends.
  // Each case below was found by applying one narrowing to the widening loop
  // in inlineMathPreview.ts and searching random sessions for a stale cache:
  // starting one block late loses a formula of the block the range begins in,
  // stopping one block early loses one of the block it ends in.
  it('widening must include the block the dirty range begins in', () => {
    const view = open("  $\n$$ $\n$$$\n$s\n$ d$ u\n$\ne$$a $b$ c\n$f$ w\n\n$g$\nab$ c")
    view.dispatch({ changes: { from: 12, insert: 'x' } })
    forceParsing(view, view.state.doc.length, 5_000)
    expect(actual(view).spans).toEqual(expected(view).spans)
  })

  it('widening must include the block the dirty range ends in', () => {
    const view = open("  $a$\n$$\n\nx$$\n$$\n q\n$$\nb\n$$\n\n$x\n\n\n\n\n\nr$$\nc$$$x$$\n t> u$\n\n$$\nv$\nend \n$$\n\n\n$\n")
    view.dispatch({ changes: { from: 22, insert: 'x' } })
    forceParsing(view, view.state.doc.length, 5_000)
    expect(actual(view).spans).toEqual(expected(view).spans)
  })
})
