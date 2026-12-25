import { afterEach, describe, expect, it } from 'vitest'
import { EditorState } from '@codemirror/state'
import { EditorView } from '@codemirror/view'
import { forceParsing, syntaxTree } from '@codemirror/language'
import { markdownSourceExtensions } from './extensions'
import { isInlineLink } from './commands'
import { overlaps, revealedRanges, revealOwner } from './reveal'
import { ImageWidget, parseImageEmbed } from './widgets'
import { attachmentAuthPaths } from './attachmentRetain'

// Image embeds: parsed out of the source, replaced by the picture, and their
// bytes held for the editor's lifetime so the caret cannot cause a
// re-download.

const views: EditorView[] = []

function open(src: string): EditorView {
  const view = new EditorView({
    state: EditorState.create({
      doc: src,
      extensions: markdownSourceExtensions({ src, onChange: () => {} }),
    }),
  })
  forceParsing(view, src.length, 5_000)
  views.push(view)
  return view
}

function lines(view: EditorView): string {
  return Array.from(view.contentDOM.querySelectorAll('.cm-line'))
    .map((el) => el.textContent ?? '')
    .join('\n')
}

afterEach(() => {
  while (views.length) views.pop()?.destroy()
})

describe('parseImageEmbed', () => {
  it('reads a plain embed', () => {
    expect(parseImageEmbed('![alt](/attachments/x/download)')).toEqual({
      src: '/attachments/x/download',
      alt: 'alt',
      title: undefined,
    })
  })

  it('reads a title, in either quote style', () => {
    expect(parseImageEmbed('![a](x.png "T")')?.title).toBe('T')
    expect(parseImageEmbed("![a](x.png 'T')")?.title).toBe('T')
  })

  it('unescapes a bracketed alt, the form the app now emits', () => {
    // attachmentMarkdownRef escapes `]` in a filename; the preview has to
    // read back what the emitter writes, or an image whose name contains a
    // bracket would silently stop rendering.
    const parsed = parseImageEmbed(String.raw`![Report \]final\[.png](/attachments/x/download)`)
    expect(parsed?.alt).toBe('Report ]final[.png')
  })

  it('unwraps an angle-bracketed destination', () => {
    expect(parseImageEmbed('![a](</a b/c.png>)')?.src).toBe('/a b/c.png')
  })

  it('refuses anything that is not exactly one embed', () => {
    expect(parseImageEmbed('testo ![a](x.png)')).toBeNull()
    expect(parseImageEmbed('[a](x.png)')).toBeNull()
    expect(parseImageEmbed('![a](x.png) coda')).toBeNull()
  })
})

describe('the image widget', () => {
  it('replaces the embed off the caret line, and never touches the document', () => {
    const src = 'prima\n\n![grafico](/attachments/abc-123/download)\n\ndopo\n'
    const view = open(src)
    view.dispatch({ selection: { anchor: 0 } })
    expect(view.contentDOM.querySelectorAll('.cm-md-widget-inline')).toHaveLength(1)
    expect(lines(view)).not.toContain('/attachments/abc-123/download')
    expect(view.state.sliceDoc()).toBe(src)
  })

  it('gives the source back with the caret on the line', () => {
    const src = 'prima\n\n![grafico](/attachments/abc-123/download)\n\ndopo\n'
    const view = open(src)
    view.dispatch({ selection: { anchor: src.indexOf('grafico') } })
    expect(view.contentDOM.querySelectorAll('.cm-md-widget-inline')).toHaveLength(0)
    expect(lines(view)).toContain('![grafico](/attachments/abc-123/download)')
    expect(view.state.sliceDoc()).toBe(src)
  })

  it('leaves a LINK to an attachment alone; only an embed becomes a picture', () => {
    const src = '[doc.pdf](/attachments/abc-123/download)\n'
    const view = open(src)
    view.dispatch({ selection: { anchor: src.length } })
    expect(view.contentDOM.querySelectorAll('.cm-md-widget-inline')).toHaveLength(0)
    expect(view.state.sliceDoc()).toBe(src)
  })
})

// Every image and hidden link title of the document that wraps a line and is not
// revealed, read from the whole tree, against what the editor replaces across a
// line break. The layer keeps the ones it found from one state to the next, so
// the two are compared after every transaction.
function wrappedNow(view: EditorView): { want: string[]; got: string[] } {
  const { state } = view
  const wraps = (from: number, to: number) => state.doc.lineAt(from).to < to
  const revealed = revealedRanges(state)
  const want: string[] = []
  const titles = new Set<string>()
  syntaxTree(state).iterate({
    enter: (node) => {
      if (node.name === 'Image') {
        // Drawn whole or left as source, so nothing inside it counts.
        const drawn = wraps(node.from, node.to) && parseImageEmbed(state.sliceDoc(node.from, node.to))
        if (drawn && !overlaps(revealed, node.from, node.to)) want.push(`image ${node.from}-${node.to}`)
        return false
      }
      if (!wraps(node.from, node.to)) return
      const link = node.node.parent
      if (node.name !== 'LinkTitle' || link?.name !== 'Link' || !isInlineLink(state, link)) return
      titles.add(`${node.from}-${node.to}`)
      const owner = revealOwner(state, node)
      if (!overlaps(revealed, owner.from, owner.to)) want.push(`title ${node.from}-${node.to}`)
    },
  })
  const got: string[] = []
  for (const set of state.facet(EditorView.decorations)) {
    if (typeof set === 'function') continue
    set.between(0, state.doc.length, (from, to, deco) => {
      if (!wraps(from, to)) return
      const spec = deco.spec as { widget?: unknown }
      if (spec.widget instanceof ImageWidget) got.push(`image ${from}-${to}`)
      else if (!spec.widget && titles.has(`${from}-${to}`)) got.push(`title ${from}-${to}`)
    })
  }
  return { want: want.sort(), got: got.sort() }
}

