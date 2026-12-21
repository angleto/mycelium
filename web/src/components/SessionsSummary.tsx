import { Link } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { useSessions } from '../lib/useSessions'

// The line the tasks board keeps where the collapsed list of workers was:
// how many sessions there are and how many need the person, and the way to
// the page that says which.
export function SessionsSummary() {
  const { t } = useTranslation()
  const s = useSessions()
  if (!s.known || !s.page) return null
  const total = s.page.sessions.length
  if (total === 0) return null
  const n = s.page.counts.asks_you
  return (
    <p className="sessionssummary">
      <Link to="/sessions">
        {t('sessions.summary.total', { count: total })}
        {' · '}
        {n > 0
          ? t('sessions.badge.text', { count: n })
          : t('sessions.summary.noneWaiting')}
        {' →'}
      </Link>
    </p>
  )
}
