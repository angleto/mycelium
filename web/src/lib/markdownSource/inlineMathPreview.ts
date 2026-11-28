import { syntaxTree } from '@codemirror/language'
import { StateField, type ChangeSet, type EditorState, type Extension, type Range } from '@codemirror/state'
import {
  Decoration,
  type DecorationSet,
  EditorView,
  ViewPlugin,
  type ViewUpdate,
} from '@codemirror/view'
import type { Tree } from '@lezer/common'
import { blocksOf, scannedBlocks, type ScannedBlock } from './blockScan'
import { inlineMathSpans, type InlineMathSpan } from './inlineMath'
import { overlaps, revealedRanges } from './reveal'
import { MathWidget } from './widgets'

// Inline maths, typeset in place: every span `inlineMathSpans` returns, except
// the one the selection touches, which shows its TeX (the reveal rule shared
// with the other layers).
//
// Which spans are formulas is decided once, in a StateField that caches the
// list. Drawing them goes through two channels, and the split is imposed by
// CodeMirror, not chosen:
// - a formula that wraps a line break (`$a +\nb$` is one formula in the read
//   view) can only be replaced from a StateField: CodeMirror refuses a
//   replace decoration spanning a line break from a plugin. These are rare,
//   and the field draws them.
// - every other formula is drawn by a ViewPlugin, over the visible ranges
//   only. Drawing them all from the field was measured to cost every update
//   of the view, even an empty one, about 15 ms on a 2 MB note (25 000
//   replace decorations), against 0.8 ms without this layer.
//
// The cached list is kept incrementally. Finding every span walks the whole
// syntax tree, so a document change recomputes only the top-level blocks that
// are not identical to a block of the old tree (changedBlocks), plus any
// display block the block layer's scanner gained or lost, and maps the rest;
// a step of the background parse does the same with nothing to map; a
// selection change touches nothing. The property test in
// inlineMathPreview.test.ts holds the cache equal to a full recomputation.

type Span = InlineMathSpan
type Extent = { from: number; to: number }

function widget(f: Span): Range<Decoration> {
  return Decoration.replace({ widget: new MathWidget(f.tex, true, false) }).range(f.from, f.to)
}

type Block = { name: string; from: number; to: number }

/** The top-level blocks of `tree`, in order. */
function topLevel(tree: Tree): Block[] {
  const out: Block[] = []
  const c = tree.cursor()
  if (c.firstChild()) {
    do out.push({ name: c.name, from: c.from, to: c.to })
    while (c.nextSibling())
  }
  return out
}

/**
 * The extents of the new tree's top-level blocks that have no identical
 * twin in the old tree (same type, same bounds after mapping, untouched by
 * the change). Inline content is parsed per block, so an identical block has
 * identical inline maths, and every other block is dirty. A local rule (the
 * blocks around the change) is not enough: inserting one `$$` re-pairs every
 * `$$` line after it, and a block far from the edit can turn into display
 * maths. The property test in inlineMathPreview.test.ts found exactly that.
 */
function changedBlocks(oldTree: Tree, newTree: Tree, map?: ChangeSet): Extent[] {
  const twin = new Set<string>()
  for (const b of topLevel(oldTree)) {
    if (map && map.touchesRange(b.from, b.to)) continue
    const from = map ? map.mapPos(b.from, 1) : b.from
    const to = map ? map.mapPos(b.to, -1) : b.to
    twin.add(`${b.name}:${from}:${to}`)
  }
  return topLevel(newTree).filter((b) => !twin.has(`${b.name}:${b.from}:${b.to}`))
}

function merge(rs: Extent[]): Extent[] {
  const out: Extent[] = []
  for (const r of [...rs].sort((x, y) => x.from - y.from)) {
    const last = out[out.length - 1]
    if (last && r.from <= last.to) last.to = Math.max(last.to, r.to)
    else out.push({ ...r })
  }
  return out
}

