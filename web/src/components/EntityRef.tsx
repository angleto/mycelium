import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { formatAtRef } from '../lib/prefixLookup'
import { cachedTarget, resolveTarget, type RefKind, type Resolved, type Target } from '../lib/entityTargets'
import { openPeek } from '../lib/peek'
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
// The bar of actions sits OVER the text, absolutely positioned, so showing
// it never moves a line: the eye opens the task or the note in the same
// peek dialog a list row opens (PeekButton, through lib/peek.ts, since the
// editor's widget has no router to mount it under), the arrow opens its
// page, then pin and copy. It shows on hover after a short delay and on
// keyboard focus anywhere in the chip, both in CSS: there is no hover state
// to get stuck when a pointer leaves faster than an event fires.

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
    <span className="eref" data-entity-ref-root="">
      {route && !editing ? (
        <a className={cls} title={title} href={route} data-entity-route={route} {...markAttrs}>
          {body}
        </a>
      ) : (
        <span className={cls} title={title} tabIndex={target.kind === 'user' ? 0 : -1} {...markAttrs}>
          {body}
        </span>
      )}
      <span className="eref__bar" role="toolbar" aria-label={t('eref.actions')}>
        {(target.kind === 'task' || target.kind === 'note') && (
          <button
            type="button"
            className="btn--ghost btn--sm eref__btn"
            aria-label={t('common.peek')}
            title={t('common.peek')}
            onClick={() => openPeek({ kind: target.kind, id: target.id, title: target.label })}
          >
            <span aria-hidden="true">👁</span>
          </button>
        )}
        {route && (
          <a
            className="btn--ghost btn--sm eref__btn"
            href={route}
            data-entity-route={route}
            aria-label={t('eref.open')}
            title={t('eref.open')}
          >
            <span aria-hidden="true">↗</span>
          </a>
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
