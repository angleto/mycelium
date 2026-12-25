import { syntaxTree } from '@codemirror/language'
import { StateField, type EditorState, type Extension, type Range } from '@codemirror/state'
import { Decoration, type DecorationSet, EditorView } from '@codemirror/view'
import type { ImageUploadParent } from '../imageUpload'
import { isInlineLink } from './commands'
import { overlaps, revealedRanges, revealOwner } from './reveal'
import { changedBlocks, merge, type Extent } from './topBlocks'
import { ImageWidget, parseImageEmbed } from './widgets'

// The inline constructs livePreview.ts replaces that wrap a line break: an
// image whose source does (`![alt](u` and `)` on the next line are one image in
// the read view), and the title of a link, hidden with its destination.
//
// CodeMirror accepts a replacement across a line break from a StateField and
// refuses it from a plugin, with an exception out of the update that applies
// it, so one such image in a note stopped its editor (task cb1e0096). The
// plugin draws everything on one line, over the visible ranges only; these are
// rare, and this field draws them all. It is the split inlineMathPreview.ts
// makes for formulas, for the reason and with the walk over changed blocks
// recorded there.

type GetParent = () => ImageUploadParent | undefined

type Wrapped = Extent & {
  /** What the selection must touch to bring the source back. */
  owner: Extent
  image: boolean
}

type State = { found: Wrapped[]; deco: DecorationSet }

export function wrapsLine(state: EditorState, r: Extent): boolean {
  return state.doc.lineAt(r.from).to < r.to
}

/** The image at `r` as its picture, or null when its source is not one the app
 *  can draw, which leaves the source visible. */
export function picture(state: EditorState, r: Extent, getParent: GetParent): Range<Decoration> | null {
  const source = state.sliceDoc(r.from, r.to)
  const embed = parseImageEmbed(source)
  if (!embed) return null
  return Decoration.replace({ widget: new ImageWidget({ source, ...embed, getParent }) }).range(r.from, r.to)
}

function find(state: EditorState, within: Extent): Wrapped[] {
  const out: Wrapped[] = []
  syntaxTree(state).iterate({
    from: within.from,
    to: within.to,
    enter: (node) => {
      if (node.name !== 'Image' && node.name !== 'LinkTitle') return
      const image = node.name === 'Image'
      const link = node.node.parent
      const drawn = image || (link?.name === 'Link' && isInlineLink(state, link))
      if (drawn && wrapsLine(state, node)) {
        const { from, to } = node
        out.push({ from, to, image, owner: image ? { from, to } : revealOwner(state, node) })
      }
      return false
    },
  })
  return out
}

function draw(state: EditorState, found: Wrapped[], getParent: GetParent): DecorationSet {
  const revealed = revealedRanges(state)
  const out: Range<Decoration>[] = []
  for (const w of found) {
    if (overlaps(revealed, w.owner.from, w.owner.to)) continue
    const deco = w.image ? picture(state, w, getParent) : Decoration.replace({}).range(w.from, w.to)
    if (deco) out.push(deco)
  }
  return Decoration.set(out, true)
}

export function wrappedPreview(getParent: GetParent): Extension {
  return StateField.define<State>({
    create(state) {
      const found = find(state, { from: 0, to: state.doc.length })
      return { found, deco: draw(state, found, getParent) }
    },
    update(value, tr) {
      const { state } = tr
      const before = syntaxTree(tr.startState)
      const after = syntaxTree(state)
      if (!tr.docChanged && before === after) {
        if (!tr.selection || !value.found.length) return value
        return { found: value.found, deco: draw(state, value.found, getParent) }
      }
      const ch = tr.docChanged ? tr.changes : undefined
      const dirty = merge(changedBlocks(before, after, ch))
      const moved = (r: Extent) => (ch ? { from: ch.mapPos(r.from, 1), to: ch.mapPos(r.to, -1) } : r)
      const kept = value.found
        .filter((w) => !ch?.touchesRange(w.owner.from, w.owner.to))
        .map((w) => ({ ...w, ...moved(w), owner: moved(w.owner) }))
        .filter((w) => !dirty.some((d) => d.from <= w.to && d.to >= w.from))
      const found = [...kept, ...dirty.flatMap((d) => find(state, d))].sort((a, b) => a.from - b.from)
      if (!found.length && !value.found.length) return value
      return { found, deco: draw(state, found, getParent) }
    },
    provide: (f) => EditorView.decorations.from(f, (v) => v.deco),
  })
}
