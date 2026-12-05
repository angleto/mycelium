import { findAtRefs } from '../shared'

// The read view's reader of written references (ADR-0096): `@7d101690`,
// `@task:7d101690`, a full UUID after the `@`.
//
// It works on the mdast, so what counts as prose is what the markdown parser
// says it is: a reference is read in a text node only, never in inline or
// block code, maths, raw HTML, a link (label or destination) or a link
// reference. Inside prose the boundaries are `findAtRefs`'s, the same
// function the editor uses and the same rule the server applies
// (reference_extract.py), held together by the shared corpus.
//
// Each reference becomes a node the renderer can pick out by one attribute,
// `data-entity-ref`, carrying the code, and `data-entity-kind` the type when
// one was written. Its child is the text as written, so a renderer that does
// not know the attribute still shows `@7d101690` and loses nothing. The node
// is emitted with `data.hName`, the documented mdast-util-to-hast override,
// so no other plugin has to learn a new node type.

type Node = {
  type: string
  value?: string
  children?: Node[]
  data?: Record<string, unknown>
}

/** Nodes whose text is not prose: nothing below them is a reference. */
const OPAQUE = new Set([
  'inlineCode',
  'code',
  'inlineMath',
  'math',
  'html',
  'link',
  'linkReference',
  'definition',
  'image',
  'imageReference',
])

function refNode(text: string, code: string, kind: string | null): Node {
  return {
    type: 'entityRef',
    data: {
      hName: 'span',
      hProperties: { dataEntityRef: code, dataEntityKind: kind ?? '' },
      hChildren: [{ type: 'text', value: text }],
    },
  }
}

function split(node: Node): Node[] {
  const value = node.value ?? ''
  const refs = findAtRefs(value)
  if (refs.length === 0) return [node]
  const out: Node[] = []
  let at = 0
  for (const r of refs) {
    if (r.start > at) out.push({ type: 'text', value: value.slice(at, r.start) })
    out.push(refNode(value.slice(r.start, r.end), r.code, r.kind))
    at = r.end
  }
  if (at < value.length) out.push({ type: 'text', value: value.slice(at) })
  return out
}

function walk(node: Node): void {
  if (!node.children || OPAQUE.has(node.type)) return
  const next: Node[] = []
  for (const child of node.children) {
    if (child.type === 'text') next.push(...split(child))
    else {
      walk(child)
      next.push(child)
    }
  }
  node.children = next
}

/** remark plugin: read `@` references in prose into `data-entity-ref` nodes. */
export function remarkEntityRefs() {
  return (tree: Node) => {
    walk(tree)
  }
}
