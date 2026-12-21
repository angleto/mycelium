import { useEffect, useState } from 'react'
import { Link, Navigate, useLocation, useParams, useSearchParams } from 'react-router-dom'
import { useTranslation } from 'react-i18next'

import { api, errMessage, workspaceHeader } from '../api/client'
import { getSession, switchWorkspace } from '../auth/session'
import { DecisionRequest } from '../components/DecisionRequest'
import { askedByText, useDecision, type Decision } from '../lib/useDecision'

// What waits for the person's decision (docs/adr/0122): questions an agent
// or the system asked them, and acts a model proposed over MCP. Nothing
// runs until they answer here, in their own session; an act they pick runs
// as theirs. A notification links to one request, in the workspace it was
// asked in.

export function DecisionsRoute() {
  const { t } = useTranslation()
  const [items, setItems] = useState<Decision[] | null>(null)
  const [err, setErr] = useState('')

  useEffect(() => {
    void (async () => {
      const { data, error } = await api.GET('/decisions', {
        params: { header: workspaceHeader(), query: {} },
      })
      if (error) setErr(errMessage(error))
      else setItems(data.decisions)
    })()
  }, [])

  return (
    <section className="card card--wide decisions">
      <h1>{t('decisionRequest.title')}</h1>
      <p className="hint">{t('decisionRequest.intro')}</p>
      {err && <p className="error">{err}</p>}
      {items === null && !err && <p className="hint">{t('common.loading')}</p>}
      {items?.length === 0 && <p className="hint">{t('decisionRequest.none')}</p>}
      <ul className="decisions__list">
        {items?.map((d) => (
          <li key={d.id}>
            <Link to={`/decisions/${d.id}`}>{d.question}</Link>{' '}
            {d.task && (
              <>
                <Link to={`/tasks/${d.task.id}`}>
                  {t('decisionRequest.aboutTask', {
                    title: d.task.title,
                    id: d.task.id.slice(0, 8),
                  })}
                </Link>{' '}
              </>
            )}
            <span className="hint">{askedByText(t, d)}</span>
          </li>
        ))}
      </ul>
    </section>
  )
}

/** A confirmation link sent before migration 0097 (``/confirmations/<id>``):
 * the confirmation became a request under the same id, so the link opens it,
 * its workspace kept. Those links sit in notifications already delivered. */
export function ConfirmationLink() {
  const { id = '' } = useParams<{ id: string }>()
  const { search } = useLocation()
  return <Navigate to={{ pathname: `/decisions/${id}`, search }} replace />
}

export function DecisionRoute() {
  const { id = '' } = useParams<{ id: string }>()
  const [search] = useSearchParams()
  const { t } = useTranslation()

  // The link names the workspace the request was asked in: open it there.
  const workspace = search.get('workspace')
  const current = getSession()?.workspaceId
  const elsewhere = !!workspace && !!current && workspace !== current
  useEffect(() => {
    if (elsewhere && workspace) switchWorkspace(workspace)
  }, [elsewhere, workspace])

  const read = useDecision(elsewhere ? null : id)

  return (
    <section className="card card--wide decision">
      <Link to="/decisions">{t('decisionRequest.back')}</Link>
      {read.state === 'loading' && <p className="hint">{t('common.loading')}</p>}
      {read.state === 'absent' && <p className="hint">{t('decisionRequest.missing')}</p>}
      {read.state === 'failed' && <p className="error">{read.error}</p>}
      {read.state === 'ready' && <DecisionRequest decision={read.decision} />}
    </section>
  )
}
