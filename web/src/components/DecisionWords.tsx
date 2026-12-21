import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'

import type { Decision } from '../lib/useDecision'

// The parts of a decision request that say what it is about and who asked,
// for the list, Oggi's requests and the request itself.
//
// Each part agents write (a title, a session's label, a question) is an
// element of its own, apart from the words of the server and of the
// catalogue, and a <bdi>: a title holding U+202E mirrored the act and the
// asker of its row, and one written like a row read as another act by
// another asker (task 5f5e8241). Never join them into one sentence.

/** What the request asks, as its row's name: the act and the objects it
 *  would touch, or the question somebody wrote. */
export function DecisionAsks({ d }: { d: Decision }) {
  const { t } = useTranslation()
  const run = d.subject === 'act' ? d.options.find((o) => o.act)?.act : undefined
  if (!run) {
    return (
      <>
        <span>{t('decisionRequest.question')}</span> <bdi>{d.question}</bdi>
      </>
    )
  }
  return (
    <>
      <span>
        {t('decisionRequest.runAct')} {run.summary}
      </span>
      {d.about && (
        <>
          {' '}
          <bdi>{d.about}</bdi>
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
      <bdi>{t('decisionRequest.quoted', { text: d.task.title })}</bdi>{' '}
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
      <bdi>{t('decisionRequest.askedBy', { who: d.asked_by })}</bdi>
      {d.worker && (
        <>
          <span>{t('decisionRequest.askedBySession')}</span>{' '}
          {d.worker.label && (
            <>
              <bdi>{t('decisionRequest.quoted', { text: d.worker.label })}</bdi>{' '}
            </>
          )}
          <span>({d.worker.id.slice(0, 8)})</span>
        </>
      )}
    </>
  )
}