/** First index whose span ends at or after `pos` (spans sorted, disjoint). */
function firstEndingFrom(spans: Span[], pos: number): number {
  let lo = 0
  let hi = spans.length
  while (lo < hi) {
    const mid = (lo + hi) >> 1
    if (spans[mid].to < pos) lo = mid + 1
    else hi = mid
  }
  return lo
}

/**
 * Recompute the spans inside each dirty extent; keep the others. Returns the
 * new list and, per extent, what was recomputed there, so a caller that need
 * not map anything can patch its decorations instead of rebuilding them.
 *
 * Each extent is first widened to the top-level blocks it overlaps, and to any
 * cached span it cuts: a span is found only if it lies wholly inside the
 * range searched, so an extent covering half a paragraph (a moved display
 * block of the scanner, say) would lose the paragraph's formulas. The
 * property test in inlineMathPreview.test.ts found that case.
 */
function patchSpans(
  state: EditorState,
  spans: Span[],
  blocks: ScannedBlock[],
  dirty: Extent[],
): { spans: Span[]; patched: { extent: Extent; fresh: Span[] }[] } {
  if (!dirty.length) return { spans, patched: [] }
  // Merge first, then widen each merged extent by binary search over the
  // top-level blocks (sorted, disjoint). Widening every dirty extent by a scan
  // of all blocks was quadratic when a partial tree made every block dirty:
  // 96 s to parse an 820 kB note through, against 0.6 s without this layer.
  const top = topLevel(syntaxTree(state))
  const widened = merge(dirty).map((d) => {
    let { from, to } = d
    let lo = 0
    let hi = top.length
    while (lo < hi) {
      const mid = (lo + hi) >> 1
      if (top[mid].to < from) lo = mid + 1
      else hi = mid
    }
    for (let i = lo; i < top.length && top[i].from <= d.to; i++) {
      from = Math.min(from, top[i].from)
      to = Math.max(to, top[i].to)
    }
    return { from, to }
  })
  // Then swallow any cached span an extent cuts, so it is recomputed whole,
  // and merge again: a swallowed span can make two extents overlap.
  const final = merge(
    merge(widened).map((w) => {
      const d = { ...w }
      for (let k = firstEndingFrom(spans, d.from); k < spans.length && spans[k].from <= d.to; k++) {
        d.from = Math.min(d.from, spans[k].from)
        d.to = Math.max(d.to, spans[k].to)
      }
      return d
    }),
  )
  // One pass over the final extents, in order, building the list once:
  // splicing the array per extent was quadratic when a parse step dirtied
  // thousands of blocks (7 853 in one step on a 164 kB note, 1.5 s).
  const patched: { extent: Extent; fresh: Span[] }[] = []
  const out: Span[] = []
  let i = 0
  for (const d of final) {
    while (i < spans.length && spans[i].to < d.from) out.push(spans[i++])
    while (i < spans.length && spans[i].from <= d.to) i++
    const fresh = inlineMathSpans(state, d, blocks)
    for (const f of fresh) out.push(f)
    patched.push({ extent: d, fresh })
  }
  while (i < spans.length) out.push(spans[i++])
  return { spans: out, patched }
}


type State = {
  spans: Span[]
  blocks: ScannedBlock[]
  /** The spans that wrap a line break: the field's own to draw. */
  wrapped: Span[]
  deco: DecorationSet
}

const wraps = (state: EditorState, f: Span) => state.doc.lineAt(f.from).to < f.to

function drawWrapped(state: EditorState, wrapped: Span[]): DecorationSet {
  const revealed = revealedRanges(state)
  return Decoration.set(wrapped.filter((f) => !overlaps(revealed, f.from, f.to)).map(widget), true)
}

function withSpans(state: EditorState, spans: Span[], blocks: ScannedBlock[]): State {
  const wrapped = spans.filter((f) => wraps(state, f))
  return { spans, blocks, wrapped, deco: drawWrapped(state, wrapped) }
}

