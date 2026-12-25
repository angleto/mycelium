import type { EditorState } from '@codemirror/state'
import type { SyntaxNodeRef } from '@lezer/common'

// The one rule both preview layers obey: the CONSTRUCT the selection touches
// shows its source, and everything else stays rendered. Shared so the inline
// layer and the block layer can never disagree about what is revealed -- if
// they did, one would hide a construct's delimiters while the other left its
// source visible, and the result would be neither the source nor the
// rendering.
//
// The scope used to be the whole LINE, and that is what made the surface read
// as neither one thing nor the other: clicking anywhere in a paragraph turned
// the entire paragraph back into markup, so every `**`, every `[`, every
// `](url)` came back at once and the text jumped. Per construct, a caret in a
// bold word shows that word's `**` and leaves the rest of the line rendered.
//
// The ranges are returned unwidened; `overlaps` is inclusive at both ends, so
// a caret sitting at either edge of a construct counts as touching it. That
// matters: it is what makes the delimiters visible at exactly the moments
// their position is ambiguous (typing at a boundary, backspacing into one).

export type LineRange = { from: number; to: number }

/** The selection's own ranges. */
export function revealedRanges(state: EditorState): LineRange[] {
  return state.selection.ranges.map((r) => ({ from: r.from, to: r.to }))
}

export function overlaps(ranges: LineRange[], from: number, to: number): boolean {
  return ranges.some((r) => from <= r.to && to >= r.from)
}

/**
 * The construct a delimiter belongs to, for the reveal test.
 *
 * A BLOCK prefix (`##`, `>`) belongs to its LINE: it is one short run at the
 * start, revealing it does not reflow the prose, and hiding it while the
 * caret is on the line makes Backspace at the first character produce
 * `##Titolo` -- which is not a heading, so two characters appear.
 *
 * An INLINE delimiter belongs to the node it delimits, so one caret never
 * reveals one half of a pair.
 */
export function revealOwner(state: EditorState, node: SyntaxNodeRef): LineRange {
  if (node.name === 'HeaderMark' || node.name === 'QuoteMark') {
    const line = state.doc.lineAt(node.from)
    return { from: line.from, to: line.to }
  }
  let owner = node.node.parent
  if (!owner) return { from: node.from, to: node.to }
  // Climb while the enclosing construct's delimiter is CONTIGUOUS with this
  // one. `***molto***` is an Emphasis wrapping a StrongEmphasis, and the two
  // spell one run of three asterisks: revealing the outer alone put a single
  // `*` on each side, which is markup for neither construct. Contiguity is
  // the test rather than mere nesting, so `**x [a](b) y**` still reveals the
  // link on its own -- there is text between the two delimiter runs, and the
  // whole point of this rule is that a caret does not turn its surroundings
  // back into source.
  for (let up = owner.parent; up; up = up.parent) {
    const marks: { from: number; to: number }[] = []
    for (let c = up.firstChild; c; c = c.nextSibling) {
      if (c.name.endsWith('Mark')) marks.push({ from: c.from, to: c.to })
    }
    if (!marks.length) break
    const opensHere = marks[0].to === owner.from
    const closesHere = marks[marks.length - 1].from === owner.to
    if (!opensHere && !closesHere) break
    owner = up
  }
  return { from: owner.from, to: owner.to }
}
