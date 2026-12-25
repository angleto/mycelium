import type { Ref } from 'react'
import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'
import { sessionName } from '../lib/sessionView'
import { closeProgress, type SessionClose } from '../lib/sessionClose'
import { fmtClock } from '../lib/tz'

/** On the row of a session that is being closed: where the close stands. The
 *  region is there before it has anything to say, so that what comes into it
 *  is announced. */
export function CloseProgress({
  close,
  now,
  ref,
}: {
  close?: SessionClose
  now: number
  ref?: Ref<HTMLDivElement>
}) {
  const { t } = useTranslation()
  return (
    <div role="status" className="sessionclose" ref={ref} tabIndex={-1}>
      {close && !close.closed_at && closeProgress(close, now, t)}
    </div>
  )
}

/** The sessions the person closed a moment ago, where their rows were: that
 *  they are closed, and what became of the tasks they held. A row that only
 *  went away read as a close that had failed (task 32f751d7). */
export function ClosedSessions({ closes }: { closes: SessionClose[] }) {
  const { t } = useTranslation()
  const closed = closes.filter((c) => c.closed_at)
  return (
    <div role="status" className="sessioncloses">
      {closed.length > 0 && (
        <ul aria-label={t('sessions.close.recent')}>
          {closed.map((c) => (
            <li key={c.session_id}>
              {t('sessions.close.done', {
                name: sessionName(c, t),
                when: fmtClock(c.closed_at!),
              })}{' '}
              {c.freed.length === 0 && c.held.length === 0 && t('sessions.close.heldNothing')}
              {c.freed.length > 0 && (
                <>
                  {t('sessions.close.freed', { count: c.freed.length })}{' '}
                  <Tasks tasks={c.freed} />{' '}
                </>
              )}
              {c.held.length > 0 && (
                <>
                  {t('sessions.close.stillHeld', { count: c.held.length })}{' '}
                  <Tasks tasks={c.held} />
                </>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}

function Tasks({ tasks }: { tasks: { task_id: string; title: string }[] }) {
  return tasks.map((x, i) => (
    <span key={x.task_id}>
      {i > 0 && ', '}
      <Link to={`/tasks/${x.task_id}`}>{x.title}</Link>
    </span>
  ))
}