describe('an image or a link that wraps a line', () => {
  // Seen failing on 983e654b, both: `RangeError: Decorations that replace line
  // breaks may not be specified via plugins`, out of the dispatch.
  it('an image whose destination does is drawn as one picture', () => {
    const src = 'text\n\n![alt](u.png\n)\n\nmore\n'
    const view = open(src)
    view.dispatch({ selection: { anchor: src.length } })
    expect(view.contentDOM.querySelectorAll('.cm-md-widget-inline')).toHaveLength(1)
    expect(lines(view)).not.toContain('u.png')
    view.dispatch({ selection: { anchor: src.indexOf('alt') } })
    expect(view.contentDOM.querySelectorAll('.cm-md-widget-inline')).toHaveLength(0)
    expect(lines(view)).toContain('![alt](u.png')
    expect(view.state.sliceDoc()).toBe(src)
  })

  it('a link whose title does shows its label alone', () => {
    const src = 'text\n\n[label](u.html "one\ntwo") end\n\nmore\n'
    const view = open(src)
    view.dispatch({ selection: { anchor: src.length } })
    expect(lines(view)).toContain('label  end')
    view.dispatch({ selection: { anchor: src.indexOf('label') } })
    expect(lines(view)).toContain('[label](u.html "one')
    expect(view.state.sliceDoc()).toBe(src)
  })

  // The same generator as inlineMathPreview.test.ts, with the pieces of an
  // image and of a link: what is kept from state to state equals what the whole
  // tree says, and no text makes the editor throw.
  const PIECES = [
    '![a](u.png\n)', '![a](', '[l](u "t\nt")', '[l](', ')', '\n', '\n\n', '"', '> ', '- ', '```', '\n```\n', '$', 'x', ' ', '\\', '|',
  ]
  const START =
    'in ![a](b.png\n) and [l](u "t\nu") here\n\n> q ![c](\nd.png)\n\n- i ![e](f.png)\n\n```\n![g](h\n)\n```\n\nend\n'
  for (let seed = 1; seed <= 20; seed += 1) {
    it(`random edit session, seed ${seed}`, () => {
      let x = seed
      const rand = () => {
        x = (x * 1103515245 + 12345) & 0x7fffffff
        return x / 0x7fffffff
      }
      const piece = () => PIECES[Math.floor(rand() * PIECES.length)]
      const view = open(START)
      for (let step = 0; step < 60; step += 1) {
        const len = view.state.doc.length
        const at = Math.floor(rand() * (len + 1))
        const kind = rand()
        if (kind < 0.55) view.dispatch({ changes: { from: at, insert: piece() } })
        else if (kind < 0.8) view.dispatch({ changes: { from: at, to: Math.min(len, at + 1 + Math.floor(rand() * 6)) } })
        else view.dispatch({ selection: { anchor: at } })
        forceParsing(view, view.state.doc.length, 5_000)
        const { want, got } = wrappedNow(view)
        expect(got, `seed ${seed}, step ${step}: ${JSON.stringify(view.state.sliceDoc())}`).toEqual(want)
      }
    })
  }
})

describe('what the editor retains', () => {
  it('collects every auth path the body embeds', () => {
    const doc = [
      '![a](/attachments/one/download)',
      'testo ![b](/attachments/two/download) in mezzo',
      '[non un embed](/attachments/three/download)',
      '![assoluto](https://example.com/x.png)',
    ].join('\n\n')
    expect(attachmentAuthPaths(doc, undefined).sort()).toEqual([
      '/attachments/one/download',
      '/attachments/two/download',
    ])
  })

  it('deduplicates the same attachment embedded twice', () => {
    const doc = '![a](/attachments/one/download)\n\n![ancora](/attachments/one/download)\n'
    expect(attachmentAuthPaths(doc, undefined)).toEqual(['/attachments/one/download'])
  })

  it('skips a bare filename when there is no parent to resolve it against', () => {
    // Not retained rather than guessed: missing a retain costs a
    // re-download, inventing a path would poison a process-wide cache.
    expect(attachmentAuthPaths('![f](Fig02.png)\n', undefined)).toEqual([])
  })

  it('reads an angle-bracketed and an escaped destination', () => {
    const doc = '![a](</attachments/one/download>)\n'
    expect(attachmentAuthPaths(doc, undefined)).toEqual(['/attachments/one/download'])
  })
})
