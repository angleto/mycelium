import { syntaxTree } from '@codemirror/language'
import type { EditorState } from '@codemirror/state'
import type { SyntaxNode } from '@lezer/common'
import type { BlockContext, InlineContext, Line, MarkdownConfig } from '@lezer/markdown'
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

// Display maths, `$$` on a line of its own, for the same parser.
//
// The inline rule alone cannot tell `$$ ... $$` spread over lines in a
// paragraph from a `$$` block: both are a run of two dollars closed by
// another. micromark tells them apart at the block level, with its
// `mathFlow` construct, and so must this parser, or text inside a block (in a
// blockquote or a list in particular, where the block layer's own scanner
// does not look) is read as inline maths that the read view never shows.
// micromark's rule, transcribed, is the fenced-code rule with `$`:
// - an opening line is at most three spaces of indent, a run of two or more
//   dollars, and an optional meta with no `$` in it (so a one-line
//   `$$ x $$` is NOT a block: its meta holds a `$`);
// - it closes at a line holding a run at least as long, and only spaces
//   after it; without one it runs to the end of its container;
// - it can interrupt a paragraph, as a code fence can;
// - a lazy line (one that does not continue the enclosing blockquote or list)
//   ends it.

/** Where the opening run of a `$$` fence ends on `line`, or -1. */
function mathFenceEnd(line: Line): number {
  if (line.next !== DOLLAR || line.indent - line.baseIndent >= 4) return -1
  let i = line.pos
  while (i < line.text.length && line.text.charCodeAt(i) === DOLLAR) i++
  if (i - line.pos < 2) return -1
  for (let j = i; j < line.text.length; j++) if (line.text.charCodeAt(j) === DOLLAR) return -1
  return i
}

// `Line.depth`, the number of enclosing containers this line continues, is
// what Lezer's own FencedCode reads to stop at the end of a blockquote or a
// list item, and it is not in the published typings. Read through one
// accessor so that a Lezer upgrade that renames it breaks here, visibly: the
// test "a lazy line ends a $$ block in a blockquote" in inlineMath.test.ts
// fails if this returns the wrong thing.
function continuedDepth(line: Line): number {
  return (line as Line & { depth: number }).depth
}

function parseMathBlock(cx: BlockContext, line: Line): boolean {
  const fenceEnd = mathFenceEnd(line)
  if (fenceEnd < 0) return false
  const from = cx.lineStart + line.pos
  const open = fenceEnd - line.pos
  const marks = [cx.elt('MathBlockMark', from, cx.lineStart + fenceEnd)]
  while (cx.nextLine() && continuedDepth(line) >= cx.depth) {
    for (const m of line.markers) marks.push(m)
    let i = line.pos
    if (line.indent - line.baseIndent < 4) {
      while (i < line.text.length && line.text.charCodeAt(i) === DOLLAR) i++
    }
    if (i - line.pos >= open && line.skipSpace(i) === line.text.length) {
      marks.push(cx.elt('MathBlockMark', cx.lineStart + line.pos, cx.lineStart + i))
      cx.nextLine()
      break
    }
  }
  cx.addElement(cx.elt('MathBlock', from, cx.prevLineEnd(), marks))
  return true
}

