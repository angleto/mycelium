import { describe, expect, it } from 'vitest'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import Markdown from 'react-markdown'
import { EditorState } from '@codemirror/state'
import { EditorView } from '@codemirror/view'
import { forceParsing } from '@codemirror/language'
import { markdownSourceExtensions } from './extensions'
import { inlineMathSpans } from './inlineMath'
import { readViewRemarkPlugins } from '../readViewPlugins'

// The editor and the read view must agree on what is an inline formula.
//
// The read view's spans come from its own pipeline (the plugin list the
// component uses, imported, not copied), read off the mdast it builds; the
// editor's come from `inlineMathSpans`, the function its preview layer
// renders. The comparison is on (from, to, tex) for every case, so a span
// found by one side only, a span with different bounds, and a span whose TeX
// differs all fail.
//
// Seen failing, 2026-11-28, before the fix went in: with `inlineMath` taken
// out of the editor's parser (the defect of task 698a3cf9) 22 of the 26 cases
// fail; with the parser given pandoc's rule instead of micromark's (no space
// after the opening `$`), "space padding stripped once" and "only spaces"
// fail. The corpus therefore separates the two rules, not just maths from no
// maths.
//
// Second round (2026-11-28, after the independent pre-merge review of 19301918
// found an image alt, a quoted $$ block and two surviving mutants), each
// guard seen failing on its own mutant: padding stripped by trim() fails "two
// spaces of padding"; no Image exclusion fails the alt case; no MathBlock
// construct fails the two quoted-block cases; container depth ignored fails
// "a lazy line ends..." and "an unclosed $$ block..."; no prefix stripping
// fails 7 "wrapped" cases; no endLeaf fails "a $$ block interrupts a paragraph
// in a blockquote" (the top-level twin is masked by the blockScan exclusion);
// an inline widget built as a div fails the span test in livePreview.test.ts.
//
// Third round (after the second pre-merge review, comment 9a6368e5): the
// verifier's mutants P5 (close by exact length), P6 (text after the close),
// P7 (close indented 4+), C2 (quote marker indented 1-3) and C7 (lazy line
// stripped) each fail a case here, as does a tab counted as one column (three
// "tab" cases). The opening fence's 4-column check is gone: it was dead code
// (see mathFenceEnd), so its mutant could not fail anything.

type Span = { from: number; to: number; tex: string }

type MdNode = {
  type: string
  value?: string
  children?: MdNode[]
  position?: { start: { offset?: number }; end: { offset?: number } }
}

function readViewSpans(src: string): Span[] {
  const found: Span[] = []
  const capture = () => (tree: MdNode) => {
    const walk = (n: MdNode) => {
      if (n.type === 'inlineMath') {
        found.push({
          from: n.position?.start.offset ?? -1,
          to: n.position?.end.offset ?? -1,
          tex: n.value ?? '',
        })
      }
      n.children?.forEach(walk)
    }
    walk(tree)
  }
  renderToStaticMarkup(
    createElement(Markdown, { remarkPlugins: [...readViewRemarkPlugins, capture] }, src),
  )
  return found
}

// Through a view, as the editor runs. `ensureSyntaxTree` on a bare state is
// NOT enough: it parses, but `syntaxTree(state)` on that same state keeps
// returning the tree the state was created with, which covers only the first
// few thousand characters. Measured on a 6 kB note: 71 of its 107 formulas
// seen that way, all 107 through a view.
function editorSpans(src: string): Span[] {
  const view = new EditorView({
    state: EditorState.create({
      doc: src,
      extensions: markdownSourceExtensions({ src, onChange: () => {} }),
    }),
  })
  forceParsing(view, src.length, 5_000)
  const spans = inlineMathSpans(view.state)
  view.destroy()
  return spans
}

