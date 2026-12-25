import { useTranslation } from 'react-i18next'

import { fmtDateTime } from '../lib/tz'
import type { components } from '../shared'
import { Worded } from './Said'

type Standing = components['schemas']['StandingDecision']

/** The top of the page of a task a person decided is not to be done, while
 *  the decision stands: what they decided, in their words, before anything
 *  else about the task. */
export function DecidedNotice({ decision }: { decision: Standing | null | undefined }) {
  const { t } = useTranslation()
  if (!decision) return null
  const when = fmtDateTime(decision.decided_at)
  return (
    <div className="waitnotice" role="status" data-testid="decided-notice">
      <div className="waitnotice__text">
        <strong>
          {decision.decided_by ? (
            <Worded
              say={(m) => t('decided.by', { ...m, when })}
              theirs={{ who: decision.decided_by }}
            />
          ) : (
            t('decided.unknown', { when })
          )}
        </strong>
        <span className="wait__why">
          {!decision.reason_withheld && (
            <Worded
              say={(m) => t(decision.reason_truncated ? 'decided.reasonCut' : 'decided.reason', m)}
              theirs={{ reason: decision.reason }}
            />
          )}{' '}
          <span className="muted">
            {t('decided.then')}
            {decision.others ? ` ${t('decided.others', { count: decision.others })}` : ''}
          </span>
        </span>
      </div>
    </div>
  )
}
