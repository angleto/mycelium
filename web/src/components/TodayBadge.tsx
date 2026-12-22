import { Link } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { useToday } from '../lib/useToday'

// The one thing worth interrupting a person for, on every page: how many
// things ask them something (Oggi's first group: a blocked or asking
// session, an escalation, a task they verify, an act a model proposed that
// waits for their answer). A session that finished without a question does not count:
// it waits for nobody. Nothing at all when the count is zero, so the top bar
// does not carry a zero that has to be read to be dismissed. Marked blocked
// when something cannot go on without an answer, the case where waiting
// costs the most. The count is the server's (``attention.today``), the same
// read the Oggi page shows, so the badge and the page cannot disagree.
export function TodayBadge() {
  const { t } = useTranslation()
  const s = useToday()
  if (!s.known || !s.page) return null
  const n = s.page.asks_you
  if (n === 0) return null
  return (
    <Link
      to="/today"
      className={s.page.blocked ? 'sessionsbadge sessionsbadge--blocked' : 'sessionsbadge'}
      aria-label={t('today.badge.label', { count: n })}
      title={t('today.badge.label', { count: n })}
    >
      <span className="sessionsbadge__dot" aria-hidden="true" />
      {/* On a phone the number alone: the words took the place of the
          product's name in the top bar. The label says them either way. */}
      <span className="sessionsbadge__words" aria-hidden="true">
        {t('today.badge.text', { count: n })}
      </span>
      <span className="sessionsbadge__count" aria-hidden="true">
        {n}
      </span>
    </Link>
  )
}
