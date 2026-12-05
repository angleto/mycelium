import { WidgetType, type EditorView } from '@codemirror/view'
import { createRoot, type Root } from 'react-dom/client'
import { createElement, type ReactNode } from 'react'
import Markdown, { type Components } from 'react-markdown'
import katex from 'katex'
import 'katex/dist/katex.min.css'
import i18n from '../../i18n'
import { Mermaid } from '../../components/Mermaid'
import { AttachmentImage } from './AttachmentImage'
import type { ImageUploadParent } from '../imageUpload'
import { readViewRehypePlugins, readViewRemarkPlugins } from '../readViewPlugins'
import { isPrefixCandidate } from '../prefixLookup'
import { EntityRef } from '../../components/EntityRef'
import type { RefKind } from '../entityTargets'

// A reference inside a rendered table cell is the same chip as everywhere
// else (EntityRef, task dd291bc6): the cell is rendered by the read view's
// own pipeline, so the read view's span and code handlers are reused here
// with the router-free chip, which is what lets a widget root with no router
// above it navigate (AppShell's interceptor).
const tableComponents: Components = {
  // A link inside a rendered table opens in a new tab, as in the read view: a
  // plain navigation would leave the editor with whatever was being written.
  a({ href, children }) {
    return createElement('a', { href, target: '_blank', rel: 'noopener noreferrer' }, children)
  },
  // Inline code only (a fenced block carries a `language-` class): the
  // backticked code of ADR-0038, a chip once it is known to name something.
  code({ className, children }) {
    if (!className && typeof children === 'string' && isPrefixCandidate(children.trim())) {
      const code = children.trim().toLowerCase()
      return createElement(EntityRef, { code, written: code, fallback: 'code' })
    }
    return createElement('code', { className }, children)
  },
  // A written `@` reference or a person, as remarkEntityRefs marks them.
  span({ node, children, ...rest }) {
    const props = (node?.properties ?? {}) as Record<string, unknown>
    const written = typeof children === 'string' ? children : String(children ?? '')
    const code = props.dataEntityRef
    if (typeof code === 'string' && code) {
      const kind = props.dataEntityKind
      return createElement(EntityRef, {
        code,
        kind: kind === 'task' || kind === 'note' || kind === 'tag' ? kind : null,
        written,
      })
    }
    const handle = props.dataEntityHandle
    if (typeof handle === 'string' && handle) {
      return createElement(EntityRef, {
        code: handle,
        kind: 'user',
        written,
        quiet: props.dataEntityTyped !== 'user',
      })
    }
    // Every other span (KaTeX draws formulas out of them) keeps its props.
    return createElement('span', rest, children)
  },
}

// The block widgets the live-preview layer puts in place of a construct's
// source: a rendered diagram, a typeset formula, a real table.
//
// Every one of them obeys the same three rules.
//
// `eq()` keys on the SOURCE SLICE the widget was built from. CodeMirror
// reuses a widget whose `eq` says it is unchanged, so without this a
// keystroke anywhere in the document would tear down and rebuild every
// diagram on screen -- mermaid would re-parse and re-render each one, and
// the page would visibly flash.
//
// `ignoreEvent()` returns true, so clicking inside a widget does not move
// the editor selection into a position that does not exist in the document.
//
// `destroy()` releases whatever the widget holds. For the React-backed ones
// that means unmounting the root, and it has to happen in a microtask:
// React refuses a synchronous unmount from inside a commit, which is exactly
// where CodeMirror calls destroy from.

const roots = new WeakMap<HTMLElement, Root>()

/**
 * Click a widget to get its source back.
 *
 * A widget stands where several lines of markdown would be, and it is
 * `contentEditable=false`, so without this there is no way to put the caret
 * inside a rendered table, diagram or formula -- and with no caret there,
 * `tableAt` never matches and Tab, +row, +col, delete-table and re-align all
 * stop existing.
 *
 * It dispatches a SELECTION and nothing else. The shared reveal
 * (reveal.ts) then shows that block's source, so there is exactly one reveal
 * rule and no second one for the two layers to disagree about. Never a
 * document change: what comes back is the bytes that were always there.
 *
 * `ignoreEvent()` staying true is not in tension with this. It tells
 * CodeMirror not to interpret the event as its own; this listener is ours and
 * still runs.
 */
