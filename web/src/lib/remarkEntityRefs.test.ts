import { describe, expect, it } from 'vitest'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import Markdown from 'react-markdown'
import { readViewRemarkPlugins } from './readViewPlugins'

// The read view reads the same corpus as the server extractor and the editor
// (ADR-0096): every `at` entry of the shared fixture, and nothing else, must
// come out of the read view's own plugin list as a `data-entity-ref` node.

type Expected = [string, string, number] | [string, string, number, string]
type Case = { name: string; body: string; expected: Expected[] }

const raws = import.meta.glob('../shared/fixtures/body_references.json', {
  query: '?raw',
  import: 'default',
  eager: true,
}) as Record<string, string>
const corpus = JSON.parse(Object.values(raws)[0]) as { cases: Case[] }

type Node = { type: string; children?: Node[]; data?: { hProperties?: Record<string, string> } }

function refsOf(body: string): string[] {
  // The read view's own plugin list, then a plugin that only looks at the
  // tree it built: the mdast after remarkEntityRefs has run.
  let tree: Node = { type: 'root' }
  const capture = () => (t: Node) => {
    tree = t
  }
  renderToStaticMarkup(
    createElement(Markdown, { remarkPlugins: [...readViewRemarkPlugins, capture] }, body),
  )
  const out: string[] = []
  const walk = (n: Node) => {
    const props = n.data?.hProperties
    if (n.type === 'entityRef' && props) {
      out.push(props.dataEntityKind ? `${props.dataEntityKind}:${props.dataEntityRef}` : props.dataEntityRef)
    }
    for (const c of n.children ?? []) walk(c)
  }
  walk(tree)
  return out
}

describe('the read view reads @ references as the server does', () => {
  for (const c of corpus.cases) {
    it(c.name, () => {
      expect(refsOf(c.body)).toEqual(c.expected.filter((e) => e[0] === 'at').map((e) => e[1]))
    })
  }
})
