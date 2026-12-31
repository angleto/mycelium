import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { openEntity, targetOfPath } from '../lib/open'
import { SearchSnippet } from './SearchSnippet'
import {
  api,
  logSearchClick,
  SEARCH_PAGE,
  searchTasksByText,
  workspaceHeader,
  type ServerSearchHit,
} from '../api/client'
import { findNotes } from '../api/notes'
import {
  lookupPrefix,
  parsePrefixQuery,
  RESOLVE_ID,
  type LookupMatch,
} from '../lib/prefixLookup'
import { pushRecent, resolveRecents, type RecentRow } from '../lib/recents'
import {
  rankPaletteRows,
  type PaletteKind,
  type PaletteRow,
  type ServerHit,
} from '../lib/paletteRows'

// Global Cmd/Ctrl+K palette: "go to / search". It closes the
// discoverability gap ADR-0038 deferred (analysis item D) — the whole
// point being that typing a task/note CODE (the 8-char UUID prefix
// pervasive in roadmap notes) actually FINDS the entity, which the
// /tasks and /notes free-text search boxes never did (they match
// title/body text, never the id column).
//
// Result sources, merged into ONE list ordered by how likely each row is
// the one sought (``lib/paletteRows``, task cf2e1540): the entity whose code
// the query is, then exact titles, then the server's ranked hits (tasks and
// notes interleaved by rank), then the instant title filter. The kind is a
// label on each row, not a section; the list scrolls and is never cut.
//   * id branch — the deterministic /lookup resolver, for a hex prefix.
//   * server branch — POST /search (FTS + pgvector RRF), debounced and
//     abortable; ``kind='note'`` hits carry a ``note_id``.
//   * client branch — instant substring match over the loaded titles.
//   * recent — when the box is empty, the recently-visited entities.
//
// Navigation uses the server-supplied route_url for id matches and the
// canonical /tasks/:id /notes/:id routes for the rest.

const GLYPH: Record<PaletteKind, string> = { task: '✓', note: '◆' }

/** A /search page as palette hits; ``offset`` keeps the ranks continuous. */
function toServerHits(hits: ServerSearchHit[], offset: number): ServerHit[] {
  const out: ServerHit[] = []
  hits.forEach((h, i) => {
    const id = h.kind === 'task' ? h.task_id : h.kind === 'note' ? h.note_id : null
    if (!id || (h.kind !== 'task' && h.kind !== 'note')) return
    out.push({
      kind: h.kind,
      id,
      title: h.title ?? '',
      rank: offset + i + 1,
      snippet: h.comment_id && h.snippet ? h.snippet : undefined,
    })
  })
  return out
}
const TEXT_MIN = 2

// Split a title into nodes with the matched substring wrapped in
// <mark>. Case-insensitive, all occurrences. Returns the plain string
// when there is nothing to highlight (empty needle / no match).
function highlight(title: string, needle: string): React.ReactNode {
  const n = needle.trim().toLowerCase()
  if (!n) return title
  const lo = title.toLowerCase()
  if (!lo.includes(n)) return title
  const out: React.ReactNode[] = []
  let i = 0
  let k = 0
  for (;;) {
    const idx = lo.indexOf(n, i)
    if (idx === -1) {
      out.push(title.slice(i))
      break
    }
    if (idx > i) out.push(title.slice(i, idx))
    out.push(
      <mark key={k++} className="cmdk__hl">
        {title.slice(idx, idx + n.length)}
      </mark>,
    )
    i = idx + n.length
  }
  return out
}

