import { useState } from 'react'
import { Link } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { api, errMessage, workspaceHeader } from '../api/client'
import { waited, type SessionRow } from '../lib/sessionView'

// What a session row says about its last turn (docs/adr/0079, amendment of
// 2026-12-08): what the person asked, where things stand, and what the
// session asks back, so the person knows what to write without going to
// the terminal. The two pieces of the answer are chosen by the server
// (core/src/mycelium_core/session_excerpt.py): its first line, and the
// paragraph of its last question. The whole answer is one click away.

export function SessionTurn({ row, name }: { row: SessionRow; name: string }) {
  const { t } = useTranslation()
  const turn = row.turn
  if (!turn) return null
  return (
    <section className="sessionturn" aria-label={t('sessions.turn.label', { name })}>
      {turn.prompt && (
        <p className="sessionturn__prompt">
          <span className="sessionturn__who">{t('sessions.turn.asked')}</span> {turn.prompt}
        </p>
      )}
      {turn.reply == null ? (
        <p className="sessionturn__pending muted">{t('sessions.turn.pending')}</p>
      ) : (
        <>
          {turn.status && <p className="sessionturn__status">{turn.status}</p>}
          {turn.ask && (
            <p className={turn.asks ? 'sessionturn__ask sessionturn__ask--question' : 'sessionturn__ask'}>
              {turn.ask}
            </p>
          )}
          <details className="sessionturn__whole">
            <summary>{t('sessions.turn.whole')}</summary>
            <div className="sessionturn__reply">{turn.reply}</div>
          </details>
        </>
      )}
    </section>
  )
}

// The tasks the session acted on in its last turn, with their state now,
// whether it still holds them or not: a task moved to verify is no longer
// held, and the row used to say "no task" for a session that had just
// delivered one. Then what it holds and did not touch this turn.
//
// A hold the server reads as stale (a live possession with no write of its
// holder on the task for longer than the page's limit) says so, and since
// when, wherever the task is listed: a session can report every minute and
// still do nothing on what it keeps from everyone else.
export function SessionTasks({ row, name, now }: { row: SessionRow; name: string; now: number }) {
  const { t } = useTranslation()
  const touched = row.touched ?? []
  const touchedIds = new Set(touched.map((x) => x.task_id))
  const held = row.held.filter((h) => !touchedIds.has(h.task_id))
  const stale = new Map(row.held.filter((h) => h.stale).map((h) => [h.task_id, h.idle_since]))
  if (touched.length === 0 && held.length === 0) {
    return <div className="sessionrow__notask muted">{t('sessions.noTask')}</div>
  }
  const staleMark = (taskId: string) => {
    const since = stale.get(taskId)
    if (since == null) return null
    const d = waited((now - new Date(since).getTime()) / 1000, t)
    return <span className="sessionrow__stale">{t('sessions.touched.stale', { d })}</span>
  }
  return (
    <ul className="sessionrow__tasks" aria-label={t('sessions.tasks', { name })}>
      {touched.map((x) => (
        <li key={x.task_id}>
          <Link to={`/tasks/${x.task_id}`} className="sessionrow__task" title={x.title}>
            {x.title}
          </Link>{' '}
          <span className="sessionrow__taskstate">
            {x.escalated ? t('sessions.touched.escalated', { state: x.state }) : x.state}
          </span>
          {stale.has(x.task_id) && <> {staleMark(x.task_id)}</>}
        </li>
      ))}
      {held.map((h) => (
        <li key={h.task_id}>
          <Link to={`/tasks/${h.task_id}`} className="sessionrow__task" title={h.title}>
            {h.title}
          </Link>{' '}
          <span className="sessionrow__taskstate">{t('sessions.touched.held')}</span>
          {stale.has(h.task_id) && <> {staleMark(h.task_id)}</>}
        </li>
      ))}
      {row.touched_more > 0 && (
        <li className="muted">{t('sessions.touched.more', { count: row.touched_more })}</li>
      )}
    </ul>
  )
}

// Three acts on the row. "Seen" takes a finished session out of the group
// that waits for this person until its next turn ends; it closes nothing.
// "Silence" stops this session telling the person when it waits for them,
// until they lift it or it closes; the row stays where it is. "Close" asks
// the session's relay to end it on its machine, after a confirmation,
// because it ends a process the person may still want.
export function SessionActions({
  row,
  name,
  closing = false,
  onCloseAsked,
  onDone,
}: {
  row: SessionRow
  name: string
  /** A close was asked for and stands: it is not offered again. */
  closing?: boolean
  onCloseAsked?: () => void
  onDone: () => void
}) {
  const { t } = useTranslation()
  const [confirming, setConfirming] = useState(false)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const sid = row.session_id
  if (!sid) return null
  const canSee =
    (row.group === 'asks_you' || row.group === 'finished_unseen') && row.attention === 'your_turn'
  const canClose = row.can_send && !closing
  const muted = row.muted ?? false

  async function seen() {
    setBusy(true)
    setErr(null)
    const { error } = await api.POST('/sessions/seen', {
      params: { header: workspaceHeader() },
      body: { session_id: sid! },
    })
    setBusy(false)
    if (error) setErr(errMessage(error))
    else onDone()
  }

  async function mute() {
    setBusy(true)
    setErr(null)
    const { error } = await api.POST('/sessions/mute', {
      params: { header: workspaceHeader() },
      body: { session_id: sid!, muted: !muted },
    })
    setBusy(false)
    if (error) setErr(errMessage(error))
    else onDone()
  }

  async function close() {
    setBusy(true)
    setErr(null)
    const { error } = await api.POST('/sessions/request-close', {
      params: { header: workspaceHeader() },
      body: { session_id: sid! },
    })
    setBusy(false)
    setConfirming(false)
    if (error) {
      setErr(errMessage(error))
      return
    }
    onCloseAsked?.()
    onDone()
  }

  return (
    <div className="sessionactions">
      {canSee && (
        <button
          type="button"
          className="btn btn--ghost"
          disabled={busy}
          aria-label={t('sessions.seen.label', { name })}
          onClick={() => void seen()}
        >
          {t('sessions.seen.button')}
        </button>
      )}
      <button
        type="button"
        className="btn btn--ghost"
        disabled={busy}
        aria-pressed={muted}
        aria-label={t(muted ? 'sessions.mute.liftLabel' : 'sessions.mute.label', { name })}
        onClick={() => void mute()}
      >
        {t(muted ? 'sessions.mute.lift' : 'sessions.mute.button')}
      </button>
      {canClose && !confirming && (
        <button
          type="button"
          className="btn btn--ghost"
          disabled={busy}
          aria-label={t('sessions.close.label', { name })}
          onClick={() => setConfirming(true)}
        >
          {t('sessions.close.button')}
        </button>
      )}
      {canClose && confirming && (
        <div role="group" className="sessionactions__confirm" aria-label={t('sessions.close.label', { name })}>
          <span>
            {row.machine
              ? t('sessions.close.confirm', { name, machine: row.machine })
              : t('sessions.close.confirmNoMachine', { name })}
          </span>
          <button type="button" className="btn btn--danger" disabled={busy} onClick={() => void close()}>
            {t('sessions.close.yes')}
          </button>
          <button type="button" className="btn btn--ghost" disabled={busy} onClick={() => setConfirming(false)}>
            {t('sessions.close.cancel')}
          </button>
        </div>
      )}
      {err && (
        <p className="err" role="alert">
          {err}
        </p>
      )}
    </div>
  )
}
