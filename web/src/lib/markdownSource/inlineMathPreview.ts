import { syntaxTree } from '@codemirror/language'
import { StateField, type EditorState, type Extension, type Range } from '@codemirror/state'
import { Decoration, type DecorationSet, EditorView } from '@codemirror/view'
import { inlineMathSpans } from './inlineMath'
import { overlaps, revealedRanges } from './reveal'
import { MathWidget } from './widgets'

// Inline maths, typeset in place: every span `inlineMathSpans` returns, except
// the one the selection touches, which shows its TeX (the reveal rule shared
// with the other layers).
//
// A StateField rather than a decoration in the live-preview ViewPlugin, for
// the reason the block layer is one: a formula may wrap across a line break
// (`$a +\nb$` in a paragraph is one formula in the read view), and CodeMirror
// refuses a replace decoration spanning a line break from a plugin. Drawing
// the single-line formulas in the plugin and the wrapped ones here would be
// two drawing sites for one construct; all of them are drawn here.
//
// Cost, and what bounds it: the field rebuilds on every document change, every
// selection change, and every step of the background parse (the syntax tree
// changes identity), walking the whole tree once. The block layer already
// rescans the whole document on the first two. On cbed9225's largest part
// (about 8 kB, 140 formulas) a rebuild is a tree walk of the same order as
// that rescan.

function build(state: EditorState): DecorationSet {
  const revealed = revealedRanges(state)
  const out: Range<Decoration>[] = []
  for (const f of inlineMathSpans(state)) {
    if (overlaps(revealed, f.from, f.to)) continue
    out.push(
      Decoration.replace({ widget: new MathWidget(f.tex, true, false) }).range(f.from, f.to),
    )
  }
  return Decoration.set(out, true)
}

const inlineMathField = StateField.define<DecorationSet>({
  create: (state) => build(state),
  update(deco, tr) {
    const treeMoved = syntaxTree(tr.state) !== syntaxTree(tr.startState)
    if (!tr.docChanged && !tr.selection && !treeMoved) return deco
    return build(tr.state)
  },
  provide: (f) => EditorView.decorations.from(f),
})

/** The inline-maths preview layer. Presentational: it never dispatches a
 *  document change. */
export function inlineMathPreview(): Extension {
  return inlineMathField
}