// Each case is chosen to separate a plausible wrong rule from micromark's.
const CORPUS: Record<string, string> = {
  plain: 'a $x$ b',
  'double dollars inline': 'a $$x$$ b',
  'currency is maths in both views': 'costs $5 and $6 today',
  'escaped dollar does not open': 'costs \\$5 and $x$ here',
  'escaped dollar then an opener': 'a \\$$x$ b',
  'a $ after a $ cannot open': 'a $$$x$$ b',
  'longer run inside is content': '$a $$ b$',
  'shorter run does not close': 'x $$a $ b$$ y',
  'unclosed is text': 'a $x and nothing else',
  'space padding stripped once': 'a $ x $ b',
  'only spaces': 'a $  $ b',
  'backslash inside escapes nothing': 'a $p\\$ q$ r',
  'code span wins': 'a `$x$` b $y$',
  'maths wins over a later backtick': 'a $x`y$ b` c',
  'emphasis around maths': '**bold $x^2$ here**',
  'emphasis delimiter inside maths': 'a *b $c*d$ e',
  'link text': '[see $x$](https://example.org) and $y$',
  'maths swallows a link opener': '[a $b](c) $ d',
  'across a line break in a paragraph': 'a $x\ny$ b',
  'paper constructs': 'the set $\\{k \\ge 1 : f_{k+1}\\,d(k)\\le F(k)\\}$ with $\\bigl(d(k)+1\\bigr)$ and $\\text{equivalently}$',
  'list item': '- first $a_1$\n- second $b^2$\n',
  heading: '## Title with $x$\n\ntext',
  'display block is not inline': 'before\n\n$$\nA(k) = F(k)\\,s(k)\n$$\n\nafter $y$',
  'two formulas adjacent': '$a$$b$',
  // trim() would strip both spaces on each side; micromark strips one.
  'two spaces of padding': 'a $  x  $ b',
  // An image's alt is plain text in the read view.
  'maths in an image alt is not maths': '![a $x$ b](https://example.org/i.png) and $y$',
  // Inside a blockquote: a $$ block is display maths, not an inline span.
  'a $$ block in a blockquote': '> $$\n> x\n> $$\n\nafter $y$',
  'a lazy line ends a $$ block in a blockquote': '> $$\n> x\nlazy $y$ here',
  'an unclosed $$ block runs to the end of its blockquote': '> $$\n> a $x$ b\n\nout $y$',
  'a $$ block in a list item': '- item\n\n  $$\n  x\n  $$\n\n- next $y$',
  'a $$ block interrupts a paragraph': 'para $a$\n$$\nx $b$\n$$\nafter $c$',
  // In a blockquote, where the block layer's scanner does not look, so only the
  // MathBlock construct can end the paragraph.
  'a $$ block interrupts a paragraph in a blockquote': '> para $a$\n> $$\n> x $b$ y\n> $$\n> after $c$',
  'a $$ fence with meta': '$$ meta\nx\n$$\n\n$y$',
  // Four columns of indent: not a fence, so it cannot interrupt the paragraph.
  'an indented $$ is not a fence': '> p $a$\n>     $$\n> $x$\n>     $$',
  // At the start of a block, four columns make indented code, not a fence. If
  // the $$ construct ran before IndentedCode, this would open an unclosed
  // block (the indented close is no close) and swallow the last paragraph.
  'an indented $$ at block start is code, not a fence': 'p\n\n    $$\n    $x$\n    $$\n\nafter $y$',
  // The closing run may be longer than the opening one, never shorter.
  'a longer run closes a $$ block': '> $$\n> x\n> $$$\n> after $b$',
  'an indented run does not close a $$ block': '> $$\n> x\n>     $$\n> still $b$',
  'text after the closing run: not a close': '> $$\n> x\n> $$ y\n> still $b$',
  'quote marker indented 1-3 columns': '  > a $x +\n   > y$ b',
  'wrapped across a lazy line': '> a $x +\ny$ b',
  'wrapped across a lazy line with partial indent': '- a $x +\n y$ b',
  'lazy for the inner blockquote only': '> > a $x\n> y$ b',
  'lazy for the inner blockquote, in a list item': '- > a $x +\n  y$ b',
  'lazy for the inner list item, in a blockquote': '> - a $x +\n> y$ b',
  // The indentation a lazy line has before the missing `>` is content.
  'lazy line with indent where a > is missing': '> a $x +\n  y$ b',
  'lazy line with a tab where a > is missing': '> a $x +\n\ty$ b',
  'tab after spaces as list continuation': '- a $x +\n \ty$ b',
  'tab in a nested list item': '- - a $x +\n\t\ty$ b',
  'tab short of a list item indent': '1.  a $x +\n\ty$ b',
  // A tab right after the marker (the verifier's cases, 2026-11-28).
  'tab after the list marker, tab continuation': '-\ta $x +\n\ty$ b',
  'tab after the list marker, space continuation': '-\ta $x +\n  y$ b',
  'tab after the list marker, tab and space continuation': '-\ta $x +\n\t y$ b',
  'tab after quote and marker': '>\t- a $x +\n>\t  y$ b',
  'tab after the marker, blockquote inside': '-\t> a $x +\n\ty$ b',
  'tab after the marker, nested item': '-\ta\n\t-\tb $x\n\t\ty$ c',
  'tab after the quote marker': '>\ta $x +\n>\ty$ b',
  'tab as list continuation indent': '- a $x +\n\ty$ b',
  'tabs in nested blockquotes': '>\t> a $x +\n>\t> y$ b',
  'tab inside the content is kept': '> a $x +\n> \ty$ b',
  'list in a blockquote, tab indent': '> - a $x +\n>\t y$ b',
  'a shorter run does not close a $$$ block': '> $$$\n> x\n> $$\n> still $b$\n> $$$\n> after $c$',
  'a fence whose meta holds a $ is not a fence': 'a\n$$ b $c$\nd',
  // Inline maths that wraps a line break, and the prefixes micromark drops.
  'wrapped, plain paragraph': 'a $x +\n   y$ b',
  'wrapped, in a blockquote': '> a $x +\n> y$ b',
  'wrapped, in a nested blockquote': '> > a $x +\n> > y$ b',
  'wrapped, in a list item': '- a $x +\n  y$ b',
  'wrapped, padding is a line break': 'a $\nx\n$ b',
  'wrapped, list item in a blockquote': '> - a $x +\n>   y$ b',
  'wrapped, blockquote in a list item': '- > a $x +\n  > y$ b',
  'wrapped, extra indent kept in a list item': '- a $x +\n      y$ b',
  'wrapped, ordered list with a wide marker': '10. a $x +\n    y$ b',
}