function build(state: EditorState): State {
  const blocks = blocksOf(state)
  return withSpans(state, inlineMathSpans(state, undefined, blocks), blocks)
}

const mathKey = (b: Extent) => `${b.from}:${b.to}`

const inlineMathField = StateField.define<State>({
  create: (state) => build(state),
  update(value, tr) {
    const oldTree = syntaxTree(tr.startState)
    const newTree = syntaxTree(tr.state)
    if (tr.docChanged) {
      const ch = tr.changes
      const blocks = blocksOf(tr.state)
      const dirty: Extent[] = changedBlocks(oldTree, newTree, ch)
      // A display block the scanner gained or lost changes what is excluded.
      const oldMath = value.blocks
        .filter((b) => b.kind === 'math')
        .map((b) => ({ from: ch.mapPos(b.from, -1), to: ch.mapPos(b.to, 1) }))
      const newMath = blocks.filter((b) => b.kind === 'math')
      const had = new Set(oldMath.map(mathKey))
      const has = new Set(newMath.map(mathKey))
      for (const b of newMath) if (!had.has(mathKey(b))) dirty.push(b)
      for (const b of oldMath) if (!has.has(mathKey(b))) dirty.push(b)
      const kept = value.spans
        .filter((f) => !ch.touchesRange(f.from, f.to))
        .map((f) => ({ ...f, from: ch.mapPos(f.from, 1), to: ch.mapPos(f.to, -1) }))
      return withSpans(tr.state, patchSpans(tr.state, kept, blocks, dirty).spans, blocks)
    }
    if (newTree !== oldTree) {
      const { spans, patched } = patchSpans(tr.state, value.spans, value.blocks, changedBlocks(oldTree, newTree))
      return patched.length ? withSpans(tr.state, spans, value.blocks) : value
    }
    if (!tr.selection) return value
    return { ...value, deco: drawWrapped(tr.state, value.wrapped) }
  },
  provide: (f) => EditorView.decorations.from(f, (v) => v.deco),
})

/** The single-line formulas in the visible ranges, from the cached list. */
function drawVisible(view: EditorView): DecorationSet {
  const { state } = view
  const { spans } = state.field(inlineMathField)
  const revealed = revealedRanges(state)
  const out: Range<Decoration>[] = []
  for (const r of view.visibleRanges) {
    for (let i = firstEndingFrom(spans, r.from); i < spans.length && spans[i].from <= r.to; i++) {
      const f = spans[i]
      if (wraps(state, f) || overlaps(revealed, f.from, f.to)) continue
      out.push(widget(f))
    }
  }
  return Decoration.set(out, true)
}

const inlineMathVisible = ViewPlugin.fromClass(
  class {
    decorations: DecorationSet
    constructor(view: EditorView) {
      this.decorations = drawVisible(view)
    }
    update(u: ViewUpdate) {
      const moved = u.startState.field(inlineMathField) !== u.state.field(inlineMathField)
      if (u.docChanged || u.viewportChanged || u.selectionSet || moved) this.decorations = drawVisible(u.view)
    }
  },
  { decorations: (v) => v.decorations },
)

/** What the layer holds and draws, for tests: the cached spans, and every
 *  range drawn by either channel. */
export function inlineMathLayerState(
  view: EditorView,
): { spans: Span[]; drawn: number[][] } | undefined {
  const value = view.state.field(inlineMathField, false)
  if (!value) return undefined
  const drawn: number[][] = []
  value.deco.between(0, view.state.doc.length, (from, to) => {
    drawn.push([from, to])
  })
  const plugin = view.plugin(inlineMathVisible)
  plugin?.decorations.between(0, view.state.doc.length, (from, to) => {
    drawn.push([from, to])
  })
  drawn.sort((a, b) => a[0] - b[0])
  return { spans: value.spans, drawn }
}

/** The inline-maths preview layer. Presentational: it never dispatches a
 *  document change. */
export function inlineMathPreview(): Extension {
  return [scannedBlocks, inlineMathField, inlineMathVisible]
}
