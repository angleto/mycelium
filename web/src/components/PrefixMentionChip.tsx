import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'
import {
  getCachedLookup,
  lookupPrefix,
  RESOLVE_ID,
  type LookupMatch,
  type LookupOut,
} from '../lib/prefixLookup'

// Renders a backtick-prefix-in-markdown (e.g. `91cf6aaa`) as a
// clickable chip once the resolver returns. Three terminal states:
//
//   * resolved=1 match  → Link to the entity, label = title, with
//     kind glyph and (for tasks) the workflow state in parens. Closed
//     tasks render the same strikethrough-gray as TaskMentionChip so
//     the visual language is uniform across mention DSL and prefix
//     references.
//   * resolved=0        → fall back to the plain ``<code>`` so the
//     reader still sees the prefix; unresolved means either the
//     prefix is a SHA / hex value with no entity behind it, or the
//     row is in another workspace.
//   * resolved>1        → first match is the Link target (most-recent
//     wins per resolver order) and a "+N" badge signals ambiguity.
//     Long-term we'll route this through a disambiguator (Cmd+K) but
//     in MVP the visible badge is enough to flag the case.
//
// The lookup asks for the ARCHIVE too (``RESOLVE_ID``): a reference is an
// identity, and shelving the note it points at must not turn the chip back
// into inert code -- the reader would see no difference between "archived"
// and "no such entity". It is shown instead, in the same muted parenthesis
// the workflow state uses (task d12f6217).

const KIND_GLYPH: Record<LookupMatch['kind'], string> = {
  task: '✓',
  note: '◆',
}

function pickPrimary(matches: LookupMatch[]): LookupMatch | null {
  if (!matches.length) return null
  // Tasks before notes (resolver already does this, but be defensive).
  const task = matches.find((m) => m.kind === 'task')
  return task ?? matches[0]
}

export function PrefixMentionChip({
  prefix,
  kind = null,
  written,
}: {
  prefix: string
  /** The type written in a typed `@` reference (ADR-0096): the lookup asks
   *  only that kind, so `@task:x` never resolves to the note `x`. */
  kind?: 'task' | 'note' | null
  /** What to show while loading or when nothing matches: the reference as
   *  written (`@7d101690`). Defaults to the bare prefix, the backtick form. */
  written?: string
}) {
  const { t } = useTranslation()
  const opts = kind ? { ...RESOLVE_ID, kinds: [kind] as const } : RESOLVE_ID
  const [data, setData] = useState<LookupOut | null | undefined>(() =>
    getCachedLookup(prefix, opts) ?? undefined,
  )
  useEffect(() => {
    if (data !== undefined) return
    let alive = true
    void lookupPrefix(prefix, opts).then((res) => {
      if (alive) setData(res)
    })
    return () => {
      alive = false
    }
    // ``opts`` is derived from ``kind``.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [prefix, kind, data])

  if (data === undefined) {
    // Loading: render the bare prefix so the layout doesn't jump.
    if (written !== undefined) return <span className="md-ref md-ref--pending">{written}</span>
    return <code className="md-prefix md-prefix--pending">{prefix}</code>
  }
  if (!data || data.matches.length === 0) {
    // A reference written with `@` that names nothing stays the text that was
    // written, marked as broken; a backticked code that names nothing is code.
    if (written !== undefined) return <span className="md-ref md-ref--unresolved">{written}</span>
    return <code className="md-prefix md-prefix--unresolved">{prefix}</code>
  }

  const primary = pickPrimary(data.matches)
  if (!primary) {
    // A reference written with `@` that names nothing stays the text that was
    // written, marked as broken; a backticked code that names nothing is code.
    if (written !== undefined) return <span className="md-ref md-ref--unresolved">{written}</span>
    return <code className="md-prefix md-prefix--unresolved">{prefix}</code>
  }
  const extras = data.matches.length - 1
  const closed = primary.kind === 'task' && primary.is_terminal === true
  const archived = primary.is_archived
  const cls =
    'chip md-prefix-chip' +
    (closed ? ' chip--task-closed' : '') +
    (!closed && primary.state_name ? ' chip--task-open' : '') +
    (archived ? ' chip--archived' : '')
  const label = primary.title?.trim() || prefix
  const title =
    `${primary.kind} ${primary.id}` +
    (primary.title ? ` — ${primary.title}` : '') +
    (archived ? ` (${t('common.archived')})` : '') +
    (extras > 0 ? `  (+${extras} other match${extras === 1 ? '' : 'es'})` : '')

  return (
    <Link className={cls} to={primary.route_url} title={title}>
      <span className="chip__glyph" aria-hidden="true">
        {KIND_GLYPH[primary.kind]}
      </span>
      <span className="chip__label">{label}</span>
      {primary.kind === 'task' && primary.state_name && (
        <span className="chip__state" aria-label={`state ${primary.state_name}`}>
          {' '}
          ({primary.state_name})
        </span>
      )}
      {archived && (
        <span className="chip__state" aria-label={t('common.archived')}>
          {' '}
          ({t('common.archived')})
        </span>
      )}
      {extras > 0 && (
        <span className="chip__more" aria-label={`${extras} more matches`}>
          {' '}
          +{extras}
        </span>
      )}
    </Link>
  )
}
