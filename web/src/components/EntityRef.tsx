import { useEffect, useLayoutEffect, useRef, useState, type FocusEvent, type PointerEvent, type RefObject } from 'react'
import { useTranslation } from 'react-i18next'
import { formatAtRef } from '../lib/prefixLookup'
import { cachedTarget, resolveTarget, type RefKind, type Resolved, type Target } from '../lib/entityTargets'
import { openEntity } from '../lib/open'
import { PinButton } from './PinButton'

// The one chip a written reference shows as (task dd291bc6), wherever it is:
// the read view, a comment, the visual editor's paragraphs and its table
// cells. Before this there were three, and they diverged: a router Link in
// the reader, a styled mark over the source in the editor, a code element in
// a cell, each with its own idea of what a closed task or a broken reference
// looks like.
//
// It renders no router Link, on purpose. A widget in the editor is its own
// React root with no router above it, so the chip is a plain anchor with the
// route in `href` and in `data-entity-route`: the capture-phase interceptor
// in AppShell turns an ordinary click into an in-app navigation, and lets a
// Cmd/Ctrl/Shift click or a middle click reach the browser, which opens the
// `href` in a new tab. One element, one behaviour, in every root.
//
// In the visual editor (`editing`) the chip is NOT a link: it is a reference
// being written, and a click on it opens its source to edit, as a click on
// any other construct does (entityRefWidgets.ts). There it renders a span
// with no href, so neither the browser nor the AppShell interceptor can
// leave the page from it.
//
// Outside the editor a click on the chip opens the task or the note the way
// everything opens one (ADR-0099): a dialog over the page, with an address.
//
// The bar of actions sits OVER the text, so showing it never moves a line:
// the eye opens that same dialog (the only way to open it from the editor,
// where a press edits the chip), then pin and copy. It shows on hover after
// a short delay and at once on keyboard focus anywhere in the chip.
//
// It is a popover, in the browser's top layer, placed against the chip in
// viewport coordinates. Positioned absolutely inside the chip it was laid
// out in the chip's own containing blocks, and the editor's scroller clips
// what overflows it: on a reference in the first line, or in a table cell,
// the bar opened under the editor's edge and could not be clicked. The top
// layer is above every clip and every z-index, dialogs included, and the bar
// stays where it was in the DOM: inside the chip's root, so Tab still moves
// from the chip into its buttons, focus and pointer boundaries still see one
// element, and the editor still knows a press on the bar is the bar's
// (widgets.ts, ignoreEvent).

const SHOW_AFTER_MS = 350
// Long enough to cross the gap between the chip and the bar.
const HIDE_AFTER_MS = 150
const GAP_PX = 6

/** Places the bar above the chip's first line box (below it when there is
 *  no room above), inside the viewport. */
function place(chip: HTMLElement, bar: HTMLElement): void {
  const line = chip.getClientRects()[0] ?? chip.getBoundingClientRect()
  const b = bar.getBoundingClientRect()
  const above = line.top - b.height - GAP_PX
  const top = above >= GAP_PX ? above : line.bottom + GAP_PX
  const left = Math.max(GAP_PX, Math.min(line.left, window.innerWidth - b.width - GAP_PX))
  bar.style.top = `${Math.round(top)}px`
  bar.style.left = `${Math.round(left)}px`
}

/** Whether the bar is open, and the handlers on the chip's root that open
 *  and close it. A pointer leaving closes it only with no focus inside. */
