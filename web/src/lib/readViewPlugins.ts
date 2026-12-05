import remarkGfm from 'remark-gfm'
import remarkMath from 'remark-math'
import rehypeKatex from 'rehype-katex'
import { remarkSubSup } from './remarkSubSup'
import { remarkEntityRefs } from './remarkEntityRefs'

// The plugin lists of the read view (components/Markdown.tsx), in one place.
//
// They live here rather than inline in the component for one reason: the
// note editor has its own parser (Lezer, under markdownSource/), and what
// counts as a formula must be the same in both views. The agreement test in
// markdownSource/inlineMath.test.ts parses a shared corpus with THESE lists
// and with the editor's parser and compares the spans. A copy of the list in
// the test would let the read view change its maths plugin and the test keep
// passing against the old one.

// remarkEntityRefs runs after remarkMath, so a `$…$` span is already maths
// (opaque) when it reads the prose for `@` references.
export const readViewRemarkPlugins = [remarkGfm, remarkMath, remarkSubSup, remarkEntityRefs]

export const readViewRehypePlugins = [rehypeKatex]
