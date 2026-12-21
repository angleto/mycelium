import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'

import type { Decision } from '../lib/useDecision'
import { Said, Worded, Written } from './Said'

// The parts of a decision request that say what it is about and who asked,
// for the list, Oggi's requests and the request itself.
//
// Each text agents write (a title, a session's label, a question) is an
// element of its own (Said.tsx), apart from the words of the server and of
// the catalogue: a title holding U+202E mirrored the act and the asker of
// its row, and one written like a row read as another act by another asker
// (task 5f5e8241). Never join them into one string.

/** What the request asks, as its row's name: the act with what it would
 *  touch and settle, or the question somebody wrote. */
export function DecisionAsks({ d }: { d: Decision }) {
  const { t } = useTranslation()
  const run = d.subject === 'act' ? d.options.find((o) => o.act)?.act : undefined
  if (!run) {
    return (
      <>
        <span>{t('decisionRequest.question')}</span> <bdi>
          <Written text={d.question} />
        </bdi>
      </>
    )
  }
  return (
    <>
      <span>
        {t('decisionRequest.runAct')} {run.summary}
      </span>
      {d.about.length > 0 && (
        <>
          {' '}
          <Said pieces={d.about} />
        </>
      )}
    </>
  )
}

/** The task an escalation waits for the decision of. */
export function DecisionTask({ d }: { d: Decision }) {
  const { t } = useTranslation()
  if (!d.task) return null
  return (
    <Link to={`/tasks/${d.task.id}`}>
      {t('decisionRequest.aboutTask')}{' '}
      <Worded say={(m) => t('decisionRequest.quoted', m)} theirs={{ text: d.task.title }} />{' '}
      <span>(@{d.task.id.slice(0, 8)})</span>
    </Link>
  )
}

/** Who asked: the identity, which the server recorded, and the working
 *  session. Sessions sharing one agent token share its identity, so the
 *  identity alone read the same on every row; two of them may give
 *  themselves one label, so the id is always there. */
export function DecisionAsker({ d }: { d: Decision }) {
  const { t } = useTranslation()
  return (
    <>
      {t('decisionRequest.askedBy')} <Said pieces={d.asker} />
      {d.worker && (
        <>
          <span>{t('decisionRequest.askedBySession')}</span>{' '}
          {d.worker.label && (
            <>
              <Worded
                say={(m) => t('decisionRequest.quoted', m)}
                theirs={{ text: d.worker.label }}
              />{' '}
            </>
          )}
          <span>({d.worker.id.slice(0, 8)})</span>
        </>
      )}
    </>
  )
}
