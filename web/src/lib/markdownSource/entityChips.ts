import { syntaxTree } from '@codemirror/language'
import { StateEffect, StateField, type EditorState, type Extension, type Range } from '@codemirror/state'
import { Decoration, type DecorationSet, EditorView, ViewPlugin, type ViewUpdate } from '@codemirror/view'
import i18n from '../../i18n'
import {
  getCachedLookup,
  isPrefixCandidate,
  lookupPrefix,
  RESOLVE_ID,
  type LookupMatch,
  type LookupOut,
} from '../prefixLookup'

// Clickable chips for a backticked UUID prefix (`91cf6aaa`), the ADR-0038
// convention that roadmap and planning notes are written in.
//
// The classification (`resolutionFromLookup`) and the cache (`prefixLookup`)
// are the ones the WYSIWYG version used and the read-side renderer uses.
// What changed is only the substrate: hits come from the markdown syntax
// tree instead of a ProseMirror walk, and the async resolution arrives as a
// StateEffect instead of a meta transaction.
//
// Navigation is deliberately NOT here. The decoration stamps
// `data-entity-prefix` and the global capture-phase interceptor in AppShell
// resolves and routes it. A chip is not an anchor, so there is nothing for
// the router to bind: one interceptor, no per-editor wiring. It is the only
// target that interceptor has left.

export type Resolution = {
  state: 'loading' | 'resolved' | 'closed' | 'unresolved'
  title: string | null
  /** On the archive shelf. Orthogonal to ``state``: an archived entity
   *  resolves like any other (``RESOLVE_ID``), it is only SHOWN as shelved
   *  -- hiding it would render the chip identical to a dangling prefix. */
  archived: boolean
}

/** One resolved prefix, pushed in when its lookup settles. */
const setResolution = StateEffect.define<{ prefix: string; res: Resolution }>()

export type Hit = { from: number; to: number; prefix: string }

/**
 * Every inline code span whose content is a resolvable prefix.
 *
 * Over the WHOLE document rather than the viewport: the resolver pump below
 * warms the shared lookup cache, which is also what makes a click on a chip
 * navigate instantly, and a chip scrolled out of sight is exactly the one
 * whose lookup is worth having ready. The scan is cheap and only reruns when
 * the document changes.
 *
 * Exported for the agreement test with the server's reference extractor
 * (web/src/shared/fixtures/body_references.json, ADR-0073): the two must read
 * the same bodies the same way, and a disagreement is a failing test.
 */
export function collectHits(state: EditorState): Hit[] {
  const hits: Hit[] = []
  // ``state.doc.sliceString``, not a slice of ``sliceDoc()``: the joined
  // string carries the document's line separator, which is two characters in
  // a CRLF body while every position counts a line break as one. Slicing it
  // drifted by one per line, so no chip after the first line of a CRLF body
  // was decorated (found by the agreement corpus, ADR-0073).
  const doc = state.doc
  syntaxTree(state).iterate({
    enter: (node) => {
      if (node.name !== 'InlineCode') return
      // Between the delimiters: the marks are the first and last children.
      let from = node.from
      let to = node.to
      for (let c = node.node.firstChild; c; c = c.nextSibling) {
        if (c.name !== 'CodeMark') continue
        if (c.from === node.from) from = c.to
        if (c.to === node.to) to = c.from
      }
      if (to <= from) return
      const raw = doc.sliceString(from, to)
      const trimmed = raw.trim()
      if (!isPrefixCandidate(trimmed)) return
      const lead = raw.length - raw.trimStart().length
      hits.push({
        from: from + lead,
        to: from + lead + trimmed.length,
        prefix: trimmed.toLowerCase(),
      })
    },
  })
  return hits
}

export function resolutionFromLookup(res: LookupOut | null): Resolution {
  if (!res || res.matches.length === 0) {
    return { state: 'unresolved', title: null, archived: false }
  }
  const primary: LookupMatch = res.matches.find((m) => m.kind === 'task') ?? res.matches[0]
  const closed = primary.kind === 'task' && primary.is_terminal === true
  return {
    state: closed ? 'closed' : 'resolved',
    title: primary.title?.trim() || null,
    archived: primary.is_archived,
  }
}