// Known disagreements, each with the task that resolves it. The assertion is
// the disagreement itself, exactly: when the task lands this fails, and the
// case moves back into CORPUS. It is never a reason to loosen the comparison.
const KNOWN_DISAGREEMENTS: Record<string, { src: string; task: string; editor: Span[]; read: Span[] }> = {
  // A line holding only `$$...$$`: blockScan's single-line form makes it a
  // display block in the editor, while micromark's math flow does not open on
  // it and the read view typesets it inline.
  'one-line $$ block': {
    src: '$$a $ b$$',
    task: 'de75defd',
    editor: [],
    read: [{ from: 0, to: 9, tex: 'a $ b' }],
  },
}

describe('inline maths: the editor finds the read view spans', () => {
  for (const [name, src] of Object.entries(CORPUS)) {
    it(name, () => {
      expect(editorSpans(src)).toEqual(readViewSpans(src))
    })
  }

  it('the corpus exercises maths on both sides (the instrument can see a span)', () => {
    const total = Object.values(CORPUS).reduce((n, src) => n + readViewSpans(src).length, 0)
    expect(total).toBeGreaterThan(20)
  })

  for (const [name, k] of Object.entries(KNOWN_DISAGREEMENTS)) {
    it(`known disagreement, task ${k.task}: ${name}`, () => {
      expect(editorSpans(k.src)).toEqual(k.editor)
      expect(readViewSpans(k.src)).toEqual(k.read)
    })
  }
})
