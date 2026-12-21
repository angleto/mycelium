import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'

import { fmtDateTime } from '../lib/tz'
import type { components } from '../shared'
import type { EndedWait } from './useEndWait'

// A wait between two tasks, said and ended the same way wherever it is met:
// the top of the held task's page, its Connections, the lists, the graph
// (docs/adr/0129).

type Wait = components['schemas']['Wait']
type Hold = components['schemas']['Hold']
type Why = Pick<Wait, 'type' | 'reason' | 'set_by' | 'set_by_agent' | 'set_at' | 'put_back'>

/** Why the wait is there, or that nobody recorded it; who set it and when;
 *  and who put it back, when somebody had ended it. */
export function WaitWhy({ wait }: { wait: Why }) {
  const { t } = useTranslation()
  const when = fmtDateTime(wait.set_at)
  const set = !wait.set_by
    ? t('waits.set.unknown', { when })
    : t(wait.set_by_agent ? 'waits.set.agent' : 'waits.set.person', { who: wait.set_by, when })
  const back = wait.put_back
  return (
    <span className="wait__why">
      <span>{wait.reason ? t('waits.reason', { reason: wait.reason }) : t('waits.noReason')}</span>{' '}
      <span className="muted">
        {set}
        {back &&
          ` ${t(
            !back.by ? 'waits.back.unknown' : back.by_agent ? 'waits.back.agent' : 'waits.back.person',
            { who: back.by, when: fmtDateTime(back.at) },
          )}`}
      </span>
    </span>
  )
}

/** The top of a held task's page: what it waits for, why, who said so, and
 *  the way to stop waiting, which is the page's (``useEndWait``). */
export function WaitNotice({
  title,
  holds,
  ask,
}: {
  title: string
  holds: Hold[]
  ask: (w: EndedWait) => void
}) {
  const { t } = useTranslation()
  if (holds.length === 0) return null
  return (
        <div className="waitnotice" role="status" data-testid="wait-notice">
          <ul className="waitnotice__list">
            {holds.map((h) => (
              <li key={h.dependency_id} className="waitnotice__row">
                <div className="waitnotice__text">
                  <strong>
                    {t(`waits.held.${h.type}`)}{' '}
                    <Link to={`/tasks/${h.task_id}`}>{h.title}</Link> ({h.state})
                  </strong>
                  <WaitWhy wait={h} />
                </div>
                <button
                  type="button"
                  className="btn--sm"
                  onClick={() =>
                    ask({
                      ...h,
                      id: h.dependency_id,
                      predecessor_title: h.title,
                      successor_title: title,
                      holding: true,
                      other_holds: holds.length - 1,
                    })
                  }
                >
                  {t('waits.end')}
                </button>
              </li>
            ))}
          </ul>
        </div>
  )
}

/** The same sentence on a list row or a card, as short as one is. */
export function WaitBadge({ holds }: { holds: Hold[] | undefined }) {
  const { t } = useTranslation()
  const first = holds?.[0]
  if (!holds || !first) return null
  const whole = holds
    .map((h) => `${t(`waits.held.${h.type}`)} ${h.title} (${h.state})`)
    .join('\n')
  return (
    <span className="leasebadge waitbadge" title={whole} aria-label={whole}>
      {holds.length > 1
        ? t('waits.badgeMore', { title: first.title, count: holds.length - 1 })
        : t('waits.badge', { title: first.title })}
    </span>
  )
}