export const inlineMath: MarkdownConfig = {
  defineNodes: [
    { name: 'InlineMath' },
    { name: 'InlineMathMark' },
    { name: 'MathBlock', block: true },
    { name: 'MathBlockMark' },
  ],
  parseBlock: [
    {
      name: 'MathBlock',
      parse: parseMathBlock,
      endLeaf: (_cx, line) => mathFenceEnd(line) >= 0,
    },
  ],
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

type Container = { kind: 'quote' } | { kind: 'item'; contentColumn: number }

/** The blockquotes and list items around `node`, outermost first. */
function containersOf(state: EditorState, node: SyntaxNode): Container[] {
  const out: Container[] = []
  for (let n = node.parent; n; n = n.parent) {
    if (n.name === 'Blockquote') out.unshift({ kind: 'quote' })
    if (n.name === 'ListItem') {
      // The item's content starts after its marker and the spaces that
      // follow it, 1 to 4 of them (5 or more, or none before the line end,
      // count as 1: the rest is indented content), as CommonMark has it.
      const mark = n.getChild('ListMark')
      if (!mark) continue
      const line = state.doc.lineAt(n.from)
      let i = mark.to
      while (i < line.to && state.sliceDoc(i, i + 1) === ' ') i++
      const spaces = i - mark.to
      const after = spaces >= 5 || i === line.to ? 1 : spaces
      out.unshift({ kind: 'item', contentColumn: mark.to - line.from + after })
    }
  }
  return out
}

/** How many characters of `text`, a continuation line, are container prefix. */
function prefixLength(text: string, containers: Container[]): number {
  let i = 0
  for (const c of containers) {
    if (c.kind === 'quote') {
      let j = i
      while (j < i + 3 && text[j] === ' ') j++
      if (text[j] !== '>') return i // a lazy line: no more prefix
      i = j + 1
      if (text[i] === ' ') i++
    } else {
      while (i < c.contentColumn && text[i] === ' ') i++
    }
  }
  return i
}

/**
 * The TeX of an InlineMath node, as the read view has it.
 *
 * Two things separate the source slice from micromark's value. On every line
 * after the first, the CONTAINER prefix (a blockquote's `>` and the space
 * after it, a list item's indentation) is not content: micromark never hands
 * it to the maths construct. The paragraph's own indentation is content and
 * stays (measured: `$x +\n   y$` has TeX `x +\n   y` in the read view). And
 * one space or line break is stripped on each side when there is one on both
 * sides and the content is not all whitespace (`$ x $` is `x`), as for code
 * spans.
 */
function inlineMathTex(state: EditorState, node: SyntaxNode): string {
  const marks = node.getChildren('InlineMathMark')
  const from = marks[0].to
  const to = marks[marks.length - 1].from
  const containers = containersOf(state, node)
  let tex = ''
  for (let pos = from; pos < to; ) {
    const line = state.doc.lineAt(pos)
    const start = pos === from ? pos : line.from + prefixLength(line.text, containers)
    const end = Math.min(line.to, to)
    tex += state.sliceDoc(start, end)
    if (end < to) tex += '\n'
    pos = line.to + 1
  }
  if (tex.length >= 2 && /^[ \n]/.test(tex) && /[ \n]$/.test(tex) && /[^ \n]/.test(tex)) {
    tex = tex.slice(1, -1)
  }
  return tex
}

export type InlineMathSpan = { from: number; to: number; tex: string }

/**
 * The inline formulas of the document, in order. The one place that decides
 * which spans are inline formulas: the preview layer draws exactly these,
 * and the agreement test compares exactly these with the read view.
 *
 * Left out:
 * - anything inside an image: its alt text is plain text in the read view;
 * - a `$$` block (MathBlock above), which is display maths;
 * - a `$$` block found by the block layer's scanner (blockScan). Since the
 *   MathBlock construct, this only matters for the one-line `$$ x $$`,
 *   which the scanner draws as a display block and the read view as inline
 *   maths; drawing it twice would be worse than either. Task de75defd
 *   decides which is right and removes this case.
 */
export function inlineMathSpans(state: EditorState): InlineMathSpan[] {
  const blocks = scanBlocks(state.doc).filter((b) => b.kind === 'math')
  const inBlock = (a: number, b: number) => blocks.some((m) => a < m.to && b > m.from)
  const out: InlineMathSpan[] = []
  syntaxTree(state).iterate({
    enter(node) {
      if (node.name === 'Image' || node.name === 'MathBlock') return false
      if (node.name !== 'InlineMath') return
      if (!inBlock(node.from, node.to)) {
        out.push({ from: node.from, to: node.to, tex: inlineMathTex(state, node.node) })
      }
      return false
    },
  })
  return out
}
