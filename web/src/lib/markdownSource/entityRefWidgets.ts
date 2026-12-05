import { StateEffect, type EditorState, type Extension, type Range } from '@codemirror/state'
import {
  Decoration,
  type DecorationSet,
  EditorView,
  ViewPlugin,
  type ViewUpdate,
} from '@codemirror/view'
import { findHandleRefs } from '../prefixLookup'
import { cachedTarget, loadDirectories, type RefKind } from '../entityTargets'
import { chipHitsOf, chipVersionOf, inProse } from './entityChips'
import { EntityRefWidget } from './widgets'

// The visual editor draws a resolved reference as the one chip (EntityRef,
// task dd291bc6) in place of its source. The source-mode layer
// (entityChips.ts) still finds the references, warms the lookup cache and
// styles the source; this layer only decides, per reference, whether the
// chip stands in for it.
//
// A reference becomes a chip when it is KNOWN to name something. One that is
// still being asked, or that names nothing, stays its source -- styled as
// pending or broken by the layer underneath -- because it is text the writer
// may be in the middle of typing, and an atomic chip over half a code would
// swallow the next Backspace.
//
// The chip is atomic. Its source comes back when a selection is made across
// it, or when the caret is strictly inside it. A caret merely touching its
// edge does not reveal it, unlike every other inline construct (reveal.ts):
// that is what lets the caret step over a chip as one character, and it is
// the only exception to the shared rule, written here where it applies.

type RefHit = { from: number; to: number; code: string; kind: RefKind | null; quiet: boolean }

const directoriesReady = StateEffect.define<null>()

function handleHits(state: EditorState): RefHit[] {
  const out: RefHit[] = []
  // `iterLines` with a running offset, not `doc.line(i)`: the latter walks
  // the rope from the root for every line, which on a 100k-line body is most
  // of the cost of a keystroke.
  let pos = 0
  for (const text of state.doc.iterLines()) {
    if (text.includes('@')) {
      for (const r of findHandleRefs(text)) {
        const from = pos + r.start
        if (!inProse(state, from)) continue
        out.push({ from, to: pos + r.end, code: r.handle, kind: 'user', quiet: !r.typed })
      }
    }
    pos += text.length + 1
  }
  return out
}

function allHits(state: EditorState): RefHit[] {
  const chips = (chipHitsOf(state) ?? []).map((h) => ({
    from: h.from,
    to: h.to,
    code: h.prefix,
    kind: h.kind as RefKind | null,
    quiet: false,
  }))
  return [...chips, ...handleHits(state)].sort((a, b) => a.from - b.from)
}

/** Whether the selection opens a reference's source: a selection across it,
 *  or a caret strictly inside it. */
function opened(state: EditorState, from: number, to: number): boolean {
  return state.selection.ranges.some((r) =>
    r.empty ? r.from > from && r.from < to : r.from < to && r.to > from,
  )
}

const broken = Decoration.mark({ class: 'md-ref--unresolved' })

type Built = { deco: DecorationSet; atomic: DecorationSet }

function build(state: EditorState, hits: RefHit[]): Built {
  const out: Range<Decoration>[] = []
  const chips: Range<Decoration>[] = []
  let last = -1
  for (const h of hits) {
    if (h.from < last) continue
    const target = cachedTarget(h.code, h.kind)
    if (target === null && !h.quiet && (h.kind === 'user' || h.kind === 'tag')) {
      // A typed person or tag that names nobody: the layer underneath only
      // knows tasks and notes, so the broken look is given here.
      out.push(broken.range(h.from, h.to))
      last = h.to
      continue
    }
    if (!target || opened(state, h.from, h.to)) continue
    const written = state.doc.sliceString(h.from, h.to)
    const chip = Decoration.replace({
      widget: new EntityRefWidget(h.code, h.kind, written),
    }).range(h.from, h.to)
    out.push(chip)
    chips.push(chip)
    last = h.to
  }
  // Only the chips are atomic: a broken reference is text being written.
  return { deco: Decoration.set(out, true), atomic: Decoration.set(chips, true) }
}

const refLayer = ViewPlugin.fromClass(
  class {
    deco: DecorationSet
    atomic: DecorationSet
    private hits: RefHit[]
    private asked = false
    private readonly view: EditorView

    constructor(view: EditorView) {
      this.view = view
      this.hits = allHits(view.state)
      ;({ deco: this.deco, atomic: this.atomic } = build(view.state, this.hits))
      this.askDirectories()
    }

    update(u: ViewUpdate) {
      const chipsMoved = chipVersionOf(u.state) !== chipVersionOf(u.startState)
      const listsArrived = u.transactions.some((tr) => tr.effects.some((e) => e.is(directoriesReady)))
      if (u.docChanged || chipsMoved) this.hits = allHits(u.state)
      if (u.docChanged || chipsMoved || u.selectionSet || listsArrived) {
        ;({ deco: this.deco, atomic: this.atomic } = build(u.state, this.hits))
      }
      if (u.docChanged) this.askDirectories()
    }

    /** People and tags resolve against the workspace's directories: fetch
     *  them once, and only for a document that names one. */
    private askDirectories() {
      if (this.asked || !this.hits.some((h) => h.kind === 'user' || h.kind === 'tag')) return
      this.asked = true
      void loadDirectories().then(() => {
        try {
          this.view.dispatch({ effects: directoriesReady.of(null) })
        } catch {
          // The editor was destroyed meanwhile.
        }
      })
    }
  },
  { decorations: (v) => v.deco },
)

/** The visual editor's chips. Installed by the visual presentation only: in
 *  source mode every character stays where the author put it. */
export function entityRefWidgets(): Extension {
  return [
    refLayer,
    EditorView.atomicRanges.of((view) => view.plugin(refLayer)?.atomic ?? Decoration.none),
  ]
}
