import { syntaxTree } from '@codemirror/language'
import type { EditorState } from '@codemirror/state'
import type { SyntaxNode } from '@lezer/common'
import type { BlockContext, InlineContext, Line, MarkdownConfig } from '@lezer/markdown'
import { scanBlocks, type ScannedBlock } from './blockScan'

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

/**
 * Where the opening run of a `$$` fence ends on `line`, or -1.
 *
 * The "at most three spaces of indent" part of the rule is not checked here
 * because it cannot be reached: Lezer's IndentedCode parser takes a line
 * indented four columns before any extension parser sees it, and a
 * paragraph does not consult `endLeaf` for such a line (it is a
 * continuation). A check here was measured to be dead code: removing it
 * changed no test, while the case "an indented $$ is not a fence" in
 * inlineMath.test.ts holds the behaviour.
 */
function mathFenceEnd(line: Line): number {
  if (line.next !== DOLLAR) return -1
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
      // The item's content starts after its marker and the whitespace that
      // follows it, 1 to 4 columns of it (5 or more, or none before the line
      // end, count as 1: the rest is indented content), as CommonMark has it.
      // Columns, with a tab advancing to the next multiple of four: counting
      // characters made `-\ta` an item whose content sat at column 2 instead
      // of 4 (the verifier's tab cases in inlineMath.test.ts).
      const mark = n.getChild('ListMark')
      if (!mark) continue
      const line = state.doc.lineAt(n.from)
      const text = line.text
      const columnOf = (end: number) => {
        let col = 0
        for (let k = 0; k < end; k++) col = text[k] === '\t' ? col + 4 - (col % 4) : col + 1
        return col
      }
      const markEnd = mark.to - line.from
      let k = markEnd
      while (k < text.length && (text[k] === ' ' || text[k] === '\t')) k++
      const width = columnOf(k) - columnOf(markEnd)
      const after = width >= 5 || k === text.length ? 1 : width
      out.unshift({ kind: 'item', contentColumn: columnOf(markEnd) + after })
    }
  }
  return out
}

/**
 * Where the content of `text`, a continuation line, starts once the container
 * prefix is removed: the character index, and how many columns of a tab the
 * prefix consumed only in part (they come back as spaces, as in micromark).
 *
 * Columns, not characters: a tab advances to the next multiple of four. A
 * lazy continuation line (no `>` where a blockquote expects one, less
 * indentation than a list item's content) is stripped of the prefixes of the
 * containers it does continue, outermost first, and of nothing from the first
 * one it fails. Both rules were measured against the read view
 * (inlineMath.test.ts, "lazy" and "tab" cases).
 */
function contentStart(text: string, containers: Container[]): { index: number; pad: number } {
  let i = 0
  let col = 0
  // Columns still unconsumed of the tab at `i`, once a prefix has taken part
  // of it; 0 when `i` is not inside a tab.
  let rem = 0
  const columnsHere = () => (rem ? rem : text[i] === '\t' ? 4 - (col % 4) : text[i] === ' ' ? 1 : 0)
  // Consume up to `n` columns of whitespace; returns how many it took.
  const take = (n: number): number => {
    let taken = 0
    while (taken < n) {
      const w = columnsHere()
      if (w === 0) break
      if (w <= n - taken) {
        taken += w
        col += w
        i++
        rem = 0
      } else {
        rem = w - (n - taken)
        col += n - taken
        taken = n
      }
    }
    return taken
  }
  for (const c of containers) {
    // Where the prefix of the containers this line does continue ends. A
    // line that stops continuing them part way (lazy for an inner container
    // only: `> > a $x` then `> y$`) keeps exactly that much stripped, and
    // nothing of the container it fails, partial indentation included.
    const continued = { index: i, pad: rem }
    if (c.kind === 'quote') {
      // Up to three columns of indent (a partly used tab counts), then `>`.
      let indent = 0
      while (columnsHere() > 0 && indent + columnsHere() <= 3) indent += take(columnsHere())
      if (rem || text[i] !== '>') return continued
      i++
      col++
      take(1) // one optional column after the marker, from a tab if need be
    } else {
      const need = c.contentColumn - col
      if (take(need) < need) return continued
    }
  }
  return { index: i, pad: rem }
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
    let start = pos
    if (pos !== from) {
      const c = contentStart(line.text, containers)
      start = line.from + c.index + (c.pad ? 1 : 0)
      tex += ' '.repeat(c.pad)
    }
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
export function inlineMathSpans(
  state: EditorState,
  range: { from: number; to: number } = { from: 0, to: state.doc.length },
  scanned: ScannedBlock[] = scanBlocks(state.doc),
): InlineMathSpan[] {
  // Blocks and spans both come in document order, so one pointer walks the
  // blocks alongside the spans. Testing every span against every block was
  // measured at 2 MB (23 569 formulas): 152 ms for this function, against
  // 36 ms for the tree walk alone.
  const blocks = scanned.filter((b) => b.kind === 'math')
  let k = 0
  const inBlock = (a: number, b: number) => {
    while (k < blocks.length && blocks[k].to <= a) k++
    return k < blocks.length && a < blocks[k].to && b > blocks[k].from
  }
  const out: InlineMathSpan[] = []
  syntaxTree(state).iterate({
    from: range.from,
    to: range.to,
    enter(node) {
      if (node.name === 'Image' || node.name === 'MathBlock') return false
      if (node.name !== 'InlineMath') return
      if (node.from >= range.from && node.to <= range.to && !inBlock(node.from, node.to)) {
        out.push({ from: node.from, to: node.to, tex: inlineMathTex(state, node.node) })
      }
      return false
    },
  })
  return out
}