function useBar(
  root: RefObject<HTMLElement | null>,
  chip: RefObject<HTMLElement | null>,
  bar: RefObject<HTMLElement | null>,
) {
  const [open, setOpen] = useState(false)
  const timer = useRef<number | undefined>(undefined)
  const after = (ms: number, fn: () => void) => {
    window.clearTimeout(timer.current)
    timer.current = window.setTimeout(fn, ms)
  }
  const focusInside = () => root.current?.contains(document.activeElement) ?? false

  useEffect(() => () => window.clearTimeout(timer.current), [])

  useLayoutEffect(() => {
    const el = bar.current
    const anchor = chip.current
    if (!open || !el || !anchor) return
    // Not in every DOM (jsdom has no popovers): there the class alone shows it.
    const popover = typeof el.showPopover === 'function'
    if (popover && !el.matches(':popover-open')) el.showPopover()
    const follow = () => place(anchor, el)
    follow()
    window.addEventListener('scroll', follow, true)
    window.addEventListener('resize', follow)
    return () => {
      window.removeEventListener('scroll', follow, true)
      window.removeEventListener('resize', follow)
      if (popover && el.matches(':popover-open')) el.hidePopover()
    }
  }, [open, bar, chip])

  return {
    open,
    close: () => {
      window.clearTimeout(timer.current)
      setOpen(false)
    },
    handlers: {
      onPointerEnter: (e: PointerEvent) => {
        if (e.pointerType !== 'touch') after(SHOW_AFTER_MS, () => setOpen(true))
      },
      onPointerLeave: () => {
        after(HIDE_AFTER_MS, () => {
          if (!focusInside()) setOpen(false)
        })
      },
      onFocus: () => {
        window.clearTimeout(timer.current)
        setOpen(true)
      },
      onBlur: (e: FocusEvent) => {
        if (!root.current?.contains(e.relatedTarget as Node | null)) {
          window.clearTimeout(timer.current)
          setOpen(false)
        }
      },
    },
  }
}

const GLYPH: Record<RefKind, string> = { task: '✓', note: '◆', tag: '#', user: '@' }

function useTarget(code: string, kind: RefKind | null): Resolved {
  const key = `${kind ?? ''}:${code}`
  // Keyed on the reference, so a chip whose code changes under it (a widget
  // root re-rendered, a body edited) reads the new code's answer at once
  // rather than the old one's for a frame.
  const [got, setGot] = useState<{ key: string; res: Resolved }>(() => ({
    key,
    res: cachedTarget(code, kind),
  }))
  const res = got.key === key ? got.res : cachedTarget(code, kind)
  useEffect(() => {
    if (res !== undefined) return
    let alive = true
    void resolveTarget(code, kind).then((t) => {
      if (alive) setGot({ key, res: t })
    })
    return () => {
      alive = false
    }
  }, [key, code, kind, res])
  return res
}

/** What the copy button puts on the clipboard: the reference as ADR-0096
 *  writes it, typed when it was written typed. */
function copyText(t: Target, written: RefKind | null): string {
  if (t.kind === 'user') return written === 'user' ? `@user:${t.handle}` : `@${t.handle}`
  if (t.kind === 'tag') return formatAtRef(t.id, 'tag')
  return formatAtRef(t.id, written === 'task' || written === 'note' ? written : null)
}

export type EntityRefProps = {
  /** The hex code for a task, a note or a tag; the handle for a person. */
  code: string
  /** The type written before the code, or null for the short form. */
  kind?: RefKind | null
  /** The reference as written, shown while it resolves and when it names
   *  nothing. */
  written: string
  /** How an unresolved reference looks: as the text written (the `@` form),
   *  or as code (the backticked form of ADR-0038, which is code to the eye
   *  until it is known to be a reference). */
  fallback?: 'text' | 'code'
  /** An untyped `@handle` that names nobody is ordinary text (`@media`), not
   *  a broken reference: shown as written, unstyled. */
  quiet?: boolean
  /** In the visual editor: the chip is no link, a click edits it. */
  editing?: boolean
}

export function EntityRef({
  code,
  kind = null,
  written,
  fallback = 'text',
  quiet = false,
  editing = false,
}: EntityRefProps) {
  const { t } = useTranslation()
  const res = useTarget(code, kind)
  if (res === undefined || res === null) {
    if (quiet) return <>{written}</>
    const state = res === undefined ? 'pending' : 'unresolved'
    if (fallback === 'code') {
      return <code className={`md-prefix md-prefix--${state}`}>{written}</code>
    }
    return (
      <span className={`md-ref md-ref--${state}`} title={res === null ? t('eref.broken') : undefined}>
        {written}
      </span>
    )
  }
  return <Chip target={res} written={written} writtenKind={kind} code={code} editing={editing} />
}

