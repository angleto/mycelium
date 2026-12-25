import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { api, errMessage, workspaceHeader } from '../api/client'
import { copyToClipboard } from '../lib/clipboard'
import { relTime } from '../lib/time'
import { type SessionRow } from '../lib/sessionView'
import { refreshSessions, serverNowMs, useSessions } from '../lib/useSessions'
import { SessionList } from '../components/SessionItem'
import { ClosedSessions } from '../components/SessionCloses'
import type { SessionClose } from '../lib/sessionClose'
import { useInbox, type Inbox } from '../lib/useInbox'

// The sessions a person runs, read top to bottom in the order the
// questions are asked (docs/adr/0078): which one needs me, what the others
// are doing, which have gone quiet. The server groups and orders the rows;
// this page only says what each one is doing, in words, and how long for.
//
// What it replaced: a collapsed list on the tasks board, one row per
// worker, named by a label the agent made up or by eight characters of a
// uuid, with "last seen" and nothing else. It could not say which session
// was waiting, because nothing told it.

export const INSTALL_COMMAND = 'mycelium session install-hooks --apply'

export function SessionsRoute() {
  const { t, i18n } = useTranslation()
  const s = useSessions()
  const now = serverNowMs(s, s.nowMs)
  const rows = s.page?.sessions ?? []
  const byGroup = (g: SessionRow['group']) => rows.filter((r) => r.group === g)
  const asksYou = byGroup('asks_you')
  const finished = byGroup('finished_unseen')
  const working = byGroup('working')
  const seen = byGroup('seen')
  const quiet = byGroup('quiet')
  const closes = s.page?.closes ?? []
  const inbox = useInbox(rows.some((r) => r.can_send), s.receivedAtMs)
  const [search] = useSearchParams()
  const focusId = search.get('session')
  const onLinked = useSessionFromLink(focusId, rows.some((r) => r.session_id === focusId))

  return (
    <section className="card sessionspage">
      <header className="sessionspage__head">
        <h1 className="page-title">{t('sessions.title')}</h1>
        <p className="hint">{t('sessions.intro')}</p>
        {s.page && <SessionAlerts level={s.page.alerts ?? 'all'} />}
      </header>

      {s.failed && (
        <p className="err" role="status">
          {s.known
            ? t('sessions.staleRead', { when: relTime(new Date(s.receivedAtMs).toISOString(), i18n.language, s.nowMs) })
            : t('sessions.loadError')}
        </p>
      )}

      {!s.known && !s.failed && <p className="muted">{t('sessions.loading')}</p>}

      <ClosedSessions closes={closes} />

      {s.known && rows.length === 0 && <EmptyState />}

      {s.known && rows.length > 0 && (
        <>
          <Group
            id="asks-you"
            title={t('sessions.group.asksYou', { count: asksYou.length })}
            empty={t('sessions.group.asksYouEmpty')}
            rows={asksYou}
            closes={closes}
            now={now}
            inbox={inbox}
            focusId={focusId}
            onLinked={onLinked}
          />
          {finished.length > 0 && (
            <Group
              id="finished"
              title={t('sessions.group.finishedUnseen', { count: finished.length })}
              rows={finished}
              closes={closes}
              now={now}
              inbox={inbox}
              focusId={focusId}
              onLinked={onLinked}
            />
          )}
          {working.length > 0 && (
            <Group
              id="working"
              title={t('sessions.group.working', { count: working.length })}
              rows={working}
              closes={closes}
              now={now}
              inbox={inbox}
              focusId={focusId}
              onLinked={onLinked}
            />
          )}
          {seen.length > 0 && (
            <Group
              id="seen"
              title={t('sessions.group.seen', { count: seen.length })}
              rows={seen}
              closes={closes}
              now={now}
              inbox={inbox}
              focusId={focusId}
              onLinked={onLinked}
            />
          )}
          {quiet.length > 0 && (
            <details
              className="sessionspage__quiet"
              open={quiet.some((r) => r.session_id === focusId) || undefined}
            >
              <summary>{t('sessions.group.quiet', { count: quiet.length })}</summary>
              <p className="hint">
                {t('sessions.group.quietHint', {
                  min: Math.round((s.page?.quiet_after_seconds ?? 900) / 60),
                })}
              </p>
              <SessionList rows={quiet} closes={closes} now={now} inbox={inbox} focusId={focusId} onLinked={onLinked} />
            </details>
          )}
        </>
      )}

      {s.known && <p className="hint sessionspage__foot">{t('sessions.refreshNote')}</p>}

      <ResetProjects />
    </section>
  )
}

