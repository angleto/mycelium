import { useCallback, useEffect, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { useTranslation } from 'react-i18next'

import { api, errCode, errMessage } from '../api/client'
import { useWorkspaces } from '../auth/useWorkspaces'
import { signWithPasskey } from '../lib/webauthn'
import type { components } from '../shared'

// A write of the person's own session that the server held for their
// passkey (task 6568cd4d, docs/adr/0112). It was asked somewhere a passkey
// cannot be reached, a terminal over SSH for instance, and the refusal
// linked this page, which the person opens on a device that holds one.
//
// The page reads the act as the server holds it, the exact request that
// will run, and approving signs that act and nothing else: the server's
// options carry a challenge bound to it. Approving does not run it either;
// the terminal or app that asked sends it again, once, naming the approval.

// The schema's ``authority`` is a list of (header, value) pairs; the typed
// client hands the response over with each pair widened to ``string[]``,
// which is what is read here.
type StepUp = Omit<components['schemas']['StepUpOut'], 'authority'> & {
  authority: string[][]
}

/** ``patch_my_workspace`` as a person reads it: "Patch my workspace". */
function humanizeRoute(name: string): string {
  const words = name.replace(/[._-]+/g, ' ').trim()
  return words ? words[0].toUpperCase() + words.slice(1) : name
}

function useWhen() {
  const { i18n } = useTranslation()
  return (iso: string) =>
    new Date(iso).toLocaleString(i18n.language, {
      day: 'numeric',
      month: 'short',
      hour: '2-digit',
      minute: '2-digit',
    })
}

function Status({ status }: { status: StepUp['status'] }) {
  const { t } = useTranslation()
  const words: Record<StepUp['status'], string> = {
    waiting: t('stepUp.status.waiting'),
    approved: t('stepUp.status.approved'),
    used: t('stepUp.status.used'),
    expired: t('stepUp.status.expired'),
  }
  return <p className="chip">{words[status]}</p>
}

/** The headers that decide where and as what the act runs, each in words;
 *  the workspace by its name when this person's roster knows it. */
function Authority({ a, workspaceName }: { a: StepUp['authority']; workspaceName: (id: string) => string }) {
  const { t } = useTranslation()
  if (a.length === 0) return null
  const label = (h: string) => {
    switch (h.toLowerCase()) {
      case 'x-workspace-id':
        return t('stepUp.headerWorkspace')
      case 'x-admin-mode':
        return t('stepUp.headerAdminMode')
      case 'x-workspace-role':
        return t('stepUp.headerRole')
      default:
        return h
    }
  }
  return (
    <>
      <dt>{t('stepUp.authority')}</dt>
      <dd>
        <ul>
          {a.map(([h = '', v = '']) => (
            <li key={h}>
              {label(h)}:{' '}
              {h.toLowerCase() === 'x-workspace-id' ? workspaceName(v) : v}{' '}
              <code className="hint">
                {h}: {v}
              </code>
            </li>
          ))}
        </ul>
      </dd>
    </>
  )
}

export function StepUpRoute() {
  const { id = '' } = useParams<{ id: string }>()
  const { t } = useTranslation()
  const when = useWhen()
  const { list: workspaces } = useWorkspaces()
  const [s, setS] = useState<StepUp | null>(null)
  const [missing, setMissing] = useState(false)
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState(false)
  const [approved, setApproved] = useState(false)
  const [noPasskey, setNoPasskey] = useState(false)

  const load = useCallback(async () => {
    const { data, error, response } = await api.GET('/step-up/{step_up_id}', {
      params: { path: { step_up_id: id } },
    })
    if (error) {
      if (response.status === 404 || response.status === 422) setMissing(true)
      else setErr(errMessage(error))
      return
    }
    setS(data)
  }, [id])

  useEffect(() => {
    void (async () => {
      await load()
    })()
  }, [load])

  const workspaceName = (wid: string) => workspaces?.find((w) => w.id === wid)?.name ?? wid

  async function approve(options: Record<string, unknown>) {
    setBusy(true)
    setErr('')
    setNoPasskey(false)
    let assertion: Record<string, unknown>
    try {
      assertion = await signWithPasskey(options)
    } catch {
      // Cancelled, timed out, or no passkey of this person's on this device.
      setBusy(false)
      setErr(t('stepUp.unsigned'))
      return
    }
    const { error } = await api.POST('/step-up/{step_up_id}/approve', {
      params: { path: { step_up_id: id } },
      body: { assertion },
    })
    setBusy(false)
    if (error) {
      if (errCode(error) === 'step_up.passkey_none') setNoPasskey(true)
      else setErr(errMessage(error))
    } else {
      setApproved(true)
    }
    await load()
  }

  if (missing) {
    return (
      <section className="card card--wide step-up">
        <p className="hint">{t('stepUp.missing')}</p>
      </section>
    )
  }
  if (!s) {
    return (
      <section className="card card--wide step-up">
        {err ? <p className="error">{err}</p> : <p className="hint">{t('common.loading')}</p>}
      </section>
    )
  }

  // Waiting with no options: the server found no passkey of this person's
  // to sign with.
  const withoutPasskey = noPasskey || (s.status === 'waiting' && !s.options)

  return (
    <section className="card card--wide step-up">
      <h1>{t('stepUp.title')}</h1>
      <Status status={s.status} />
      <p className="hint">{t('stepUp.intro')}</p>
      <dl className="step-up__act">
        <dt>{t('stepUp.route')}</dt>
        <dd>{humanizeRoute(s.route)}</dd>
        <dt>{t('stepUp.request')}</dt>
        <dd>
          <code>
            {s.method} {s.path}
          </code>
        </dd>
        <dt>{t('stepUp.workspace')}</dt>
        <dd>{s.workspace_id ? workspaceName(s.workspace_id) : t('stepUp.noWorkspace')}</dd>
        <Authority a={s.authority} workspaceName={workspaceName} />
        <dt>{t('stepUp.body')}</dt>
        <dd>
          {s.body_size === 0 ? (
            <span className="hint">{t('stepUp.noBody')}</span>
          ) : s.body !== null ? (
            <pre className="step-up__body">{s.body}</pre>
          ) : (
            <span className="hint">{t('stepUp.bodyGone')}</span>
          )}
        </dd>
      </dl>
      <p className="hint">{t('stepUp.expires', { when: when(s.expires_at) })}</p>
      {err && <p className="error">{err}</p>}
      {withoutPasskey && (
        <p className="hint">
          <Link to="/settings#passkeys">{t('stepUp.registerPasskey')}</Link>
        </p>
      )}
      {approved && <p className="hint">{t('stepUp.approved')}</p>}
      {/* What the page does not show it does not offer to sign: the server
          holds no act it cannot show whole, and this says so again. */}
      {s.status === 'waiting' && s.options && (s.body !== null || s.body_size === 0) && (
        <div className="step-up__actions">
          <p className="hint">{t('stepUp.withPasskey')}</p>
          <button
            type="button"
            className="btn btn--primary"
            disabled={busy}
            onClick={() => s.options && void approve(s.options)}
          >
            {t('stepUp.approve')}
          </button>
        </div>
      )}
    </section>
  )
}