function revealOnClick(dom: HTMLElement, view: EditorView): void {
  dom.title = i18n.t('editor.revealBlock')
  dom.addEventListener('mousedown', (event) => {
    // The PRIMARY button only. Preventing the default on a secondary click
    // suppresses the context menu, so right-clicking a diagram to copy it
    // would do nothing but move the caret.
    if (event.button !== 0) return
    // The widget's own controls (the image viewer's corner button) keep
    // their press: the button is what a person aims at to open the viewer
    // without losing the rendered view, and revealing the source under it
    // would unmount the button before its click arrives.
    if (event.target instanceof Element && event.target.closest('[data-viewer-trigger]')) return
    // A chip in a rendered table cell, and its bar of actions, are not a
    // request for the table's source: the chip's click belongs to the AppShell
    // interceptor, the bar's buttons to themselves.
    if (event.target instanceof Element && event.target.closest('[data-entity-ref-root]')) return
    event.preventDefault()
    view.dispatch({ selection: { anchor: view.posAtDOM(dom) } })
    view.focus()
  })
}

/** A widget whose content is a React element rendered into its own root. */
abstract class ReactWidget extends WidgetType {
  /** Identity for `eq`: the source this widget was built from. */
  abstract readonly key: string
  protected abstract render(): ReactNode
  protected abstract className: string
  /** Whether this widget stands IN PLACE of its source (so clicking it has to
   *  bring the source back) or merely beside it, which is what a diagram or a
   *  formula does while its fence is being edited. */
  readonly replaces: boolean

  constructor(replaces = true) {
    super()
    this.replaces = replaces
  }

  eq(other: WidgetType): boolean {
    return (
      other instanceof ReactWidget &&
      other.constructor === this.constructor &&
      other.key === this.key &&
      other.replaces === this.replaces
    )
  }

  toDOM(view: EditorView): HTMLElement {
    const dom = document.createElement('div')
    dom.className = this.className
    dom.contentEditable = 'false'
    const root = createRoot(dom)
    roots.set(dom, root)
    root.render(this.render())
    if (this.replaces) revealOnClick(dom, view)
    return dom
  }

  destroy(dom: HTMLElement): void {
    const root = roots.get(dom)
    if (!root) return
    roots.delete(dom)
    queueMicrotask(() => root.unmount())
  }

  ignoreEvent(): boolean {
    return true
  }
}

/** A ```mermaid fence, as its diagram. */
export class MermaidWidget extends ReactWidget {
  protected className = 'cm-md-widget cm-md-mermaid'
  // Explicit field rather than a parameter property: this project builds
  // with ``erasableSyntaxOnly``, which rules out the shorthand.
  readonly key: string

  constructor(key: string, replaces = true) {
    super(replaces)
    this.key = key
  }

  protected render(): ReactNode {
    // ``createElement`` rather than JSX so this module can be a plain .ts
    // file. A .tsx exporting classes and helpers instead of components trips
    // react-refresh/only-export-components, and splitting the widgets across
    // two files to satisfy a lint rule would be worse than one call.
    return createElement(Mermaid, { code: this.key })
  }
}

/** A formula, typeset: a `$$ … $$` block, or an inline `$ … $` when
 *  `display` is false. No React: KaTeX renders straight into a node, so a
 *  root would be pure overhead. */
export class MathWidget extends WidgetType {
  readonly tex: string
  readonly replaces: boolean
  readonly display: boolean

  constructor(tex: string, replaces = true, display = true) {
    super()
    this.tex = tex
    this.replaces = replaces
    this.display = display
  }

  eq(other: WidgetType): boolean {
    return (
      other instanceof MathWidget &&
      other.tex === this.tex &&
      other.replaces === this.replaces &&
      other.display === this.display
    )
  }

  toDOM(view: EditorView): HTMLElement {
    // A block formula is a div on its own line; an inline one is a span that
    // flows with the text around it, or it would break the line it sits in.
    const dom = document.createElement(this.display ? 'div' : 'span')
    dom.className = this.display ? 'cm-md-widget cm-md-math' : 'cm-md-widget cm-md-math-inline'
    dom.contentEditable = 'false'
    try {
      katex.render(this.tex, dom, {
        displayMode: this.display,
        throwOnError: false,
        output: 'htmlAndMathml',
        strict: 'ignore',
      })
    } catch {
      // A half-typed formula is the normal case while writing, not an error
      // worth a red box: fall back to the source the author is editing.
      dom.textContent = this.display ? `$$${this.tex}$$` : `$${this.tex}$`
      dom.classList.add('cm-md-math--error')
    }
    if (this.replaces) revealOnClick(dom, view)
    return dom
  }

  ignoreEvent(): boolean {
    return true
  }
}

/**
 * Flip `[ ]` <-> `[x]` at `at`, writing the ONE character between the
 * brackets. Re-read from the document rather than carried on the widget:
 * a widget may have been built many keystrokes before it is clicked, and
 * the only thing that says what is there now is the document.
 */
function toggleTaskAt(view: EditorView, at: number): void {
  const found = /^\[([ xX])\]$/.exec(view.state.sliceDoc(at, at + 3))
  // Not a marker: the position moved under us (a concurrent change, a
  // widget clicked after its decoration was rebuilt). Write nothing rather
  // than one character into the middle of someone's prose.
  if (!found) return
  view.dispatch({
    changes: { from: at + 1, to: at + 2, insert: found[1] === ' ' ? 'x' : ' ' },
    userEvent: 'input.toggleTask',
  })
}