/**
 * How a prefix chip looks: its classes and its hover title.
 *
 * Shared by the decoration over the source (below) and by the table widget,
 * which draws cells outside the source and so cannot be decorated. One
 * function, so a chip inside a table and one in a paragraph cannot drift
 * apart in what "closed" or "archived" looks like.
 */
export function chipLook(prefix: string, r: Resolution | undefined): { cls: string; title: string } {
  const cls = ['entity-ref']
  let title = prefix
  if (!r || r.state === 'loading') {
    cls.push('entity-ref--loading')
  } else if (r.state === 'unresolved') {
    cls.push('entity-ref--unresolved')
  } else {
    cls.push('entity-ref--resolved')
    if (r.state === 'closed') cls.push('entity-ref--closed')
    if (r.title) title = r.title
    if (r.archived) {
      cls.push('entity-ref--archived')
      // The i18next instance directly, not the React hook: this runs
      // inside a CodeMirror state field. The tooltip is built when the
      // resolution arrives, so a language switch reaches it at the next
      // document change -- acceptable for a hover label, and the reason
      // the visible signal is the class and not this string.
      title = `${title} (${i18n.t('common.archived')})`
    }
  }
  return { cls: cls.join(' '), title }
}

function build(hits: Hit[], resolved: Map<string, Resolution>): DecorationSet {
  const out: Range<Decoration>[] = []
  for (const h of hits) {
    const { cls, title } = chipLook(h.prefix, resolved.get(h.prefix))
    out.push(
      Decoration.mark({
        class: cls,
        attributes: { title, 'data-entity-prefix': h.prefix },
      }).range(h.from, h.to),
    )
  }
  return Decoration.set(out, true)
}

type ChipState = { hits: Hit[]; resolved: Map<string, Resolution>; deco: DecorationSet }

const chipField = StateField.define<ChipState>({
  create(state) {
    const hits = collectHits(state)
    const resolved = new Map<string, Resolution>()
    return { hits, resolved, deco: build(hits, resolved) }
  },
  update(value, tr) {
    let resolved = value.resolved
    let touched = false
    for (const e of tr.effects) {
      if (!e.is(setResolution)) continue
      if (!touched) {
        resolved = new Map(resolved)
        touched = true
      }
      resolved.set(e.value.prefix, e.value.res)
    }
    if (!tr.docChanged && !touched) return value
    // Re-scan only when the text changed. A resolution arriving does not
    // move a chip, and re-parsing on every lookup would be pure waste.
    const hits = tr.docChanged ? collectHits(tr.state) : value.hits
    return { hits, resolved, deco: build(hits, resolved) }
  },
  provide: (f) => EditorView.decorations.from(f, (v) => v.deco),
})

/** Warms the shared lookup cache for every prefix in the document and feeds
 *  each answer back in. One request per distinct prefix per editor. */
const resolverPump = ViewPlugin.fromClass(
  class {
    private requested = new Set<string>()
    // Explicit field: this project builds with ``erasableSyntaxOnly``, which
    // rules out a parameter property.
    private readonly view: EditorView

    constructor(view: EditorView) {
      this.view = view
      this.pump()
    }

    update(u: ViewUpdate) {
      if (u.docChanged) this.pump()
    }

    private pump() {
      const st = this.view.state.field(chipField, false)
      if (!st) return
      for (const h of st.hits) {
        if (this.requested.has(h.prefix) || st.resolved.has(h.prefix)) continue
        this.requested.add(h.prefix)
        const deliver = (res: LookupOut | null) => {
          // The view may be gone by the time a lookup answers; dispatching
          // into a destroyed view throws.
          try {
            this.view.dispatch({
              effects: setResolution.of({ prefix: h.prefix, res: resolutionFromLookup(res) }),
            })
          } catch {
            // The editor was destroyed mid-flight. Nothing to update.
          }
        }
        const cached = getCachedLookup(h.prefix, RESOLVE_ID)
        if (cached) deliver(cached)
        else void lookupPrefix(h.prefix, RESOLVE_ID).then(deliver).catch(() => {})
      }
    }
  },
)

/** Clickable chips for backticked UUID prefixes. Presentational: it adds
 *  decorations and never dispatches a document change. */
export function entityChips(): Extension {
  return [chipField, resolverPump]
}
