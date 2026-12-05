import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type RefObject,
} from 'react'
import { createPortal } from 'react-dom'
import { useTranslation } from 'react-i18next'
import { formatAtRef } from '../lib/prefixLookup'
import {
  cachedTarget,
  loadPreview,
  resolveTarget,
  type Preview,
  type RefKind,
  type Resolved,
  type Target,
} from '../lib/entityTargets'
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
// The bar of actions (preview, pin, copy) sits OVER the text, absolutely
// positioned, so showing it never moves a line. It shows on hover after a
// short delay and on keyboard focus anywhere in the chip, both in CSS: there
// is no hover state to get stuck when a pointer leaves faster than an event
// fires. The preview is a portal to the document body, so a table cell's
// overflow or the editor's scroller cannot clip it.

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
}

export function EntityRef({
  code,
  kind = null,
  written,
  fallback = 'text',
  quiet = false,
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
  return <Chip target={res} written={written} writtenKind={kind} code={code} />
}

function Chip({
  target,
  written,
  writtenKind,
  code,
}: {
  target: Target
  written: string
  writtenKind: RefKind | null
  code: string
}) {
  const { t } = useTranslation()
  const [open, setOpen] = useState(false)
  const close = useCallback(() => setOpen(false), [])
  const anchorRef = useRef<HTMLSpanElement>(null)
  const previewId = useId()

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
  const routeAttrs =
    target.kind === 'user'
      ? {}
      : {
          href: target.route,
          'data-entity-route': target.route,
          ...(target.kind !== 'tag' ? { 'data-entity-prefix': code } : {}),
          ...(writtenKind ? { 'data-entity-kind': writtenKind } : {}),
        }

  return (
    <span className="eref" data-entity-ref-root="" ref={anchorRef}>
      {target.kind === 'user' ? (
        <span className={cls} title={title} tabIndex={0}>
          {body}
        </span>
      ) : (
        <a className={cls} title={title} {...routeAttrs}>
          {body}
        </a>
      )}
      <span className="eref__bar" role="toolbar" aria-label={t('eref.actions')}>
        {(target.kind === 'task' || target.kind === 'note') && (
          <button
            type="button"
            className="btn--ghost btn--sm eref__btn"
            aria-label={t('eref.preview')}
            title={t('eref.preview')}
            aria-expanded={open}
            aria-controls={open ? previewId : undefined}
            onClick={() => setOpen((o) => !o)}
          >
            <span aria-hidden="true">👁</span>
          </button>
        )}
        {(target.kind === 'task' || target.kind === 'note') && (
          <PinButton kind={target.kind} id={target.id} />
        )}
        <CopyButton text={copyText(target, writtenKind)} />
      </span>
      {open && (target.kind === 'task' || target.kind === 'note') && (
        <PreviewPopover
          id={previewId}
          anchor={anchorRef}
          kind={target.kind}
          entityId={target.id}
          route={target.route}
          onClose={close}
        />
      )}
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

function PreviewPopover({
  id,
  anchor,
  kind,
  entityId,
  route,
  onClose,
}: {
  id: string
  anchor: RefObject<HTMLSpanElement | null>
  kind: 'task' | 'note'
  entityId: string
  route: string
  onClose: () => void
}) {
  const { t } = useTranslation()
  const [data, setData] = useState<Preview | null | undefined>(undefined)
  const boxRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    let alive = true
    void loadPreview(kind, entityId)
      .then((p) => alive && setData(p))
      .catch(() => alive && setData(null))
    return () => {
      alive = false
    }
  }, [kind, entityId])

  // Placed by writing the box's own style, not through state: it follows the
  // chip on every scroll, and a re-render per scroll event would be waste.
  // Esc, a press outside the chip and the preview close it: it is a glance,
  // not a window. A layout effect, so the box is placed before it is painted.
  useLayoutEffect(() => {
    const place = () => {
      const r = anchor.current?.getBoundingClientRect()
      const box = boxRef.current
      if (!r || !box) return
      const width = box.offsetWidth || 360
      box.style.top = `${r.bottom + 6}px`
      box.style.left = `${Math.max(8, Math.min(r.left, window.innerWidth - width - 8))}px`
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation()
        onClose()
      }
    }
    const onDown = (e: MouseEvent) => {
      const n = e.target as Node | null
      if (n && (boxRef.current?.contains(n) || anchor.current?.contains(n))) return
      onClose()
    }
    place()
    document.addEventListener('keydown', onKey, true)
    document.addEventListener('mousedown', onDown, true)
    window.addEventListener('scroll', place, true)
    window.addEventListener('resize', place)
    return () => {
      document.removeEventListener('keydown', onKey, true)
      document.removeEventListener('mousedown', onDown, true)
      window.removeEventListener('scroll', place, true)
      window.removeEventListener('resize', place)
    }
  }, [anchor, onClose])

  return createPortal(
    <div
      id={id}
      ref={boxRef}
      className="eref-preview"
      role="dialog"
      aria-label={t('eref.preview')}
    >
      {data === undefined && <p className="hint">{t('eref.loading')}</p>}
      {data === null && <p className="hint">{t('eref.broken')}</p>}
      {data && (
        <>
          <div className="eref-preview__head">
            <strong className="eref-preview__title">{data.title || entityId.slice(0, 8)}</strong>
            {data.state && <span className="eref-preview__state"> ({data.state})</span>}
          </div>
          {data.projects.length > 0 && (
            <div className="eref-preview__meta">
              {t('eref.project')}: {data.projects.join(', ')}
            </div>
          )}
          <p className="eref-preview__excerpt">{data.excerpt || t('eref.noText')}</p>
        </>
      )}
      <div className="eref-preview__foot">
        <a href={route} data-entity-route={route} className="btn--ghost btn--sm">
          {t('eref.open')}
        </a>
        <button type="button" className="btn--ghost btn--sm" onClick={onClose}>
          {t('eref.closePreview')}
        </button>
      </div>
    </div>,
    document.body,
  )
}
