import { syntaxTree } from '@codemirror/language'
import type { EditorState } from '@codemirror/state'
import type { InlineContext, MarkdownConfig } from '@lezer/markdown'
import { scanBlocks } from './blockScan'

// Inline maths, `$x$`, for the editor's parser.
//
// The read view finds maths with remark-math, that is micromark's `mathText`
// construct with its default options, and this parser has to find the SAME
// spans: a formula that is typeset in one view and raw in the other is the
// defect this file exists to remove (task 698a3cf9). So the rule below is
// micromark's, transcribed, and `inlineMath.test.ts` holds the two to it on a
// shared corpus by parsing it with both.
//
// micromark's rule is the code-span rule with `$` for the backtick:
// - an opening run of N dollars (N >= 1: single-dollar maths is on by default)
//   closes at the next run of EXACTLY N dollars; a longer or shorter run in
//   between is content;
// - the content is anything, spaces and line breaks included, and a backslash
//   inside it escapes nothing;
// - a `$` straight after another `$` cannot open, unless that previous `$` was
//   itself escaped (`\$`);
// - an opening run with no matching close is plain text.
//
// Rejected: the pandoc rule (no space after the opening `$` or before the
// closing one, no digit after the closing one), which is kinder to prose that
// mentions money. It is not what the read view does, and agreeing with the
// read view is the point; a note that writes `$5 and $6` gets maths in both
// views, and `\$` is the way out in both.

const DOLLAR = 36
const BACKSLASH = 92

/** Is the `$` at `at` escaped, i.e. preceded by an odd run of backslashes? */
function escaped(cx: InlineContext, at: number): boolean {
  let n = 0
  for (let i = at - 1; i >= cx.offset && cx.char(i) === BACKSLASH; i--) n++
  return n % 2 === 1
}

function runLength(cx: InlineContext, from: number): number {
  let i = from
  while (i < cx.end && cx.char(i) === DOLLAR) i++
  return i - from
}

export const inlineMath: MarkdownConfig = {
  defineNodes: [{ name: 'InlineMath' }, { name: 'InlineMathMark' }],
  parseInline: [
    {
      name: 'InlineMath',
      parse(cx, next, pos) {
        if (next !== DOLLAR) return -1
        // An escaped `\$` never reaches here: Lezer's Escape construct
        // consumes it. What does reach here is the `$` right after one.
        if (pos > cx.offset && cx.char(pos - 1) === DOLLAR && !escaped(cx, pos - 1)) return -1
        const open = runLength(cx, pos)
        let i = pos + open
        while (i < cx.end) {
          if (cx.char(i) !== DOLLAR) {
            i++
            continue
          }
          const run = runLength(cx, i)
          if (run === open) {
            const end = i + run
            return cx.addElement(
              cx.elt('InlineMath', pos, end, [
                cx.elt('InlineMathMark', pos, pos + open),
                cx.elt('InlineMathMark', i, end),
              ]),
            )
          }
          i += run
        }
        return -1
      },
    },
  ],
}

/**
 * The TeX of an InlineMath node spanning `from`..`to`, given the source.
 *
 * micromark strips ONE space or line break on each side when there is one on
 * both sides and the content is not all spaces (`$ x $` is `x`), as for code
 * spans. KaTeX ignores that whitespace anyway; it is applied so the string is
 * the read view's, not merely typeset the same.
 */
export function inlineMathTex(source: string, from: number, to: number): string {
  let open = 0
  while (from + open < to && source.charCodeAt(from + open) === DOLLAR) open++
  let tex = source.slice(from + open, to - open)
  if (tex.length >= 2 && /^[ \n]/.test(tex) && /[ \n]$/.test(tex) && /[^ \n]/.test(tex)) {
    tex = tex.slice(1, -1)
  }
  return tex
}

export type InlineMathSpan = { from: number; to: number; tex: string }

/**
 * The inline formulas of the document, in order: every InlineMath node of the
 * syntax tree that is not part of a `$$` block.
 *
 * A `$$` block (blockScan) is display maths and has its own widget; inside it
 * the parser also sees `$$ ... $$` as an inline run of two dollars, and
 * typesetting both would draw the formula twice. This is the one place that
 * decides which spans are inline formulas: the preview layer renders exactly
 * these, and the agreement test compares exactly these with the read view.
 */
export function inlineMathSpans(state: EditorState, from = 0, to = state.doc.length): InlineMathSpan[] {
  const blocks = scanBlocks(state.doc).filter((b) => b.kind === 'math')
  const inBlock = (a: number, b: number) => blocks.some((m) => a < m.to && b > m.from)
  const out: InlineMathSpan[] = []
  syntaxTree(state).iterate({
    from,
    to,
    enter(node) {
      if (node.name !== 'InlineMath') return
      if (!inBlock(node.from, node.to)) {
        const src = state.sliceDoc(node.from, node.to)
        out.push({ from: node.from, to: node.to, tex: inlineMathTex(src, 0, src.length) })
      }
      return false
    },
  })
  return out
}
