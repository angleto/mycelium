import type { TFunction } from 'i18next'
import type { components } from '../shared'
import { fmtClock } from './tz'
import { waited } from './sessionView'

// What became of a close a person asked for, in words (task 32f751d7). The
// server says it for as long as it matters (services/session_messages.closes).
export type SessionClose = components['schemas']['SessionCloseOut']

/** A running relay takes a request within a few seconds. After this long
 *  without one taking it, the person is told what else they can do. */
const UNTAKEN_MS = 60_000

const FAILURES = ['service_failed', 'session_gone', 'still_running'] as const

/** While the session is open: asked, being ended, or not ended and why. */
export function closeProgress(c: SessionClose, nowMs: number, t: TFunction): string {
  const machine = c.machine ?? t('sessions.close.itsMachine')
  const waitedMs = nowMs - Date.parse(c.status_since)
  const d = waited(waitedMs / 1000, t)
  switch (c.status) {
    case 'queued':
      return waitedMs < UNTAKEN_MS
        ? t('sessions.close.asked', { when: fmtClock(c.asked_at), machine })
        : t('sessions.close.untaken', { d, machine })
    case 'uncertain':
      return t('sessions.close.unsure', { d, machine })
    case 'failed': {
      const known = FAILURES.find((f) => f === c.failure)
      if (known) return t(`sessions.close.failure.${known}`)
      return c.failure
        ? t('sessions.close.failed', { why: c.failure })
        : t('sessions.close.failedNoReason')
    }
    default:
      return t('sessions.close.ending', { machine })
  }
}