// A session opened from a message's link (`?session=<id>`) is marked seen,
// once per visit: the person has opened what the message was about, and
// that is their act on it. The server records it as theirs only for a
// session they opened, so a link followed by another member marks it seen
// for that member alone. Through the page's own authenticated call, never
// the link's GET, so a mail scanner that follows links does nothing.
//
// Then, once, its row is brought into view and given the focus. Then and not
// before: being seen moves the row to another group, which mounts it again
// somewhere else. Once and not at each mount: the row moves whenever its
// session changes group, and taking the focus each time pulled it out of the
// box the person was typing in (task 8559f395).
function useSessionFromLink(sessionId: string | null, listed: boolean): (row: HTMLElement) => void {
  const asked = useRef<string | null>(null)
  const shown = useRef<string | null>(null)
  const [settled, setSettled] = useState<string | null>(null)
  useEffect(() => {
    if (!sessionId || !listed || asked.current === sessionId) return
    asked.current = sessionId
    void (async () => {
      try {
        const { error } = await api.POST('/sessions/seen', {
          params: { header: workspaceHeader() },
          body: { session_id: sessionId },
        })
        if (!error) {
          // Twice: the first may join a read that left before the session
          // was seen, and would show the row where it no longer is.
          await refreshSessions()
          await refreshSessions()
        }
      } finally {
        setSettled(sessionId)
      }
    })()
  }, [sessionId, listed])
  return useCallback(
    (row) => {
      if (settled !== sessionId || shown.current === sessionId) return
      shown.current = sessionId
      row.scrollIntoView({ block: 'center' })
      row.focus({ preventScroll: true })
    },
    [sessionId, settled],
  )
}

type AlertLevel = 'all' | 'blocked' | 'none'

// Which of this workspace's sessions tell the person, on their phone or by
// mail, when they wait for them and the person is away. The page lists
// every session whatever is chosen. A person's choice: over MCP an agent
// can only propose it.
function SessionAlerts({ level }: { level: AlertLevel }) {
  const { t } = useTranslation()
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  async function choose(next: AlertLevel) {
    setBusy(true)
    setErr(null)
    const { error } = await api.POST('/sessions/alerts', {
      params: { header: workspaceHeader() },
      body: { level: next },
    })
    setBusy(false)
    if (error) setErr(errMessage(error))
    else void refreshSessions()
  }

  return (
    <div className="sessionspage__alerts">
      <label>
        {t('sessions.alerts.label')}{' '}
        <select
          value={level}
          disabled={busy}
          onChange={(e) => void choose(e.target.value as AlertLevel)}
        >
          <option value="all">{t('sessions.alerts.all')}</option>
          <option value="blocked">{t('sessions.alerts.blocked')}</option>
          <option value="none">{t('sessions.alerts.none')}</option>
        </select>
      </label>
      {err && (
        <p className="err" role="alert">
          {err}
        </p>
      )}
    </div>
  )
}