/**
 * A GFM task marker (`[ ]` / `[x]`), as the checkbox it draws.
 *
 * The only widget here that WRITES, and the exception is narrow enough to
 * state exactly. The live-preview layer never dispatches a document change
 * to DISPLAY something -- a layer that rewrote the source to render it
 * would have reinvented the serializer this substrate exists to delete.
 * A click on this box is not display, it is input: the same single
 * character the user would type between the brackets, through the same
 * history, so undo takes it back like any keystroke.
 *
 * Inert was the alternative, and it is what every other widget here does
 * (click it, get the source back, edit that). For a checklist it is the
 * wrong answer: a checkbox drawn next to an item is a control, and one
 * that answers a click by turning into `[ ]` is a picture of a control.
 */
export class TaskBoxWidget extends WidgetType {
  readonly checked: boolean

  constructor(checked: boolean) {
    super()
    this.checked = checked
  }

  eq(other: WidgetType): boolean {
    return other instanceof TaskBoxWidget && other.checked === this.checked
  }

  toDOM(view: EditorView): HTMLElement {
    const box = document.createElement('input')
    box.type = 'checkbox'
    box.checked = this.checked
    box.className = 'cm-md-taskbox'
    // As every widget here: not part of the editable text, so the caret
    // cannot land inside it and the DOM observer never reads it as input.
    // It is therefore a MOUSE control; the keyboard path to the same
    // change is the source itself, which the reveal rule puts back under
    // the caret as `[ ]` the moment it reaches the item.
    box.contentEditable = 'false'
    box.title = i18n.t('editor.taskToggle')
    box.setAttribute('aria-label', i18n.t('editor.taskToggle'))
    box.addEventListener('click', (event) => {
      // The document is the state; the box only draws it. Letting the
      // browser flip `checked` as well would leave the DOM asserting a
      // tick the source does not carry whenever the change is refused
      // (a read-only state) or the position no longer holds a marker.
      event.preventDefault()
      toggleTaskAt(view, view.posAtDOM(box))
    })
    return box
  }

  ignoreEvent(): boolean {
    return true
  }
}

/** Split a GFM table row into cells, honouring `\|` escapes.
 *  An unescaped pipe separates; `\|` is a literal pipe inside a cell. This
 *  is the case the tiptap serializer got wrong (it unescaped the pipe and
 *  the row gained a cell, destroying the last one). */
export function splitRow(line: string): string[] {
  const cells: string[] = []
  let cur = ''
  let i = 0
  // Leading and trailing pipes are optional delimiters, not empty cells.
  let s = line.trim()
  if (s.startsWith('|')) s = s.slice(1)
  if (s.endsWith('|') && !s.endsWith('\\|')) s = s.slice(0, -1)
  while (i < s.length) {
    const c = s[i]
    if (c === '\\' && s[i + 1] === '|') {
      cur += '|'
      i += 2
      continue
    }
    if (c === '|') {
      cells.push(cur.trim())
      cur = ''
      i += 1
      continue
    }
    cur += c
    i += 1
  }
  cells.push(cur.trim())
  return cells
}

/**
 * The inverse of `splitRow`'s unescaping.
 *
 * `splitRow` turns `\|` into a literal `|` so a cell reads as its text. Any
 * path that JOINS cells back into a row has to undo that, or the pipe
 * separates and the row silently gains a cell: `| a \| b | escaped |`
 * becomes a three-cell row against a two-column delimiter and the last cell
 * is destroyed. That is precisely the corruption the retired serializer
 * shipped (see the note at the top of tableCommands.ts).
 */
export function escapeCell(cell: string): string {
  return cell.replace(/\|/g, '\\|')
}

/** Column alignments from a GFM delimiter row. */
export function rowAlignments(delim: string): ('left' | 'center' | 'right' | null)[] {
  return splitRow(delim).map((c) => {
    const left = c.startsWith(':')
    const right = c.endsWith(':')
    if (left && right) return 'center'
    if (right) return 'right'
    if (left) return 'left'
    return null
  })
}

/** A GFM table, as the reader draws it.
 *
 *  The cells hold inline markup: emphasis, code, links and `$…$` formulas.
 *  A first version wrote each cell with `textContent`, on the argument that
 *  showing the markup was honest because clicking in gives the source anyway.
 *  In practice a table of formulas read as a wall of `$(a,b) \in D$` and
 *  `**Regge**` in the visual mode while the read view typeset them, and the
 *  editor is where notes are read most.
 *
 *  So the table goes through the read view's own parser and plugin lists
 *  (readViewPlugins.ts), not through a second inline renderer written for
 *  the editor: what counts as a formula or a pipe escape is then the same in
 *  both views by construction, which is what inlineMath.test.ts holds the
 *  rest of the editor to. Raw HTML stays disabled and react-markdown's URL
 *  filter stays on, as in the read view. It renders in its own React root,
 *  as the diagram and the image do. What it does not carry is the read
 *  view's router: an id in backticks becomes the editor's own chip
 *  (`data-entity-prefix`), which the AppShell interceptor routes. */
