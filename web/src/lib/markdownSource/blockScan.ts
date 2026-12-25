import { StateField, type EditorState, type Text } from '@codemirror/state'

// Where the fences and the `$$` blocks are, found by scanning LINES rather
// than by walking the syntax tree.
//
// That is a deliberate choice, not a shortcut. CodeMirror time-slices
// parsing, so `syntaxTree(state)` is only guaranteed over the viewport, and a
// block widget declares `block: true`, which means it determines the height
// of the lines it replaces. Deriving block widgets from a viewport-limited
// tree makes the document's total height change as parsing catches up, and
// the scroll position jumps under the reader. Both constructs here become
// widgets of any height and are line-anchored, so an O(lines) scan over the
// whole document costs less than the bug it avoids.
//
// Tables (tables.ts) and setext headings (blockPreview.ts) are not here: they
// are drawn over their own lines, with one line folded away, and whether a
// line is one of them is NOT in the line. `costs a | b` over `---` is a
// heading, a delimiter row with a column too many makes a paragraph, and the
// same lines in a `<div>` are text. A scan read all three as tables, and the
// grid's guard then wrote into them (task cb9d19ad).
//
// Inline constructs still come from the tree (livePreview.ts), where the
// viewport limit is exactly right: an inline decoration that is missing
// off-screen changes nothing about layout.

export type ScannedBlock =
  | {
      kind: 'fence'
      from: number
      to: number
      /** The info string after the opening run, trimmed. `mermaid`, `js`, ''. */
      info: string
      /** The fenced content, without the fence lines. */
      contentFrom: number
      contentTo: number
    }
  | { kind: 'math'; from: number; to: number; tex: string }

const FENCE_OPEN = /^ {0,3}(`{3,}|~{3,})(.*)$/
const MATH_OPEN = /^ {0,3}\$\$/

/**
 * Every block-level construct in `doc`, in document order, non-overlapping.
 *
 * Fences win over everything: their content is literal, so a `$$` or a `|`
 * inside one is text and must not be scanned. That is the single ordering
 * rule the rest of the function depends on.
 */
export function scanBlocks(doc: Text): ScannedBlock[] {
  const out: ScannedBlock[] = []
  const total = doc.lines
  let n = 1
  while (n <= total) {
    const line = doc.line(n)
    const text = line.text

    const fence = FENCE_OPEN.exec(text)
    if (fence) {
      const marker = fence[1]
      const char = marker[0]
      const info = fence[2].trim()
      // A backtick fence's info string may not contain a backtick
      // (CommonMark), which is what keeps `` `a` `` on its own line from
      // opening one.
      if (!(char === '`' && info.includes('`'))) {
        const openTo = line.to
        let close = -1
        let m = n + 1
        for (; m <= total; m += 1) {
          const t = doc.line(m).text
          const c = new RegExp(`^ {0,3}${char === '`' ? '`' : '~'}{${marker.length},}[ \\t]*$`)
          if (c.test(t)) {
            close = m
            break
          }
        }
        // An unclosed fence runs to the end of the document, which is what
        // CommonMark says and what the reader will do with it.
        const lastLine = close > 0 ? close : total
        const contentFrom = n + 1 <= total ? doc.line(n + 1).from : openTo
        const contentTo = close > 0 ? (close - 1 >= n + 1 ? doc.line(close - 1).to : contentFrom) : doc.line(total).to
        out.push({
          kind: 'fence',
          from: line.from,
          to: doc.line(lastLine).to,
          info,
          contentFrom,
          contentTo: Math.max(contentFrom, contentTo),
        })
        n = lastLine + 1
        continue
      }
    }

    if (MATH_OPEN.test(text)) {
      const afterOpen = text.replace(/^ {0,3}\$\$/, '')
      // Single-line form: `$$ x^2 $$`.
      if (afterOpen.trimEnd().endsWith('$$') && afterOpen.trim() !== '$$'.slice(0, 0)) {
        const inner = afterOpen.trimEnd().slice(0, -2).trim()
        if (inner) {
          out.push({ kind: 'math', from: line.from, to: line.to, tex: inner })
          n += 1
          continue
        }
      }
      // What follows an opening `$$` holds no `$`, or it opens nothing: a table
      // row that starts with a formula, `$$x$$ | 2`, is not a block.
      let close = -1
      for (let m = n + 1; m <= total && !afterOpen.includes('$'); m += 1) {
        if (doc.line(m).text.trimEnd().endsWith('$$')) {
          close = m
          break
        }
      }
      if (close > 0) {
        const parts: string[] = []
        const head = afterOpen.trim()
        if (head) parts.push(head)
        for (let m = n + 1; m < close; m += 1) parts.push(doc.line(m).text)
        const tail = doc.line(close).text.trimEnd().slice(0, -2).trimEnd()
        if (tail.trim()) parts.push(tail)
        out.push({
          kind: 'math',
          from: line.from,
          to: doc.line(close).to,
          tex: parts.join('\n').trim(),
        })
        n = close + 1
        continue
      }
    }

    n += 1
  }
  return out
}

/**
 * The scan of the current document, done once per document change.
 *
 * The block preview and the inline-maths layer both need it on every update,
 * and each used to scan the whole document itself (the block layer on every
 * selection change as well). On a 2 MB note one scan is about 30 ms, so the
 * duplicate scan was most of the inline layer's cost per keystroke.
 */
export const scannedBlocks = StateField.define<ScannedBlock[]>({
  create: (state) => scanBlocks(state.doc),
  update: (blocks, tr) => (tr.docChanged ? scanBlocks(tr.state.doc) : blocks),
})

/** The scan of `state`'s document: the shared field when it is installed. */
export function blocksOf(state: EditorState): ScannedBlock[] {
  return state.field(scannedBlocks, false) ?? scanBlocks(state.doc)
}