// The projects where the person lets the boundary rule restart their
// sessions (docs/adr/0119). Only a person may change the list, which is why
// it lives here and not in the CLI an agent can run: the server refuses the
// change to anything but a person's own sign-in. Folded, because it is set
// once and then left alone.
function ResetProjects() {
  const { t } = useTranslation()
  const [projects, setProjects] = useState<string[] | null>(null)
  const [name, setName] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [nudge, setNudge] = useState(0)

  useEffect(() => {
    let live = true
    void api
      .GET('/sessions/reset-projects', { params: { header: workspaceHeader() } })
      .then(({ data, error }) => {
        if (!live) return
        if (error || !Array.isArray(data?.projects)) {
          setErr(error ? errMessage(error) : t('sessions.resets.loadError'))
          return
        }
        setErr(null)
        setProjects(data.projects)
      })
    return () => {
      live = false
    }
  }, [nudge, t])

  async function change(path: '/sessions/reset-projects/authorize' | '/sessions/reset-projects/revoke', project: string) {
    if (busy) return
    setBusy(true)
    setErr(null)
    const { error } = await api.POST(path, {
      params: { header: workspaceHeader() },
      body: { project },
    })
    setBusy(false)
    if (error) {
      setErr(errMessage(error))
      return
    }
    if (path.endsWith('/authorize')) setName('')
    setNudge((n) => n + 1)
  }

  function authorize(e: FormEvent) {
    e.preventDefault()
    if (name.trim()) void change('/sessions/reset-projects/authorize', name.trim())
  }

  return (
    <details className="sessionspage__resets">
      <summary>{t('sessions.resets.title')}</summary>
      <p className="hint">{t('sessions.resets.intro')}</p>
      {projects !== null && projects.length === 0 && <p className="muted">{t('sessions.resets.none')}</p>}
      {projects !== null && projects.length > 0 && (
        <ul aria-label={t('sessions.resets.listLabel')}>
          {projects.map((p) => (
            <li key={p}>
              <span>{p}</span>{' '}
              <button
                type="button"
                className="btn btn--ghost"
                disabled={busy}
                aria-label={t('sessions.resets.revokeLabel', { project: p })}
                onClick={() => void change('/sessions/reset-projects/revoke', p)}
              >
                {t('sessions.resets.revoke')}
              </button>
            </li>
          ))}
        </ul>
      )}
      <form onSubmit={authorize}>
        <input
          aria-label={t('sessions.resets.inputLabel')}
          placeholder={t('sessions.resets.placeholder')}
          value={name}
          maxLength={128}
          onChange={(e) => setName(e.target.value)}
        />{' '}
        <button type="submit" className="btn" disabled={busy || !name.trim()}>
          {t('sessions.resets.authorize')}
        </button>
      </form>
      {err && (
        <p className="err" role="alert">
          {err}
        </p>
      )}
    </details>
  )
}

function Group({
  id,
  title,
  empty,
  rows,
  closes,
  now,
  inbox,
  focusId,
  onLinked,
}: {
  id: string
  title: string
  empty?: string
  rows: SessionRow[]
  closes: SessionClose[]
  now: number
  inbox: Inbox
  focusId: string | null
  onLinked: (row: HTMLElement) => void
}) {
  const headingId = `sessions-${id}`
  return (
    <section className="sessionspage__group" aria-labelledby={headingId}>
      <h2 id={headingId} className="sessionspage__grouptitle">
        {title}
      </h2>
      {rows.length === 0 ? (
        <p className="muted">{empty}</p>
      ) : (
        <SessionList rows={rows} closes={closes} now={now} inbox={inbox} focusId={focusId} onLinked={onLinked} />
      )}
    </section>
  )
}

function EmptyState() {
  const { t } = useTranslation()
  const [copied, setCopied] = useState(false)
  return (
    <div className="sessionspage__empty">
      <p>{t('sessions.empty.lead')}</p>
      <p className="hint">{t('sessions.empty.how')}</p>
      <div className="sessionspage__cmd">
        <code>{INSTALL_COMMAND}</code>
        <button
          type="button"
          className="btn btn--ghost"
          onClick={() =>
            void copyToClipboard(INSTALL_COMMAND, t('sessions.empty.copyPrompt')).then(setCopied)
          }
        >
          {copied ? t('sessions.empty.copied') : t('sessions.empty.copy')}
        </button>
      </div>
    </div>
  )
}