export class TableWidget extends ReactWidget {
  protected className = 'cm-md-widget cm-md-table'
  readonly key: string

  constructor(source: string) {
    super()
    this.key = source
  }

  protected render(): ReactNode {
    return createElement(
      Markdown,
      {
        remarkPlugins: readViewRemarkPlugins,
        rehypePlugins: readViewRehypePlugins,
        components: tableComponents,
      },
      this.key,
    )
  }
}

/**
 * An `![alt](src "title")` embed, as the image.
 *
 * `eq()` keys on the whole source slice, so a widget survives a keystroke
 * elsewhere untouched; the refcounted blob cache then never re-fetches. What
 * it does NOT protect against is the caret moving onto the image's own line,
 * which reveals the source and destroys the widget for real -- that is what
 * `attachmentRetain` is for.
 */
export class ImageWidget extends ReactWidget {
  protected className = 'cm-md-widget-inline'
  readonly key: string
  private readonly src: string
  private readonly alt: string
  private readonly title: string | undefined
  private readonly getParent: () => ImageUploadParent | undefined

  constructor(opts: {
    source: string
    src: string
    alt: string
    title?: string
    getParent: () => ImageUploadParent | undefined
  }) {
    super()
    this.key = opts.source
    this.src = opts.src
    this.alt = opts.alt
    this.title = opts.title
    this.getParent = opts.getParent
  }

  protected render(): ReactNode {
    return createElement(AttachmentImage, {
      src: this.src,
      alt: this.alt,
      title: this.title,
      parent: this.getParent(),
    })
  }
}

// `![alt](dest "title")`, whole and on one line. Deliberately the same shape
// the rest of the app parses (attachmentRef.ts): a bracket-free-or-escaped
// label, an optional angle-bracketed destination, an optional quoted title.
const IMAGE_RE =
  /^!\[((?:\\[\s\S]|[^\\\]\n])*)\]\(\s*(<[^<>\n]*>|[^\s()]*)\s*(?:"([^"\n]*)"|'([^'\n]*)')?\s*\)$/

/** Decompose an image embed, or null when the slice is not exactly one. */
export function parseImageEmbed(
  source: string,
): { src: string; alt: string; title?: string } | null {
  const m = IMAGE_RE.exec(source)
  if (!m) return null
  const dest = m[2].startsWith('<') && m[2].endsWith('>') ? m[2].slice(1, -1) : m[2]
  return {
    src: dest.replace(/\\([\s\S])/g, '$1'),
    alt: m[1].replace(/\\([\s\S])/g, '$1'),
    title: m[3] ?? m[4],
  }
}


/**
 * A resolved reference in the visual editor, as the one chip (EntityRef).
 *
 * Inline, and ATOMIC (entityRefWidgets.ts lists it in `atomicRanges`): the
 * caret steps over it as over one character and Backspace deletes it whole,
 * which is what a person expects of something that reads as a name rather
 * than as eight hex digits. Its source comes back when a selection is made
 * across it, or when the caret is put strictly inside the code by other
 * means (the reveal rule of ADR-0055, made strict for this construct).
 *
 * `ignoreEvent()` is true: a press on the chip is a navigation (AppShell's
 * interceptor), a press on its bar is the bar's, and neither may move the
 * caret into the middle of the code.
 */
export class EntityRefWidget extends WidgetType {
  readonly code: string
  readonly kind: RefKind | null
  readonly written: string

  constructor(code: string, kind: RefKind | null, written: string) {
    super()
    this.code = code
    this.kind = kind
    this.written = written
  }

  eq(other: WidgetType): boolean {
    return (
      other instanceof EntityRefWidget &&
      other.code === this.code &&
      other.kind === this.kind &&
      other.written === this.written
    )
  }

  toDOM(): HTMLElement {
    const dom = document.createElement('span')
    dom.className = 'cm-md-entity-ref'
    dom.contentEditable = 'false'
    const root = createRoot(dom)
    roots.set(dom, root)
    root.render(createElement(EntityRef, { code: this.code, kind: this.kind, written: this.written }))
    return dom
  }

  destroy(dom: HTMLElement): void {
    const root = roots.get(dom)
    if (!root) return
    roots.delete(dom)
    queueMicrotask(() => root.unmount())
  }

  ignoreEvent(): boolean {
    return true
  }
}
