import { useCallback, useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'

import { api, errMessage, workspaceHeader } from '../api/client'
import { fmtDateTime } from '../lib/tz'
import type { components } from '../shared'
import { WaitWhy } from './Waits'

// The waits ended on a task, or in the workspace, that can be put back as
// they were (docs/adr/0129). The undo beside an end lasts as long as the
// page; this list is where a wait is found again after the page is left,
// on either task. Said in the past tense: a row here is a wait that is not
// in place, and the present tense of the other surfaces would read as one
// that still is.

type Ended = components['schemas']['Ended']

const PAGE = 5

export function EndedWaits({
  taskId,
  readAgain,
  askBack,
}: {
  /** The task whose ended waits, as either end; absent: the workspace's. */
  taskId?: string
  /** Read the list again when this changes. */
  readAgain?: number
  /** Put one back: the page's gesture (``useEndWait``). */
  askBack: (e: Ended) => void
}) {
  const { t } = useTranslation()
  const [items, setItems] = useState<Ended[]>([])
  const [next, setNext] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)

  const read = useCallback(
    async (cursor?: string) => {
      const { data, error } = await api.GET('/dependencies/ended', {
        params: {
          header: workspaceHeader(),
          query: { ...(taskId ? { task_id: taskId } : {}), limit: PAGE, ...(cursor ? { cursor } : {}) },
        },
      })
      if (error || !data) {
        setErr(errMessage(error))
        return
      }
      setErr(null)
      // As the panel reads its own: an answer without the list is no rows,
      // not a screen that stops rendering.
      const got = data.items ?? []
      setItems((had) => (cursor ? [...had, ...got] : got))
      setNext(data.next_cursor ?? null)
    },
    [taskId],
  )

  useEffect(() => {
    let active = true
    void (async () => {
      if (active) await read()
    })()
    return () => {
      active = false
    }
  }, [read, readAgain])

  if (items.length === 0 && !err) return null
  return (
    <section className="connections__group" data-testid="ended-waits">
      <h4 className="connections__grouphead">{t('waits.endedList.title')}</h4>
      {err && <p className="err">{err}</p>}
      <ul className="connections__list">
        {items.map((e) => (
          <li key={e.id} className="connections__row connections__row--ended">
            <div className="connections__name">
              <span>
                {t(`waits.endedList.was.${e.type}`, {
                  successor: e.successor_title,
                  predecessor: e.predecessor_title,
                })}
              </span>{' '}
              <WaitWhy wait={e} />{' '}
              <span className="muted">
                {t(
                  !e.ended_by
                    ? 'waits.endedList.by.unknown'
                    : e.ended_by_agent
                      ? 'waits.endedList.by.agent'
                      : 'waits.endedList.by.person',
                  { who: e.ended_by, when: fmtDateTime(e.ended_at) },
                )}
              </span>
            </div>
            <button type="button" className="btn--sm" onClick={() => askBack(e)}>
              {t('waits.putBack')}
            </button>
          </li>
        ))}
      </ul>
      {next && (
        <button type="button" className="btn--sm btn--ghost" onClick={() => void read(next)}>
          {t('waits.endedList.more')}
        </button>
      )}
    </section>
  )
}