function Chip({
  target,
  written,
  writtenKind,
  code,
  editing,
}: {
  target: Target
  written: string
  writtenKind: RefKind | null
  code: string
  editing: boolean
}) {
  const { t } = useTranslation()
  const rootRef = useRef<HTMLSpanElement>(null)
  const barRef = useRef<HTMLSpanElement>(null)
  // The chip is a link or a span; the bar anchors on whichever is mounted.
  const anchorRef = useRef<HTMLElement | null>(null)
  const setAnchor = (el: HTMLElement | null) => {
    anchorRef.current = el
  }
  const bar = useBar(rootRef, anchorRef, barRef)

  const cls =
    'chip md-prefix-chip eref__chip' +
    ` eref__chip--${target.kind}` +
    (target.kind === 'task' && target.closed ? ' chip--task-closed' : '') +
    (target.kind === 'task' && !target.closed && target.stateName ? ' chip--task-open' : '') +
    ((target.kind === 'task' || target.kind === 'note') && target.archived ? ' chip--archived' : '')

  const kindWord =
    target.kind === 'user' ? t(target.agent ? 'eref.agent' : 'eref.person') : t(`eref.${target.kind}`)
  const title = `${kindWord}: ${target.label} (${written})`

  const body = (
    <>
      <span className="chip__glyph" aria-hidden="true">
        {GLYPH[target.kind]}
      </span>
      <span className="chip__label">{target.label}</span>
      {target.kind === 'task' && target.stateName && (
        <span className="chip__state"> ({target.stateName})</span>
      )}
      {(target.kind === 'task' || target.kind === 'note') && target.archived && (
        <span className="chip__state"> ({t('common.archived')})</span>
      )}
      {'others' in target && target.others > 0 && (
        <span className="chip__more" title={t('eref.others', { count: target.others })}>
          {' '}
          +{target.others}
        </span>
      )}
    </>
  )

  // The attributes the AppShell interceptor routes on. `data-entity-prefix`
  // stays for the tests and the editor's mark layer, which key on it.
  const markAttrs =
    target.kind === 'user'
      ? {}
      : {
          ...(target.kind !== 'tag' ? { 'data-entity-prefix': code } : {}),
          ...(writtenKind ? { 'data-entity-kind': writtenKind } : {}),
        }
  const route = target.kind === 'user' ? null : target.route

  return (
    <span className="eref" data-entity-ref-root="" ref={rootRef} {...bar.handlers}>
      {route && !editing ? (
        <a ref={setAnchor} className={cls} title={title} href={route} data-entity-route={route} {...markAttrs}>
          {body}
        </a>
      ) : (
        <span ref={setAnchor} className={cls} title={title} tabIndex={target.kind === 'user' ? 0 : -1} {...markAttrs}>
          {body}
        </span>
      )}
      <span
        ref={barRef}
        popover="manual"
        className={bar.open ? 'eref__bar eref__bar--open' : 'eref__bar'}
        role="toolbar"
        aria-label={t('eref.actions')}
      >
        {(target.kind === 'task' || target.kind === 'note') && (
          <button
            type="button"
            className="btn--ghost btn--sm eref__btn"
            aria-label={t('common.peek')}
            title={t('common.peek')}
            onClick={() => {
              bar.close()
              openEntity({ kind: target.kind, id: target.id })
            }}
          >
            <span aria-hidden="true">👁</span>
          </button>
        )}
        {(target.kind === 'task' || target.kind === 'note') && (
          <PinButton kind={target.kind} id={target.id} />
        )}
        <CopyButton text={copyText(target, writtenKind)} />
      </span>
    </span>
  )
}

function CopyButton({ text }: { text: string }) {
  const { t } = useTranslation()
  const [done, setDone] = useState<'copied' | 'failed' | null>(null)
  useEffect(() => {
    if (!done) return
    const h = setTimeout(() => setDone(null), 1500)
    return () => clearTimeout(h)
  }, [done])
  const label = done === 'copied' ? t('eref.copied') : done === 'failed' ? t('eref.copyFailed') : t('eref.copy')
  return (
    <button
      type="button"
      className="btn--ghost btn--sm eref__btn"
      aria-label={label}
      title={`${label}: ${text}`}
      onClick={() => {
        void navigator.clipboard
          ?.writeText(text)
          .then(() => setDone('copied'))
          .catch(() => setDone('failed'))
      }}
    >
      <span aria-hidden="true">{done === 'copied' ? '✓' : '⧉'}</span>
      <span className="sr-only" role="status">
        {done ? label : ''}
      </span>
    </button>
  )
}
