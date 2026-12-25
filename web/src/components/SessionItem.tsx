import { useEffect, useRef, useState, type FormEvent } from 'react'
import { useTranslation } from 'react-i18next'
import { api, errMessage, workspaceHeader } from '../api/client'
import {
  messageState,
  sessionMeta,
  sessionName,
  sessionState,
  sessionTone,
  type SessionMessage,
  type SessionRow,
} from '../lib/sessionView'
import { refreshSessions } from '../lib/useSessions'
import type { Inbox } from '../lib/useInbox'
import { CloseProgress } from './SessionCloses'
import type { SessionClose } from '../lib/sessionClose'
import { SessionActions, SessionTasks, SessionTurn } from './SessionTurn'

// One session as a row a person can act on: its state in words, its last
// turn, the tasks it touched, a line to write to it, and "seen" and
// "close". The sessions page lists every session with it; Oggi lists the
// ones that wait for the person, and a row resolves where it is shown.

export function SessionList({
  rows,
  closes,
  now,
  inbox,
  focusId,
  onLinked,
}: {
  rows: SessionRow[]
  closes: SessionClose[]
  now: number
  inbox: Inbox
  /** The session a link opened the page on: its row is brought into view. */
  focusId?: string | null
  /** Called with that row whenever it is mounted: see ``SessionItem``. */
  onLinked?: (row: HTMLElement) => void
}) {
  return (
    <ul className="sessionlist">
      {rows.map((r) => (
        <SessionItem
          key={r.session_id ?? r.worker_ids.join(',')}
          row={r}
          close={closes.find((c) => c.session_id === r.session_id)}
          now={now}
          inbox={inbox}
          focused={!!focusId && r.session_id === focusId}
          onLinked={onLinked}
        />
      ))}
    </ul>
  )
}

export function SessionItem({
  row,
  close,
  now,
  inbox,
  onChanged,
  focused = false,
  onLinked,
}: {
  row: SessionRow
  /** The close the person asked for of this session, while it says something. */
  close?: SessionClose
  now: number
  inbox: Inbox
  /** Called after an act on the session (seen, closed, written to), so a
   * page reading something besides the sessions store reads again. */
  onChanged?: () => void
  /** The page was opened from a link to this session: the row is marked as
   * the current one for assistive technology. */
  focused?: boolean
  /** Called with the linked row when it is mounted, which happens again each
   * time its session changes group, and when the callback changes. Whether to
   * bring it into view is the page's to decide: it alone knows whether the
   * link was already followed. */
  onLinked?: (row: HTMLElement) => void
}) {
  const { t } = useTranslation()
  const tone = sessionTone(row)
  const name = sessionName(row, t)
  const ref = useRef<HTMLLIElement>(null)
  const progress = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (focused && ref.current) onLinked?.(ref.current)
  }, [focused, onLinked])
  return (
    <li
      ref={ref}
      className={`sessionrow sessionrow--${tone}${focused ? ' sessionrow--focused' : ''}`}
      aria-current={focused ? 'true' : undefined}
      aria-label={name}
      tabIndex={focused ? -1 : undefined}
    >
      <span className="sessionrow__mark" aria-hidden="true" />
      <div className="sessionrow__body">
        <div className="sessionrow__line">
          <span className="sessionrow__name">{name}</span>
          <span className="sessionrow__state">{sessionState(row, now, t)}</span>
        </div>
        {row.successor_waiting && <p className="hint">{t('sessions.successorWaiting')}</p>}
        <SessionTurn row={row} name={name} />
        <SessionTasks row={row} name={name} now={now} />
        <div className="sessionrow__meta muted">{sessionMeta(row, now, t).join(' · ')}</div>
        {row.can_send && row.session_id && (
          <Composer
            sessionId={row.session_id}
            name={name}
            blocked={row.attention === 'blocked' && row.blocked_on === 'permission'}
            messages={(inbox.bySession.get(row.session_id) ?? []).filter((m) => m.kind !== 'close')}
            onSent={() => {
              inbox.reload()
              onChanged?.()
            }}
          />
        )}
        <CloseProgress close={close} now={now} ref={progress} />
        <SessionActions
          row={row}
          name={name}
          closing={!!close && close.status !== 'failed'}
          // The button that was pressed is gone: the focus goes to the answer.
          onCloseAsked={() => progress.current?.focus()}
          onDone={() => {
            inbox.reload()
            void refreshSessions()
            onChanged?.()
          }}
        />
      </div>
    </li>
  )
}

// One line to write to the session, and what became of the last few sent.
// What the session answered is above, in its last turn.
function Composer({
  sessionId,
  name,
  blocked,
  messages,
  onSent,
}: {
  sessionId: string
  name: string
  blocked: boolean
  messages: SessionMessage[]
  onSent: () => void
}) {
  const { t } = useTranslation()
  const [body, setBody] = useState('')
  const [sending, setSending] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  async function send(e: FormEvent) {
    e.preventDefault()
    if (!body.trim() || sending) return
    setSending(true)
    setErr(null)
    const { error } = await api.POST('/sessions/send', {
      params: { header: workspaceHeader() },
      body: { session_id: sessionId, body },
    })
    setSending(false)
    if (error) {
      setErr(errMessage(error))
      return
    }
    setBody('')
    onSent()
  }

  return (
    <div className="sessioncompose">
      <form className="sessioncompose__form" onSubmit={(e) => void send(e)}>
        <input
          type="text"
          className="sessioncompose__input"
          aria-label={t('sessions.compose.label', { name })}
          placeholder={t('sessions.compose.placeholder')}
          value={body}
          maxLength={8000}
          onChange={(e) => setBody(e.target.value)}
        />
        <button type="submit" className="btn" disabled={sending || !body.trim()}>
          {sending ? t('sessions.compose.sending') : t('sessions.compose.send')}
        </button>
      </form>
      {blocked && <p className="hint">{t('sessions.compose.blocked')}</p>}
      {err && (
        <p className="err" role="alert">
          {err}
        </p>
      )}
      {messages.length > 0 && (
        <ul className="sessioncompose__mine" aria-label={t('sessions.compose.mine', { name })}>
          {messages.map((m) => (
            <li key={m.id} className={`sessionmsg sessionmsg--${m.status}`}>
              <span className="sessionmsg__body">{m.body}</span>
              <span className="sessionmsg__state">{messageState(m, t)}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}