export function CommandPalette() {
  const navigate = useNavigate()
  const { t } = useTranslation()
  const [open, setOpen] = useState(false)
  const [q, setQ] = useState('')
  const [sel, setSel] = useState(0)
  const [tasks, setTasks] = useState<{ id: string; title: string }[]>([])
  const [notes, setNotes] = useState<{ id: string; title: string }[]>([])
  // The recent items as the API answered for them on this open: their
  // titles are never stored (lib/recents.ts), so the section fills in
  // when the lookups return.
  const [recent, setRecent] = useState<RecentRow[]>([])
  // id matches are kept keyed by the parsed prefix and kind they were resolved
  // for, so a stale or non-prefix query simply stops contributing rows (gated
  // in the memo) without a synchronous clear inside an effect.
  const [idLookup, setIdLookup] = useState<{
    key: string
    matches: LookupMatch[]
    failed: boolean
  }>({ key: '', matches: [], failed: false })
  // Server-side task and note hits in the server's order, keyed by the
  // query they resolved for (same staleness guard as idLookup). ``total``
  // counts the raw hits fetched so far, which is the next page's offset;
  // ``more`` says the last page came back full, so the ranking may go on.
  const [server, setServer] = useState<{
    q: string
    total: number
    hits: ServerHit[]
    more: boolean
  }>({ q: '', total: 0, hits: [], more: false })
  const [loadingMore, setLoadingMore] = useState(false)
  const inputRef = useRef<HTMLInputElement>(null)

  // Global hotkey: Cmd/Ctrl+K toggles, Escape closes. setState happens
  // in the listener callback, not synchronously in the effect body.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && (e.key === 'k' || e.key === 'K')) {
        e.preventDefault()
        setOpen((v) => !v)
      } else if (e.key === 'Escape' && open) {
        // Closes the palette only, not a dialog under it (ModalShell).
        e.preventDefault()
        setOpen(false)
      }
    }
    // Capture on the document, so its Escape is handled before an open
    // dialog's (ModalShell), which skips a key already handled.
    document.addEventListener('keydown', onKey, true)
    return () => document.removeEventListener('keydown', onKey, true)
  }, [open])

  // Reset query/selection when the palette toggles. Render-time
  // derive-from-prop reset (the idiom used in PrefixResolver) rather
  // than a setState-in-effect.
  const [lastOpen, setLastOpen] = useState(open)
  if (lastOpen !== open) {
    setLastOpen(open)
    setQ('')
    setSel(0)
    setIdLookup({ key: '', matches: [], failed: false })
    setServer({ q: '', total: 0, hits: [], more: false })
    setRecent([])
  }

  // The focus is in the box as soon as it is on the page: put there in the next
  // frame, it lost the first character typed after the shortcut (task f1b33203).
  useLayoutEffect(() => {
    if (open) inputRef.current?.focus()
  }, [open])

  // Load the title-search corpus once per open (async setState in the
  // promise callback).
  useEffect(() => {
    if (!open) return
    let active = true
    void (async () => {
      const h = workspaceHeader()
      // Notes: the newest page only. The instant title filter runs over
      // it, and the debounced server search below reaches every older
      // note, so loading the whole list here bought nothing.
      const [tk, nt] = await Promise.all([
        api.GET('/tasks', { params: { header: h } }),
        findNotes('', 100),
      ])
      if (!active) return
      setTasks((tk.data ?? []).map((x) => ({ id: x.id, title: x.title })))
      setNotes(nt.map((x) => ({ id: x.id, title: x.title ?? x.kind })))
    })()
    void resolveRecents().then((rows) => {
      if (active) setRecent(rows)
    })
    return () => {
      active = false
    }
  }, [open])

  // Resolve the id branch as the user types a code (async setState).
  // Accepts bare codes (`b1455d31`), `@`-prefixed (`@b1455d31`), typed
  // (`@task:b1455d31`), and pasted trailing punctuation (`@b1455d31.`).
  const parsedId = useMemo(() => parsePrefixQuery(q), [q])
  const parsedIdKey = parsedId ? `${parsedId.kind ?? ''}:${parsedId.prefix}` : ''
  useEffect(() => {
    if (!parsedId) return
    const kinds: readonly ('task' | 'note')[] =
      parsedId.kind === 'task' || parsedId.kind === 'note' ? [parsedId.kind] : ['task', 'note']
    let active = true
    // The row shows the task's state, so it is read each time it is asked for.
    // A code nothing has is an answer; no answer is a failure, and says so.
    void lookupPrefix(parsedId.prefix, { ...RESOLVE_ID, kinds: [...kinds], refresh: true })
      .catch(() => null)
      .then((res) => {
        if (active) setIdLookup({ key: parsedIdKey, matches: res?.matches ?? [], failed: !res })
      })
    return () => {
      active = false
    }
  }, [parsedId, parsedIdKey])

  // Server-side task + note search (debounced + abortable). Augments
  // the instant client-side title filter with the FTS + pgvector
  // pipeline, so a task or note matched by body / checklist / semantics
  // surfaces (not just by title). One call returns both kinds; we split
  // task hits (resolved to ``task_id``) from note hits (``note_id``).
  useEffect(() => {
    const needle = q.trim()
    if (needle.length < TEXT_MIN) return
    const ac = new AbortController()
    const handle = window.setTimeout(() => {
      void searchTasksByText(needle, ac.signal, ['task', 'note'])
        .then((hits) => {
          if (ac.signal.aborted) return
          setServer({
            q: needle.toLowerCase(),
            total: hits.length,
            hits: toServerHits(hits, 0),
            more: hits.length === SEARCH_PAGE,
          })
        })
        .catch(() => {
          /* non-2xx / abort: client-side filter still applies */
        })
    }, 220)
    return () => {
      ac.abort()
      window.clearTimeout(handle)
    }
  }, [q])

  // The next page of the same ranking, appended below what is shown.
  const loadMore = () => {
    const needle = q.trim()
    if (loadingMore || server.q !== needle.toLowerCase()) return
    setLoadingMore(true)
    void searchTasksByText(needle, undefined, ['task', 'note'], server.total)
      .then((hits) => {
        setServer((cur) =>
          cur.q !== needle.toLowerCase()
            ? cur
            : {
                q: cur.q,
                total: cur.total + hits.length,
                hits: [...cur.hits, ...toServerHits(hits, cur.total)],
                more: hits.length === SEARCH_PAGE,
              },
        )
      })
      .finally(() => setLoadingMore(false))
  }

  const rows = useMemo<PaletteRow[]>(() => {
    const needle = q.trim().toLowerCase()
    if (!needle) {
      return recent.map((r) => ({
        key: `recent-${r.route}`,
        kind: r.kind,
        id: r.id,
        title: r.title,
        route: r.route,
        recent: true,
      }))
    }
    return rankPaletteRows({
      needle,
      // The id branch resolves the archive shelf too (RESOLVE_ID): pasting
      // a code must find the entity whether or not it is shelved, and the
      // subtitle is where that is said. A garden proposal says so: it opens
      // on the review reading view, where it is read and decided.
      idMatches:
        parsedIdKey && idLookup.key === parsedIdKey
          ? idLookup.matches.map((m) => ({
              kind: m.kind,
              id: m.id,
              title: m.title?.trim() || m.id,
              route: m.route_url,
              sub:
                (m.kind === 'task'
                  ? (m.state_name ?? t('cmdk.kind.task'))
                  : m.review_state === 'proposed' || m.review_state === 'declined'
                    ? t(`gardenProposal.state.${m.review_state}`)
                    : t('cmdk.kind.note')) + (m.is_archived ? ` · ${t('common.archived')}` : ''),
            }))
          : [],
      serverHits: server.q === needle ? server.hits : [],
      titles: [
        ...tasks.map((x) => ({ kind: 'task' as const, id: x.id, title: x.title })),
        ...notes.map((x) => ({ kind: 'note' as const, id: x.id, title: x.title })),
      ],
    })
  }, [q, parsedIdKey, idLookup, server, tasks, notes, recent, t])

  if (!open) return null

  // Clamp the highlight to the live result set instead of resetting it
  // from an effect.
  const active = rows.length ? Math.min(sel, rows.length - 1) : 0
  const needle = q.trim()

  const go = (r: PaletteRow, position: number) => {
    // Click telemetry (ADR-0035 recall_at_k): a row the server ranked is
    // logged at the position the person saw it in, which in one list is the
    // rank that mattered to them; the instant title filter alone is a
    // navigation aid, not ranked retrieval, and is not logged.
    if (r.serverRank !== undefined && server.q === q.trim().toLowerCase()) {
      logSearchClick({
        q: q.trim(),
        hitKind: r.kind,
        hitId: r.id,
        rank: position + 1,
        resultCount: rows.length,
      })
    }
    setOpen(false)
    pushRecent({ kind: r.kind, id: r.id })
    // A task or a note opens as every one does, over the page (ADR-0099);
    // anything else the palette finds is a page.
    const named = targetOfPath(r.route)
    if (named) openEntity(named)
    else navigate(r.route)
  }

  const onKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'ArrowDown') {
      e.preventDefault()
      setSel(rows.length ? (active + 1) % rows.length : 0)
    } else if (e.key === 'ArrowUp') {
      e.preventDefault()
      setSel(rows.length ? (active - 1 + rows.length) % rows.length : 0)
    } else if (e.key === 'Enter') {
      e.preventDefault()
      const r = rows[active]
      if (r) go(r, active)
    }
  }

  return (
    <div
      className="cmdk"
      role="dialog"
      aria-modal="true"
      aria-label={t('cmdk.title')}
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) setOpen(false)
      }}
    >
      <div className="cmdk__box">
        <input
          ref={inputRef}
          className="cmdk__input"
          value={q}
          onChange={(e) => {
            setQ(e.target.value)
            setSel(0)
          }}
          onKeyDown={onKeyDown}
          placeholder={t('cmdk.placeholder')}
          aria-label={t('cmdk.placeholder')}
          aria-activedescendant={rows[active] ? `cmdk-opt-${active}` : undefined}
        />
        <ul className="cmdk__list" role="listbox">
          {rows.length > 0 && (
            <li className="cmdk__section" role="presentation">
              {rows[0].recent
                ? t('cmdk.section.recent')
                : t('cmdk.count', { count: rows.length })}
            </li>
          )}
          {rows.map((r, i) => (
            <li
              key={r.key}
              id={`cmdk-opt-${i}`}
              role="option"
              aria-selected={i === active}
              className={'cmdk__row' + (i === active ? ' cmdk__row--sel' : '')}
              onMouseEnter={() => setSel(i)}
              onMouseDown={(e) => {
                e.preventDefault()
                go(r, i)
              }}
            >
              <span className="cmdk__glyph" aria-hidden="true">
                {GLYPH[r.kind]}
              </span>
              <span className="cmdk__title">{highlight(r.title, needle)}</span>
              {r.code && (
                <span className="cmdk__code" aria-label="matched code">
                  <mark className="cmdk__hl">{r.code.slice(0, r.matchedLen ?? 0)}</mark>
                  {r.code.slice(r.matchedLen ?? 0)}
                </span>
              )}
              <span className="cmdk__sub">{r.sub ?? t(`cmdk.kind.${r.kind}`)}</span>
              {r.snippet && <SearchSnippet className="cmdk__snippet" snippet={r.snippet} />}
            </li>
          ))}
          {server.more && server.q === needle.toLowerCase() && rows.length > 0 && (
            <li className="cmdk__more" role="presentation">
              <button type="button" disabled={loadingMore} onClick={loadMore}>
                {t('cmdk.more')}
              </button>
            </li>
          )}
          {rows.length === 0 && (
            <li className="cmdk__empty">
              {!needle
                ? t('cmdk.hint')
                : idLookup.failed && parsedIdKey && idLookup.key === parsedIdKey
                  ? t('cmdk.codeFailed')
                  : t('cmdk.noResults')}
            </li>
          )}
        </ul>
      </div>
    </div>
  )
}
